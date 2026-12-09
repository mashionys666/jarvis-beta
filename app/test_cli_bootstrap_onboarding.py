"""Exercise account onboarding with fake installers and login processes."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core import toolchain

with mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": ""}):
    from app import brain_config as brain
    from scripts import cockpit_cli_bootstrap as bootstrap, cockpit_server as cockpit
    from scripts import export_public_repo as exporter, privacy_scan


class CliBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.root), "JARVIS_ENV_FILE": "",
        }))
        self.enterContext(mock.patch.object(cockpit, "_OAUTH_FLOWS", {}))
        env = {"PATH": "base-path", "APPDATA": str(self.root / "appdata"),
               "PROGRAMW6432": str(self.root / "programs")}
        self.enterContext(mock.patch.object(cockpit, "resolve_working_proxy_env", return_value=env))
        self.enterContext(mock.patch.object(cockpit, "detect_local_proxy_url", return_value="http://127.0.0.1:7890"))
        self.thread = mock.Mock()
        self.enterContext(mock.patch.object(cockpit, "threading", SimpleNamespace(Thread=self.thread)))
        self.enterContext(mock.patch.object(toolchain, "_windows_registry_paths", return_value=[]))
        self.which = self.enterContext(mock.patch.object(bootstrap.shutil, "which", return_value=None))
        self.install = self.enterContext(mock.patch.object(bootstrap.subprocess, "run", return_value=SimpleNamespace(returncode=0)))
        self.install.side_effect = self.fake_install
        self.process = mock.Mock(returncode=0)
        self.process.communicate.return_value = (b"", None)
        self.login = self.enterContext(mock.patch.object(cockpit.subprocess, "Popen", return_value=self.process))
        self.browser = self.enterContext(mock.patch.object(bootstrap.webbrowser, "open", return_value=True))
        self.clear_breaker = self.enterContext(mock.patch.object(cockpit, "clear_agy_auth_breaker"))
        self.refresh = self.enterContext(mock.patch.object(cockpit, "get_model_tiers"))
        self.enterContext(mock.patch.object(cockpit, "_refresh_static_cockpit_html_safe"))

    def fake_install(self, args, **kwargs):
        if args[-1] == "@openai/codex":
            self.codex_shim.parent.mkdir(parents=True)
            self.codex_shim.write_text("", encoding="utf-8")
        return self.install.return_value

    @property
    def codex_shim(self):
        name = "codex.cmd" if os.name == "nt" else "codex"
        return self.root / "toolchain" / "npm" / "node_modules" / ".bin" / name

    def codex_install_args(self, npm):
        return [npm, "install", "--prefix", str(self.root / "toolchain" / "npm"),
                "--cache", str(self.root / "toolchain" / "npm-cache"),
                "--no-audit", "--no-fund", "@openai/codex"]

    def run_worker(self, name):
        self.thread.assert_called_once()
        kwargs = self.thread.call_args.kwargs
        self.assertEqual(kwargs["name"], name)
        self.assertIs(kwargs["daemon"], True)
        self.thread.return_value.start.assert_called_once_with()
        kwargs["target"](*kwargs["args"])

    def test_codex_launch_returns_immediately_and_chains_login(self):
        self.which.side_effect = lambda name, **_: "npm.cmd" if name == "npm.cmd" else None
        handler = SimpleNamespace(
            command="POST",
            path="/api/config/oauth/launch",
            server=SimpleNamespace(inbox_api=mock.Mock(**{"handle.return_value": False}), touch_activity=mock.Mock()),
            _read_json_body=mock.Mock(return_value={"target": "codex"}),
            _check_host_and_origin=mock.Mock(return_value=True),
            _require_unlocked=mock.Mock(return_value=True),
            _send_json=mock.Mock(),
        )
        calls = mock.Mock()
        calls.attach_mock(self.install, "install")
        calls.attach_mock(self.login, "login")

        with mock.patch.object(cockpit, "_find_codex_cmd", return_value=None):
            cockpit._CockpitRequestHandler.do_POST(handler)
            code, response = handler._send_json.call_args.args
            self.assertEqual(code, 200)
            self.assertEqual((response["ok"], response["target"], response["status"], response["installing"]),
                             (True, "codex", "running", True))
            self.assertTrue(response["message"])
            self.assertEqual(cockpit.launch_oauth_terminal("install_codex")["target"], "codex")
            self.assertEqual(calls.mock_calls, [])
            self.run_worker("CockpitCodexBootstrap")

        self.assertEqual([call[0] for call in calls.mock_calls], ["install", "login"])
        self.assertEqual(self.install.call_args.args[0], self.codex_install_args("npm.cmd"))
        install_options = self.install.call_args.kwargs
        self.assertEqual(install_options["timeout"], 240)
        self.assertEqual(install_options["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(install_options["env"]["HTTPS_PROXY"], "http://127.0.0.1:7890")
        self.assertEqual(self.login.call_args.args[0], [str(self.codex_shim), "login"])
        self.assertEqual(cockpit.get_oauth_flows_snapshot()["codex"]["status"], "done")
        self.browser.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Known Node paths are a Windows feature")
    def test_codex_reuses_node_from_the_extended_path(self):
        node_dir = str(self.root / "programs" / "nodejs")
        npm_dir = str(self.root / "appdata" / "npm")
        Path(node_dir).mkdir(parents=True)
        Path(npm_dir).mkdir(parents=True)

        def which(name, *, path=""):
            if name == "winget":
                return "winget.exe"
            if name == "npm.cmd" and {node_dir, npm_dir}.issubset(path.split(os.pathsep)):
                return str(Path(node_dir) / "npm.cmd")
            return None

        self.which.side_effect = which
        with mock.patch.object(cockpit, "_find_codex_cmd", return_value=None):
            self.assertTrue(cockpit.launch_oauth_terminal("install_codex")["installing"])
            self.run_worker("CockpitCodexBootstrap")

        self.install.assert_called_once()
        self.assertEqual(self.install.call_args.args[0], self.codex_install_args(str(Path(node_dir) / "npm.cmd")))
        self.assertEqual(self.login.call_args.args[0], [str(self.codex_shim), "login"])

    def test_codex_opens_official_node_page_when_npm_is_unavailable(self):
        self.which.side_effect = lambda name, **_: "winget.exe" if name == "winget" else None
        with (
            mock.patch.object(cockpit, "_find_codex_cmd", return_value=None),
            mock.patch.object(bootstrap, "_download_node_archive", side_effect=OSError()),
        ):
            self.assertTrue(cockpit.launch_oauth_terminal("codex")["installing"])
            self.run_worker("CockpitCodexBootstrap")

        self.browser.assert_called_once_with("https://nodejs.org/")
        self.install.assert_not_called()
        self.login.assert_not_called()
        flow = cockpit.get_oauth_flows_snapshot()["codex"]
        self.assertEqual(flow["status"], "error")
        self.assertIn("Node.js LTS", flow["message"])

    def test_agy_falls_back_to_official_download_then_chains_login(self):
        calls = mock.Mock()
        for name, call in (("install", self.install), ("browse", self.browser), ("clear", self.clear_breaker),
                           ("login", self.login), ("wait", self.process.wait), ("refresh", self.refresh)):
            calls.attach_mock(call, name)

        def poll_sleep(seconds):
            self.assertEqual(seconds, 3.0)
            message = cockpit.get_oauth_flows_snapshot()["agy"]["message"]
            self.assertIn("官方下载页", message)
            self.assertIn("Antigravity CLI", message)

        fake_clock = SimpleNamespace(monotonic=mock.Mock(return_value=0.0), sleep=mock.Mock(side_effect=poll_sleep))

        def reject_redirect(*handlers):
            opener = mock.Mock()
            opener.open.side_effect = lambda url, **_: handlers[-1].redirect_request(
                bootstrap.urllib.request.Request(url), None, 302, "redirect", {}, "https://example.invalid/install.ps1",
            )
            return opener

        with (
            mock.patch.object(cockpit, "_find_agy_exe", side_effect=[None, None, None, None, "agy.exe"]),
            mock.patch.object(bootstrap, "os", SimpleNamespace(name="nt", environ=os.environ)),
            mock.patch.object(bootstrap.urllib.request, "build_opener", side_effect=reject_redirect),
            mock.patch.object(bootstrap, "resolve_working_proxy_env", side_effect=dict),
            mock.patch.object(bootstrap, "time", fake_clock),
        ):
            reply = cockpit.launch_oauth_terminal("agy")
            self.assertEqual((reply["target"], reply["status"], reply["installing"]), ("agy", "running", True))
            self.run_worker("CockpitAgyBootstrap")

        self.install.assert_not_called()
        self.assertNotIn(mock.call("winget", path="base-path"), self.which.call_args_list)
        self.browser.assert_called_once_with("https://antigravity.google/download")
        self.assertEqual(fake_clock.sleep.call_args_list, [mock.call(3.0), mock.call(3.0)])
        self.assertEqual(self.login.call_args.args[0], ["agy.exe"])
        self.refresh.assert_called_once_with(force_refresh=True)
        self.assertEqual([call[0] for call in calls.mock_calls], [
            "browse", "clear", "login", "wait", "clear", "refresh",
        ])
        self.assertEqual(cockpit.get_oauth_flows_snapshot()["agy"]["status"], "done")

    def test_agy_official_cli_install_chains_without_browser_download(self):
        script = "# Antigravity CLI fixture\n"
        self.which.side_effect = lambda name, **_: "powershell.exe" if name == "powershell" else None

        def install(args, **options):
            self.assertEqual(args[:-1], [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
            ])
            installer = Path(args[-1])
            self.assertTrue(installer.parent.name.startswith("jarvis-agy-cli-"))
            self.assertEqual(installer.read_text(encoding="utf-8"), script)
            self.assertEqual(options["timeout"], 180)
            self.assertEqual(options["env"]["HTTPS_PROXY"], "http://127.0.0.1:7890")
            return self.install.return_value

        self.install.side_effect = install
        with (
            mock.patch.object(cockpit, "_find_agy_exe", side_effect=[None, None, "agy.exe"]),
            mock.patch.object(bootstrap, "os", SimpleNamespace(name="nt", environ=os.environ)),
            mock.patch.object(bootstrap, "resolve_working_proxy_env", side_effect=dict),
            mock.patch.object(bootstrap.urllib.request, "build_opener") as build,
        ):
            response = build.return_value.open.return_value.__enter__.return_value
            response.read.return_value = script.encode("utf-8")
            self.assertTrue(cockpit.launch_oauth_terminal("install_agy")["installing"])
            self.run_worker("CockpitAgyBootstrap")

        self.install.assert_called_once()
        build.return_value.open.assert_called_once_with("https://antigravity.google/cli/install.ps1", timeout=30)
        response.read.assert_called_once_with(262_145)
        self.assertFalse(any(call.args[0] == "winget" for call in self.which.call_args_list))
        self.assertNotIn("Google.Antigravity", self.install.call_args.args[0])
        self.browser.assert_not_called()
        self.assertEqual(self.login.call_args.args[0], ["agy.exe"])
        self.assertEqual(cockpit.get_oauth_flows_snapshot()["agy"]["status"], "done")


class CockpitOnboardingStateTests(unittest.TestCase):
    def test_cli_presence_never_connects_logged_out_accounts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = {"config_path": root / "brain.json", "env_path": root / "settings.env"}
        with (
            mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "1"}),
            mock.patch.object(Path, "home", return_value=root),
            mock.patch.object(brain, "MODEL_CACHE_FILE", root / "models.json"),
            mock.patch.object(brain, "inspect_agy_credential_metadata", return_value={}),
            mock.patch.object(brain, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(brain, "_find_agy_exe") as find_agy,
            mock.patch.object(brain, "_find_codex_cmd") as find_codex,
        ):
            for agy, codex in ((None, None), ("agy.exe", None), (None, ["codex.cmd"]), ("agy.exe", ["codex.cmd"])):
                with self.subTest(agy=agy, codex=codex):
                    find_agy.return_value = agy
                    find_codex.return_value = codex
                    state = brain.get_masked_cockpit_state(**paths)
                    self.assertEqual(state["cli_installed"], {"agy": bool(agy), "codex": bool(codex)})
                    self.assertEqual(brain.get_connected_provider_ids(**paths), set())
                    self.assertEqual(state["overview"]["connected_providers"], [])
                    self.assertEqual(state["routing_slots"], {})
                    self.assertTrue(all(target is None for slot in state["effective_slots"].values() for target in slot.values()))


class PublicOnboardingExportTests(unittest.TestCase):
    def test_full_public_export_passes_strict_scan(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(privacy_scan, "load_local_rules", return_value={}):
            report = exporter.export_public_repo(Path(tmp) / "public", strict_scan=True)

        scan = report["privacy_scan"]
        findings = [(f["file"], f["line"], f["rule"]) for f in scan["blocking_findings"]]
        self.assertEqual(findings, [])
        self.assertTrue(report["ok"])
        self.assertGreater(scan["files_scanned"], 0)
