"""Packaging guardrails. No user data, global Python installs or network required."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from core import bootstrap, toolchain
from scripts import build_windows_app as build, windows_runtime as runtime


class WindowsBuildTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_rejects_private_paths_and_keys_even_in_binaries(self):
        for item in ("engine/INSTANCE/data", "engine/app/.EnV", "engine/.env.old", "runtime/me.Pfx",
                     "engine/memory/rules.md", "engine/scripts/VAULT/a", "engine/secret.dpapi",
                     "engine/app/.brain_config.json", "engine/docs/profile.md", "engine/.env.example"):
            with self.subTest(item=item), self.assertRaises(ValueError):
                build.check_file(item, b"")
        for fmt in ("OPENSSH ", "EC ", "", "ENCRYPTED "):
            key = "-----BEGIN " + fmt + "PRIVATE " + "KEY-----\n" + "A" * 40
            for encoding in ("utf-8", "utf-16-le"):
                with self.subTest(fmt=fmt, encoding=encoding), self.assertRaises(ValueError):
                    build.check_file("engine/app/example.ico", b"\x00" + key.encode(encoding))
        build.check_file("engine/templates/.env.example", b"")
        build.check_file("engine/templates/en/profile.md", b"template")

    def test_inventory_hashes_real_contents_and_refuses_data_and_extra_files(self):
        payload = self.root / "payload"
        app = payload / "engine/app"
        app.mkdir(parents=True)
        (app / "sample.py").write_bytes(b"pass")
        self.assertEqual(build.inventory(payload), {
            "sha256": {"engine/app/sample.py": hashlib.sha256(b"pass").hexdigest()}, "count": 1, "bytes": 4,
        })
        (app / "memory").mkdir()
        with self.assertRaises(ValueError):
            build.inventory(payload)
        (app / "memory").rmdir()
        (payload / "unknown").touch()
        with self.assertRaises(ValueError):
            build.inventory(payload)

    def test_staging_fails_closed_when_strict_gate_is_missing_or_rejects(self):
        for scan in ({}, {"strict": False, "blocking_findings": []},
                     {"strict": True, "profile": "internal", "blocking_findings": []},
                     {"strict": True, "blocking_findings": [{"file": "example", "line": 1, "rule": "probe"}]}):
            with patch.object(build, "export_public_repo", return_value={"ok": True, "privacy_scan": scan}) as export:
                with self.assertRaisesRegex(ValueError, "Public export failed"):
                    build._stage_engine(self.root)
                export.assert_called_once_with(self.root, strict_scan=True)

    def test_offline_refuses_missing_corrupt_or_unpinned_input_without_network(self):
        with patch.object(runtime.urllib.request, "urlopen") as fetch, patch.object(runtime.proc, "run") as pip:
            with self.assertRaises(ValueError):
                runtime.fetch_inputs(self.root, offline=True)
            (self.root / runtime.EMBED).write_bytes(b"substituted")
            with self.assertRaises(ValueError):
                runtime.fetch_inputs(self.root, offline=True)
            with patch.object(runtime, "SOURCES", {}):
                (self.root / "unknown.whl").touch()
                with self.assertRaises(ValueError):
                    runtime.fetch_inputs(self.root, offline=True)
            fetch.assert_not_called()
            pip.assert_not_called()

    def test_installed_bootstrap_avoids_git_and_keeps_data_separate(self):
        data = self.root / "Local/JarvisOS"
        engine = self.root / "Programs/Jarvis/engine"
        engine.mkdir(parents=True)
        with (patch.dict(os.environ, {"JARVIS_INSTALLED": "1"}),
              patch.object(bootstrap, "ROOT_DIR", engine),
              patch("core.self_evolve.ensure_local_git_baseline") as git):
            bootstrap.ensure_instance_initialized(data)
            self.assertTrue((data / ".initialized").exists())
            self.assertEqual(list(engine.iterdir()), [])
            git.assert_not_called()

    def test_runtime_lock_matches_reviewed_public_requirements(self):
        requirements = (build.ROOT_DIR / "requirements.txt").read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(requirements.encode()).hexdigest(), build.REQUIREMENTS_SHA256)
        pins = runtime.LOCK.read_text(encoding="utf-8").splitlines()
        for line in pins:
            if not line.startswith("#"):
                self.assertRegex(line, r"^[\w.-]+==[\d.]+ --hash=sha256:[a-f0-9]{64}$")
        self.assertTrue(any(line.startswith("pip==") for line in pins))

    def test_installed_overview_caches_module_metadata_outside_engine(self):
        from core import arch_graph

        engine = self.root / "Programs/Jarvis/engine"
        data = self.root / "JarvisOS"
        (engine / "core").mkdir(parents=True)
        (engine / "core/example.py").write_text('"""Installed module."""\n', encoding="utf-8")
        with (patch.dict(os.environ, JARVIS_INSTALLED="1", JARVIS_DATA_DIR=str(data)),
              patch.object(arch_graph, "ROOT_DIR", engine),
              patch.object(arch_graph, "_MODULE_CACHE", None)):
            metadata = arch_graph._discover_modules()
            self.assertEqual(metadata["core/example.py"]["doc"], "Installed module.")
            self.assertFalse((engine / "build").exists())
            self.assertTrue((data / "build/.arch_modules_cache.json").is_file())
            arch_graph._MODULE_CACHE = None
            with patch.object(arch_graph.ast, "parse", side_effect=AssertionError("cache not reused")):
                self.assertEqual(arch_graph._discover_modules(), metadata)

    @unittest.skipUnless(os.name == "nt", "Windows PATH probes")
    def test_overview_reuses_presence_only_and_respects_profile_changes(self):
        probe = Mock(side_effect=[True, False, True, False])
        with patch.dict(os.environ, JARVIS_DATA_DIR=str(self.root)), patch.object(toolchain, "_PRESENCE", {}):
            with toolchain.rendering_overview():
                self.assertTrue(toolchain.cli_present(probe))
                self.assertTrue(toolchain.cli_present(probe))
                os.environ["JARVIS_DATA_DIR"] = str(self.root / "other")
                self.assertFalse(toolchain.cli_present(probe))
                with patch.object(toolchain.time, "monotonic", return_value=float("inf")):
                    self.assertTrue(toolchain.cli_present(probe))
            self.assertFalse(toolchain.cli_present(probe))
            self.assertEqual(probe.call_count, 4)
