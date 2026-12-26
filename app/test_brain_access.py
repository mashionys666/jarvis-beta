"""End-to-end transport pins with real routing, fake credentials and a captured HTTP wire."""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener

from app import backends, brain_config as bc, model_sync, router, semantic_router
from app import test_subscription_fallback as harness
from app.brain_access import AccessError, requested_access
from core import api_catalog
from scripts import cloud_node


class AccessTests(unittest.TestCase):
    def setUp(self):
        resolve = backends.CustomApiRunner._resolve_runtime_spec
        self.host = h = harness.InteractiveHandoff()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.ask = h.ask
        h.intent.side_effect = semantic_router.classify_turn_intent
        h.cli.return_value = "subscription-answer"
        self.enterContext(patch.object(backends.CustomApiRunner, "_resolve_runtime_spec", resolve))
        self.enterContext(patch.object(bc, "load_dotenv"))
        self.enterContext(patch.dict(os.environ, OPENAI_API_KEY="", OPENAI_BOUNTY_API_KEY="",
                                     OPENAI_BASE_URL="", GEMINI_API_KEY=""))
        self.cfg = bc.get_brain_config()
        self.env = {"OPENAI_API_KEY": "fixture-token", "GEMINI_API_KEY": "test-gem"}
        self.enterContext(patch.object(bc, "read_dotenv_map", return_value=self.env))
        self.available = {"fixture-token": ["gpt-6.3", "gpt-6.30", "gpt-8.1-copper"],
                          "test-gem": ["gemini-14-iris"]}
        self.enterContext(patch.object(api_catalog, "available",
                                      side_effect=lambda _, key, *a: self.available.get(key, [])))
        self.enterContext(patch.object(model_sync, "cli_models", side_effect=lambda p, **kw:
            ["gpt-6.3-orbit", "gpt-8.1-copper"] if p == "codex" else ["Gemini 14 Iris (Medium)"]))
        self.enterContext(patch.object(bc, "inspect_agy_status", return_value={"logged_in": True}))
        self.desktop = h.orch._channels["desktop"]
        self.mobile = h.orch._channels["mobile"]

    def relay(self):
        cp = bc._sanitize_custom_provider(dict(id="test-bridge", name="研发中转", aliases=["alpha"],
            models=["gpt-6.3", "gpt-72.5-jade"], base_url="https://relay.invalid/v1",
            api_key="fixture-relay", protocol="openai"))
        self.cfg["custom_providers"].append(cp)
        return cp

    def test_followup_wire_roundtrip_and_context(self):
        self.host.select("openai")
        self.ask("记住项目代号 OX13")
        self.host.intent.reset_mock()
        receipt = self.ask("切GPT6.3api")
        self.assertIn("API", receipt)
        self.assertIn("gpt-6.3", receipt)
        self.host.intent.assert_not_called()
        self.assertFalse(self.host.requests)
        self.assertIn("API", self.ask("现在用的是订阅还是API？"))
        self.assertFalse(self.host.requests)
        self.assertIn("answer-1", self.ask("继续"))
        url, body = self.host.requests[0]
        self.assertEqual(url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(json.loads(body)["model"], "gpt-6.3")
        self.assertIn("OX13", body)
        self.assertEqual(self.host.wire.open.call_args.args[0].get_header("Authorization"), "Bearer fixture-token")
        self.assertGreater(self.host.policy.ledger.get_month_spend_usd("openai"), 0)
        self.assertIn("订阅", self.ask("切回订阅"))
        self.assertIn("subscription-answer", self.ask("下一步呢"))
        args, kwargs = self.host.cli.await_args
        self.assertEqual((args[1].provider, args[1].model), ("codex", "gpt-6.3-orbit"))
        self.assertIn("answer-1", kwargs["recent_handoff"])
        self.assertEqual(len(self.host.requests), 1)
        self.ask("切回自动")
        self.assertIsNone(self.desktop.access_route)

    def test_custom_and_ambiguity(self):
        relay = self.relay()
        result = self.ask("切GPT6.3api")
        self.assertIn("研发中转", result)
        self.assertIn("OpenAI", result)
        self.assertIsNone(self.desktop.access_route)
        self.assertFalse(self.host.requests)
        self.assertIn("研发中转", self.ask("切 研发中转 GPT6.3 API"))
        self.ask("帮我汇总")
        self.assertEqual(self.host.requests[0][0], "https://relay.invalid/v1/chat/completions")
        self.assertEqual(self.host.wire.open.call_args.args[0].get_header("Authorization"), "Bearer fixture-relay")
        relay["api_key"] = "different"
        self.assertIn("变更", self.ask("请继续"))
        self.assertEqual(len(self.host.requests), 1)
        self.assertNotIn("different", self.ask("/status"))

    def test_mobile_is_separate_and_compound_task_is_preserved(self):
        self.relay()
        self.ask("切ＧＰＴ７２．５ＡＰＩ，然后按原样写下 Q4，保留引号。", "mobile")
        self.assertIsNone(self.desktop.access_route)
        self.assertEqual(self.mobile.access_route.model, "gpt-72.5-jade")
        self.assertEqual(len(self.host.requests), 1)
        body = json.loads(self.host.requests[0][1])
        self.assertIn("按原样写下 Q4，保留引号。", body["messages"][-1]["content"])
        self.assertIn("API", self.ask("/status", "mobile"))
        self.assertFalse(self.host.cli.called)

    def test_no_silent_remap_or_automatic_charges(self):
        self.ask("切 GPT6.3 订阅")
        route = self.desktop.access_route
        for command in ("切 GPT6.31 API", "切 GPT9.9 API"):
            self.assertIn("保留原设置", self.ask(command))
            self.assertIs(route, self.desktop.access_route)
        self.host.cli.side_effect = harness.SubscriptionRejected(harness.FailureSignal("quota", 10))
        self.ask("后续任务")
        self.assertFalse(self.host.requests)
        self.host.auth.return_value["auth_mode"] = "apikey"
        self.assertIn("未改用 API", self.ask("再试一次"))
        self.assertEqual(self.host.cli.await_count, 1)
        self.assertFalse(self.host.requests)

    def test_one_turn_and_game_mode(self):
        self.ask("切 GPT6.3 订阅")
        with patch.object(backends, "is_fullscreen_or_game_active", return_value=(True, "fixture")):
            self.assertIn("answer-1", self.ask("这次用 GPT8.1 API，比较方案"))
            self.assertEqual(json.loads(self.host.requests[0][1])["model"], "gpt-8.1-copper")
            self.assertIn("全屏", self.ask("继续"))
        self.assertIn("subscription-answer", self.ask("继续"))
        self.assertFalse(self.desktop.access_route.fallbacks)
        self.assertEqual(len(self.host.requests), 1)

    def test_budget_and_revoked_inventory(self):
        self.ask("切 GPT6.3 API")
        with patch.object(self.host.policy.ledger, "can_spend", return_value=(False, 10)):
            self.assertIn("预算", self.ask("试试"))
        self.available["fixture-token"] = ["gpt-6.30"]
        self.assertIn("变更", self.ask("换个思路"))
        self.assertFalse(self.host.requests)
        self.assertFalse(self.host.cli.called)

    def test_wechat_voice_and_google_protocol_offline(self):
        path = self.host.root / "voice.amr"
        path.write_bytes(b"sample")
        done, out = threading.Event(), []
        with (patch("app.voice_stt.transcribe_turn_audio", return_value=["切 G P T 6 点 3 A P I"]),
              patch.object(backends, "can_route_native_audio", return_value=True)):
            self.host.orch.submit("", lambda m: (out.append(m), done.set()), lambda e: done.set(), [path],
                                  voice_without_transcript=True, channel="mobile")
            self.assertTrue(done.wait(6))
        self.assertIn("gpt-6.3", out[0])
        self.assertFalse(self.host.requests)
        self.ask("切 Gemini 14 API", "mobile")
        self.ask("继续", "mobile")
        self.assertIn("/models/gemini-14-iris:", self.host.requests[0][0])
        self.assertIn("订阅", self.ask("切回订阅", "mobile"))
        self.assertEqual(self.mobile.access_route.provider, "agy")

    def test_account_command_from_wechat_preserves_staged_attachment(self):
        from app.test_turn_updates import Interactive
        gw = Interactive()
        self.addCleanup(gw.doCleanups)
        gw.ctx, gw.base = self.host, self.host.root
        gw.gateway()
        c = cloud_node
        basket = c._WECOM_STAGE.setdefault("person", c._StageBasket())
        basket.items.append({"name": "draft.txt", "ext": ".txt", "raw_bytes": b"fixture"})
        with patch.object(c, "_attach_pending_mail_hint", side_effect=AssertionError("no mail")):
            gw.message("voice", Recognition="切 GPT六点三 的 API")
            self.assertIn("gpt-6.3", gw.outbound.call_args.args[-1])
            self.assertEqual(self.mobile.access_route.provider, "watergate_openai")
            gw.message("text", Content="切回订阅")
            self.assertIn("订阅", gw.outbound.call_args.args[-1])
        self.assertEqual(self.mobile.access_route.provider, "codex")
        self.assertIsNone(self.desktop.access_route)
        self.assertEqual(len(basket.items), 1)
        self.assertFalse(self.host.requests)
        self.assertFalse(self.host.cli.called)

    def test_actual_relay_http_and_no_second_call_after_one_turn(self):
        received = []

        class Relay(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers["Authorization"], request["model"]))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"choices": [{"message": {"role": "assistant", "content": "relay-ok"},
                                                          "finish_reason": "stop"}]}).encode())

        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Relay))
        worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        cp = self.relay()
        cp["base_url"] = f"http://127.0.0.1:{server.server_port}/v1"
        with patch.object(bc, "build_smart_openers", return_value=[build_opener(ProxyHandler({}))]):
            self.assertIn("relay-ok", self.ask("这次用 GPT72.5 API，给我个建议"))
            self.assertIsNone(self.desktop.access_route)
            self.assertIn("subscription-answer", self.ask("继续"))
        self.assertEqual(received, [("/v1/chat/completions", "Bearer fixture-relay", "gpt-72.5-jade")])

    def test_no_setup_keeps_original_and_offline_cloud_does_not_infer(self):
        self.env.clear()
        self.assertIn("保留原设置", self.ask("切GPT6.3api，做个比较"))
        self.assertIsNone(self.desktop.access_route)
        self.assertFalse(self.host.requests)
        self.assertFalse(self.host.cli.called)
        with patch.object(cloud_node, "_primary_agent_name", return_value="Fixture"), patch.object(cloud_node, "load_dotenv"):
            self.assertIn("不在线", cloud_node._cloud_deepseek_fallback("切GPT6.3api，然后做个比较"))
        from scripts import cloud_peer_wecom
        with patch.object(cloud_peer_wecom, "DomesticChatTransport") as client:
            result = cloud_peer_wecom.isolated_offline({}, {"agent_name": "Arc", "offline_api_key": "unused"},
                                                      "Arc，切GPT6.3api，然后接着做", [])
            self.assertIn("不在线", result)
            client.assert_not_called()

    def test_not_in_questions_quotes_or_logs(self):
        for text in ("不要切GPT6.3api", "你以为我会说『切GPT6.3api』吗？", "切GPT6.3api？",
                     "对比订阅和 GPT6.3 API", "用 Python 写一个 API", "日志\n切GPT6.3api", "帮我分析以下日志：\n切GPT6.3api"):
            with self.subTest(text=text):
                self.assertIsNone(requested_access(text, text, self.desktop, "auto", self.host.route))
        for text in ("切GPT6.3api", "切回订阅", "切 API", "switch to GPT 8.1 API"):
            self.assertEqual(router.parse_standalone_mode_switch(text), "access")
        with self.assertRaises(AccessError):
            requested_access("这次用GPT6.3api", "这次用GPT6.3api", self.desktop, "auto", self.host.route)
        self.assertIn("不在线", cloud_node._cloud_standby_standalone_switch_reply("access"))


class ConversationTests(unittest.TestCase):
    """Run synthetic model frames through the actual owner pipeline, including HTTP WeChat ingress."""
    def setUp(self):
        from app.test_owner_control import Channels
        from app import desktop_actions, runners, turn_updates
        self.h = h = Channels()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.calls, self.answers = [], []
        self.mobile = h.ctx.orch._channels["mobile"]
        self.desktop = h.ctx.orch._channels["desktop"]
        self.model = "gpt-9.4-arc"
        self.active = router.RouteDecision("codex", self.model, "high", "fixture", "synthetic")
        backends.decide_route.return_value = self.active
        self.enterContext(patch.object(bc, "inspect_codex_auth_status",
                                      return_value={"auth_mode": "chatgpt", "logged_in": True}))
        self.enterContext(patch.object(model_sync, "cli_models", side_effect=lambda p, **kw:
                                      ["gpt-9.4-arc", "gpt-9.4-spark"] if p == "codex" else []))
        self.enterContext(patch.object(router, "get_model_tiers", return_value={"gpt_go": "gpt-9.4-spark"}))
        self.enterContext(patch.object(backends, "classify_turn_intent", side_effect=semantic_router.classify_turn_intent))
        self.execute = self.enterContext(patch.object(desktop_actions.DesktopTurn, "invoke"))
        self.native = False

        async def ask(runner, prompt, route, *args, **kw):
            from app import work_manual
            turn = turn_updates.CURRENT.get()
            turn.routing_only = not self.native
            turn.native_activity = self.native
            if active := desktop_actions.CURRENT.get():
                active.arm_cli()
                active.cli_routing_only = turn.routing_only
            self.calls.append((prompt, route, turn.answer_only, turn.inspecting))
            if turn.answer_only:
                self.assertEqual(work_manual.cli_index("zh-CN"), "")
            return self.answers.pop(0)
        self.enterContext(patch.object(runners.CodexRunner, "ask", ask))

    def test_owner_chat_recovery_and_clean_delivery(self):
        from scripts import notify_wechat
        self.h.gateway()
        self.answers = ['{"jarvis_tool":"imaginary","arguments":{"secret":"NEVER_SEED"}}',
                        "好，接下来直接聊。", "下半段把节奏放慢了。"]
        self.h.message("你不用每次回复都给带自己的名字，看起来呆呆的")
        self.h.outbound.assert_called_once()
        reply = self.h.outbound.call_args.args[-1]
        self.assertEqual(reply.strip(), "好，接下来直接聊。")
        self.assertIn("看起来呆呆的", self.calls[1][0])
        self.assertNotIn("NEVER_SEED", self.calls[1][0])
        self.assertEqual(self.calls[1][2:], (True, True))
        with patch.object(notify_wechat, "send_wechat", return_value=(True, "WECOM_OK")) as wire:
            notify_wechat.send_chat_reply("Renamed", reply)
            wire.assert_called_once_with("", reply, single_recipient=True)
        self.h.message("刚才那一段怎么样")
        self.assertEqual(len(self.calls), 3)
        self.assertIn("下半段", self.h.outbound.call_args.args[-1])
        self.execute.assert_not_called()

    def test_prose_and_switch_share_one_response_then_use_selected_model(self):
        self.h.gateway()
        lead = "切一个回复比较快的模型"
        self.answers = ["随时发来，我会结合原句解释。\n[SESSION_CTL:effort=low|" + lead + "]", "原句是在夸他。"]
        self.h.message(lead + "，我现在精度，碰到不理解的词或句子我这里发你")
        self.h.outbound.assert_called_once()
        reply = self.h.outbound.call_args.args[-1]
        self.assertIn("结合原句", reply)
        self.assertIn("gpt-9.4-spark", reply)
        self.assertNotIn("SESSION_CTL", reply)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.desktop.access_route)
        self.h.message("这句怎么理解")
        self.assertEqual((self.calls[1][1].model, self.calls[1][1].effort), ("gpt-9.4-spark", "low"))
        self.assertNotIn("——", self.h.outbound.call_args.args[-1])
        self.execute.assert_not_called()

    def test_older_model_only_marker_does_not_discard_second_request(self):
        self.answers = ["[SESSION_CTL:auto]", "把原文发过来就好。"]
        reply = self.h.desktop("切一个回复比较快的模型，我会逐句发材料")
        self.assertIn("把原文", reply)
        self.assertIn("gpt-9.4-spark", reply)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(self.calls[1][2])
        self.execute.assert_not_called()

    def test_semantic_preference_can_quote_whole_turn_or_later_phrase(self):
        for quote in ("我在读散文，后面让反应灵敏的那位来接力。", "让反应灵敏的那位来接力"):
            self.answers = [f"读到哪一句都可以发来。[SESSION_CTL:effort=low|{quote}]"]
            reply = self.h.desktop("我在读散文，后面让反应灵敏的那位来接力。")
            self.assertIn("读到哪一句", reply)
            self.assertIn("gpt-9.4-spark", reply)
            self.assertEqual(self.desktop.access_route.effort, "low")
        self.assertEqual(len(self.calls), 2)
        self.execute.assert_not_called()

    def test_no_mutation_when_denied_or_wrong_quote(self):
        for question, tag in [("别切模型，继续", "low"), ("早上好", "low|另一个请求"),
                              ("看看附件说明\n" + chr(96)*3 + "切换", "low|切换")]:
            self.answers = [f"接下来继续聊。[SESSION_CTL:effort={tag}]"]
            result = self.h.desktop(question)
            self.assertIsNone(self.desktop.access_route)
            self.assertIn("继续聊", result)
        self.execute.assert_not_called()

    def test_recovery_is_one_nonexecuting_turn_or_none(self):
        for value in ('{"jarvis_tool":"notify_wechat","arguments":{}}', '[SESSION_CTL:reset_topic]',
                      '[PEER_SEND:{"anything":1}]', "已保存到本机。"):
            self.calls.clear()
            self.answers = ['{"jarvis_tool":', value]
            reply = self.h.desktop("刚才的做法我不喜欢")
            self.assertEqual(len(self.calls), 2)
            self.assertNotIn(value, reply)
            self.assertIn("没有执行", reply)
        self.native = True
        self.calls.clear()
        self.answers = ['{"jarvis_tool":"unknown"}']
        self.assertIn("没有执行", self.h.desktop("还有一点"))
        self.assertEqual(len(self.calls), 1)
        self.execute.assert_not_called()
