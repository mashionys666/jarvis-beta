"""Synthetic owner turns, real scheduler, desktop widgets and local WeChat HTTP ingress."""
import asyncio
from http.client import HTTPConnection
import json
import sys
import threading
import unittest
from unittest import mock

from app import backends, mobile_gateway, runners
from app.test_wechat_output import picture, SAMPLE_PHONE
from app.turn_feedback import TurnFeedback, submit_tracked
from app.turn_updates import Addition, TurnUpdates, WeChatTurns
from scripts import cloud_node


class Interactive(unittest.TestCase):
    def setUp(self):
        from app.test_action_integration import DesktopIntegration
        self.ctx = ctx = DesktopIntegration()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        route = backends.RouteDecision("agy", "fixture", "medium", "Fixture", "offline")
        backends.decide_route.return_value = backends.reuse_route_for_quota.return_value = route
        self.calls, self.done, self.errors = [], [], []
        self.entered, self.release, self.returned = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(self.release.set)

        async def ask(runner, prompt, route, cards, alerts, **kw):
            self.calls.append((prompt, kw))
            if len(self.calls) == 1:
                self.entered.set()
                if not await asyncio.to_thread(self.release.wait, 6):
                    raise TimeoutError
                return json.dumps({"jarvis_tool": "notify_wechat", "arguments": {"text": "draft"}})
            return "修订稿已整理。" + SAMPLE_PHONE

        self.enterContext(mock.patch.object(runners.AgyRunner, "ask", ask))
        self.actions = self.enterContext(mock.patch("app.desktop_actions.DesktopTurn.invoke"))
        self.base = self.ctx.base
        self.photo = self.base / "red.png"
        self.image_data = picture(self.photo)

    def begin(self):
        self.updates = TurnUpdates()
        submit_tracked(self.ctx.orch, TurnFeedback(), "请整理一份进展摘要", updates=self.updates,
                       on_done=lambda t: (self.done.append(t), self.returned.set()),
                       on_error=lambda t: (self.errors.append(t), self.returned.set()))
        self.assertTrue(self.entered.wait(5), self.errors)

    def finish(self):
        self.release.set()
        self.assertTrue(self.returned.wait(6))
        self.assertFalse(self.errors)
        self.assertEqual(len(self.done), 1)
        self.actions.assert_not_called()
        self.assertFalse(self.updates.offer(Addition("late", (), "late")))

    def test_desktop_additions_replace_undelivered_tool_proposal_and_preserve_history(self):
        self.begin()
        doc = self.base / "notes.txt"
        doc.write_text("draft A", encoding="utf-8")
        for item in (Addition("先别发送", (), "先别发送"), Addition("参考附图", (self.photo, doc), "参考附图和文档")):
            self.assertTrue(self.updates.offer(item))
        self.finish()
        self.assertEqual(len(self.calls), 2)
        last, opts = self.calls[1]
        self.assertLess(last.index("先别发送"), last.index("参考附图"))
        self.assertNotIn("进展摘要", last)
        self.assertIn("进展摘要", opts["warm_handoff"](None))
        self.assertFalse(opts["warm_handoff"]("same-conversation"))
        self.assertEqual([p.read_bytes() for p in opts["attachments"]], [self.image_data, b"draft A"])
        self.assertTrue(all(p.parent != self.base for p in opts["attachments"]))
        ch = self.ctx.orch._get_channel("desktop")
        self.assertEqual(len(ch.recent_dialogue), 1)
        self.assertIn("参考附图和文档", ch.recent_dialogue[0][0])
        self.assertIn("修订稿", self.done[0])
        self.assertNotIn("notify_wechat", str(ch.recent_dialogue))

    def test_incomplete_addition_does_not_publish_or_execute_the_first_draft(self):
        self.begin()
        self.assertTrue(self.updates.offer(Addition("附件", (self.photo, self.base / "absent.pdf"), "有附件")))
        self.finish()
        self.assertEqual(len(self.calls), 1)
        self.assertRegex(self.done[0], "补充|verify the update")
        self.assertNotIn("draft", self.done[0])

    def test_late_input_cannot_land_in_next_turn_or_another_conversation(self):
        inbox = WeChatTurns()
        first = inbox.start("one")
        self.assertFalse(inbox.target("one"))
        inbox.finish("one", first)
        self.begin()
        self.assertFalse(first.offer(Addition("wrong turn", (), "wrong turn")))
        self.assertFalse(inbox.offer("two", "unknown", Addition("other", (), "other")))
        self.assertTrue(self.updates.offer(Addition("only new", (), "only new")))
        self.finish()
        self.assertIn("only new", self.calls[1][0])

    def gateway(self):
        from app.test_reply_integrity import ReplyIntegrity

        gateway = ReplyIntegrity()
        self.addCleanup(gateway.doCleanups)
        gateway.setUp()
        gateway.orch.submit.side_effect = self.ctx.orch.submit
        self.addCleanup(cloud_node._reset_wecom_stage_for_test)
        self.enterContext(mock.patch.object(mobile_gateway, "ATTACH_DIR", self.base / "wecom"))
        self.enterContext(mock.patch.object(cloud_node, "get_active_pending_followups", return_value=[]))
        self.enterContext(mock.patch.object(cloud_node, "_try_forward_to_desktop", side_effect=gateway.forward))
        self.enterContext(mock.patch.object(cloud_node.http.client, "HTTPConnection", side_effect=lambda host, port, **kw:
                                           HTTPConnection("127.0.0.1", gateway.port, **kw)))
        self.enterContext(mock.patch.object(cloud_node, "_wecom_fetch_media",
                                            side_effect=lambda key: self.image_data if key == "red" else b"sample"))
        self.outbound = self.enterContext(mock.patch.object(cloud_node, "send_wechat"))
        self.gateway_mock = gateway.orch
        return gateway

    def message(self, kind, **fields):
        cloud_node._process_wecom_message(dict(MsgType=kind, FromUserName="person", **fields), "test")

    def test_wechat_version_selection_reaches_only_the_mobile_conversation(self):
        self.gateway()
        self.release.set()
        catalog = {"codex": ["gpt-9.4-elm", "gpt-9.40-oak"], "agy": []}
        with mock.patch("app.model_sync.cli_models", side_effect=lambda provider, path=None: catalog[provider]), \
             mock.patch("app.router.resolve_configured_slot_route", return_value=None), \
             mock.patch.object(backends, "classify_turn_intent", side_effect=AssertionError("no inference")):
            self.message("text", Content="切GPT9.4")
            self.message("voice", Recognition="切换GPT9.4 Elm")
        self.assertEqual(self.outbound.call_count, 2)
        for call in self.outbound.call_args_list:
            self.assertIn("gpt-9.4-elm", call.args[-1])
        channels = self.ctx.orch._channels
        self.assertEqual(channels["mobile"].selected_model, "gpt-9.4-elm")
        self.assertIsNone(channels["desktop"].selected_model)
        self.assertFalse(self.calls)

    def during(self, kind="text", **fields):
        errors = []

        def run():
            try:
                self.message(kind, **fields)
            except Exception as exc:
                errors.append(exc)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(self.release.set)
        self.assertTrue(self.entered.wait(5), errors)
        self.assertTrue(cloud_node._media_target("person", "test"))
        self.assertFalse(cloud_node._media_target("another", "test"))
        self.assertFalse(cloud_node._media_target("person", "other-token"))
        return worker

    def check_wechat(self, worker):
        self.outbound.assert_not_called()
        self.release.set()
        worker.join(6)
        self.assertFalse(worker.is_alive())
        self.gateway_mock.submit.assert_called_once()
        self.outbound.assert_called_once()
        self.assertEqual(len(self.calls), 2)
        self.actions.assert_not_called()
        final = str(self.outbound.call_args.args[-1])
        self.assertIn("修订稿", final)
        self.assertNotIn("draft", final)
        self.assertNotIn(SAMPLE_PHONE, final)
        self.assertFalse(cloud_node._media_target("person", "test"))
        return self.ctx.orch._get_channel("mobile").recent_dialogue

    def test_photo_already_in_inference_then_caption_and_spoken_update(self):
        self.gateway()
        with mock.patch.object(threading, "Timer") as timer:
            self.message("image", MediaId="red")
        worker = threading.Thread(target=timer.call_args.args[1], daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(self.release.set)
        self.assertTrue(self.entered.wait(5))
        self.message("text", Content="按最新模板")
        self.message("voice", Recognition="暂时不要填金额")
        history = self.check_wechat(worker)
        self.assertEqual(len(history), 1)
        self.assertIn("按最新模板", history[0][0])
        self.assertIn("暂时不要填金额", self.calls[-1][0])
        self.assertNotIn(SAMPLE_PHONE, str(history))

    def test_inflight_material_only_file_image_and_unrecognized_voice_use_same_return_path(self):
        self.gateway()
        worker = self.during(Content="帮我核对资料")
        with mock.patch.object(threading, "Timer") as timer:
            self.message("file", MediaId="file", FileName="a.txt")
            self.message("image", MediaId="red")
            timer.call_args.args[1]()
        with (mock.patch.object(cloud_node.wecom_voice, "desktop_audio", return_value=(b"fixture", ".wav")),
              mock.patch("app.voice_stt.transcribe_turn_audio", return_value=["只汇报变化"]) as stt):
            self.message("voice", MediaId="audio")
            history = self.check_wechat(worker)
            stt.assert_awaited_once()
        self.assertIn("只汇报变化", history[0][0])
        self.assertIn("只汇报变化", self.calls[-1][0])
        self.assertIn("Sample values", self.calls[-1][0])
        self.assertEqual(len(self.calls[-1][1]["attachments"]), 2)

    def check_stopped(self, worker):
        worker.join(4)
        self.assertFalse(worker.is_alive())
        self.outbound.assert_called_once()
        self.assertRegex(self.outbound.call_args.args[-1], "Stopped|已停止")
        self.gateway_mock.submit.assert_called_once()
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(cloud_node._media_target("person", "test"))
        self.actions.assert_not_called()

    def test_recognized_voice_stop_replaces_neither_the_question_nor_the_next_turn(self):
        self.gateway()
        worker = self.during(Content="核对日历")
        self.message("voice", Recognition="停止。")
        self.check_stopped(worker)

    def test_audio_stop_without_cloud_transcript_has_one_return_path(self):
        self.gateway()
        worker = self.during(Content="Compare the documents")
        with (mock.patch.object(cloud_node.wecom_voice, "desktop_audio", return_value=(b"fixture", ".wav")),
              mock.patch("app.voice_stt.transcribe_turn_audio", return_value=["停止当前任务！"]) as stt):
            self.message("voice", MediaId="audio")
            stt.assert_awaited_once()
        self.check_stopped(worker)

    def test_explicit_text_stop_is_not_an_attachment_or_new_job(self):
        self.gateway()
        worker = self.during(Content="核对日历")
        self.message("text", Content="停止")
        self.check_stopped(worker)

    def test_mobile_api_wait_stops_without_entering_the_supplement_stream(self):
        self.gateway()
        route = backends.RouteDecision("domestic", "fixture", "low", "Test", "offline")
        backends.decide_route.return_value = backends.reuse_route_for_quota.return_value = route
        def send(*args, **kwargs):
            self.entered.set()
            self.release.wait(5)
            return "stale answer"
        self.ctx.send.side_effect = send
        worker = threading.Thread(target=self.message, args=("text",), kwargs={"Content":"Compare the documents"})
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(self.release.set)
        self.assertTrue(self.entered.wait(4))
        target, control = cloud_node._turn_targets("person", "test")
        self.assertFalse(target)
        self.assertTrue(control)
        self.message("voice", Recognition="停止")
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.release.set()
        self.outbound.assert_called_once()
        self.assertRegex(self.outbound.call_args.args[-1], "Stopped|已停止")
        self.ctx.send.assert_called_once()

    def test_control_is_never_extracted_from_ordinary_content_or_a_different_turn(self):
        from core.turn_feedback import is_turn_stop
        for text in ("不要停止", "翻译：停止", "停止提醒", "‘停止’", "stop working tomorrow"):
            self.assertFalse(is_turn_stop(text))
        inbox = WeChatTurns()
        old = inbox.start("me")
        old.handle = mock.Mock()
        target = inbox.control_target("me")
        new = inbox.start("me")
        new.handle = mock.Mock()
        self.assertEqual(inbox.control_target("me"), target)
        self.assertTrue(inbox.stop("another", target))
        inbox.finish("me", old)
        self.assertTrue(inbox.stop("me", target))
        old.handle.cancel.assert_not_called()
        new.handle.cancel.assert_not_called()

    def test_expired_media_target_never_creates_a_new_task(self):
        gateway = self.gateway()
        data = {"text": "new", "source": "wechat", "interactive_chat": "a" * 32, "append_to": "b" * 32}
        result = gateway.forward(json.dumps(data).encode(), "test")
        self.assertFalse(result["ok"])
        self.gateway_mock.submit.assert_not_called()

    def test_delayed_voice_stop_and_idle_media_cannot_target_a_new_job(self):
        gateway = self.gateway()
        pending = dict(MsgType="voice", FromUserName="person", Recognition="停止")
        idle = cloud_node._reserve_control(pending, "test")
        self.assertEqual(idle, ("", ""))
        worker = self.during(Content="整理第一份资料")
        cloud_node._process_wecom_message(pending, "test", control_scope=idle)
        self.assertIn("没找到", self.outbound.call_args.args[-1])
        data = {"source": "wechat", "interactive_chat": cloud_node._chat_scope("person", "test"),
                "text": "another job", "append_to": ""}
        result = gateway.forward(json.dumps(data).encode(), "test")
        self.assertFalse(result["ok"])
        self.assertEqual(self.gateway_mock.submit.call_count, 1)
        self.outbound.reset_mock()
        self.message("text", Content="停止")
        self.check_stopped(worker)


@unittest.skipUnless(sys.platform == "win32", "Windows desktop")
class DesktopControl(unittest.TestCase):
    def test_supplement_button_preserves_expired_draft_and_skips_queue(self):
        from app.test_desktop_experience import ComposerTests
        case = ComposerTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        hud = case.hud
        case.entry.insert("1.0", "first")
        hud._submit_from_input()
        stream = hud._reply_stream
        stream.updates = mock.Mock(accepting=True)
        hud._conversation._title()
        button = hud._conversation.add_input
        self.assertTrue(button.winfo_manager())
        case.entry.insert("1.0", "second")
        photo = case.folder / "photo.png"
        picture(photo)
        hud._add_attachment(photo)
        stream.updates.offer.return_value = False
        button.invoke()
        self.assertEqual(case.entry.get("1.0", "end-1c"), "second")
        self.assertIn(photo, hud._attachments)
        stream.updates.offer.return_value = True
        button.invoke()
        self.assertFalse(hud._attachments)
        self.assertEqual(case.entry.get("1.0", "end-1c"), "")
        self.assertEqual(stream.updates.offer.call_args.args[0].attachments, (photo,))
        self.assertEqual(len(hud._pending_streams), 1)
        hud.orchestrator.submit.assert_called_once()
