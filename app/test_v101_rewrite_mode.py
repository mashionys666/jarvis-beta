from __future__ import annotations

import json
import re
import tempfile
import threading
import tomllib
import unittest
from datetime import date
from itertools import product
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from unittest import mock

from app.style import brain_health, clarity_rewrite, text_brain
from app.test_v088_cockpit_ux_and_tendril import NODE, VM_SETUP
from core import proc
from core.file_store import read_json
from core.identity import DEFAULT_AGENT_NAME, DEFAULT_OWNER_TITLE
from core.reply_details import private_style_dir
from scripts import cockpit_server, cockpit_style_api

ROOT = Path(__file__).resolve().parents[1]
REPLY = "The release report includes synchronized records, acknowledgments and validation details. " * 3
HTTP_BRAIN = {
    "provider_id": "domestic", "protocol": "openai", "base_url": "https://provider.invalid",
    "api_key": "fixture-key", "model": "fixture-model", "use_proxy": "direct",
}


class RewriteModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.brains = self.enterContext(mock.patch.object(text_brain, "configured_http_brains", return_value=[]))
        self.cli = self.enterContext(mock.patch.object(text_brain, "configured_cli_brain"))

    def record(self, spec: dict, *, success: bool, category: str = "", latency: float = 0.5) -> None:
        brain_health.record_brain_result(
            brain_health.brain_key(spec), latency, success=success, data_dir=self.data,
            probe=True, failure_category=category,
        )

    def polish(self) -> str:
        return clarity_rewrite.maybe_rewrite(REPLY, shape="status", flags=["abbreviation", "long"], data_dir=self.data)

    def test_mode_matrix(self) -> None:
        for mode, configured, fault in product(("auto", "on", "off"), (False, True), (False, True)):
            with self.subTest(mode=mode, configured=configured, fault=fault):
                self.brains.return_value = [HTTP_BRAIN] if configured else []
                self.record(HTTP_BRAIN, success=not fault, category="authentication" if fault else "")
                clarity_rewrite.save_rewrite_mode(mode, self.data)
                expected = (
                    (False, "off") if mode == "off" else
                    (False, "no_http_brain") if not configured else
                    (False, "config_fault") if mode == "auto" and fault else (True, "ok")
                )
                self.assertEqual(clarity_rewrite.rewrite_enabled(self.data), expected)
        self.cli.assert_not_called()

    def test_auto_recovers_and_uses_a_live_fallback(self) -> None:
        clarity_rewrite.save_rewrite_mode("auto", self.data)
        fallback = {**HTTP_BRAIN, "model": "fallback-model"}
        self.brains.return_value = [HTTP_BRAIN, fallback]
        self.record(HTTP_BRAIN, success=False, category="permission")
        self.record(fallback, success=True, latency=0.7)
        self.assertEqual(clarity_rewrite.rewrite_mode_state(self.data)["brain_label"], fallback["model"])
        self.record(HTTP_BRAIN, success=True)
        self.assertEqual(clarity_rewrite.rewrite_mode_state(self.data)["brain_label"], HTTP_BRAIN["model"])

    def test_short_circuit_does_not_disable_auto(self) -> None:
        clarity_rewrite.save_rewrite_mode("auto", self.data)
        self.brains.return_value = [HTTP_BRAIN]
        for _ in range(brain_health.FAILURE_LIMIT):
            self.record(HTTP_BRAIN, success=False)
        self.assertEqual(clarity_rewrite.rewrite_enabled(self.data), (True, "ok"))
        self.assertEqual(clarity_rewrite.rewrite_mode_state(self.data)["brain_label"], "")

    def test_disabled_modes_leave_the_existing_daily_budget_untouched(self) -> None:
        clarity_rewrite.save_rewrite_mode("auto", self.data)
        budget = private_style_dir(self.data) / "rewrite_budget.json"
        self.assertEqual(self.polish(), REPLY)
        self.assertFalse(budget.exists())
        self.assertTrue(clarity_rewrite._reserve_daily_call(True, self.data))
        before = budget.read_bytes()
        with mock.patch.object(clarity_rewrite, "_rewrite_once") as edit:
            self.brains.return_value = [HTTP_BRAIN]
            self.record(HTTP_BRAIN, success=False, category="model_unsupported")
            self.assertEqual(self.polish(), REPLY)
            clarity_rewrite.save_rewrite_mode("off", self.data)
            self.record(HTTP_BRAIN, success=True)
            self.assertEqual(self.polish(), REPLY)
            self.assertEqual(budget.read_bytes(), before)
            edit.assert_not_called()

    def test_auto_keeps_the_free_calls_and_percentage_cap(self) -> None:
        clarity_rewrite.save_rewrite_mode("auto", self.data)
        self.brains.return_value = [HTTP_BRAIN]
        with mock.patch.object(clarity_rewrite, "_rewrite_once", return_value="Polished") as edit:
            self.assertEqual([self.polish() for _ in range(50)], ["Polished"] * 3 + [REPLY] * 46 + ["Polished"])
            self.assertEqual(edit.call_count, 4)
        budget = read_json(private_style_dir(self.data) / "rewrite_budget.json", {})
        self.assertEqual(budget, {"day": date.today().isoformat(), "turns": 50, "calls": 4})

    def test_on_keeps_existing_transport_circuit_checks(self) -> None:
        self.brains.return_value = [HTTP_BRAIN]
        clarity_rewrite.save_rewrite_mode("on", self.data)
        self.record(HTTP_BRAIN, success=False, category="authentication")
        with mock.patch.object(text_brain, "call_http") as call:
            self.assertEqual(self.polish(), REPLY)
            call.assert_not_called()

    def test_default_does_not_forward_even_a_dense_report_with_http_configured(self) -> None:
        self.brains.return_value = [HTTP_BRAIN]
        with mock.patch.object(clarity_rewrite, "_rewrite_once") as edit:
            self.assertEqual(self.polish(), REPLY)
            self.brains.assert_not_called()
            edit.assert_not_called()
        for name in ("rewrite_mode.json", "rewrite_budget.json"):
            self.assertFalse((private_style_dir(self.data) / name).exists())

    def test_persistence_is_instance_local_and_recovers_from_invalid_state(self) -> None:
        self.assertEqual(clarity_rewrite.get_rewrite_mode(self.data), "off")
        clarity_rewrite.save_rewrite_mode("on", self.data)
        mode_file = private_style_dir(self.data) / "rewrite_mode.json"
        self.assertEqual(read_json(mode_file, {}), {"rewrite_mode": "on"})
        self.assertEqual(clarity_rewrite.get_rewrite_mode(self.data / "other-instance"), "off")
        with self.assertRaises(ValueError):
            clarity_rewrite.save_rewrite_mode("ON", self.data)
        self.assertEqual(clarity_rewrite.get_rewrite_mode(self.data), "on")
        for invalid in (b"{", b"[]", b'{"rewrite_mode": []}', b'{"rewrite_mode": "invalid"}', bytes([255])):
            with self.subTest(invalid=invalid):
                mode_file.write_bytes(invalid)
                self.assertEqual(clarity_rewrite.get_rewrite_mode(self.data), "off")
                self.assertEqual(self.polish(), REPLY)
        clarity_rewrite.save_rewrite_mode("off", self.data)
        self.assertEqual(clarity_rewrite.get_rewrite_mode(self.data), "off")

    def test_local_api_checks_csrf_origin_host_session_and_mode(self) -> None:
        self.brains.return_value = [HTTP_BRAIN]
        auth = cockpit_server.CockpitAuthManager(self.data / "auth.json")
        _, token, _ = auth.setup_initial_password("fixture-password")
        with mock.patch.object(cockpit_server, "maybe_trigger_background_radar_check"):
            server = cockpit_server.CockpitHttpServer(
                ("127.0.0.1", 0), auth_manager=auth, data_dir=self.data, env_path=self.data / ".env",
                enable_auto_shutdown=False,
            )
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/style/rewrite"
        opener = build_opener(ProxyHandler({}))
        csrf = {"X-Cockpit-Req": "1"}
        cookie = {"Cookie": f"{cockpit_server.COOKIE_NAME}={token}"}
        headers = {**csrf, **cookie, "Content-Type": "application/json"}

        def request(body: bytes | None, request_headers: dict) -> tuple[int, dict]:
            req = Request(url, data=body, headers=request_headers)
            try:
                response = opener.open(req, timeout=5)
            except HTTPError as error:
                response = error
            with response:
                return response.code, json.load(response)

        for body in (None, b'{"mode": "off"}'):
            for blocked_headers, expected in (
                (cookie, 403), ({**headers, "Origin": "https://other.invalid"}, 403),
                ({**headers, "Host": "other.invalid"}, 403), (csrf, 401),
            ):
                status, result = request(body, blocked_headers)
                self.assertEqual(status, expected)
                self.assertEqual(result["ok"], False)
        self.assertFalse((private_style_dir(self.data) / "rewrite_mode.json").exists())
        self.assertEqual(request(None, headers), (
            200, {"mode": "off", "enabled": False, "reason": "off", "brain_label": ""},
        ))
        self.assertEqual(request(b'{"mode": "auto"}', headers), (
            200, {"mode": "auto", "enabled": True, "reason": "ok", "brain_label": HTTP_BRAIN["model"]},
        ))
        for invalid in (b"{", b"[]", b"{}", b'{"mode": []}', b'{"mode": "ON"}', b'{"mode": "on", "other": true}'):
            status, result = request(invalid, headers)
            self.assertEqual(status, 400)
            self.assertTrue(result["error"])
        self.assertEqual(request(b'{"mode": "off"}', headers),
                         (200, {"mode": "off", "enabled": False, "reason": "off", "brain_label": ""}))
        self.assertEqual(request(None, headers)[1]["mode"], "off")
        with mock.patch.object(cockpit_style_api, "save_rewrite_mode", side_effect=PermissionError):
            self.assertEqual(request(b'{"mode": "on"}', headers)[0], 500)
        self.assertEqual(clarity_rewrite.get_rewrite_mode(self.data), "off")


class RewriteModeUiTests(unittest.TestCase):
    def test_bilingual_copy_and_setting_order_in_rebuilt_html(self) -> None:
        from scripts.build_cockpit import build_cockpit

        with tempfile.TemporaryDirectory() as tmp:
            html = build_cockpit(data_dir=Path(tmp)).read_text(encoding="utf-8")
        self.assertRegex(html, r"\$\{renderResponseStyle\(\)\}\s+\$\{renderRewriteMode\(\)\}")
        self.assertIn('for="rewriteModeSelect"', html)
        self.assertIn('id="rewriteModeStatus" role="status"', html)
        for lang in ("zh-CN", "en"):
            with self.subTest(lang=lang):
                source = ROOT / "locales" / lang / "ui.toml"
                strings = tomllib.loads(source.read_text(encoding="utf-8"))["cockpit"]["rewrite_mode"]
                self.assertEqual(set(strings), {
                    "title", "description", "auto", "on", "off", "loading", "status_ok", "status_off",
                    "status_no_http_brain", "status_no_http_brain_on", "status_config_fault",
                    "saved", "save_failed", "load_failed",
                })
                self.assertIn("{model}", strings["status_ok"])
                for value in strings.values():
                    self.assertIn(value, html)
                for name in (DEFAULT_AGENT_NAME, DEFAULT_OWNER_TITLE, "Boss", "Mr."):
                    for value in strings.values():
                        self.assertNotRegex(value, r"\b" + re.escape(name) + r"\b")

    @unittest.skipUnless(NODE, "Node.js is needed to execute Cockpit JavaScript")
    def test_immediate_save_updates_only_the_rewrite_setting(self) -> None:
        fixture = {"ui": {
            lang: tomllib.loads((ROOT / "locales" / lang / "ui.toml").read_text(encoding="utf-8"))["cockpit"]
            for lang in ("zh-CN", "en")
        }}
        result = proc.run(
            [NODE, "-e", VM_SETUP + r"""
elements.rewriteModeSelect = {...element(), isConnected: true};
elements.rewriteModeStatus = {...element(), isConnected: true};
const select = elements.rewriteModeSelect;
const status = elements.rewriteModeStatus;
evaluate("DATA.liveServer = true; location.protocol = 'http:'; CUR_LANG = 'en';");
evaluate("routingDraftDirty = true; draftRoutingSlots = {fast:{primary:{model:'unsaved-model'}}};");
evaluate("showCfgToast = (text, ok = true) => { fixture.toast = [text, ok]; }");
context.calls = [];
context.state = {mode: 'auto', enabled: true, reason: 'ok', brain_label: 'running-model'};
evaluate("apiCall = async (...args) => { calls.push(args); return {ok: true, data: state}; }");
(async () => {
  await evaluate('refreshRewriteMode()');
  assert.equal(select.value, 'auto');
  assert.equal(status.textContent, 'Active with running-model');
  select.value = 'off';
  context.state = {mode: 'off', enabled: false, reason: 'off', brain_label: ''};
  await evaluate('saveRewriteMode(elements.rewriteModeSelect)');
  assert.equal(JSON.stringify(context.calls), '[["/api/style/rewrite"],["/api/style/rewrite","POST",{"mode":"off"}]]');
  assert.equal(status.textContent, 'Reply polishing is off');
  assert.equal(fixture.toast[1], true);
  evaluate("apiCall = async () => ({ok: false})");
  select.value = 'on';
  await evaluate('saveRewriteMode(elements.rewriteModeSelect)');
  assert.equal(select.value, 'off');
  assert.equal(select.disabled, false);
  assert.equal(fixture.toast[1], false);
  assert.equal(evaluate('routingDraftDirty'), true);
  assert.equal(evaluate('draftRoutingSlots.fast.primary.model'), 'unsaved-model');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""],
            input=json.dumps(fixture), cwd=ROOT, encoding="utf-8", capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_new_sources_are_utf8_without_bom_or_fixed_identity(self) -> None:
        for path in (Path(__file__), ROOT / "scripts" / "cockpit_style_api.py"):
            with self.subTest(path=path):
                source = path.read_bytes().decode("utf-8")
                self.assertFalse(source.startswith("\ufeff"))
        api = (ROOT / "scripts" / "cockpit_style_api.py").read_text(encoding="utf-8")
        for name in (DEFAULT_AGENT_NAME, DEFAULT_OWNER_TITLE, "Boss", "Mr."):
            self.assertNotIn(name, api)


if __name__ == "__main__":
    unittest.main()
