"""Regression tests for device identity recovery, relay limits, and Cockpit updates."""

import base64
import hashlib
import hmac
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.peer_bridge import PeerRelayClient, PeerRelayError
from core import proc as jarvis_proc
from core import device_anchor
from core.cloud_task_lease import OfflineQuotaGuard
from core.identity import (
    canonical_json,
    ensure_agent_identity,
    sign_peer_http_request,
    update_agent_profile,
    verify_peer_http_request,
)
from core.peer_protocol import make_peer_card
from scripts.cloud_peer_hub import PeerHub, list_tenants, upsert_tenant

ROOT = Path(__file__).resolve().parent.parent
FP = "a" * 64
OTHER_FP = "b" * 64


class IdentityAnchorTests(unittest.TestCase):
    def test_restore_identity_after_project_deletion(self):
        self._check_recovery(test_mode="1", protection="portable")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI is required")
    def test_restore_dpapi_sealed_identity_after_project_deletion(self):
        self._check_recovery(test_mode="0", protection="dpapi")

    def _check_recovery(self, *, test_mode, protection):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            anchor = root / "local" / "identity_anchor.json"
            before, after = root / "dir_a", root / "dir_b"
            with mock.patch.dict(os.environ, JARVIS_IDENTITY_ANCHOR_PATH=str(anchor), JARVIS_TEST_MODE=test_mode):
                identity = ensure_agent_identity(before)
                profile = update_agent_profile(
                    agent_name="星期五", owner_title="姐姐", capabilities=["协助"], data_dir=before,
                )
                record = json.loads(anchor.read_text(encoding="utf-8"))
                self.assertEqual(record["key_protection"], protection)
                self.assertEqual(len(base64.b64decode(record["private_seed"])) == 32, protection == "portable")
                self.assertNotIn("private_seed", profile)

                route, body = "/api/diplomat/register-self", b'{"test":true}'
                original = sign_peer_http_request("POST", route, body, data_dir=before)
                shutil.rmtree(before)
                after.mkdir()
                restored = ensure_agent_identity(after)
                recovered = sign_peer_http_request("POST", route, body, data_dir=after)

                self.assertEqual(restored, profile)
                self.assertEqual(restored["instance_id"], identity["instance_id"])
                self.assertEqual(restored["pubkey_hex"], identity["pubkey_hex"])
                self.assertEqual((restored["agent_name"], restored["owner_title"]), ("星期五", "姐姐"))
                self.assertEqual(record, json.loads((after / "memory" / ".agent_identity.json").read_text(encoding="utf-8")))
                self.assertTrue(verify_peer_http_request(original, "POST", route, body, restored["pubkey_hex"], {}))
                self.assertTrue(verify_peer_http_request(recovered, "POST", route, body, restored["pubkey_hex"], {}))

    def test_existing_install_backfills_anchor_and_rejects_tampered_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            anchor = root / "identity_anchor.json"
            with mock.patch.dict(os.environ, JARVIS_IDENTITY_ANCHOR_PATH="oFf", JARVIS_TEST_MODE="1"):
                identity = ensure_agent_identity(root / "existing")
                self.assertIsNone(device_anchor.resolve_identity_anchor_path())
                self.assertFalse(anchor.exists())
            with mock.patch.dict(os.environ, JARVIS_IDENTITY_ANCHOR_PATH=str(anchor), JARVIS_TEST_MODE="1"):
                self.assertEqual(ensure_agent_identity(root / "existing"), identity)
                record = device_anchor.load_anchored_identity(anchor)
                self.assertEqual(record["instance_id"], identity["instance_id"])
                record["capabilities_sig"] = "00" * 64
                self.assertTrue(device_anchor.save_anchored_identity(anchor, record))
                self.assertNotEqual(ensure_agent_identity(root / "new")["instance_id"], identity["instance_id"])

    def test_default_path_isolated_from_unit_tests_and_custom_dirs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            primary, custom = root / "primary", root / "custom"
            with mock.patch.dict(os.environ, JARVIS_IDENTITY_ANCHOR_PATH="", LOCALAPPDATA=temporary,
                                 XDG_DATA_HOME=temporary, JARVIS_TEST_MODE="0"):
                self.assertIsNone(device_anchor.resolve_identity_anchor_path(primary))
                with mock.patch.object(device_anchor, "_in_test_mode", return_value=False), \
                     mock.patch.object(device_anchor, "get_data_dir", return_value=primary) as get_data:
                    expected = root / ("JarvisOS" if os.name == "nt" else "jarvis-os") / "identity_anchor.json"
                    self.assertEqual(device_anchor.resolve_identity_anchor_path(primary), expected)
                    self.assertIsNone(device_anchor.resolve_identity_anchor_path(custom))
                    get_data.assert_called_with(auto_bootstrap=False)


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, JARVIS_TEST_DEVICE_FP=""))
        device_anchor._device_fingerprint.cache_clear()
        self.addCleanup(device_anchor._device_fingerprint.cache_clear)

    def test_real_fingerprint_is_stable_without_subprocesses(self):
        with mock.patch("subprocess.Popen", side_effect=AssertionError("Hardware query spawned a process")) as popen:
            fingerprint = device_anchor.compute_device_fingerprint_hex()
            self.assertRegex(fingerprint, r"\A[0-9a-f]{64}\Z")
            self.assertEqual(device_anchor.compute_device_fingerprint_hex(), fingerprint)
            popen.assert_not_called()

    def test_hmac_cache_and_test_only_override(self):
        query = "_windows_device_parts" if os.name == "nt" else "_posix_device_parts"
        expected = hmac.new(b"JarvisOS:DeviceAntiSybil:v1", b"machine|profile|42", hashlib.sha256).hexdigest()
        with mock.patch.object(device_anchor, query, return_value=["machine", "profile", "42"]) as hardware:
            with mock.patch.dict(os.environ, JARVIS_TEST_DEVICE_FP=FP):
                self.assertEqual(device_anchor.compute_device_fingerprint_hex(), FP)
                with mock.patch.object(device_anchor, "_in_test_mode", return_value=False):
                    self.assertEqual(device_anchor.compute_device_fingerprint_hex(), expected)
            with mock.patch.dict(os.environ, JARVIS_TEST_DEVICE_FP=FP.upper()):
                self.assertEqual(device_anchor.compute_device_fingerprint_hex(), expected)
            hardware.assert_called_once_with()


class RelayDeviceLimitTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, JARVIS_IDENTITY_ANCHOR_PATH="off", JARVIS_TEST_MODE="1"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.primary = self.root / "primary"
        self.host_id = ensure_agent_identity(self.primary)["instance_id"]
        self.hub = PeerHub(self.root / "relay", env={"JARVIS_PRIMARY_INSTANCE_ID": self.host_id})
        self.addCleanup(self.hub.close)

    def request(self, data_dir, operation, payload):
        path = "/api/diplomat/" + operation
        from app.relay_test_support import relay_wire
        raw, decode = relay_wire(self.hub, path, payload, data_dir)
        headers = {"Content-Length": str(len(raw)), **sign_peer_http_request("POST", path, raw, data_dir=data_dir)}
        send = mock.Mock()
        handler = SimpleNamespace(path=path, headers=headers, rfile=io.BytesIO(raw), client_address=("127.0.0.1", 0),
                                  _send_json=send, _verify_token=lambda: False)
        self.assertTrue(self.hub.dispatch(handler, "POST", path))
        send.assert_called_once()
        return decode(*send.call_args.args)

    def call(self, data_dir, operation, **fields):
        return self.request(data_dir, operation, {"card": make_peer_card(data_dir=data_dir), **fields})

    def pair(self, peer, **fields):
        status, invite = self.call(self.primary, "pair/create")
        self.assertEqual(status, 200)
        return self.call(peer, "pair/claim", code=invite["code"], **fields)

    def test_registration_limits_new_ids_and_allows_other_devices_and_expired_window(self):
        first, second, third, fourth = [self.root / name for name in ("one", "two", "three", "four")]
        for peer in (first, second, third, fourth):
            self.assertEqual(self.pair(peer, device_fp=None)[0], 200)
        for peer in (first, second):
            self.assertEqual(self.call(peer, "register-self", device_fp=FP)[0], 200)
        status, result = self.call(third, "register-self", device_fp=FP)
        self.assertEqual(status, 429)
        self.assertIn("24 小时", result["error"])
        self.assertEqual(self.call(third, "register-self", device_fp=OTHER_FP)[0], 200)
        self.assertEqual(self.call(first, "register-self", device_fp=FP)[0], 200)
        with self.hub._db(write=True) as conn:
            conn.execute("UPDATE device_identities SET first_seen=first_seen-86400 WHERE device_fp=?", (FP,))
        self.assertEqual(self.call(fourth, "register-self", device_fp=FP)[0], 200)

    def test_pair_routes_share_limit_and_preserve_rejected_invite(self):
        first, second, third = [self.root / name for name in ("one", "two", "three")]
        self.assertEqual(self.call(first, "pair/create", device_fp=FP)[0], 200)
        self.assertEqual(self.pair(second, device_fp=FP)[0], 200)
        self.assertEqual(self.call(third, "pair/create", device_fp=FP)[0], 429)
        _, invite = self.call(self.primary, "pair/create")
        self.assertEqual(self.call(third, "pair/claim", code=invite["code"], device_fp=FP)[0], 429)
        self.assertEqual(self.call(third, "pair/claim", code=invite["code"], device_fp=OTHER_FP)[0], 200)
        for operation in ("register-self", "pair/create", "pair/claim"):
            for invalid in ([], "", "F" * 64, "a" * 65):
                with self.subTest(operation=operation, invalid=invalid):
                    status, result = self.call(third, operation, device_fp=invalid)
                    self.assertEqual((status, result["error"]), (400, "invalid_device_fp"))

    def test_signed_client_payloads_and_bound_tenant_exemption(self):
        for name in ("one", "two"):
            self.assertEqual(self.call(self.root / name, "pair/create", device_fp=FP)[0], 200)
        member = self.root / "member"
        profile = ensure_agent_identity(member)
        tenant = {key: profile[key] for key in ("instance_id", "pubkey_hex", "agent_name")}
        tenant.update(slot="member", owner_userid="member", wecom_corp_id="fixture-corp", wecom_agent_id="102",
                      wecom_secret="fixture-secret", wecom_token="fixture-token",
                      wecom_aes_key=base64.b64encode(bytes(32)).decode("ascii").rstrip("="))
        upsert_tenant(tenant, data_dir=self.hub.data_dir)

        def dispatch(path, payload, *, timeout):
            operation = path.removeprefix("/api/diplomat/")
            if operation != "pair/status":
                self.assertEqual(payload["device_fp"], FP)
            status, result = self.request(member, operation, payload)
            if status != 200:
                raise PeerRelayError(status, result["error"])
            self.assertNotIn("device_fp", json.dumps(result))
            return result

        client = PeerRelayClient("http://127.0.0.1:8000", data_dir=member)
        with mock.patch.object(client, "post", side_effect=dispatch), mock.patch.dict(os.environ, JARVIS_TEST_DEVICE_FP=FP):
            self.assertEqual(client.register_self()["role"], "tenant")
            self.assertIn("code", client.pair_create())
            _, invite = self.call(self.primary, "pair/create", device_fp=FP)
            self.assertEqual(client.pair_claim(invite["code"])["instance_id"], self.host_id)
        self.assertEqual(list_tenants(self.hub.data_dir)[0]["device_fp"], FP)
        self.assertEqual(upsert_tenant(tenant, data_dir=self.hub.data_dir)["device_fp"], FP)


class OfflineQuotaDeviceTests(unittest.TestCase):
    def test_shared_quota_follows_the_device_across_slots(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = OfflineQuotaGuard(Path(temporary))
            old = {"slot": "old", "device_fp": FP, "shared_offline": True, "daily_offline_limit": 2}
            new = {**old, "slot": "new"}
            self.assertEqual(guard.charge(old), (True, ""))
            self.assertEqual(guard.charge(new), (True, ""))
            self.assertFalse(guard.charge(old)[0])
            self.assertFalse(guard.charge(new)[0])
            self.assertTrue(guard.charge({**new, "slot": "different-device", "device_fp": OTHER_FP})[0])
            self.assertTrue(guard.charge({**new, "offline_api_key": "independent"})[0])
            self.assertFalse(guard.charge(new)[0])

    def test_existing_slot_usage_carries_forward_when_fingerprint_is_learned(self):
        with tempfile.TemporaryDirectory() as temporary:
            guard = OfflineQuotaGuard(Path(temporary))
            slot = {"slot": "existing", "shared_offline": True, "daily_offline_limit": 1}
            self.assertTrue(guard.charge(slot)[0])
            self.assertFalse(guard.charge({**slot, "device_fp": FP})[0])
            self.assertFalse(guard.charge({**slot, "slot": "replacement", "device_fp": FP})[0])


_COCKPIT_HARNESS = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.className = '';
    this.textContent = '';
    this.disabled = false;
    this.open = false;
    this.classList = {
      contains: (name) => this.className.split(' ').includes(name),
      toggle: (name, enabled) => {
        const classes = new Set(this.className.split(' ').filter(Boolean));
        if (enabled) classes.add(name);
        else classes.delete(name);
        this.className = [...classes].join(' ');
      }
    };
  }
  appendChild(child) { child.parent = this; this.children.push(child); }
  replaceChildren() { this.children = []; }
  setAttribute(name, value) { this[name] = value; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const result = child.find(predicate);
      if (result) return result;
    }
  }
}

const tick = () => new Promise(resolve => setImmediate(resolve));

function setup(failedPolls = 1) {
  const body = new Element('body');
  const installed = new Element('button');
  installed.id = 'installedVersion';
  installed.dataset = { version: '0.9.1' };
  installed.textContent = 'v0.9.1';
  body.appendChild(installed);
  const dialog = new Element('dialog');
  dialog.id = 'releaseDialog';
  body.appendChild(dialog);
  const getElementById = id => body.find(el => el.id === id);
  const byClass = name => body.find(el => el.classList.contains(name));
  const button = label => body.find(el => el.tag === 'button' && el.textContent === label);
  const requests = [];
  let checks = 0;
  const timers = [];
  const toasts = [];
  const polls = [];
  let live = false;
  let reloads = 0;
  const context = vm.createContext({
    DATA: {}, CUR_LANG: 'en', uiT: () => '', isLive: () => live, showCfgToast: (...args) => toasts.push(args),
    document: { body, getElementById, createElement: (tag) => new Element(tag) },
    apiCall: (path, method) => {
      if (path === '/api/update/check') {
        checks++;
        return { ok: true, data: { update_available: true, remote_version: 'v0.9.2',
          remote_message: '查看更新说明', remote_message_en: 'See what changed.\nKeep your settings.' } };
      }
      assert.equal(path, '/api/update/apply');
      assert.equal(method, 'POST');
      return new Promise((resolve, reject) => requests.push({ resolve, reject }));
    },
    fetch: async (path, options) => {
      assert.equal(path, '/api/ping?restart=1');
      assert.equal(options.cache, 'no-store');
      assert.equal(options.headers['X-Cockpit-Req'], '1');
      polls.push(path);
      if (polls.length <= failedPolls) throw new Error('server restarting');
      return { ok: true, json: async () => ({ok:true, app:'jarvis_cockpit', server_instance:'new'}) };
    },
    AbortController,
    setTimeout: (callback, delay) => {
      const timer = [callback, delay];
      timers.push(timer);
      return timer;
    },
    clearTimeout: timer => {
      const i = timers.indexOf(timer);
      if (i !== -1) timers.splice(i, 1);
    },
    location: { reload: () => reloads++ },
  });
  vm.runInContext(source, context);
  live = true;
  const run = expression => vm.runInContext(expression, context);
  const advance = async delay => {
    const [callback, scheduledDelay] = timers.shift();
    assert.equal(scheduledDelay, delay);
    callback();
    await tick();
  };
  return { dialog, getElementById, byClass, button, requests, timers, toasts, polls, run, advance,
           get checks() { return checks; }, get reloads() { return reloads; } };
}

function assertProgress(ui) {
  assert.ok(ui.getElementById('updateToastBubble').classList.contains('is-updating'));
  assert.ok(ui.byClass('update-spinner'));
  assert.ok(ui.byClass('update-progress-bar'));
  assert.equal(ui.button('Details').disabled, true);
  assert.equal(ui.button('×'), undefined);
}

async function main() {
  const ui = setup();
  await ui.run('document.hidden = true; autoCheckCockpitUpdate()');
  assert.equal(ui.checks, 0);
  await ui.run('document.hidden = false; autoCheckCockpitUpdate()');
  assert.equal(ui.byClass('update-bubble-ver').textContent, 'v0.9.1 → v0.9.2');
  assert.equal(ui.getElementById('installedVersion').textContent, 'v0.9.1');
  assert.equal(ui.byClass('update-bubble-msg').textContent, 'See what changed.');
  ui.run("CUR_LANG='zh'; renderUpdateBubble(pendingUpdateInfo)");
  assert.equal(ui.byClass('update-bubble-msg').textContent, '查看更新说明');
  ui.run("CUR_LANG='en'; renderUpdateBubble(pendingUpdateInfo)");
  assert.equal(ui.run('versionChange("0.9.1")'), 'v0.9.1');
  await ui.run('autoCheckCockpitUpdate()');
  assert.equal(ui.checks, 1);
  await ui.run('lastUpdateCheck -= 6 * 3600000; autoCheckCockpitUpdate()');
  assert.equal(ui.checks, 2);
  await ui.run('autoCheckCockpitUpdate()');
  await ui.button('×').onclick();
  assert.equal(ui.getElementById('updateToastBubble'), undefined);
  await ui.run('showUpdate()');
  assert.ok(ui.dialog.open);
  assert.equal(ui.byClass('release-version').textContent.trim(), 'v0.9.1 → v0.9.2');
  assert.ok(ui.dialog.find(el => String(el.textContent).includes('Keep your settings.')));
  const applyButton = ui.button('Apply update');
  const applied = applyButton.onclick();
  assert.ok(!ui.dialog.open);
  assertProgress(ui);
  assert.match(ui.byClass('update-bubble-msg').textContent, /Downloading and verifying/);
  assert.equal(ui.button('Updating…').disabled, true);
  await Promise.all([applyButton.onclick(), ui.run('applyCockpitUpdate()')]);
  assert.equal(ui.requests.length, 1);
  ui.requests[0].resolve({ ok: true, data: {server_instance:'old'} });
  await tick();
  assertProgress(ui);
  assert.ok(ui.getElementById('updateToastBubble').classList.contains('is-done'));
  assert.match(ui.byClass('update-bubble-msg').textContent, /Waiting for console restart/);
  assert.equal(ui.reloads, 0);
  await ui.advance(900);
  assert.equal(ui.reloads, 0);
  await ui.advance(600);
  await applied;
  assert.equal(ui.polls.length, 2);
  assert.equal(ui.reloads, 1);

  const retry = setup(16);
  const failed = retry.run('applyCockpitUpdate()');
  const duplicate = retry.run('applyCockpitUpdate()');
  assertProgress(retry);
  assert.equal(retry.requests.length, 1);
  retry.requests[0].reject(new Error('Network unavailable'));
  await Promise.all([failed, duplicate]);
  assert.match(retry.byClass('update-bubble-msg').textContent, /Network unavailable/);
  assert.deepEqual(retry.toasts[0], ['Network unavailable', false]);
  assert.equal(retry.button('Retry update').disabled, false);
  const retried = retry.button('Retry update').onclick();
  assertProgress(retry);
  assert.equal(retry.requests.length, 2);
  retry.requests[1].resolve({ ok: true, data: {server_instance:'old'} });
  await tick();
  await retry.advance(900);
  for (let attempt = 1; attempt < 16; attempt++) {
    assert.equal(retry.reloads, 0);
    await retry.advance(600);
  }
  await retried;
  assert.equal(retry.polls.length, 16);
  assert.equal(retry.timers.length, 0);
  assert.equal(retry.reloads, 0);
  assert.match(retry.byClass('update-bubble-msg').textContent, /already installed/);
  await retry.button('×').onclick();
  await retry.run('showUpdate()');
  assert.equal(retry.checks, 0);
  const reconnect = retry.button('Reconnect').onclick();
  await retry.advance(900);
  await reconnect;
  assert.equal(retry.requests.length, 2);
  assert.equal(retry.reloads, 1);
}

main().catch(err => { console.error(err); process.exitCode = 1; });
"""


class CockpitUpdateTests(unittest.TestCase):
    def test_compiled_dashboard_includes_update_states(self):
        page = (ROOT / "dashboard" / "jarvis_cockpit.html").read_text(encoding="utf-8")
        for token in (".update-spinner", ".update-progress-bar", ".update-bubble.is-done",
                      "updating_msg", "restarting_msg", "waitForRestartAndReload"):
            self.assertIn(token, page)

    @unittest.skipUnless(shutil.which("node"), "Node is required for the Cockpit DOM harness")
    def test_dialog_handoff_double_click_retry_and_reconnect(self):
        source = (ROOT / "scripts/cockpit_tour.js").read_text(encoding="utf-8")
        script = "const source = " + json.dumps(source) + ";\n" + _COCKPIT_HARNESS
        result = jarvis_proc.run([shutil.which("node"), "-"], input=script, capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
