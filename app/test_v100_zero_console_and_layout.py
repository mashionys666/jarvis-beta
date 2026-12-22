"""Release layout and Windows console regression coverage."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import jarvis_ctl
from core import paths, proc, release_integrity as release, updater
from scripts import export_public_repo


ROOT = paths.ROOT_DIR
SPAWN_APIS = {"Popen", "run", "check_output", "check_call", "call", "getoutput", "getstatusoutput"}
VISIBLE_ROOT = {"启动 Jarvis.vbs", "jarvis_ctl.py", "requirements.txt", "README.md", "LICENSE", "AGENTS.md"}


def _put(root, relative, data):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


class ProcessTests(unittest.TestCase):
    def test_first_party_subprocess_calls_are_hidden(self):
        candidates = list(ROOT.glob("*.py"))
        for directory in ("app", "core", "scripts", "worker", "launchers"):
            candidates.extend((ROOT / directory).rglob("*.py"))
        found = []
        for path in candidates:
            relative = path.relative_to(ROOT).as_posix()
            if relative == "core/proc.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
            interactive = {
                n.lineno for fn in tree.body
                if isinstance(fn, ast.FunctionDef) and fn.name == "_run_agy_login"
                for n in ast.walk(fn) if isinstance(n, ast.Call)
            } if relative == "scripts/cockpit_server.py" else set()
            modules = {"subprocess"}
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules.update(a.asname or a.name for a in node.names if a.name == "subprocess")
                if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                    imported.update(a.asname or a.name for a in node.names if a.name in SPAWN_APIS)
            for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
                function = call.func
                qualified = (
                    isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name)
                    and function.value.id in modules and function.attr in SPAWN_APIS
                )
                direct = isinstance(function, ast.Name) and function.id in imported
                options = {key.arg: ast.unparse(key.value) for key in call.keywords}
                name = ast.unparse(function)
                if name in {"os.system", "os.popen"}:
                    found.append(f"{relative}:{call.lineno}")
                if (name in {"jarvis_proc.popen", "proc.popen", "jarvis_proc.run", "proc.run"}
                        and options.get("visible", "False") != "False"
                        and not path.name.startswith("test_") and call.lineno not in interactive):
                    found.append(f"{relative}:{call.lineno}")
                asynchronous = name in {"asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell"}
                if asynchronous:
                    supplied = options.get(None, "")
                    if "win_subprocess_kwargs(" not in supplied and not (
                        supplied == "win_kw" and relative == "app/game_guard.py"
                    ):
                        found.append(f"{relative}:{call.lineno}")
                    continue
                if not (qualified or direct):
                    continue
                explicitly_hidden = (
                    "CREATE_NO_WINDOW" in options.get("creationflags", "") and "startupinfo" in options
                )
                # These worker modules assemble the same flags before calling the stdlib.
                worker_helper = (relative.startswith("worker/pipelines/")
                                 and options.get(None) in {"_win_hidden_kwargs()", "win_kw"})
                if not (explicitly_hidden or worker_helper):
                    found.append(f"{relative}:{call.lineno}")
        self.assertEqual(found, [])

    def test_windows_injects_flags_and_preserves_startup_handles(self):
        class StartupInfo:
            dwFlags = 4
            wShowWindow = 9
            lpAttributeList = {"handle_list": [42]}

            def copy(self):
                return SimpleNamespace(dwFlags=self.dwFlags, wShowWindow=self.wShowWindow,
                                       lpAttributeList=self.lpAttributeList.copy())

        originals = StartupInfo()
        with (
            patch.object(proc.sys, "platform", "win32"),
            patch.multiple(subprocess, create=True, STARTUPINFO=StartupInfo, STARTF_USESHOWWINDOW=1,
                           CREATE_NO_WINDOW=0x08000000, SW_HIDE=0),
            patch.object(subprocess, "run") as run,
            patch.object(subprocess, "Popen") as popen,
            patch.object(subprocess, "check_output") as output,
        ):
            proc.run(["tool"], creationflags=0x4000, startupinfo=originals)
            args = run.call_args.kwargs
            self.assertEqual(args["creationflags"], 0x08004000)
            self.assertEqual(args["startupinfo"].dwFlags, 5)
            self.assertEqual(args["startupinfo"].wShowWindow, 0)
            self.assertEqual(args["startupinfo"].lpAttributeList, {"handle_list": [42]})
            self.assertEqual((originals.dwFlags, originals.wShowWindow), (4, 9))
            # A request to detach or allocate a new console would defeat the hidden default.
            for incompatible in (8, 16):
                opts = proc.hidden_kwargs(creationflags=0x4200 | incompatible)
                self.assertEqual(opts["creationflags"], 0x08004200)
            self.assertEqual(proc.win_subprocess_kwargs(below_normal=True)["creationflags"], 0x08004000)
            proc.popen(["login"], visible=True, creationflags=16, startupinfo=originals)
            popen.assert_called_once_with(["login"], creationflags=16, startupinfo=originals)
            proc.popen(["gui"], show_gui=True)
            self.assertEqual(popen.call_args.kwargs["creationflags"], 0x08000000)
            self.assertEqual(popen.call_args.kwargs["startupinfo"].wShowWindow, 1)
            proc.check_output(["tool"])
            self.assertEqual(output.call_args.kwargs["startupinfo"].wShowWindow, 0)
        with patch.object(proc.sys, "platform", "linux"), patch.object(subprocess, "run") as run:
            proc.run(["tool"], cwd="test")
            run.assert_called_once_with(["tool"], cwd="test")

    @unittest.skipUnless(os.name == "nt", "Windows console inheritance")
    def test_hud_host_and_unwrapped_grandchild_share_a_windowless_console(self):
        # An underlying library can launch a console tool without our flags.
        # Refuse to run that probe if the host itself has no inheritable console.
        script = """
import ctypes, subprocess, sys
k = ctypes.windll.kernel32
if k.GetConsoleWindow() or not k.GetConsoleProcessList((ctypes.c_ulong * 4)(), 4):
    sys.exit(2)
probe = 'import ctypes; print(int(bool(ctypes.windll.kernel32.GetConsoleWindow())))'
print(subprocess.check_output([sys.executable, '-I', '-c', probe], text=True).strip())
"""
        for gui in (False, True):
            with self.subTest(show_gui=gui), proc.popen(
                [jarvis_ctl.resolve_gui_python(), "-I", "-c", script], show_gui=gui,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            ) as child:
                stdout, stderr = child.communicate(timeout=12)
                self.assertEqual(child.returncode, 0, stderr)
                self.assertEqual(stdout.strip(), b"0")

    def test_worker_passes_no_window_to_the_actual_wmi_launcher(self):
        from scripts import worker_ctl

        with patch.object(worker_ctl, "call_worker_ctl", return_value={"ok": False}), \
                patch.object(proc, "run", return_value=SimpleNamespace(returncode=1)) as launch:
            worker_ctl.start_worker_daemon(port=54321, token="synthetic")
        script = launch.call_args.args[0][-1]
        self.assertIn("Win32_ProcessStartup", script)
        self.assertNotIn("CreateFlags=", script)
        self.assertIn("ShowWindow=[uint16]0", script)
        self.assertIn("ProcessStartupInformation = $si", script)

    def test_find_pythonw_fallback_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli, sidecar, venv, override, path_pythonw = (
                root / relative for relative in
                ("python.exe", "pythonw.exe", ".venv/Scripts/pythonw.exe", "custom.exe", "bin/pythonw.exe")
            )
            for candidate in (cli, sidecar, venv, override, path_pythonw):
                _put(root, candidate.relative_to(root), b"MZ")
            with (
                patch.object(paths.sys, "platform", "win32"),
                patch.object(paths.sys, "executable", str(cli)),
                patch.object(paths, "ROOT_DIR", root),
                patch.object(paths, "find_python_cli", return_value=str(cli)),
                patch.object(paths.shutil, "which", side_effect=lambda name: str(path_pythonw) if name == "pythonw" else None),
                patch.dict(os.environ, {"JARVIS_PYTHONW_EXE": str(override)}),
            ):
                for candidate in (override, venv, sidecar, path_pythonw):
                    self.assertEqual(paths.find_pythonw(), str(candidate))
                    candidate.unlink()
                self.assertEqual(paths.find_pythonw(), str(cli))
                _put(root, ".venv/Scripts/python.exe", b"MZ")
                _put(root, "bin/pythonw.exe", b"MZ")
                self.assertEqual(paths.find_pythonw(), str(root / ".venv/Scripts/python.exe"))


class LayoutTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key = Ed25519PrivateKey.generate()
        self.key_hex = self.key.public_key().public_bytes_raw().hex()

    def test_displayed_version_reads_signed_local_metadata_without_inventory_walk(self):
        def label():
            with patch.object(release, "_inventory", side_effect=AssertionError("unexpected scan")):
                return release.installed_version(self.root, pubkey_hex=self.key_hex)
        self.assertEqual(label(), "")
        release.sign_release_manifest(self.root, version="v2.3.4", private_key_bytes=self.key.private_bytes_raw())
        self.assertEqual(label(), "2.3.4")
        manifest = self.root / release.MANIFEST_FILENAME
        manifest.write_bytes(manifest.read_bytes().replace(b"2.3.4", b"9.9.9"))
        self.assertEqual(label(), "")
        self.assertEqual(release.verify_release_manifest(self.root, pubkey_hex=self.key_hex)["status"], "invalid_signature")

    def test_strict_signed_export_has_only_expected_visible_files(self):
        target = self.root / "public"
        stdout = io.StringIO()
        with patch.object(release.lineage, "_unseal_matching_root", return_value=self.key), contextlib.redirect_stdout(stdout):
            code = export_public_repo.main(["--target", str(target), "--strict-scan", "--sign",
                                            "--version", "v1.0.0-test", "--json"])
        result = json.loads(stdout.getvalue())
        self.assertEqual(code, 0, result.get("privacy_scan"))
        self.assertEqual(result["privacy_scan"]["blocking_findings"], [])
        self.assertEqual(result["privacy_scan"]["deferred_warnings"], [])
        self.assertEqual({p.name for p in target.iterdir() if p.is_file() and not p.name.startswith(".")}, VISIBLE_ROOT)
        for relative in (*release.RELEASE_FILES, paths.ENV_TEMPLATE, paths.HUD_LAUNCHER, paths.OVERVIEW_LAUNCHER):
            self.assertTrue((target / relative).is_file(), relative)
        self.assertEqual(release.verify_release_manifest(target, pubkey_hex=self.key_hex)["status"], "official_intact")
        (target / paths.HUD_LAUNCHER).write_bytes(b"modified")
        self.assertEqual(release.verify_release_manifest(target, pubkey_hex=self.key_hex)["modified_files"],
                         [paths.HUD_LAUNCHER])

    def test_signed_v010_update_preserves_user_data_and_old_shortcut_targets(self):
        old = self.root / "old"
        new = self.root / "new"
        legacy = {
            paths.JARVIS_CTL: b"# old controller\n",
            ".env.example": b"EXAMPLE=\n",
            "一键安装启动_Setup.bat": b"old bootstrap",
            "启动Jarvis助手.vbs": b"old HUD",
            "打开全息总览.vbs": b"old overview",
            "app/main.py": b"old engine",
        }
        for rel, data in legacy.items():
            _put(old, rel, data)
        user_data = {".env": b"VALUE=local\n", "instance/memory/profile.md": b"local profile"}
        for rel, data in user_data.items():
            _put(old, rel, data)
        inventory = {rel: release.compute_canonical_sha256(old / rel) for rel in legacy}
        manifest = json.dumps({"version": "0.10.0", "files": inventory}).encode("utf-8")
        _put(old, paths.RELEASE_MANIFEST, manifest)
        _put(old, paths.RELEASE_SIGNATURE, self.key.sign(manifest))
        _put(old, paths.RELEASE_SIGNATURE_ALIAS, self.key.sign(manifest))
        self.assertEqual(release.verify_release_manifest(old, pubkey_hex=self.key_hex)["status"], "official_intact")

        for rel in (paths.LAUNCHER, paths.HUD_LAUNCHER, paths.OVERVIEW_LAUNCHER, paths.ENV_TEMPLATE):
            _put(new, rel, (ROOT / rel).read_bytes())
        _put(new, paths.JARVIS_CTL, b"# new controller\n")
        _put(new, "app/main.py", b"new engine")
        release.sign_release_manifest(new, version="1.0.0", private_key_bytes=self.key.private_bytes_raw())
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            for path in new.rglob("*"):
                if path.is_file():
                    archive.write(path, "release/" + path.relative_to(new).as_posix())
        archive_file = self.root / "release.zip"
        archive_file.write_bytes(archive_bytes.getvalue())
        stdout = io.StringIO()
        with (
            patch.object(jarvis_ctl, "_hud_instance_exists", return_value=False),
            patch.object(updater, "verify_release_manifest",
                         side_effect=lambda root: release.verify_release_manifest(root, pubkey_hex=self.key_hex)),
            contextlib.redirect_stdout(stdout),
        ):
            code = jarvis_ctl.main(["update", "--apply", "--installation-dir", str(old),
                                   "--archive", str(archive_file), "--json"])
        result = json.loads(stdout.getvalue())
        self.assertEqual(code, 0, result)
        self.assertTrue(result["ok"], result)
        for rel in (*release.LEGACY_RELEASE_FILES, ".env.example", "一键安装启动_Setup.bat"):
            self.assertFalse((old / rel).exists(), rel)
            self.assertTrue((Path(result["backup"]) / rel).is_file(), rel)
        for rel, target in (("启动Jarvis助手.vbs", paths.HUD_LAUNCHER), ("打开全息总览.vbs", paths.OVERVIEW_LAUNCHER)):
            self.assertEqual((old / rel).read_bytes(), (old / target).read_bytes())
            self.assertIn(r"launchers\launch.vbs", (old / rel).read_text(encoding="utf-8"))
        for rel, data in user_data.items():
            self.assertEqual((old / rel).read_bytes(), data)
        self.assertEqual(release.verify_release_manifest(old, pubkey_hex=self.key_hex)["status"], "official_intact")

    def test_launchers_do_not_use_visible_console_commands(self):
        launchers = list((ROOT / "launchers").glob("*.vbs")) + [ROOT / paths.LAUNCHER]
        for path in launchers:
            source = path.read_text(encoding="ascii")
            self.assertNotRegex(source, re.compile(r"\bcmd(?:\.exe)?\s+/k|\.Exec\(", re.I))
            self.assertIn("WScript.ScriptFullName", source)
            visible_calls = [line for line in source.splitlines() if "powershell" in line.lower()]
            if visible_calls:
                self.assertEqual(path.name, "launch.vbs")
                self.assertIn("StartNoConsole command, 0", source)
                self.assertIn("startup.CreateFlags = CREATE_NO_WINDOW", source)
        self.assertEqual([p.name for p in ROOT.glob("*.vbs")], [paths.LAUNCHER])
        self.assertEqual(list(ROOT.glob("*.bat")), [])


if __name__ == "__main__":
    unittest.main()
