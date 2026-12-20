"""Synthetic CLI pipes. No installed credentials, paid requests or desktop needed."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import agy_warm_pool, backends, desktop_actions, game_guard
from app.cli_stream import CliResult
from app.subscription_signals import FailureSignal, SubscriptionRejected, classify_failure, confirmed_exhaustion
from core.agy_quota import AgyQuotaExhaustedError


def agy(error):
    return {"event": "result", "result": {"status": "ERROR", "error": error}}


def codex(error):
    return {"type": "turn.failed", "error": error}


def wire(events):
    return b"\n".join(json.dumps(e).encode() if isinstance(e, dict) else e for e in events)


def result(provider, *events):
    stream = CliResult(provider)
    raw = wire(events)
    for offset in range(0, len(raw), 7):
        stream.feed(raw[offset:offset + 7])
    stream.finish()
    return stream


class EvidenceTests(unittest.TestCase):
    def test_only_fresh_raw_zero_from_unchanged_same_account_enters_paid_path(self):
        from app.test_sprint3_evolution_radar import _usage
        from core import agy_quota as quota

        now = datetime.now(timezone.utc)
        gemini = SimpleNamespace(provider="agy", model="Gemini Fixture")
        with quota._refresh_lock:
            pass  # Wait for any preceding module's background refresh to finish.
        with (
            mock.patch.object(quota, "_cached", None), mock.patch.object(quota, "_exhausted_until", {}),
            mock.patch.object(quota, "_fetch_agy_quota") as fetch,
            mock.patch.object(quota, "_start_background_refresh") as start,
            mock.patch.object(game_guard, "get_agy_credential_mtime", return_value=10) as credential,
        ):
            for fraction in (0.2, 0.001, -1):
                fetch.return_value = quota.parse_agy_usage_json(_usage(now, gemini_5h=fraction))
                quota.refresh_agy_quota_sync()
                quota.mark_agy_bucket_exhausted_429("gemini")
                self.assertIsNone(confirmed_exhaustion(gemini))
            fetch.return_value = quota.parse_agy_usage_json(_usage(now, gemini_weekly=0))
            credential.side_effect = [10, 11, 11]
            quota.refresh_agy_quota_sync()
            self.assertIsNone(confirmed_exhaustion(gemini))
            credential.side_effect = None
            quota.refresh_agy_quota_sync()
            fetch.reset_mock()
            self.assertEqual(confirmed_exhaustion(gemini).kind, "quota")
            self.assertIsNone(confirmed_exhaustion(SimpleNamespace(provider="agy", model="Claude Fixture")))
            stamp, raw = quota._cached
            with mock.patch.object(quota, "_cached", (stamp - quota.TTL_SEC, raw)):
                self.assertIsNone(confirmed_exhaustion(gemini))
            credential.return_value = 12
            self.assertIsNone(confirmed_exhaustion(gemini))
            start.assert_not_called()
            fetch.assert_not_called()

    def test_auth_quota_and_retry_have_separate_meanings(self):
        detail = {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "RATE_LIMIT_EXCEEDED"},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "7.5s"},
        ]}
        self.assertEqual(result("agy", agy(detail)).rejection, FailureSignal("rate_limit", 7.5))
        self.assertEqual(result("agy", agy({"status": "UNAUTHENTICATED"})).rejection, FailureSignal("auth"))
        self.assertEqual(result("agy", agy({"reason": "SUBSCRIPTION_EXPIRED"})).rejection, FailureSignal("quota"))
        self.assertEqual(result("codex", codex({"code": "usage_limit_reached"})).rejection, FailureSignal("quota"))
        self.assertEqual(result("codex", codex({"message": "Your access token could not be refreshed because "
                                                "your refresh token was already used."})).rejection,
                         FailureSignal("auth"))

    def test_opaque_diagnostics_and_permissions_never_authorize(self):
        for exc in [AgyQuotaExhaustedError(), game_guard.AgyOfflineError(), TimeoutError(),
                    RuntimeError("usage_limit_reached"), asyncio.CancelledError()]:
            self.assertIsNone(classify_failure(exc))
        for error in ["429", "HTTP 429", {"code": 401}, {"code": 403}, {"status": "RESOURCE_EXHAUSTED"},
                      {"code": 429, "retry_after": 3}, {"code": "access_denied"}, {"code": "context_length_exceeded"},
                      {"status": "PERMISSION_DENIED", "reason": "quota_exceeded"},
                      {"message": "Tool output: You’ve hit your usage limit."}]:
            for provider, frame in [("agy", agy(error)), ("codex", codex(error))]:
                with self.subTest(provider=provider, error=error):
                    self.assertIsNone(result(provider, frame).rejection)

    def test_work_or_ambiguous_data_invalidates_rejection(self):
        for provider, terminal, work in [
            ("codex", codex({"code": "usage_limit_reached"}),
             {"type": "item.started", "item": {"type": "command_execution"}}),
            ("agy", agy({"reason": "QUOTA_EXCEEDED"}),
             {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "first"}}),
        ]:
            for pending in [work, b"not-json", b"{", {"type": "unknown"}, b"[1]"]:
                self.assertIsNone(result(provider, pending, terminal).rejection)
                self.assertIsNone(result(provider, terminal, pending).rejection)
        quoted = {"type": "item.completed", "item": {"type": "agent_message", "text": "You’ve hit your usage limit."}}
        self.assertIsNone(result("codex", quoted, {"type": "turn.completed"}).rejection)
        self.assertIsNone(result("agy", {**agy({"code": "quota_exceeded"}), "tool_calls": [{}]}).rejection)
        self.assertIsNone(result("agy", {**agy({"code": "quota_exceeded"}), "status": "SUCCESS"}).rejection)
        self.assertIsNone(result("codex", {"type": "error", "message": "You’ve hit your usage limit."}).rejection)


def process(events):
    stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
    stdout.feed_data(wire(events) + b"\n")
    stdout.feed_eof()
    stderr.feed_eof()
    return SimpleNamespace(stdout=stdout, stderr=stderr, stdin=mock.Mock(drain=mock.AsyncMock()),
                           pid=0, returncode=1, wait=mock.AsyncMock(return_value=1))


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.turn = desktop_actions.DesktopTurn(self.base, supervised=True)
        self.addCleanup(desktop_actions.CURRENT.reset, desktop_actions.CURRENT.set(self.turn))

    async def warm(self, events):
        session = agy_warm_pool.AgyWarmSession(("gemini", (), "fixture", "scope"), 1, mock.Mock())
        session._proc = process(events)
        session.conversation_id = "fixture"
        await session.ask("unused", {}, lambda *_: ("fixture", {}), wall_timeout=2, idle_timeout=1, enforce_guards=False)

    async def cold(self, events):
        with (mock.patch.object(game_guard, "WinJobProcessGuard"),
              mock.patch.object(game_guard, "prepare_agy_headless_env", return_value={}),
              mock.patch.object(asyncio, "create_subprocess_exec", return_value=process(events))):
            return await game_guard.run_agy_async(
                ["fixture", "--output-format", "stream-json"], b"fixture", enforce_network_guard=False,
                enforce_game_guard=False, state_file=self.base / "breaker", cred_mtime_fn=lambda: 1)

    async def codex(self, events, partial=False):
        async def spawn(*args, **kw):
            if partial:
                Path(args[args.index("-o") + 1]).write_text("partial", encoding="utf-8")
            return process(events)
        with (mock.patch.object(backends, "WinJobProcessGuard"),
              mock.patch.object(asyncio, "create_subprocess_exec", side_effect=spawn)):
            return await backends.CodexRunner()._run_exec(["fixture"], "fixture", self.base, {},
                                                         SimpleNamespace(tag="fixture"))

    async def test_quota_from_both_agy_paths_clears_only_the_rejected_ticket(self):
        for adapter in [self.cold, self.warm]:
            with self.subTest(adapter=adapter.__name__), self.assertRaises(SubscriptionRejected) as caught:
                await adapter([{"event": "step_update", "step_update": {"step_type": "user_input"}},
                               agy({"reason": "QUOTA_EXCEEDED", "retry_after": 45})])
            self.assertEqual(classify_failure(caught.exception), FailureSignal("quota", 45))
            self.assertFalse(self.turn.cli_pending)
            self.assertFalse(desktop_actions.recall(self.base, "en", interrupted_only=True))

    async def test_auth_before_work_and_circuit_reset(self):
        with self.assertRaises(game_guard.AgyAuthCircuitOpenError) as caught:
            await self.cold([agy({"status": "UNAUTHENTICATED"})])
        self.assertFalse(self.turn.cli_pending)
        self.assertEqual(classify_failure(caught.exception), FailureSignal("auth"))
        with self.assertRaises(game_guard.AgyAuthCircuitOpenError) as preflight:
            game_guard.check_agy_ready(state_file=self.base / "breaker", cred_mtime_fn=lambda: 1,
                                       enforce_game_guard=False)
        self.assertEqual(classify_failure(preflight.exception), FailureSignal("auth"))
        game_guard.check_agy_ready(state_file=self.base / "breaker", cred_mtime_fn=lambda: 2,
                                   enforce_game_guard=False)

    async def test_codex_json_diagnostic_then_terminal_failure(self):
        message = "You’ve hit your usage limit. Try again later."
        with self.assertRaises(SubscriptionRejected) as caught:
            await self.codex([{"type": "thread.started"}, {"type": "turn.started"},
                              {"type": "error", "message": message}, codex({"message": message})])
        self.assertEqual(classify_failure(caught.exception), FailureSignal("quota"))
        self.assertFalse(self.turn.cli_pending)

    async def test_downstream_auth_failure_cannot_trip_subscription_breaker(self):
        frames = [{"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "lookup"}},
                  agy("Authentication required")]
        for adapter in [self.cold, self.warm]:
            with self.assertRaises(desktop_actions.NoAnswer):
                await adapter(frames)
            self.assertTrue(self.turn.cli_pending)
            self.assertFalse((self.base / "breaker").exists())
            self.turn.rejected()

    async def test_tool_activity_or_partial_answer_retains_pending_receipt(self):
        terminal = agy({"reason": "QUOTA_EXCEEDED"})
        frames = [{"event": "step_update", "step_update": {"step_type": "tool_call"}}, terminal]
        with self.assertRaises(agy_warm_pool.AgyWarmError) as caught:
            await self.warm(frames)
        self.assertTrue(caught.exception.work_uncertain)
        self.assertTrue(self.turn.cli_pending)
        self.turn.rejected()
        rc, _, _ = await self.cold(frames)
        self.assertEqual(rc, 1)
        self.assertTrue(self.turn.cli_pending)
        self.turn.rejected()
        with self.assertRaises(RuntimeError) as partial:
            await self.codex([codex({"code": "usage_limit_reached"})], partial=True)
        self.assertIsNone(classify_failure(partial.exception))
        self.assertTrue(self.turn.cli_pending)
