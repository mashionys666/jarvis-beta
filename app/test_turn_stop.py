"""Opt-in desktop stops against isolated synthetic transports, never real accounts."""
import asyncio
from io import BytesIO
import threading
from unittest import TestCase, mock
from urllib.error import HTTPError

from app import api_tool_loop, backends, desktop_actions, runners
from app import test_action_integration as fixtures
from app.test_desktop_actions import calls
from app.test_reply_preview import chat_delta


class DesktopTurnStop(TestCase):
    def setUp(self):
        self.native_http = runners.DomesticOpenAIRunner._call_sync
        self.ctx = fixtures.DesktopIntegration()
        self.addCleanup(self.ctx.doCleanups)
        self.ctx.setUp()
        self.orch = self.ctx.orch
        self.entered, self.release = threading.Event(), threading.Event()
        self.addCleanup(self.release.set)

    def submit(self, text="为什么天空呈现蓝色？", **kwargs):
        events = []
        finished = threading.Event()

        def record(kind, content=""):
            events.append((kind, content))
            if kind != "preview":
                finished.set()

        handle = self.orch.submit(text, lambda t: record("done", t), lambda e: record("error", e),
                                  on_partial=lambda t: record("preview", t),
                                  on_stopped=lambda: record("stopped"), **kwargs)
        return handle, events, finished

    def wait(self):
        self.entered.set()
        if not self.release.wait(8):
            raise TimeoutError("synthetic transport did not get released")

    def wire_http(self, open_request):
        self.ctx.send.side_effect = lambda *args, **kw: self.native_http(None, *args, **kw)
        return self.enterContext(mock.patch.object(runners, "open_model_request", side_effect=open_request))

    def test_queued_turn_never_runs_or_stops_its_predecessor(self):
        def send(*args, **kwargs):
            self.wait()
            return "first answer"

        self.ctx.send.side_effect = send
        first, reply, done = self.submit()
        self.assertTrue(self.entered.wait(5))
        second, events, stopped = self.submit("添加待办 garden")
        self.assertEqual(second.phase, "queued")
        self.assertTrue(second.cancel())
        self.assertTrue(stopped.wait(5))
        self.assertEqual(events, [("stopped", "")])
        self.assertEqual(second.phase, "done")
        self.assertFalse(second.cancel())
        self.assertTrue(first.can_cancel)
        self.release.set()
        self.assertTrue(done.wait(5))
        self.assertEqual(reply[-1][0], "done")
        self.assertFalse(first.cancel())
        self.ctx.send.assert_called_once()

    def test_dropped_response_cannot_dispatch_a_tool_or_poison_a_new_request(self):
        def send(*args, **kwargs):
            if not self.entered.is_set():
                self.wait()
                returned.set()
                return calls("openai", "garden")
            return "fresh answer"

        returned = threading.Event()
        self.ctx.send.side_effect = send
        checkpoint = self.enterContext(mock.patch("app.orchestrator_execution.save_task_checkpoint"))
        handle, events, stopped = self.submit("添加待办 garden")
        self.assertTrue(self.entered.wait(5))
        self.assertEqual(handle.phase, "waiting")
        self.assertTrue(handle.cancel())
        self.assertFalse(handle.cancel())
        self.assertTrue(stopped.wait(5))
        self.assertEqual(events, [("stopped", "")])
        self.assertFalse(self.orch._get_channel("desktop").busy)
        second, reply, done = self.submit()
        self.assertTrue(done.wait(5))
        self.assertIn("fresh answer", reply[-1][1])
        self.release.set()
        self.assertTrue(returned.wait(5))
        self.assertFalse(second.cancel())
        self.assertEqual(self.ctx.send.call_count, 2)
        self.assertFalse((self.ctx.base / "dashboard" / "todos.md").exists())
        self.assertNotIn("garden", str(self.ctx.send.call_args.args[3]))
        self.assertNotIn("garden", str(self.orch._get_channel("desktop").recent_dialogue))
        checkpoint.assert_not_called()

    def test_tool_itself_is_protected_but_its_summary_can_be_stopped(self):
        self.check_post_tool(True)

    def test_receipt_still_accompanies_a_completed_reply(self):
        self.check_post_tool(False)

    def check_post_tool(self, interrupt):
        real = api_tool_loop.execute_structured_tool
        post_tool, complete = threading.Event(), threading.Event()
        self.addCleanup(complete.set)

        def tool(*args, **kwargs):
            self.wait()
            return real(*args, **kwargs)

        def send(*args, **kwargs):
            if not self.entered.is_set():
                return calls("openai", "garden")
            post_tool.set()
            if not complete.wait(8):
                raise TimeoutError("post-tool reply not released")
            return "Added."

        self.ctx.send.side_effect = send
        dispatch = self.enterContext(mock.patch.object(api_tool_loop, "execute_structured_tool", side_effect=tool))
        handle, events, done = self.submit("添加待办 garden")
        self.assertTrue(self.entered.wait(5))
        self.assertFalse(handle.can_cancel)
        self.assertFalse(handle.cancel())
        self.release.set()
        self.assertTrue(post_tool.wait(5))
        if interrupt:
            self.assertTrue(handle.cancel())
            self.assertTrue(done.wait(5))
            self.assertEqual(events, [("stopped", "")])
            self.assertTrue(handle.has_receipt)
        complete.set()
        self.assertTrue(done.wait(5))
        if not interrupt:
            self.assertEqual([event for event, _ in events], ["done"])
            self.assertIn("Write verified", events[0][1].action_summary)
        self.assertIn("Write verified", self.ctx.submit("/receipts"))
        dispatch.assert_called_once()
        self.assertEqual((self.ctx.base / "dashboard" / "todos.md").read_text(encoding="utf-8").count("garden"), 1)

    def test_late_stream_cannot_restore_retracted_preview_or_enter_history(self):
        paused, ended = threading.Event(), threading.Event()
        release = self.release

        class Stream(BytesIO):
            def readline(self):
                line = super().readline()
                if line == b"data: [DONE]\n":
                    paused.set()
                    release.wait(8)
                return line

            def close(self):
                super().close()
                ended.set()

        stream = Stream(chat_delta(content="短波散射更强。") + b"data: [DONE]\n")
        request = self.wire_http([stream])
        handle, events, stopped = self.submit()
        self.assertTrue(paused.wait(5))
        ready = threading.Event()
        self.orch._loop.call_soon_threadsafe(ready.set)
        self.assertTrue(ready.wait(5))
        self.assertEqual(events, [("preview", "短波散射更强。")])
        self.assertTrue(handle.cancel())
        self.assertTrue(stopped.wait(5))
        self.release.set()
        self.assertTrue(ended.wait(5))
        self.assertEqual(events[1:], [("preview", ""), ("stopped", "")])
        self.assertFalse(self.orch._get_channel("desktop").recent_dialogue)
        request.assert_called_once()

    def test_late_rejection_never_replays_in_non_streaming_mode(self):
        def reject(*args, **kwargs):
            self.wait()
            raise HTTPError("https://example.invalid", 400, "rejection", {}, BytesIO(b"unsupported stream"))

        def send(*args, **kwargs):
            try:
                return self.native_http(None, *args, **kwargs)
            finally:
                ended.set()

        ended = threading.Event()
        request = self.wire_http(reject)
        self.ctx.send.side_effect = send
        handle, events, stopped = self.submit()
        self.assertTrue(self.entered.wait(5))
        self.assertTrue(handle.cancel())
        self.assertTrue(stopped.wait(5))
        self.release.set()
        self.assertTrue(ended.wait(5))
        request.assert_called_once()
        self.assertEqual(events, [("stopped", "")])

    def test_only_the_owner_can_make_the_wait_interruptible(self):
        async def ask(*args, **kwargs):
            stop = api_tool_loop.HTTP_STOP.get()
            return await asyncio.create_task(stop.wait_for_response(lambda _: self.wait() or "ok", {}))

        self.enterContext(mock.patch.object(runners.DomesticOpenAIRunner, "ask", new=ask))
        handle, events, done = self.submit()
        self.assertTrue(self.entered.wait(5))
        self.assertEqual(handle.phase, "running")
        self.assertFalse(handle.cancel())
        self.release.set()
        self.assertTrue(done.wait(5))
        self.assertEqual(events[-1][0], "done")

    def test_cli_dispatch_stops_without_replay_and_retains_recovery_marker(self):
        async def sent(*args, **kwargs):
            desktop_actions.CURRENT.get().arm_cli()
            await asyncio.to_thread(self.wait)
            raise TimeoutError()

        cli = backends.RouteDecision("codex", "fixture", "medium", "CLI", "fixture")
        api = backends.decide_route.return_value
        self.orch._build_execution_chain = lambda primary, **kw: (primary, api)
        with mock.patch.object(backends, "decide_route", return_value=cli), \
             mock.patch.object(runners.CodexRunner, "ask", side_effect=sent) as ask:
            handle, events, done = self.submit()
            self.assertTrue(self.entered.wait(5))
            self.assertTrue(handle.cancel())
            self.assertTrue(done.wait(5))
            self.assertEqual(events, [("stopped", "")])
            self.assertFalse(handle.cancel())
            self.release.set()
            ask.assert_awaited_once()
        self.ctx.send.assert_not_called()

        # Explicitly stopping the next unrelated API request does not retire the CLI receipt.
        self.entered.clear()
        self.release.clear()
        self.ctx.send.side_effect = lambda *a, **kw: self.wait() or "discard"
        handle, events, stopped = self.submit("What lights the moon?")
        self.assertTrue(self.entered.wait(5))
        self.assertTrue(handle.cancel())
        self.assertTrue(stopped.wait(5))
        self.release.set()
        self.assertEqual(events, [("stopped", "")])
        self.assertIn("No final reply", self.ctx.submit("继续"))
        self.ctx.send.assert_called_once()

    def test_provider_permission_failure_is_never_counted_as_an_answer(self):
        from app import task_path
        self.orch._task_paths = task_path.TaskPaths()
        route = backends.RouteDecision("agy", "fixture", "high", "CLI", "fixture")
        self.orch._build_execution_chain = lambda primary, **kw: (primary, primary)
        async def denied(*args, **kwargs):
            desktop_actions.CURRENT.get().arm_cli()
            raise desktop_actions.PermissionBlocked
        with mock.patch.object(backends, "decide_route", return_value=route), \
             mock.patch.object(runners.AgyRunner, "ask", side_effect=denied) as ask:
            _, events, done = self.submit()
            self.assertTrue(done.wait(4))
            self.assertRegex(events[-1][1], "approval|授权")
            ask.assert_awaited_once()
        trace = self.orch._task_paths.snapshot()["turns"][0]
        self.assertEqual(trace["state"], "failed")

    def test_stopping_http_fallback_does_not_trigger_another_retry(self):
        def send(*args, **kwargs):
            if self.ctx.send.call_count == 1:
                raise RuntimeError("fixture unavailable")
            self.wait()
            raise TimeoutError()

        self.orch._build_execution_chain = lambda primary, **kw: (primary, primary, primary)
        self.ctx.send.side_effect = send
        handle, events, stopped = self.submit()
        self.assertTrue(self.entered.wait(5))
        self.assertTrue(handle.cancel())
        self.release.set()
        self.assertTrue(stopped.wait(5))
        self.assertEqual(events, [("stopped", "")])
        self.assertEqual(self.ctx.send.call_count, 2)

    def test_abandoned_file_does_not_become_an_implicit_attachment(self):
        source = self.ctx.base / "example.txt"
        source.write_text("fixture", encoding="utf-8")
        self.ctx.send.side_effect = lambda *a, **kw: self.wait() or "discard"
        handle, events, stopped = self.submit("Summarize the document", attachments=[source])
        self.assertTrue(self.entered.wait(5))
        self.assertTrue(handle.cancel())
        self.assertTrue(stopped.wait(5))
        self.release.set()
        self.assertEqual(events, [("stopped", "")])
        self.assertFalse(self.orch._get_channel("desktop").recent_attachments)

    def test_mobile_and_scheduled_turns_expose_no_stop(self):
        async def fake_turn(*args, **kwargs):
            args[1]("ok")

        with mock.patch.object(self.orch, "_handle_submit", new=fake_turn), \
             mock.patch.object(self.orch, "_run_scheduled_turn", new=fake_turn):
            for opts in ({"channel": "mobile"}, {"background_plan": True}):
                handle, events, done = self.submit(**opts)
                self.assertIsNone(handle)
                self.assertTrue(done.wait(5))
                self.assertEqual(events[-1][0], "done")
