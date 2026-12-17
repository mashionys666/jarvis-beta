from __future__ import annotations

import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event, local
from unittest import mock
from urllib.error import HTTPError

from app import brain_config, jarvis_hud
from app.style import brain_health, brain_probe, text_brain
from app.test_v101_brain_health import Clock, _http


class ProbeClock(Clock):
    def __init__(self) -> None:
        super().__init__()
        self.worker = local()

    def monotonic(self) -> float:
        return self.elapsed + getattr(self.worker, "elapsed", 0.0)


class BrainProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(brain_probe.os.environ, JARVIS_LIVE_LATENCY_PROBE="1"))
        self.catalog = self.enterContext(mock.patch("core.api_catalog.schedule"))
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = ProbeClock()
        self.patch(brain_probe, "time", self.clock)
        self.patch(brain_health, "time", self.clock)
        self.patch(brain_health, "private_style_dir", return_value=self.data)
        for name, value in (
            ("_LAST_STARTED", {}), ("_RUNNING", set()), ("_WAKE", Event()),
            ("_REQUESTED", set()), ("_BACKGROUND", None),
        ):
            self.patch(brain_probe, name, value)
        self.brains = self.patch(text_brain, "configured_http_brains", return_value=[])
        self.cli = self.patch(text_brain, "configured_cli_brain", side_effect=AssertionError("CLI probe"))
        self.opener = mock.Mock()
        self.opener.open.side_effect = AssertionError("unmocked probe transport")
        self.patch(brain_config, "build_smart_openers", return_value=[self.opener])
        self.call_http = self.patch(text_brain, "call_http", side_effect=AssertionError("unmocked rewrite"))

    def patch(self, obj, name, *args, **kwargs):
        return self.enterContext(mock.patch.object(obj, name, *args, **kwargs))

    def test_default_background_discovery_never_posts_a_prompt(self):
        with mock.patch.dict(brain_probe.os.environ, JARVIS_LIVE_LATENCY_PROBE=""):
            self.assertTrue(self.probe())
            self.catalog.assert_called_once()
            self.brains.assert_not_called()
            self.opener.open.assert_not_called()

    def probe(self) -> bool:
        return brain_probe.probe_configured_brains(self.data)

    def row(self, spec: dict) -> dict:
        key = brain_health.brain_key(spec)
        return brain_health.brain_health_snapshot(self.data)[brain_health.brain_id(key)]

    def record(self, spec: dict, elapsed: float, *, success: bool = True) -> None:
        brain_health.record_brain_result(brain_health.brain_key(spec), elapsed, success=success, data_dir=self.data)

    def rewrite(self, budget: float = 3.0) -> str:
        return text_brain.call_configured_text(
            "private reply", "private instructions", max_tokens=64, timeout_sec=budget, data_dir=self.data,
        )

    @staticmethod
    def answer() -> BytesIO:
        return BytesIO(json.dumps({"choices": [{"message": {"content": "好"}}]}).encode("utf-8"))

    def test_parallel_probe_seeds_real_latency_and_next_rewrite_chooses_fastest(self) -> None:
        slow, middle, fast = map(_http, ("slow", "middle", "fast"))
        self.brains.return_value = [slow, middle, fast, {"command": ["unused"]}]
        timings = {"slow": 4.4, "middle": 2.1, "fast": 0.6}
        barrier = Barrier(3)

        def open_probe(request, *, timeout):
            self.assertEqual(timeout, 8)
            self.assertEqual(request.method, "POST")
            payload = json.loads(request.data)
            self.assertEqual(payload["max_tokens"], 8)
            self.assertEqual(payload["messages"], [{"role": "user", "content": "回复：好"}])
            barrier.wait(timeout=2)
            self.clock.worker.elapsed = timings[payload["model"]]
            return self.answer()

        self.opener.open.side_effect = open_probe
        self.assertTrue(self.probe())
        self.assertEqual(self.opener.open.call_count, 3)
        for spec in (slow, middle, fast):
            self.assertAlmostEqual(self.row(spec)["ewma_sec"], timings[spec["model"]])
        self.brains.return_value.pop()
        self.call_http.side_effect = None
        self.call_http.return_value = "edited"
        self.assertEqual(self.rewrite(), "edited")
        self.assertEqual(self.call_http.call_args.args[0], fast)
        self.cli.assert_not_called()
        self.assertFalse((self.data / "rewrite_budget.json").exists())

    def test_fast_result_is_written_before_a_stalled_probe_hits_its_own_timeout(self) -> None:
        stalled, fast = map(_http, ("stalled", "fast"))
        self.brains.return_value = [stalled, fast]
        self.patch(brain_probe, "time", time)
        self.patch(brain_probe, "PROBE_TIMEOUT_SECONDS", 0.5)
        entered, seeded, release, finished = Event(), Event(), Event(), Event()
        record = brain_probe.record_brain_result

        def open_probe(request, **_opts):
            if json.loads(request.data)["model"] == stalled["model"]:
                entered.set()
                release.wait(3)
                finished.set()
            return self.answer()

        def observe(key, *args, **kwargs):
            record(key, *args, **kwargs)
            if key == brain_health.brain_key(fast):
                seeded.set()

        self.opener.open.side_effect = open_probe
        self.patch(brain_probe, "record_brain_result", side_effect=observe)
        with ThreadPoolExecutor(1) as executor:
            batch = executor.submit(self.probe)
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(seeded.wait(2))
                self.assertEqual(self.row(fast)["consecutive_failures"], 0)
                self.assertTrue(batch.result(timeout=2))
                self.assertFalse(finished.is_set())
                self.assertEqual(self.row(stalled)["ewma_sec"], 8.0)
            finally:
                release.set()
            self.assertTrue(finished.wait(2))

    def test_wire_token_cap_for_every_protocol(self) -> None:
        for protocol, model in (
            ("openai", "gpt-6-fixture"), ("openai_responses", "fixture"),
            ("anthropic", "fixture"), ("gemini", "fixture"),
        ):
            with self.subTest(protocol=protocol):
                self.opener.open.side_effect = OSError("fixture")
                with self.assertRaises(OSError):
                    brain_probe._probe_http(_http(model, protocol=protocol))
                payload = json.loads(self.opener.open.call_args.args[0].data)
                limits = {
                    "openai": payload.get("max_completion_tokens"),
                    "openai_responses": payload.get("max_output_tokens"),
                    "anthropic": payload.get("max_tokens"),
                    "gemini": payload.get("generationConfig", {}).get("maxOutputTokens"),
                }
                self.assertEqual(limits[protocol], 8)
                self.assertIn("回复：好", json.dumps(payload, ensure_ascii=False))

    def test_probe_success_resets_old_penalty_and_circuit(self) -> None:
        spec = _http("recovering")
        self.record(spec, 0.6)
        for _ in range(2):
            self.record(spec, 4, success=False)
        self.assertGreater(self.row(spec)["ewma_sec"], 4)
        self.assertGreater(self.row(spec)["open_until"], self.clock.time())

        def open_probe(*_args, **_opts):
            self.clock.worker.elapsed = 0.6
            return self.answer()

        self.brains.return_value = [spec]
        self.opener.open.side_effect = open_probe
        self.probe()
        row = self.row(spec)
        self.assertAlmostEqual(row["ewma_sec"], 0.6)
        self.assertEqual((row["consecutive_failures"], row["open_until"], row["failure_category"]), (0, 0, ""))

    def test_http_client_errors_open_long_circuit_without_latency_or_secrets(self) -> None:
        categories = {
            400: "http_client_error", 401: "authentication", 403: "permission",
            404: "model_unsupported", 429: "rate_limit_or_quota",
        }
        authority = "@".join(("hidden-user:hidden-password", "text.example.invalid"))
        url = f"https://{authority}/private-route?token=hidden-query"
        specs = {
            status: _http(f"fixture-{status}", base_url=url, api_key="hidden-key")
            for status in (*categories, 503)
        }
        self.brains.return_value = list(specs.values())
        for spec in specs.values():
            self.record(spec, 0.6)

        def open_probe(request, **_opts):
            status = int(json.loads(request.data)["model"].split("-")[-1])
            self.clock.worker.elapsed = 0.2
            raise HTTPError(request.full_url, status, "hidden-message", {}, BytesIO(b"hidden-body"))

        self.opener.open.side_effect = open_probe
        self.probe()
        for status, category in categories.items():
            with self.subTest(status=status):
                row = self.row(specs[status])
                self.assertEqual(row["failure_category"], category)
                self.assertEqual(row["open_until"], self.clock.time() + 1800)
                self.assertAlmostEqual(row["ewma_sec"], 0.6)
        self.assertEqual(self.row(specs[503])["failure_category"], "")
        self.assertAlmostEqual(self.row(specs[503])["ewma_sec"], 2.82)
        for diagnostics in (
            json.dumps(brain_health.brain_health_snapshot(self.data)),
            (self.data / "brain_health.json").read_text(encoding="utf-8"),
        ):
            for secret in ("hidden-user", "hidden-password", "private-route", "hidden-query",
                           "hidden-key", "hidden-message", "hidden-body"):
                self.assertNotIn(secret, diagnostics)

    def test_debounces_overlapping_and_recent_probes(self) -> None:
        self.brains.return_value = [_http("fixture")]
        entered, release = Event(), Event()

        def open_probe(*_args, **_opts):
            entered.set()
            release.wait(2)
            return self.answer()

        self.opener.open.side_effect = open_probe
        with ThreadPoolExecutor(1) as executor:
            first = executor.submit(self.probe)
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(self.probe())
            finally:
                release.set()
            self.assertTrue(first.result(timeout=2))
        self.clock.elapsed = 59.9
        self.assertFalse(self.probe())
        self.clock.elapsed = 60
        self.assertTrue(self.probe())
        self.assertEqual(self.opener.open.call_count, 2)

    def test_budget_cutoff_only_skips_short_timeouts(self) -> None:
        self.patch(text_brain, "time", self.clock)
        cases = (
            (0.3, 0.6, 0.8, TimeoutError(), False),
            (0.3, 0.6, 0.8, None, False),  # The outer deadline catches a late successful response.
            (0.3, 0.6, 1.0, TimeoutError(), True),
            (0.8, 1.6, 1.4, TimeoutError(), False),
            (0.8, 1.2, 1.4, TimeoutError(), True),
            (1.1, 1.2, 0.8, OSError(), True),
        )
        for index, (first_ewma, second_ewma, window, error, penalized) in enumerate(cases):
            with self.subTest(window=window, error=error, penalized=penalized):
                first, second = (_http(f"{index}-{label}") for label in ("first", "second"))
                self.clock.elapsed = 0
                self.brains.return_value = [first, second]
                self.record(first, first_ewma)
                self.record(second, second_ewma)
                before = self.row(second)

                windows = []

                def call(spec, *_args, timeout_sec, **_opts):
                    windows.append(timeout_sec)
                    if spec == first:
                        self.clock.elapsed += timeout_sec
                        raise TimeoutError
                    if error is None:
                        self.clock.elapsed += timeout_sec + 0.1
                        return "late"
                    self.clock.elapsed += timeout_sec if isinstance(error, TimeoutError) else 0.1
                    raise error

                self.call_http.reset_mock()
                self.call_http.side_effect = call
                budget = max(1.2, 2 * first_ewma) + window
                self.assertEqual(self.rewrite(budget), "")
                self.assertEqual([entry.args[0] for entry in self.call_http.call_args_list], [first, second])
                self.assertAlmostEqual(windows[1], window)
                self.assertEqual(self.row(first)["consecutive_failures"], 1)
                if penalized:
                    self.assertEqual(self.row(second)["consecutive_failures"], 1)
                else:
                    self.assertEqual(self.row(second), before)

    def test_no_candidate_queues_probe_in_hud_and_returns_immediately(self) -> None:
        slow = _http("slow")
        self.record(slow, 6)
        self.brains.return_value = [slow]
        wake = brain_probe._WAKE
        stop, entered, release = Event(), Event(), Event()

        class WaitUntilStopped:
            set = wake.set
            clear = wake.clear

            def wait(self, timeout):
                wake.wait(timeout)
                if stop.is_set():
                    raise StopIteration

        def run_probe(data_dir):
            self.assertEqual(data_dir, self.data)
            entered.set()
            release.wait(2)
            return True

        self.patch(brain_probe, "_WAKE", WaitUntilStopped())
        probe = self.patch(brain_probe, "probe_configured_brains", side_effect=run_probe)
        self.assertEqual(self.rewrite(), "")
        self.assertFalse(wake.is_set())
        self.patch(brain_probe, "_config_stamp", return_value=None)

        loop = brain_probe._background_loop

        def run_worker():
            try:
                loop()
            except StopIteration:
                pass

        self.patch(brain_probe, "_background_loop", run_worker)
        brain_probe.start_background_probe()
        try:
            started = time.monotonic()
            self.assertEqual(self.rewrite(), "")
            self.assertLess(time.monotonic() - started, 0.3)
            self.assertTrue(entered.wait(2))
            self.call_http.assert_not_called()
            probe.assert_called_once_with(self.data)
        finally:
            release.set()
            stop.set()
            wake.set()
            brain_probe._BACKGROUND.join(timeout=2)
        self.assertFalse(brain_probe._BACKGROUND.is_alive())

    def test_hud_startup_exception_is_swallowed_and_save_and_periodic_refresh_continue(self) -> None:
        config_path = self.data / "brain_config.json"
        self.patch(brain_config, "resolve_brain_config_path", return_value=config_path)
        probe = self.patch(brain_probe, "probe_configured_brains", side_effect=[RuntimeError("probe"), False, True, True])
        observed = []

        def tick(delay):
            observed.append(delay)
            self.clock.elapsed = next(times)
            if self.clock.elapsed == 21:
                brain_config.save_brain_config({}, config_path=config_path)

        times = iter((19, 20, 21, 80, 1820))
        wake = self.patch(brain_probe, "_WAKE", mock.Mock())
        wake.wait.side_effect = tick
        worker = self.patch(brain_probe, "Thread")
        self.patch(jarvis_hud.sys, "argv", ["hud"])
        self.patch(jarvis_hud, "_enable_dpi_awareness")
        self.patch(jarvis_hud, "SingleInstanceGuard").return_value.already_running = False
        self.patch(jarvis_hud.HudSettings, "from_env")
        hud = self.patch(jarvis_hud, "JarvisHUD").return_value
        hud._quit_requested = False
        self.assertEqual(jarvis_hud.main(), 0)
        hud.run.assert_called_once()
        self.assertTrue(worker.call_args.kwargs["daemon"])
        worker.return_value.start.assert_called_once()
        probe.assert_not_called()
        with self.assertRaises(StopIteration):
            worker.call_args.kwargs["target"]()
        self.assertEqual(probe.call_args_list, [mock.call(None)] * 4)
        self.assertEqual(observed[:2], [1, 1])


if __name__ == "__main__":
    unittest.main()
