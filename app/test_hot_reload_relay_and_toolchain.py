"""Regression tests for live settings, peer relay setup, and Windows CLI bootstrapping."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import ntpath
import os
import ssl
import tempfile
import unittest
import urllib.error
import zipfile
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from core import peer_relay
from app import brain_config, peer_bridge, router, runners, semantic_router
from core import settings, skill_nodes, toolchain
from core.peer_settings import normalize_relay_url
from scripts import cockpit_cli_bootstrap as bootstrap
from scripts.cloud_peer_wecom import TenantWeCom


class LiveSettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.instance = self.root / "instance"
        self.instance.mkdir()
        self.engine_env = self.root / ".env"
        self.data_env = self.instance / ".env"
        flags = {
            "JARVIS_TEST_MODE": "1",
            "JARVIS_DATA_DIR": str(self.instance),
            "JARVIS_TEST_INITIAL_OVERRIDE": "launch-value",
            "JARVIS_TEST_INITIAL_BLANK": "",
        }
        self.enterContext(mock.patch.dict(os.environ, flags, clear=True))
        self.enterContext(mock.patch.object(settings, "ROOT_DIR", self.root))
        self.enterContext(mock.patch.object(settings, "_INITIAL_EXTERNAL_ENV", {"JARVIS_TEST_INITIAL_OVERRIDE"}))
        for name in ("_DOTENV_MTIMES", "_DOTENV_VALUES", "_DOTENV_MANAGED_KEYS"):
            self.enterContext(mock.patch.object(settings, name, {}))

    def write_env(self, path, text):
        stamp = path.stat().st_mtime_ns + 2_000_000_000 if path.exists() else None
        path.write_text(text, encoding="utf-8")
        if stamp is not None:
            os.utime(path, ns=(stamp, stamp))

    def test_reloads_both_sources_and_removes_deleted_keys(self):
        self.write_env(self.engine_env, "JARVIS_TEST_SHARED=engine\nJARVIS_TEST_INITIAL_OVERRIDE=engine-override\n")
        self.write_env(
            self.data_env,
            "JARVIS_TEST_SHARED=instance\nJARVIS_TEST_INITIAL_BLANK=filled\nJARVIS_TEST_CONFIG_BLANK=\n",
        )
        self.assertEqual(settings.load_dotenv()["JARVIS_TEST_CONFIG_BLANK"], "")
        self.assertEqual(os.environ["JARVIS_TEST_CONFIG_BLANK"], "")
        self.assertEqual(settings.get_setting("JARVIS_TEST_SHARED"), "instance")
        self.assertEqual(os.environ["JARVIS_TEST_INITIAL_BLANK"], "filled")
        self.assertEqual(settings.get_setting("JARVIS_TEST_INITIAL_OVERRIDE"), "launch-value")
        self.assertFalse(settings.reload_settings_if_changed())
        child_env = settings.environment_for_jarvis_child()
        self.assertEqual(child_env["JARVIS_TEST_INITIAL_OVERRIDE"], "launch-value")
        self.assertNotIn("JARVIS_TEST_SHARED", child_env)
        self.assertNotIn("JARVIS_TEST_INITIAL_BLANK", child_env)

        self.write_env(self.data_env, "JARVIS_TEST_SHARED=changed\n")
        self.assertTrue(settings.reload_settings_if_changed())
        self.assertEqual(os.environ["JARVIS_TEST_SHARED"], "changed")
        self.assertNotIn("JARVIS_TEST_INITIAL_BLANK", os.environ)

        self.data_env.unlink()
        self.assertEqual(settings.get_setting("JARVIS_TEST_SHARED"), "engine")
        self.engine_env.unlink()
        self.assertEqual(settings.get_setting("JARVIS_TEST_SHARED"), "")
        self.assertNotIn("JARVIS_TEST_SHARED", os.environ)

    def test_same_timestamp_atomic_edit_is_visible(self):
        self.write_env(self.data_env, "JARVIS_TEST_SETTING=first\n")
        self.assertEqual(settings.get_setting("JARVIS_TEST_SETTING"), "first")
        stamp = self.data_env.stat().st_mtime_ns
        replacement = self.instance / "replacement.env"
        self.write_env(replacement, "JARVIS_TEST_SETTING=fresh\n")
        os.utime(replacement, ns=(stamp, stamp))
        replacement.replace(self.data_env)
        self.assertEqual(settings.get_setting("JARVIS_TEST_SETTING"), "fresh")

    def test_explicit_file_is_isolated_and_cockpit_writes_keep_launch_override(self):
        self.write_env(self.data_env, "JARVIS_TEST_SETTING=desktop\n")
        self.assertEqual(settings.get_setting("JARVIS_TEST_SETTING"), "desktop")
        separate = self.root / "other.env"
        self.write_env(separate, "JARVIS_TEST_SETTING=other\nJARVIS_TEST_OTHER_ONLY=fixture\n")
        self.assertEqual(settings.get_setting("JARVIS_TEST_SETTING", env_file=separate), "other")
        self.assertNotIn("JARVIS_TEST_OTHER_ONLY", os.environ)
        self.assertEqual(os.environ["JARVIS_TEST_SETTING"], "desktop")

        brain_config.update_dotenv_vars(
            {"JARVIS_TEST_INITIAL_OVERRIDE": "edited-file", "JARVIS_TEST_SETTING": "saved"},
            env_path=self.data_env,
        )
        self.assertEqual(os.environ["JARVIS_TEST_INITIAL_OVERRIDE"], "launch-value")
        self.assertEqual(os.environ["JARVIS_TEST_SETTING"], "saved")
        brain_config.update_dotenv_vars({"JARVIS_TEST_SETTING": ""}, env_path=self.data_env)
        self.assertEqual(os.environ["JARVIS_TEST_SETTING"], "")

    def test_existing_provider_consumers_observe_edits(self):
        entry = "DOMESTIC_API_KEY=first-fixture\nDOMESTIC_MODEL=first-model\nDOMESTIC_BASE_URL=https://first.example.com/v1\n"
        self.write_env(self.data_env, entry)
        self.assertEqual(router._has_domestic_key(), (True, "first-model"))
        self.assertTrue(skill_nodes._brain_configured())

        self.write_env(self.data_env, entry.replace("first", "second"))
        provider = next(semantic_router._candidate_providers())
        self.assertEqual((provider["api_key"], provider["model"]), ("second-fixture", "second-model"))

        runner = runners.DomesticOpenAIRunner()
        route = router.RouteDecision("domestic", None, "medium", "DeepSeek", "")
        with (
            mock.patch("app.backends.build_cold_start_prompt", return_value=("system", "prompt")),
            mock.patch("app.backends._runtime_identity_note", return_value=""),
            mock.patch.object(runner, "_call_sync", return_value="fixture reply") as inference,
        ):
            asyncio.run(runner.ask("ping", route, [], []))
        self.assertEqual(
            inference.call_args.args[:3],
            ("https://second.example.com/v1/chat/completions", "second-fixture", "second-model"),
        )

        self.write_env(self.data_env, "DOMESTIC_MODEL=second-model\n")
        self.assertEqual(router._has_domestic_key(), (False, "second-model"))
        with (
            mock.patch.object(skill_nodes, "_enabled_custom_providers", return_value=[]),
            mock.patch.object(skill_nodes, "_cli_flags", return_value={"agy": False, "codex": False}),
        ):
            self.assertFalse(skill_nodes._brain_configured())


class PeerRelaySetupTests(unittest.TestCase):
    def test_normalizes_common_origins_and_rejects_callback_parts(self):
        examples = {
            " LocalHost:18443/// ": "http://localhost:18443",
            "127.0.0.2": "http://127.0.0.2",
            "::1": "http://[::1]",
            "[::1]:8080": "http://[::1]:8080",
            "192.0.2.4:8080": "http://192.0.2.4:8080",
            "relay.example.com:18443": "http://relay.example.com:18443",
            "relay.example.com": "https://relay.example.com",
            "https://relay.example.com:18443/": "https://relay.example.com:18443",
        }
        for raw, expected in examples.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_relay_url(raw), expected)
        for suffix in ("/wecom", "?", "?slot=alpha", "#", "#callback"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, r"http://<服务器IP>:18443"):
                normalize_relay_url("https://relay.example.com" + suffix)

    def test_relay_transport_reports_tls_connection_and_clock(self):
        url = "https://relay.example.com:18443"
        route = "/api/diplomat/inbox"
        with mock.patch("core.peer_relay.sign_peer_http_request", return_value={}):
            client = peer_bridge.PeerRelayClient(url)
            for exc, hint in (
                (ssl.SSLError("handshake"), r"未开启 HTTPS"),
                (urllib.error.URLError(ssl.SSLError("handshake")), r"未开启 HTTPS"),
                (urllib.error.URLError(ConnectionRefusedError()), r":18443"),
                (urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"{}")), r"relay_url.*2 分钟"),
            ):
                with self.subTest(exc=type(exc)), mock.patch.object(peer_relay._DIRECT, "open", side_effect=exc):
                    with self.assertRaisesRegex(peer_bridge.PeerRelayError, hint):
                        client.post(route, {})
            with mock.patch.object(peer_relay._DIRECT, "open", side_effect=TimeoutError()) as opened:
                self.assertEqual(client.poll(), {})
                self.assertEqual(opened.call_args.kwargs["timeout"], 26)

    def test_settings_notification_interrupts_retry_wait(self):
        with mock.patch("app.peer_owner_tasks.OwnerTasks"):
            bridge = peer_bridge.PeerBridge(None, data_dir=Path(self.enterContext(tempfile.TemporaryDirectory())))
        client = mock.Mock()
        client.poll.return_value = {}
        bridge.process_poll = mock.Mock(side_effect=lambda *args, **kwargs: bridge.stop())

        def wake(_delay):
            bridge.notify_settings_changed()
            return bridge._wake.is_set()

        with (
            mock.patch("app.peer_bridge.get_relay_settings", side_effect=[("", False), ("http://localhost:18443", True)]),
            mock.patch("app.peer_bridge.PeerRelayClient", return_value=client),
            mock.patch.object(bridge._wake, "wait", side_effect=wake) as wait,
        ):
            bridge._run()
        wait.assert_called_once_with(2)
        client.poll.assert_called_once_with(True)
        bridge.process_poll.assert_called_once_with(client, {}, tenant_bridge=True)
        self.assertTrue(bridge._wake.is_set())

    def test_wecom_failure_log_contains_only_slot_and_error_code(self):
        tenant = {"slot": "alpha", "wecom_agent_id": 7, "owner_userid": "fixture-owner"}
        with (
            mock.patch.object(TenantWeCom, "_token", return_value="fixture-token"),
            mock.patch("scripts.cloud_peer_wecom._http_json", return_value={"errcode": 630003, "errmsg": "fixture-detail"}),
            self.assertLogs("scripts.cloud_peer_wecom", "WARNING") as captured,
        ):
            self.assertFalse(TenantWeCom().push(tenant, "fixture-body"))
        self.assertEqual(captured.records[0].args, ("alpha", 630003))
        for private_value in ("fixture-owner", "fixture-token", "fixture-detail", "fixture-body"):
            self.assertNotIn(private_value, captured.output[0])


@unittest.skipUnless(os.name == "nt", "Windows toolchain discovery and installation")
class WindowsToolchainTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ))

    def test_combines_live_registry_and_known_node_paths_once(self):
        import winreg

        local = self.root / "local"
        programs = self.root / "programs"
        nvm = self.root / "nvm-link"
        npm = self.root / "appdata" / "npm"
        program_node = programs / "nodejs"
        local_node = local / "Programs" / "nodejs"
        managed = self.root / "toolchain" / "node"
        for directory in (nvm, npm, program_node, local_node, managed, toolchain.managed_npm_bin_dir(self.root)):
            directory.mkdir(parents=True)
        env = {
            "Path": f"{program_node}{os.pathsep}{str(local_node).upper()}",
            "PROGRAMFILES": str(programs),
            "LOCALAPPDATA": str(local),
            "APPDATA": str(npm.parent),
            "NVM_SYMLINK": str(nvm),
        }

        def registry_value(hive, name):
            self.assertEqual(name, "Path")
            if hive == winreg.HKEY_LOCAL_MACHINE:
                return r"%ProgramFiles%\nodejs;C:\RegistrySystem", winreg.REG_EXPAND_SZ
            return r"%LOCALAPPDATA%\Programs\nodejs;C:\RegistryUser", winreg.REG_EXPAND_SZ

        with (
            mock.patch.object(winreg, "OpenKey", side_effect=lambda hive, name: nullcontext(hive)),
            mock.patch.object(winreg, "QueryValueEx", side_effect=registry_value),
        ):
            refreshed = toolchain.refresh_windows_path_env(env, self.root)
        values = [ntpath.normcase(ntpath.normpath(path)) for path in refreshed["PATH"].split(os.pathsep)]
        self.assertEqual(len(values), len(set(values)))
        self.assertEqual(refreshed["PATH"], os.environ["PATH"])
        self.assertNotIn("Path", refreshed)
        for directory in (managed, program_node, local_node, nvm, npm, r"C:\RegistrySystem", r"C:\RegistryUser"):
            self.assertIn(ntpath.normcase(str(directory)), values)

    def test_installs_verified_portable_node_then_retries_npm_registry(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(f"{bootstrap._NODE_FOLDER}/node.exe", b"fixture-node")
            archive.writestr(f"{bootstrap._NODE_FOLDER}/npm.cmd", b"fixture-npm")
        fixture = buffer.getvalue()
        registries = []

        def install(args, env, timeout):
            self.assertEqual(Path(args[0]).name, "npm.cmd")
            self.assertEqual(args[-1], "@openai/codex")
            registries.append(env["NPM_CONFIG_REGISTRY"])
            if len(registries) == 1:
                return 1
            prefix = Path(args[args.index("--prefix") + 1])
            script = prefix / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            script.parent.mkdir(parents=True)
            script.write_text("// fixture\n", encoding="utf-8")
            return 0

        with (
            mock.patch.dict(os.environ, {"PROCESSOR_ARCHITEW6432": "AMD64"}),
            mock.patch.object(bootstrap, "_NODE_SHA256", hashlib.sha256(fixture).hexdigest()),
            mock.patch.object(bootstrap.urllib.request, "urlopen", side_effect=[io.BytesIO(b"bad hash"), io.BytesIO(fixture)]) as download,
            mock.patch.object(toolchain, "_windows_registry_paths", return_value=[]),
            mock.patch.object(toolchain.shutil, "which", return_value=None),
            mock.patch.object(bootstrap, "_run_installer", side_effect=install),
            mock.patch.object(bootstrap, "_open_download_page") as browser,
        ):
            cmd = bootstrap.install_codex({}, lambda: None, mock.Mock(), data_dir=self.root)

        self.assertEqual([call.args[0] for call in download.call_args_list], [url for _, url in bootstrap._NODE_SOURCES])
        self.assertEqual(registries, list(bootstrap._NPM_REGISTRIES))
        self.assertEqual([Path(part).name for part in cmd], ["node.exe", "codex.js"])
        self.assertEqual(toolchain.find_node_exe(self.root), cmd[0])
        browser.assert_not_called()
        manifest = json.loads((self.root / "toolchain" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["tools"]["node"]["path"], "node/node.exe")
        self.assertTrue(manifest["tools"]["codex"]["path"].endswith("/codex.js"))

    def test_only_opens_download_page_after_both_archive_sources_fail(self):
        with (
            mock.patch.dict(os.environ, {"PROCESSOR_ARCHITEW6432": "AMD64"}),
            mock.patch.object(bootstrap.urllib.request, "urlopen", side_effect=OSError()) as download,
            mock.patch.object(toolchain, "_windows_registry_paths", return_value=[]),
            mock.patch.object(toolchain.shutil, "which", return_value=None),
            mock.patch.object(bootstrap, "_open_download_page", return_value=True) as browser,
        ):
            with self.assertRaisesRegex(bootstrap.CliBootstrapError, r"Node.js LTS.*下载或解压失败"):
                bootstrap.install_codex({}, lambda: None, mock.Mock(), data_dir=self.root)
        self.assertEqual(download.call_count, 2)
        browser.assert_called_once_with("https://nodejs.org/")
        self.assertFalse((self.root / "toolchain" / "node").exists())
