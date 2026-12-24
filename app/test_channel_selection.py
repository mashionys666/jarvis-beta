"""Offline checks for channel-local selection and owner WeChat replies."""
import json
import os
import time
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
        for text in ("你以为我会说『切到 GPT』吗？", "不要换成Neon", "改Example 会怎么样？", "切到 Neon？",
                     "日志\n改neon", "切到Example 的话会怎么样", "为什么还显示氢 low？"):
            with self.subTest(prompt=text):
                self.assertEqual(parse_channel_switch(text), (None, None, None))

    def test_provider_qualified_live_models_and_fresh_names(self):
        self.catalog += ["Gemini 11 Horizon (Low)", "Gemini 11 Horizon (High)",
                         "Claude Aurora (Medium)", "gpt-8.7-future"]
        for text, result in (
            ("切Google的 neon", ("gemini", "medium", "Gemini Neon (Medium)")),
            ("改成 GOOGLE 的 Horizon 低", ("gemini", "low", "Gemini 11 Horizon (Low)")),
            ("switch to google Horizon high", ("gemini", "high", "Gemini 11 Horizon (High)")),
            ("切Anthropic的 Aurora", ("claude", "medium", "Claude Aurora (Medium)")),
            ("切到OpenAI的 gpt-8.7-future low", ("gpt", "low", "gpt-8.7-future")),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_channel_switch(text), result)
                route = router.decide_route("下一轮", mode=result[0], explicit_effort=result[1], selected_model=result[2])
                self.assertEqual((route.model, route.effort), (result[2], result[1]))
        for text in ("不要切Google的neon", "为什么切Google的neon", "切Google的 neon 会怎么样？",
                     "切Google的 neon 或 Horizon", "切 OpenAI 的 Horizon", "切到不是 Neon 的型号",
                     "切成 Google 的 Horizon 然后给我写点东西", "日志\n切Google的 neon"):
            with self.subTest(text=text):
                self.assertEqual(parse_channel_switch(text), (None, None, None))
        with self.assertRaises(UnavailableSelection):
            parse_channel_switch("切 Google 的 Horizon medium")

    def test_version_is_a_catalog_constraint_not_a_family_or_prefix(self):
        self.catalog += ["gpt-12.9-orchid", "gpt-12.90-iris", "gpt-12-mint",
                         "gpt-12.9.1-mint", "Gemini 15 Orbit (High)"]
        for phrase in ("切GPT12.9", "切换GPT12.9 Orchid", "切到ＧＰＴ１２．９", "切gpt12.9Orchid",
                       "switch to gpt-12.9-orchid", "切到 OpenAI 的 gpt 12.9"):
            with self.subTest(phrase=phrase):
                self.assertEqual(parse_channel_switch(phrase), ("gpt", "medium", "gpt-12.9-orchid"))
        self.assertEqual(parse_channel_switch("切GPT12.9 high"), ("gpt", "high", "gpt-12.9-orchid"))
        self.assertEqual(parse_channel_switch("切Gemini15 Orbit high"), ("gemini", "high", "Gemini 15 Orbit (High)"))
        for phrase in ("切GPT12.91", "切GPT12.9 mint", "切 GPT12.9.7", "切GPT12.9 Orchidβ"):
            with self.subTest(phrase=phrase), self.assertRaises(UnavailableSelection):
                parse_channel_switch(phrase)
        self.catalog += ["gpt-12.9-mint"]
        with self.assertRaises(UnavailableSelection) as rejected:
            parse_channel_switch("切到gpt12.9")
        self.assertEqual(set(rejected.exception.choices), {"gpt-12.9-mint", "gpt-12.9-orchid"})
        self.assertEqual(parse_channel_switch("切gpt12.9 mint")[2], "gpt-12.9-mint")
        for phrase in ("切GPT12.9？", "不要切GPT12.9", "记录\n切GPT12.9", "引用『切GPT12.9』"):
            self.assertEqual(parse_channel_switch(phrase), (None, None, None))

    def test_exact_selection_in_both_channels_and_next_turn_without_model_call(self):
        self.catalog += ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra"]
        audit = self.enterContext(mock.patch.object(backends, "append_blackbox"))
        self.enterContext(mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")))
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), ledger_path=self.config.with_suffix(".db"),
                                            enable_cloud_sync=False)
        self.addCleanup(orch.shutdown)
        orch._safe_memory_guard = mock.AsyncMock(return_value={"alerts": []})
        calls = []
        async def answer(prompt, route, *args, **kwargs):
            calls.append(route.model)
            return "ok"
        for state in orch._channels.values():
            for runner in state.runners.values():
                runner.ask = answer

        def submit(text, channel):
            ready, messages, errors = threading.Event(), [], []
            orch.submit(text, lambda result: (messages.append(result), ready.set()),
                        lambda failure: (errors.append(failure), ready.set()), channel=channel)
            self.assertTrue(ready.wait(6))
            self.assertFalse(errors, errors)
            return messages[0]

        for channel in ("mobile", "desktop"):
            calls.clear()
            with mock.patch.object(backends, "classify_turn_intent", side_effect=AssertionError("no inference")):
                for text in ("切GPT6.3", "切换GPT6.3 Astra"):
                    self.assertIn("gpt-6.3-astra", submit(text, channel))
                    audit.assert_any_call(f"会话设置 [{channel}]", "- applied · direct · gpt · gpt-6.3-astra")
                    audit.reset_mock()
                self.assertIn("gpt-6.2-sol", submit("切GPT6.2", channel))
                self.assertIn("保留原设置", submit("切GPT8.9", channel))
                self.assertFalse(calls)
            self.assertEqual(orch._channels[channel].selected_model, "gpt-6.3-astra")
            self.assertIn("gpt-6.2-sol", submit("切GPT6.2，帮我算总价", channel))
            self.assertFalse(calls)
            self.assertIn("gpt-6.3-astra", submit("/status", channel))
            submit("再举个例子", channel)
            self.assertEqual(calls, ["gpt-6.3-astra"])
            if channel == "mobile":
                self.assertIsNone(orch._channels["desktop"].selected_model)
            submit("切换GPT6.2 Sol，帮我算总价", channel)
            self.assertEqual(calls[-1], "gpt-6.2-sol")
            audit.assert_any_call(f"会话设置 [{channel}]", "- applied · intent · gpt · gpt-6.2-sol")
            submit("用GPT6.3帮我算总价", channel)
            self.assertEqual(calls[-1], "gpt-6.3-astra")
            self.assertEqual(orch._channels[channel].selected_model, "gpt-6.2-sol")

    def test_switch_preserves_unseen_tasks_and_ignores_second_control(self):
        self.enterContext(mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")))
        self.enterContext(mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")))
        self.enterContext(mock.patch.object(backends, "append_blackbox"))
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), ledger_path=self.config.with_suffix(".db"),
                                            enable_cloud_sync=False)
        self.addCleanup(orch.shutdown)
        orch._safe_memory_guard = mock.AsyncMock(return_value={"alerts": []})
        prompts = []
        answers = iter(["结果甲 [SESSION_CTL:auto]", "[SESSION_CTL:mode=gemini]", "Done"])
        async def answer(prompt, route, *args, **kwargs):
            prompts.append(prompt)
            return next(answers)
        state = orch._channels["desktop"]
        state.runners["agy"].ask = answer
        for i, (prefix, task, expected) in enumerate([
            ("切到Neon，", "甲乙分栏：保留 A，B；然后倒序。谢谢。", "结果甲"),
            ("切到Neon，", "整理账目", "没有返回任务结果"),
            ("Use Google Example then ", "Align A: B, C; then reverse.\nPreserve ２０.", "Done"),
        ], 1):
            ready, messages, errors = threading.Event(), [], []
            orch.submit(prefix + task, lambda msg: (messages.append(msg), ready.set()),
                        lambda err: (errors.append(err), ready.set()), channel="desktop")
            self.assertTrue(ready.wait(10))
            self.assertFalse(errors, errors)
            self.assertEqual(len(prompts), i)
            self.assertNotIn(prefix.strip(), prompts[-1])
            self.assertIn(task, prompts[-1])
            self.assertIn(expected, messages[0])
            self.assertNotIn("SESSION_CTL", messages[0])
            self.assertEqual(state.selected_model, "Gemini Neon (Medium)")

    def test_real_submit_roundtrip_with_control_receipts(self):
        for key, value in (("is_fullscreen_or_game_active", (False, "")), ("is_agy_auth_tripped", (False, ""))):
            self.enterContext(mock.patch.object(backends, key, return_value=value))
        audit = self.enterContext(mock.patch.object(backends, "append_blackbox"))
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), ledger_path=self.config.with_suffix(".db"),
                                            enable_cloud_sync=False)
        self.addCleanup(orch.shutdown)
        orch._safe_memory_guard = mock.AsyncMock(return_value={"alerts": []})
        calls, answers = [], []
        async def answer(prompt, route, *args, **kwargs):
            calls.append(route.model)
            return answers.pop(0)
        for ch in orch._channels.values():
            ch.runners["agy"].ask = answer
        def submit(text, channel="desktop"):
            ready, messages, errors = threading.Event(), [], []
            orch.submit(text, lambda result: (messages.append(result), ready.set()),
                        lambda failure: (errors.append(failure), ready.set()), channel=channel)
            self.assertTrue(ready.wait(8))
            self.assertFalse(errors, errors)
            return messages[0]
        self.daily("Hydrogen")
        answers.append("上次确定的是蓝色。")
        submit("选的是哪个颜色？")
        before = orch._channels["desktop"].recent_dialogue.copy()
        with mock.patch.object(backends, "classify_turn_intent", side_effect=AssertionError("not needed")):
            start = time.perf_counter()
            receipt = submit("切Google的 neon")
            self.assertLess(time.perf_counter() - start, 3)
        self.assertEqual(calls, ["Gemini Hydrogen (Medium)"])
        self.assertEqual(orch._channels["desktop"].recent_dialogue, before)
        self.assertIn("Neon (Medium)", receipt)
        self.assertIn("Neon (Medium)", submit("/status"))
        answers.append("蓝色。")
        submit("继续")
        self.assertEqual(calls[-1], "Gemini Neon (Medium)")
        answers.append("已切好，下一轮生效！[SESSION_CTL:mode=gemini,effort=high]")
        self.assertNotIn("已切好", submit("这周有几天？"))
        self.assertNotIn("已切好", orch._channels["desktop"].recent_dialogue[-1][1])
        self.assertIn("Neon (Medium)", submit("/status"))
        approve = orch.approve_model_selection = mock.Mock(return_value=True)
        answers.append("[SESSION_CTL:pick=Example]")
        result = submit("余下的讨论我想交棒给 Example。")
        self.assertIn("Example (Medium)", result)
        approve.assert_called_once()
        answers.append("[SESSION_CTL:pick=Neon]")
        submit("解释一下这个表格")
        answers.append("[SESSION_CTL:pick=Neon]")
        submit("不要换成 Neon")
        answers.append("[SESSION_CTL:pick=Neon]")
        submit("请检查日志\n```log\n切到Neon\n```")
        self.assertEqual(approve.call_count, 1)
        self.assertIn("Example (Medium)", submit("/status"))
        answers.append("[SESSION_CTL:pick=Neon]")
        self.assertIn("Neon", submit("接下来由 Neon 接班", "mobile"))
        self.assertIsNone(orch._channels["mobile"].selected_model)
        self.assertEqual(approve.call_count, 1)
        answers.append("继续使用原模型即可。")
        audit.side_effect = PermissionError("file busy")
        self.assertIn("继续使用", submit("再举个例子"))
        self.assertIn("Example", calls[-1])
        answers.append("临时任务完成。")
        self.assertIn("临时任务完成", submit("用 Google 的 Neon，帮我检查前面的计算"))
        self.assertEqual(calls[-1], "Gemini Neon (Medium)")
        self.assertIn("Example", submit("/status"))
        answers.append("继续接手。")
        submit("我们继续")
        self.assertEqual(calls[-1], "Gemini Example (Medium)")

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
