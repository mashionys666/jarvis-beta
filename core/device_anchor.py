"""Local recovery for the sealed agent identity and a pseudonymous device ID."""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
import platform
import re
import sys
import tempfile
import uuid
from functools import lru_cache
from pathlib import Path

from core.paths import get_data_dir

VALID_DEVICE_FP_RE = re.compile(r"[0-9a-f]{64}")


def _in_test_mode() -> bool:
    return os.environ.get("JARVIS_TEST_MODE") == "1" or "unittest" in sys.modules


def resolve_identity_anchor_path(data_dir: Path | None = None) -> Path | None:
    explicit = os.environ.get("JARVIS_IDENTITY_ANCHOR_PATH", "").strip()
    if explicit.lower() in {"0", "off"}:
        return None
    if explicit:
        return Path(explicit)
    if _in_test_mode():
        return None
    try:
        if data_dir is not None and Path(data_dir).resolve() != get_data_dir(auto_bootstrap=False).resolve():
            return None
        if os.name == "nt":
            base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
            return base / "JarvisOS" / "identity_anchor.json"
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        return base / "jarvis-os" / "identity_anchor.json"
    except (OSError, RuntimeError, ValueError):
        return None


def save_anchored_identity(anchor_path: Path | None, record: dict) -> bool:
    if anchor_path is None or not isinstance(record, dict):
        return False
    try:
        anchor_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=anchor_path.name + ".", suffix=".tmp", dir=anchor_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, anchor_path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        return False
    return True


def load_anchored_identity(anchor_path: Path | None) -> dict | None:
    try:
        if anchor_path is not None and anchor_path.is_file():
            record = json.loads(anchor_path.read_text(encoding="utf-8"))
            if isinstance(record, dict) and record.get("version") == 1 and isinstance(record.get("instance_id"), str):
                return record
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _windows_device_parts() -> list[str]:
    import winreg
    from ctypes import wintypes

    parts = []
    access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
    for path, name in (
        (r"SOFTWARE\Microsoft\Cryptography", "MachineGuid"),
        (r"SYSTEM\CurrentControlSet\Control\IDConfigDB\Hardware Profiles\0001", "HwProfileGuid"),
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, access) as key:
                value, _ = winreg.QueryValueEx(key, name)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        except OSError:
            pass
    try:
        get_volume = ctypes.windll.kernel32.GetVolumeInformationW
        get_volume.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                               ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
        get_volume.restype = wintypes.BOOL
        serial = wintypes.DWORD()
        if get_volume(os.environ.get("SystemDrive", "C:") + "\\", None, 0, ctypes.byref(serial), None, None, None, 0):
            parts.append(str(serial.value))
    except (OSError, AttributeError):
        pass
    return parts


def _posix_device_parts() -> list[str]:
    for path in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            if value := path.read_text(encoding="utf-8").strip():
                return [value]
        except (OSError, ValueError):
            pass
    try:
        return [str(uuid.getnode())]
    except OSError:
        return []


@lru_cache(maxsize=1)
def _device_fingerprint() -> str:
    parts = _windows_device_parts() if os.name == "nt" else _posix_device_parts()
    if not parts:
        try:
            node = str(uuid.getnode())
        except OSError:
            node = ""
        parts = [platform.node(), node]
    return hmac.new(b"JarvisOS:DeviceAntiSybil:v1", "|".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def compute_device_fingerprint_hex(data_dir: Path | str | None = None) -> str:
    if _in_test_mode():
        override = os.environ.get("JARVIS_TEST_DEVICE_FP", "").strip()
        if VALID_DEVICE_FP_RE.fullmatch(override):
            return override
        if data_dir is not None:
            raw = str(Path(data_dir).resolve()).encode("utf-8")
            return hmac.new(b"JarvisOS:TestDeviceSim:v1", raw, hashlib.sha256).hexdigest()
    return _device_fingerprint()
