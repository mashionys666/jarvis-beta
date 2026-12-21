"""Exercise the PC tool, network probe and remote wake without starting a program."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import tools
from core import proxy_status, skill_nodes
from scripts import pc_ctl as pc, wake_sentinel


def fixture_url(endpoint, scheme="https"):
    return f"{scheme}://demo:placeholder@{endpoint}"


class LocalProxyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.exe = self.root / "client.exe"
        self.exe.touch()
        self.system = self.enterContext(mock.patch.object(proxy_status, "wininet_proxy", return_value=""))
        self.url = self.enterContext(mock.patch.object(proxy_status, "get_proxy_url", return_value=""))
        self.client = self.enterContext(mock.patch.object(pc, "get_proxy_client_exe", return_value=self.exe))
        self.processes = self.enterContext(mock.patch.object(pc.psutil, "process_iter", return_value=[]))
        self.check = self.enterContext(mock.patch.object(pc, "_is_port_open", return_value=False))
        self.start = self.enterContext(mock.patch.object(pc.jarvis_proc, "popen"))
        self.stop = self.enterContext(mock.patch.object(pc, "_run_hidden"))
        self.http = self.enterContext(mock.patch.object(pc.http.client, "HTTPConnection"))

    def test_stale_client_and_stale_url_do_not_hide_system_listener(self):
        self.client.return_value = self.root / "removed.exe"
        self.url.return_value = "http://127.0.0.1:10233"
        self.system.return_value = "http=127.0.0.1:24651;https=127.0.0.1:24651"
        self.check.side_effect = lambda host, port: port == 24651
        status = pc.proxy_control("status")
        self.assertEqual(status["state"], "local_listener_detected")
        self.assertEqual(status["local_listening_ports"], [24651])
        self.assertTrue(status["windows_proxy_enabled"])
        self.assertFalse(status["client_path_valid"])
        self.assertFalse(status["external_connectivity_tested"])
        self.assertEqual(self.check.call_count, 2)
        self.assertFalse(pc.app_open("proxy")["ok"])
        self.assertFalse(pc.app_close(pc.LEGACY_PROXY_NAME)["ok"])
        self.start.assert_not_called()
        self.stop.assert_not_called()

    def test_no_external_probes_or_credential_disclosure(self):
        self.url.return_value = fixture_url("example.test:12345")
        self.system.return_value = "http=example.test:81;https=[::1]:99999"
        status = pc.proxy_control("status")
        self.assertEqual(status["state"], "configured_endpoint_unverified")
        self.assertNotIn("placeholder", json.dumps(status))
        self.assertNotIn("example.test", json.dumps(status))
        self.check.assert_not_called()

    def test_no_fixed_port_or_process_guess(self):
        self.processes.return_value = [mock.Mock(info={"name": self.exe.name}, exe=lambda: str(self.exe))]
        self.check.return_value = True
        status = pc.proxy_control("status")
        self.check.assert_not_called()
        self.assertTrue(status[pc._PROXY_CLIENT_RUNNING_KEY])
        self.assertEqual(status["state"], "unknown")
        self.assertFalse(pc.proxy_control("on")["ok"])
        self.start.assert_not_called()

    def test_probe_requires_a_configured_listener_not_just_a_saved_path(self):
        with (mock.patch.object(skill_nodes, "get_proxy_client_exe", return_value=self.exe),
              mock.patch.object(skill_nodes, "_tcp", return_value=True) as tcp):
            self.assertFalse(skill_nodes._probe_net("zh-CN")[0])
            tcp.assert_not_called()
            self.system.return_value = "[::1]:39511"
            self.assertTrue(skill_nodes._probe_net("en")[0])
            tcp.assert_called_once_with("::1", 39511, 0.25)

    def test_windows_approved_launch_paths(self):
        self.system.return_value = "127.0.0.1:32669"
        self.check.side_effect = lambda host, port: self.start.called
        app = {"kind": "app", "path": str(self.exe)}
        with (mock.patch.object(pc, "_build_app_whitelist", return_value={"chrome": app}),
              mock.patch.dict(os.environ, {"JARVIS_PROXY_API_SECRET": "placeholder",
                                           "HTTPS_PROXY": fixture_url("proxy.example:80")})):
            self.assertTrue(pc.proxy_control("on")["ok"])
            self.assertTrue(pc.app_open("chrome")["ok"])
        self.assertEqual(self.start.call_count, 2)
        for call in self.start.call_args_list:
            self.assertEqual(call.args[0], [str(self.exe)])
            self.assertNotIn("JARVIS_PROXY_API_SECRET", call.kwargs["env"])
            self.assertNotIn("HTTPS_PROXY", call.kwargs["env"])

    def test_tool_receives_only_local_endpoint_when_needed(self):
        overrides = {"JARVIS_PROXY_CLIENT_EXE": str(self.exe), "JARVIS_PROXY_API_SECRET": "placeholder",
                     "JARVIS_PROXY_URL": fixture_url("127.0.0.1:32547/path", "http")}
        with (mock.patch.dict(os.environ, overrides), mock.patch.object(tools, "_api_tool_names", return_value={"pc_control"}),
              mock.patch.object(tools, "record_tool_call"), mock.patch.object(tools, "find_python_cli", return_value="py"),
              mock.patch.object(tools.jarvis_proc, "run", return_value=SimpleNamespace(returncode=0, stdout="{}", stderr="")) as run):
            for action in ("status", "top-procs"):
                tools.execute_structured_tool("pc_control", {"action": action}, data_dir=self.root)
                env = run.call_args.kwargs["env"]
                self.assertNotIn("JARVIS_PROXY_API_SECRET", env)
                self.assertNotIn("placeholder", env.get("JARVIS_PROXY_URL", ""))
                if action == "status":
                    self.assertEqual(env.get("JARVIS_PROXY_URL"), "127.0.0.1:32547")
                    self.assertEqual(env.get("JARVIS_PROXY_CLIENT_EXE"), str(self.exe))
                else:
                    self.assertNotIn("JARVIS_PROXY_URL", env)
                    self.assertNotIn("JARVIS_PROXY_CLIENT_EXE", env)

    def test_same_name_at_another_path_cannot_be_closed(self):
        other = self.root / "different" / self.exe.name
        self.processes.return_value = [mock.Mock(info={"name": self.exe.name}, exe=lambda: str(other))]
        self.assertFalse(pc.proxy_control("off")["ok"])
        self.stop.assert_not_called()

    def test_close_remaining_listener_does_not_report_success(self):
        process = mock.Mock(pid=612, info={"name": self.exe.name}, exe=lambda: str(self.exe))
        self.processes.side_effect = [[process], []]
        self.stop.return_value.returncode = 0
        self.system.return_value = "127.0.0.1:12312"
        self.check.return_value = True
        with mock.patch.object(pc.time, "sleep"):
            result = pc.proxy_control("off")
        self.stop.assert_called_once_with(["taskkill", "/PID", "612"], timeout=5.0)
        self.assertFalse(result["ok"])
        self.assertTrue(result["client_stopped"])

    def test_control_port_is_never_inferred_from_data_port(self):
        self.system.return_value = "127.0.0.1:32669"
        self.check.return_value = True
        with mock.patch.object(pc, "get_setting", return_value=""):
            self.assertFalse(pc.proxy_control("mode")["ok"])
        self.http.assert_not_called()

    def test_control_only_authenticates_verified_connected_peer(self):
        conn = self.http.return_value
        conn.sock.getpeername.return_value = ("127.0.0.1", 34157)
        conn.sock.getsockname.return_value = ("127.0.0.1", 45123)
        conn.getresponse.return_value.status = 204
        row = SimpleNamespace(pid=613, laddr=conn.sock.getpeername(), raddr=conn.sock.getsockname(),
                              status=pc.psutil.CONN_ESTABLISHED)
        with (mock.patch.object(pc, "get_setting", side_effect=["34157", "", "34157", "", "example"]),
              mock.patch.object(pc.psutil, "net_connections", return_value=[row]),
              mock.patch.object(pc.psutil, "Process") as process):
            process.return_value.exe.return_value = str(self.root / "untrusted.exe")
            self.assertFalse(pc.proxy_control("mode")["ok"])
            conn.request.assert_not_called()
            process.return_value.exe.return_value = str(self.exe)
            self.assertTrue(pc.proxy_control("mode")["ok"])
            conn.request.assert_called_once()
            self.assertEqual(conn.request.call_args.kwargs["headers"]["Authorization"], "Bearer example")

    def test_stale_proxy_path_does_not_prevent_hud_wake(self):
        for endpoint, step in [("127.0.0.1:38590", "listener_ready"), ("", "skipped_invalid_client")]:
            self.system.return_value = endpoint
            result = wake_sentinel.execute_wake_full(
                proxy_client_exe=self.root / "missing.exe", port_check_fn=lambda *args: True,
                popen_fn=self.start, proc_check_fn=self.check,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["steps"][pc.LEGACY_PROXY_NAME], step)
        self.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
