"""Console contract tests. No GUI, network, subscription or live user profile."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
from unittest import mock, TestCase
import zipfile

from app import cockpit_native as native, cockpit_window as window


class ConsoleTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.home / "engine/launchers/windows"
        self.folder.mkdir(parents=True)
        for name in ("cockpit-x64.zip", "cockpit-x64.sha256", "Cockpit.cs"):
            shutil.copyfile(native.ROOT / "launchers/windows" / name, self.folder / name)
        self.root = self.home / "engine"
        self.cache = self.home / "cache"
        self.enterContext(mock.patch.object(native, "ROOT", self.root))
        self.enterContext(mock.patch.object(native, "get_butler_runtime_dir", return_value=self.cache))
        self.enterContext(mock.patch.object(native, "get_data_dir", return_value=self.home / "data"))
        self.enterContext(mock.patch.object(window, "get_agent_display_name", return_value="Local"))
        self.start = self.enterContext(mock.patch.object(native, "_start", return_value=(0, 321)))

    def test_concurrent_stage_and_reopen_do_not_write_engine_or_replace_a_live_binary(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(lambda _: native.stage_host(self.root, self.cache), range(4)))
        # On Windows a concurrent mkdir can make realpath keep the extended
        # path prefix. Compare open-file identity, including the directory.
        self.assertTrue(all(p.samefile(paths[0]) and p.parent.samefile(paths[0].parent) for p in paths))
        path = paths[0]
        self.assertTrue(path.parents[2].samefile(self.cache))
        self.assertEqual(path.parent.name, native.validate_bundle(self.root))
        self.assertEqual({f.name for f in path.parent.iterdir()}, native.FILES)
        before = path.stat().st_mtime_ns
        with path.open("rb") as f:
            self.assertEqual(f.read(2), b"MZ")
            self.assertTrue(native.stage_host(self.root, self.cache).samefile(path))
            self.assertEqual(path.stat().st_mtime_ns, before)

    def test_changed_or_injected_cache_never_starts(self):
        exe = native.stage_host(self.root, self.cache / "cockpit")
        extra = exe.parent / "JarvisConsole.exe.config"
        extra.write_bytes(b"override")
        self.assertFalse(native.launch(123, "test", 800, 640)["ok"])
        extra.unlink()
        with exe.open("r+b") as f:
            f.write(b"xx")
        self.assertFalse(native.launch(123, "test", 800, 640)["ok"])
        self.start.assert_not_called()

    def test_mismatched_source_or_archive_refused(self):
        for name in ("cockpit-x64.zip", "Cockpit.cs"):
            item = self.folder / name
            old = item.read_bytes()
            item.write_bytes(old + b" ")
            with self.assertRaises(ValueError):
                native.validate_bundle(self.root)
            item.write_bytes(old)

    def test_nonstandard_payload_is_refused_even_with_updated_manifest(self):
        item = self.folder / "cockpit-x64.zip"
        with zipfile.ZipFile(item, "a") as bundle:
            bundle.writestr("../extra", b"x")
        record = self.folder / "cockpit-x64.sha256"
        record.write_text(hashlib.sha256(item.read_bytes()).hexdigest() + "\n" +
                          record.read_text(encoding="ascii").split()[1], encoding="ascii")
        with self.assertRaises(ValueError):
            native.stage_host(self.root, self.cache)
        self.assertFalse(self.cache.exists())

    def test_instance_and_port_bound_activation_and_fresh_receipt(self):
        native.launch(222, "Test", 800, 600)
        first = self.start.call_args.args[1]
        self.start.return_value = (10, 999)
        result = native.launch(222, "Custom", 1000, 660, connect=True)
        second = self.start.call_args.args[1]
        self.assertTrue(result["reused"])
        self.assertIsNone(result["pid"])
        self.assertEqual(second[2], "connect")
        self.assertEqual(first[1], second[1])
        self.assertEqual(first[4], second[4])
        self.assertNotEqual(first[3], second[3])
        native.launch(223, "Test", 800, 600)
        self.assertNotEqual(first[1], self.start.call_args.args[1][1])
        with mock.patch.object(native, "get_data_dir", return_value=self.home / "different"):
            native.launch(222, "Test", 800, 600)
        self.assertNotEqual(first[1], self.start.call_args.args[1][1])

    def test_native_unavailable_never_falls_through_to_browser(self):
        with mock.patch.object(window.sys, "platform", "win32"), \
                mock.patch.object(window, "find_chromium_browser") as browser:
            for code in (20, 21, 22, 23):
                self.start.return_value = (code, 123)
                result = window.open_cockpit(ensure_server=False)
                self.assertFalse(result["ok"])
                self.assertTrue(result["repairable"])
                self.assertEqual(result["code"], code)
            browser.assert_not_called()

    def test_explicit_repair_is_one_shot(self):
        with mock.patch.object(window.sys, "platform", "win32"), \
                mock.patch.object(window, "ensure_cockpit_server", return_value=True), \
                mock.patch.object(window.sys, "stderr", None), \
                mock.patch.object(window, "request_browser_repair", side_effect=lambda r: not r["ok"]), \
                mock.patch.object(window, "get_app_profile_dir", return_value=self.home), \
                mock.patch.object(window, "find_chromium_browser", return_value="browser"), \
                mock.patch.object(window.jarvis_proc, "popen") as browser:
            self.start.side_effect = [(20, 1), (0, 2)]
            self.assertEqual(window.open_from_launcher()["mode"], "app_window")
            self.assertEqual(window.open_from_launcher()["mode"], "webview2")
            browser.assert_called_once()

    def test_close_during_startup_does_not_prompt_for_repair(self):
        self.start.return_value = (11, 321)
        result = native.launch(221, "Test", 800, 600)
        self.assertTrue(result["cancelled"])
        self.assertFalse(window.request_browser_repair(result))

    def test_untrusted_url_never_opens(self):
        with mock.patch.object(window, "ensure_cockpit_server") as serve:
            for url in ("http://127.0.0.1:22@other", "http://127.0.0.1:8888/x", "https://other/",
                        "http://localhost:444", "http://127.0.0.1:8765/?next=evil"):
                self.assertFalse(window.open_cockpit(url=url)["ok"])
            self.start.assert_not_called()
            serve.assert_not_called()

    def test_scrubs_debug_overrides_and_business_secrets(self):
        with mock.patch.dict(os.environ, {"WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": "fake",
                                         "JARVIS_ENV_FILE": "fake", "API_KEY": "fake",
                                         "COMPLUS_Override": "fake", "COR_ENABLE_PROFILING": "fake"}):
            self.assertNotIn("fake", native._environment().values())
