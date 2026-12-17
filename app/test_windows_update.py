"""Offline checks for installed updates and pre-bootstrap portable migration."""
from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import release_integrity as release
from core import updater, windows_install as install


def _put(path: Path, data: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file()}


class _WindowsTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.base / "JarvisOS"
        self.enterContext(patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.data), "JARVIS_ENV_FILE": str(self.data / ".env"),
            "JARVIS_AUTO_BOOTSTRAP": "1", "JARVIS_INSTALLED": "1",
        }))


class WindowsUpdateTests(_WindowsTest):
    def setUp(self):
        super().setUp()
        self.app = self.base / "Programs" / "Jarvis"
        self.engine = self.app / "engine"
        self.runtime = self.app / "runtime"
        _put(self.runtime / "pythonw.exe", b"bundled")
        _put(self.app / "Jarvis.exe", b"launcher")
        _put(self.engine / ".public-export-excludes", b"# Public export exclusions, one path per line.\n")
        _put(self.data / ".env", b"local")
        _put(self.data / "memory/profile.md", b"personal")
        self.files = {
            "app/main.py": b"updated", "core/updater.py": b"pass",
            "core/windows_install.py": b"pass", "launchers/windows_entry.py": b"pass",
            "jarvis_ctl.py": b"pass", "requirements.txt": b"example>=1\n",
        }
        for rel, data in self.files.items():
            _put(self.engine / rel, data)
        _put(self.engine / "app/main.py", b"initial")
        _put(self.engine / "core/retired.py", b"old engine")
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw().hex()
        self.verify = self.enterContext(patch.object(updater, "verify_release_manifest", side_effect=self._verify))

    def _verify(self, root):
        return release.verify_release_manifest(root, pubkey_hex=self.public)

    def archive(self, *, signed=True, tampered=False):
        raw = io.BytesIO()
        with tempfile.TemporaryDirectory(dir=self.base) as staging:
            source = Path(staging)
            for rel, data in self.files.items():
                _put(source / rel, data)
            if signed:
                release.sign_release_manifest(source, version="1.1.1-test",
                                              private_key_bytes=self.key.private_bytes_raw())
            if tampered:
                _put(source / "app/main.py", b"altered")
            with zipfile.ZipFile(raw, "w") as archive:
                for name, content in _snapshot(source).items():
                    archive.writestr("archive/" + name, content)
                for name in ("instance/memory/profile.md", ".env", "app/.brain_config.json",
                             "runtime/pythonw.exe", "Jarvis.exe", "build/.updating"):
                    archive.writestr("archive/" + name, b"ignored")
        return raw.getvalue()

    def apply(self, **kwargs):
        return updater.apply_update(self.engine, archive_bytes=self.archive(**kwargs),
                                    restart_hud=False, verify_sig=False)

    def test_first_update_requires_authentic_signature_even_when_disabled_by_caller(self):
        self.assertEqual(self._verify(self.engine)["status"], "unsigned_dev")
        before = _snapshot(self.app)
        for options in ({"signed": False}, {"tampered": True}):
            with self.subTest(**options):
                self.assertFalse(self.apply(**options)["ok"])
                self.assertEqual(_snapshot(self.app), before)
        # A launcher's environment also protects an installation missing its shell.
        with patch.object(install, "ROOT_DIR", self.engine):
            (self.app / "Jarvis.exe").rename(self.app / "shell.backup")
            self.assertFalse(self.apply(signed=False)["ok"])

    def test_offline_signed_refresh_only_changes_engine(self):
        os.environ.pop("JARVIS_INSTALLED")
        self.assertTrue(install.is_installed_engine(self.engine))
        _put(self.engine / ".git/index", b"local")
        _put(self.engine / "app/.brain_config.json", b"legacy")
        _put(self.engine / ".env", b"legacy")
        _put(self.engine / "instance/memory/profile.md", b"legacy")
        protected = _snapshot(self.data)
        runtime = _snapshot(self.runtime)
        self.files["requirements.txt"] = b"# unchanged dependencies\nexample>=1\n"
        for name in ("_git_for_update", "rescue_legacy_theme", "_rebuild_cockpit"):
            self.enterContext(patch.object(updater, name, side_effect=AssertionError(name)))
        result = self.apply()
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["update_scope"], result["runtime_update"]), ("engine", "setup"))
        self.assertEqual(self._verify(self.engine)["status"], "official_intact")
        self.assertEqual((self.engine / "app/main.py").read_bytes(), b"updated")
        self.assertFalse((self.engine / "core/retired.py").exists())
        self.assertEqual((Path(result["backup"]) / "core/retired.py").read_bytes(), b"old engine")
        self.assertEqual((self.app / "Jarvis.exe").read_bytes(), b"launcher")
        self.assertEqual(_snapshot(self.data), protected)
        self.assertEqual(_snapshot(self.runtime), runtime)
        self.assertFalse((self.engine / "runtime").exists())
        for rel in ("app/.brain_config.json", ".env", "instance/memory/profile.md"):
            self.assertEqual((self.engine / rel).read_bytes(), b"legacy")

        # The next update should preserve the official signature even after a local edit.
        changed = _put(self.engine / "app/main.py", b"custom")
        result = self.apply()
        self.assertTrue(result["ok"], result)
        self.assertEqual(changed.read_bytes(), b"updated")
        self.assertEqual((Path(result["backup"]) / "app/main.py").read_bytes(), b"custom")
        self.assertEqual(self._verify(self.engine)["status"], "official_intact")

    def test_update_check_skips_git_and_reports_runtime_channel(self):
        _put(self.engine / ".git/index")
        info = {"sha": "b" * 40, "commit": {"committer": {"date": ""}, "message": "update"}}
        with patch.object(updater, "_download", side_effect=[json.dumps(info).encode(), b"{}"]), \
                patch.object(updater.jarvis_proc, "run", side_effect=AssertionError):
            result = updater.check_for_updates(self.engine)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["runtime_update"], "setup")

    def test_reject_incompatible_signed_engine_and_wrong_install_target(self):
        before = _snapshot(self.app)
        protected = _snapshot(self.data)
        for path in (self.app, self.runtime, self.data, self.data / "memory"):
            result = updater.apply_update(path, archive_bytes=self.archive(), restart_hud=False)
            self.assertFalse(result["ok"])
        self.files["requirements.txt"] = b"example>=2"
        self.assertIn("安装器", self.apply()["error"])
        self.files["requirements.txt"] = b"example>=1"
        del self.files["launchers/windows_entry.py"]
        self.assertIn("安装器", self.apply()["error"])
        self.assertEqual(_snapshot(self.app), before)
        self.assertEqual(_snapshot(self.data), protected)

    def test_overlap_with_profile_aborts_before_writes(self):
        os.environ["JARVIS_DATA_DIR"] = str(self.engine / "app")
        self.assertFalse(self.apply()["ok"])
        self.assertFalse((self.engine / "build").exists())

    def test_final_inventory_failure_rolls_back(self):
        before = _snapshot(self.engine)

        def interrupted(root):
            if root == self.engine and (root / release.SIG_FILENAME).exists():
                return {"status": "local_modified"}
            return self._verify(root)

        self.verify.side_effect = interrupted
        self.assertFalse(self.apply()["ok"])
        current = {rel: data for rel, data in _snapshot(self.engine).items()
                   if not rel.startswith("build/backup_")}
        self.assertEqual(current, before)

    def test_portable_unsigned_development_update_remains_available(self):
        portable = self.base / "portable"
        _put(portable / "app/main.py", b"old")
        result = updater.apply_update(portable, archive_bytes=self.archive(signed=False), restart_hud=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual((portable / "app/main.py").read_bytes(), b"updated")


class PortableMigrationTests(_WindowsTest):
    def setUp(self):
        super().setUp()
        self.home = self.base / "home"
        self.source = self.home / "Downloads" / "jarvis-beta-main"
        _put(self.source / "jarvis_ctl.py", b"old controller")
        _put(self.source / ".public-export-excludes", b"# Public export exclusions, one path per line.\n")
        _put(self.source / ".env", b"FIRST=base\r\nEMPTY=base\r\nFALLBACK=base\r\n")
        _put(self.source / "instance/.onboarded")
        _put(self.source / "instance/memory/profile.md", b"personal")
        _put(self.source / "instance/memory/vault/test.md", b"nested")
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.confirm = self.enterContext(patch.object(install, "_confirm", return_value=True))
        self.picker = self.enterContext(patch.object(install, "_select_directory", return_value=str(self.source)))

    def test_discovery_owner_marker_and_dotenv_precedence(self):
        marker = _put(self.data / ".jarvis-data-root", b"JarvisOS v1\r\n")
        _put(self.source / "instance/.env", b"FIRST=local\nEMPTY=\n")
        old = _snapshot(self.source)
        self.assertTrue(install.maybe_migrate_portable())
        self.confirm.assert_called_once_with(self.source, self.data)
        self.assertEqual(_snapshot(self.source), old)
        self.assertEqual(marker.read_bytes(), b"JarvisOS v1\r\n")
        self.assertEqual((self.data / "memory/vault/test.md").read_bytes(), b"nested")
        self.assertTrue((self.data / ".onboarded").exists())
        self.assertFalse((self.data / "jarvis_ctl.py").exists())
        from core.settings import _parse_env_file
        self.assertEqual(_parse_env_file(self.data / ".env"),
                         {"FIRST": "local", "EMPTY": "base", "FALLBACK": "base"})
        with patch.object(install, "_find_portable_roots", side_effect=AssertionError):
            self.assertTrue(install.maybe_migrate_portable())

    def test_explicit_source_and_picker_require_consent_before_copy(self):
        self.confirm.return_value = None
        self.assertFalse(install.maybe_migrate_portable(str(self.source)))
        self.confirm.return_value = False
        self.assertTrue(install.maybe_migrate_portable())
        self.assertFalse(self.data.exists())
        self.picker.return_value = ""
        self.assertFalse(install.maybe_migrate_portable(""))
        self.assertFalse(self.data.exists())
        self.confirm.return_value = True
        self.picker.return_value = str(self.source)
        self.assertTrue(install.maybe_migrate_portable(""))
        self.assertEqual((self.data / ".env").read_bytes(), (self.source / ".env").read_bytes())

    def test_nested_zip_export_is_found_and_author_checkout_is_ignored(self):
        extracted = self.home / "Downloads" / "Jarvis-1.0.0" / "jarvis-beta-main"
        extracted.parent.mkdir()
        self.source.rename(extracted)
        _put(self.source / "jarvis_ctl.py")
        _put(self.source / ".public-export-excludes", b"# private\ninternal\n")
        _put(self.source / ".env", b"ignored")
        with self.assertRaises(ValueError):
            install.migrate_portable(self.source, self.data)
        self.assertTrue(install.maybe_migrate_portable())
        self.confirm.assert_called_once_with(extracted, self.data)
        self.assertEqual((self.data / ".env").read_bytes(), (extracted / ".env").read_bytes())

    def test_portable_browser_cache_does_not_prevent_migration_or_get_replaced(self):
        for name in ("CockpitAppWindow/Default/cache", "butler_runtime/skills/example", "identity_anchor.json"):
            _put(self.data / name, b"existing")
        before = _snapshot(self.data)
        _put(self.source / "instance/identity_anchor.json", b"other")
        with self.assertRaises(FileExistsError):
            install.migrate_portable(self.source, self.data)
        self.assertEqual(_snapshot(self.data), before)
        (self.source / "instance/identity_anchor.json").unlink()
        self.assertTrue(install.maybe_migrate_portable())
        self.confirm.assert_called_once_with(self.source, self.data)
        for rel, content in before.items():
            self.assertEqual((self.data / rel).read_bytes(), content)
        self.assertEqual((self.data / "memory/profile.md").read_bytes(), b"personal")

    def test_legacy_app_settings_are_imported_only_when_absent_in_instance(self):
        legacy = self.home / "Desktop" / "Jarvis"
        _put(legacy / "jarvis_ctl.py")
        _put(legacy / "app/.cockpit_auth.json", b"legacy auth")
        _put(legacy / "app/.brain_config.json", b"legacy model")
        _put(legacy / "app/main.py", b"old code")
        _put(legacy / "app/.model_catalog.json", b"cache")
        before = _snapshot(legacy)
        install.migrate_portable(legacy, self.data)
        self.assertEqual(_snapshot(self.data), {
            ".cockpit_auth.json": b"legacy auth", "brain_config.json": b"legacy model",
        })
        self.assertEqual(_snapshot(legacy), before)

        _put(legacy / "instance/.cockpit_auth.json", b"instance auth")
        _put(legacy / "instance/brain_config.json", b"instance model")
        another = self.base / "another"
        install.migrate_portable(legacy, another)
        self.assertEqual(_snapshot(another), {
            ".cockpit_auth.json": b"instance auth", "brain_config.json": b"instance model",
        })

    def test_multiple_sources_require_selection_and_clean_install_does_not_prompt(self):
        other = self.home / "Desktop" / "Jarvis"
        _put(other / "jarvis_ctl.py")
        _put(other / ".env", b"root-only")
        self.picker.return_value = str(other)
        self.assertTrue(install.maybe_migrate_portable())
        self.picker.assert_called_once()
        self.assertEqual(_snapshot(self.data), {".env": b"root-only"})
        self.confirm.reset_mock()
        with patch.object(Path, "home", return_value=self.base / "empty"):
            os.environ["JARVIS_DATA_DIR"] = str(self.base / "new")
            self.assertTrue(install.maybe_migrate_portable())
        self.confirm.assert_not_called()

    def test_preexisting_data_or_ambiguous_root_is_never_overwritten(self):
        _put(self.data / ".jarvis-data-root", b"foreign")
        with self.assertRaises(FileExistsError):
            install.maybe_migrate_portable(self.source)
        _put(self.data / ".env", b"existing")
        self.assertTrue(install.maybe_migrate_portable())
        with self.assertRaises(FileExistsError):
            install.migrate_portable(self.source, self.data)
        self.assertEqual((self.data / ".env").read_bytes(), b"existing")
        with self.assertRaises(ValueError):
            install.migrate_portable(self.source, self.source / "new")
        with self.assertRaises(ValueError):
            install.migrate_portable(self.source / "instance", self.base / "another")

    def test_hardlinks_and_reparse_points_abort_without_leaving_partial_profile(self):
        link = self.source / "instance/memory/alias"
        link.hardlink_to(_put(self.base / "external", b"outside"))
        with self.assertRaises(ValueError):
            install.migrate_portable(self.source, self.data)
        self.assertFalse(self.data.exists())
        link.unlink()
        original = Path.lstat

        def lstat(path):
            if path == self.source / "instance/memory/vault":
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)

        with patch.object(Path, "lstat", lstat), self.assertRaises(ValueError):
            install.migrate_portable(self.source, self.data)
        self.assertFalse(self.data.exists())
        self.assertFalse(list(self.base.glob(".jarvis-migration-*")))

    def test_publish_failure_reverts_without_touching_installer_marker(self):
        _put(self.data / ".jarvis-data-root", b"JarvisOS v1")
        before = _snapshot(self.source)
        rename = Path.rename
        published = []

        def fail_second(path, destination):
            if destination.parent == self.data:
                if published:
                    raise OSError("simulated lock")
                published.append(path)
            return rename(path, destination)

        with patch.object(Path, "rename", fail_second), self.assertRaises(OSError):
            install.migrate_portable(self.source, self.data)
        self.assertEqual(_snapshot(self.source), before)
        self.assertEqual(_snapshot(self.data), {".jarvis-data-root": b"JarvisOS v1"})
        self.assertFalse(list(self.base.glob(".jarvis-migration-*")))
