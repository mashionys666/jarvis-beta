"""Regression coverage for adaptive replies, rich rendering and scheduled delivery."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import mock

from app import brain_config, plan_scheduler
from app.api_tool_loop import run_api_tool_loop
from app.style.delivery import finalize_channel_delivery
from app.style.policy import is_hint_opt_out, resolve_turn_style_policy, save_hint_opt_out
from core import proc as jarvis_proc
from core import cron_plans
from core.bg_tasks import drain_bg_notifications
from core.identity import canonical_json, ensure_agent_identity, sign_peer_http_request
from core.render.diagram_png import extract_visual_blocks, render_visual_block
from core.render.study_reader import build_study_reader_html, write_study_reader
from core.render.wechat_fmt import render_wechat_delivery
from core.schedule import outbox_sync
from core.tenant_media import encode_image
from core.tool_tree import TOOL_DOMAINS, prune_api_tools_for_turn
from scripts import cloud_peer_hub

_ROOT = Path(__file__).resolve().parents[1]
_FENCE = chr(96) * 3
_CIRCUIT = """title: 二极管与三极管
subtitle: 限流、整流与信号放大
loop: +5V -> R1(330Ω 限流电阻) -> LED1(发光二极管) -> GND
branch: AC -> D1(整流二极管) -> D2(肖特基) -> ZD1(稳压管) -> C1(滤波电容) -> GND
branch: +5V -> L1(电感) -> Q1(NPN 三极管) -> GND
notes:
- LED 正向导通，电阻限制电流。"""
_FLOW = """title: 学习流程
A[看电路图] -> B[算电流] -> C[测电压]
notes:
- 用测量结果核对预测。"""
_CARD = """title: 二极管速查
columns: 类型 | 特点 | 应用
| 普通二极管 | 单向导通 | 整流 |
| 肖特基 | 正向压降低 | 电源保护 |
| 稳压管 | 反向稳压 | 参考电压 |"""
_LESSON = f"# 本期要点\n\n1. **限流**\n\n2. 比较正向压降\n\n{_FENCE}circuit\n{_CIRCUIT}\n{_FENCE}"


class LocalCase(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.base), "JARVIS_LANG": "zh-CN",
        }))


class StructureTests(LocalCase):
    def test_packages_do_not_load_children_until_accessed(self) -> None:
        code = (
            "import sys; import core.render as r, core.schedule as s, app.style as a;"
            "assert not {'core.render.diagram_png','core.schedule.outbox_sync','app.style.policy'} & sys.modules.keys();"
            "assert r.diagram_png is r.diagram_png; assert s.outbox_sync is s.outbox_sync; assert a.policy is a.policy;"
            "assert {'core.render.diagram_png','core.schedule.outbox_sync','app.style.policy'} <= sys.modules.keys()"
        )
        jarvis_proc.run([sys.executable, "-B", "-c", code], cwd=_ROOT, check=True, timeout=15)

    def test_domains_shrink_serialized_schemas_with_index_fallback(self) -> None:
        from app.tools import TOOL_SPECS, get_api_tool_schemas

        names = {"session_ctl"} | set().union(*TOOL_DOMAINS.values())
        self.assertEqual(len(TOOL_DOMAINS), 7)
        self.assertEqual(prune_api_tools_for_turn("明天早上提醒我", names), TOOL_DOMAINS["desk_schedule"])
        self.assertEqual(prune_api_tools_for_turn("给配对管家发消息", names), TOOL_DOMAINS["peer_diplomat"])
        self.assertEqual(prune_api_tools_for_turn("提醒我给配对管家发消息", names),
                         TOOL_DOMAINS["desk_schedule"] | TOOL_DOMAINS["peer_diplomat"])
        self.assertEqual(prune_api_tools_for_turn("二极管怎么工作", names), set())
        for text in ("", "帮我处理一下", "提醒我在飞书发账单备忘"):
            self.assertEqual(prune_api_tools_for_turn(text, names), names)
        with mock.patch("app.tools._api_tool_names", return_value=names & TOOL_SPECS.keys()):
            full = get_api_tool_schemas("en")
            focused = get_api_tool_schemas("en", user_text="schedule a reminder")
            recovered = get_api_tool_schemas("en", user_text="schedule a reminder", retry_round=1)
        self.assertEqual(focused, recovered)
        self.assertIn("work_manual", {t["function"]["name"] for t in recovered})
        self.assertLess(len(json.dumps(focused)), len(json.dumps(full)) / 2)

    def test_deployment_keeps_module_index_out_of_the_user_tree(self) -> None:
        from app.test_cockpit_arch_and_skills import _NODE_HARNESS
        from core.arch_graph import _discover_modules
        from scripts.build_cockpit import build_cockpit_html

        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable")
        modules = _discover_modules(_ROOT)
        self.assertIn("core/render/diagram_png.py", modules)
        self.assertIn("app/style/policy.py", modules)
        self.assertIn("core/schedule/outbox_sync.py", modules)
        with mock.patch("scripts.build_cockpit._probe_local_port", return_value=False):
            html = build_cockpit_html(live_server=True, theme="sovereign", data_dir=self.base,
                                      config_path=self.base / "brain.json", env_path=self.base / ".env")
        page = self.base / "cockpit.html"
        page.write_text(html, encoding="utf-8")
        extra = """
ctx.document.documentElement.dataset.theme = 'sovereign';
vm.runInContext("deploymentMap.render()", ctx);
const before = store.dmPlot.innerHTML;
out.branches = cnt(before, /class="dm-point /g);
out.hasModules = /[.](py|js)|arch-card/.test(before);
vm.runInContext("deploymentMap.locate('worker')", ctx);
out.worker = store.archInspectorBar.innerHTML;
vm.runInContext("deploymentMap.act('shutdown'); deploymentMap.locate('home')", ctx);
out.simulation = store.dmPlot.innerHTML.includes('Hosted alerts only');
vm.runInContext("deploymentMap.act('shutdown')", ctx);
out.restored = store.dmPlot.innerHTML === before;
"""
        harness = self.base / "harness.js"
        harness.write_text(_NODE_HARNESS.replace("console.log(JSON.stringify(out));", extra + "console.log(JSON.stringify(out));"),
                           encoding="utf-8")
        result = jarvis_proc.run([node, str(harness), str(page)], capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual((out["layers"], out["cards"]), (6, 13))
        self.assertEqual(out["branches"], 6)
        self.assertFalse(out["hasModules"])
        self.assertIn("worker", out["worker"].lower())
        self.assertTrue(out["simulation"])
        self.assertTrue(out["restored"])


class ApiLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_proposal_belongs_to_one_turn_only(self) -> None:
        from app.tools import execute_structured_tool
        args = {"action": "set-mode", "mode": "gemini", "pick": "Example"}
        proposal = {"id": "a", "function": {"name": "session_ctl", "arguments": json.dumps(args)}}
        write = {"id": "b", "function": {"name": "todo_manage", "arguments": "{}"}}
        async def run(calls):
            sender = mock.Mock(return_value={"choices": [{"message": {"tool_calls": calls}}]})
            answer = await run_api_tool_loop(
                sender, {"messages": [{"role": "user", "content": "让 Example 接班"}]},
                endpoint="offline-session", user_text="让 Example 接班", retry_round=1,
            )
            sender.assert_called_once()
            return answer
        with mock.patch("app.tools._api_tool_names", return_value={"session_ctl", "todo_manage"}):
            self.assertEqual(await run([proposal]), "[SESSION_CTL:pick=Example]")
            self.assertEqual(execute_structured_tool("session_ctl", args, tainted=True)["status"], "blocked")
            self.assertFalse(execute_structured_tool("session_ctl", dict(args, channel="mobile"))["ok"])
            with mock.patch("app.api_tool_loop.execute_structured_tool") as executed:
                for batch in ([write, proposal], [proposal, write]):
                    self.assertNotIn("SESSION_CTL:", await run(batch))
                executed.assert_not_called()

    async def test_retry_preserves_manual_without_duplicate_tool_calls(self) -> None:
        exposed = {"todo_manage", "timer_remind", "plan_schedule", "memory_drawer", "session_ctl"}
        responses = [
            "已添加待办",
            {"choices": [{"message": {"tool_calls": [{"id": "a", "function": {
                "name": "todo_manage", "arguments": '{"action":"add","content":"交报告"}',
            }}]}}]},
            "已添加待办",
        ]
        responses[1]["usage"] = {"completion_tokens": 1600}
        sender = mock.Mock(side_effect=responses)
        with (
            mock.patch("app.tools._api_tool_names", return_value=exposed),
            mock.patch("app.api_tool_loop.execute_structured_tool", return_value={"ok": True}) as execute,
        ):
            answer = await run_api_tool_loop(
                sender, {"messages": [{"role": "user", "content": "提醒我交报告"}], "max_tokens": 2000},
                endpoint="fixture-v080", user_text="提醒我交报告",
            )
        tool_count = [len(call.args[0]["tools"]) for call in sender.call_args_list]
        self.assertEqual(tool_count, [4, 4, 4])
        self.assertEqual([call.args[0]["max_tokens"] for call in sender.call_args_list], [2000, 2000, 400])
        self.assertEqual(answer, responses[-1])
        execute.assert_called_once()


class StyleTests(LocalCase):
    def test_config_defaults_and_precedence(self) -> None:
        config = self.base / "brain_config.json"
        self.assertEqual(brain_config.get_brain_config(config)["response_style"], "adaptive")
        slots = {"fast": {"primary": {"provider_id": "codex", "model": "fixture"}}}
        brain_config.save_brain_config({"active_preset": "fixture", "routing_slots": slots}, config_path=config)
        # The unmodified Cockpit routing handler uses the same sanitizer and writer.
        style_update = brain_config._sanitize_routing_slots({"response_style": "detailed"})
        saved = brain_config.save_brain_config({"routing_slots": style_update}, config_path=config)
        self.assertEqual(saved["response_style"], "detailed")
        self.assertEqual(saved["routing_slots"]["fast"]["primary"]["provider_id"], "codex")
        self.assertEqual(saved["active_preset"], "fixture")
        self.assertEqual(resolve_turn_style_policy("还剩多少？", data_dir=self.base).kind, "structured_teaching")
        persona = self.base / "memory" / "persona_model.md"
        persona.parent.mkdir()
        persona.write_text("- **回复风格**：极简\n", encoding="utf-8")
        self.assertEqual(resolve_turn_style_policy("还剩多少？", data_dir=self.base).kind, "brief_action")
        explicit = resolve_turn_style_policy("详细讲讲三极管原理", data_dir=self.base)
        self.assertEqual((explicit.kind, explicit.max_output_tokens), ("structured_teaching", 2000))
        self.assertIn("简洁", explicit.prompt_directive)
        self.assertNotIn("16 行", explicit.prompt_directive)

    def test_brief_structured_and_guided_delivery(self) -> None:
        short = resolve_turn_style_policy("明早提醒我学习二极管", data_dir=self.base)
        self.assertEqual((short.kind, short.max_output_tokens), ("brief_action", 900))
        self.assertEqual(short.shape, "question")
        prose = "\n".join(f"这是第{i}行" for i in range(12))
        self.assertEqual(finalize_channel_delivery(prose, style_policy=short, data_dir=self.base), prose)
        brain_config.save_brain_config({"response_style": "concise"}, config_path=self.base / "brain_config.json")
        guidance = finalize_channel_delivery(prose + "\n→ 下一步：验收", style_policy=short, data_dir=self.base)
        self.assertEqual(guidance, prose + "\n→ 下一步：验收")
        self.assertTrue(guidance.endswith("→ 下一步：验收"))
        teaching = resolve_turn_style_policy("二极管的原理是什么？", data_dir=self.base)
        self.assertTrue(teaching.allow_visual_aid)
        self.assertEqual(teaching.max_output_tokens, 2000)
        for keyword in ("circuit", "flowchart", "card", "https://"):
            self.assertIn(keyword, teaching.prompt_directive)
        guide = resolve_turn_style_policy("企业微信为什么没收到推送？", data_dir=self.base)
        self.assertEqual((guide.kind, guide.max_output_tokens), ("guided_setup", 1400))
        with mock.patch("app.config.build_time_context", return_value="fixed time"):
            from app.config import build_cold_start_prompt
            first, _ = build_cold_start_prompt("普通回执", split_layout=True, api_mode=True)
            second, dynamic = build_cold_start_prompt(teaching.prompt_directive, split_layout=True, api_mode=True)
        self.assertEqual(first.encode("utf-8"), second.encode("utf-8"))
        self.assertIn(teaching.prompt_directive, dynamic)

    def test_production_delivery_does_not_advertise_features_in_an_answer(self) -> None:
        for channel, question in (("desktop", "一句话讲讲印刷里的出血是什么。"),
                                  ("mobile", "学习谱曲，能讲讲什么是弱起吗？")):
            policy = resolve_turn_style_policy(question, channel=channel, data_dir=self.base)
            self.assertTrue(policy.allow_visual_aid)
            body = "这是完整解释。"
            # The retired tip injector was silent in test mode. Exercise delivery without that guard.
            with mock.patch.dict(os.environ, JARVIS_TEST_MODE="0"):
                reply = finalize_channel_delivery(body, channel=channel, data_dir=self.base, style_policy=policy)
            self.assertEqual(str(reply), body)
            self.assertEqual(getattr(reply, "raw_markdown", body), body)
            self.assertFalse((self.base / "memory/.style_hints.json").exists())

    def test_tip_opt_out_is_still_saved_for_rollback_without_erasing_state(self) -> None:
        self.assertTrue(is_hint_opt_out("关闭小提示"))
        self.assertFalse(is_hint_opt_out("帮我解释一下关闭小提示这个选项"))
        path = self.base / "memory/.style_hints.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"visual_aid": 100}', encoding="utf-8")
        self.assertTrue(save_hint_opt_out(self.base))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"visual_aid": 100, "opt_out": True})


class RenderTests(LocalCase):
    def test_pngs_and_offline_reader(self) -> None:
        from PIL import Image

        for kind, raw in (("circuit", _CIRCUIT), ("flowchart", _FLOW), ("card", _CARD)):
            with self.subTest(kind=kind):
                path = render_visual_block(kind, raw, out_dir=self.base)
                self.assertIsNotNone(path)
                data = path.read_bytes()
                self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertGreater(len(data), 2048)
                self.assertLessEqual(len(data), 250 * 1024)
                with Image.open(path) as image:
                    self.assertEqual(image.width, 900)
                    self.assertGreater(image.height, 100)
                    image.verify()

        clean, blocks = extract_visual_blocks(_LESSON)
        self.assertNotIn(_FENCE, clean)
        self.assertEqual([kind for kind, _ in blocks], ["circuit"])
        png = render_visual_block("circuit", _CIRCUIT, out_dir=self.base)
        html = build_study_reader_html(
            "《课程》", _LESSON + "\n\n[权威资料](https://example.org/lesson)\n\n<script>unsafe()</script>",
            [png],
        )
        self.assertIn("data:image/png;base64,", html)
        self.assertIn('href="https://example.org/lesson"', html)
        self.assertIn("&lt;script&gt;unsafe()", html)
        self.assertIn('id="visual-preview"', html)
        self.assertNotIn('<script src=', html)
        output = write_study_reader("课程", _LESSON, [png], out_dir=self.base)
        self.assertIn("data:image/png;base64,", output.read_text(encoding="utf-8"))


    def test_hud_markdown_tags_and_clickable_links(self) -> None:
        from app.hud_widgets import _insert_markdown_text

        widget = mock.Mock()
        widget.index.return_value = "1.0"
        widget.tag_names.return_value = ()
        raw = (
            "# 电路小课\n\n1. **导通**\n\n"
            "| 类型 | 应用 |\n| --- | --- |\n| 二极管 | 整流 |\n\n"
            "[参考](https://example.org/lesson) [不安全](http://example.org/)"
        )
        with mock.patch("app.hud_widgets.webbrowser.open") as browser:
            _insert_markdown_text(widget, raw)
            tags = [call.args[2] for call in widget.insert.call_args_list if len(call.args) > 2]
            self.assertIn(("heading",), tags)
            self.assertIn("bullet", tags)
            self.assertIn("table_heading", tags)
            self.assertIn("table", tags)
            self.assertIn("link", tags)
            click, = [call.args[2] for call in widget.tag_bind.call_args_list if call.args[1] == "<Button-1>"]
            self.assertEqual(click(None), "break")
            browser.assert_called_once_with("https://example.org/lesson")

    def test_wechat_clean_markdown_and_oversized_utf8_paragraphs(self) -> None:
        policy = resolve_turn_style_policy("讲讲原理", data_dir=self.base)
        code = chr(96)
        raw = (
            f'# 二极管\n\n- **导通** 和 {code}Vf{code}\n\n- __方向__\n  - ~~误解~~\n\n- 应用\n\n'
            '[图 & 资料](https://example.org/p?a=1&b="x") [不安全](http://example.org/)\n\n'
            + ("\n\n".join(f"段落{i}：" + "三极管" * 210 for i in range(5)))
            + f"\n\n{_FENCE}card\n{_CARD}\n{_FENCE}"
        )
        result = render_wechat_delivery(raw, policy=policy, disclosure="说明", provenance="——模型", out_dir=self.base)
        self.assertIn("【二极管】\n\n1. 导通 和 Vf\n\n2. 方向\n• 误解\n\n3. 应用", result.plain_text)
        self.assertIn('<a href="https://example.org/p?a=1&amp;b=&quot;x&quot;">图 &amp; 资料</a>', result.plain_text)
        self.assertNotIn("http://", result.plain_text)
        self.assertNotIn("**", result.plain_text)
        self.assertNotIn(code, result.plain_text)
        self.assertEqual(len(result.images), 1)
        self.assertGreater(len(result.chunks), 1)
        for index, chunk in enumerate(result.chunks, 1):
            self.assertLessEqual(len(chunk.encode("utf-8")), 1800)
            self.assertTrue(chunk.startswith(f"({index}/{len(result.chunks)})\n"))
        rejoined = "".join(chunk.split("\n", 1)[1] for chunk in result.chunks)
        self.assertEqual(re.sub(r"\s+", "", rejoined), re.sub(r"\s+", "", result.plain_text))
        self.assertTrue(result.chunks[-1].endswith("说明\n——模型"))


class FakeWeCom:
    def __init__(self) -> None:
        self.parts: list[tuple[str, str | bytes]] = []
        self.image_sent = Event()

    def push(self, tenant: dict, text: str, attachment: Path | None = None) -> bool:
        if attachment is not None:
            raise AssertionError("Use the image-only send path for separate attachments")
        self.parts.append(("text", text))
        return True

    def push_image_only(self, tenant: dict, path: Path) -> bool:
        self.parts.append(("image", path.read_bytes()))
        self.image_sent.set()
        return True


class RelayTests(LocalCase):
    def setUp(self) -> None:
        super().setUp()
        self.desktop = self.base / "desktop"
        identity = ensure_agent_identity(self.desktop)
        self.cloud = self.base / "cloud"
        self.tenant = cloud_peer_hub.upsert_tenant({
            "slot": "desk", "instance_id": identity["instance_id"], "pubkey_hex": identity["pubkey_hex"],
            "agent_name": "Fixture", "owner_userid": "owner", "wecom_corp_id": "fixture-corp",
            "wecom_agent_id": "2", "wecom_secret": "fixture-secret", "wecom_token": "fixture-token",
            "wecom_aes_key": base64.b64encode(bytes(range(32))).decode().rstrip("="),
        }, data_dir=self.cloud)
        self.offline = mock.Mock(side_effect=AssertionError("Scheduled delivery must not call a model"))
        self.wecom = FakeWeCom()
        self.hub = cloud_peer_hub.PeerHub(self.cloud, env={}, wecom=self.wecom, offline=self.offline, poll_timeout=0)
        self.addCleanup(self.hub.close)
        self.client = SimpleNamespace(post=self.post)

    def dispatch(self, route: str, payload: dict, *, data_dir: Path | None = None):
        from app.relay_test_support import relay_wire
        raw, decode = relay_wire(self.hub, route, payload, data_dir or self.desktop)
        headers = sign_peer_http_request("POST", route, raw, data_dir=data_dir or self.desktop)
        handler = SimpleNamespace(path=route, headers={"Content-Length": str(len(raw)), **headers},
                                  rfile=io.BytesIO(raw), _send_json=mock.Mock())
        self.assertTrue(self.hub.dispatch(handler, "POST", route))
        return decode(*handler._send_json.call_args.args)

    def post(self, route: str, payload: dict, *, timeout=0):
        from app.peer_bridge import PeerRelayError

        code, result = self.dispatch(route, payload)
        if code >= 400:
            raise PeerRelayError(code, result["error"])
        return result

    def test_reply_and_push_preserve_order_validate_image_and_auth(self) -> None:
        png = render_visual_block("circuit", _CIRCUIT, out_dir=self.base)
        image = encode_image(png)
        self.assertGreater(len(image["data_b64"]), 16 * 1024)
        self.hub._ensure()
        task_id = self.hub._owners.enqueue(self.tenant, {"MsgType": "text", "MsgId": "fixture", "Content": "配张图"})
        route = "/api/tenant/reply"
        chunks = ["第一段", "第二段"]
        self.assertEqual(self.dispatch(route, {
            "task_id": task_id, "chunks": chunks, "images": [{**image, "name": "../diagram.png"}],
        })[0], 400)
        data = {"task_id": task_id, "chunks": chunks, "images": [image]}
        self.assertEqual(self.dispatch(route, data, data_dir=self.base / "unknown")[0], 403)
        self.assertTrue(self.post(route, data)["wecom_delivered"])
        self.assertEqual(self.wecom.parts, [("text", chunks[0]), ("text", chunks[1]), ("image", png.read_bytes())])
        self.assertEqual(self.dispatch(route, data)[0], 404)
        self.assertTrue(self.post("/api/tenant/push", {"chunks": chunks, "image": image})["pushed"])
        self.assertEqual(self.wecom.parts[:3], self.wecom.parts[3:])
        self.offline.assert_not_called()

    def test_cloud_fires_without_desktop_and_receipt_prevents_catchup(self) -> None:
        clock = datetime.now()
        due = clock.replace(second=0, microsecond=0) + timedelta(minutes=5)
        cadence = cron_plans.WEEKDAYS[due.weekday()]
        plan = cron_plans.add_plan("定时硬件课", f"{cadence}@{due:%H:%M}", "agent_prompt", "讲二极管",
                                  start_date=due.date().isoformat(), data_dir=self.desktop)
        orch = mock.Mock()
        orch._any_busy.return_value = False
        orch.submit.side_effect = lambda prompt, done, fail, **kwargs: done(_LESSON + "\n[PLAN_PROGRESS: 二极管基础]")
        with mock.patch("app.plan_scheduler.is_skill_lit", return_value=True):
            self.assertEqual(plan_scheduler.prebake_upcoming_plans(orch, lambda: False, data_dir=self.desktop,
                                                               now=clock, client=self.client), 1)
        orch.submit.assert_called_once()
        self.assertTrue(outbox_sync.has_delegated_occurrence(plan["id"], due.date().isoformat(), data_dir=self.desktop))
        self.assertFalse(self.wecom.parts)

        # Move the already-staged occurrence to a short real deadline, leaving the desktop idle.
        deadline = time.time() + 0.25
        dispatcher = self.hub._outbox
        with dispatcher._changed:
            with self.hub._db(write=True) as db:
                db.execute("UPDATE tenant_outbox SET due_ts=?", (deadline,))
            dispatcher._changed.notify()
        self.assertTrue(self.wecom.image_sent.wait(4))
        self.assertGreaterEqual(time.time(), deadline)
        self.assertEqual([kind for kind, _ in self.wecom.parts], ["text", "image"])
        expires = time.monotonic() + 4
        while not self.post("/api/tenant/outbox/receipts", {})["receipts"]:
            self.assertLess(time.monotonic(), expires)
            time.sleep(0.01)

        with (
            mock.patch("app.plan_scheduler.is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch("scripts.remind_ctl.tick_due_reminders"),
            mock.patch("scripts.notify_wechat.send_wechat") as text_push,
            mock.patch("scripts.notify_wechat.send_wechat_delivery") as rich_push,
        ):
            for _ in range(2):
                plan_scheduler.tick_local_plans(orch, lambda: False, now=due, data_dir=self.desktop, outbox_client=self.client)
        text_push.assert_not_called()
        rich_push.assert_not_called()
        orch.submit.assert_called_once()
        stored, = cron_plans.list_plans(self.desktop)
        self.assertEqual((stored["last_run_date"], stored["step_count"], stored["progress"]),
                         (due.date().isoformat(), 1, "二极管基础"))
        notification, = drain_bg_notifications(data_dir=self.desktop)
        self.assertTrue(Path(notification["images"][0]).is_file())
        self.offline.assert_not_called()


    def test_static_handoff_is_bounded_deduplicated_and_cancelled_when_desktop_returns(self):
        now = datetime.now()
        due = now.replace(second=0, microsecond=0) + timedelta(minutes=10)
        plan = cron_plans.add_plan("Clock", f"daily@{due:%H:%M}", "static_remind", "fixture",
                                   start_date=due.date().isoformat(), data_dir=self.desktop)
        outbox_sync.sync_outbox_receipts(data_dir=self.desktop, now=now, client=self.client)
        inputs = dict(data_dir=self.desktop, now=now, client=self.client, idle=lambda: False)
        self.assertEqual(plan_scheduler.prebake_upcoming_plans(None, lambda: False, **inputs), 7)
        self.assertEqual(plan_scheduler.prebake_upcoming_plans(None, lambda: False, **inputs), 0)
        dispatcher = self.hub._outbox
        with dispatcher._changed:
            for day in range(3):
                row = dispatcher._claim((due + timedelta(days=day)).timestamp() + 1)
                self.assertEqual(row["due_key"], (due + timedelta(days=day)).date().isoformat())
                dispatcher._send(row)
        self.assertEqual(len(self.wecom.parts), 3)
        self.assertEqual(dispatcher.health(), {"queued": 4, "accepted": 3, "unconfirmed": 0})
        reconnect = due + timedelta(days=2)
        outbox_sync.sync_outbox_receipts(data_dir=self.desktop, now=reconnect, client=self.client)
        self.assertIsNone(outbox_sync.claim_local_occurrence(plan["id"], reconnect, data_dir=self.desktop))
        cron_plans.set_plan_enabled(plan["id"], False, data_dir=self.desktop)
        outbox_sync.flush_plan_cancellations(data_dir=self.desktop, client=self.client)
        self.assertIsNone(dispatcher._claim((due + timedelta(days=8)).timestamp()))
        self.offline.assert_not_called()

    def test_only_first_token_failure_requeues_the_message(self):
        from scripts.cloud_peer_wecom import TokenUnavailable
        dispatcher = self.hub._outbox
        due = time.time() + 600
        payload = {"plan_id": "x", "item_id": "m", "due_key": "today", "rev": 3, "due_ts": due,
                   "chunks": ["part1", "part2"]}
        self.post("/api/tenant/outbox/upsert", payload)
        self.wecom.push = mock.Mock(side_effect=[TokenUnavailable(), True, TokenUnavailable()])
        with dispatcher._changed, mock.patch("scripts.cloud_peer_outbox.time.time", return_value=due):
            dispatcher._send(dispatcher._claim(due))
            self.assertIsNone(dispatcher._claim(due + 59))
            dispatcher._send(dispatcher._claim(due + 60))
            self.assertIsNone(dispatcher._claim(due + 5000))
        self.assertEqual([c.args[1] for c in self.wecom.push.call_args_list], ["part1", "part1", "part2"])
        result = self.post("/api/tenant/outbox/receipts", {})
        self.assertEqual(result["issues"][0]["status"], "uncertain")
        self.assertFalse(result["receipts"])

    def test_direct_push_only_marks_a_preflight_as_retryable(self):
        from scripts.cloud_peer_wecom import TokenUnavailable
        self.wecom.push = mock.Mock(side_effect=[TokenUnavailable(), TimeoutError(), True, TokenUnavailable()])
        route = "/api/tenant/push"
        self.assertTrue(self.post(route, {"body": "first"})["not_submitted"])
        for payload in ({"body": "second"}, {"chunks": ["A", "B"]}):
            result = self.post(route, payload)
            self.assertFalse(result["pushed"])
            self.assertNotIn("not_submitted", result)

    def test_cloud_failed_delivery_reports_issue_without_commit_or_local_replay(self):
        from core.bg_tasks import drain_bg_notifications

        now = datetime.now()
        due = now.replace(second=0, microsecond=0) + timedelta(minutes=5)
        plan = cron_plans.add_plan("Demo", f"daily@{due:%H:%M}", "static_remind", "fixture",
                                   start_date=due.date().isoformat(), data_dir=self.desktop)
        self.wecom.push = mock.Mock(return_value=False)
        self.assertEqual(plan_scheduler.prebake_upcoming_plans(None, lambda: False, data_dir=self.desktop,
                                                           now=now, client=self.client), 1)
        dispatcher = self.hub._outbox
        with dispatcher._changed:
            row = dispatcher._claim(due.timestamp() + 1)
            dispatcher._send(row)
        for _ in range(2):
            self.assertFalse(outbox_sync.sync_outbox_receipts(data_dir=self.desktop, now=due, client=self.client))
            self.assertIsNone(outbox_sync.claim_local_occurrence(plan["id"], due, data_dir=self.desktop))
        self.wecom.push.assert_called_once()
        self.assertEqual(cron_plans.list_plans(self.desktop)[0]["last_run_date"], "")
        notices = drain_bg_notifications(data_dir=self.desktop)
        self.assertEqual(len(notices), 1)
        self.assertIn("未能确认", notices[0]["text"])
        self.assertIn("fixture", notices[0]["text"])
        self.offline.assert_not_called()

    def test_relay_resumes_pending_after_restart_and_enforces_pending_cap(self) -> None:
        due = time.time() + 300
        first = {"item_id": "first", "plan_id": "first-plan", "due_key": "fixture", "due_ts": due,
                 "rev": 1, "title": "Reminder", "chunks": ["Prepared reminder"], "progress": ""}
        route = "/api/tenant/outbox/upsert"
        self.assertEqual(self.post(route, first)["status"], "pending")
        self.assertEqual(self.post(route, first)["status"], "pending")
        self.assertEqual(self.dispatch(route, {**first, "rev": 0})[0], 409)
        for index in range(7):
            payload = {**first, "item_id": f"later-{index}", "plan_id": f"later-plan-{index}"}
            self.assertEqual(self.post(route, payload)["status"], "pending")
        self.assertEqual(self.dispatch(route, {**first, "item_id": "overflow", "plan_id": "overflow-plan"})[0], 429)
        self.hub.close()
        with self.hub._db(write=True) as db:
            db.execute("UPDATE tenant_outbox SET due_ts=? WHERE item_id='first'", (time.time() + 0.2,))
        restarted = cloud_peer_hub.PeerHub(self.cloud, env={}, wecom=self.wecom, offline=self.offline)
        self.addCleanup(restarted.close)
        restarted.resume_outbox()
        expires = time.monotonic() + 3
        while not self.wecom.parts:
            self.assertLess(time.monotonic(), expires)
            time.sleep(0.01)
        self.assertEqual(self.wecom.parts, [("text", "Prepared reminder")])
        self.offline.assert_not_called()

    def test_defer_cancels_the_staged_occurrence_and_rejects_late_upsert(self) -> None:
        clock = datetime.now()
        due = clock + timedelta(minutes=15)
        plan = cron_plans.add_plan("定时提醒", f"daily@{due:%H:%M}", "static_remind", "读书",
                                  start_date=due.date().isoformat(), data_dir=self.desktop)
        relay = mock.Mock(wraps=self.client)
        relay.post.side_effect = self.post
        self.assertEqual(plan_scheduler.prebake_upcoming_plans(None, lambda: False, data_dir=self.desktop,
                                                           now=clock, client=relay), 1)
        sent = next(call.args[1] for call in relay.post.call_args_list if call.args[0].endswith("upsert"))
        cron_plans.defer_plan(plan["id"], today=due.date(), data_dir=self.desktop)
        outbox_sync.flush_plan_cancellations(data_dir=self.desktop, client=self.client)
        self.assertFalse(outbox_sync.has_delegated_occurrence(plan["id"], sent["due_key"], data_dir=self.desktop))
        self.assertEqual(self.dispatch("/api/tenant/outbox/upsert", sent)[0], 409)
        self.assertEqual(self.wecom.parts, [])
        self.offline.assert_not_called()


if __name__ == "__main__":
    unittest.main()
