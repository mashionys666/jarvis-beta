from __future__ import annotations

import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest import mock

from app.style import brain_health, text_brain
from scripts import style_eval


def _http(model: str, **overrides) -> dict:
    return {
        "provider_id": model, "protocol": "openai", "model": model,
        "base_url": "https://text.example.invalid/v1", "api_key": "fixture-key", "use_proxy": "direct",
        **overrides,
    }


class Clock:
    def __init__(self) -> None:
        self.elapsed = 0.0

    def monotonic(self) -> float:
        return self.elapsed

    def time(self) -> float:
        return 1000 + self.elapsed


class BrainHealthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = Clock()
        self.enterContext(mock.patch.object(brain_health, "time", self.clock))
        self.enterContext(mock.patch.object(text_brain, "time", self.clock))
        self.enterContext(mock.patch.object(brain_health, "private_style_dir", return_value=self.data))
        self.http = self.enterContext(mock.patch.object(text_brain, "configured_http_brains", return_value=[]))
        self.cli = self.enterContext(mock.patch.object(text_brain, "configured_cli_brain", return_value=None))
        self.call_http = self.enterContext(mock.patch.object(text_brain, "call_http", return_value="ok"))
        self.call_cli = self.enterContext(mock.patch.object(text_brain, "call_cli", return_value="cli text"))
        self.path = self.data / "brain_health.json"

    def _call(self, *specs: dict, budget: float = 3.0) -> str:
        self.http.return_value = list(specs)
        return text_brain.call_configured_text("body", "system", max_tokens=50, timeout_sec=budget)

    def _record(self, spec: dict, elapsed: float, *, success: bool = True) -> None:
        brain_health.record_brain_result(brain_health.brain_key(spec), elapsed, success=success)

    def _state(self, spec: dict) -> dict:
        return brain_health.brain_health_snapshot()[brain_health.brain_id(brain_health.brain_key(spec))]

    def test_ranks_known_fast_then_unknown_in_config_order_then_known_slow(self) -> None:
        fast, slow, first, second = map(_http, ("measured-fast", "measured-slow", "prior-first", "prior-second"))
        self._record(fast, 0.6)
        self._record(slow, 4.2)
        self.call_http.side_effect = ["", "ok"]
        self.assertEqual(self._call(slow, first, second, fast), "ok")
        self.assertEqual([call.args[0] for call in self.call_http.call_args_list], [fast, first])
        self.assertAlmostEqual(self.call_http.call_args_list[0].kwargs["timeout_sec"], 1.2)
        self.assertAlmostEqual(self.call_http.call_args_list[1].kwargs["timeout_sec"], 1.5)

    def test_caps_attempts_at_two_and_each_timeout_at_remaining_budget(self) -> None:
        first, second, third = map(_http, ("first", "second", "third"))
        self._record(first, 1.25)

        def call(spec, *_args, timeout_sec, **_opts):
            self.clock.elapsed += timeout_sec
            raise TimeoutError()

        self.call_http.side_effect = call
        self.assertEqual(self._call(first, first.copy(), second, third), "")
        self.assertEqual([call.args[0] for call in self.call_http.call_args_list], [first, second])
        self.assertEqual([call.kwargs["timeout_sec"] for call in self.call_http.call_args_list], [2.5, 0.5])
        self.assertEqual(self.clock.elapsed, 3.0)
        self.assertEqual(self._state(first)["consecutive_failures"], 1)
        self.assertAlmostEqual(self._state(first)["ewma_sec"], 3.275)
        # The second timeout had only half a second of the rewrite budget.
        self.assertNotIn(brain_health.brain_id(brain_health.brain_key(second)), brain_health.brain_health_snapshot())

    def test_generation_estimate_gives_a_fast_probe_enough_time_to_write(self) -> None:
        first = _http("fast-probe")
        self._record(first, 0.5)

        def generate(_spec, *_args, timeout_sec, **_opts):
            self.clock.elapsed += min(1.8, timeout_sec)
            if timeout_sec < 1.8:
                raise TimeoutError
            return "edited"

        self.call_http.side_effect = generate
        answer, source = text_brain.call_configured_text_with_source(
            "body", "system", max_tokens=400, timeout_sec=3.0, candidates=[first], generation_tokens=240,
        )
        self.assertEqual((answer, source), ("edited", first))
        self.assertAlmostEqual(self.call_http.call_args.kwargs["timeout_sec"], 2.5)

    def test_preferred_window_leaves_a_fallback_even_with_a_long_generation_estimate(self) -> None:
        for tokens in (60, 360):
            with self.subTest(tokens=tokens):
                preferred, backup = (_http(f"{tokens}-{label}") for label in ("preferred", "backup"))
                self.clock.elapsed = 0
                self._record(preferred, 0.5)
                self._record(backup, 0.4)

                def generate(spec, *_args, timeout_sec, **_opts):
                    if spec == preferred:
                        self.clock.elapsed += timeout_sec
                        raise TimeoutError
                    self.clock.elapsed += 0.4
                    return "fallback"

                self.call_http.reset_mock()
                self.call_http.side_effect = generate
                self.assertEqual(text_brain.call_configured_text_with_source(
                    "body", "system", max_tokens=400, timeout_sec=3.0, candidates=[backup, preferred],
                    prefer=lambda spec: spec == preferred, generation_tokens=tokens, first_attempt_share=0.7,
                ), ("fallback", backup))
                first_call, second_call = self.call_http.call_args_list
                self.assertEqual((first_call.args[0], second_call.args[0]), (preferred, backup))
                first_window, second_window = (call.kwargs["timeout_sec"] for call in (first_call, second_call))
                self.assertGreaterEqual(first_window, 3.0 * 0.7)
                self.assertAlmostEqual(second_window, 3.0 - first_window)
                self.assertGreater(second_window, 0.4)

    def test_timeout_ranks_brain_after_an_untried_candidate(self) -> None:
        stalled, untried = map(_http, ("stalled", "untried"))

        def timeout(_spec, *_args, timeout_sec, **_opts):
            self.clock.elapsed += timeout_sec
            raise TimeoutError()

        self.call_http.side_effect = timeout
        self.assertEqual(self._call(stalled), "")
        self.assertEqual(self._state(stalled)["ewma_sec"], 8.0)

        self.call_http.reset_mock(side_effect=True)
        # Both candidates are eligible at this budget, including the 8 s EWMA.
        self.assertEqual(self._call(stalled, untried, budget=6), "ok")
        self.assertEqual([call.args[0] for call in self.call_http.call_args_list], [untried])

    def test_cold_start_tries_two_unknown_brains_within_three_seconds(self) -> None:
        first, second = map(_http, ("first", "second"))

        def call(spec, *_args, timeout_sec, **_opts):
            if spec == first:
                self.clock.elapsed += timeout_sec
                raise TimeoutError()
            self.clock.elapsed += 0.6
            return "second answer"

        self.call_http.side_effect = call
        self.assertEqual(self._call(first, second), "second answer")
        self.assertEqual([call.args[0] for call in self.call_http.call_args_list], [first, second])
        self.assertEqual([call.kwargs["timeout_sec"] for call in self.call_http.call_args_list], [1.5, 1.5])
        self.assertAlmostEqual(self.clock.elapsed, 2.1)
        self.assertAlmostEqual(self._state(second)["ewma_sec"], 0.6)

    def test_consecutive_successes_lower_ewma_and_restore_priority(self) -> None:
        recovering, untried = map(_http, ("recovering", "untried"))
        self._record(recovering, 1.5, success=False)

        for expected in (5.78, 4.226, 3.1382):
            self._record(recovering, 0.6)
            self.assertAlmostEqual(self._state(recovering)["ewma_sec"], expected)

        self.assertEqual(self._call(untried, recovering), "ok")
        self.assertEqual([call.args[0] for call in self.call_http.call_args_list], [recovering])

    def test_two_fast_failures_still_do_not_try_a_third_candidate(self) -> None:
        first, second, third = map(_http, ("first", "second", "third"))
        self.call_http.side_effect = [OSError("broken"), "", "unused"]
        self.assertEqual(self._call(first, second, third), "")
        self.assertEqual([call.args[0] for call in self.call_http.call_args_list], [first, second])
        self.assertEqual(self.clock.elapsed, 0)

    def test_circuit_opens_for_90_seconds_then_success_clears_it(self) -> None:
        fast, backup = map(_http, ("fast", "backup"))
        self._record(fast, 0.6)
        self._record(backup, 1.0)
        responses = iter((
            TimeoutError(), "fallback", OSError("backup unavailable"), OSError("fast unavailable"), "recovered",
        ))

        def call(spec, *_args, **_opts):
            self.clock.elapsed += 0.1 if spec == fast else 1.0
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

        self.call_http.side_effect = call
        self.assertEqual(self._call(fast, backup), "fallback")
        self.assertEqual(self._state(fast)["consecutive_failures"], 1)
        self.assertEqual(self._state(fast)["open_until"], 0)
        self.assertEqual(self._call(fast, backup), "")
        self.assertEqual(
            [call.args[0] for call in self.call_http.call_args_list], [fast, backup, backup, fast],
        )
        self.assertEqual(self._state(fast)["consecutive_failures"], 2)
        self.assertAlmostEqual(self._state(fast)["open_until"], 1092.2)

        self.call_http.reset_mock()
        self.clock.elapsed = 92.1
        self.assertEqual(self._call(fast), "")
        self.call_http.assert_not_called()
        self.clock.elapsed = 92.3
        self.assertEqual(self._call(fast), "recovered")
        self.assertEqual([call.args[0] for call in self.call_http.call_args_list], [fast])
        self.assertEqual(self._state(fast)["consecutive_failures"], 0)
        self.assertEqual(self._state(fast)["open_until"], 0)

    def test_ignores_completion_after_attempt_deadline_and_falls_back(self) -> None:
        first, second = map(_http, ("first", "second"))
        self._record(first, 0.6)

        def call(spec, *_args, timeout_sec, **_opts):
            if spec == first:
                self.clock.elapsed += timeout_sec + 0.1
                return "late"
            self.clock.elapsed += 0.4
            return "fallback"

        self.call_http.side_effect = call
        self.assertEqual(self._call(first, second, budget=2.75), "fallback")
        self.assertAlmostEqual(self.call_http.call_args_list[0].kwargs["timeout_sec"], 1.2)
        self.assertAlmostEqual(self.call_http.call_args_list[1].kwargs["timeout_sec"], 1.45)
        self.assertEqual(self._state(first)["consecutive_failures"], 1)

    def test_blocked_transport_cannot_extend_budget_or_start_a_duplicate(self) -> None:
        stalled, healthy = map(_http, ("stalled", "healthy"))
        entered, release, done = Event(), Event(), Event()
        self.addCleanup(release.set)

        def call(spec, *_args, **_opts):
            if spec == stalled:
                entered.set()
                release.wait(3)
                done.set()
            return "ok"

        self.call_http.side_effect = call
        with mock.patch.object(text_brain, "time", time):
            started = time.monotonic()
            self.assertEqual(self._call(stalled, budget=0.15), "")
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic() - started, 0.45)
            self.assertEqual(self._call(stalled, healthy, budget=0.15), "ok")
        release.set()
        self.assertTrue(done.wait(1))
        self.assertEqual([call.args[0] for call in self.call_http.call_args_list], [stalled, healthy])
        # The outer timeout ended a budget-limited 0.15 s attempt.
        self.assertNotIn(brain_health.brain_id(brain_health.brain_key(stalled)), brain_health.brain_health_snapshot())

    def test_cli_discovery_and_calls_require_budget_of_eight_seconds(self) -> None:
        cli = {"provider_id": "cli", "command": ["fixture-cli"], "model": "model"}
        self.cli.return_value = cli
        self.assertEqual(self._call(budget=3), "")
        self.assertEqual(self._call(budget=7.99), "")
        self.cli.assert_not_called()
        self.call_cli.assert_not_called()
        self.assertEqual(self._call(budget=8), "cli text")
        self.cli.assert_called_once()
        self.assertEqual(self.call_cli.call_args.kwargs["timeout_sec"], 1.5)

    def test_open_or_too_slow_candidates_return_immediately(self) -> None:
        slow, opened = map(_http, ("slow", "opened"))
        self._record(slow, 4.51)
        self._record(opened, 0.1, success=False)
        self._record(opened, 0.1, success=False)
        started = time.monotonic()
        self.assertEqual(self._call(slow, opened), "")
        self.assertLess(time.monotonic() - started, 0.3)
        self.assertEqual(self.clock.elapsed, 0)
        self.call_http.assert_not_called()
        self.cli.assert_not_called()

    def test_corrupt_state_recovers_and_snapshot_does_not_write(self) -> None:
        spec = _http("fixture")
        self.assertEqual(brain_health.brain_health_snapshot(), {})
        self.assertFalse(self.path.exists())
        self.path.write_text("{bad", encoding="utf-8")
        self.assertEqual(brain_health.brain_health_snapshot(), {})
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{bad")
        self._record(spec, 0.5)
        original = brain_health.brain_health_snapshot()
        rows = json.loads(self.path.read_text(encoding="utf-8"))
        rows["f" * 64] = {"ewma_sec": "invalid"}
        self.path.write_text(json.dumps(rows), encoding="utf-8")
        self.assertEqual(brain_health.brain_health_snapshot(), original)
        self.assertEqual(self._state(spec)["ewma_sec"], 0.5)

    def test_write_error_preserves_in_process_observations_and_retries(self) -> None:
        spec = _http("fixture")
        with mock.patch.object(brain_health, "write_json", side_effect=PermissionError):
            self._record(spec, 0.5, success=False)
            self.assertEqual(self._state(spec)["consecutive_failures"], 1)
        self._record(spec, 1.0, success=False)
        self.assertEqual(self._state(spec)["consecutive_failures"], 2)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved, brain_health.brain_health_snapshot())

    def test_concurrent_observations_do_not_lose_failures(self) -> None:
        spec = _http("fixture")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: self._record(spec, 0.5, success=False), range(2)))
        self.assertEqual(self._state(spec)["consecutive_failures"], 2)

    def test_snapshot_and_disk_omit_secrets_but_keys_distinguish_credentials_and_urls(self) -> None:
        authority = "@".join(("url-user:url-secret", "api.example.invalid"))
        url = f"https://{authority}/private-path?token=query-secret"
        spec = _http("fixture", base_url=url, api_key="raw-api-secret")
        changed_key = {**spec, "api_key": "other-raw-secret"}
        changed_query = {**spec, "base_url": url.replace("query-secret", "other-query-secret")}
        for candidate, seconds in ((spec, 0.5), (changed_key, 1.0), (changed_query, 2.0)):
            self._record(candidate, seconds)
            self.assertEqual(self._state(candidate)["ewma_sec"], seconds)
        snapshot = brain_health.brain_health_snapshot()
        self.assertEqual(len(snapshot), 3)
        self.assertEqual(self._state(spec)["endpoint"], "api.example.invalid")
        for value in (json.dumps(snapshot), self.path.read_text(encoding="utf-8")):
            for secret in ("api_key", "raw-api-secret", "url-user", "url-secret", "private-path", "query-secret"):
                self.assertNotIn(secret, value)

    def test_eval_prefers_a_different_actual_author_and_allows_same_model_fallback(self) -> None:
        first, second = map(_http, ("first", "second"))
        self._record(second, 0.5)
        self._record(first, 1.0)
        calls = []
        good = json.dumps(dict.fromkeys(style_eval.DIMENSIONS, 4))

        def call(spec, _prompt, system, *, timeout_sec, **_opts):
            reviewing = system == style_eval.JUDGE_PROMPT
            calls.append((spec, reviewing, timeout_sec))
            if not reviewing:
                return "draft"
            return good if spec == second else ""

        self.call_http.side_effect = call
        case = style_eval.load_cases()[:1]
        scores, errors = style_eval.evaluate([first, second], case)
        self.assertEqual(scores, {"second / second": [json.loads(good)]})
        self.assertEqual(errors, [])
        self.assertEqual([(spec, judge) for spec, judge, _ in calls], [(second, False), (first, True), (second, True)])
        self.assertTrue(all(timeout <= 30 for _, _, timeout in calls))
