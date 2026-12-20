"""Subscription handover consent and routing. Synthetic credentials, loopback only."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from app import brain_config as bc, subscription_settings as settings
from core import proc


class ConsentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = self.root / "brain.json"
        self.env = self.root / ".env"
        self.paths = {"config_path": self.cfg, "env_path": self.env}
        self.env.write_text("GEMINI_API_KEY=example-apple-test-9999\nOPENAI_API_KEY=example-pear-test-2222\n",
                            encoding="utf-8")
        self.off = {"installed": True, "logged_in": False, "models": []}
        self.agy = self.enterContext(mock.patch.object(bc, "inspect_agy_status", return_value=self.off))
        self.codex = self.enterContext(mock.patch.object(bc, "inspect_codex_auth_status", return_value=self.off))
        self.enterContext(mock.patch.object(bc, "get_model_tiers", return_value=bc.DEFAULT_TIERS))
        self.enterContext(mock.patch("core.api_catalog.available", return_value=[]))
        self.enterContext(mock.patch("app.provider_center.enrich"))

    def view(self):
        return bc.get_masked_cockpit_state(**self.paths)["subscription_fallback"]

    def request(self, vendor="gemini", **overrides):
        request = dict(vendor=vendor, enabled=True, confirm_charge=True, accepted_model="test-v1.2",
                       task_usd=0.2, monthly_usd=1, input_per_million=3, output_per_million=6,
                       revision=self.view()[vendor]["revision"])
        return {**request, **overrides}

    def test_authorization_is_explicit_and_stays_bound_to_an_official_connection(self):
        self.assertFalse(self.view()["gemini"]["enabled"])
        for vendor in ("gemini", "openai"):
            with self.subTest(vendor=vendor):
                status, data = settings.cockpit(**self.paths, body=self.request(vendor))
                self.assertEqual(status, 200)
                self.assertTrue(data["settings"]["enabled"])
                cfg = bc.get_brain_config(self.cfg)
                spec = bc._resolve_api_credentials_for_spec("watergate_" + vendor, **self.paths)
                rule = cfg["subscription_fallback"][vendor]
                self.assertTrue(settings.authorized(rule, vendor, spec))
                self.assertFalse(rule["allow_default_effort"])
                self.assertNotIn(spec["api_key"], self.cfg.read_text(encoding="utf-8") + repr(self.view()))
                self.assertNotIn(rule["binding"], repr(data))
                for key, value in (("api_key", "other-key"), ("protocol", "other-protocol"),
                                   ("base_url", "https://relay.invalid/v1"), ("base_url", spec["base_url"] + "?alt")):
                    self.assertFalse(settings.authorized(rule, vendor, {**spec, key: value}))
        bc.save_brain_config({"routing_slots": {"response_style": "concise"}}, config_path=self.cfg)
        bc.save_brain_config({"active_preset": "system_default"}, config_path=self.cfg)
        with mock.patch.object(bc, "_CACHED_PATH", None):
            self.assertTrue(all(p["enabled"] for p in self.view().values()))

    def test_missing_or_bad_limits_and_malformed_models_never_enable(self):
        body = self.request()
        for key, value in (("task_usd", -1), ("task_usd", 2), ("monthly_usd", 100),
                           ("input_per_million", float("nan")), ("output_per_million", float("inf")),
                           ("input_per_million", True), ("output_per_million", 0),
                           ("accepted_model", "../unsafe"), ("accepted_model", ""), ("accepted_model", "a?b"),
                           ("confirm_charge", 1), ("enabled", "yes"), ("revision", "")):
            with self.subTest(key=key, value=value):
                self.assertGreaterEqual(settings.cockpit(**self.paths, body={**body, key: value})[0], 400)
        self.assertFalse(self.cfg.exists())

    def test_credential_change_requires_new_consent_and_stale_tab_cannot_reenable(self):
        settings.cockpit(**self.paths, body=self.request())
        stale = self.request()
        self.env.write_text("GEMINI_API_KEY=example-other-key-9999\n", encoding="utf-8")
        view = self.view()["gemini"]
        self.assertFalse(view["enabled"])
        self.assertTrue(view["reconnect"])
        self.assertEqual(settings.cockpit(**self.paths, body=stale)[0], 409)
        self.env.write_text("", encoding="utf-8")
        self.assertEqual(settings.cockpit(**self.paths, body={"vendor": "gemini", "enabled": False})[0], 200)
        self.assertFalse(self.view()["gemini"]["reconnect"])
        self.env.write_text("GEMINI_API_KEY=example-apple-test-9999\n", encoding="utf-8")
        self.assertEqual(settings.cockpit(**self.paths, body=stale)[0], 409)
        self.assertFalse(self.view()["gemini"]["enabled"])

    def test_disabled_rule_cannot_use_implicit_api_after_logout(self):
        self.agy.return_value = dict(self.off, logged_in=True, models=["test-model"])
        slots = bc.resolve_auto_default_slots(**self.paths)
        self.assertEqual(slots["fast"]["primary"]["provider_id"], "agy")
        self.assertNotIn("watergate", repr(slots))
        settings.cockpit(**self.paths, body=self.request())
        self.agy.return_value = self.off
        self.assertEqual(bc.resolve_auto_default_slots(**self.paths)["fast"]["primary"]["provider_id"], "agy")
        self.codex.return_value = dict(self.off, logged_in=True, models=["other"])
        self.assertIsNone(bc.resolve_auto_default_slots(**self.paths))  # dynamic dual subscription
        preview = bc.get_masked_cockpit_state(**self.paths)["effective_slots"]
        self.assertEqual(preview["fast"]["primary"]["provider_id"], "agy")
        self.assertEqual(preview["workload"]["primary"]["provider_id"], "codex")
        self.assertNotIn("watergate", repr(preview))
        self.codex.return_value = self.off
        settings.cockpit(**self.paths, body={"vendor": "gemini", "enabled": False})
        self.assertNotIn("watergate", repr(bc.resolve_auto_default_slots(**self.paths)))

    def test_removed_key_stale_process_and_restored_key_require_new_consent(self):
        settings.cockpit(**self.paths, body=self.request())
        spec = bc._resolve_api_credentials_for_spec("watergate_gemini", **self.paths)
        cfg = bc.get_brain_config(self.cfg)
        rule = cfg["subscription_fallback"]["gemini"]
        original = bc.read_dotenv_map(self.env)
        with mock.patch.object(bc, "get_brain_config", return_value=cfg):
            with mock.patch.object(bc, "read_dotenv_map", return_value=original):
                self.assertTrue(settings.authorized_saved(rule, "gemini", spec))
            for change in ({"GEMINI_API_KEY": ""}, {"GEMINI_MONTHLY_BUDGET_USD": "0.25"}):
                with mock.patch.object(bc, "read_dotenv_map", return_value={**original, **change}):
                    self.assertFalse(settings.authorized_saved(rule, "gemini", spec))
        self.env.write_text("", encoding="utf-8")
        settings.save_builtin(cfg, "gemini", **self.paths)
        self.env.write_text("GEMINI_API_KEY=example-apple-test-9999\n", encoding="utf-8")
        settings.save_builtin(cfg, "gemini", **self.paths)
        view = self.view()["gemini"]
        self.assertTrue(view["reconnect"])
        self.assertFalse(view["enabled"])

    def test_api_only_install_without_subscription_rules_keeps_primary(self):
        slots = bc.resolve_auto_default_slots(**self.paths)
        self.assertEqual(slots["fast"]["primary"]["provider_id"], "watergate_openai")
        self.assertIsNone(slots["fast"]["fallback_1"])

    def test_rebuilt_console_contains_authorization_without_saved_secrets(self):
        from scripts.build_cockpit import build_cockpit_html

        settings.cockpit(**self.paths, body=self.request())
        for lang, text in (("zh-CN", "订阅中断时自动接管"), ("en", "if my subscription is unavailable")):
            page = build_cockpit_html(live_server=True, lang=lang, data_dir=self.root, **self.paths)
            self.assertIn(text, page)
            self.assertIn("renderSubscriptionFallback('openai')", page)
            self.assertIn("renderSubscriptionFallback('gemini')", page)
            self.assertIn("/api/config/subscription-fallback", page)
            self.assertNotIn("example-apple-test", page)
            self.assertNotIn(self.view()["gemini"]["revision"], page)

    def test_custom_route_unchanged_and_other_vendor_never_inherits_permission(self):
        slots = {"fast": {"primary": {"provider_id": "codex", "model": "kept", "effort": "high"},
                          "fallback_1": {"provider_id": "watergate_openai", "model": "also-kept"}}}
        prior = bc.save_brain_config({"routing_slots": slots}, config_path=self.cfg)
        status, _ = settings.cockpit(**self.paths, body=self.request("openai", allow_default_effort=True))
        self.assertEqual(status, 200)
        self.assertIsNone(bc.resolve_auto_default_slots(**self.paths))
        self.assertEqual(bc.get_brain_config(self.cfg)["routing_slots"], prior["routing_slots"])
        self.assertFalse(self.view()["gemini"]["enabled"])
        self.assertTrue(self.view()["openai"]["allow_default_effort"])

    def test_authenticated_loopback_save_and_disable(self):
        from scripts import cockpit_server as server

        auth = server.CockpitAuthManager(self.root / "auth.json")
        _, sid, _ = auth.setup_initial_password("fake-password")
        with mock.patch.object(server, "maybe_trigger_background_radar_check"):
            service = self.enterContext(server.CockpitHttpServer(
                ("127.0.0.1", 0), auth_manager=auth, **self.paths, enable_auto_shutdown=False))
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(service.shutdown)
        connection = http.client.HTTPConnection("127.0.0.1", service.server_port, timeout=4)
        self.addCleanup(connection.close)

        def post(body, *, cookie=True, csrf=True):
            headers = {"Content-Type": "application/json"}
            if csrf:
                headers["X-Cockpit-Req"] = "1"
            if cookie:
                headers["Cookie"] = f"{server.COOKIE_NAME}={sid}"
            connection.request("POST", "/api/config/subscription-fallback", json.dumps(body), headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())

        body = self.request()
        self.assertEqual(post(body, cookie=False)[0], 401)
        self.assertEqual(post(body, csrf=False)[0], 403)
        self.assertTrue(post(body)[1]["settings"]["enabled"])
        self.assertFalse(post({"enabled": False, "vendor": "gemini"})[1]["settings"]["enabled"])

    @unittest.skipUnless(shutil.which("node"), "Node.js needed for account-center interactions")
    def test_cockpit_form_explicit_consent_and_disable(self):
        js = r"""
const assert = require('node:assert/strict');
const src = require('fs').readFileSync('scripts/cockpit_assets/cockpit_config.js', 'utf8');
let request;
const CFG_STATE = {
  subscription_fallback: {gemini:{ready:true, enabled:false, revision:'random'}},
  builtin_providers: [{id:'watergate_gemini', api_key_masked:'**', monthly_cap_usd:10, catalog_models:['test-model']}]
};
const uiT = key => key, esc = String, showCfgToast = () => {}, document = {getElementById: () => null};
const apiCall = async (path, method, body) => {
  request = {path,method,body};
  return {ok:true,data:{settings:{ready:true,enabled:body.enabled}}};
};
const form = {dataset:{vendor:'gemini',revision:'random'}, querySelectorAll: () => [], elements:{
  accepted_model:{value:'test-model'},task_usd:{valueAsNumber:0.1}, monthly_usd:{valueAsNumber:10},
  input_per_million:{valueAsNumber:3}, output_per_million:{valueAsNumber:4},
  confirm_charge:{checked:true},allow_default_effort:{checked:false}
}};
eval(src.slice(src.indexOf("function fallbackText("),src.indexOf("function renderResponseStyle(")));
async function run() {
  assert.match(renderSubscriptionFallback('gemini'), /name="confirm_charge" required/);
  await saveSubscriptionFallback(form,true);
  assert.equal(request.path,'/api/config/subscription-fallback');
  assert.equal(request.body.input_per_million,3);
  assert.equal(request.body.confirm_charge,true);
  assert.equal(request.body.allow_default_effort,false);
  assert.match(renderSubscriptionFallback('gemini'), /subscription_fallback.disable/);
  form.elements = {};
  await saveSubscriptionFallback(form,false);
  assert.equal(request.body.enabled,false);
}
run().catch(e => {console.error(e);process.exitCode=1});
"""
        proc.run([shutil.which("node"), "-e", js], check=True, timeout=10, cwd=Path(__file__).resolve().parents[1])
