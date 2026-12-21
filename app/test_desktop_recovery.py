"""Offline desktop recovery exercises. Providers are synthetic, local tools are real."""
import asyncio
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest import TestCase, mock

from app import agy_warm_pool as warm, desktop_actions as actions, runners
from app import test_action_integration as legacy
from app.test_desktop_actions import calls
from app.cli_stream import CliResult
from core.special_dates import manage_special_dates


class Recovery(TestCase):
    def setUp(self):
        self.ctx = legacy.DesktopIntegration()
        self.addCleanup(self.ctx.doCleanups)
        self.ctx.setUp()
        self.base = self.ctx.base
        self.send = self.ctx.send
        self.orch = self.ctx.orch
        self.orch._build_execution_chain = lambda primary, **kw: (primary, primary)

    def submit(self, text):
        done = threading.Event()
        with mock.patch.object(self.orch, "_on_busy_change", lambda busy: None if busy else done.set()):
            reply = self.ctx.submit(text)
            self.assertTrue(done.wait(5))
            return reply

    def test_blank_does_not_repeat_or_seed_history(self):
        self.send.side_effect = [" ", "second response"]
        self.assertIn("No final reply", self.submit("Please compare blue and green"))
        self.assertEqual(self.send.call_count, 1)
        self.assertIn("second response", self.submit("Actually compare red and green"))
        self.assertNotIn("No final reply", str(self.send.call_args))
        self.assertNotIn("blue and green", str(self.send.call_args))

    def test_auto_desktop_claims_first_handshake_exactly_once(self):
        from app import backends
        from app.test_sprint2_multimodal_and_pool import _FakeAgyProcess, _agy_result

        route = backends.RouteDecision("agy", "fixture", "low", "Fixture", "offline")
        backends.decide_route.return_value = route
        runner = self.orch._channels["desktop"].get_runner("agy")
        runner._enable_warm_pool_in_test = True
        self.enterContext(mock.patch("app.orchestrator_execution.inspect_agy_status", return_value={"logged_in": True}))
        self.enterContext(mock.patch.object(backends, "_find_agy_exe", return_value="agy.exe"))
        self.enterContext(mock.patch.object(backends, "resolve_working_proxy_env", return_value={}))
        self.enterContext(mock.patch.object(warm, "WinJobProcessGuard"))
        prepared = threading.Event()

        async def spawn(*args, **kwargs):
            return _FakeAgyProcess("prepared", [[_agy_result("prepared", "Welcome back.")]])

        launch = self.enterContext(mock.patch.object(asyncio, "create_subprocess_exec", side_effect=spawn))
        self.enterContext(mock.patch.object(warm, "register_jarvis_agy_session", side_effect=lambda *a, **kw: prepared.set()))
        with mock.patch.object(backends, "_is_test_runtime", return_value=False):
            self.orch.prewarm_desktop()
            self.orch.prewarm_desktop()
        self.assertTrue(prepared.wait(4))
        self.assertFalse(runner.is_alive)
        self.assertFalse(self.orch._channels["desktop"].turn_count)
        self.assertIn("Welcome back", self.submit("Long time no see"))
        launch.assert_awaited_once()
        self.assertEqual(self.orch._channels["desktop"].turn_count, 1)

    def test_desktop_no_prime_for_game_manual_mode_or_api(self):
        from app import backends
        runner = self.orch._channels["desktop"].get_runner("agy")
        start = self.enterContext(mock.patch.object(runner, "prewarm"))
        status = self.enterContext(mock.patch("app.orchestrator_execution.inspect_agy_status",
                                              return_value={"logged_in": True}))
        def attempt():
            asyncio.run_coroutine_threadsafe(self.orch._prewarm_desktop(), self.orch._loop).result(timeout=2)
        self.orch._mode = "gpt"
        attempt()
        self.orch._mode = "auto"
        backends.is_fullscreen_or_game_active.return_value = (True, "game")
        attempt()
        status.assert_not_called()
        backends.is_fullscreen_or_game_active.return_value = (False, "")
        attempt()
        start.assert_not_awaited()

    def test_unknown_runner_timeout(self):
        ask = mock.AsyncMock(side_effect=TimeoutError)
        with mock.patch.object(runners.DomesticOpenAIRunner, "ask", new=ask):
            self.assertIn("No final reply", self.submit("Please read my checklist"))
            self.assertEqual(ask.await_count, 1)

    def test_lost_ack(self):
        self.send.side_effect = [calls("openai", "Fixture40"), TimeoutError()]
        answer = self.submit("添加待办 Fixture40")
        self.assertIn("Write verified", answer)
        self.assertEqual(answer, answer.action_summary)
        path = self.base / "dashboard/todos.md"
        original = path.read_bytes()
        self.assertEqual(original.count(b"Fixture40"), 1)
        for edited in (original.replace(b"Fixture40", b"changed"), original * 2, b""):
            path.write_bytes(edited)
            self.assertIn("Outcome unknown", self.submit("/receipts"))
        self.assertEqual(self.send.call_count, 2)

    def test_edited_before_reply(self):
        def transport(*args, **kwargs):
            path = self.base / "dashboard/todos.md"
            if not path.exists() or b"Fixture40" not in path.read_bytes():
                return calls("openai", "Fixture40")
            path.write_bytes(path.read_bytes().replace(b"Fixture40", b"changed"))
            return ""
        self.send.side_effect = transport
        answer = self.submit("添加待办 Fixture40")
        self.assertIn("Outcome unknown", answer)
        self.assertEqual(answer, answer.action_summary)
        self.assertIn("Outcome unknown", self.submit("继续"))
        self.assertEqual(self.send.call_count, 2)

    def calendar(self, change=False):
        manage_special_dates("set_prefs", data_dir=self.base, builtins_enabled=False)
        manage_special_dates("add", data_dir=self.base, title="Lab Day", month=7, day=12, note="PrivateNote40")
        query = {"choices": [{"message": {"tool_calls": [{"id": "dates", "type": "function",
                 "function": {"name": "special_dates", "arguments": '{"action":"upcoming","days":366}'}}]}}]}
        def ask(*args, **kw):
            if self.send.call_count == 1:
                return query
            if change:
                manage_special_dates("add", data_dir=self.base, title="Change", month=7, day=11)
            return ""
        self.send.side_effect = ask
        answer = self.submit("查看未来366天的重要日子和纪念日")
        self.assertNotIn("PrivateNote40", answer)
        self.assertEqual(self.send.call_count, 2)
        return answer

    def test_local_read(self):
        answer = self.calendar()
        self.assertIn("Lab Day", answer)
        self.assertIn("07-12", answer)
        self.assertNotIn("Lab Day", self.orch._ensure_ledger().build_seed_context("desktop")[0])

    def test_revision_changed(self):
        self.assertIn("No final reply", self.calendar(True))

    def test_pending_cli_resume_before_old_checkpoint(self):
        from core.task_journal import save_task_checkpoint
        save_task_checkpoint("earlier", action_turn="older", data_dir=self.base)
        t = actions.DesktopTurn(self.base)
        t.supervised = True
        t.arm_cli()
        self.assertIn("No final reply", self.submit("resume"))
        self.assertIn("No final reply", self.submit("/receipts"))
        self.send.assert_not_called()

    def test_late_cleanup_does_not_clear_newer_turn(self):
        first, second = (actions.DesktopTurn(self.base) for _ in range(2))
        for t in (first, second):
            t.supervised = True
            t.arm_cli()
        first.returned()
        self.assertIn("No final reply", actions.recall(self.base, "en", interrupted_only=True))
        second.returned()
        self.assertEqual(actions.recall(self.base, "en", interrupted_only=True), "")

    def test_bad_journal_fails_closed(self):
        path = actions._path(self.base)
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"[]")
        turn = actions.DesktopTurn(self.base)
        turn.supervised = True
        with self.assertRaises(actions.NoAnswer):
            turn.arm_cli()
        self.assertIn("Receipt unavailable", self.submit("继续"))
        self.send.assert_not_called()

    def exchange(self, frames):
        t = actions.DesktopTurn(self.base)
        t.supervised = True
        self.session = warm.AgyWarmSession(("model", (), "folder", "persona"), 1, mock.Mock())
        self.session.conversation_id = "real-id"
        self.stream = mock.Mock(drain=mock.AsyncMock())
        self.session._proc = SimpleNamespace(stdin=self.stream)
        self.session._read_frame = mock.AsyncMock(side_effect=frames)
        async def run():
            token = actions.CURRENT.set(t)
            try:
                return await self.session.ask("offline", {}, lambda *args: ("fixture", {}),
                                              wall_timeout=5, idle_timeout=2, enforce_guards=False)
            finally:
                actions.CURRENT.reset(token)
        return asyncio.run(run())

    def test_transport_loss_before_first_frame(self):
        with self.assertRaises(warm.AgyWarmError) as raised:
            self.exchange([warm._TransportError("offline")])
        self.assertFalse(raised.exception.retry_one_off)
        self.stream.write.assert_called_once()
        self.assertIn("No final reply", self.submit("继续"))
        self.send.assert_not_called()

    def test_progress_then_timeout(self):
        frame = ("step_update", {"step_type": "agent_response", "text_delta": "unfinished"})
        with self.assertRaises(TimeoutError):
            self.exchange([frame, TimeoutError()])
        self.stream.write.assert_called_once()
        self.assertIn("No final reply", self.submit("继续"))

    def test_blank_terminal(self):
        with self.assertRaises(actions.NoAnswer):
            self.exchange([("result", {"status": "SUCCESS", "response": " "})])
        self.assertFalse(self.session.turn_count)

    def test_healthy_stream(self):
        frame = ("step_update", {"step_type": "agent_response", "text_delta": "ready"})
        reply, cid = self.exchange([frame, ("result", {"status": "SUCCESS", "response": ""})])
        self.assertEqual((reply, cid), ("ready", "real-id"))

    def test_ticket_rejected_before_work(self):
        from core.agy_quota import AgyQuotaExhaustedError
        with self.assertRaises(AgyQuotaExhaustedError):
            self.exchange([AgyQuotaExhaustedError()])
        self.assertEqual(actions.recall(self.base, "en", interrupted_only=True), "")

    def test_result_not_just_progress(self):
        for provider, first, final in (
            ("agy", {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "ok"}},
             {"event": "result", "result": {"status": "SUCCESS"}}),
            ("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
             {"type": "turn.completed"}),
        ):
            result = CliResult(provider)
            for frame in (first, final):
                result.feed((json.dumps(frame) + "\n").encode())
                self.assertEqual(result.terminal, frame is final)
            self.assertEqual(result.finish(), "ok")

    def test_correction_queued_during_failed_request(self):
        started, release, completed = (threading.Event() for _ in range(3))
        answers, failures = [], []

        def transport(*args, **kw):
            if not started.is_set():
                started.set()
                if not release.wait(5):
                    raise AssertionError("fixture was not released")
                raise TimeoutError("fixture")
            return "North on Friday"

        self.send.side_effect = transport
        self.orch.submit("Suggest a visit on Thursday", answers.append, failures.append)
        self.assertTrue(started.wait(5))
        self.orch.submit("Change the visit to Friday instead", lambda text: (answers.append(text), completed.set()),
                         failures.append)
        release.set()
        self.assertTrue(completed.wait(10))
        self.assertFalse(failures)
        self.assertEqual(len(answers), 2)
        self.assertIn("No final reply", answers[0])
        self.assertIn("North on Friday", answers[1])
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("Friday", str(self.send.call_args))

    def test_expired_resume_starts_cold_before_sending(self):
        session = warm.AgyWarmSession(("model", (), "folder", "persona"), 1, mock.Mock())
        async def start(*a, **kw):
            if kw.get("resume_conversation_id"):
                raise warm._TransportError("expired")
            session.conversation_id = "new-id"

        session._start = mock.AsyncMock(side_effect=start)
        session._send = mock.AsyncMock(return_value="done")
        session.aclose = mock.AsyncMock()
        build = mock.Mock(return_value=("current", {}))
        with mock.patch.object(warm, "retire_jarvis_agy_session"):
            reply = asyncio.run(session.ask("offline", {}, build, resume_conversation_id="expired",
                                            wall_timeout=3, idle_timeout=1, enforce_guards=False))
        self.assertEqual(reply, ("done", "new-id"))
        self.assertIsNone(build.call_args.args[0])
        self.assertEqual(session._start.await_count, 2)
        session._send.assert_awaited_once()

    def test_quota_after_progress_keeps_pending(self):
        from core.agy_quota import AgyQuotaExhaustedError
        step = ("step_update", {"step_type": "tool_call"})
        with self.assertRaises(AgyQuotaExhaustedError):
            self.exchange([step, AgyQuotaExhaustedError()])
        self.assertIn("No final reply", self.submit("继续"))
        self.send.assert_not_called()

    def test_cli_dispatch_interrupted_then_resume(self):
        async def ask(*args, **kw):
            t = actions.CURRENT.get()
            await asyncio.to_thread(t.arm_cli)
            raise ConnectionResetError("post-send")

        with mock.patch.object(runners.DomesticOpenAIRunner, "ask", new=mock.AsyncMock(side_effect=ask)) as wire:
            self.assertIn("No final reply", self.submit("Prepare a fixture"))
            self.assertIn("No final reply", self.submit("继续"))
            self.assertEqual(wire.await_count, 1)
        self.submit("新话题")
        self.assertEqual(actions.recall(self.base, "en", interrupted_only=True), "")

    def test_cli_receipt_retired_only_after_success(self):
        async def ask(*args, **kw):
            turn = actions.CURRENT.get()
            await asyncio.to_thread(turn.arm_cli)
            return "Regular answer"

        with mock.patch.object(runners.DomesticOpenAIRunner, "ask", new=ask):
            self.assertIn("Regular answer", self.submit("Explain a fixture"))
        self.assertEqual(actions.recall(self.base, "en", interrupted_only=True), "")

    def test_untrusted_read_not_rendered(self):
        from app import api_tool_loop
        turn = actions.DesktopTurn(self.base)
        turn.supervised = True
        query = {"choices": [{"message": {"tool_calls": [{"id": "u", "type": "function",
            "function": {"name": "special_dates", "arguments": '{"action":"upcoming","days":3}'}}]}}]}
        lookup = {"choices": [{"message": {"tool_calls": [{"id": "d", "type": "function",
            "function": {"name": "work_manual", "arguments": '{"ids":["special_dates"]}'}}]}}]}
        async def run():
            token = actions.CURRENT.set(turn)
            try:
                await api_tool_loop.run_api_tool_loop(mock.Mock(side_effect=[lookup, query, " "]),
                    {"messages": [{"role": "user", "content": "fixture"}]}, endpoint="fixture",
                    model="fixture", credential_tag="offline", user_text="近期重要日子", data_dir=self.base, tainted=True)
            finally:
                actions.CURRENT.reset(token)
        with self.assertRaises(actions.NoAnswer):
            asyncio.run(run())
        self.assertIsNone(turn.readback)

    def test_codex_interrupted_and_complete_streams(self):
        from app import backends
        route = backends.RouteDecision("codex", "fixture", "medium", "Fixture", "offline")

        async def run(complete, exit_code=0):
            async def spawn(*args, **kw):
                stdout = asyncio.StreamReader()
                stdout.feed_data(b'{"type":"item.completed","item":{"type":"agent_message","text":"draft"}}\n')
                if complete:
                    stdout.feed_data(b'{"type":"turn.completed"}\n')
                stdout.feed_eof()
                stderr = asyncio.StreamReader()
                stderr.feed_eof()
                return SimpleNamespace(stdin=mock.Mock(drain=mock.AsyncMock()), stdout=stdout, stderr=stderr,
                                       pid=1, returncode=exit_code, wait=mock.AsyncMock(return_value=exit_code))

            turn = actions.DesktopTurn(self.base, supervised=True)
            token = actions.CURRENT.set(turn)
            try:
                with mock.patch.object(backends, "WinJobProcessGuard"), mock.patch.object(
                        asyncio, "create_subprocess_exec", side_effect=spawn):
                    return await runners.CodexRunner()._run_exec(["fixture"], "example", self.base, {}, route)
            finally:
                actions.CURRENT.reset(token)

        with self.assertRaises(actions.NoAnswer):
            asyncio.run(run(False))
        with self.assertRaisesRegex(RuntimeError, "exit=7"):
            asyncio.run(run(True, exit_code=7))
        self.assertIn("No final reply", self.submit("继续"))
        self.assertEqual(asyncio.run(run(True)), "draft")
        self.send.assert_not_called()

    def test_healthy_cli_route_after_rejection(self):
        from core.agy_quota import AgyQuotaExhaustedError

        async def ask(*a, **kwargs):
            turn = actions.CURRENT.get()
            if not attempts:
                attempts.append("quota")
                await asyncio.to_thread(turn.arm_cli)
                await asyncio.to_thread(turn.rejected)
                raise AgyQuotaExhaustedError()
            attempts.append("allowed")
            return "Available route"

        attempts = []
        with mock.patch.object(runners.DomesticOpenAIRunner, "ask", new=ask):
            self.assertIn("Available route", self.submit("What is a fixture?"))
        self.assertEqual(attempts, ["quota", "allowed"])
        self.assertEqual(actions.recall(self.base, "en", interrupted_only=True), "")

    def test_storage_failure_before_cli_input(self):
        from app.cli_stream import drain_cli_process

        async def run():
            turn = actions.DesktopTurn(self.base, supervised=True)
            token = actions.CURRENT.set(turn)
            stream = asyncio.StreamReader()
            stream.feed_eof()
            proc = SimpleNamespace(stdin=mock.Mock(drain=mock.AsyncMock()), stdout=stream,
                                   stderr=stream, wait=mock.AsyncMock())
            try:
                with mock.patch.object(actions, "write_json", side_effect=OSError("storage unavailable")):
                    with self.assertRaises(actions.NoAnswer):
                        await drain_cli_process(proc, b"fixture", mock.Mock(), mock.Mock(),
                                                idle=1, wall=2, terminate=mock.Mock())
                proc.stdin.write.assert_not_called()
            finally:
                actions.CURRENT.reset(token)
        asyncio.run(run())

    def test_resume_after_verified_write_and_blank_answer(self):
        self.send.side_effect = ["earlier", calls("openai", "FixtureRepeat"), "", "unexpected"]
        self.submit("Explain a fixture")
        first = self.submit("添加待办 FixtureRepeat")
        self.assertIn("Write verified", first)
        for followup in ("继续", "resume"):
            self.assertEqual(first, self.submit(followup))
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual((self.base / "dashboard/todos.md").read_bytes().count(b"FixtureRepeat"), 1)
        self.assertEqual(actions.recall(self.base, "en", interrupted_only=True), first)


class AutoRecovery(TestCase):
    """Enter via desktop AUTO. Use real frame handling with disposable transports."""

    def setUp(self):
        from app import backends
        self.fixture = f = Recovery()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.submit, self.base, self.api = f.submit, f.base, f.send
        self.fast = backends.RouteDecision("agy", "hydrogen", "low", "Fast", "fixture")
        self.deep = backends.RouteDecision("domestic", "better", "high", "Deep", "fixture")
        self.primary = self.enterContext(mock.patch.object(backends, "decide_route", return_value=self.fast))
        self.select = self.enterContext(mock.patch.object(backends, "build_escalated_route", return_value=self.deep))
        self.enterContext(mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")))
        f.orch._build_execution_chain = lambda primary, **kw: (primary, *primary.fallbacks)
        self.api.return_value = "Resolved by backup"
        self.writes = []

    def warm_cli(self, *steps, answer="[ESCALATE:deep]"):
        async def ask(_runner, prompt, route, *a, **kw):
            session = warm.AgyWarmSession((route.model, (), "folder", "persona"), 1, mock.Mock())
            session.conversation_id = "synthetic"
            session._proc = SimpleNamespace(stdin=mock.Mock(drain=mock.AsyncMock(), write=self.writes.append))
            frames = [("step_update", {"step_type": s}) for s in steps]
            frames.append(("result", {"status": "SUCCESS", "response": answer}))
            session._read_frame = mock.AsyncMock(side_effect=frames)
            reply, _ = await session.ask("offline", {}, lambda *a: (prompt, {}), wall_timeout=5,
                                         idle_timeout=2, enforce_guards=False)
            return reply
        self.enterContext(mock.patch.object(runners.AgyRunner, "ask", new=ask))

    def test_fast_route_only_upgrades(self):
        self.warm_cli("thinking", "agent_response")
        reply = self.submit("Compare both options in detail")
        self.assertIn("Resolved by backup", reply)
        self.assertNotIn("ESCALATE", reply)
        self.assertEqual((len(self.writes), self.api.call_count), (1, 1))
        self.select.assert_called_once()
        self.assertEqual(self.select.call_args.kwargs["family_mode"], "auto")
        self.assertFalse(actions.recall(self.base, "en", interrupted_only=True))

    def test_startup_timeout_before_dispatch(self):
        from dataclasses import replace
        self.primary.return_value = replace(self.fast, fallbacks=(self.deep,))
        ask = self.enterContext(mock.patch.object(runners.AgyRunner, "ask", side_effect=TimeoutError()))
        self.assertIn("Resolved by backup", self.submit("Explain both choices"))
        self.assertEqual((ask.await_count, self.api.call_count), (1, 1))

    def test_successful_api_turn_retires_prior_interruption(self):
        async def lost(*args, **kw):
            actions.CURRENT.get().arm_cli()
            raise TimeoutError()
        with mock.patch.object(runners.AgyRunner, "ask", new=lost):
            self.assertIn("No final reply", self.submit("Compare test samples"))
        self.assertIn("No final reply", self.submit("继续"))
        self.primary.return_value = self.deep
        self.assertIn("Resolved by backup", self.submit("Explain something else"))
        self.assertFalse(actions.recall(self.base, "en", interrupted_only=True))
        self.assertEqual(self.api.call_count, 1)

    def test_tool_step_keeps_escalation_blocked(self):
        self.warm_cli("tool_call", "agent_response")
        self.assertIn("No final reply", self.submit("Book a slot"))
        self.assertIn("No final reply", self.submit("继续"))
        self.assertEqual(len(self.writes), 1)
        self.select.assert_not_called()
        self.api.assert_not_called()

    def test_unknown_step_fails_closed(self):
        self.warm_cli("future_frame")
        self.assertIn("No final reply", self.submit("Plan a meeting"))
        self.assertEqual(len(self.writes), 1)
        self.api.assert_not_called()

    def test_no_forced_retry_when_upgrade_is_same_route(self):
        self.warm_cli("thinking")
        self.select.return_value = self.fast
        self.assertIn("No final reply", self.submit("Compare two plans"))
        self.assertEqual(len(self.writes), 1)

    def test_second_hop_cannot_trigger_third_submission(self):
        from dataclasses import replace
        self.warm_cli("agent_response")
        self.select.return_value = replace(self.fast, model="deep", effort="high")
        self.assertIn("No final reply", self.submit("Compare two routes"))
        self.assertEqual(len(self.writes), 2)
        self.api.assert_not_called()

    def test_marker_with_body_is_never_a_dispatch_instruction(self):
        self.warm_cli("agent_response", answer="Use the north gate\n[ESCALATE:deep]")
        answer = self.submit("Which gate?")
        self.assertIn("north gate", answer)
        self.assertNotIn("ESCALATE", answer)
        self.select.assert_not_called()
        self.api.assert_not_called()

    def test_after_upgrade_real_local_action_writes_once(self):
        self.warm_cli("agent_response")
        self.api.side_effect = [calls("openai", "Auto431"), TimeoutError()]
        answer = self.submit("添加待办 Auto431")
        self.assertIn("Write verified", answer)
        self.assertEqual(self.submit("继续"), answer)
        self.assertEqual((len(self.writes), self.api.call_count), (1, 2))
        self.assertEqual((self.base/"dashboard/todos.md").read_bytes().count(b"Auto431"), 1)

    def test_post_send_timeout_cannot_fall_back(self):
        from dataclasses import replace
        self.primary.return_value = replace(self.fast, fallbacks=(self.deep,))
        async def timeout(*args, **kwargs):
            actions.CURRENT.get().arm_cli()
            raise TimeoutError()
        with mock.patch.object(runners.AgyRunner, "ask", new=timeout):
            self.assertIn("No final reply", self.submit("Arrange the booking"))
        self.api.assert_not_called()

    def test_cleanup_does_not_forget_newer_cli(self):
        old = actions.DesktopTurn(self.base, supervised=True)
        old.arm_cli()
        delayed = actions.DesktopTurn(self.base, supervised=True)
        latest = actions.DesktopTurn(self.base, supervised=True)
        latest.arm_cli()
        delayed.returned()
        self.assertIn("No final reply", actions.recall(self.base, "en", latest.key))

    def test_failed_api_does_not_retire_previous_cli(self):
        old = actions.DesktopTurn(self.base, supervised=True)
        old.arm_cli()
        self.primary.return_value = self.deep
        self.api.side_effect = TimeoutError()
        self.assertIn("No final reply", self.submit("Explain the options"))
        self.assertIn("No final reply", actions.recall(self.base, "en", old.key))

    def cold_cli(self, step):
        from app import backends, game_guard
        async def start(*cmd, **kwargs):
            stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
            for kind, payload in [("init", {"conversation_id": "fake431"}),
                                  ("step_update", {"step_type": step}),
                                  ("result", {"status": "SUCCESS", "response": "[ESCALATE:deep]"})]:
                stdout.feed_data((json.dumps({"event":kind, kind:payload})+"\n").encode())
            stdout.feed_eof()
            stderr.feed_eof()
            stdin = mock.Mock(drain=mock.AsyncMock(), write=self.writes.append)
            return SimpleNamespace(stdin=stdin, stdout=stdout, stderr=stderr, pid=123, returncode=0,
                                   wait=mock.AsyncMock(return_value=0))
        for obj, key, value in ((backends, "_find_agy_exe", "agy.exe"),
                                (backends, "_resolve_active_ring0_guard", None),
                                (backends, "resolve_working_proxy_env", {}),
                                (backends, "build_sanitized_agent_env", {}),
                                (game_guard, "prepare_agy_headless_env", {})):
            self.enterContext(mock.patch.object(obj, key, return_value=value))
        self.enterContext(mock.patch.object(game_guard, "WinJobProcessGuard"))
        self.enterContext(mock.patch.object(game_guard, "check_agy_ready"))
        self.enterContext(mock.patch.object(game_guard.asyncio, "create_subprocess_exec", side_effect=start))

    def test_cold_stream_routes(self):
        self.cold_cli("thinking")
        self.assertIn("Resolved by backup", self.submit("Compare the alternatives"))
        self.assertEqual((len(self.writes), self.api.call_count), (1, 1))

    def test_cold_stream_cannot_hide_tool(self):
        self.cold_cli("tool_call")
        self.assertIn("No final reply", self.submit("Reserve a time"))
        self.assertEqual(len(self.writes), 1)
        self.api.assert_not_called()
