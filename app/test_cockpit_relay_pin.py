"""Local relay key enrollment with a locked cockpit and an untrusted HTTP origin."""

import http.client
import json
import shutil
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from app import test_v110_vault_cockpit as fixture
from app.peer_bridge import PeerRelayClient, PeerRelayError
from core import peer_settings, proc, secure_relay
from core.peer_crypto import load_relay_box_key

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


class PinTests(unittest.TestCase):
    unlock = fixture.CockpitVaultAPITests.unlock

    def setUp(self):
        fixture.CockpitVaultAPITests.setUp(self)
        self.url = "http://relay.invalid:18443"
        self.status = {"action": "status", "relay_url": self.url}
        peer_settings.save_relay_settings(self.url, False, data_dir=self.data)
        self.secret, self.public = load_relay_box_key(self.data / "fixture-relay")
        self.pin = {"action": "pin", "relay_url": self.url, "confirm": True, "verified_public": self.public}

    def call(self, body, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/api/identity/relay-pin", json.dumps(body), {**self.headers, **headers})
            with conn.getresponse() as response:
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                data = response.read().decode("utf-8")
                self.assertNotIn(self.secret, data)
                return response.status, json.loads(data)
        finally:
            conn.close()

    def test_unlocked_local_session_required_for_display_and_import(self):
        for body in (self.status, self.pin):
            self.assertEqual(self.call(body)[0], 401)
        self.unlock()
        for body in (self.status, self.pin):
            for headers, code in (({"Cookie": ""}, 401), ({"X-Cockpit-Req": ""}, 403),
                                  ({"Origin": "https://wrong.invalid"}, 403), ({"Host": "other.invalid"}, 403)):
                self.assertEqual(self.call(body, **headers)[0], code)
        self.assertIsNone(secure_relay.pinned_key(self.url, self.data))

    def test_manual_import_cannot_fetch_or_overwrite_and_handshake_checks_identity(self):
        self.unlock()
        with (mock.patch.object(PeerRelayClient, "_exchange") as send,
              mock.patch("scripts.cockpit_identity_api.notify_hud_identity_changed") as wake):
            self.assertEqual(self.call(self.status), (200, {"ok": True, "relay_url": self.url, "public": None}))
            self.assertEqual(self.call(dict(self.pin, verified_public=self.public.upper()))[0], 200)
            wake.assert_called_once_with(self.data)
            self.assertEqual(self.call(self.status), (200, {"ok": True, "relay_url": self.url, "public": self.public}))
            replacement = load_relay_box_key(self.data / "other-relay")[1]
            self.assertEqual(self.call(dict(self.pin, verified_public=replacement))[0], 409)
            self.assertEqual(self.call(dict(self.status, action="reset"))[0], 400)
            send.assert_not_called()
            send.return_value = {"v": secure_relay.VERSION, "public": replacement}
            client = PeerRelayClient(data_dir=self.data)
            with self.assertRaises(PeerRelayError):
                client.post("/api/diplomat/inbox", {"sensitive": True})
            send.assert_called_once_with(secure_relay.HELLO, b"{}", {}, 35)
            self.assertEqual(secure_relay.pinned_key(self.url, self.data), self.public)

    def test_full_key_and_matching_saved_address_required(self):
        self.unlock()
        for change in ({"confirm": 1}, {"confirm": False}, {"force": True}, {"action": "replace"},
                       {"verified_public": self.public[:32]}, {"verified_public": self.public + "0"},
                       {"verified_public": "0" * 64}, {"verified_public": None}, {"verified_public": "z" * 64}):
            self.assertEqual(self.call(dict(self.pin, **change))[0], 400)
        for address in ("", "https://relay.invalid:18443", self.url + "/private", "http://other.invalid"):
            self.assertEqual(self.call(dict(self.pin, relay_url=address))[0], 409)
        self.assertIsNone(secure_relay.pinned_key(self.url, self.data))

    def test_upgraded_http_client_only_sends_sealed_data_after_local_confirmation(self):
        import socket
        import threading
        from http.server import ThreadingHTTPServer
        from core.peer_protocol import make_peer_card
        from scripts.cloud_node import make_cloud_handler, _RateGuard
        from scripts.cloud_peer_hub import PeerHub

        card = make_peer_card(data_dir=self.data)
        hub = PeerHub(self.data / "fixture-relay", env={"JARVIS_PRIMARY_INSTANCE_ID": card["instance_id"]},
                      host_data_dir=self.data / "fixture-host", poll_timeout=0)
        self.addCleanup(hub.close)
        handler = make_cloud_handler("loopback-test", _RateGuard(), peer_hub=hub)
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)
        client = PeerRelayClient(data_dir=self.data)
        route = "/api/diplomat/register-self"
        with mock.patch.object(client, "_exchange") as send:
            with self.assertRaises(PeerRelayError) as pending:
                client.post(route, {"card": card})
            self.assertEqual(pending.exception.status, 426)
            send.assert_not_called()
        self.unlock()
        self.assertEqual(self.call(self.pin)[0], 200)
        # Resolve only to the test socket while preserving the non-loopback trust policy.
        local = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", server.server_address)]
        with (mock.patch.object(socket, "getaddrinfo", return_value=local),
              mock.patch.object(client, "_exchange", wraps=client._exchange) as send):
            result = client.post(route, {"card": card}, timeout=5)
        self.assertEqual(result["role"], "primary")
        self.assertEqual([c.args[0] for c in send.call_args_list], [secure_relay.HELLO, route])
        wire = send.call_args_list[1].args[1]
        self.assertEqual(set(json.loads(wire)), {"v", "box"})
        self.assertNotIn(card["pubkey_hex"].encode(), wire)

    def test_stale_address_is_rechecked_under_the_write_lock(self):
        self.unlock()
        save = peer_settings.pin_relay_box_key
        other = "https://changed.invalid"

        def race(*args, **kwargs):
            peer_settings.save_relay_settings(other, False, data_dir=self.data)
            return save(*args, **kwargs)

        with mock.patch.object(peer_settings, "pin_relay_box_key", side_effect=race):
            self.assertEqual(self.call(self.pin)[0], 400)
        self.assertIsNone(secure_relay.pinned_key(self.url, self.data))
        self.assertIsNone(secure_relay.pinned_key(other, self.data))


class PinPanelTests(unittest.TestCase):
    def test_bilingual_confirmation_names_both_inputs(self):
        zh, en = [tomllib.loads((ROOT / "locales" / lang / "ui.toml").read_text(encoding="utf-8"))["cockpit"]["relay_pin"]
                  for lang in ("zh-CN", "en")]
        self.assertEqual(zh.keys(), en.keys())
        for labels in (zh, en):
            self.assertIn("{key}", labels["confirm"])
            self.assertIn("{url}", labels["confirm"])

    @unittest.skipUnless(NODE, "Node.js required for DOM test")
    def test_paste_confirm_copy_and_stale_responses(self):
        script = r"""
const fs = require('node:fs'), assert = require('node:assert/strict');
const source = fs.readFileSync('scripts/cockpit_assets/cockpit_identity.js', 'utf8');
function element(tag) {
  return {
    tag, style: {}, children: [], isConnected: true,
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    setAttribute(k, v) { this[k] = v; },
    addEventListener(k, handler) { this[k] = handler; },
    focus() {},
  };
}
const document = {getElementById: () => null, createElement: element};
const window = {confirm: () => false};
const uiT = (key, values) => key + JSON.stringify(values || {}), showCfgToast = () => {};
const url = 'http://relay.invalid:18443', key = 'ab'.repeat(32), copied = [];
Object.defineProperty(globalThis,'navigator',{value:{clipboard:{writeText: async value => copied.push(value)}}});
const panel = element('details'), address = element('input'), calls = [];
let pin, hold, saved = 0;
async function apiCall(route, method, body) {
  assert.equal(route, '/api/identity/relay-pin');
  assert.equal(method, 'POST');
  calls.push(body);
  if (body.action==='pin') pin = body.verified_public;
  if (hold) await hold;
  return {ok:true, data:{relay_url:url,public:pin || null}};
}
const refresh = eval(source + '\nmountRelayPinControls(panel, address, () => { saved++; })');
const form = () => panel.children[1], field = () => form().children[0].children[0];
const submit = () => form().onsubmit({preventDefault() {}});
(async () => {
  address.value = url;
  await refresh(url);
  assert(panel.open && !field().value && !field().readOnly);
  field().value = key.slice(1);
  await submit();
  field().value = key;
  await submit();
  assert.equal(calls.length,1);
  window.confirm = message => message.includes(key) && message.includes(url);
  await submit();
  assert.deepEqual(calls.at(-1), {action:'pin',relay_url:url,verified_public:key,confirm:true});
  assert.equal(saved,1);
  assert(field().readOnly && field().value===key);
  await submit();
  assert.deepEqual(copied,[key]);
  let release;
  hold = new Promise(resolve => release=resolve);
  const pending = refresh(url);
  address.value = 'http://else.invalid';
  address.input();
  release();
  await pending;
  assert(panel.hidden && !panel.children.length);
})().catch(err => { console.error(err); process.exitCode=1; });
"""
        result = proc.run([NODE, "-e", script], cwd=ROOT, capture_output=True, timeout=15, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
