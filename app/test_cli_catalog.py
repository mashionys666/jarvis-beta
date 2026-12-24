"""Offline model discovery and effective routing, with synthetic CLI profiles."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from core import proc as jarvis_proc
from app import brain_config as brain, model_sync, router


class CliCatalogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.catalog = self.root / "catalog.json"
        self.sdk = self.root / "models_cache.json"
        self.config = self.root / "brain.json"
        self.enterContext(mock.patch.dict(os.environ, JARVIS_TEST_MODE="1", CODEX_HOME=str(self.root)))
        self.enterContext(mock.patch.object(model_sync, "CACHE_FILE", self.catalog))
        self.enterContext(mock.patch.object(brain, "MODEL_CACHE_FILE", self.catalog))
        self.enterContext(mock.patch.object(brain, "BRAIN_CONFIG_FILE", self.config))
        self.enterContext(mock.patch.object(router, "_has_domestic_key", return_value=(False, "")))
        self.enterContext(mock.patch.object(model_sync, "_last_attempt", 0))
        self.enterContext(mock.patch.object(model_sync, "_last_good_codex", None))
        self.enterContext(mock.patch.object(model_sync, "_pending_write", None))
        self.enterContext(mock.patch.object(model_sync, "_refresh_lock", threading.Lock()))

    def models(self, *slugs):
        self.sdk.write_text(json.dumps({"models": [
            {"slug": m} if isinstance(m, str) else m for m in slugs
        ]}), encoding="utf-8")

    def mock_agy(self):
        self.enterContext(mock.patch("app.game_guard.is_fullscreen_or_game_active", return_value=(False, "")))
        self.enterContext(mock.patch("app.game_guard.is_agy_auth_tripped", return_value=(False, "")))
        self.enterContext(mock.patch.object(model_sync, "_find_agy_exe", return_value="mock.exe"))
        return self.enterContext(mock.patch("app.game_guard.run_agy_sync"))

    def test_uses_metadata_command_only_and_rejects_diagnostics(self):
        command = self.mock_agy()
        command.return_value = (0, "Models\nx\tGemini 5 Neon (High)\nClaude Opus 6.0 (Medium)\n"
                                "Authorization: forbidden\nGemini --bad; argument\n", "unrelated")
        self.assertEqual(model_sync.probe_agy_models(), ["Gemini 5 Neon (High)", "Claude Opus 6.0 (Medium)"])
        self.assertEqual(command.call_args.args, (["mock.exe", "models"],))
        self.assertIn("timeout", command.call_args.kwargs)
        command.return_value = (1, "Gemini 8 Neon (High)", "not logged in")
        self.assertFalse(model_sync.probe_agy_models())
        command.side_effect = TimeoutError()
        self.assertFalse(model_sync.probe_agy_models())

    def test_codex_reacts_before_ttl_and_ignores_unavailable_models(self):
        self.catalog.write_text(json.dumps({"updated_at": time.time(), "models": ["Gemini 4 Neon (High)"],
                                            "codex_models": ["gpt-6.2-astra"], "tiers": {"gpt_deep": "old"}}))
        self.models("gpt-6.9-astra", "gpt-6.8-sol")
        self.assertEqual(model_sync.get_model_tiers()["gpt_deep"], "gpt-6.9-astra")
        self.models("gpt-6.9-astra", "gpt-6.10-astra", "gpt-6.11-astra-preview", "gpt-7.0-sol",
                    {"slug": "gpt-7.0-astra", "visibility": "hide"},
                    {"slug": "gpt-8-astra", "disabled": True})
        tiers = model_sync.get_model_tiers()
        self.assertEqual((tiers["gpt_go"], tiers["gpt_deep"]), ("gpt-7.0-sol", "gpt-6.10-astra"))
        self.assertEqual(tiers["neon_high"], "Gemini 4 Neon (High)")
        self.assertNotIn("gpt-7.0-astra", model_sync.cli_models("codex"))
        self.sdk.write_text("invalid", encoding="utf-8")
        self.assertEqual(model_sync.get_model_tiers()["gpt_deep"], "gpt-6.10-astra")

    def test_selection_tracks_live_catalog_across_renames(self):
        from app.channel_selection import parse_channel_switch, UnavailableSelection

        old, first, second = "gpt-6.3-astra", "gpt-6.4-orchid", "gpt-6.4-cobalt"
        self.models(old)
        with self.assertRaises(UnavailableSelection):
            parse_channel_switch("切 GPT6.4")
        self.models(old, first, {"slug": second, "visibility": "hide"})
        for prompt in ("切 GPT6.4", "切换GPT6.4 Orchid", "切Orchid", "switch to GPT-Orchid"):
            with self.subTest(prompt=prompt):
                mode, effort, model = parse_channel_switch(prompt)
                self.assertEqual((mode, effort, model), ("gpt", "medium", first))
                route = router.decide_route("下一轮", mode=mode, explicit_effort=effort, selected_model=model)
                self.assertEqual((route.model, route.tag), (first, "Orchid·M"))
        self.models(first, second)
        with self.assertRaises(UnavailableSelection) as rejected:
            parse_channel_switch("切GPT6.4")
        self.assertEqual(set(rejected.exception.choices), {first, second})
        self.assertEqual(parse_channel_switch("切Cobalt")[2], second)
        self.models(second, "gpt-6.5-cobalt")
        with self.assertRaises(UnavailableSelection):
            parse_channel_switch("切Cobalt")
        self.assertEqual(parse_channel_switch("切 GPT6.4 Cobalt")[2], second)
        self.assertEqual(model_sync.resolve_cli_model("codex", second, "pinned"), second)
        self.catalog.write_text(json.dumps({"codex_models": [old, first, second]}), encoding="utf-8")
        self.models({"slug": second, "disabled": True})
        self.assertEqual(model_sync.cli_models("codex"), [])
        with self.assertRaises(UnavailableSelection):
            parse_channel_switch("切 GPT6.4")
        self.models("gpt-7-solstice")
        tiers = model_sync.get_model_tiers()
        for slot in ("gpt_go", "gpt_deep"):
            self.assertEqual(tiers[slot], "gpt-7-solstice")
        self.assertEqual(router.decide_route("你好", mode="gpt", explicit_effort="low").tag, "Solstice·L")
        self.models("nova-2.0")
        self.assertEqual(parse_channel_switch("切 OpenAI 的 nova-2.0")[2], "nova-2.0")

    def test_refresh_is_nonblocking_single_flight_and_survives_partial_outage(self):
        self.catalog.write_text(json.dumps({"updated_at": 1, "models": ["Gemini 4 Neon (High)"],
                                            "codex_models": ["gpt-6.2-astra"]}))
        self.models("gpt-6.3-astra")
        entered, release = threading.Event(), threading.Event()

        def hang():
            entered.set()
            release.wait(4)
            return []

        with (mock.patch.object(model_sync, "probe_agy_models", side_effect=hang) as probe,
              mock.patch.dict(os.environ, JARVIS_TEST_MODE="0")):
            try:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    first = pool.submit(model_sync.get_model_tiers)
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(first.result(timeout=1)["neon_high"], "Gemini 4 Neon (High)")
                    runs = [pool.submit(model_sync.get_model_tiers) for _ in range(8)]
                    self.assertTrue(all(r.result(timeout=1)["gpt_deep"] == "gpt-6.3-astra" for r in runs))
                    probe.assert_called_once()
            finally:
                release.set()
                self.assertTrue(model_sync._refresh_lock.acquire(timeout=3))
                model_sync._refresh_lock.release()
            snapshot = json.loads(self.catalog.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["agy_updated_at"], 1)
            self.assertEqual(snapshot["models"], ["Gemini 4 Neon (High)"])
            self.assertEqual(snapshot["codex_models"], ["gpt-6.3-astra"])
            self.sdk.write_text("", encoding="utf-8")
            probe.side_effect = lambda: ["Gemini 5 Neon (High)"]
            model_sync.get_model_tiers(force_refresh=True)
            self.assertTrue(model_sync._refresh_lock.acquire(timeout=3))
            model_sync._refresh_lock.release()
            self.assertEqual(model_sync.get_model_tiers()["neon_high"], "Gemini 5 Neon (High)")
            self.assertEqual(model_sync.get_model_tiers()["gpt_deep"], "gpt-6.3-astra")

    def test_custom_legacy_preserved_pins_explicit_auto_stays_in_family(self):
        old, newer = "gpt-6.2-astra", "gpt-6.3-astra"
        models = [old, "gpt-9-sol", "gpt-6.4-astra-mini", newer]
        self.assertEqual(model_sync.resolve_cli_model("codex", old, available=models), old)
        self.assertEqual(model_sync.resolve_cli_model("codex", old, available=models[1:]), newer)
        self.assertEqual(model_sync.resolve_cli_model("codex", old, "pinned", available=models[1:]), old)
        self.assertEqual(model_sync.resolve_cli_model("codex", old, "auto", available=models), newer)
        self.assertEqual(model_sync.resolve_cli_model("codex", old, "auto", available=["gpt-5-astra"]), old)
        snapshot = "gpt-6.2-2026-09-30"
        self.assertEqual(model_sync.resolve_cli_model("codex", snapshot, "auto",
                                                      available=["gpt-6.4-2026-09-30"]), snapshot)
        old = "Claude Opus 5.8 (Medium)"
        self.assertEqual(model_sync.resolve_cli_model("agy", old, "auto", available=[
            "Claude Opus 5.10 (Medium)", "Claude Opus 6 (High)", "Claude Sonnet 6 (Medium)"]),
            "Claude Opus 5.10 (Medium)")

    def test_primary_and_fallback_and_cockpit_agree_without_overwriting_config(self):
        old, newer = "gpt-6.2-astra", "gpt-6.3-astra"
        self.models(old, newer)
        self.catalog.write_text(json.dumps({"models": ["Gemini 5 Neon (High)"]}))
        slot = {"primary": {"provider_id": "codex", "model": old, "model_policy": "auto"},
                "fallback_1": {"provider_id": "agy", "model": "Gemini 4 Neon (High)", "model_policy": "auto"},
                "fallback_2": {"provider_id": "codex", "model": old, "model_policy": "pinned"}}
        brain.save_brain_config({"active_preset": "custom", "routing_slots": {"fast": slot}})
        before = self.config.read_bytes()
        agy = {"installed": True, "logged_in": True, "models": ["Gemini 5 Neon (High)"]}
        codex = {"installed": True, "logged_in": True, "models": [old, newer]}
        with (mock.patch.object(brain, "inspect_agy_status", return_value=agy),
              mock.patch.object(brain, "inspect_codex_auth_status", return_value=codex)):
            route = router.decide_route("hello", preclassified_slot="fast")
            summary = brain.resolve_effective_slots_summary(config_path=self.config, env_path=self.root / "test.env")
        models = [route.model, *(item.model for item in route.fallbacks)]
        self.assertEqual(models, [newer, "Gemini 5 Neon (High)", old])
        self.assertEqual([entry["model"] for entry in summary["effective_slots"]["fast"].values()], models)
        self.assertEqual(brain.get_brain_config()["routing_slots"]["fast"]["primary"]["model"], old)
        self.assertEqual(self.config.read_bytes(), before)

    def test_generated_preset_follows_updates_and_switches_to_stable_only(self):
        self.models("gpt-6.2-astra", "gpt-6.2-sol")
        env = self.root / "test.env"
        preset = brain.build_routing_preset("default_dual_oauth", config_path=self.config, env_path=env)
        old = preset["research_deep"]["fallback_1"]
        self.assertEqual(old.pop("model_policy"), "auto")
        brain.save_brain_config({"active_preset": "default_dual_oauth", "routing_slots": preset})
        self.models("gpt-6.2-astra", "gpt-6.10-astra", "gpt-7-astra-beta")
        target = brain.get_brain_config()["routing_slots"]["research_deep"]["fallback_1"]
        self.assertEqual(router._target_to_route_node(target, "").model, "gpt-6.10-astra")

    @unittest.skipUnless(shutil.which("node"), "Node required for cockpit selector")
    def test_cockpit_policy_survives_effort_changes_and_respects_manual_selection(self):
        source = r"""
const js = require("fs").readFileSync("scripts/cockpit_assets/cockpit_config.js", "utf8");
const assert = require("node:assert/strict");
let draftRoutingSlots = {}, routingDraftDirty = false, routingDraftVersion = 0;
const uiT = (key) => key, prompt = () => "gpt-6.3-astra";
const renderRoutingTab = () => {}, getProviderCatalogForRouting = () => [{id:"codex", models:["gpt-6.2-astra"]}];
eval(js.slice(js.indexOf("function markRoutingDraftDirty()"), js.indexOf("function testSlotPrimary(")));
const cur = () => draftRoutingSlots.fast.primary;
onSlotProvChange("fast","primary","codex");
assert.equal(cur().model_policy,"auto");
onSlotModelChange("fast","primary","gpt-6.2-astra");
onSlotEffortChange("fast","primary","high");
assert.equal(cur().model_policy,"pinned");
onSlotModelChange("fast","primary","gpt-6.2-astra",true);
assert.equal(cur().model_policy,"auto");
promptCustomSlotModel("fast","primary");
assert.equal(cur().model_policy,"pinned");
draftRoutingSlots.fast.fallback_1 = {provider_id:"agy", model:"Gemini 4 Hydrogen (Low)"};
draftRoutingSlots.fast.fallback_2 = null;
followLegacyModels();
assert.equal(cur().model_policy,"pinned");
assert.equal(draftRoutingSlots.fast.fallback_1.model_policy,"auto");
assert.equal(draftRoutingSlots.fast.fallback_2,null);
"""
        jarvis_proc.run([shutil.which("node"), "-e", source], check=True, timeout=10)
