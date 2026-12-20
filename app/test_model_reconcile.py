"""Tests for zero-hardcoding structural model reconciliation, invalid-model self-healing, and fallback advancement."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import agy_warm_pool as warm
from app import backends, brain_config as brain, desktop_actions, model_sync, router
from app.config import HudSettings
from app.orchestrator_helpers import _ChannelState
from app.runners import AgyRunner, CodexRunner

LIVE_1_5_31_CATALOG = [
    "Gemini Neon (High)",
    "Gemini Neon (XHigh)",
    "Gemini Neon (Medium)",
    "Gemini Neon (Low)",
    "Gemini Carbon (Medium)",
    "Gemini Carbon (High)",
    "Gemini Carbon (Low)",
    "Gemini Helium (High)",
    "Gemini Helium (XHigh)",
    "Gemini Helium (Medium)",
    "Gemini Helium (Low)",
    "Gemini Hydrogen (High)",
    "Gemini Hydrogen (XHigh)",
    "Gemini Hydrogen (Medium)",
    "Gemini Hydrogen (Low)",
    "Claude Opus 5.5 (Low)",
    "Claude Opus 5.5 (Medium)",
    "Claude Opus 5.5 (High)",
    "Claude Sonnet 5.5 (Low)",
    "Claude Sonnet 5.5 (Medium)",
    "Claude Sonnet 5.5 (High)",
]


class ModelReconcileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.catalog = self.root / ".model_catalog.json"
        self.sdk = self.root / "models_cache.json"
        self.config = self.root / "brain_config.json"
        self.enterContext(mock.patch.dict(os.environ, JARVIS_TEST_MODE="1", CODEX_HOME=str(self.root)))
        self.enterContext(mock.patch.object(model_sync, "CACHE_FILE", self.catalog))
        self.enterContext(mock.patch.object(brain, "MODEL_CACHE_FILE", self.catalog))
        self.enterContext(mock.patch.object(brain, "BRAIN_CONFIG_FILE", self.config))
        self.enterContext(mock.patch.object(router, "_has_domestic_key", return_value=(False, "")))
        self.enterContext(mock.patch.object(model_sync, "_last_attempt", 0))
        self.enterContext(mock.patch.object(model_sync, "_last_good_codex", None))
        self.enterContext(mock.patch.object(model_sync, "_pending_write", None))
        self.enterContext(mock.patch.object(model_sync, "_refresh_lock", threading.Lock()))

    def test_reconcile_model_name_structural_matches_and_rejects_unrelated(self):
        # Exact match preserved (including case-insensitive canonicalization)
        self.assertEqual(
            model_sync.reconcile_model_name("Gemini Hydrogen (Medium)", LIVE_1_5_31_CATALOG),
            "Gemini Hydrogen (Medium)",
        )
        self.assertEqual(
            model_sync.reconcile_model_name("gemini hydrogen (medium)", LIVE_1_5_31_CATALOG),
            "Gemini Hydrogen (Medium)",
        )
        # Dropped numeric version in live 1.5.31 catalog
        self.assertEqual(
            model_sync.reconcile_model_name("Gemini 4 Hydrogen (Medium)", LIVE_1_5_31_CATALOG),
            "Gemini Hydrogen (Medium)",
        )
        self.assertEqual(
            model_sync.reconcile_model_name("Gemini 4 Neon (High)", LIVE_1_5_31_CATALOG),
            "Gemini Neon (High)",
        )
        # Future version bump with zero hardcoding
        self.assertEqual(
            model_sync.reconcile_model_name(
                "Claude Opus 5.5 (High)",
                ["Claude Opus 6.0 (Medium)", "Claude Opus 6.0 (High)", "Claude Sonnet 6.0 (High)"],
            ),
            "Claude Opus 6.0 (High)",
        )
        # Multiple candidates with same alphabetic tokens -> highest version wins
        self.assertEqual(
            model_sync.reconcile_model_name("gpt-6.2-sol", ["gpt-6.1-sol", "gpt-6.3-sol", "gpt-6.4-sol-mini"]),
            "gpt-6.3-sol",
        )
        # Never cross-match unrelated model families or wrong efforts
        self.assertIsNone(model_sync.reconcile_model_name("Gemini 4 Nonexistent (Medium)", LIVE_1_5_31_CATALOG))
        self.assertIsNone(model_sync.reconcile_model_name("Claude Haiku (Low)", LIVE_1_5_31_CATALOG))
        self.assertIsNone(model_sync.reconcile_model_name("Gemini 4 Hydrogen (Low)", ["Gemini Hydrogen (Medium)"]))
        self.assertIsNone(model_sync.reconcile_model_name("gpt-4o", ["gpt-5", "gpt-6.3-sol"]))
        self.assertIsNone(model_sync.reconcile_model_name("", LIVE_1_5_31_CATALOG))
        self.assertIsNone(model_sync.reconcile_model_name("Gemini 4 Hydrogen (Medium)", []))

    def test_derive_tiers_and_display_tag_support_newly_released_models(self):
        helium_only = ["Gemini Helium (Low)", "Gemini Helium (Medium)", "Gemini Helium (High)"]
        tiers = model_sync._derive_tiers(helium_only)
        self.assertEqual(tiers["fast"], "Gemini Helium (Low)")
        self.assertEqual(tiers["carbon_med"], "Gemini Helium (Medium)")
        self.assertEqual(tiers["neon_high"], "Gemini Helium (High)")

        self.assertEqual(brain.get_provider_display_tag("agy", "Gemini Helium (Medium)", "medium"), "Helium·M")
        self.assertEqual(brain.get_provider_display_tag("agy", "Gemini Hydrogen (Medium)", "low"), "Hydro·M")
        self.assertEqual(brain.get_provider_display_tag("agy", "Claude Haiku 5.5 (Low)", "medium"), "Haiku·L")
        self.assertEqual(brain.get_provider_display_tag("agy", "gemini-lithium-high", "low"), "Lithium·H")
        self.assertEqual(brain.get_provider_display_tag("agy", "", "high"), "AGY·H")

    def test_router_and_summary_reconcile_stale_pinned_slot_without_mutating_config(self):
        self.catalog.write_text(json.dumps({"updated_at": time.time(), "models": LIVE_1_5_31_CATALOG}), encoding="utf-8")
        slot = {
            "primary": {"provider_id": "agy", "model": "Gemini 4 Hydrogen (Medium)", "effort": "medium", "model_policy": "pinned"},
            "fallback_1": {"provider_id": "agy", "model": "Gemini 4 Carbon (Medium)", "effort": "medium", "model_policy": "auto"},
            "fallback_2": {"provider_id": "codex", "model": "gpt-6.2-sol", "effort": "medium", "model_policy": "auto"},
        }
        brain.save_brain_config({"active_preset": "custom", "routing_slots": {"fast": slot}})
        raw_before = self.config.read_bytes()
        agy = {"installed": True, "logged_in": True, "models": LIVE_1_5_31_CATALOG}
        codex = {"installed": True, "logged_in": True, "models": ["gpt-6.2-sol"]}
        with (
            mock.patch.object(brain, "inspect_agy_status", return_value=agy),
            mock.patch.object(brain, "inspect_codex_auth_status", return_value=codex),
        ):
            route = router.decide_route("你好", preclassified_slot="fast")
            summary = brain.resolve_effective_slots_summary(config_path=self.config, env_path=self.root / "test.env")
        self.assertEqual(route.model, "Gemini Hydrogen (Medium)")
        self.assertEqual(route.fallbacks[0].model, "Gemini Carbon (Medium)")
        self.assertEqual(summary["effective_slots"]["fast"]["primary"]["model"], "Gemini Hydrogen (Medium)")
        self.assertEqual(self.config.read_bytes(), raw_before)

    def test_policy_survives_slot_build_and_preflight(self):
        from app.runners import _reconcile_route_with_catalog
        cases = [
            ("agy", "Claude Opus 5.5 (High)", "pinned", "Claude Opus 5.4 (High)"),
            ("agy", "Claude Opus 5.5 (High)", "auto", "Claude Opus 5.4 (High)"),
            ("agy", "Claude Opus 5.5 (High)", "pinned", "Claude Opus 6 (High)"),
            ("codex", "gpt-6.3-sol", "auto", "gpt-6.2-sol"),
            ("codex", "gpt-6.2-sol", "pinned", "gpt-6.3-sol"),
            ("codex", "gpt-6.2-2026-09-30", "auto", "gpt-6.4-2026-09-30"),
            ("agy", "Gemini 4 Hydrogen (Low)", "auto", "Gemini Helium (Low)"),
            ("agy", "Gemini 4 Echo (Low)", "auto", "Gemini 5 Echo (High)"),
            ("agy", "Gemini 4 Echo (Low)", "auto", "Echo Gemini (Low)"),
        ]
        for provider, old, policy, candidate in cases:
            primary = dict(provider_id=provider, model=old, model_policy=policy)
            with self.subTest(old=old, candidate=candidate), mock.patch.object(
                    model_sync, "cli_models", return_value=[candidate]):
                route = router._slot_to_route({"primary": primary}, "test", append_domestic=False)
                self.assertEqual(route.model_policy, policy)
                self.assertEqual(route.model, old)
                self.assertEqual(_reconcile_route_with_catalog(route, [candidate]).model, old)

    def test_discovery_expires_and_never_implies_a_selection(self):
        old = "Gemini Aurora (Low)"
        other = "Gemini Polar (Low)"
        fresh = [old, other, "Gemini Alpha (Low)", "Claude Opus (Low)", "Gemini Polar (High)"]
        with mock.patch.object(model_sync.time, "time", return_value=1000000):
            model_sync._save_catalog(self.catalog, [old], [], 1)
            self.assertEqual(model_sync.model_options("agy", old, "low")["options"], [])
            model_sync._save_catalog(self.catalog, fresh, [], 2)
            model_sync._save_catalog(self.catalog, fresh, [], 3)
            self.assertEqual(model_sync.model_options("agy", old, "low")["options"],
                             [{"model": other, "new": True}])
            self.assertEqual(model_sync.resolve_cli_model("agy", old, "auto"), old)
        with mock.patch.object(model_sync.time, "time", return_value=1700000):
            self.assertFalse(model_sync.model_options("agy", old, "low")["options"][0]["new"])

    def test_never_retry_if_any_work_or_ambiguous_disconnect(self):
        from app.cli_stream import CliResult
        for event in ["step_update", "tool_call", "unrecognized_event"]:
            stream = CliResult("agy")
            stream.feed((json.dumps({"event": event}) + "\n").encode())
            stream.finish()
            self.assertTrue(stream.work_seen)
        for failure in ("step_update", "disconnect", "unknown"):
            for supervised in (True, False):
                with self.subTest(failure=failure, supervised=supervised):
                    self._simulate_failure(failure, supervised)

    def _simulate_failure(self, failure, supervised):
        runner = AgyRunner(enable_warm_pool_in_test=True)
        route = router.RouteDecision("agy", "Gemini 4 Tide (Medium)", "medium", "Tide", "synthetic")
        turn = desktop_actions.DesktopTurn(self.root, supervised=supervised)
        async def ask(key, **kw):
            ss = warm.AgyWarmSession(key, 1, mock.Mock())
            ss.conversation_id = "trial"
            ss._proc = SimpleNamespace(stdin=mock.Mock(drain=mock.AsyncMock()))
            ss._invalid_model = True
            events = [(failure, {"step_type": "tool_call"}),
                      ("result", {"status": "ERROR", "error": "invalid model selection"})]
            if failure == "disconnect":
                events = [warm._TransportError("disconnect")]
            ss._read_frame = mock.AsyncMock(side_effect=events)
            return await ss.ask("fake.exe", {}, lambda *a: ("fixture", {}), wall_timeout=2,
                                idle_timeout=1, enforce_guards=False)
        async def run():
            token = desktop_actions.CURRENT.set(turn)
            try:
                await runner.ask("test", route, [], [])
            finally:
                desktop_actions.CURRENT.reset(token)
        with (mock.patch.object(backends, "_find_agy_exe", return_value="mock.exe"),
              mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
              mock.patch.object(runner, "_refresh_models_sync", return_value=["Gemini Tide (Medium)"]) as refresh,
              mock.patch.object(runner._warm_pool, "ask", side_effect=ask) as calls,
              mock.patch.object(runner, "_ask_one_off", new=mock.AsyncMock()) as single):
            with self.assertRaises(warm.AgyWarmError) as raised:
                asyncio.run(run())
        self.assertTrue(raised.exception.work_uncertain)
        self.assertEqual(turn.cli_pending, supervised)
        calls.assert_awaited_once()
        single.assert_not_awaited()
        refresh.assert_not_called()

    def test_warm_session_invalid_model_disables_retry_one_off_and_clears_pending_before_work(self):
        # Case 1: Startup failure (not sent) with invalid model -> retry_one_off MUST be False
        session = warm.AgyWarmSession(("Gemini 4 Hydrogen (Medium)", (), str(self.root), "p"), 1, mock.Mock())

        async def fake_start(*args, **kwargs):
            session._invalid_model = True
            raise warm._TransportError("Antigravity 流式会话已关闭。")

        session._start = fake_start  # type: ignore[method-assign]
        with self.assertRaises(warm.AgyWarmError) as raised:
            asyncio.run(session.ask(
                "mock.exe", {}, lambda *a: ("hi", {}),
                wall_timeout=5, idle_timeout=2, enforce_guards=False,
            ))
        self.assertTrue(raised.exception.invalid_model)
        self.assertFalse(raised.exception.retry_one_off)

        # Case 2: Post-handshake result ERROR with invalid_model before any work -> clears cli_pending
        turn = desktop_actions.DesktopTurn(self.root, supervised=True)
        session2 = warm.AgyWarmSession(("Gemini 4 Nonexistent (Medium)", (), str(self.root), "p"), 2, mock.Mock())
        session2.conversation_id = "conv-1"
        session2._proc = SimpleNamespace(stdin=mock.Mock(drain=mock.AsyncMock()))
        session2._read_frame = mock.AsyncMock(return_value=("result", {"status": "ERROR", "error": "Invalid model selection"}))

        async def run_post_handshake():
            tok = desktop_actions.CURRENT.set(turn)
            try:
                return await session2.ask(
                    "mock.exe", {}, lambda *a: ("hi", {}),
                    wall_timeout=5, idle_timeout=2, enforce_guards=False,
                )
            finally:
                desktop_actions.CURRENT.reset(tok)

        with self.assertRaises(warm.AgyWarmError) as raised2:
            asyncio.run(run_post_handshake())
        self.assertTrue(raised2.exception.invalid_model)
        self.assertFalse(turn.cli_pending)
        self.assertEqual(desktop_actions.recall(self.root, "en", interrupted_only=True), "")

    def test_agy_runner_preflight_reconciles_from_cached_catalog_on_attempt_one(self):
        self.catalog.write_text(json.dumps({"updated_at": time.time(), "models": LIVE_1_5_31_CATALOG}), encoding="utf-8")
        runner = AgyRunner(enable_warm_pool_in_test=True)
        seen_keys = []

        async def fake_pool_ask(key, **kwargs):
            seen_keys.append(key)
            return "好的，已处理。", "conv-preflight"

        route = router.RouteDecision("agy", "Gemini 4 Hydrogen (Medium)", "medium", "Hydro·M", "AUTO：Gemini 4 Hydrogen (Medium)")
        with (
            mock.patch.object(backends, "_find_agy_exe", return_value="mock-agy.exe"),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(runner._warm_pool, "ask", side_effect=fake_pool_ask),
            mock.patch.object(runner, "_ask_one_off", new=mock.AsyncMock()) as one_off,
        ):
            reply = asyncio.run(runner.ask("你好", route, [], []))

        self.assertEqual(reply, "好的，已处理。")
        self.assertEqual(len(seen_keys), 1)
        self.assertEqual(seen_keys[0][0], "Gemini Hydrogen (Medium)")
        self.assertIsNotNone(runner.last_effective_route)
        self.assertEqual(runner.last_effective_route.model, "Gemini Hydrogen (Medium)")
        one_off.assert_not_awaited()

    def test_agy_runner_stale_catalog_sync_refreshes_and_self_heals_without_one_off(self):
        # Catalog on disk is stale (still lists old Gemini 4 name)
        self.catalog.write_text(
            json.dumps({"updated_at": time.time(), "models": ["Gemini 4 Hydrogen (Medium)"]}),
            encoding="utf-8",
        )
        runner = AgyRunner(enable_warm_pool_in_test=True)
        attempts: list[str] = []

        async def fake_pool_ask(key, **kwargs):
            attempts.append(key[0])
            if key[0] == "Gemini 4 Hydrogen (Medium)":
                raise warm.AgyWarmError("Antigravity 流式会话已关闭。", invalid_model=True, retry_one_off=False)
            return "自愈成功。", "conv-healed"

        route = router.RouteDecision("agy", "Gemini 4 Hydrogen (Medium)", "medium", "Hydro·M", "AUTO：Gemini 4 Hydrogen (Medium)")
        with (
            mock.patch.object(backends, "_find_agy_exe", return_value="mock-agy.exe"),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "_is_test_runtime", return_value=False),
            mock.patch.object(model_sync, "probe_agy_models", return_value=LIVE_1_5_31_CATALOG) as probe,
            mock.patch.object(runner._warm_pool, "ask", side_effect=fake_pool_ask),
            mock.patch.object(runner, "_ask_one_off", new=mock.AsyncMock()) as one_off,
        ):
            reply = asyncio.run(runner.ask("在吗", route, [], []))

        self.assertEqual(reply, "自愈成功。")
        self.assertEqual(attempts, ["Gemini 4 Hydrogen (Medium)", "Gemini Hydrogen (Medium)"])
        probe.assert_called_once()
        one_off.assert_not_awaited()
        self.assertEqual(runner.last_effective_route.model, "Gemini Hydrogen (Medium)")
        # Persisted catalog now carries the fresh live list
        saved = json.loads(self.catalog.read_text(encoding="utf-8"))
        self.assertIn("Gemini Hydrogen (Medium)", saved["models"])

    def test_nonexistent_model_advances_to_codex_fallback_instead_of_no_answer(self):
        self.catalog.write_text(json.dumps({"updated_at": time.time(), "models": LIVE_1_5_31_CATALOG}), encoding="utf-8")
        orch = backends.SessionOrchestrator(HudSettings(), ledger_path=self.root / "ledger.db", enable_cloud_sync=False)
        try:
            ch = _ChannelState("desktop", lambda: orch.policy)
            agy_runner = AgyRunner(enable_warm_pool_in_test=True)
            codex_runner = CodexRunner()
            ch.runners["agy"] = agy_runner
            ch.runners["codex"] = codex_runner

            primary = router.RouteDecision(
                provider="agy",
                model="Gemini 4 Nonexistent (Medium)",
                effort="medium",
                tag="Nonex·M",
                reason="test",
                fallbacks=(
                    router.RouteDecision("codex", "gpt-6.2-sol", "medium", "Sol·M", "备胎2"),
                ),
            )
            turn = desktop_actions.DesktopTurn(self.root, supervised=True)

            async def run_turn():
                tok = desktop_actions.CURRENT.set(turn)
                try:
                    return await orch._execute_with_fallback(
                        ch, "测试兜底", primary, [], [], [], "",
                        game_active=False, game_checked=True, include_history=False,
                    )
                finally:
                    desktop_actions.CURRENT.reset(tok)

            with (
                mock.patch.object(backends, "_find_agy_exe", return_value="mock-agy.exe"),
                mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "is_skill_lit", return_value=True),
                mock.patch.object(agy_runner, "_refresh_models_sync", return_value=LIVE_1_5_31_CATALOG),
                mock.patch.object(
                    agy_runner._warm_pool,
                    "ask",
                    side_effect=warm.AgyWarmError("Antigravity 流式会话已关闭。", invalid_model=True, retry_one_off=False),
                ),
                mock.patch.object(agy_runner, "_ask_one_off", new=mock.AsyncMock()) as one_off,
                mock.patch.object(codex_runner, "ask", new=mock.AsyncMock(return_value="Codex 备援成功。")) as codex_ask,
            ):
                reply, actual = asyncio.run(run_turn())

            self.assertEqual(reply, "Codex 备援成功。")
            self.assertEqual(actual.provider, "codex")
            self.assertEqual(actual.model, "gpt-6.2-sol")
            one_off.assert_not_awaited()
            codex_ask.assert_awaited_once()
        finally:
            orch.shutdown()

    def test_one_off_invalid_model_raises_runtime_error_not_no_answer(self):
        runner = AgyRunner(enable_warm_pool_in_test=False)
        route = router.RouteDecision("agy", "Gemini 4 Nonexistent (Medium)", "medium", "AGY·M", "test")
        turn = desktop_actions.DesktopTurn(self.root, supervised=True)

        async def run_one_off():
            tok = desktop_actions.CURRENT.set(turn)
            try:
                return await runner.ask("hello", route, [], [])
            finally:
                desktop_actions.CURRENT.reset(tok)

        with (
            mock.patch.object(backends, "_find_agy_exe", return_value="mock-agy.exe"),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "run_agy_async", new=mock.AsyncMock(return_value=(1, "", "invalid model"))),
            mock.patch.object(runner, "_refresh_models") as refresh_mock,
        ):
            with self.assertRaises(RuntimeError) as raised:
                asyncio.run(run_one_off())
        self.assertNotIsInstance(raised.exception, desktop_actions.NoAnswer)
        refresh_mock.assert_called_once()

    def test_codex_runner_preflight_reconciles_retired_slug(self):
        self.sdk.write_text(json.dumps({"models": [{"slug": "gpt-6.3-sol"}]}), encoding="utf-8")
        runner = CodexRunner()
        captured_cmd: list[str] = []

        async def fake_exec(cmd, payload, cwd, env, route):
            captured_cmd.extend(cmd)
            return "Codex OK"

        route = router.RouteDecision("codex", "gpt-6.2-sol", "medium", "Sol·M", "test")
        with (
            mock.patch.object(backends, "_find_codex_cmd", return_value=["codex.exe"]),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(runner, "_run_exec", side_effect=fake_exec),
        ):
            out = asyncio.run(runner.ask("hello", route, [], []))

        self.assertEqual(out, "Codex OK")
        self.assertIn("gpt-6.3-sol", captured_cmd)
        self.assertNotIn("gpt-6.2-sol", captured_cmd)
        self.assertEqual(runner.last_effective_route.model, "gpt-6.3-sol")


if __name__ == "__main__":
    unittest.main()
