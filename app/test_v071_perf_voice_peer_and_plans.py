"""Regression coverage for the v0.7.1 desktop and relay paths."""

from __future__ import annotations

import asyncio
import base64
import io
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import backends, brain_config, router, tools
from app.config import HudSettings
from app.diplomat_orchestrator import handle_diplomatic_turn
from core import arch_graph, cron_plans
from core.identity import (
    canonical_json, ensure_agent_identity, resolve_peer_by_name, sign_peer_http_request,
    update_agent_profile, upsert_peer,
)
from core.peer_settings import save_relay_settings
from scripts import build_cockpit, cloud_peer_hub


class LocalFixture(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.data), "JARVIS_ENV_FILE": str(self.data / ".env"),
            "JARVIS_TEST_MODE": "1", "JARVIS_AUTO_BOOTSTRAP": "0",
        }))


class CockpitTests(LocalFixture):
    def test_cockpit_build_and_reopen_share_ast_cache(self):
        root = self.data / "source"
        (root / "core").mkdir(parents=True)
        (root / "core" / "example.py").write_text('"""Example module."""\n', encoding="utf-8")
        parse = mock.Mock(wraps=arch_graph.ast.parse)
        parser = SimpleNamespace(parse=parse, get_docstring=arch_graph.ast.get_docstring)
        with (mock.patch.object(arch_graph, "_MODULE_CACHE", None),
              mock.patch.object(arch_graph, "ROOT_DIR", root),
              mock.patch.object(arch_graph, "ast", parser),
              mock.patch.object(build_cockpit, "get_worker_root", return_value=None),
              mock.patch.object(build_cockpit, "_probe_local_port", return_value=False)):
            options = dict(data_dir=self.data, env_path=self.data / ".env", config_path=self.data / "brain.json")
            self.assertIn("<title>J.A.R.V.I.S. 后台</title>", build_cockpit.build_cockpit_html(**options))
            self.assertTrue(parse.called)
            self.assertTrue((root / "build" / ".arch_modules_cache.json").is_file())
            parse.reset_mock()
            build_cockpit.build_cockpit_html(lang="en", **options)
            parse.assert_not_called()
            arch_graph._MODULE_CACHE = None
            self.assertEqual(arch_graph._discover_modules(root)["core/example.py"]["doc"], "Example module.")
            parse.assert_not_called()

    def test_real_warm_cockpit_build_under_quarter_second(self):
        options = dict(data_dir=self.data, env_path=self.data / ".env", config_path=self.data / "brain.json")
        with mock.patch.object(build_cockpit, "get_worker_root", return_value=None):
            build_cockpit.build_cockpit_html(**options)
            started = time.perf_counter()
            build_cockpit.build_cockpit_html(**options)
            self.assertLess(time.perf_counter() - started, 0.25)

    def test_worker_probes_are_skipped_without_configuration(self):
        with (mock.patch.object(build_cockpit, "get_worker_root", return_value=None),
              mock.patch.object(build_cockpit.socket, "create_connection") as dial):
            build_cockpit._read_worker_numeric_stats({})
        dial.assert_not_called()

    def test_live_html_refreshes_on_identity_change(self):
        from scripts.cockpit_server import CockpitHttpServer

        update_agent_profile(agent_name="Friday", data_dir=self.data)
        with (mock.patch.object(build_cockpit, "get_worker_root", return_value=None),
              CockpitHttpServer(("127.0.0.1", 0), data_dir=self.data, env_path=self.data / ".env",
                                config_path=self.data / "brain.json", enable_auto_shutdown=False) as server):
            first = server.build_live_html("zh-CN")
            self.assertIn("<title>Friday 后台</title>", first)
            self.assertIs(first, server.build_live_html("zh-CN"))
            update_agent_profile(agent_name="星桥", data_dir=self.data)
            self.assertIn("<title>星桥 后台</title>", server.build_live_html("zh-CN"))


class PeerTests(LocalFixture):
    def setUp(self):
        super().setUp()
        self.other = ensure_agent_identity(self.data / "other")
        upsert_peer(self.other["instance_id"], self.other["pubkey_hex"], "J.A.R.V.I.S.", data_dir=self.data)
        save_relay_settings("https://relay.example", False, data_dir=self.data)

    def test_peer_alias_and_referenced_dialogue_stage_delivery(self):
        for alias in ("Jarvis", "贾维斯"):
            self.assertEqual(resolve_peer_by_name(alias, data_dir=self.data)["instance_id"], self.other["instance_id"])
        session = SimpleNamespace(recent_dialogue=[("请给我一份长期计划", "建议先检查执行链路。")])
        reply = asyncio.run(handle_diplomatic_turn(
            session, "把从长期计划的这一条消息到你的回复，这两条消息发给贾维斯让他排查问题", data_dir=self.data,
        ))
        self.assertNotIn("没有找到这位管家", reply)
        draft = session.pending_diplomat
        self.assertEqual(draft["kind"], "DELIVER")
        self.assertEqual(draft["peer"]["instance_id"], self.other["instance_id"])
        for item in ("请给我一份长期计划", "建议先检查执行链路", "排查问题"):
            self.assertIn(item, draft["text"])

    def test_structured_peer_stage_requires_conversational_confirmation(self):
        from app.diplomat_orchestrator import finish_peer_tool_proposal

        result = tools.execute_structured_tool(
            "peer_send", {"action": "stage", "target": "贾维斯", "text": "请核对这段计划。"}, data_dir=self.data,
        )
        self.assertEqual(result["status"], "confirmation_required", result)
        session = SimpleNamespace()
        preview = finish_peer_tool_proposal(session, result["message"], data_dir=self.data)
        self.assertIn("发吧", preview)
        self.assertEqual(session.pending_diplomat["text"], "请核对这段计划。")


class VoiceAndRoutingTests(LocalFixture):
    def test_mobile_voice_uses_recognition_then_local_stt_then_guidance(self):
        attachment = self.data / "note.amr"
        attachment.write_bytes(b"test audio")
        image = self.data / "diagram.png"
        image.write_bytes(b"test diagram")
        orch = backends.SessionOrchestrator(
            HudSettings(mode="auto"), ledger_path=self.data / "ledger.db",
            deferred_maint_file=self.data / "deferred.json", enable_cloud_sync=False,
        )
        self.addCleanup(orch.shutdown)
        fast = dict(primary=dict(provider_id="codex", model="gpt-6.2-sol", effort="low"))

        def submit(text, paths, without_recognition=False):
            done = threading.Event()
            result = []
            orch.submit(text, lambda x: (result.append(("done", x)), done.set()),
                        lambda x: (result.append(("error", x)), done.set()), paths, channel="mobile",
                        voice_without_transcript=without_recognition)
            self.assertTrue(done.wait(5))
            self.assertEqual(result[0][0], "done", result)
            return result[0][1]

        async def execute(_ch, prompt, route, _vault, _guards, attachments, _handoff, **options):
            self.assertEqual(route.provider, "codex")
            self.assertNotIn(attachment, attachments)
            self.assertIn(options["scope_prompt"], prompt)
            return "处理完成", route

        with (mock.patch.object(router, "inspect_agy_status", return_value={"logged_in": False}),
              mock.patch.object(router, "resolve_auto_default_slots", return_value={"fast": fast, "research": fast}),
              mock.patch.object(backends, "is_skill_lit", return_value=True),
              mock.patch.object(backends, "classify_turn_intent", return_value=None),
              mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
              mock.patch.object(backends, "run_memory_guard", return_value={}),
              mock.patch.object(backends, "append_blackbox"),
              mock.patch.object(orch, "_execute_with_fallback", side_effect=execute) as run,
              mock.patch("app.voice_stt.transcribe_audio_attachment") as stt):
            self.assertIn("处理完成", submit("请帮我测试文字转写", [attachment, image]))
            stt.assert_not_called()
            self.assertEqual(run.call_args.args[5], [image])
            stt.return_value = "离线转写后的请求"
            self.assertIn("处理完成", submit("请听取并回应这条语音。", [attachment], True))
            stt.assert_called_once_with(attachment)
            self.assertEqual(run.call_args.kwargs["scope_prompt"], "离线转写后的请求")
            for spoken in ("授权 123456789ABC", "停止。"):
                stt.return_value = spoken
                self.assertIn("未执行", submit("请听取并回应这条语音。", [attachment], True))
            stt.return_value = ""
            guidance = submit("请听取并回应这条语音。", [attachment], True)
            self.assertEqual(len(guidance.splitlines()), 2)
            self.assertIn("转写", guidance)
            self.assertIn("文字", guidance)
            self.assertEqual(run.call_count, 2)

    def test_planning_prompt_uses_high_effort_with_a_single_codex_connection(self):
        connected = {"codex": {"models": ["gpt-6.1-terra", "gpt-5.4-mini", "gpt-5.3", "gpt-5.4"]}}
        defaults = brain_config._connected_slots(connected, None, self.data / ".env")
        for slot in ("research", "research_deep", "workload", "apex"):
            self.assertEqual(defaults[slot]["primary"]["model"], "gpt-5.4")
        with mock.patch.object(router, "resolve_auto_default_slots", return_value=defaults):
            route = router.decide_route("给我制订长期学习计划，每天循序渐进训练", preclassified_slot="fast")
        self.assertEqual((route.provider, route.model, route.effort), ("codex", "gpt-5.4", "high"))


class TenantPushTests(LocalFixture):
    def test_desktop_push_and_tool_use_configured_tenant_relay(self):
        from scripts import notify_wechat

        relay_url = "https://relay.example"
        save_relay_settings(relay_url, True, data_dir=self.data)
        with (mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(self.data)}, clear=True),
              mock.patch("app.config.load_dotenv"),
              mock.patch("app.peer_bridge.PeerRelayClient") as relay,
              mock.patch.object(notify_wechat, "send_pushplus") as pushplus):
            relay.return_value.post.return_value = {"pushed": True}
            self.assertTrue(notify_wechat.send_wechat("提醒", "正文", single_recipient=True)[0])
            relay.assert_called_once_with(relay_url)
            relay.return_value.post.assert_called_once_with(
                "/api/tenant/push", {"title": "提醒", "body": "正文"}, timeout=12,
            )
            pushplus.assert_not_called()
        api_names = {item["function"]["name"] for item in tools.get_api_tool_schemas(data_dir=self.data)}
        self.assertIn("notify_wechat", api_names)

    def test_authenticated_tenant_push_rate_limits_without_sqlite_or_llm(self):
        identity = ensure_agent_identity(self.data / "tenant")
        primary = ensure_agent_identity(self.data / "primary")
        cloud = self.data / "relay"
        cloud_peer_hub.upsert_tenant({
            "slot": "member", "instance_id": identity["instance_id"], "pubkey_hex": identity["pubkey_hex"],
            "agent_name": "Friday", "owner_userid": "owner", "wecom_corp_id": "fixture-corp",
            "wecom_agent_id": "102", "wecom_secret": "fixture-secret", "wecom_token": "fixture-token",
            "wecom_aes_key": base64.b64encode(bytes(range(32))).decode().rstrip("="),
        }, data_dir=cloud)
        offline = mock.Mock(side_effect=AssertionError("Tenant pushes must never use model inference"))
        wecom = mock.create_autospec(cloud_peer_hub.TenantWeCom, instance=True)
        wecom.push.return_value = True
        hub = cloud_peer_hub.PeerHub(
            cloud, env={"JARVIS_PRIMARY_INSTANCE_ID": primary["instance_id"]}, wecom=wecom, offline=offline,
        )
        self.addCleanup(hub.close)
        path = "/api/tenant/push"
        from app.relay_test_support import relay_wire
        body, decode = relay_wire(hub, path, {"title": "今日计划", "body": "内容" * 500}, self.data / "tenant")

        def dispatch(headers, payload=body):
            handler = SimpleNamespace(path=path, headers={"Content-Length": str(len(payload)), **headers},
                                      rfile=io.BytesIO(payload), _send_json=mock.Mock())
            self.assertTrue(hub.dispatch(handler, "POST", path))
            return decode(*handler._send_json.call_args.args)

        def signed(directory="tenant"):
            return sign_peer_http_request("POST", path, body, data_dir=self.data / directory)

        with mock.patch.object(cloud_peer_hub.sqlite3, "connect", side_effect=AssertionError("Unexpected SQLite access")):
            self.assertEqual(dispatch({})[0], 400)
            self.assertEqual(dispatch(signed("primary"))[0], 400)
            self.assertEqual(dispatch(signed(), b"x" * 16385)[0], 413)
            nonce = signed()
            self.assertEqual(dispatch(nonce), (200, {"ok": True, "pushed": True}))
            self.assertEqual(dispatch(nonce)[0], 403)
            for _ in range(11):
                self.assertEqual(dispatch(signed())[0], 200)
            self.assertEqual(dispatch(signed()), (429, {"ok": False, "error": "tenant_push_rate_limited"}))
        # Rate limits count requests. Each accepted push must deliver both UTF-8 parts.
        self.assertEqual(wecom.push.call_count, 24)
        for i in range(0, 24, 2):
            pair = wecom.push.call_args_list[i:i + 2]
            for index, call in enumerate(pair, 1):
                self.assertEqual(call.args[0]["instance_id"], identity["instance_id"])
                self.assertTrue(call.args[1].startswith(f"({index}/2)\n"))
                self.assertLessEqual(len(call.args[1].encode("utf-8")), 2000)
            self.assertEqual("".join(c.args[1].split("\n", 1)[1] for c in pair),
                             "【今日计划】\n" + "内容" * 500)
        offline.assert_not_called()


class PlanTests(LocalFixture):
    def test_future_start_deferral_and_daily_catch_up(self):
        hardware = cron_plans.add_plan("每天08:00硬件案例", "daily@08:00", "agent_prompt", "讲一个硬件案例",
                                      start_date="2026-12-06")
        vocab = cron_plans.add_plan("2027-01-01起09:00背单词", "daily@09:00", "static_remind", "背单词",
                                   start_date="2027-01-01")
        now = datetime(2026, 12, 6, 15, 20)
        self.assertEqual([plan["id"] for plan in cron_plans.collect_due_plans(now)], [hardware["id"]])
        deferred = cron_plans.defer_plan(hardware["id"], today=now.date())
        self.assertEqual((deferred["skip_until"], deferred["step_count"]), ("2026-12-06", 0))
        self.assertEqual(cron_plans.collect_due_plans(now), [])
        tomorrow = datetime(2026, 12, 7, 11)
        self.assertEqual(cron_plans.collect_due_plans(tomorrow)[0]["id"], hardware["id"])
        self.assertIsNotNone(cron_plans.claim_due_plan(hardware["id"], tomorrow))
        self.assertIsNone(cron_plans.claim_due_plan(hardware["id"], tomorrow))
        self.assertEqual(cron_plans.collect_due_plans(tomorrow), [])
        self.assertEqual(cron_plans.update_plan_progress(hardware["id"], "二极管基础")["step_count"], 1)
        self.assertIn(vocab["id"], {plan["id"] for plan in cron_plans.collect_due_plans(datetime(2027, 1, 1, 10))})

    def test_local_tick_generates_once_and_pushes_full_content(self):
        from app import plan_scheduler

        cron_plans.add_plan("硬件案例", "daily@08:00", "agent_prompt", "讲一个硬件案例",
                            start_date="2026-12-06")
        now = datetime(2026, 12, 6, 15, 20)
        content = "\n".join(f"测试行 {n}" for n in range(7))
        orch = mock.Mock()
        orch._any_busy.return_value = False
        orch.submit.side_effect = lambda prompt, done, error, **kwargs: done(content + "\n[PLAN_PROGRESS: 二极管基础]")
        with (mock.patch.object(plan_scheduler, "is_fullscreen_or_game_active", return_value=(False, "")),
              mock.patch.object(plan_scheduler, "is_skill_lit", return_value=True),
              mock.patch("scripts.remind_ctl.tick_due_reminders") as reminders,
              mock.patch("scripts.notify_wechat.send_wechat", return_value=(True, "WECOM_OK")) as push):
            for _ in range(2):
                plan_scheduler.tick_local_plans(orch, lambda: False, now=now)
            self.assertEqual(reminders.call_args_list, [mock.call(now=now, notify=True)] * 2)
            push.assert_called_once_with("硬件案例", content, single_recipient=True)
        self.assertEqual(orch.submit.call_args.kwargs, {"channel": "mobile", "background_plan": True})
        plan, = cron_plans.list_plans()
        self.assertEqual((plan["progress"], plan["step_count"]), ("二极管基础", 1))

    def test_scheduled_model_turn_preserves_full_reply_without_cloud_sync(self):
        orch = backends.SessionOrchestrator(
            HudSettings(mode="auto"), ledger_path=self.data / "ledger.db",
            deferred_maint_file=self.data / "deferred.json", enable_cloud_sync=False,
        )
        self.addCleanup(orch.shutdown)
        route = router.RouteDecision("codex", "gpt-6.2-sol", "medium", "Codex", "fixture")
        content = "\n".join(f"第 {n} 行" for n in range(7))
        done = threading.Event()
        responses = []
        with (mock.patch.object(backends, "decide_route", return_value=route),
              mock.patch.object(backends, "_snapshot_core_files", return_value={}),
              mock.patch.object(backends, "_detect_and_revert_core_changes", return_value=[]),
              mock.patch.object(orch, "_execute_with_fallback", return_value=(content, route)) as execute,
              mock.patch.object(orch, "_sync_cloud_context_blocking") as cloud_pull,
              mock.patch.object(orch, "_schedule_cloud_context_sync") as cloud_push):
            orch.submit("生成一期训练", lambda text: (responses.append(text), done.set()),
                        lambda text: (responses.append(text), done.set()), channel="mobile", background_plan=True)
            self.assertTrue(done.wait(5))
            self.assertEqual(responses, [content])
            self.assertFalse(execute.call_args.kwargs["include_history"])
            self.assertTrue(execute.call_args.kwargs["tainted"])
            cloud_pull.assert_not_called()
            cloud_push.assert_not_called()
        self.assertEqual(orch._channels["mobile"].recent_dialogue, [])

    def test_structured_plan_schedule_persists_for_the_current_instance(self):
        with mock.patch.object(tools, "is_skill_lit", side_effect=lambda name: name == "core.brain"):
            cli_schema = tools.render_tool_schema("zh-CN")
            api_names = {tool["function"]["name"] for tool in tools.get_api_tool_schemas(data_dir=self.data)}
            if "plan_schedule" not in cli_schema:
                from app.work_manual import cli_pages
                self.assertIn("group.desk_schedule", cli_schema)
                self.assertIn("plan_schedule", cli_pages(["group.desk_schedule"], "zh-CN"))
            self.assertIn("plan_schedule", api_names)
            result = tools.execute_structured_tool("plan_schedule", {
                "action": "add", "title": "背单词", "schedule": "daily@09:00", "mode": "static_remind",
                "prompt": "背单词", "start_date": "2027-01-01",
            }, data_dir=self.data)
        self.assertTrue(result["ok"], result)
        self.assertEqual(cron_plans.list_plans()[0]["start_date"], "2027-01-01")

    def test_convert_to_desktop_source_through_existing_tool(self):
        with mock.patch.object(tools, "is_skill_lit", side_effect=lambda name: name == "core.brain"):
            result = tools.execute_structured_tool("plan_schedule", {
                "action": "add", "title": "News", "schedule": "daily@09:00", "mode": "fresh_digest",
                "source": "ai", "prompt": "robot", "start_date": "2027-01-01",
            }, data_dir=self.data)
            self.assertTrue(result["ok"], result)
            before = cron_plans.list_plans()[0]
            self.assertEqual((before["prompt"], before["terms"]), ("", "robot"))
            result = tools.execute_structured_tool("plan_schedule", {
                "action": "set-source", "target": before["id"], "source": "github", "prompt": "*",
            }, data_dir=self.data)
            self.assertTrue(result["ok"], result)
            plan, = cron_plans.list_plans()
            self.assertEqual((plan["source"], plan["id"], plan["schedule"]), ("github", before["id"], "daily@09:00"))


if __name__ == "__main__":
    unittest.main()
