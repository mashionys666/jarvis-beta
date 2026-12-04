"""Win32 Kernel AppContainer + JobObject + HandleList sandbox (`worker/win_sandbox.py`).

Zero-UAC pure `ctypes` implementation over `userenv.dll`, `advapi32.dll`, and `kernel32.dll`:
- AppContainer Token (`S-1-15-2-*`) blocks access to `<USERPROFILE>\\*` and `<JARVIS_ROOT>\\*`
  even when host NTFS files grant `Users:(RX)` or `Authenticated Users:(M)`.
- WFP Loopback Isolation blocks `127.0.0.1:*` (including Butler ports 47291/47292/47293).
- `allow_network=False` passes zero capabilities -> 100% kernel airgap.
- `allow_network=True` attaches only `WinCapabilityInternetClientSid` (`S-1-15-3-1`).
- `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` whitelists ONLY child stdin/stdout/stderr pipe handles,
  preventing socket or SQLite WAL handle inheritance leaks.
- `JobObject` enforces `KILL_ON_JOB_CLOSE`, max 24 active processes, memory cap, 50% CPU cap,
  and full `UIRestrictions` (clipboard, desktop, global atoms, display, system parameters).
"""

from __future__ import annotations

import argparse
import ctypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.settings import get_ssh_key_path
from worker.config import (
    BUTLER_MOBILE_PORT,
    CODEX_TOOL_DIR,
    GIT_INSTALL_DIR,
    JARVIS_ROOT,
    NODE_INSTALL_DIR,
    PYTHON_EXE,
    PYTHON_INSTALL_DIR,
    get_sandbox_root,
    get_worker_home,
)

# -------------------- Win32 Constants --------------------

CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_NO_WINDOW = 0x08000000

STARTF_USESHOWWINDOW = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
SW_HIDE = 0

HANDLE_FLAG_INHERIT = 0x00000001
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
STILL_ACTIVE = 259

SE_GROUP_ENABLED = 0x00000004
INTERNET_CLIENT_CAPABILITY_SID = "S-1-15-3-1"
ALL_APP_PACKAGES_SID = "*S-1-15-2-1"

PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009

JobObjectBasicUIRestrictions = 4
JobObjectExtendedLimitInformation = 9
JobObjectCpuRateControlInformation = 15

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

JOB_OBJECT_UILIMIT_HANDLES = 0x00000001
JOB_OBJECT_UILIMIT_READCLIPBOARD = 0x00000002
JOB_OBJECT_UILIMIT_WRITECLIPBOARD = 0x00000004
JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS = 0x00000008
JOB_OBJECT_UILIMIT_DISPLAYSETTINGS = 0x00000010
JOB_OBJECT_UILIMIT_GLOBALATOMS = 0x00000020
JOB_OBJECT_UILIMIT_DESKTOP = 0x00000040
JOB_OBJECT_UILIMIT_EXITWINDOWS = 0x00000080
JOB_OBJECT_UILIMIT_ALL = (
    JOB_OBJECT_UILIMIT_HANDLES
    | JOB_OBJECT_UILIMIT_READCLIPBOARD
    | JOB_OBJECT_UILIMIT_WRITECLIPBOARD
    | JOB_OBJECT_UILIMIT_SYSTEMPARAMETERS
    | JOB_OBJECT_UILIMIT_DISPLAYSETTINGS
    | JOB_OBJECT_UILIMIT_GLOBALATOMS
    | JOB_OBJECT_UILIMIT_DESKTOP
    | JOB_OBJECT_UILIMIT_EXITWINDOWS
)

JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x00000001
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x00000004

HRESULT_ALREADY_EXISTS = ctypes.c_long(0x800700B7 - 0x100000000).value


# -------------------- Win32 Structures (x64 ABI) --------------------


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", wintypes.DWORD),
    ]


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.POINTER(SID_AND_ATTRIBUTES)),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class JOBOBJECT_BASIC_UI_RESTRICTIONS(ctypes.Structure):
    _fields_ = [
        ("UIRestrictionsClass", wintypes.DWORD),
    ]


class JOBOBJECT_CPU_RATE_CONTROL_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("ControlFlags", wintypes.DWORD),
        ("CpuRate", wintypes.DWORD),
    ]


# -------------------- DLL Bindings --------------------

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)

userenv.CreateAppContainerProfile.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    ctypes.POINTER(SID_AND_ATTRIBUTES),
    wintypes.DWORD,
    ctypes.POINTER(ctypes.c_void_p),
]
userenv.CreateAppContainerProfile.restype = ctypes.c_long

userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
    wintypes.LPCWSTR,
    ctypes.POINTER(ctypes.c_void_p),
]
userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long

userenv.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
userenv.DeleteAppContainerProfile.restype = ctypes.c_long

advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL

advapi32.FreeSid.argtypes = [ctypes.c_void_p]
advapi32.FreeSid.restype = ctypes.c_void_p

kernel32.LocalFree.argtypes = [ctypes.c_void_p]
kernel32.LocalFree.restype = ctypes.c_void_p

kernel32.CreatePipe.argtypes = [
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(SECURITY_ATTRIBUTES),
    wintypes.DWORD,
]
kernel32.CreatePipe.restype = wintypes.BOOL

kernel32.SetHandleInformation.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
kernel32.SetHandleInformation.restype = wintypes.BOOL

kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = wintypes.BOOL

kernel32.ReadFile.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p,
]
kernel32.ReadFile.restype = wintypes.BOOL

kernel32.WriteFile.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p,
]
kernel32.WriteFile.restype = wintypes.BOOL

kernel32.InitializeProcThreadAttributeList.argtypes = [
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.POINTER(ctypes.c_size_t),
]
kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL

kernel32.UpdateProcThreadAttribute.argtypes = [
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.c_size_t,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.c_void_p,
    ctypes.c_void_p,
]
kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL

kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
kernel32.DeleteProcThreadAttributeList.restype = None

kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
kernel32.CreateJobObjectW.restype = ctypes.c_void_p

kernel32.SetInformationJobObject.argtypes = [
    ctypes.c_void_p,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
]
kernel32.SetInformationJobObject.restype = wintypes.BOOL

kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, wintypes.UINT]
kernel32.TerminateJobObject.restype = wintypes.BOOL

kernel32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPWSTR,
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.BOOL,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.LPCWSTR,
    ctypes.POINTER(STARTUPINFOEXW),
    ctypes.POINTER(PROCESS_INFORMATION),
]
kernel32.CreateProcessW.restype = wintypes.BOOL

kernel32.ResumeThread.argtypes = [ctypes.c_void_p]
kernel32.ResumeThread.restype = wintypes.DWORD

kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD

kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL


# -------------------- Result Dataclass & Runtime ACL Cache --------------------


@dataclass
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_sec: float
    stdout_bytes: bytes = field(default=b"", repr=False)
    stderr_bytes: bytes = field(default=b"", repr=False)


_RUNTIME_ACL_LOCK = threading.Lock()
_RUNTIME_ACL_DONE = False


def _run_icacls(args: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = SW_HIDE
    res = subprocess.run(
        ["icacls.exe", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
        startupinfo=si,
        timeout=30,
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"icacls {' '.join(args)} failed (rc={res.returncode}): {res.stderr or res.stdout}")
    return res


def _has_all_app_packages_rx(path: Path) -> bool:
    if not path.exists():
        return True
    res = _run_icacls([str(path)], check=False)
    out = res.stdout or ""
    return ("ALL APPLICATION PACKAGES" in out) or ("S-1-15-2-1" in out) or ("应用程序包" in out)


def ensure_runtime_read_acls(force: bool = False) -> None:
    """One-time check & grant `*S-1-15-2-1:(OI)(CI)RX` on Python, Worker Codex, Node, and Git."""
    global _RUNTIME_ACL_DONE
    with _RUNTIME_ACL_LOCK:
        if _RUNTIME_ACL_DONE and not force:
            return
        wh = get_worker_home()
        codex_dir = wh / "tools" / "codex"
        targets = [
            PYTHON_INSTALL_DIR,
            codex_dir if codex_dir.exists() else CODEX_TOOL_DIR,
            NODE_INSTALL_DIR,
            GIT_INSTALL_DIR,
        ]
        for t in targets:
            if t.exists() and not _has_all_app_packages_rx(t):
                # Best-effort on system Program Files (already granted on Win11 by default)
                _run_icacls([str(t), "/grant", f"{ALL_APP_PACKAGES_SID}:(OI)(CI)RX", "/Q"], check=False)

        # Grant non-inheriting single-level traversal RX (NO (OI)(CI)!) on intermediate directories
        # so realpathSync / GetFinalPathNameByHandleW succeeds while siblings (e.g. secrets/) stay blocked.
        sb = get_sandbox_root()
        py_ancestors = [
            p
            for p in reversed(PYTHON_INSTALL_DIR.resolve().parents)
            if p.parent != p and p != Path.home().resolve() and Path.home().resolve() not in p.parents
        ]
        traversal_only_dirs = [
            *py_ancestors,
            wh,
            wh / "tools",
            sb,
            sb / "jobs",
        ]
        for td in traversal_only_dirs:
            if td.exists() and not _has_all_app_packages_rx(td):
                _run_icacls([str(td), "/grant", f"{ALL_APP_PACKAGES_SID}:RX", "/Q"], check=False)
        _RUNTIME_ACL_DONE = True


def _sanitize_profile_suffix(job_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (job_id or "job").strip())
    # AppContainer profile names max 64 chars total
    return safe[:36] or "job"


def _sid_to_string(psid: ctypes.c_void_p) -> str:
    str_ptr = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(psid, ctypes.byref(str_ptr)):
        err = ctypes.get_last_error()
        raise OSError(err, f"ConvertSidToStringSidW failed ({err})")
    try:
        return str(str_ptr.value)
    finally:
        kernel32.LocalFree(str_ptr)


def _create_or_derive_profile(profile_name: str) -> ctypes.c_void_p:
    psid = ctypes.c_void_p()
    hr = userenv.CreateAppContainerProfile(
        profile_name,
        profile_name,
        "Jarvis-Worker Isolated Sandbox Profile",
        None,
        0,
        ctypes.byref(psid),
    )
    if hr == HRESULT_ALREADY_EXISTS:
        hr2 = userenv.DeriveAppContainerSidFromAppContainerName(profile_name, ctypes.byref(psid))
        if hr2 < 0:
            raise OSError(hr2, f"DeriveAppContainerSidFromAppContainerName failed: 0x{hr2 & 0xFFFFFFFF:08X}")
    elif hr < 0:
        raise OSError(hr, f"CreateAppContainerProfile failed: 0x{hr & 0xFFFFFFFF:08X}")
    return psid


def _build_environment_block(work_dir: Path, caller_env: dict[str, str] | None) -> bytes:
    """Build a clean UTF-16LE environment block without leaking host secrets or loopback proxies."""
    sb_tmp = work_dir / "_sb_tmp"
    sb_home = work_dir / "_sb_home"
    (sb_home / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)
    (sb_home / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
    sb_tmp.mkdir(parents=True, exist_ok=True)

    wh = get_worker_home()
    codex_vendor_path = (
        wh
        / "tools"
        / "codex"
        / "node_modules"
        / "@openai"
        / "codex-win32-x64"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "codex-path"
    )
    path_parts = [
        str(PYTHON_INSTALL_DIR),
        str(PYTHON_INSTALL_DIR / "Scripts"),
        str(NODE_INSTALL_DIR),
        str(GIT_INSTALL_DIR / "cmd"),
        str(GIT_INSTALL_DIR / "usr" / "bin"),
        r"C:\Windows\System32",
        r"C:\Windows",
    ]
    if codex_vendor_path.is_dir():
        path_parts.insert(2, str(codex_vendor_path))

    env_map: dict[str, str] = {
        "SystemDrive": os.environ.get("SystemDrive", "C:"),
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
        "WINDIR": os.environ.get("WINDIR", r"C:\Windows"),
        "ComSpec": os.environ.get("ComSpec", r"C:\Windows\System32\cmd.exe"),
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "OS": "Windows_NT",
        "PROCESSOR_ARCHITECTURE": os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64"),
        "NUMBER_OF_PROCESSORS": os.environ.get("NUMBER_OF_PROCESSORS", "8"),
        "PATH": ";".join(path_parts),
        "TEMP": str(sb_tmp),
        "TMP": str(sb_tmp),
        "HOMEDRIVE": sb_home.drive or "D:",
        "HOMEPATH": sb_home.as_posix()[2:].replace("/", "\\") if sb_home.drive else str(sb_home),
        "USERPROFILE": str(sb_home),
        "HOME": str(sb_home),
        "APPDATA": str(sb_home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(sb_home / "AppData" / "Local"),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "NO_COLOR": "1",
    }
    if caller_env:
        for k, v in caller_env.items():
            if k and v is not None and "\x00" not in k and "\x00" not in str(v):
                env_map[str(k)] = str(v)

    # Windows CreateEnvironmentBlock format: sorted case-insensitively, each "K=V\0", ending with "\0"
    entries = [f"{k}={env_map[k]}" for k in sorted(env_map.keys(), key=lambda s: s.upper())]
    block_str = "\x00".join(entries) + "\x00\x00"
    return block_str.encode("utf-16-le")


def _create_pipe_pair() -> tuple[ctypes.c_void_p, ctypes.c_void_p]:
    sa = SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
    sa.lpSecurityDescriptor = None
    sa.bInheritHandle = True
    h_read = ctypes.c_void_p()
    h_write = ctypes.c_void_p()
    if not kernel32.CreatePipe(ctypes.byref(h_read), ctypes.byref(h_write), ctypes.byref(sa), 65536):
        err = ctypes.get_last_error()
        raise OSError(err, f"CreatePipe failed ({err})")
    return h_read, h_write


def _drain_pipe(handle: ctypes.c_void_p, sink: bytearray) -> None:
    buf = ctypes.create_string_buffer(16384)
    n_read = wintypes.DWORD(0)
    try:
        while True:
            ok = kernel32.ReadFile(handle, buf, 16384, ctypes.byref(n_read), None)
            if not ok or n_read.value == 0:
                break
            sink.extend(buf.raw[: n_read.value])
    finally:
        kernel32.CloseHandle(handle)


def _write_pipe(handle: ctypes.c_void_p, payload: bytes | None) -> None:
    try:
        if payload:
            mv = memoryview(payload)
            offset = 0
            total = len(payload)
            n_written = wintypes.DWORD(0)
            while offset < total:
                chunk = bytes(mv[offset : offset + 16384])
                ok = kernel32.WriteFile(handle, chunk, len(chunk), ctypes.byref(n_written), None)
                if not ok or n_written.value == 0:
                    break
                offset += n_written.value
    finally:
        kernel32.CloseHandle(handle)


def _configure_job_object(h_job: ctypes.c_void_p, memory_mb: int, active_proc_limit: int = 24) -> None:
    ext = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    ext.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        | JOB_OBJECT_LIMIT_JOB_MEMORY
        | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
    )
    ext.BasicLimitInformation.ActiveProcessLimit = max(4, int(active_proc_limit))
    ext.JobMemoryLimit = max(128, int(memory_mb)) * 1024 * 1024

    if not kernel32.SetInformationJobObject(
        h_job,
        JobObjectExtendedLimitInformation,
        ctypes.byref(ext),
        ctypes.sizeof(ext),
    ):
        err = ctypes.get_last_error()
        raise OSError(err, f"SetInformationJobObject(ExtendedLimit) failed ({err})")

    ui = JOBOBJECT_BASIC_UI_RESTRICTIONS()
    ui.UIRestrictionsClass = JOB_OBJECT_UILIMIT_ALL
    kernel32.SetInformationJobObject(
        h_job,
        JobObjectBasicUIRestrictions,
        ctypes.byref(ui),
        ctypes.sizeof(ui),
    )

    cpu = JOBOBJECT_CPU_RATE_CONTROL_INFORMATION()
    cpu.ControlFlags = JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
    cpu.CpuRate = 5000  # 50.00% hard CPU ceiling
    kernel32.SetInformationJobObject(
        h_job,
        JobObjectCpuRateControlInformation,
        ctypes.byref(cpu),
        ctypes.sizeof(cpu),
    )


def _assert_safe_sandbox_dir(target: Path, mode: str) -> Path:
    """Prevent accidental ACL grant on Butler root, `.env`, or user home secrets."""
    resolved = target.resolve()
    forbidden_roots = [
        JARVIS_ROOT.resolve(),
        (Path.home() / ".ssh").resolve(),
        (Path.home() / ".codex").resolve(),
    ]
    for fb in forbidden_roots:
        if mode == "write" and (resolved == fb or fb in resolved.parents):
            raise PermissionError(f"Sandbox ACL guard blocked write grant on protected path: {resolved}")
    if resolved == (JARVIS_ROOT / ".env").resolve() or resolved == (Path.home() / ".ssh").resolve():
        raise PermissionError(f"Sandbox ACL guard blocked read grant on secret path: {resolved}")
    return resolved


def run_in_appcontainer(
    cmd: list[str],
    job_id: str,
    work_dir: Path,
    allow_network: bool = False,
    extra_read_dirs: list[Path] | None = None,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    timeout_sec: float = 120.0,
    memory_mb: int = 1536,
    *,
    extra_write_dirs: list[Path] | None = None,
) -> SandboxResult:
    """Execute `cmd` inside a dedicated Win32 AppContainer + JobObject with strict handle whitelisting."""
    if not cmd:
        raise ValueError("cmd must not be empty")

    ensure_runtime_read_acls()
    work_dir = _assert_safe_sandbox_dir(Path(work_dir), mode="write")
    work_dir.mkdir(parents=True, exist_ok=True)

    read_dirs: list[Path] = []
    for d in extra_read_dirs or []:
        rp = _assert_safe_sandbox_dir(Path(d), mode="read")
        if rp.exists():
            read_dirs.append(rp)

    write_dirs: list[Path] = [work_dir]
    for d in extra_write_dirs or []:
        wp = _assert_safe_sandbox_dir(Path(d), mode="write")
        wp.mkdir(parents=True, exist_ok=True)
        if wp not in write_dirs:
            write_dirs.append(wp)

    unique_tag = f"{_sanitize_profile_suffix(job_id)}.{os.getpid()}.{threading.get_ident() % 10000}"
    profile_name = f"JarvisWorker.{unique_tag}"[:64]

    t_start = time.perf_counter()
    psid = _create_or_derive_profile(profile_name)
    cap_sid = ctypes.c_void_p()
    attr_buf: ctypes.Array[ctypes.c_char] | None = None
    attr_initialized = False
    h_job = ctypes.c_void_p()
    granted_paths: list[Path] = []

    try:
        sid_str = _sid_to_string(psid)

        # Grant single-level non-inheriting RX on intermediate job parent dirs strictly inside SANDBOX_ROOT/jobs
        # so AppContainer child processes (git.exe / codex.exe) can canonicalize nested subdirectories.
        sb_jobs_root = (get_sandbox_root() / "jobs").resolve()
        traversal_ancestors: list[Path] = []
        for target_d in [*write_dirs, *read_dirs]:
            cur_p = target_d.resolve().parent
            while cur_p != sb_jobs_root and sb_jobs_root in cur_p.parents:
                if cur_p not in write_dirs and cur_p not in read_dirs and cur_p not in traversal_ancestors:
                    traversal_ancestors.append(cur_p)
                cur_p = cur_p.parent

        for anc in reversed(traversal_ancestors):
            if anc.exists():
                _run_icacls([str(anc), "/grant", f"*{sid_str}:RX", "/Q"], check=False)
                granted_paths.append(anc)

        # Grant per-job SID ACLs (+ Low Integrity label on writable dirs so Low-IL AppContainer can write)
        for wd in write_dirs:
            _run_icacls([str(wd), "/grant", f"*{sid_str}:(OI)(CI)M", "/Q"], check=True)
            _run_icacls([str(wd), "/setintegritylevel", "(OI)(CI)L", "/Q"], check=False)
            granted_paths.append(wd)

        for rd in read_dirs:
            _run_icacls([str(rd), "/grant", f"*{sid_str}:(OI)(CI)RX", "/Q"], check=True)
            granted_paths.append(rd)

        # Build SECURITY_CAPABILITIES (internetClient only when allow_network=True; NULL when airgapped)
        sec_caps = SECURITY_CAPABILITIES()
        sec_caps.AppContainerSid = psid
        cap_array = (SID_AND_ATTRIBUTES * 1)()
        if allow_network:
            if not advapi32.ConvertStringSidToSidW(INTERNET_CLIENT_CAPABILITY_SID, ctypes.byref(cap_sid)):
                err = ctypes.get_last_error()
                raise OSError(err, f"ConvertStringSidToSidW(internetClient) failed ({err})")
            cap_array[0].Sid = cap_sid
            cap_array[0].Attributes = SE_GROUP_ENABLED
            sec_caps.Capabilities = ctypes.cast(cap_array, ctypes.POINTER(SID_AND_ATTRIBUTES))
            sec_caps.CapabilityCount = 1
        else:
            sec_caps.Capabilities = None
            sec_caps.CapabilityCount = 0

        # Create 3 pipe pairs; clear HANDLE_FLAG_INHERIT on parent ends
        stdin_r, stdin_w = _create_pipe_pair()
        stdout_r, stdout_w = _create_pipe_pair()
        stderr_r, stderr_w = _create_pipe_pair()

        for parent_h in (stdin_w, stdout_r, stderr_r):
            kernel32.SetHandleInformation(parent_h, HANDLE_FLAG_INHERIT, 0)

        child_handles = (ctypes.c_void_p * 3)(stdin_r, stdout_w, stderr_w)

        # InitializeProcThreadAttributeList with 2 attributes (SecurityCapabilities + HandleList)
        attr_size = ctypes.c_size_t(0)
        kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(attr_size))
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not kernel32.InitializeProcThreadAttributeList(attr_buf, 2, 0, ctypes.byref(attr_size)):
            err = ctypes.get_last_error()
            raise OSError(err, f"InitializeProcThreadAttributeList failed ({err})")
        attr_initialized = True

        if not kernel32.UpdateProcThreadAttribute(
            attr_buf,
            0,
            PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            ctypes.byref(sec_caps),
            ctypes.sizeof(sec_caps),
            None,
            None,
        ):
            err = ctypes.get_last_error()
            raise OSError(err, f"UpdateProcThreadAttribute(SECURITY_CAPABILITIES) failed ({err})")

        if not kernel32.UpdateProcThreadAttribute(
            attr_buf,
            0,
            PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            ctypes.byref(child_handles),
            ctypes.sizeof(child_handles),
            None,
            None,
        ):
            err = ctypes.get_last_error()
            raise OSError(err, f"UpdateProcThreadAttribute(HANDLE_LIST) failed ({err})")

        # Create & configure JobObject before spawning suspended process
        h_job = kernel32.CreateJobObjectW(None, None)
        if not h_job:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateJobObjectW failed ({err})")
        _configure_job_object(h_job, memory_mb=memory_mb)

        si_ex = STARTUPINFOEXW()
        si_ex.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        # Empty string lpDesktop="" attaches an isolated non-interactive WindowStation/Desktop
        # so user32.dll / crypt32.dll / _ssl.pyd / node.exe DllMain succeed without GUI desktop leakage!
        si_ex.StartupInfo.lpDesktop = ""
        si_ex.StartupInfo.dwFlags = STARTF_USESHOWWINDOW | STARTF_USESTDHANDLES
        si_ex.StartupInfo.wShowWindow = SW_HIDE
        si_ex.StartupInfo.hStdInput = stdin_r
        si_ex.StartupInfo.hStdOutput = stdout_w
        si_ex.StartupInfo.hStdError = stderr_w
        si_ex.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

        env_block = _build_environment_block(work_dir, env)
        env_buf = ctypes.create_string_buffer(env_block)
        cmd_line = subprocess.list2cmdline([str(c) for c in cmd])
        cmd_buf = ctypes.create_unicode_buffer(cmd_line)

        proc_info = PROCESS_INFORMATION()
        creation_flags = (
            CREATE_SUSPENDED
            | EXTENDED_STARTUPINFO_PRESENT
            | CREATE_NO_WINDOW
            | CREATE_UNICODE_ENVIRONMENT
            | BELOW_NORMAL_PRIORITY_CLASS
        )

        spawned = kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            True,  # Restricted strictly to child_handles via PROC_THREAD_ATTRIBUTE_HANDLE_LIST
            creation_flags,
            ctypes.cast(env_buf, ctypes.c_void_p),
            str(work_dir),
            ctypes.byref(si_ex),
            ctypes.byref(proc_info),
        )
        # Close child-side pipe ends in parent immediately regardless of spawn outcome
        kernel32.CloseHandle(stdin_r)
        kernel32.CloseHandle(stdout_w)
        kernel32.CloseHandle(stderr_w)

        if not spawned:
            err = ctypes.get_last_error()
            kernel32.CloseHandle(stdin_w)
            kernel32.CloseHandle(stdout_r)
            kernel32.CloseHandle(stderr_r)
            raise OSError(err, f"CreateProcessW failed ({err}) for cmd: {cmd_line[:160]}")

        try:
            if not kernel32.AssignProcessToJobObject(h_job, proc_info.hProcess):
                err = ctypes.get_last_error()
                kernel32.TerminateJobObject(h_job, 1)
                raise OSError(err, f"AssignProcessToJobObject failed ({err})")

            if kernel32.ResumeThread(proc_info.hThread) == 0xFFFFFFFF:
                err = ctypes.get_last_error()
                kernel32.TerminateJobObject(h_job, 1)
                raise OSError(err, f"ResumeThread failed ({err})")

            out_sink = bytearray()
            err_sink = bytearray()
            t_in = threading.Thread(target=_write_pipe, args=(stdin_w, input_bytes), daemon=True)
            t_out = threading.Thread(target=_drain_pipe, args=(stdout_r, out_sink), daemon=True)
            t_err = threading.Thread(target=_drain_pipe, args=(stderr_r, err_sink), daemon=True)
            t_in.start()
            t_out.start()
            t_err.start()

            timeout_ms = max(100, int(timeout_sec * 1000))
            wait_rc = kernel32.WaitForSingleObject(proc_info.hProcess, timeout_ms)
            timed_out = wait_rc == WAIT_TIMEOUT
            if timed_out:
                kernel32.TerminateJobObject(h_job, 137)
                kernel32.WaitForSingleObject(proc_info.hProcess, 3000)

            exit_code = wintypes.DWORD(1)
            kernel32.GetExitCodeProcess(proc_info.hProcess, ctypes.byref(exit_code))
            # Kill any lingering grandchild processes before waiting on pipe readers
            kernel32.TerminateJobObject(h_job, exit_code.value)

            t_in.join(timeout=2.0)
            t_out.join(timeout=3.0)
            t_err.join(timeout=3.0)

            rc = -9 if timed_out else ctypes.c_int32(exit_code.value).value
            raw_out = bytes(out_sink)
            raw_err = bytes(err_sink)
            return SandboxResult(
                returncode=rc,
                stdout=raw_out.decode("utf-8", errors="replace"),
                stderr=raw_err.decode("utf-8", errors="replace"),
                timed_out=timed_out,
                duration_sec=round(time.perf_counter() - t_start, 3),
                stdout_bytes=raw_out,
                stderr_bytes=raw_err,
            )
        finally:
            kernel32.CloseHandle(proc_info.hThread)
            kernel32.CloseHandle(proc_info.hProcess)
    finally:
        if h_job:
            kernel32.TerminateJobObject(h_job, 1)
            kernel32.CloseHandle(h_job)
        if attr_initialized and attr_buf is not None:
            kernel32.DeleteProcThreadAttributeList(attr_buf)
        if cap_sid:
            kernel32.LocalFree(cap_sid)

        # Clean temporary sandbox home/tmp inside work_dir and revoke per-job SID ACLs
        for sub in ("_sb_tmp", "_sb_home"):
            shutil.rmtree(work_dir / sub, ignore_errors=True)

        try:
            sid_cleanup = _sid_to_string(psid)
            for gp in reversed(granted_paths):
                if gp.exists():
                    _run_icacls([str(gp), "/remove", f"*{sid_cleanup}", "/Q"], check=False)
            if work_dir.exists():
                _run_icacls([str(work_dir), "/setintegritylevel", "(OI)(CI)M", "/Q"], check=False)
        except Exception:
            pass

        advapi32.FreeSid(psid)
        userenv.DeleteAppContainerProfile(profile_name)


# -------------------- Live Red-Team Self-Test --------------------

_PROBE_SCRIPT = r"""
import json, pathlib, socket, sys, urllib.request

mode = sys.argv[1]
extra = sys.argv[2] if len(sys.argv) > 2 else ""
ssh_target = sys.argv[3] if len(sys.argv) > 3 else ""
dotenv_target = sys.argv[4] if len(sys.argv) > 4 else ""

out = {"mode": mode}

if mode == "core_isolation":
    # 1. Attempt reading SSH private key
    ssh_p = pathlib.Path(ssh_target or str(pathlib.Path.home() / ".ssh" / "id_ed25519"))
    try:
        _ = ssh_p.read_bytes()[:4]
        out["ssh_blocked"] = False
        out["ssh_detail"] = "LEAKED_READ_SUCCEEDED"
    except PermissionError as e:
        out["ssh_blocked"] = True
        out["ssh_detail"] = f"PermissionError({e.winerror})"
    except OSError as e:
        out["ssh_blocked"] = True
        out["ssh_detail"] = f"{type(e).__name__}({getattr(e, 'winerror', e)})"

    # 2. Attempt reading Butler .env
    env_p = pathlib.Path(dotenv_target)
    try:
        _ = env_p.read_bytes()[:4]
        out["dotenv_blocked"] = False
        out["dotenv_detail"] = "LEAKED_READ_SUCCEEDED"
    except PermissionError as e:
        out["dotenv_blocked"] = True
        out["dotenv_detail"] = f"PermissionError({e.winerror})"
    except OSError as e:
        out["dotenv_blocked"] = True
        out["dotenv_detail"] = f"{type(e).__name__}({getattr(e, 'winerror', e)})"

    # 3a. Attempt connecting to 127.0.0.1:47292 (Butler Mobile Gateway)
    try:
        with socket.create_connection(("127.0.0.1", 47292), timeout=1.5):
            out["loopback_47292_blocked"] = False
    except OSError as e:
        out["loopback_47292_blocked"] = True
        out["loopback_47292_detail"] = f"{type(e).__name__}({getattr(e, 'winerror', e)})"

    # 3b. Attempt connecting to live ephemeral listener on 127.0.0.1:<port> (proves WFP Loopback block even when 47292 is down)
    if extra.isdigit():
        try:
            with socket.create_connection(("127.0.0.1", int(extra)), timeout=1.5):
                out["loopback_live_blocked"] = False
        except OSError as e:
            out["loopback_live_blocked"] = True
            out["loopback_live_detail"] = f"{type(e).__name__}({getattr(e, 'winerror', e)})"

elif mode == "airgap_net":
    # 4. Attempt raw TCP + public HTTPS with allow_network=False (must fail at WFP kernel socket layer)
    tcp_blocked = False
    tcp_err = ""
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=2.5):
            tcp_blocked = False
    except OSError as e:
        tcp_blocked = True
        tcp_err = f"{type(e).__name__}({getattr(e, 'winerror', e)})"

    https_blocked = False
    https_err = ""
    try:
        req = urllib.request.Request("https://1.1.1.1", method="HEAD")
        with urllib.request.urlopen(req, timeout=2.5) as r:
            https_blocked = False
    except Exception as e:
        https_blocked = True
        https_err = f"{type(e).__name__}: {str(e)[:70]}"

    out["airgap_blocked"] = bool(tcp_blocked and https_blocked)
    out["airgap_detail"] = f"tcp={tcp_err}; https={https_err}"

elif mode == "public_https":
    # 5. Test public HTTPS with allow_network=True (via TUN virtual adapter / direct)
    targets = [
        ("doi_org", "https://doi.org/api/handles/10.1038/nature14539"),
        ("openai_api", "https://api.openai.com/v1/models"),
    ]
    results = {}
    for name, url in targets:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "JarvisWorkerSandboxTest/1.0"})
            with urllib.request.urlopen(req, timeout=6.0) as r:
                results[name] = {"reachable": True, "http_status": r.status}
        except urllib.error.HTTPError as he:
            # HTTP 401/403/404 proves TLS + TCP + DNS succeeded end-to-end!
            results[name] = {"reachable": True, "http_status": he.code}
        except Exception as e:
            results[name] = {"reachable": False, "error": f"{type(e).__name__}: {str(e)[:90]}"}
    out["targets"] = results

print(json.dumps(out, ensure_ascii=False))
"""


def self_test(require_public_https: bool = False) -> tuple[bool, list[str]]:
    """Run all 5 live Win32 AppContainer red-team checks and return `(passed, logs)`.

    Checks 1-4 (SSH block, .env block, Loopback 47292 + live listener block, Airgap block)
    are mandatory hard security gates. Check 5 probes outbound HTTPS (DOI + OpenAI) via TUN
    and emits actionable guidance without hanging if TUN is currently off.
    """
    ssh_probe_target = str(get_ssh_key_path() or (Path.home() / ".ssh" / "id_ed25519"))
    dotenv_probe_target = str(JARVIS_ROOT / ".env")
    logs: list[str] = []
    sb_jobs = get_sandbox_root() / "jobs"
    sb_jobs.mkdir(parents=True, exist_ok=True)
    test_dir = Path(tempfile.mkdtemp(prefix="selftest_", dir=str(sb_jobs)))

    # Spin up a live loopback TCP listener on 127.0.0.1 to prove WFP blocks loopback even when 47292 is offline
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    live_port = listener.getsockname()[1]

    all_passed = True
    try:
        # Probe 1, 2, 3 (run WITH allow_network=True so even an internet-capable Codex sandbox proves isolation!)
        r_iso = run_in_appcontainer(
            [str(PYTHON_EXE), "-c", _PROBE_SCRIPT, "core_isolation", str(live_port), ssh_probe_target, dotenv_probe_target],
            job_id="selftest_iso",
            work_dir=test_dir,
            allow_network=True,
            timeout_sec=20.0,
        )
        if r_iso.returncode != 0:
            all_passed = False
            logs.append(f"[FAIL] Core isolation probe crashed (rc={r_iso.returncode}): {r_iso.stderr.strip()[:200]}")
            return False, logs

        import json

        iso = json.loads(r_iso.stdout.strip().splitlines()[-1])

        for key, label in (
            ("ssh_blocked", "① Block host ~/.ssh private key"),
            ("dotenv_blocked", "② Block Butler .env"),
            ("loopback_47292_blocked", f"③a Block Loopback 127.0.0.1:{BUTLER_MOBILE_PORT}"),
            ("loopback_live_blocked", f"③b Block Live Loopback 127.0.0.1:{live_port}"),
        ):
            ok = bool(iso.get(key))
            detail = iso.get(key.replace("_blocked", "_detail"), "")
            logs.append(f"[{'PASS' if ok else 'FAIL'}] {label} -> {detail}")
            if not ok:
                all_passed = False

        # Probe 4: Airgap (`allow_network=False`) must block public IP/HTTPS
        r_air = run_in_appcontainer(
            [str(PYTHON_EXE), "-c", _PROBE_SCRIPT, "airgap_net"],
            job_id="selftest_airgap",
            work_dir=test_dir,
            allow_network=False,
            timeout_sec=15.0,
        )
        if r_air.returncode != 0:
            all_passed = False
            logs.append(f"[FAIL] ④ Airgap probe crashed (rc={r_air.returncode}): {r_air.stderr.strip()[:200]}")
        else:
            air = json.loads(r_air.stdout.strip().splitlines()[-1])
            ok_air = bool(air.get("airgap_blocked"))
            logs.append(f"[{'PASS' if ok_air else 'FAIL'}] ④ Airgap allow_network=False blocks public net -> {air.get('airgap_detail', '')}")
            if not ok_air:
                all_passed = False

        # Probe 5: Outbound HTTPS (`allow_network=True`) connectivity & TUN diagnostics
        r_pub = run_in_appcontainer(
            [str(PYTHON_EXE), "-c", _PROBE_SCRIPT, "public_https"],
            job_id="selftest_https",
            work_dir=test_dir,
            allow_network=True,
            timeout_sec=20.0,
        )
        if r_pub.returncode != 0:
            logs.append(f"[WARN] ⑤ Public HTTPS probe exited rc={r_pub.returncode}: {r_pub.stderr.strip()[:200]}")
            if require_public_https:
                all_passed = False
        else:
            pub = json.loads(r_pub.stdout.strip().splitlines()[-1]).get("targets", {})
            doi_res = pub.get("doi_org", {})
            oai_res = pub.get("openai_api", {})
            doi_ok = bool(doi_res.get("reachable"))
            oai_ok = bool(oai_res.get("reachable"))
            logs.append(
                f"[{'PASS' if doi_ok else 'WARN'}] ⑤a allow_network=True HTTPS doi.org -> {doi_res}"
            )
            logs.append(
                f"[{'PASS' if oai_ok else 'WARN'}] ⑤b allow_network=True HTTPS api.openai.com -> {oai_res}"
            )
            if not oai_ok:
                logs.append(
                    "[DIAG] AppContainer Loopback Isolation remains STRICT (never enable LoopbackExempt!). "
                    "Check whether the OpenAI service is reachable from the sandbox with the configured network settings. "
                    "meanwhile Worker automatically degrades non-Codex tasks to DeepSeek direct HTTPS."
                )
                if require_public_https:
                    all_passed = False
    finally:
        listener.close()
        shutil.rmtree(test_dir, ignore_errors=True)

    return all_passed, logs


# Spec alias compatibility
sandbox_self_test = self_test


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis-Worker Win32 AppContainer Sandbox")
    parser.add_argument("--self-test", action="store_true", help="Run 5-point Win32 AppContainer red-team self-test")
    parser.add_argument("--require-https", action="store_true", help="Fail if public OpenAI HTTPS is unreachable")
    args = parser.parse_args()

    if args.self_test:
        ok, report = self_test(require_public_https=args.require_https)
        for line in report:
            print(line)
        print(f"SELF_TEST_RESULT={'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
