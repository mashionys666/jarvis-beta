"""Unit & smoke tests for Windows Game Guard, agy Auth Circuit Breaker, and Tunnel Shutdown."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import proc as jarvis_proc
from app import backends, game_guard, router  # noqa: E402
from app.backends import AgyRunner, CodexRunner, SessionOrchestrator  # noqa: E402
from app.config import HudSettings  # noqa: E402
from app.router import RouteDecision  # noqa: E402
from scripts import dream_consolidate  # noqa: E402


class GameGuardAndCircuitBreakerTests(unittest.TestCase):
    def test_game_guard_latency_under_5ms_and_zero_subprocesses(self) -> None:
        # Warm-up call
        game_guard.is_fullscreen_or_game_active()

        with mock.patch("subprocess.Popen", side_effect=AssertionError("Popen forbidden")), mock.patch(
            "subprocess.run", side_effect=AssertionError("run forbidden")
        ):
            # Also verify cold uncached snapshot latency
            t_cold = time.perf_counter()
            game_guard._scan_active_game_process(cache_ttl_sec=0.0)
            cold_ms = (time.perf_counter() - t_cold) * 1000.0

            t0 = time.perf_counter()
            iterations = 10
            for _ in range(iterations):
                active, reason = game_guard.is_fullscreen_or_game_active()
                self.assertIsInstance(active, bool)
                self.assertIsInstance(reason, str)
            avg_ms = ((time.perf_counter() - t0) * 1000.0) / iterations

        self.assertLess(avg_ms, 5.0, f"Expected <5ms per check, got {avg_ms:.2f}ms (cold={cold_ms:.2f}ms)")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only ctypes notification state test")
    def test_quns_busy_2_is_ignored_while_d3d_3_triggers(self) -> None:
        # QUNS_BUSY (2) = ordinary maximized Chrome/IDE window -> MUST NOT block!
        def _fake_quns_busy(ptr):
            ptr._obj.value = 2
            return 0

        def _fake_quns_d3d(ptr):
            ptr._obj.value = 3
            return 0

        with mock.patch.object(game_guard._shell32, "SHQueryUserNotificationState", side_effect=_fake_quns_busy):
            fs_on, _ = game_guard._query_d3d_notification_state()
            self.assertFalse(fs_on)

        with mock.patch.object(game_guard._shell32, "SHQueryUserNotificationState", side_effect=_fake_quns_d3d):
            fs_on, reason = game_guard._query_d3d_notification_state()
            self.assertTrue(fs_on)
            self.assertEqual(reason, "d3d_fullscreen")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only rundll32 PATH blocker test")
    def test_headless_env_blocks_rundll32_and_disables_auto_update(self) -> None:
        env = game_guard.prepare_agy_headless_env({"PATH": r"C:\Windows\System32"})
        self.assertEqual(env.get("AGY_CLI_DISABLE_AUTO_UPDATE"), "1")
        resolved = shutil.which("rundll32", path=env["PATH"])
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertEqual(Path(resolved).resolve(), (game_guard.HEADLESS_BIN_DIR / "rundll32.exe").resolve())

        # Spawning the stub must fail immediately in kernel with WinError 193 (ERROR_BAD_EXE_FORMAT), 0 windows
        with self.assertRaises(OSError):
            jarvis_proc.popen(
                [resolved, "url.dll,FileProtocolHandler", "https://accounts.google.com/o/oauth2/auth"],
                **game_guard.win_subprocess_kwargs(),
            )

    def test_circuit_breaker_fail_fast_kill_and_mtime_auto_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / ".agy_auth_state.json"
            fake_mtime = [1700000000.0]
            cred_fn = lambda: fake_mtime[0]

            # Child script simulating expired agy.exe printing OAuth prompt then hanging 60s
            fake_agy_code = (
                "import sys, time\n"
                "sys.stderr.write('Authentication required. Please visit the URL to log in:\\n')\n"
                "sys.stderr.write('https://accounts.google.com/o/oauth2/auth?client_id=test\\n')\n"
                "sys.stderr.write('Waiting for authentication (timeout 60s)...\\n')\n"
                "sys.stderr.flush()\n"
                "time.sleep(60)\n"
            )

            t0 = time.perf_counter()
            with self.assertRaises(game_guard.AgyAuthCircuitOpenError):
                game_guard.run_agy_sync(
                    [sys.executable, "-c", fake_agy_code],
                    timeout=15.0,
                    state_file=state_file,
                    cred_mtime_fn=cred_fn,
                    enforce_game_guard=False,
                )
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 1.5, f"Expected fail-fast kill <1.5s, took {elapsed:.2f}s")
            self.assertTrue(state_file.is_file())

            # Subsequent call must fail in <5ms with ZERO subprocesses spawned
            with mock.patch("subprocess.Popen", side_effect=AssertionError("Must not spawn when tripped")):
                t1 = time.perf_counter()
                with self.assertRaises(game_guard.AgyAuthCircuitOpenError):
                    game_guard.run_agy_sync(
                        [sys.executable, "-c", "print('ok')"],
                        state_file=state_file,
                        cred_mtime_fn=cred_fn,
                        enforce_game_guard=False,
                    )
                self.assertLess((time.perf_counter() - t1) * 1000.0, 5.0)

            # Async runner also blocked immediately while tripped, then auto-recovers after agy login updates mtime
            async def _verify_async_and_recovery() -> None:
                with self.assertRaises(game_guard.AgyAuthCircuitOpenError):
                    await game_guard.run_agy_async(
                        [sys.executable, "-c", "print('ok')"],
                        state_file=state_file,
                        cred_mtime_fn=cred_fn,
                        enforce_game_guard=False,
                    )
                # Simulate user running `agy login` -> credential mtime advances
                fake_mtime[0] += 120.0
                rc, out, _err = await game_guard.run_agy_async(
                    [sys.executable, "-c", 'print(\'{"response":"recovered"}\')'],
                    state_file=state_file,
                    cred_mtime_fn=cred_fn,
                    enforce_game_guard=False,
                )
                self.assertEqual(rc, 0)
                self.assertIn("recovered", out)
                self.assertFalse(state_file.exists())

            asyncio.run(_verify_async_and_recovery())

    def test_mid_game_forces_https_chain_and_defers_dream(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(router, "get_brain_config", return_value={"routing_slots": {}}),
        ):
            orch = SessionOrchestrator(settings=HudSettings(), ledger_path=Path(td) / "ledger.db")
            try:
                primary = RouteDecision(
                    provider="agy",
                    model="Gemini 4 Carbon (High)",
                    effort="high",
                    tag="Carbon·High",
                    reason="test",
                    fallbacks=(
                        RouteDecision(provider="codex", model="gpt-6.2-sol", effort="high", tag="GPT", reason="fb"),
                        RouteDecision(provider="domestic", model="deepseek-chat", effort="medium", tag="DS", reason="fb2"),
                    ),
                )
                chain = orch._build_execution_chain(primary, game_active=True, game_reason="d3d_fullscreen+league of legends.exe")
                providers = [r.provider for r in chain]
                self.assertNotIn("agy", providers)
                self.assertNotIn("codex", providers)
                self.assertEqual(providers[0], "domestic")
                self.assertTrue(all(p in ("domestic", "watergate", "watergate_openai", "watergate_gemini") or p.startswith("custom:") for p in providers))

                # Direct runner guards also block subprocesses during active game
                with mock.patch("app.backends.is_fullscreen_or_game_active", return_value=(True, "game_process:league of legends.exe")), mock.patch(
                    "app.game_guard.is_fullscreen_or_game_active", return_value=(True, "game_process:league of legends.exe")
                ):
                    with self.assertRaises(game_guard.GameGuardActiveError):
                        asyncio.run(AgyRunner().ask("hi", primary, [], []))
                    with self.assertRaises(game_guard.GameGuardActiveError):
                        asyncio.run(CodexRunner().ask("hi", primary, [], []))
                    dream_res = dream_consolidate.run_dream(dry_run=True)
                    self.assertTrue(str(dream_res["status"]).startswith("DEFERRED_GAME_ACTIVE"))
            finally:
                orch.shutdown()

    def test_smart_proxy_strips_dead_7897_and_detects_live_7890(self) -> None:
        def _fake_port_check(host: str, port: int, timeout: float = 0.05) -> bool:
            return port == 7890

        with mock.patch.object(game_guard, "_is_local_port_listening", side_effect=_fake_port_check), mock.patch.object(
            game_guard, "_read_wininet_proxy", return_value=None
        ):
            base = {
                "HTTP_PROXY": "http://127.0.0.1:7897",
                "HTTPS_PROXY": "http://127.0.0.1:7897",
                "http_proxy": "http://127.0.0.1:7897",
                "PATH": r"C:\Windows\System32",
            }
            resolved = game_guard.resolve_working_proxy_env(base, candidate_ports=(7890, 7897))
            self.assertEqual(resolved.get("HTTP_PROXY"), "http://127.0.0.1:7890")
            self.assertEqual(resolved.get("HTTPS_PROXY"), "http://127.0.0.1:7890")
            self.assertNotIn("http_proxy", resolved)
            self.assertIn("127.0.0.1", resolved.get("NO_PROXY", ""))

        # When NO local proxy is listening at all, dead :7897 is cleanly stripped instead of poisoning requests
        with mock.patch.object(game_guard, "_is_local_port_listening", return_value=False), mock.patch.object(
            game_guard, "_read_wininet_proxy", return_value=None
        ):
            resolved_none = game_guard.resolve_working_proxy_env(
                {"HTTPS_PROXY": "http://127.0.0.1:7897"},
                candidate_ports=(7890, 7897),
            )
            self.assertNotIn("HTTPS_PROXY", resolved_none)
            self.assertNotIn("HTTP_PROXY", resolved_none)

    def test_offline_guard_skips_agy_without_tripping_permanent_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / ".agy_auth_state.json"
            cred_fn = lambda: 1700000000.0

            # 1) Pre-flight unreachable Google OAuth -> raises AgyOfflineError with 0 subprocesses and NO state file
            with mock.patch.object(
                game_guard, "is_google_oauth_reachable", return_value=(False, "TimeoutError:timed out")
            ), mock.patch("subprocess.Popen", side_effect=AssertionError("Must not spawn agy while offline")):
                with self.assertRaises(game_guard.AgyOfflineError):
                    game_guard.run_agy_sync(
                        [r"C:\Tools\agy\bin\agy.exe", "models"],
                        state_file=state_file,
                        cred_mtime_fn=cred_fn,
                        enforce_game_guard=False,
                    )
                self.assertFalse(state_file.exists())

            # 2) Mid-flight network drop causing agy to print OAuth prompt -> does NOT lock breaker if OAuth unreachable & refresh_token intact
            fake_agy_code = (
                "import sys\n"
                "sys.stderr.write('Authentication required. Please visit the URL to log in:\\n')\n"
                "sys.stderr.flush()\n"
            )
            reach_calls = [(True, "proxy:127.0.0.1:7890"), (False, "ConnectionResetError:EOF")]
            with mock.patch.object(
                game_guard, "is_google_oauth_reachable", side_effect=lambda *a, **kw: reach_calls.pop(0)
            ), mock.patch.object(
                game_guard,
                "inspect_agy_credential_metadata",
                return_value={"exists": True, "has_refresh_token": True, "last_written": 1700000000.0},
            ):
                with self.assertRaises(game_guard.AgyOfflineError):
                    game_guard.run_agy_sync(
                        [sys.executable, "-c", fake_agy_code],
                        state_file=state_file,
                        cred_mtime_fn=cred_fn,
                        enforce_game_guard=False,
                        enforce_network_guard=True,
                    )
                self.assertFalse(state_file.exists(), "Transient offline timeout must NOT lock .agy_auth_state.json!")


class PostGameGuaranteedResumeTests(unittest.TestCase):
    @staticmethod
    def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.01) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return bool(predicate())

    def test_scenario_a_mid_game_expiry_defers_zero_io_survives_offline_and_resumes(self) -> None:
        """Defer maintenance during the game, then resume the network-dependent work when connectivity returns."""
        with tempfile.TemporaryDirectory() as td:
            maint_file = Path(td) / ".deferred_maint.json"
            env_state = {"game_on": True, "network_ready": False}
            guard_calls: list[bool] = []
            dream_calls: list[int] = []

            def _fake_guard(*, sweep_done_today: bool = False) -> dict:
                guard_calls.append(bool(sweep_done_today))
                return {"alerts": []}

            def _fake_dream(target_date=None, dry_run: bool = False, lookback_days: int = 3) -> dict:
                dream_calls.append(1)
                if env_state["game_on"]:
                    return {"status": "DEFERRED_GAME_ACTIVE(game_process:league of legends.exe)", "staged": []}
                if not env_state["network_ready"]:
                    return {"status": "DEFERRED_OFFLINE(TimeoutError:oauth2 unreachable)", "staged": []}
                return {"status": "OK", "staged": ["- [Dream待审→life.md] [2026-11-29 | ttl:perm] 打完游戏自动恢复"]}

            with (
                mock.patch.object(
                    backends,
                    "is_fullscreen_or_game_active",
                    side_effect=lambda: (
                        env_state["game_on"],
                        "game_process:league of legends.exe" if env_state["game_on"] else "",
                    ),
                ),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "run_memory_guard", side_effect=_fake_guard),
                mock.patch.object(dream_consolidate, "run_dream", side_effect=_fake_dream),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            ):
                orch = SessionOrchestrator(
                    settings=HudSettings(idle_timeout_sec=1),
                    deferred_maint_file=maint_file,
                    ledger_path=Path(td) / "ledger_a.db",
                    startup_dream_delay_sec=3600.0,
                    game_poll_sec=0.04,
                    offline_poll_sec=0.06,
                )
                try:
                    # Simulate an active session that idles out while LoL is running
                    def _seed_expired_session() -> None:
                        ch = orch._channels["desktop"]
                        ch.runners["domestic"]._recent_turns.append(("hi", "ok"))
                        ch.last_active = time.monotonic() - 10.0
                        assert orch._has_session_event is not None
                        orch._has_session_event.set()

                    orch._loop.call_soon_threadsafe(_seed_expired_session)

                    self.assertTrue(
                        self._wait_until(lambda: maint_file.is_file() and not orch._any_alive()),
                        "Expected mid-game session expiry to persist .deferred_maint.json",
                    )
                    # Let multiple watchdog game-poll ticks run while game is still active
                    time.sleep(0.12)
                    self.assertEqual(guard_calls, [], "run_memory_guard must be 100% suppressed mid-game!")
                    self.assertEqual(dream_calls, [], "run_dream must be 100% suppressed mid-game!")
                    persisted_mid_game = json.loads(maint_file.read_text(encoding="utf-8"))
                    self.assertTrue(persisted_mid_game["sweep_pending"])
                    self.assertTrue(persisted_mid_game["dream_pending"])

                    # Sweep on game exit while the network-dependent Dream stays pending.
                    env_state["game_on"] = False
                    self.assertTrue(
                        self._wait_until(lambda: len(guard_calls) >= 1 and len(dream_calls) >= 1),
                        "Expected post-game watchdog tick to run sweep_done_today=True and attempt Dream",
                    )
                    self.assertEqual(guard_calls, [True])
                    self.assertFalse(orch._sweep_pending)
                    self.assertTrue(orch._dream_pending, "DEFERRED_OFFLINE must NOT drop _dream_pending!")
                    assert orch._has_session_event is not None
                    self.assertTrue(orch._has_session_event.is_set(), "_has_session_event must stay set while dream_pending!")
                    self.assertTrue(maint_file.is_file())
                    persisted_offline = json.loads(maint_file.read_text(encoding="utf-8"))
                    self.assertFalse(persisted_offline["sweep_pending"])
                    self.assertTrue(persisted_offline["dream_pending"])

                    # Restored connectivity lets Dream resume and clear its pending ledger.
                    env_state["network_ready"] = True
                    self.assertTrue(
                        self._wait_until(lambda: not orch._dream_pending and not maint_file.exists()),
                        "Expected Dream to resume when connectivity returns and clear .deferred_maint.json",
                    )
                    self.assertEqual(guard_calls, [True], "sweep_done_today=True must not re-run unnecessarily")
                    self.assertGreaterEqual(len(dream_calls), 2)
                    self.assertFalse(orch._sweep_pending)
                    self.assertFalse(orch._dream_pending)
                    self.assertFalse(maint_file.exists())
                finally:
                    orch.shutdown()

    def test_scenario_b_shutdown_preserves_pending_ledger_and_cold_boot_resumes(self) -> None:
        """Scenario B: App quits while sweep_pending=True, dream_pending=True -> next SessionOrchestrator cold-loads .deferred_maint.json and resumes both."""
        with tempfile.TemporaryDirectory() as td:
            maint_file = Path(td) / ".deferred_maint.json"
            env_state = {"game_on": True}
            guard_calls: list[bool] = []
            dream_calls: list[int] = []

            def _fake_guard(*, sweep_done_today: bool = False) -> dict:
                guard_calls.append(bool(sweep_done_today))
                return {"alerts": []}

            def _fake_dream(target_date=None, dry_run: bool = False, lookback_days: int = 3) -> dict:
                dream_calls.append(1)
                return {"status": "OK", "staged": []}

            with (
                mock.patch.object(
                    backends,
                    "is_fullscreen_or_game_active",
                    side_effect=lambda: (
                        env_state["game_on"],
                        "d3d_fullscreen" if env_state["game_on"] else "",
                    ),
                ),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "run_memory_guard", side_effect=_fake_guard),
                mock.patch.object(dream_consolidate, "run_dream", side_effect=_fake_dream),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            ):
                orch1 = SessionOrchestrator(
                    settings=HudSettings(idle_timeout_sec=1),
                    deferred_maint_file=maint_file,
                    ledger_path=Path(td) / "ledger_b1.db",
                    startup_dream_delay_sec=3600.0,
                    game_poll_sec=0.05,
                    offline_poll_sec=0.05,
                )

                def _seed_expired() -> None:
                    ch = orch1._channels["desktop"]
                    ch.runners["domestic"]._recent_turns.append(("q", "a"))
                    ch.last_active = time.monotonic() - 10.0
                    assert orch1._has_session_event is not None
                    orch1._has_session_event.set()

                orch1._loop.call_soon_threadsafe(_seed_expired)
                self.assertTrue(
                    self._wait_until(
                        lambda: maint_file.is_file() and orch1._sweep_pending and orch1._dream_pending
                    )
                )
                self.assertEqual(guard_calls, [])
                self.assertEqual(dream_calls, [])

                # User quits app / shuts down PC before post-game tick can run
                orch1.shutdown()
                self.assertTrue(maint_file.is_file(), "shutdown() must NOT clear .deferred_maint.json!")
                saved = json.loads(maint_file.read_text(encoding="utf-8"))
                self.assertTrue(saved["sweep_pending"])
                self.assertTrue(saved["dream_pending"])
                self.assertEqual(guard_calls, [], "shutdown() during game must do zero disk sweep")

                # Next boot after game has ended -> new SessionOrchestrator cold-loads and resumes immediately
                env_state["game_on"] = False
                orch2 = SessionOrchestrator(
                    settings=HudSettings(),
                    deferred_maint_file=maint_file,
                    ledger_path=Path(td) / "ledger_b2.db",
                    startup_dream_delay_sec=3600.0,  # Proves cold-loaded ledger wakes watchdog immediately without waiting 45s!
                    game_poll_sec=0.04,
                    offline_poll_sec=0.04,
                )
                try:
                    self.assertTrue(
                        self._wait_until(lambda: not maint_file.exists() and not orch2._dream_pending),
                        "Expected cold-started SessionOrchestrator to resume both sweep_done and Dream automatically",
                    )
                    self.assertEqual(guard_calls, [True])
                    self.assertEqual(len(dream_calls), 1)
                    self.assertFalse(orch2._sweep_pending)
                    self.assertFalse(orch2._dream_pending)
                finally:
                    orch2.shutdown()

    def test_scenario_c_instant_post_game_chat_routing_restores_claude_gpt_gemini(self) -> None:
        """Scenario C: Chat during game routes via HTTPS (DeepSeek); 1ms after game closes, next turn routes back to Claude/GPT/Gemini with zero manual reset."""
        tiers_stub = {
            "fast": "gemini-4-hydrogen",
            "carbon_med": "gemini-4-carbon",
            "carbon_high": "gemini-4-carbon",
            "neon_high": "gemini-4-neon",
            "claude_med": "claude-sonnet-4-6",
            "claude_high": "claude-opus-4-6",
            "gpt_go": "gpt-6.2-sol",
            "gpt_deep": "gpt-6.2-astra",
        }
        with tempfile.TemporaryDirectory() as td:
            maint_file = Path(td) / ".deferred_maint.json"
            game_flag = {"on": True}
            routes_seen: list[tuple[str, str | None]] = []

            async def _fake_runner_ask(prompt, route, vault_cards, guard_alerts, attachments=None, recent_handoff="", **_):
                routes_seen.append((route.provider, route.model))
                return "执行完毕。"

            with (
                mock.patch.dict("os.environ", {"DOMESTIC_MODEL": "deepseek-chat"}),
                mock.patch.object(router, "get_brain_config", return_value={"routing_slots": {}}),
                mock.patch.object(router, "get_model_tiers", return_value=tiers_stub),
                mock.patch.object(backends, "get_model_tiers", return_value=tiers_stub),
                mock.patch.object(router, "_is_overseas_reachable", return_value=True),
                mock.patch.object(
                    backends,
                    "is_fullscreen_or_game_active",
                    side_effect=lambda: (game_flag["on"], "game_process:cs2.exe" if game_flag["on"] else ""),
                ),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "run_memory_guard", return_value={"alerts": []}),
                mock.patch.object(backends, "load_recent_blackbox_handoff", return_value=""),
                mock.patch.object(backends, "_snapshot_core_files", return_value={}),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            ):
                orch = SessionOrchestrator(
                    settings=HudSettings(mode="auto"),
                    deferred_maint_file=maint_file,
                    ledger_path=Path(td) / "ledger_c.db",
                    startup_dream_delay_sec=3600.0,
                )
                try:
                    for name in ("agy", "codex", "domestic"):
                        orch._channels["desktop"].runners[name].ask = _fake_runner_ask  # type: ignore[method-assign]

                    def _ask(msg: str) -> str:
                        done_evt = threading.Event()
                        out: dict[str, str] = {}
                        orch.submit(
                            msg,
                            on_done=lambda r: (out.setdefault("v", r), done_evt.set()),
                            on_error=lambda e: (out.setdefault("v", f"ERR:{e}"), done_evt.set()),
                            channel="desktop",
                        )
                        self.assertTrue(done_evt.wait(timeout=5.0))
                        return out["v"]

                    # Lock channel to Claude before/during game, plus test explicit Claude/GPT/Gemini mid-game
                    _ask("切换成 Claude")
                    self.assertEqual(orch._channels["desktop"].sticky_mode, "claude")

                    game_flag["on"] = True
                    _ask("帮我审阅引言逻辑")
                    self.assertEqual(routes_seen[-1], ("domestic", "deepseek-chat"))
                    _ask("/gpt 排查异步竞态")
                    self.assertEqual(routes_seen[-1], ("domestic", "deepseek-chat"))
                    _ask("/gemini 快速看下日程")
                    self.assertEqual(routes_seen[-1], ("domestic", "deepseek-chat"))

                    # 1ms after game exits -> zero manual reset, sticky Claude + explicit GPT/Gemini all restore immediately!
                    game_flag["on"] = False
                    r_claude = _ask("继续审阅第二章实验设计")
                    self.assertEqual(routes_seen[-1][0], "agy")
                    self.assertIn("claude", str(routes_seen[-1][1]))
                    self.assertNotIn("实况说明", r_claude)

                    _ask("/gpt 排查异步竞态")
                    self.assertEqual(routes_seen[-1][0], "codex")
                    self.assertIn("gpt", str(routes_seen[-1][1]))

                    _ask("/gemini 快速看下日程")
                    self.assertEqual(routes_seen[-1][0], "agy")
                    self.assertIn("gemini", str(routes_seen[-1][1]))
                finally:
                    orch.shutdown()

    def test_startup_dream_catchup_requeues_offline_and_resumes_online(self) -> None:
        """Persist a pending startup Dream after DEFERRED_OFFLINE and resume it when connectivity returns."""
        with tempfile.TemporaryDirectory() as td:
            maint_file = Path(td) / ".deferred_maint.json"
            network_state = {"on": False}
            dream_calls: list[int] = []

            def _fake_dream(target_date=None, dry_run: bool = False, lookback_days: int = 3) -> dict:
                dream_calls.append(1)
                if not network_state["on"]:
                    return {"status": "DEFERRED_OFFLINE(TimeoutError)", "staged": []}
                return {"status": "SKIP_NO_NEW_USER_CHAT", "staged": []}

            with (
                mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(dream_consolidate, "run_dream", side_effect=_fake_dream),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            ):
                orch = SessionOrchestrator(
                    settings=HudSettings(),
                    deferred_maint_file=maint_file,
                    ledger_path=Path(td) / "ledger_dream.db",
                    startup_dream_delay_sec=0.03,
                    game_poll_sec=0.04,
                    offline_poll_sec=0.06,
                )
                try:
                    self.assertTrue(
                        self._wait_until(lambda: len(dream_calls) >= 1 and orch._dream_pending and maint_file.is_file()),
                        "Expected startup Dream catchup DEFERRED_OFFLINE to persist dream_pending=True",
                    )
                    network_state["on"] = True
                    self.assertTrue(
                        self._wait_until(lambda: not orch._dream_pending and not maint_file.exists()),
                        "Expected watchdog to retry startup Dream when connectivity returns",
                    )
                    self.assertGreaterEqual(len(dream_calls), 2)
                finally:
                    orch.shutdown()

    def test_oauth_probe_retries_transient_timeout_and_fails_fast_on_refused(self) -> None:
        class _DummySock:
            def __init__(self) -> None:
                self.timeout = None

            def settimeout(self, t: float) -> None:
                self.timeout = t

            def sendall(self, data: bytes) -> None:
                pass

            def recv(self, n: int) -> bytes:
                return b"HTTP/1.1 200 Connection Established\r\n\r\n"

            def close(self) -> None:
                pass

        class _DummyTLS:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = {"n": 0}

        def _flaky_connect(addr, timeout=2.8):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("transient tls jitter")
            return _DummySock()

        env_proxy = {"HTTPS_PROXY": "http://127.0.0.1:7890"}
        with (
            mock.patch.object(game_guard, "_OAUTH_REACH_CACHE", (0.0, "", False, "")),
            mock.patch.object(game_guard.socket, "create_connection", side_effect=_flaky_connect),
            mock.patch.object(game_guard.ssl, "create_default_context") as ctx_mock,
        ):
            ctx_mock.return_value.wrap_socket.return_value = _DummyTLS()
            ok, reason = game_guard.is_google_oauth_reachable(env_proxy, timeout=2.8, cache_ttl_sec=30.0, retries=1)

        self.assertTrue(ok)
        self.assertEqual(reason, "proxy:127.0.0.1:7890")
        self.assertEqual(calls["n"], 2)

        refused_calls = {"n": 0}

        def _refused_connect(addr, timeout=2.8):
            refused_calls["n"] += 1
            raise ConnectionRefusedError("proxy down")

        with (
            mock.patch.object(game_guard, "_OAUTH_REACH_CACHE", (0.0, "", False, "")),
            mock.patch.object(game_guard.socket, "create_connection", side_effect=_refused_connect),
        ):
            ok2, reason2 = game_guard.is_google_oauth_reachable(env_proxy, timeout=2.8, cache_ttl_sec=30.0, retries=1)

        self.assertFalse(ok2)
        self.assertIn("ConnectionRefusedError", reason2)
        self.assertEqual(refused_calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
