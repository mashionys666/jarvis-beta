"""Authenticated cockpit controls for cloud standby and member vault metadata."""

from __future__ import annotations

import http.client
import json
import secrets
import shutil
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from app.peer_bridge import PeerRelayError
from core import proc
from scripts.cockpit_server import COOKIE_NAME, CockpitAuthManager, CockpitHttpServer

_ROOT = Path(__file__).resolve().parents[1]
_NODE = shutil.which("node")
_VAULT = {"slot": "member", "status": "frozen", "bytes": 2048, "updated_at": 1700000000.5}


class CockpitVaultAPITests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.remote = self.enterContext(mock.patch("core.vault_control.manage_vault_remote", autospec=True))
        self.enterContext(mock.patch("scripts.cockpit_server.maybe_trigger_background_radar_check"))
        auth = CockpitAuthManager(self.data / "auth.json")
        server = CockpitHttpServer(
            ("127.0.0.1", 0), auth_manager=auth, data_dir=self.data, env_path=self.data / ".env",
            config_path=self.data / "brain.json", enable_auto_shutdown=False,
        )
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        self.auth = auth
        self.headers = {"Content-Type": "application/json", "X-Cockpit-Req": "1"}

    def unlock(self):
        ok, cookie, _ = self.auth.setup_initial_password(secrets.token_urlsafe(16))
        self.assertTrue(ok)
        self.headers["Cookie"] = f"{COOKIE_NAME}={cookie}"

    def post(self, body, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/api/identity/vault", json.dumps(body), {**self.headers, **headers})
            with conn.getresponse() as response:
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                return response.status, json.load(response)
        finally:
            conn.close()

    def test_requires_local_unlock_even_before_initial_setup(self):
        payload = {"action": "status"}
        self.assertEqual(self.post(payload)[0], 401)
        self.unlock()
        self.assertEqual(self.post(payload, Cookie="")[0], 401)
        self.assertEqual(self.post(payload, **{"X-Cockpit-Req": ""})[0], 403)
        self.assertEqual(self.post(payload, Origin="https://invalid.example")[0], 403)
        self.remote.assert_not_called()

    def test_fixed_actions_clear_confirmation_and_no_target_override(self):
        self.unlock()
        for payload in (
            {}, {"action": []}, {"action": "destroy"}, {"action": "status", "role": "founder"},
            {"action": "enable", "slot": "member"}, {"action": "disable", "relay_url": "invalid"},
            {"action": "clear"}, {"action": "clear", "confirm": 1}, {"action": "clear", "confirm": "true"},
            {"action": "clear", "confirm": True, "instance_id": "other"},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.post(payload)[0], 400)
        self.remote.assert_not_called()

    def test_only_metadata_crosses_the_cockpit_boundary(self):
        self.unlock()
        for action in ("status", "enable", "disable", "clear"):
            state = {"enabled": action == "enable", "retention_days": 30, "vaults": [_VAULT]}
            self.remote.return_value = {
                **state, "internal": "private", "vaults": [{**_VAULT, "content": "private", "path": "private"}],
            }
            body = {"action": action, "confirm": True} if action == "clear" else {"action": action}
            self.assertEqual(self.post(body), (200, {"ok": True, **state}))
            self.remote.assert_called_once_with(action, data_dir=self.data)
            self.remote.reset_mock()

    def test_server_switch_never_masks_local_sync_veto(self):
        self.unlock()
        veto = self.data / "memory" / ".disable_cloud_state_sync"
        veto.parent.mkdir(parents=True, exist_ok=True)
        veto.touch()
        self.remote.return_value = {"enabled": True, "retention_days": 30, "vaults": []}
        for action in ("status", "enable"):
            code, state = self.post({"action": action})
            self.assertEqual(code, 200)
            self.assertTrue(state["enabled"] and state["local_only"])
            self.assertTrue(veto.is_file())

    def test_member_rejection_and_relay_errors_do_not_leak_details(self):
        self.unlock()
        for failure, status in (
            (PeerRelayError(403, "private"), 403), (PeerRelayError(404, "private"), 426),
            (PeerRelayError(0, "private"), 502), (OSError("private"), 502),
        ):
            self.remote.side_effect = failure
            code, result = self.post({"action": "clear", "confirm": True})
            self.assertEqual(status, code)
            self.assertFalse(result["ok"])
            self.assertNotIn("private", json.dumps(result))
            self.assertNotIn("vaults", result)

    def test_invalid_remote_metadata_is_not_rendered(self):
        self.unlock()
        for override in ({"slot": "../private"}, {"status": "private"}, {"bytes": -1}, {"updated_at": "private"}):
            self.remote.return_value = {"enabled": False, "retention_days": 30, "vaults": [{**_VAULT, **override}]}
            self.assertEqual(self.post({"action": "status"}), (502, {"ok": False, "error": "vault_unavailable"}))


class CockpitVaultUITests(unittest.TestCase):
    def test_bilingual_copy(self):
        zh, en = [
            tomllib.loads((_ROOT / "locales" / lang / "ui.toml").read_text(encoding="utf-8"))["cockpit"]["cloud_vault"]
            for lang in ("zh-CN", "en")
        ]
        self.assertEqual(zh.keys(), en.keys())
        for texts in (zh, en):
            self.assertIn("{days}", texts["retention"])
            self.assertIn("{time}", texts["updated"])
            self.assertTrue(all(texts.values()))
        self.assertEqual(zh["title"], "云端待机上下文")
        self.assertEqual(en["title"], "Cloud standby context")

    @unittest.skipUnless(_NODE, "Node.js required for the cockpit DOM test")
    def test_switch_confirmation_and_lost_authorization(self):
        script = r"""
const fs = require('node:fs'), assert = require('node:assert/strict');
const source = fs.readFileSync('scripts/cockpit_assets/cockpit_identity.js', 'utf8');
function element(tag) {
  return {
    tag, children: [], style: {}, isConnected: true,
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren() { this.children = []; },
    setAttribute(key, value) { this[key] = value; },
    querySelectorAll(tag) {
      return this.children.flatMap(node => node.tag === tag ? [node] : node.querySelectorAll(tag));
    },
  };
}
const document = {getElementById: () => null, createElement: element};
const panel = element('div'), calls = [], window = {confirm: () => false};
const CUR_LANG = 'en', uiT = key => key, showCfgToast = () => {};
let forbidden = false, hold;
async function apiCall(route, method, body) {
  assert.equal(route, '/api/identity/vault');
  assert.equal(method, 'POST');
  calls.push(body);
  if (forbidden) return {status: 403, ok: false};
  if (hold) await hold;
  return {ok: true, data: {enabled: body.action === 'enable', local_only: true, retention_days: 30,
    vaults: [{slot: 'member', status: 'active', bytes: 0, updated_at: 0, content: 'private'}]}};
}
const refresh = eval(source + '\nmountVaultControls(panel)');
const buttons = () => panel.querySelectorAll('button');
const toggle = () => buttons().find(node => node.role === 'switch');
const clear = () => buttons().find(node => node.textContent === 'cloud_vault.clear');
(async () => {
  await refresh(false);
  assert(panel.hidden && !calls.length);
  await refresh(true);
  assert.equal(toggle()['aria-checked'], 'false');
  assert(!JSON.stringify(panel).includes('private'));
  await toggle().onclick();
  assert.equal(toggle()['aria-checked'], 'true');
  assert(panel.querySelectorAll('p').some(node => node.role === 'status' && node.textContent === 'cloud_vault.local_only'));
  await toggle().onclick();
  assert.equal(toggle()['aria-checked'], 'false');
  await clear().onclick();
  assert.deepEqual(calls.map(item => item.action), ['status', 'enable', 'disable']);
  window.confirm = () => true;
  await clear().onclick();
  assert.deepEqual(calls.at(-1), {action:'clear', confirm:true});
  forbidden = true;
  await refresh(true);
  assert(panel.hidden && !panel.children.length);
  forbidden = false;
  let release;
  hold = new Promise(resolve => release = resolve);
  const pending = refresh(true);
  await refresh(false);
  release();
  await pending;
  assert(panel.hidden && !panel.children.length);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = proc.run([_NODE, "-e", script], cwd=_ROOT, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
