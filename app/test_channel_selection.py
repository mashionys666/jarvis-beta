"""Offline checks for channel-local selection and owner WeChat replies."""
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from app import backends, brain_config, mobile_gateway, model_sync, router, semantic_router
from app.channel_selection import parse_channel_switch, UnavailableSelection
from app.config import HudSettings
from app.semantic_router import SemanticIntent
from app.style.delivery import ChannelReply
from app.test_v0811_wechat_progress_and_responses_api import start_server
from scripts import blackbox_trim, cloud_node, notify_wechat


class ChannelSelectionTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = folder / "brain_config.json"
        self.enterContext(mock.patch.object(brain_config, "BRAIN_CONFIG_FILE", self.config))
        self.catalog = [f"Gemini {label} ({effort})"
                        for label in ("Hydrogen", "Neon", "Example")
                        for effort in ("Low", "Medium", "High")]
        self.enterContext(mock.patch.object(model_sync, "cli_models", return_value=self.catalog))
        self.enterContext(mock.patch.object(router, "_has_domestic_key", return_value=(False, "")))
        self.enterContext(mock.patch.object(router, "resolve_auto_default_slots", return_value=None))
        self.enterContext(mock.patch.object(router, "get_model_tiers", return_value=model_sync._derive_tiers(self.catalog)))
        self.daily("Neon")

    def daily(self, name):
        target = dict(provider_id="agy", model=f"Gemini {name} (Medium)", effort="medium", model_policy="pinned")
        cfg = dict(active_preset="custom", routing_slots={"fast": {"primary": target}})
        self.config.write_text(json.dumps(cfg), encoding="utf-8")

    def test_unambiguous_named_switch_and_effort(self):
        for prompt, name, effort in (
            ("改neon", "Neon", "medium"), ("切到氖", "Neon", "medium"),
            ("切 Gemini Neon 高", "Neon", "high"), ("改成Example", "Example", "medium"),
            ("switch to Example low", "Example", "low"),
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(parse_channel_switch(prompt), ("gemini", effort, f"Gemini {name} ({effort.title()})"))
        with self.assertRaises(UnavailableSelection):
            parse_channel_switch("切 neon 极高")
        self.catalog.extend(["Gemini 8 Example (Medium)"])
        with self.assertRaises(UnavailableSelection):
            parse_channel_switch("改Example")

    def test_questions_and_pasted_text_are_not_switches(self):
        for text in ("你以为我会说『切到 GPT』吗？", "不要换成Neon", "改Example 会怎么样？",
                     "日志\n改neon", "切到Example 的话会怎么样", "为什么还显示氢 low？"):
            with self.subTest(prompt=text):
                self.assertEqual(parse_channel_switch(text), (None, None, None))

    def test_family_mode_obeys_daily_only_for_matching_fast_requests(self):
        self.assertEqual(router.decide_route("你好", mode="gemini").model, "Gemini Neon (Medium)")
        self.assertEqual(router.decide_route("你好", mode="auto").model, "Gemini Neon (Medium)")
        other = router.RouteDecision("codex", "example", "low", "example", "test")
        with mock.patch.object(router, "resolve_configured_slot_route", return_value=other):
            self.assertEqual(router.decide_route("你好", mode="gemini").provider, "agy")

    def test_save_continue_lock_status_and_mobile_are_consistent(self):
        for target, value in (("is_fullscreen_or_game_active", (False, "")),
                              ("is_agy_auth_tripped", (False, "")), ("append_blackbox", None)):
            self.enterContext(mock.patch.object(backends, target, return_value=value))
        status, calls = [], []
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), on_status=status.append,
                                            ledger_path=self.config.with_suffix(".db"), enable_cloud_sync=False)
        self.addCleanup(orch.shutdown)
        orch._safe_memory_guard = mock.AsyncMock(return_value={"alerts": []})

        async def answer(prompt, route, *args, **kwargs):
            calls.append(route.model)
            return "这是一条离线测试回复。"

        for ch in ("desktop", "mobile"):
            orch._channels[ch].runners["agy"].ask = answer

        def ask(text, channel="desktop"):
            event, replies, errors = threading.Event(), [], []
            orch.submit(text, lambda msg: (replies.append(msg), event.set()),
                        lambda err: (errors.append(err), event.set()), channel=channel)
            self.assertTrue(event.wait(10))
            self.assertFalse(errors, errors)
            return replies[0]

        classify = self.enterContext(mock.patch.object(backends, "classify_turn_intent",
                                                      return_value=SemanticIntent("route", "fast")))
        ask("你好")
        self.assertEqual(calls, ["Gemini Neon (Medium)"])
        self.daily("Hydrogen")
        classify.return_value = SemanticIntent("continue_prev", "fast")
        ask("然后呢")
        self.assertEqual(calls[-1], "Gemini Hydrogen (Medium)")
        self.assertIn("Neon (Medium)", ask("改neon"))
        self.assertIn("Neon (Medium)", ask("/status"))
        self.assertEqual(len(calls), 2)
        ask("继续")
        self.assertEqual(calls[-1], "Gemini Neon (Medium)")
        before = status.copy()
        phone = ask("【来源：远程移动入口】\n你好", "mobile")
        self.assertEqual(calls[-1], "Gemini Hydrogen (Medium)")
        self.assertIn("Hydro", phone.turn_badge)
        self.assertEqual(before, status)
        self.assertIn("Example", ask("改Example", "mobile"))
        ask("继续")
        self.assertEqual(calls[-1], "Gemini Neon (Medium)")
        ask("/auto")
        ask("继续")
        self.assertEqual(calls[-1], "Gemini Hydrogen (Medium)")
        ask("继续", "mobile")
        self.assertEqual(calls[-1], "Gemini Example (Medium)")
        classify.side_effect = semantic_router.classify_turn_intent
        ask("切到Neon，帮我解释一下日食")
        self.assertEqual(calls[-1], "Gemini Neon (Medium)")
        ask("接着讲")
        self.assertEqual(calls[-1], "Gemini Neon (Medium)")


class WeChatReplyTests(unittest.TestCase):
    def setUp(self):
        self.send = self.enterContext(mock.patch.object(notify_wechat, "send_wechat"))
        self.receipt = self.enterContext(mock.patch.object(blackbox_trim, "append_blackbox"))

    def test_owner_text_returns_on_wechat_once_without_desktop_confirmation(self):
        self.send.return_value = True, "WECOM_OK"
        mirror = mock.Mock()
        response = ChannelReply("private-result")
        response.turn_badge = "Neon·M"
        orch = mock.Mock()
        orch.submit.side_effect = lambda text, **options: options["on_done"](response)
        with mock.patch.object(mobile_gateway, "ensure_mobile_token", return_value="fake"):
            gateway = mobile_gateway.MobileGatewayServer(orch, on_mobile_exchange=mirror, port=0)
        port = start_server(self, gateway._make_handler())

        def forward(raw, token, **kwargs):
            conn = HTTPConnection("127.0.0.1", port, timeout=4)
            try:
                conn.request("POST", "/ask", raw, {"Authorization": "Bearer " + token})
                with conn.getresponse() as result:
                    self.assertEqual(result.status, 200)
                    return json.loads(result.read())
            finally:
                conn.close()

        with mock.patch.object(cloud_node, "_try_forward_to_desktop", side_effect=forward) as desk, \
             mock.patch.object(mobile_gateway, "append_blackbox"), \
             mock.patch("app.owner_wechat.confirm_on_desktop") as confirm:
            cloud_node._process_wecom_message({"MsgType": "text", "Content": "写一段发我微信", "FromUserName": "fixture"}, "fake")
        self.assertEqual(json.loads(desk.call_args.args[0])["source"], "wechat")
        self.assertEqual(orch.submit.call_args.kwargs["channel"], "mobile")
        self.assertIn("回复会自动回到这里", orch.submit.call_args.args[0])
        self.assertEqual(mirror.call_args.args[1].turn_badge, "Neon·M")
        confirm.assert_not_called()
        self.send.assert_called_once_with(mock.ANY, "private-result", single_recipient=True)
        self.assertIn("accepted", str(self.receipt.call_args))
        self.assertNotIn("private-result", str(self.receipt.call_args))

    def test_only_pre_send_failure_is_retryable(self):
        self.send.side_effect = [(False, "WECOM_PRE_SEND_UNAVAILABLE"), (True, "WECOM_OK")]
        with mock.patch("time.sleep"):
            self.assertEqual(notify_wechat.send_chat_reply("title", "body"), (True, "WECOM_OK"))
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("attempts=2", str(self.receipt.call_args))

    def test_no_replay_or_private_details_after_uncertain_delivery(self):
        for failure in ((False, "WECOM_SEND_ERR(101): private-detail"), TimeoutError("private-detail")):
            self.send.reset_mock()
            self.send.side_effect = [failure]
            self.assertFalse(notify_wechat.send_chat_reply("title", "body")[0])
            self.send.assert_called_once()
            self.assertNotIn("private-detail", str(self.receipt.call_args))

    def test_never_replay_a_partially_delivered_bundle_or_a_missing_audit_record(self):
        self.send.return_value = False, "WECOM_PRE_SEND_UNAVAILABLE"
        bundle = notify_wechat.RelayedWeChatReply("text", ["first", "second"], [])
        notify_wechat.send_chat_reply("title", bundle)
        self.send.assert_called_once()
        self.send.reset_mock()
        self.receipt.side_effect = OSError()
        self.send.return_value = True, "WECOM_OK"
        self.assertTrue(notify_wechat.send_chat_reply("title", "body")[0])
        self.send.assert_called_once()
