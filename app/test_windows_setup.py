"""Exercise the actual GUI-subsystem installer inside disposable Windows profiles."""

import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import unittest

from core import proc
from scripts.windows_setup import build_setup


def _link_strings(path: Path) -> dict[int, str]:
    """MS-SHLLINK StringData following the optional IDList and LinkInfo sections."""
    link = path.read_bytes()
    flags = struct.unpack_from("<I", link, 20)[0]
    if not flags & 0x80:
        raise ValueError("Expected a Unicode Shell Link")
    offset = 76
    if flags & 1:
        offset += 2 + struct.unpack_from("<H", link, offset)[0]
    if flags & 2:
        offset += struct.unpack_from("<I", link, offset)[0]
    strings = {}
    for index in range(2, 7):
        if flags & (1 << index):
            size = 2 * struct.unpack_from("<H", link, offset)[0]
            offset += 2
            strings[index] = link[offset:offset + size].decode("utf-16-le")
            offset += size
    return strings


@unittest.skipUnless(sys.platform == "win32", "Windows installer")
class WindowsSetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory(prefix="Jarvis 安装 ")
        cls.addClassCleanup(work.cleanup)
        cls.root = Path(work.name).resolve()
        cls.payload = cls.root / "payload"
        cls.setup = cls.root / "Jarvis-Setup-1.1.0.exe"
        icon = cls.payload / "engine/app/jarvis.ico"
        icon.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).with_name("jarvis.ico"), icon)
        (cls.payload / "runtime").mkdir()
        (cls.payload / "runtime/pythonw.exe").write_bytes(b"runtime")
        (cls.payload / "Jarvis.exe").write_bytes(b"launcher")
        build_setup(cls.payload, cls.setup, "1.1.0")

    def setUp(self):
        self.profile = Path(tempfile.mkdtemp(dir=self.root))
        (self.profile / ".jarvis-setup-test").touch()
        self.install = self.profile / "Programs/Jarvis"
        self.data = self.profile / "JarvisOS"
        self.startup = self.profile / "Startup/Jarvis OS.lnk"
        self.unregister = self.profile / "Uninstall.txt"
        self.desktop = self.profile / "DesktopDirectory"

    def invoke(self, *options, executable=None, code=0):
        # No fallback to installation for the current account. Test mode also
        # requires the marker and /S, and never invokes the payload.
        result = proc.run(
            [str(executable or self.setup), "/S", "/TESTROOT=" + str(self.profile), *options],
            cwd=self.profile, capture_output=True, timeout=30,
            env=dict(os.environ, TEMP=str(self.profile), TMP=str(self.profile)),
        )
        errors = [file.read_text(encoding="utf-8") for file in self.profile.glob("error-*.txt")]
        self.assertEqual(result.returncode, code, errors)

    def test_per_user_install_upgrade_shortcuts_and_self_uninstall(self):
        self.invoke("/AUTOSTART")
        for executable in (self.setup, self.install / "Uninstall.exe"):
            binary = executable.read_bytes()
            pe = struct.unpack_from("<I", binary, 0x3C)[0]
            self.assertEqual(struct.unpack_from("<H", binary, pe + 24 + 68)[0], 2)  # GUI
            self.assertIn(b"asInvoker", binary)
        self.assertEqual((self.install / "runtime/pythonw.exe").read_bytes(), b"runtime")
        self.assertEqual((self.data / ".jarvis-data-root").read_text(encoding="utf-8"), "JarvisOS v1")
        registered = dict(line.split("=", 1) for line in self.unregister.read_text(encoding="utf-8").splitlines())
        self.assertEqual(registered["DisplayVersion"], "1.1.0")
        self.assertEqual(registered["InstallLocation"], str(self.install))
        command = '"' + str(self.install / "Uninstall.exe") + '"'
        self.assertEqual(registered["UninstallString"], command)
        self.assertEqual(registered["QuietUninstallString"], command + " /S")
        menu = self.profile / "Programs"
        links = {self.startup: "--hidden", menu / "Jarvis 导入便携包.lnk": "--migrate-from"}
        for folder in (self.desktop, menu):
            links[folder / "Jarvis 助手.lnk"] = ""
            links[folder / "Jarvis 总览.lnk"] = "--overview"
        for path, args in links.items():
            strings = _link_strings(path)
            self.assertEqual((path.parent / strings[3]).resolve(), self.install / "Jarvis.exe")
            self.assertEqual(Path(strings[4]), self.install)
            self.assertEqual(strings.get(5, ""), args)
            self.assertEqual(Path(strings[6]), self.install / "Jarvis.exe")
        keep = self.data / ".env"
        keep.write_bytes(b"keep")
        (self.install / "engine/obsolete").touch()
        self.invoke()
        self.assertTrue(self.startup.is_file())
        self.assertFalse((self.install / "engine/obsolete").exists())
        self.assertEqual(keep.read_bytes(), b"keep")
        self.invoke("/NOAUTOSTART")
        self.assertFalse(self.startup.exists())
        self.invoke(executable=self.install / "Uninstall.exe")
        self.assertEqual(keep.read_bytes(), b"keep")
        self.assertFalse(self.install.exists())
        self.assertFalse(self.unregister.exists())
        self.assertFalse(list(self.profile.rglob("*.lnk")))

    def test_upgrade_waits_for_short_directory_lock_but_keeps_a_still_locked_install(self):
        import ctypes
        from ctypes import wintypes
        from threading import Timer

        self.invoke()
        old = self.install / "Jarvis.exe"
        old.write_bytes(b"previous version")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        create.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        # Hold an existing directory open for reading and writing but not renaming.
        handle = create(str(self.install), 0x80000000, 3, None, 3, 0x02000000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            self.invoke(code=1)
            self.assertEqual(old.read_bytes(), b"previous version")
            self.assertFalse(list(self.install.parent.glob("Jarvis.*-*")))
        except BaseException:
            kernel.CloseHandle(handle)
            raise
        release = Timer(.45, kernel.CloseHandle, (handle,))
        release.start()
        try:
            self.invoke()
        finally:
            release.join()
        self.assertEqual(old.read_bytes(), b"launcher")
        self.assertFalse(list(self.install.parent.glob("Jarvis.*-*")))

    def test_rollback_after_shortcuts_before_registration(self):
        self.invoke()
        old = self.install / "Jarvis.exe"
        old.write_bytes(b"previous version")
        link = self.desktop / "Jarvis 助手.lnk"
        previous = link.read_bytes()
        # Force the final registration to fail, after the new tree has been swapped in.
        self.unregister.rename(self.profile / "old-registration")
        self.unregister.mkdir()
        self.invoke("/AUTOSTART", code=1)
        self.assertEqual(old.read_bytes(), b"previous version")
        self.assertEqual(link.read_bytes(), previous)
        self.assertFalse(self.startup.exists())
        self.assertFalse(list(self.install.parent.glob("Jarvis.*-*")))

    def test_corrupt_resource_rejected_before_replacement(self):
        self.invoke()
        old = self.install / "Jarvis.exe"
        old.write_bytes(b"last good")
        bad = self.profile / "damaged.exe"
        content = bytearray(self.setup.read_bytes())
        first = content.index(b"PK\x03\x04")
        content[first + 30 + len("Jarvis.exe")] ^= 1
        bad.write_bytes(content)
        self.invoke(executable=bad, code=1)
        self.assertEqual(old.read_bytes(), b"last good")

    def test_unowned_paths_are_never_claimed_or_removed(self):
        self.install.mkdir(parents=True)
        keep = self.install / "unrelated"
        keep.write_bytes(b"keep")
        self.invoke(code=1)
        self.invoke("/UNINSTALL", code=1)
        self.assertEqual(keep.read_bytes(), b"keep")
        self.install.rename(self.install.with_name("saved"))
        self.data.mkdir()
        (self.data / "user").touch()
        self.desktop.mkdir()
        foreign = self.desktop / "Jarvis 助手.lnk"
        foreign.write_bytes(b"unrelated")
        self.invoke()
        alternate = self.desktop / "Jarvis 助手 (Windows).lnk"
        self.assertTrue(alternate.is_file())
        self.assertFalse((self.data / ".jarvis-data-root").exists())
        self.invoke("/UNINSTALL")
        self.assertEqual(foreign.read_bytes(), b"unrelated")
        self.assertFalse(alternate.exists())
        self.assertTrue((self.data / "user").exists())
        self.assertFalse(self.install.exists())

    def test_legacy_data_inside_engine_blocks_upgrade_and_removal(self):
        self.invoke()
        private = self.install / "engine/.env"
        private.write_bytes(b"keep")
        self.invoke(code=1)
        self.invoke(executable=self.install / "Uninstall.exe", code=1)
        self.assertEqual(private.read_bytes(), b"keep")
        self.assertTrue(self.unregister.exists())

    def test_refuses_junction_and_missing_profile_marker(self):
        import _winapi

        (self.profile / ".jarvis-setup-test").rename(self.profile / "disabled")
        self.invoke(code=2)
        (self.profile / "disabled").rename(self.profile / ".jarvis-setup-test")
        outside = self.profile / "keep"
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(self.install.parent))
        self.invoke(code=1)
        self.assertEqual(list(outside.iterdir()), [])

    def test_build_refuses_private_files_or_output_inside_payload(self):
        output = self.profile / "unsafe.exe"
        with self.assertRaises(ValueError):
            build_setup(self.payload, self.payload / "Jarvis.exe", "1.1.0")
        unsafe = self.profile / "unsafe"
        shutil.copytree(self.payload, unsafe)
        (unsafe / "engine/.env").touch()
        with self.assertRaises(ValueError):
            build_setup(unsafe, output, "1.1.0")
        self.assertFalse(output.exists())
