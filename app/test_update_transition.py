"""Upgrades from signed portable baselines and recovery with current profile data."""
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import release_integrity as integrity, updater
from core.update_recovery import version_key
from scripts.cockpit_inbox_api import next_reminder_time


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / "portable"
        self.key = Ed25519PrivateKey.generate()
        self.enterContext(patch.dict(os.environ, {"JARVIS_DATA_DIR": str(self.root / "instance"),
                                                  "JARVIS_ENV_FILE": "", "JARVIS_INSTALLED": ""}))
        self.enterContext(patch.object(updater, "_rebuild_cockpit", return_value=True))
        self.enterContext(patch.object(updater, "verify_release_manifest", side_effect=self.verify))
        self.files = {"app/main.py": "previous", "core/old.py": "retire", "jarvis_ctl.py": "pass"}
        self.release(self.root, "1.0.1", self.files)
        self.profile = self.root / "instance/memory/profile.md"
        self.profile.parent.mkdir(parents=True)
        self.profile.write_bytes(b"keep")
        self.before = self.snapshot()
        self.sha = "a" * 40

    def release(self, root, version, files):
        for rel, content in files.items():
            file = root / rel
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content, encoding="utf-8")
        integrity.sign_release_manifest(root, version=version, private_key_bytes=self.key.private_bytes_raw())

    def verify(self, root):
        return integrity.verify_release_manifest(root, pubkey_hex=self.key.public_key().public_bytes_raw().hex())

    def snapshot(self):
        return {rel: file.read_bytes() for rel, file in integrity.iter_managed_engine_files(self.root)}

    def package(self, version="1.1.0", sha=None):
        folder = self.base / version
        self.release(folder, version, {"app/main.py": "new", "core/new.py": "added", "jarvis_ctl.py": "pass"})
        self.meta = (folder / integrity.MANIFEST_FILENAME).read_bytes()
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as out:
            out.comment = (sha or self.sha).encode()
            for path in folder.rglob("*"):
                if path.is_file():
                    out.write(path, "engine-export/" + path.relative_to(folder).as_posix())
            out.writestr("engine-export/instance/memory/profile.md", "should never be extracted")
        return raw.getvalue()

    def download(self, url, limit):
        if "api.github.com/" in url:
            return json.dumps(dict(sha=self.sha, commit=dict(committer=dict(date=""), message=""))).encode()
        if "raw.githubusercontent.com/" in url:
            return self.meta
        self.assertTrue(url.endswith("/zip/" + self.sha), url)
        return self.raw

    def apply(self, archive):
        return updater.apply_update(self.root, archive_bytes=archive, restart_hud=False,
                                    require_signed=True, protect_custom=True)

    def test_missing_signature_bad_signature_and_changed_files_are_distinct(self):
        raw = self.package()
        for kind, hint in (("missing", "未找到更新包签名"), ("signature", "签名缺失或验证失败"),
                           ("contents", "程序文件与签名清单不一致")):
            with self.subTest(kind=kind):
                changed = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(changed, "w") as dst:
                    for name in src.namelist():
                        rel = name.split("/", 1)[1]
                        if kind == "missing" and rel in integrity.RELEASE_FILES:
                            continue
                        data = src.read(name)
                        if ((kind == "signature" and rel == integrity.SIG_FILENAME)
                                or (kind == "contents" and rel == "app/main.py")):
                            data += b"!"
                        dst.writestr(name, data)
                result = self.apply(changed.getvalue())
                self.assertFalse(result["ok"])
                self.assertIn(hint, result["error"])
                self.assertEqual(self.snapshot(), self.before)
                self.assertEqual(self.profile.read_bytes(), b"keep")

    def test_first_run_recovery_does_not_install_the_temporary_copy(self):
        from launchers import bootstrap
        marker = self.base / "install-marker"
        requirements = self.base / "requirements.txt"
        requirements.write_text("", encoding="utf-8")
        with patch.dict(os.environ, JARVIS_BOOTSTRAP_HEADLESS="1"), \
                patch.object(bootstrap, "_MARKER", marker), patch.object(bootstrap, "_REQUIREMENTS", requirements), \
                patch.object(bootstrap, "_run", return_value=unittest.mock.Mock(returncode=0)), \
                patch.object(bootstrap, "_checked") as checked, patch.object(bootstrap, "_launch") as launch:
            self.assertEqual(bootstrap.main("upgrade"), 0)
            launch.assert_called_once_with(bootstrap._venv_python(bootstrap._VENV), "upgrade", first_run=True)
            self.assertFalse(marker.exists())
            self.assertFalse(any("--no-launch" in call.args for call in checked.call_args_list))
            self.assertEqual(bootstrap.main("hud"), 0)
            self.assertTrue(marker.exists())
            self.assertEqual(sum("--no-launch" in call.args for call in checked.call_args_list), 1)

    def test_decline_older_signed_release_at_both_gates(self):
        self.raw = self.package("1.0.0")
        with patch.object(updater, "_download", side_effect=self.download):
            check = updater.check_for_updates(self.root)
            self.assertTrue(check["ok"])
            self.assertFalse(check["update_available"])
            self.assertFalse(self.apply(self.raw)["ok"])
        self.assertEqual(self.snapshot(), self.before)
        ordered = ["1.0.1-beta.2", "1.0.1-beta.10", "1.0.1", "v1.0.10", "1.1.0-beta"]
        self.assertEqual(sorted(reversed(ordered), key=version_key), ordered)

    def test_online_commit_pinned_and_signed(self):
        def apply(sha):
            return updater.apply_update(self.root, expected_sha=sha, restart_hud=False)
        with patch.object(updater, "_download", side_effect=self.download):
            self.raw = self.package(sha="b" * 40)
            self.assertFalse(apply(self.sha)["ok"])
            self.assertFalse(apply("c" * 40)["ok"])
            self.assertFalse(apply("")["ok"])
            self.assertEqual(self.snapshot(), self.before)
            self.raw = self.package()
            self.assertTrue(apply(self.sha)["ok"])
            self.assertFalse(updater.check_for_updates(self.root)["update_available"])

    def test_independent_wizard_checks_origin_and_live_hud_before_writes(self):
        from launchers.update_wizard import transition
        self.package()
        source = self.base / "1.1.0"
        for folder, live in ((source, True), (self.root, False)):
            with self.assertRaises(ValueError):
                transition(folder, self.root, rollback=False, hud_running=lambda: live)
        self.assertEqual(self.snapshot(), self.before)
        (source / "app/main.py").write_text("unexpected", encoding="utf-8")
        with self.assertRaises(ValueError):
            transition(source, self.root, rollback=False, hud_running=lambda: False)
        self.assertEqual(self.snapshot(), self.before)
        self.package()
        for rollback in (False, True):
            result = transition(source, self.root, rollback=rollback, hud_running=lambda: False)
            self.assertTrue(result["ok"], result)
            self.assertEqual(self.profile.read_bytes(), b"keep")
        updater._rebuild_cockpit.assert_not_called()
        self.assertEqual(self.snapshot(), self.before)

    def test_busy_hud_and_unresponsive_legacy_never_force_quit(self):
        with (patch("jarvis_ctl._hud_instance_exists", return_value=True) as exists,
              patch("jarvis_ctl.try_ipc_control_hud") as control,
              patch("jarvis_ctl.spawn_detached_hud") as spawn):
            control.return_value = {"ok": True, "result": {"ok": False}}
            with self.assertRaises(ValueError):
                updater._pause_idle_hud()
            control.assert_called_once_with("PREPARE_UPDATE", allow_legacy_fallback=False)
            control.return_value = {"ok": True, "result": {"ok": True}}
            with patch.object(updater.time, "monotonic", side_effect=[0, 6]), self.assertRaises(ValueError):
                updater._pause_idle_hud()
            exists.side_effect = [True, False]
            self.assertTrue(updater._pause_idle_hud())
            spawn.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows transition dialog")
    def test_wizard_buttons_apply_and_restore_on_isolated_desktop(self):
        import tkinter as tk
        from tkinter import ttk
        from launchers import update_wizard as wizard

        def controls(widget):
            for child in widget.winfo_children():
                if isinstance(child, ttk.Button):
                    yield child
                yield from controls(child)

        self.package()
        for index in (0, 1):
            window = tk.Tk()
            window.withdraw()
            with (patch.object(wizard, "ROOT_DIR", self.base / "1.1.0"),
                  patch("tkinter.Tk", return_value=window),
                  patch("tkinter.filedialog.askdirectory", return_value=str(self.root)),
                  patch("tkinter.messagebox.askokcancel", return_value=True),
                  patch("tkinter.messagebox.showinfo") as success,
                  patch("tkinter.messagebox.showerror", side_effect=lambda *a, **kw: window.destroy()) as error):
                window.after(1, lambda: list(controls(window))[index].invoke())
                window.after(12000, window.destroy)
                wizard.show(lambda: False)
                error.assert_not_called()
                success.assert_called_once()
                self.assertEqual((self.root / "app/main.py").read_bytes(), [b"new", b"previous"][index])
                self.assertEqual(self.profile.read_bytes(), b"keep")

    def test_installed_baseline_prevents_first_update_from_erasing_custom_files(self):
        with (patch.object(updater, "is_installed_engine", return_value=True),
              patch.dict(os.environ, JARVIS_DATA_DIR=str(self.base / "JarvisOS"))):
            manifest = (self.root / integrity.MANIFEST_FILENAME).read_bytes()
            for rel in integrity.RELEASE_FILES:
                (self.root / rel).unlink()
            self.assertFalse(self.apply(self.package())["ok"])
            (self.root / ".setup-baseline.json").write_bytes(manifest)
            self.assertFalse(self.apply(self.package("1.0.0"))["ok"])
            (self.root / "app/main.py").write_bytes(b"mine")
            self.assertFalse(self.apply(self.package())["ok"])
            self.assertEqual((self.root / "app/main.py").read_bytes(), b"mine")
            (self.root / "app/main.py").write_bytes(self.before["app/main.py"])
            result = self.apply(self.package())
            self.assertTrue(result["ok"], result)
            self.assertTrue(updater.rollback_update(self.root)["ok"])
            self.assertEqual(self.snapshot(), self.before)

    def test_local_conflict_or_retired_customization_preserves_original(self):
        for rel in ("app/main.py", "core/old.py", "core/new.py"):
            with self.subTest(rel=rel):
                path = self.root / rel
                path.write_bytes(b"mine")
                result = self.apply(self.package())
                self.assertFalse(result["ok"])
                self.assertIn(rel, result["error"])
                self.assertEqual(path.read_bytes(), b"mine")
                if rel in self.before:
                    path.write_bytes(self.before[rel])
                else:
                    path.unlink()

    def test_user_rollback_leaves_new_memories_and_custom_skills_in_place(self):
        self.assertTrue(self.apply(self.package())["ok"])
        self.profile.write_bytes(b"later information")
        skill = self.root / ".agents/skills/private/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(b"later customization")
        self.assertTrue(updater.rollback_update(self.root)["ok"])
        self.assertEqual(self.snapshot(), self.before)
        self.assertTrue(self.verify(self.root)["intact"])
        self.assertEqual(self.profile.read_bytes(), b"later information")
        self.assertEqual(skill.read_bytes(), b"later customization")
        self.assertFalse(updater.rollback_update(self.root)["ok"])

    def test_changed_backup_or_new_work_stops_before_any_rollback_write(self):
        result = self.apply(self.package())
        saved = Path(result["backup"]) / "core/old.py"
        saved.write_bytes(b"changed")
        before = self.snapshot()
        self.assertFalse(updater.rollback_update(self.root)["ok"])
        self.assertEqual(self.snapshot(), before)
        saved.write_bytes(self.before["core/old.py"])
        (self.root / "app/main.py").write_bytes(b"new work")
        before = self.snapshot()
        self.assertFalse(updater.rollback_update(self.root)["ok"])
        self.assertEqual(self.snapshot(), before)

    def test_recovery_receipt_cannot_name_profile_or_traverse(self):
        backup = Path(self.apply(self.package())["backup"])
        path = backup / ".engine-transaction.json"
        original = json.loads(path.read_bytes())
        before = self.snapshot()
        for rel in ("app/../instance/memory/profile.md", "app/.env", "instance/memory/profile.md", "app/profile:ads"):
            record = {**original, "files": {**original["files"], rel: [None, None]}}
            path.write_text(json.dumps(record), encoding="utf-8")
            self.assertFalse(updater.rollback_update(self.root)["ok"])
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.profile.read_bytes(), b"keep")

    def test_interrupted_update_must_recover_before_another_install(self):
        replace = updater._replace

        def interrupt(src, dst):
            replace(src, dst)
            if dst == self.root / "app/main.py":
                raise KeyboardInterrupt()

        with patch.object(updater, "_replace", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.apply(self.package())
        self.assertFalse(self.apply(self.package())["ok"])
        self.assertTrue(updater.rollback_update(self.root)["ok"])
        self.assertEqual(self.snapshot(), self.before)
        self.assertTrue(self.apply(self.package())["ok"])

    def test_invalid_reminders_do_not_prevent_overview_or_reset_data(self):
        file = self.profile.parent / "reminders.json"
        file.write_bytes(b'{"old":"invalid"}')
        self.assertIsNone(next_reminder_time(self.root / "instance"))
        from scripts.build_cockpit import build_cockpit_html
        page = build_cockpit_html(data_dir=self.root / "instance", lang="en")
        self.assertIn('id="nodeAgendaSub">Cannot read reminders.', page)
        self.assertEqual(file.read_bytes(), b'{"old":"invalid"}')
