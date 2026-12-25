"""Synthetic, offline checks of identity across live sessions and standby transports."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app import agy_warm_pool, backends, config, http_providers, runners
from app.context_ledger import ContextLedger
from app.router import RouteDecision
from app.turn_control import ORIGIN, Origin
from core.identity import update_agent_profile
from core.peer_protocol import make_peer_card
from core.persona import compile_persona, customize_persona
from scripts import cloud_node, cloud_peer_wecom
from scripts.cloud_peer_hub import PeerHub


class RuntimeIdentityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.data), "JARVIS_ENV_FILE": "",
            "JARVIS_LANG": "zh-CN", "JARVIS_IDENTITY_ANCHOR_PATH": "",
        }))
        self.runtime = self.data / "runtime"
        self.runtime.mkdir()
        self.original = update_agent_profile(agent_name="晴舟", owner_title="用户甲")
        self.enterContext(patch.multiple(
            backends, _find_agy_exe=Mock(return_value="agy"), _find_codex_cmd=Mock(return_value=["codex"]),
            _resolve_active_ring0_guard=Mock(return_value=None), _active_creator_prompt_block=Mock(return_value=""),
            resolve_working_proxy_env=Mock(return_value={}), build_sanitized_agent_env=Mock(return_value={}),
            append_blackbox=Mock(),
        ))
        self.enterContext(patch.multiple(
            runners, ensure_butler_runtime_isolated=Mock(return_value=self.runtime), refresh_windows_path_env=Mock(),
            _prepend_python_dir_to_env=Mock(), _reconcile_route_with_catalog=Mock(side_effect=lambda r: r),
        ))
        self.enterContext(patch.object(config, "render_tool_schema", return_value=""))
        self.enterContext(patch.object(config, "build_time_context", return_value=""))

    def assert_private(self, text):
        for key in ("instance_id", "pubkey_hex", "short_id", "name_revision"):
            self.assertNotIn(self.original[key], text)
        self.assertNotIn("previous_names", text)

    def test_onboarding_mirrors_cannot_override_current_name(self):
        path = self.data / "memory/profile.md"
        old = "- 管家名字：晴舟\n- Butler Name: Old Name\n- 偏好称呼：Old Title\n- 行程：测试行程"
        path.write_text(old, encoding="utf-8")
        update_agent_profile(agent_name="云杉")
        for api in (False, True):
            prompt = config.build_cold_start_prompt("Hello", include_agents=False, api_mode=api)
            self.assertNotIn("晴舟", prompt)
            self.assertNotIn("Old Name", prompt)
            self.assertNotIn("Old Title", prompt)
            self.assertIn("测试行程", prompt)
        self.assertEqual(path.read_text(encoding="utf-8"), old)

    def test_bilingual_role_and_unchanged_cross_channel_history(self):
        ledger = ContextLedger(self.data / "turns.db")
        self.addCleanup(ledger.close)
        ledger.append_turn(origin="local", channel="desktop", engine="agy", model="first",
                           user_text="晴舟，预算 630，保留草稿", assistant_text="已留草稿")
        before = ledger.get_turns_since(0)
        session = compile_persona()
        update_agent_profile(agent_name="Nova{x}")
        self.assertEqual(session.session_hash, compile_persona().session_hash)
        self.assertNotEqual(session.sha256, compile_persona().sha256)
        for language in ("zh-CN", "en"):
            role = compile_persona(lang=language).text
            self.assertIn("Nova{x}", role)
            self.assertIn("Jarvis", role)
            self.assertIn("用户甲", role)
            self.assertNotIn("晴舟", role)
            self.assert_private(role)
        mobile, _ = ledger.build_seed_context("mobile")
        self.assertIn("Nova{x}：已留草稿", mobile)
        self.assertIn("晴舟，预算 630，保留草稿", mobile)
        self.assertEqual(before, ledger.get_turns_since(0))
        customize_persona("set", warmth="warm")
        self.assertNotEqual(session.session_hash, compile_persona().session_hash)

    def test_desktop_and_wechat_label_the_reply_before_the_next_hud_poll(self):
        from app.jarvis_hud import JarvisHUD
        hud = object.__new__(JarvisHUD)
        hud._agent_profile = self.original
        hud._last_route_tag, hud._visible, hud._bubbles = "test", False, []
        hud._orb_mode, hud._dismiss_startup_actions, hud._add_bubble = Mock(), Mock(), Mock()
        update_agent_profile(agent_name="新舟")
        hud._on_reply_done("已留草稿")
        self.assertIn("新舟", hud._add_bubble.call_args.args[2])
        hud._mirror_mobile_bubbles("继续", "已继续", from_phone=True)
        self.assertIn("新舟", hud._bubbles[-1].meta)
        update_agent_profile(agent_name="新岸")
        hud._mirror_mobile_bubbles("继续", "已继续", from_phone=True)
        self.assertIn("新舟", hud._bubbles[-3].meta)
        self.assertIn("新岸", hud._bubbles[-1].meta)

    def test_only_explicit_owner_vocatives_get_a_private_name_free_cue(self):
        from app.style.policy import resolve_turn_style_policy
        update_agent_profile(agent_name="新舟")
        with patch("app.style.policy._preferred_style", return_value="adaptive"):
            for channel in ("desktop", "mobile"):
                cue = resolve_turn_style_policy("晴舟，你还在吗", channel=channel).prompt_directive
                self.assertIn("旧称", cue)
                self.assertNotIn("晴舟", cue)
            for text in ("晴舟项目", "晴舟：转发内容", "Jarvis OS", "引用「晴舟，你还在吗」", "新舟，你还在吗"):
                self.assertFalse(resolve_turn_style_policy(text).prompt_directive)
            self.assertFalse(resolve_turn_style_policy("晴舟，你还在吗", may_rewrite=False).prompt_directive)
            with patch("core.addressing.list_peer_target_aliases", return_value=("晴舟",)):
                self.assertFalse(resolve_turn_style_policy("晴舟，你还在吗").prompt_directive)

    async def test_one_warm_process_across_rename(self):
        from app.test_sprint2_multimodal_and_pool import _FakeAgyProcess, _agy_result

        runner = runners.AgyRunner(enable_warm_pool_in_test=True)
        route = RouteDecision("agy", "fixture", "low", "example", "desktop")
        process = _FakeAgyProcess("one", [[_agy_result("one", reply)] for reply in ("草稿", "继续")])
        process.stdin.close.side_effect = process.kill
        with (patch.object(agy_warm_pool, "WinJobProcessGuard"),
              patch.object(asyncio, "create_subprocess_exec", return_value=process) as launch):
            try:
                await runner.ask("留草稿", route, [], [], game_checked=True)
                instructions = (self.runtime / "AGENTS.md").read_text(encoding="utf-8")
                update_agent_profile(agent_name="新舟")
                self.assertEqual(runner.warm_conversation_id(route), "one")
                await runner.ask("接着做", route, [], [], game_checked=True)
                launch.assert_awaited_once()
                self.assertEqual(len(process.payloads), 2)
                first, second = (p["message"]["content"][0]["text"] for p in process.payloads)
                self.assertIn("晴舟", first)
                self.assertIn("新舟", second)
                self.assertNotIn("晴舟", second + instructions)
                self.assertIn("model=fixture", second)
                self.assertIn("Jarvis", instructions)
                self.assert_private(second + instructions)
            finally:
                await runner.destroy("done")

    async def test_codex_keeps_dialogue_on_rename_and_respects_instance_boundary(self):
        runner = runners.CodexRunner()
        route = RouteDecision("codex", "fixture", "low", "example", "mobile")
        with patch.object(runner, "_run_exec", return_value="已留草稿") as run:
            await runner.ask("每份 63 元", route, [], [], game_checked=True)
            update_agent_profile(agent_name="新舟")
            await runner.ask("再加一份", route, [], [], game_checked=True)
            cmd, prompt = run.await_args.args[:2]
            role = next(item for item in cmd if item.startswith("developer_instructions="))
            self.assertIn("新舟", role)
            self.assertNotIn("晴舟", role)
            self.assert_private(role + prompt)
            self.assertIn("每份 63 元", prompt)
            self.assertIn("新舟：已留草稿", prompt)
            with patch.dict(os.environ, {"JARVIS_DATA_DIR": str(self.data / "other")}):
                update_agent_profile(agent_name="新舟")
                await runner.ask("新任务", route, [], [], game_checked=True)
                self.assertNotIn("每份 63 元", run.await_args.args[1])

    async def test_api_requests_get_live_role_while_history_stays_verbatim(self):
        for protocol in ("gemini", "openai", "openai_responses", "anthropic"):
            runner = http_providers.CustomApiRunner("fixture")
            route = RouteDecision("fixture", "test-model", "low", "test", "mobile")
            spec = dict(protocol=protocol, api_key="mock", model=route.model, name="fixture",
                        base_url="https://example.invalid/v1", use_proxy="direct")
            with (self.subTest(protocol=protocol), patch.object(runner, "_resolve_runtime_spec", return_value=spec),
                  patch.object(http_providers, "run_api_tool_loop", return_value="保留草稿") as send):
                update_agent_profile(agent_name="晴舟")
                await runner.ask("晴舟，预算 630", route, [], [])
                update_agent_profile(agent_name="新舟")
                await runner.ask("继续", route, [], [])
                request = send.await_args.args[1]
                role = (request["messages"][0]["content"] if protocol == "openai" else
                        request.get("instructions") or request.get("system") or request["systemInstruction"]["parts"][0]["text"])
                self.assertIn("新舟", role)
                self.assertNotIn("晴舟", role)
                wire = json.dumps(request, ensure_ascii=False)
                self.assertIn("晴舟，预算 630", wire)
                self.assertIn("model=test-model", wire)
                self.assert_private(wire)
                await runner.ask("改预算", route, [], [], recent_handoff="预算改为 710")
                await runner.ask("再继续", route, [], [])
                self.assertNotIn("预算 630", str(send.await_args.args[1]))
                self.assertEqual(send.await_count, 4)

    async def test_api_origin_isolation_and_ledger_handoff(self):
        infer = AsyncMock(return_value=SimpleNamespace(text="已留草稿"))
        policy = SimpleNamespace(watergate=SimpleNamespace(infer_async=infer))
        runner = runners.OpenAIWatergateRunner(lambda: policy)
        route = RouteDecision("watergate", "test-model", "low", "test", "mobile")
        initial = ORIGIN.set(Origin("desktop"))
        try:
            await runner.ask("桌面单独内容", route, [], [])
            update_agent_profile(agent_name="新舟")
            await runner.ask("接着做", route, [], [])
            self.assertIn("桌面单独内容", infer.await_args.kwargs["user_message"])
            self.assertIn("新舟", infer.await_args.kwargs["system_instruction"])
            ORIGIN.set(Origin("wechat/test"))
            await runner.ask("手机接手", route, [], [])
            self.assertNotIn("桌面单独内容", infer.await_args.kwargs["user_message"])
            await runner.ask("接着做", route, [], [], recent_handoff="共享草稿")
            self.assertIn("共享草稿", str(infer.await_args.kwargs))
        finally:
            ORIGIN.reset(initial)

    async def test_domestic_api_rename_and_reconfigured_endpoint(self):
        runner = runners.DomesticOpenAIRunner()
        route = RouteDecision("domestic", "test-model", "low", "test", "desktop")
        with (patch.object(runners, "get_setting", side_effect=["mock", "https://first.invalid"] * 2 +
                           ["mock", "https://second.invalid"]),
              patch.object(runners, "run_api_tool_loop", return_value="已留草稿") as send):
            await runner.ask("预算 630", route, [], [])
            update_agent_profile(agent_name="新舟")
            await runner.ask("接着做", route, [], [])
            messages = send.await_args.args[1]["messages"]
            self.assertIn("新舟", messages[0]["content"])
            self.assertEqual(messages[1]["content"], "预算 630")
            await runner.ask("新任务", route, [], [])
            self.assertNotIn("预算 630", str(send.await_args.args[1]))

    def test_primary_uses_only_the_signed_bound_name_and_member_has_its_own(self):
        hub = object.__new__(PeerHub)
        hub.data_dir = self.data / "relay"
        hub._primary = Mock(return_value=self.original["instance_id"])
        hub._card = Mock(return_value=make_peer_card())
        with (patch.object(cloud_node, "_CLOUD_RELAY", hub), patch.object(cloud_node, "_primary_vault", return_value=None),
              patch("scripts.cloud_peer_hub.list_tenants", return_value=[]),
              patch.object(cloud_node, "load_dotenv"), patch.object(cloud_node, "get_agent_display_name", return_value="宿主"),
              patch.object(cloud_node.cloud_standby_brain, "answer_cloud_standby", return_value=("ok", None)) as answer):
            self.assertTrue(cloud_node._is_full_wake_command("启动满血晴舟"))
            update_agent_profile(agent_name="新舟")
            hub._card.return_value = make_peer_card()
            self.assertTrue(cloud_node._is_full_wake_command("启动满血新舟"))
            self.assertFalse(cloud_node._is_full_wake_command("启动满血晴舟"))
            self.assertEqual(cloud_node._cloud_deepseek_fallback("接着做"), "ok")
            prompt = answer.call_args.args[0][0]["content"]
            self.assertIn("新舟", prompt)
            self.assertNotIn("宿主", prompt)
            self.assert_private(prompt)
            hub._card.return_value["agent_name"] = "伪造"
            self.assertFalse(hub.primary_agent_name())
        with patch.object(cloud_peer_wecom, "DomesticChatTransport") as transport:
            transport.return_value.call.return_value = SimpleNamespace(text="ok")
            cloud_peer_wecom.isolated_offline({}, dict(agent_name="舟乙", offline_api_key="mock",
                                                        offline_base_url="https://example.invalid"), "接着做", [])
            prompt = transport.return_value.call.call_args.kwargs["system_instruction"]
            self.assertIn("舟乙", prompt)
            self.assertNotIn("新舟", prompt)
            self.assertNotIn("用户甲", prompt)
            self.assert_private(prompt)
