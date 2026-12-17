"""Isolated tests for the installed entry point. Never start the real HUD."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import struct
import sys
import sysconfig
import tempfile
import time
import unittest
import venv
from pathlib import Path
from unittest.mock import patch

from core import proc
from core.paths import ROOT_DIR
from launchers import windows_entry
from scripts.windows_launcher import assembly_version_source, build_launcher, find_csc


class EntryTests(unittest.TestCase):
    def test_version_source_rejects_invalid_resources(self):
        for version in ("1.2", "1.1.65535", '1.2.3")]', "1.0.1\n"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                assembly_version_source(version)

    def test_migration_runs_before_bootstrap_and_dispatch(self):
        for mode, source in (("", None), ("--migrate-from", ""), ("--migrate-from", "old profile")):
            events = []
            environment = {"JARVIS_INSTALLED": "1"}
            if source:
                environment["JARVIS_MIGRATION_SOURCE"] = source
            with (
                self.subTest(mode=mode, source=source),
                patch.dict(os.environ, environment),
                patch("core.windows_install.maybe_migrate_portable",
                      side_effect=lambda path: events.append(("migrate", path)) or True),
                patch("core.paths.get_data_dir", side_effect=lambda: events.append("init")),
                patch("jarvis_ctl.main", side_effect=lambda args: events.append(args) or 0),
            ):
                if not source:
                    os.environ.pop("JARVIS_MIGRATION_SOURCE", None)
                self.assertEqual(windows_entry.main(mode), 0)
                self.assertEqual(events, [("migrate", source), "init", ["hud"]])
                self.assertNotIn("JARVIS_MIGRATION_SOURCE", os.environ)

    def test_cancel_or_failed_migration_cannot_initialize_data(self):
        with (
            patch.dict(os.environ, {"JARVIS_INSTALLED": "1"}),
            patch("core.windows_install.maybe_migrate_portable",
                  side_effect=[False, ValueError(), OSError()]),
            patch("core.paths.get_data_dir") as data,
            patch("jarvis_ctl.main") as dispatch,
        ):
            self.assertEqual(windows_entry.main(), 0)
            self.assertEqual(windows_entry.main("--overview"), 10)
            self.assertEqual(windows_entry.main("--hud"), 10)
            self.assertEqual(windows_entry.main("--force-hud"), 2)
            data.assert_not_called()
            dispatch.assert_not_called()


# Exercise the compiled GUI launcher, the actual Python entry file and data path
# code. Only the final controller is replaced, so there is no IPC or window.
_CONTROLLER = """
import json, os, sys, time
from pathlib import Path

def main(args):
    if not sys.flags.isolated or not sys.flags.utf8_mode:
        return 20
    if any(key in os.environ for key in ('PYTHONHOME', 'PYTHONPATH', 'TCL_LIBRARY', 'TK_LIBRARY')):
        return 21
    data = Path(os.environ['JARVIS_DATA_DIR'])
    if data != Path(os.environ['LOCALAPPDATA']) / 'JarvisOS':
        return 22
    if Path(os.environ['JARVIS_CONFIG_TOML']) != data / 'config.toml':
        return 23
    with (data / 'calls').open('a', encoding='utf-8') as out:
        out.write(json.dumps(args) + '\\n')
    deadline = time.monotonic() + 15
    while (data / 'wait').exists() and time.monotonic() < deadline:
        time.sleep(.02)
    return 0
"""


@unittest.skipUnless(sys.platform == "win32", "Windows GUI executable")
class NativeLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            find_csc()
        except FileNotFoundError as exc:
            raise unittest.SkipTest(str(exc)) from exc
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.payload = Path(directory.name) / "应用 with spaces"
        cls.exe = cls.payload / "Jarvis.exe"
        # Use test-only Python redirectors. The production payload supplies its
        # own runtime and never calls venv, pip or the system interpreter.
        venv.EnvBuilder(with_pip=False).create(cls.payload)
        (cls.payload / "Scripts").rename(cls.payload / "runtime")
        (cls.payload / "Lib/site-packages/test.pth").write_text(
            sysconfig.get_path("purelib") + "\n", encoding="utf-8")
        engine = cls.payload / "engine"
        for name in ("app/jarvis.ico", "launchers/windows_entry.py", "core/paths.py", "core/windows_install.py"):
            (engine / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT_DIR / name, engine / name)
        (engine / "core/__init__.py").touch()
        (engine / "jarvis_ctl.py").write_text(_CONTROLLER, encoding="utf-8")
        build_launcher(cls.payload, "1.1.0")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        profile = Path(directory.name)
        self.data = profile / "Local/JarvisOS"
        self.calls = self.data / "calls"
        self.env = {
            **os.environ, "LOCALAPPDATA": str(self.data.parent), "USERPROFILE": str(profile),
            "JARVIS_BOOTSTRAP_HEADLESS": "1", "JARVIS_DATA_DIR": str(profile / "wrong"),
            "JARVIS_ENV_FILE": "wrong", "JARVIS_PYTHON_EXE": "wrong", "JARVIS_PYTHONW_EXE": "wrong",
            "TCL_LIBRARY": "wrong", "TK_LIBRARY": "wrong", "PYTHONHOME": "wrong", "PYTHONPATH": "wrong",
        }

    def launch(self, *args):
        return proc.run([str(self.exe), *args], env=self.env, timeout=25).returncode

    def test_gui_executable_has_version_and_icon(self):
        binary = self.exe.read_bytes()
        pe = struct.unpack_from("<I", binary, 0x3C)[0]
        self.assertEqual(binary[pe:pe + 4], b"PE\0\0")
        self.assertEqual(struct.unpack_from("<H", binary, pe + 24 + 68)[0], 2)  # WINDOWS_GUI
        self.assertIn("1.1.0.0".encode("utf-16le"), binary)
        self.assertEqual(ctypes.windll.shell32.ExtractIconExW(str(self.exe), -1, None, None, 0), 1)

    def test_diagnostics_and_autostart_leave_new_profile_untouched(self):
        self.assertEqual(self.launch("--self-test"), 0)
        self.assertEqual(self.launch("--hidden"), 0)
        self.assertEqual(self.launch("--hud", "--force-hud"), 2)
        self.assertEqual(self.launch("--migrate-from", str(self.data.parent / "missing profile")), 10)
        self.assertFalse(self.data.exists())

    def test_missing_runtime_fails_without_fallback(self):
        isolated = self.data.parent
        isolated.mkdir(parents=True)
        missing = isolated / self.exe.name
        shutil.copyfile(self.exe, missing)
        self.assertEqual(proc.run([str(missing), "--self-test"], env=self.env, timeout=15).returncode, 4)
        self.assertFalse(self.data.exists())

    def test_installed_modes_route_through_controller(self):
        self.data.mkdir(parents=True)
        (self.data / ".initialized").touch()
        for mode in ([], ["--hud"], ["--hidden"], ["--overview"]):
            self.assertEqual(self.launch(*mode), 0, mode)
        self.assertEqual([json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()],
                         [["hud"], ["hud", "--skip-onboarding"], ["hud", "--hidden"], ["cockpit"]])

    def test_simultaneous_second_click_is_coalesced(self):
        self.data.mkdir(parents=True)
        (self.data / ".initialized").touch()
        wait = self.data / "wait"
        wait.touch()
        with proc.popen([str(self.exe), "--hud"], env=self.env) as first:
            try:
                deadline = time.monotonic() + 10
                while not self.calls.exists() and first.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(self.calls.exists())
                self.assertEqual(self.launch("--hud"), 0)
                self.assertIsNone(first.poll())
            finally:
                wait.unlink()
                first.wait(timeout=10)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(len(self.calls.read_text(encoding="utf-8").splitlines()), 1)
