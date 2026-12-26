"""Loopback Cockpit API tests with an in-memory MCP registry."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import cockpit_server


class CockpitMcpTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.auth = cockpit_server.CockpitAuthManager(auth_file=self.data / "auth.json")
        with patch.object(cockpit_server, "maybe_trigger_background_radar_check"):
            self.server = cockpit_server.CockpitHttpServer(
                ("127.0.0.1", 0), data_dir=self.data, auth_manager=self.auth, enable_auto_shutdown=False
            )
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.cookie = ""
        module = ModuleType("core.mcp_registry")
        module.Registry = self.factory = Mock()
        self.enterContext(patch.dict(sys.modules, {module.__name__: module}))
        self.registry = self.factory.return_value
        self.row = {
            "server": "sample", "label": "Fixture", "transport": "https", "enabled": True,
            "mobile": False, "proxy": False, "ready": True, "detail": "Read-only search",
            "revision": "1234567890abcdef", "credential": True, "stored": True,
        }
        self.registry.rows.return_value = [{**self.row, "token": "private", "url": "hidden"}]
        self.registry.probe = AsyncMock(return_value={"tools": 2, "resources": 1, "token": "private"})
        self.change = {
            "action": "set", "server": "sample", "revision": self.row["revision"],
            "enabled": True, "mobile": True, "proxy": True,
        }

    def unlock(self):
        # Exercise session validation independently of password-file persistence.
        with self.auth._lock:
            sid = self.auth._issue_session_unlocked()
        self.cookie = f"{cockpit_server.COOKIE_NAME}={sid}"

    def request(self, body, *, path="/api/mcp", headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request("POST", path, json.dumps(body), {
                "Content-Type": "application/json", "Cookie": self.cookie,
                "X-Cockpit-Req": "1", **(headers or {}),
            })
            response = connection.getresponse()
            payload = response.read().decode("utf-8")
            self.assertNotIn("private", payload)
            self.assertNotIn("hidden", payload)
            return response.status, json.loads(payload)
        finally:
            connection.close()

    def test_session_and_csrf_required_before_registry(self):
        for action in ({"action": "list"}, self.change, {"action": "probe", "server": "sample"}):
            self.assertEqual(self.request(action)[0], 401)
        self.unlock()
        for headers in ({"X-Cockpit-Req": ""}, {"Host": "other"}, {"Origin": "https://other"}):
            self.assertEqual(self.request(self.change, headers=headers)[0], 403)
        self.assertEqual(self.request(self.change, path="/api/mcp?token=private")[0], 400)
        self.factory.assert_not_called()

    def test_public_list_probe_and_explicit_permissions(self):
        self.unlock()
        self.assertEqual(self.request({"action": "list"}), (200, {"ok": True, "servers": [self.row]}))
        self.factory.assert_called_once_with(self.data)
        self.registry.set.assert_not_called()
        self.registry.probe.assert_not_awaited()
        self.assertEqual(self.request({"action": "probe", "server": "sample"}), (
            200, {"ok": True, "counts": {"tools": 2, "resources": 1}},
        ))
        self.registry.probe.assert_awaited_once_with("sample")
        for token in ("private", ""):
            self.assertEqual(self.request({**self.change, "token": token})[0], 200)
            self.registry.set.assert_called_with(
                "sample", self.row["revision"], enabled=True, mobile=True, proxy=True, token=token,
            )
        self.assertEqual(self.request({**self.change, "enabled": False, "mobile": False, "proxy": False})[0], 200)
        self.registry.set.assert_called_with(
            "sample", self.row["revision"], enabled=False, mobile=False, proxy=False, token="",
        )

    def test_strict_fields_and_stale_revision(self):
        self.unlock()
        invalid = [
            {"action": "list", "server": "sample"}, {"action": []},
            {"action": "probe", "server": "sample", "token": "private"},
            {**self.change, "command": "hidden"}, {**self.change, "url": "hidden"},
            {**self.change, "token": 1}, {**self.change, "enabled": 1},
            {**self.change, "mobile": "true"}, {**self.change, "proxy": 0},
            {**self.change, "enabled": False}, {**self.change, "revision": ""},
            {**self.change, "server": None},
        ]
        for body in invalid:
            self.assertEqual(self.request(body)[0], 400)
        self.factory.assert_not_called()
        self.assertEqual(self.request({**self.change, "revision": "0" * 16})[0], 409)
        self.assertEqual(self.request({**self.change, "server": "hidden"})[0], 404)
        self.registry.rows.return_value = [{**self.row, "transport": "stdio", "credential": False}]
        self.assertEqual(self.request(self.change)[0], 400)
        self.assertEqual(self.request({**self.change, "proxy": False, "token": "private"})[0], 400)
        self.registry.set.assert_not_called()

    def test_disabled_probe_and_sanitized_failures(self):
        self.unlock()
        probe = {"action": "probe", "server": "sample"}
        self.registry.rows.return_value = [{**self.row, "enabled": False}]
        self.assertEqual(self.request(probe)[0], 409)
        self.registry.probe.assert_not_awaited()
        self.registry.rows.return_value = [self.row]
        self.registry.probe.side_effect = RuntimeError("private")
        self.registry.set.side_effect = RuntimeError("hidden")
        self.assertEqual(self.request(probe)[0], 503)
        self.assertEqual(self.request(self.change)[0], 503)


if __name__ == "__main__":
    unittest.main()
