"""A successful update must reconnect to a different, responsive Cockpit server."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from core import proc
from scripts import cockpit_server as cockpit


@contextmanager
def _serve(data: Path, port: int = 0):
    with patch.object(cockpit, "maybe_trigger_background_radar_check"):
        server = cockpit.CockpitHttpServer(
            ("127.0.0.1", port), auth_manager=cockpit.CockpitAuthManager(data / "auth.json"),
            data_dir=data, env_path=data / ".env", enable_auto_shutdown=False,
        )
    thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def _request(port, route, *, post=False, headers=None):
    client = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        client.request("POST" if post else "GET", "/api/" + route, b"{}" if post else None, headers or {})
        response = client.getresponse()
        return response.status, json.load(response)
    finally:
        client.close()


class CockpitRestartTests(unittest.TestCase):
    def test_restart_probe_is_guarded_and_changes_when_the_port_is_reused(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        headers = {"X-Cockpit-Req": "1"}
        route = "ping?restart=1"
        with _serve(data) as old:
            port = old.server_port
            for post in (False, True):
                self.assertEqual(_request(port, "ping", post=post), (200, {"ok": True, "app": "jarvis_cockpit"}))
            self.assertEqual(_request(port, route)[0], 403)
            self.assertEqual(_request(port, route, headers={**headers, "Origin": "https://example.com"})[0], 403)
            with patch.object(cockpit, "apply_update", return_value={"ok": True, "status": "updated"}), \
                    patch.object(old, "schedule_update_restart") as restart:
                code, result = _request(port, "update/apply", post=True, headers=headers)
                self.assertEqual(code, 200)
                restart.assert_called_once()
            previous = result["server_instance"]
            self.assertTrue(previous)
            self.assertEqual(_request(port, route, headers=headers)[1]["server_instance"], previous)
        with _serve(data, port):
            code, ready = _request(port, route, headers=headers)
            self.assertEqual(code, 200)
            self.assertNotEqual(ready["server_instance"], previous)

    @unittest.skipUnless(shutil.which("node"), "Node is required for Cockpit JavaScript tests")
    def test_stale_forbidden_hung_or_unrelated_responses_never_trigger_reload(self):
        source = Path(__file__).resolve().parents[1] / "scripts/cockpit_tour.js"
        checks = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const replies = ['old', 'denied', 'other', 'missing', 'hung', 'new'];
const seen = [];
let reloads = 0;
const ctx = vm.createContext({
  AbortController, DATA: {}, CUR_LANG: 'en', uiT: () => '', isLive: () => false,
  document: {getElementById: () => null},
  setTimeout: callback => setImmediate(callback), clearTimeout: clearImmediate,
  location: {reload: () => { reloads++; }},
  fetch: async (path, options) => {
    seen.push([path, options.headers['X-Cockpit-Req'], options.cache]);
    const step = replies.shift();
    if (step === 'hung') return new Promise((_, reject) =>
      options.signal.addEventListener('abort', () => reject(Error('timeout')), {once:true}));
    const instance = step === 'old' ? 'old' : step === 'missing' ? undefined : 'next';
    return {ok:step !== 'denied', json:async () =>
      ({ok:true, app:step === 'other' ? 'other' : 'jarvis_cockpit', server_instance:instance})};
  }
});
vm.runInContext(require('fs').readFileSync(process.argv[2], 'utf8'), ctx);
const limit = setTimeout(() => {throw Error('unbounded restart check')}, 2000);
vm.runInContext("waitForRestartAndReload('old')", ctx).then(() => {
  clearTimeout(limit);
  assert.equal(reloads, 1);
  assert.equal(seen.length, 6);
  for (const req of seen) assert.deepEqual(req, ['/api/ping?restart=1', '1', 'no-store']);
}).catch(error => {clearTimeout(limit); console.error(error); process.exitCode = 1;});
"""
        result = proc.run([shutil.which("node"), "-", str(source)], input=checks, text=True,
                          capture_output=True, encoding="utf-8", timeout=8)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
