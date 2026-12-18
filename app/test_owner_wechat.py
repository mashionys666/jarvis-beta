"""Desktop contracts with synthetic identities, signed relay and a fake WeCom edge."""
import asyncio
import json
import os
from unittest import TestCase, mock

from app import api_tool_loop, desktop_actions, semantic_router, tools
from app.cli_stream import CliResult
from scripts import notify_wechat

BODY = "新的引擎已经就绪。"
ARGS = {"title": "进展", "body": BODY}
CALL = json.dumps({"jarvis_tool": "notify_wechat", "arguments": ARGS})


class DispatchTests(TestCase):
    def test_warm_agy_receives_authoritative_receipt_in_next_delta(self):
        from app.test_desktop_recovery import AutoRecovery

        ctx = AutoRecovery()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        orch = ctx.fixture.orch
        orch.approve_owner_push = mock.Mock(return_value=True)
        ctx.warm_cli("thinking", "agent_response", answer=CALL)
        runner = orch._channels["desktop"].get_runner("agy")
        runner._conversation_id = "synthetic"
        with mock.patch.object(tools, "_api_tool_names", return_value={"notify_wechat"}), \
                mock.patch.object(notify_wechat, "send_wechat", return_value=(True, "WECOM_RELAY_OK")) as push:
            reply = ctx.submit("Send a short update to my phone.")
        self.assertIn("受理", reply)
        push.assert_called_once()
        ledger = orch._ensure_ledger()
        family = orch._route_family(ctx.fast)
        delta, _ = ledger.build_delta_context("desktop", family, current_session_ref="synthetic")
        self.assertIn("受理", delta)
        self.assertNotIn("jarvis_tool", delta)

    def test_desktop_codex_proposal_consumed_with_one_inference(self):
        from types import SimpleNamespace
        from app import backends
        from app.test_action_integration import DesktopIntegration

        ctx = DesktopIntegration()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        ctx.orch.approve_owner_push = mock.Mock(return_value=True)
        route = backends.RouteDecision("codex", "fixture", "low", "Astra", "fixture")
        backends.decide_route.return_value = route
        written = []

        async def spawn(*args, **kwargs):
            stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
            for event in [{"type": "thread.started"}, {"type": "turn.started"},
                          {"type": "item.completed", "item": {"type": "agent_message", "text": CALL}},
                          {"type": "turn.completed"}]:
                stdout.feed_data((json.dumps(event) + "\n").encode())
            stdout.feed_eof()
            stderr.feed_eof()
            return SimpleNamespace(stdin=mock.Mock(write=written.append, drain=mock.AsyncMock()),
                                   stdout=stdout, stderr=stderr, pid=1, returncode=0, wait=mock.AsyncMock(return_value=0))
        with (
            mock.patch.object(backends, "_find_codex_cmd", return_value=["fixture"]),
            mock.patch.object(backends, "WinJobProcessGuard"),
            mock.patch.object(backends, "resolve_working_proxy_env", return_value={}),
            mock.patch.object(backends, "build_sanitized_agent_env", return_value={}),
            mock.patch.object(backends, "_resolve_active_ring0_guard", return_value=None),
            mock.patch.object(tools, "_available_tools", return_value={"notify_wechat"}),
            mock.patch.object(tools, "_api_tool_names", return_value={"notify_wechat"}),
            mock.patch.object(notify_wechat, "send_wechat", return_value=(True, "WECOM_RELAY_OK")) as push,
            mock.patch.object(asyncio, "create_subprocess_exec", side_effect=spawn),
        ):
            result = ctx.submit("给我微信发个消息，就说你满血复活了")
            self.assertIn("受理", result)
            self.assertNotIn("jarvis_tool", result)
            self.assertEqual(len(written), 1)
            self.assertIn(b"jarvis_tool", written[0])
            self.assertNotIn(b"notify_wechat.py", written[0])
            runner = ctx.orch._channels["desktop"].runners["codex"]
            self.assertIn("受理", runner._recent_turns[-1][1])
            push.assert_called_once_with("进展", BODY, single_recipient=True)
            self.assertEqual(backends.decide_route.call_args.kwargs["preclassified_slot"], "fast")

    def test_model_selects_capability_without_an_extra_classifier(self):
        with mock.patch.object(semantic_router, "_remote") as remote, \
                mock.patch.object(semantic_router.router, "_classify_intent", side_effect=AssertionError):
            for text in ["给我微信发个消息，就说你满血复活了", "把旗舰店的折扣记在账上", "Astra 的代码出错了",
                         "Help me forward a note about high quality", "给我整理一下长期计划",
                         "转发：请用 Claude 交叉验证实验", "Send me the text 'switch to GPT'"]:
                for channel in ("desktop_turn", "mobile_turn"):
                    intent = semantic_router.classify_turn_intent(text, **{channel: True}, allow_network_in_test=True)
                    self.assertEqual((intent.slot, intent.via), ("fast", "daily"))
            remote.assert_not_called()

    def test_badges_are_scoped_to_each_turn(self):
        from app.api_tool_loop import TurnHandle
        from app.orchestrator_execution import _timed_reply
        from app.style.delivery import ChannelReply
        replies = []
        model = TurnHandle()
        first = _timed_reply(model, replies.append)
        second = _timed_reply(TurnHandle(), replies.append)
        model.route_label = "AUTO→Astra·L"
        item = ChannelReply("done")
        item.action_summary = "ok"
        second("local")
        first(item)
        self.assertTrue(replies[0].turn_badge.startswith("Jarvis ("))
        self.assertTrue(replies[1].turn_badge.startswith("AUTO→Astra·L ("))
        self.assertEqual(replies[1].action_summary, "ok")

    def test_cli_observation_is_required_before_escalation(self):
        for step in (None, "command_execution", "future_tool"):
            result = CliResult("codex")
            result.feed(b'{"type":"turn.started"}\n')
            if step:
                result.feed((json.dumps({"type":"item.completed", "item":{"type":step, "exit_code":1}})+"\n").encode())
            result.feed(b'{"type":"item.completed","item":{"type":"agent_message","text":"[ESCALATE:deep]"}}\n')
            result.feed(b'{"type":"turn.completed"}\n')
            self.assertEqual(result.finish(), "[ESCALATE:deep]")
            self.assertEqual(result.routing_only, step is None)
            self.assertIsNotNone(result.first_frame_at)
            self.assertEqual(result.command_count, int(step == "command_execution"))


class OwnerPush(TestCase):
    def setUp(self):
        from app.test_v080_adaptive_rich_and_outbox import RelayTests
        self.relay = RelayTests()
        self.addCleanup(self.relay.doCleanups)
        self.relay.setUp()
        self.base = self.relay.desktop
        self.enterContext(mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(self.base),
            "WECOM_CORP_ID": "", "PUSHPLUS_TOKEN": "", "JARVIS_IDENTITY_ANCHOR_PATH": "off"}))
        self.enterContext(mock.patch("app.config.load_dotenv"))
        self.settings = self.enterContext(mock.patch.object(notify_wechat, "get_relay_settings",
                                                           return_value=("https://relay.invalid", True)))
        self.enterContext(mock.patch("app.peer_bridge.PeerRelayClient", return_value=self.relay.client))
        self.available = self.enterContext(mock.patch.object(tools, "_api_tool_names", return_value={"notify_wechat"}))
        self.enterContext(mock.patch.object(notify_wechat, "_http_json", side_effect=AssertionError))
        self.turn = desktop_actions.DesktopTurn(self.base, supervised=True)
        self.turn.approve = mock.Mock(return_value=True)
        self.addCleanup(desktop_actions.CURRENT.reset, desktop_actions.CURRENT.set(self.turn))

    def arm(self):
        self.turn.arm_cli()
        self.turn.cli_routing_only = True

    def test_codex_owner_once(self):
        self.arm()
        self.assertIn("受理", self.turn.cli_proposal(CALL, "codex", False))
        self.turn.cli_proposal(CALL, "codex", False)
        self.turn.approve.assert_called_once_with("【进展】\n" + BODY)
        self.assertEqual(self.relay.wecom.parts, [("text", "【进展】\n" + BODY)])
        self.relay.offline.assert_not_called()

    def test_api_uses_same_gateway_and_no_followup_inference(self):
        from app.test_desktop_actions import calls
        for protocol in ("openai", "gemini", "anthropic", "openai_responses"):
            with self.subTest(protocol):
                turn = desktop_actions.DesktopTurn(self.base, supervised=True)
                turn.approve = mock.Mock(return_value=True)
                token = desktop_actions.CURRENT.set(turn)
                try:
                    entry = {"action":"add", "content":"placeholder"}
                    def adapt(value):
                        if value == entry:
                            return ARGS
                        if value == json.dumps(entry):
                            return json.dumps(ARGS)
                        if isinstance(value, list):
                            return [adapt(x) for x in value]
                        if isinstance(value, dict):
                            return {k:adapt(v) for k,v in value.items()}
                        return "notify_wechat" if value == "todo_manage" else value
                    send = mock.Mock(side_effect=[adapt(calls(protocol, "placeholder"))])
                    field = {"openai_responses": "input", "gemini": "contents"}.get(protocol, "messages")
                    result = asyncio.run(api_tool_loop.run_api_tool_loop(send, {field: []}, endpoint="fixture",
                                         protocol=protocol, user_text="synthetic", data_dir=self.base))
                    self.assertIn("受理", result)
                    send.assert_called_once()
                    turn.approve.assert_called_once()
                finally:
                    desktop_actions.CURRENT.reset(token)
        self.assertEqual(len(self.relay.wecom.parts), 4)

    def test_denied_or_already_acted(self):
        self.arm()
        self.turn.cli_proposal(CALL, "codex", True)
        self.turn.cli_routing_only = False
        self.turn.cli_proposal(CALL, "codex", False)
        self.turn.approve.assert_not_called()
        self.turn.cli_routing_only = True
        self.turn.approve.return_value = False
        self.assertIn("未确认", self.turn.cli_proposal(CALL, "agy", False))
        self.assertFalse(self.relay.wecom.parts)

    def test_rebind_during_confirmation(self):
        self.arm()
        def approve(_):
            self.settings.return_value = ("https://changed.invalid", True)
            return True
        self.turn.approve.side_effect = approve
        self.assertIn("改变", self.turn.cli_proposal(CALL, "agy", False))
        self.assertFalse(self.relay.wecom.parts)

    def test_changed_attachment_is_not_submitted(self):
        self.arm()
        attachment = self.base / "workspace" / "sample.txt"
        attachment.parent.mkdir(exist_ok=True)
        attachment.write_text("before", encoding="utf8")
        def approve(preview):
            self.assertIn("sample.txt", preview)
            attachment.write_text("after", encoding="utf8")
            return True
        self.turn.approve.side_effect = approve
        call = json.dumps({"jarvis_tool": "notify_wechat", "arguments": dict(ARGS, file="sample.txt")})
        self.assertIn("改变", self.turn.cli_proposal(call, "codex", False))
        self.assertFalse(self.relay.wecom.parts)

    def test_missing_or_superseded_cli_claim_is_not_permission(self):
        self.arm()
        newer = desktop_actions.DesktopTurn(self.base, supervised=True)
        newer.arm_cli()
        self.turn.cli_proposal(CALL, "codex", False)
        self.turn.approve.assert_not_called()
        self.assertFalse(self.relay.wecom.parts)

    def test_dialog_cannot_authorize_a_different_topic(self):
        from app.owner_wechat import confirm_on_desktop
        hud = mock.Mock(_topic_epoch=1, _visible=True)
        hud._post_ui.side_effect = lambda ask: ask()
        def change_topic(*args, **kwargs):
            hud._topic_epoch += 1
            return True
        with mock.patch("tkinter.messagebox.askokcancel", side_effect=change_topic):
            self.assertFalse(confirm_on_desktop(hud, "test"))

    def test_unknown_delivery_never_retried(self):
        self.arm()
        with mock.patch.object(notify_wechat, "send_wechat", side_effect=TimeoutError) as send:
            self.turn.cli_proposal(CALL, "codex", False)
            self.turn.cli_proposal(CALL, "codex", False)
            send.assert_called_once()
        self.assertTrue(self.turn.uncertain)

    def test_unverified_primary_cannot_submit_content(self):
        from app import owner_wechat

        self.arm()
        target = owner_wechat._Destination("synthetic", "fixture", "key", "https://relay.invalid")
        with mock.patch.object(owner_wechat, "_destination", return_value=target), \
                mock.patch("app.peer_bridge.PeerRelayClient") as client:
            client.return_value.post.return_value = {"ok": False}
            reply = self.turn.cli_proposal(CALL, "codex", False)
            self.assertIn("未受理", reply)
            client.return_value.post.assert_called_once_with(
                "/api/diplomat/primary/cloud-brain", {"action": "status"}, timeout=5)
        self.assertFalse(self.relay.wecom.parts)
