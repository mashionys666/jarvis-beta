"""Local Windows application lookup. No shell, arguments, URI handlers or model paths."""
from __future__ import annotations

import ctypes as ct
import os
from pathlib import Path
import string
import sys
import unicodedata
from uuid import UUID

from core.paths import require_plain_path
from core import packaged_apps


def app_key(name: str) -> str:
    """Normalize a structured display name, never the user's utterance."""
    text = unicodedata.normalize("NFKC", name).strip()
    if (not 1 <= len(text) <= 96 or not text[0].isalnum()
            or not all(c.isalnum() or c in " ._+-()·" for c in text)
            or ".." in text or text.casefold().endswith((".exe", ".lnk", ".cmd", ".bat", ".ps1"))):
        raise ValueError("需要应用名称，不能用路径或命令。")
    return "".join(text.casefold().split())


def _local(path: Path) -> bool:
    return (path.is_absolute() and len(path.drive) == 2 and path.drive[0] in string.ascii_letters
            and ":" not in str(path)[2:] and ".." not in path.parts
            and ct.windll.kernel32.GetDriveTypeW(path.anchor) == 3)


def _programs():
    for folder in (2, 23):  # CSIDL_PROGRAMS, CSIDL_COMMON_PROGRAMS
        buf = ct.create_unicode_buffer(260)
        if ct.windll.shell32.SHGetFolderPathW(None, folder, None, 0, buf) == 0:
            path = Path(buf.value)
            if _local(path):
                try:
                    yield require_plain_path(path)
                except (OSError, ValueError):
                    continue


def _shortcut(path: Path) -> str:
    """Read IShellLinkW in-process. Never Resolve, execute the link or follow a remote target."""
    with require_plain_path(path).open("rb") as f:
        header = f.read(24)
    if len(header) != 24 or header[0] != 76 or int.from_bytes(header[20:24], "little") & 0x2020:
        return ""  # HasArguments or RunAsUser
    ole = ct.windll.ole32
    shell, persist = ct.c_void_p(), ct.c_void_p()

    def call(obj, index, *args):
        table = ct.cast(obj, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
        proto = ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, *(kind for kind, _ in args))
        return proto(table[index])(obj, *(value for _, value in args))

    if ole.CoInitializeEx(None, 2) < 0:
        return ""
    try:
        cls = UUID("00021401-0000-0000-c000-000000000046").bytes_le
        iid = UUID("000214f9-0000-0000-c000-000000000046").bytes_le
        file_iid = UUID("0000010b-0000-0000-c000-000000000046").bytes_le
        if ole.CoCreateInstance(cls, None, 1, iid, ct.byref(shell)) < 0:
            return ""
        if call(shell, 0, (ct.c_void_p, file_iid), (ct.c_void_p, ct.byref(persist))) < 0:
            return ""
        if call(persist, 5, (ct.c_wchar_p, str(path)), (ct.c_uint, 0)) < 0:
            return ""
        buf = ct.create_unicode_buffer(4096)
        target = ((ct.c_wchar_p, buf), (ct.c_int, len(buf)))
        if call(shell, 10, *target) < 0 or buf.value:  # GetArguments
            return ""
        if call(shell, 3, *target, (ct.c_void_p, None), (ct.c_uint, 4)) != 0:  # SLGP_RAWPATH
            return ""
        return buf.value
    finally:
        for obj in (persist, shell):
            if obj:
                call(obj, 2)
        ole.CoUninitialize()


def _registrations():
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\App Paths",
                                    0, winreg.KEY_READ | view) as paths:
                    for i in range(winreg.QueryInfoKey(paths)[0]):
                        app = winreg.EnumKey(paths, i)
                        if app.lower().endswith(".exe"):
                            try:
                                raw = winreg.QueryValue(paths, app)
                            except OSError:
                                continue
                            if raw:
                                yield app[:-4], raw.strip('"')
            except OSError:
                continue


def _signed(path: Path) -> bool:
    """WinVerifyTrust in cache-only mode. No network or UI."""
    ptr, num = ct.c_void_p, ct.c_uint32

    class File(ct.Structure):
        _fields_ = [("size", num), ("path", ct.c_wchar_p), ("handle", ptr), ("subject", ptr)]

    class Trust(ct.Structure):
        _fields_ = [("size", num), ("policy", ptr), ("sip", ptr), ("ui", num), ("revocation", num),
                    ("choice", num), ("file", ptr), ("action", num), ("state", ptr), ("url", ptr),
                    ("flags", num), ("context", num), ("settings", ptr)]

    action = UUID("00aac56b-cd44-11d0-8cc2-00c04fc295ee").bytes_le
    info = File(ct.sizeof(File), str(path))
    data = Trust(ct.sizeof(Trust), None, None, 2, 0, 1, ct.addressof(info), flags=0x1000)
    return ct.windll.wintrust.WinVerifyTrust(ptr(-1), action, ct.byref(data)) == 0


def _gui(path: Path) -> bool:
    with path.open("rb") as f:
        header = f.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            return False
        f.seek(int.from_bytes(header[60:], "little"))
        pe = f.read(94)
    return (len(pe) == 94 and pe[:4] == b"PE\0\0" and not pe[23] & 0x20
            and pe[24:26] in (b"\x0b\x01", b"\x0b\x02") and pe[92:94] == b"\x02\x00")


def _target(raw: str) -> Path | None:
    p = Path(os.path.expandvars(raw))
    if p.suffix.lower() != ".exe" or not _local(p):
        return None
    try:
        p = require_plain_path(p)
        if p.is_relative_to(Path(os.environ["SystemRoot"])) or not p.is_file() or not _gui(p):
            return None
        if _signed(p):
            return p
    except (OSError, ValueError):
        pass
    return None


def resolve(name: str, configured: str = "") -> tuple[Path | packaged_apps.PackagedApp | None, str]:
    """Only a unique exact registration is actionable. No disk crawl or guesses."""
    key = app_key(name)
    if sys.platform != "win32":
        return None, "unsupported"
    configured_target = _target(configured) if configured else None
    candidates = set()
    for label, raw in _registrations():
        try:
            if app_key(label) == key:
                candidates.add(raw)
        except ValueError:
            continue
    for folder in _programs():
        for link in folder.rglob("*.lnk"):
            try:
                if app_key(link.stem) == key and (raw := _shortcut(link)):
                    candidates.add(raw)
            except (ValueError, OSError):
                continue
    targets = {p for raw in candidates if (p := _target(raw))}
    if configured_target:
        targets.add(configured_target)
    packages, checked = packaged_apps.resolve(name.strip())
    if len(targets) + len(packages) > 1:
        return None, "ambiguous"
    if targets:
        return targets.pop(), ""
    if not checked:
        return None, "unverified"
    if packages:
        return packages.pop(), ""
    return None, "unsupported" if candidates else "missing"
