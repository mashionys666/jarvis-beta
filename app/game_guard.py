"""Jarvis Windows 游戏全屏零打扰护盾 (Game Guard) 与 agy 认证熔断保护器。

核心职责：
1. 纯 ctypes 零子进程游戏/独占全屏检测 (<1ms, 0% CPU)：
   - SHQueryUserNotificationState 检测 D3D 独占全屏 (3) 与演示模式 (4)，严格忽略普通最大化窗口 QUNS_BUSY (2)；
   - CreateToolhelp32Snapshot 进程快照扫描主流实战游戏进程（如 league of legends.exe 等，不误拦大厅）。
2. agy.exe 浏览器弹窗物理阻断与持久化认证熔断器 (logs/.agy_auth_state.json)：
   - 注入 AGY_CLI_DISABLE_AUTO_UPDATE=1 禁用后台 246MB 自更新进程；
   - 在 PATH 最前注入 logs/.headless_bin/rundll32.exe 哑桩，从内核层物理阻断 rundll32 url.dll,FileProtocolHandler 拉起 Chrome 抢夺全屏焦点；
   - 流式监控 stdout/stderr，一旦检出 OAuth 登录等待提示立即 <50ms 强杀进程并写入熔断状态文件，直到用户执行 agy login 更新凭据时间戳后自动恢复。
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.cli_stream import CliResult, drain_cli_process
from app.subscription_signals import FailureSignal, SubscriptionRejected, reject_before_work
from core import proc as jarvis_proc
from core.agy_quota import is_agy_quota_429
from core.isolation_guard import WinJobProcessGuard
from core.paths import installed_state_dir

ROOT_DIR = Path(__file__).resolve().parent.parent
LOGS_DIR = installed_state_dir(ROOT_DIR) / "logs"
AGY_AUTH_STATE_FILE = LOGS_DIR / ".agy_auth_state.json"
HEADLESS_BIN_DIR = LOGS_DIR / ".headless_bin"

CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
SUBPROCESS_FLAGS = CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS

# Windows SHQueryUserNotificationState 枚举（严禁拦截 QUNS_BUSY=2，普通最大化浏览器/IDE 均返回 2）
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4

# 实战游戏进程名集合（全小写；仅含实际对局引擎进程，不含纯桌面启动器大厅）
KNOWN_GAME_EXES: frozenset[str] = frozenset(
    {
        "league of legends.exe",
        "valorant-win64-shipping.exe",
        "cs2.exe",
        "dota2.exe",
        "overwatch.exe",
        "ow2.exe",
        "r5apex.exe",
        "tslgame.exe",
        "naraka.exe",
        "b1-win64-shipping.exe",
        "eldenring.exe",
        "cyberpunk2077.exe",
        "genshinimpact.exe",
        "yuanshen.exe",
        "starrail.exe",
        "client-win64-shipping.exe",
        "deltaforceclient-win64-shipping.exe",
    }
)

AGY_AUTH_FAIL_RE = re.compile(
    r"(?:waiting\s+for\s+authentication|"
    r"please\s+visit\s+the\s+url\s+to\s+log\s+in|"
    r"authentication\s+required|"
    r"authentication\s+failed|"
    r"not\s+logged\s+into\s+antigravity|"
    r"run\s+['\"]?agy(?:\.exe)?\s+login['\"]?\s+to\s+log\s+in|"
    r"accounts\.google\.com/o/oauth2/auth)",
    re.IGNORECASE,
)

AGY_REAUTH_HINT = "Antigravity 需要重新登录。请打开 agy 或在会话中输入 /login 重新授权。"

COMMON_LOCAL_PROXY_PORTS: tuple[int, ...] = (7890, 7897, 7891, 10809, 10808, 2080)
DEFAULT_NO_PROXY = "localhost,127.0.0.1,::1"


class GameGuardActiveError(RuntimeError):
    """当前处于全屏游戏/演示模式，禁止拉起任何本地 CLI 子进程。"""


class AgyAuthCircuitOpenError(RuntimeError):
    """本机 agy 登录态已过期或处于熔断保护期，禁止拉起 agy.exe。"""


class AgyAuthRejected(AgyAuthCircuitOpenError, SubscriptionRejected):
    """Authentication prevented submission or the CLI explicitly refused it."""


class AgyOfflineError(RuntimeError):
    """Google OAuth 端点暂不可达时跳过 agy.exe，避免将 10s 刷新超时误判为登录失效。"""


def hidden_startupinfo() -> subprocess.STARTUPINFO | None:
    """构造 Windows 零窗口隐藏 STARTUPINFO（非 Windows 返回 None）。"""
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


def win_subprocess_kwargs(*, below_normal: bool = False) -> dict[str, Any]:
    """统一生成跨平台安全的隐藏子进程参数字典（Windows 注入 CREATE_NO_WINDOW + SW_HIDE）。"""
    if sys.platform != "win32":
        return {}
    flags = SUBPROCESS_FLAGS if below_normal else CREATE_NO_WINDOW
    return {
        "creationflags": flags,
        "startupinfo": hidden_startupinfo(),
    }


# ---------------------------------------------------------------------------
# 1. 纯 ctypes 硬件级零开销全屏与游戏检测 (<1ms, 0 子进程)
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    import ctypes.wintypes as _wt

    _TH32CS_SNAPPROCESS = 0x00000002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", _wt.DWORD),
            ("cntUsage", _wt.DWORD),
            ("th32ProcessID", _wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", _wt.DWORD),
            ("cntThreads", _wt.DWORD),
            ("th32ParentProcessID", _wt.DWORD),
            ("pcPriClassBase", _wt.LONG),
            ("dwFlags", _wt.DWORD),
            ("szExeFile", _wt.WCHAR * 260),
        ]

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", _wt.DWORD),
            ("Type", _wt.DWORD),
            ("TargetName", _wt.LPWSTR),
            ("Comment", _wt.LPWSTR),
            ("LastWritten", _wt.FILETIME),
            ("CredentialBlobSize", _wt.DWORD),
            ("CredentialBlob", ctypes.c_void_p),
            ("Persist", _wt.DWORD),
            ("AttributeCount", _wt.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", _wt.LPWSTR),
            ("UserName", _wt.LPWSTR),
        ]

    _PROCESS_TERMINATE = 0x0001
    _k32 = ctypes.windll.kernel32
    _k32.CreateToolhelp32Snapshot.argtypes = [_wt.DWORD, _wt.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = _wt.HANDLE
    _k32.Process32FirstW.argtypes = [_wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32FirstW.restype = _wt.BOOL
    _k32.Process32NextW.argtypes = [_wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32NextW.restype = _wt.BOOL
    _k32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _k32.OpenProcess.restype = _wt.HANDLE
    _k32.TerminateProcess.argtypes = [_wt.HANDLE, _wt.UINT]
    _k32.TerminateProcess.restype = _wt.BOOL
    _k32.CloseHandle.argtypes = [_wt.HANDLE]
    _k32.CloseHandle.restype = _wt.BOOL

    _shell32 = ctypes.windll.shell32
    _shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
    _shell32.SHQueryUserNotificationState.restype = ctypes.c_long

    _advapi32 = ctypes.windll.advapi32
    _advapi32.CredReadW.argtypes = [
        _wt.LPCWSTR,
        _wt.DWORD,
        _wt.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    _advapi32.CredReadW.restype = _wt.BOOL
    _advapi32.CredFree.argtypes = [ctypes.c_void_p]
    _advapi32.CredFree.restype = None

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", _wt.DWORD),
            ("PageFaultCount", _wt.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_VM_READ = 0x0010
    _rss_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _rss_k32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _rss_k32.OpenProcess.restype = _wt.HANDLE
    _rss_k32.CloseHandle.argtypes = [_wt.HANDLE]
    _rss_k32.CloseHandle.restype = _wt.BOOL
    _rss_get_mem = getattr(_rss_k32, "K32GetProcessMemoryInfo", None)
    if _rss_get_mem is None:
        try:
            _rss_psapi = ctypes.WinDLL("psapi", use_last_error=True)
            _rss_get_mem = getattr(_rss_psapi, "GetProcessMemoryInfo", None)
        except OSError:
            _rss_get_mem = None
    if _rss_get_mem is not None:
        _rss_get_mem.argtypes = [_wt.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), _wt.DWORD]
        _rss_get_mem.restype = _wt.BOOL


def get_process_rss_mb(pid: int | None) -> float | None:
    """Return process working-set RSS in MiB via Win32 ctypes, or None when unavailable."""
    if sys.platform != "win32" or not pid or int(pid) <= 0 or _rss_get_mem is None:
        return None
    for access in (_PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ, _PROCESS_QUERY_LIMITED_INFORMATION):
        handle = _rss_k32.OpenProcess(access, False, int(pid))
        if not handle:
            continue
        try:
            pmc = _PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            if _rss_get_mem(handle, ctypes.byref(pmc), pmc.cb):
                return round(pmc.WorkingSetSize / (1024 * 1024), 1)
        except Exception:
            return None
        finally:
            _rss_k32.CloseHandle(handle)
    return None


def _query_d3d_notification_state() -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, ""
    try:
        state = ctypes.c_int(0)
        hr = _shell32.SHQueryUserNotificationState(ctypes.byref(state))
        if hr == 0:
            if state.value == QUNS_RUNNING_D3D_FULL_SCREEN:
                return True, "d3d_fullscreen"
            if state.value == QUNS_PRESENTATION_MODE:
                return True, "presentation_mode"
    except Exception:
        pass
    return False, ""


_GAME_SCAN_CACHE_LOCK = threading.Lock()
_GAME_SCAN_CACHE_TS: float = 0.0
_GAME_SCAN_CACHE_VAL: tuple[bool, str] = (False, "")


def _scan_active_game_process(
    game_exes: frozenset[str] = KNOWN_GAME_EXES,
    *,
    cache_ttl_sec: float = 1.0,
) -> tuple[bool, str]:
    global _GAME_SCAN_CACHE_TS, _GAME_SCAN_CACHE_VAL
    if sys.platform != "win32":
        return False, ""
    now = time.monotonic()
    if cache_ttl_sec > 0.0 and game_exes is KNOWN_GAME_EXES and _GAME_SCAN_CACHE_TS > 0.0:
        if (now - _GAME_SCAN_CACHE_TS) < cache_ttl_sec:
            return _GAME_SCAN_CACHE_VAL

    res: tuple[bool, str] = (False, "")
    try:
        h_snap = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not h_snap or h_snap == _INVALID_HANDLE_VALUE:
            return False, ""
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            next_fn = _k32.Process32NextW
            pe_ref = ctypes.byref(pe)
            ok = _k32.Process32FirstW(h_snap, pe_ref)
            while ok:
                exe_low = pe.szExeFile.lower()
                if exe_low in game_exes:
                    res = (True, f"game_process:{exe_low}")
                    break
                ok = next_fn(h_snap, pe_ref)
        finally:
            _k32.CloseHandle(h_snap)
    except Exception:
        return False, ""

    if cache_ttl_sec > 0.0 and game_exes is KNOWN_GAME_EXES:
        with _GAME_SCAN_CACHE_LOCK:
            _GAME_SCAN_CACHE_TS = time.monotonic()
            _GAME_SCAN_CACHE_VAL = res
    return res


def kill_process_tree(root_pid: int | None) -> None:
    """纯 ctypes 零子进程递归强杀目标 PID 及其全部子孙进程（瞬间释放继承的匿名管道句柄，零黑框）。"""
    if not root_pid or root_pid <= 0:
        return
    if sys.platform != "win32":
        try:
            import signal

            os.kill(root_pid, signal.SIGKILL)
        except Exception:
            pass
        return

    children_map: dict[int, list[int]] = {}
    try:
        h_snap = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if h_snap and h_snap != _INVALID_HANDLE_VALUE:
            try:
                pe = _PROCESSENTRY32W()
                pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                ok = _k32.Process32FirstW(h_snap, ctypes.byref(pe))
                while ok:
                    children_map.setdefault(int(pe.th32ParentProcessID), []).append(int(pe.th32ProcessID))
                    ok = _k32.Process32NextW(h_snap, ctypes.byref(pe))
            finally:
                _k32.CloseHandle(h_snap)
    except Exception:
        pass

    to_kill: list[int] = []
    stack = [int(root_pid)]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        to_kill.append(cur)
        stack.extend(children_map.get(cur, ()))

    # 先杀子孙进程再杀根进程，防止管道句柄残留阻塞流读取
    for pid in reversed(to_kill):
        if pid == os.getpid():
            continue
        try:
            h_proc = _k32.OpenProcess(_PROCESS_TERMINATE, False, pid)
            if h_proc:
                try:
                    _k32.TerminateProcess(h_proc, 1)
                finally:
                    _k32.CloseHandle(h_proc)
        except Exception:
            pass


def is_fullscreen_or_game_active() -> tuple[bool, str]:
    """检测当前是否处于全屏游戏或演示态（纯 ctypes，<1ms，0 子进程）。"""
    if sys.platform != "win32":
        return False, ""
    fs_active, fs_reason = _query_d3d_notification_state()
    if fs_active:
        # 若同时存在明确的游戏进程名，附带进程名方便黑匣子溯源
        g_active, g_reason = _scan_active_game_process()
        if g_active:
            return True, f"{fs_reason}+{g_reason}"
        return True, fs_reason
    return _scan_active_game_process()


# ---------------------------------------------------------------------------
# 2. agy 浏览器弹窗物理阻断 + 共享持久化认证熔断器
# ---------------------------------------------------------------------------
_BREAKER_LOCK = threading.Lock()
_CACHED_STATE_MTIME: float = -1.0
_CACHED_STATE_DATA: dict[str, Any] = {}


def ensure_headless_rundll32_guard() -> Path:
    """在 logs/.headless_bin 下生成非可执行 rundll32.exe 哑桩。

    原理：agy.exe 内部通过 Go exec.Command("rundll32", "url.dll,FileProtocolHandler", url)
    走 PATH 查找裸名 "rundll32"。将本目录置于子进程 PATH 首位后，Go LookPath 命中该哑桩，
    CreateProcessW 在内核态 0.02ms 直接返回 ERROR_BAD_EXE_FORMAT，彻底杜绝拉起 Chrome 抢焦点或闪黑框。
    """
    HEADLESS_BIN_DIR.mkdir(parents=True, exist_ok=True)
    stub = HEADLESS_BIN_DIR / "rundll32.exe"
    if not stub.exists() or stub.stat().st_size != 26:
        try:
            stub.write_bytes(b"JARVIS_HEADLESS_NO_BROWSER")
        except OSError:
            pass
    return HEADLESS_BIN_DIR


def _is_local_port_listening(host: str, port: int, timeout: float = 0.05) -> bool:
    if port <= 0 or port > 65535:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_proxy_endpoint(raw_proxy: str) -> tuple[str, str, int] | None:
    s = (raw_proxy or "").strip()
    if not s:
        return None
    # WinInet ProxyServer may be formatted like "http=127.0.0.1:7890;https=127.0.0.1:7890"
    if ";" in s or ("=" in s and "://" not in s):
        chosen = ""
        for part in s.split(";"):
            part = part.strip()
            if not part:
                continue
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip().lower() in ("https", "http"):
                    chosen = v.strip()
                    if k.strip().lower() == "https":
                        break
            elif not chosen:
                chosen = part
        s = chosen
    if not s:
        return None
    if "://" not in s:
        s = f"http://{s}"
    try:
        parsed = urlparse(s)
        scheme = (parsed.scheme or "http").lower()
        host = (parsed.hostname or "").strip()
        port = int(parsed.port or 0)
        if not host or port <= 0:
            return None
        return scheme, host, port
    except Exception:
        return None


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower()
    return h in ("127.0.0.1", "localhost", "::1")


def _read_wininet_proxy() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as k:
            enabled, _ = winreg.QueryValueEx(k, "ProxyEnable")
            if int(enabled or 0) != 1:
                return None
            server, _ = winreg.QueryValueEx(k, "ProxyServer")
            ep = _parse_proxy_endpoint(str(server or ""))
            if ep is None:
                return None
            scheme, host, port = ep
            if _is_loopback_host(host) and not _is_local_port_listening("127.0.0.1", port):
                return None
            norm_host = "127.0.0.1" if _is_loopback_host(host) else host
            return f"{scheme}://{norm_host}:{port}"
    except Exception:
        return None


def detect_local_proxy_url(
    base_env: Mapping[str, str] | None = None,
    *,
    candidate_ports: Sequence[int] = COMMON_LOCAL_PROXY_PORTS,
) -> str | None:
    """在环境变量、WinInet 和常用监听端口中探测当前可用的代理地址。"""
    env = base_env if base_env is not None else os.environ
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        raw = env.get(key)
        if not raw:
            continue
        ep = _parse_proxy_endpoint(raw)
        if ep is None:
            continue
        scheme, host, port = ep
        if _is_loopback_host(host):
            if _is_local_port_listening("127.0.0.1", port):
                out_scheme = "http" if scheme in ("http", "https") else scheme
                return f"{out_scheme}://127.0.0.1:{port}"
            # Dead loopback proxy (e.g. closed :7897) -> ignore and continue probing
            continue
        return raw.strip()

    win_proxy = _read_wininet_proxy()
    if win_proxy:
        return win_proxy

    for port in candidate_ports:
        if _is_local_port_listening("127.0.0.1", int(port)):
            return f"http://127.0.0.1:{int(port)}"
    return None


def resolve_working_proxy_env(
    base_env: Mapping[str, str] | None = None,
    *,
    candidate_ports: Sequence[int] = COMMON_LOCAL_PROXY_PORTS,
) -> dict[str, str]:
    """清理失效的本地代理环境变量，并在本机代理（如 TAG/mihomo :7890）存活时自动注入，根治 IPv6 绕行超时。"""
    env = dict(base_env if base_env is not None else os.environ)
    active_proxy = detect_local_proxy_url(env, candidate_ports=candidate_ports)

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        val = env.get(key)
        if not val:
            continue
        ep = _parse_proxy_endpoint(val)
        if ep is None or (_is_loopback_host(ep[1]) and not _is_local_port_listening("127.0.0.1", ep[2])):
            env.pop(key, None)

    if active_proxy:
        for low_k in ("http_proxy", "https_proxy"):
            env.pop(low_k, None)
        env["HTTP_PROXY"] = active_proxy
        env["HTTPS_PROXY"] = active_proxy
        cur_no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
        env.pop("no_proxy", None)
        existing_items = [x.strip() for x in cur_no_proxy.split(",") if x.strip()]
        for req in ("localhost", "127.0.0.1", "::1"):
            if req not in existing_items:
                existing_items.append(req)
        env["NO_PROXY"] = ",".join(existing_items) or DEFAULT_NO_PROXY
    return env


def prepare_agy_headless_env(
    base_env: Mapping[str, str] | None = None,
    *,
    resolve_proxy: bool = True,
) -> dict[str, str]:
    """为所有后台 agy.exe 调用构造无弹窗、无自更新、代理自愈的隔离环境变量。"""
    env = resolve_working_proxy_env(base_env) if resolve_proxy else dict(base_env if base_env is not None else os.environ)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    if sys.platform == "win32":
        guard_dir = str(ensure_headless_rundll32_guard())
        cur_path = env.get("PATH") or env.get("Path") or ""
        env.pop("Path", None)
        parts = [p for p in cur_path.split(os.pathsep) if p and p.lower() != guard_dir.lower()]
        env["PATH"] = os.pathsep.join([guard_dir, *parts])
    return env


_OAUTH_REACH_LOCK = threading.Lock()
_OAUTH_REACH_CACHE: tuple[float, str, bool, str] = (0.0, "", False, "")


def _oauth_cache_key(env_or_proxy: Mapping[str, str] | str | None = None) -> str:
    if isinstance(env_or_proxy, str):
        proxy_raw = env_or_proxy
    else:
        eff_env = env_or_proxy if env_or_proxy is not None else os.environ
        proxy_raw = (
            eff_env.get("HTTPS_PROXY") or eff_env.get("https_proxy")
            or eff_env.get("HTTP_PROXY") or eff_env.get("http_proxy") or ""
        )
    ep = _parse_proxy_endpoint(proxy_raw) if proxy_raw else None
    return f"{ep[0]}://{ep[1]}:{ep[2]}" if ep else "DIRECT"


def record_google_oauth_reachable(
    env_or_proxy: Mapping[str, str] | str | None = None, *, reason: str = "live",
) -> None:
    """Record a fresh positive reachability hint shared with router._is_overseas_reachable."""
    global _OAUTH_REACH_CACHE
    cache_key = _oauth_cache_key(env_or_proxy)
    with _OAUTH_REACH_LOCK:
        _OAUTH_REACH_CACHE = (time.monotonic(), cache_key, True, reason)


def has_recent_google_oauth_reachable(
    env_or_proxy: Mapping[str, str] | str | None = None, *, max_age_sec: float = 90.0,
) -> bool:
    """Return True if a matching proxy/direct endpoint succeeded within ``max_age_sec``."""
    if max_age_sec <= 0.0:
        return False
    cache_key = _oauth_cache_key(env_or_proxy)
    now = time.monotonic()
    with _OAUTH_REACH_LOCK:
        c_ts, c_key, c_ok, _ = _OAUTH_REACH_CACHE
        return bool(c_ok and c_key == cache_key and (now - c_ts) < max_age_sec)


def is_google_oauth_reachable(
    env: Mapping[str, str] | None = None,
    *,
    timeout: float = 2.8,
    cache_ttl_sec: float = 90.0,
    retries: int = 1,
) -> tuple[bool, str]:
    """快速探测 Google OAuth 刷新端点 (`oauth2.googleapis.com:443`) 是否可达（支持 HTTP 代理 CONNECT 或 TUN 直连）。"""
    global _OAUTH_REACH_CACHE
    eff_env = env if env is not None else os.environ
    proxy_raw = eff_env.get("HTTPS_PROXY") or eff_env.get("https_proxy") or eff_env.get("HTTP_PROXY") or eff_env.get("http_proxy") or ""
    ep = _parse_proxy_endpoint(proxy_raw) if proxy_raw else None
    cache_key = f"{ep[0]}://{ep[1]}:{ep[2]}" if ep else "DIRECT"

    now = time.monotonic()
    if cache_ttl_sec > 0.0:
        with _OAUTH_REACH_LOCK:
            c_ts, c_key, c_ok, c_reason = _OAUTH_REACH_CACHE
            if c_ok and c_key == cache_key and (now - c_ts) < cache_ttl_sec:
                return c_ok, c_reason

    ssl_ctx = ssl.create_default_context()
    attempts = max(1, int(retries) + 1)
    last_err = "unknown"
    res: tuple[bool, str] | None = None

    for attempt in range(attempts):
        try:
            if ep is not None and ep[0] in ("http", "https"):
                _, p_host, p_port = ep
                raw_sock = socket.create_connection((p_host, p_port), timeout=timeout)
                try:
                    raw_sock.settimeout(timeout)
                    connect_req = (
                        b"CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\n"
                        b"Host: oauth2.googleapis.com:443\r\n"
                        b"Proxy-Connection: close\r\n\r\n"
                    )
                    raw_sock.sendall(connect_req)
                    resp = b""
                    while b"\r\n\r\n" not in resp and len(resp) < 4096:
                        chunk = raw_sock.recv(1024)
                        if not chunk:
                            break
                        resp += chunk
                    first_line = resp.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
                    if " 200 " not in first_line and not first_line.endswith(" 200"):
                        return False, f"proxy_connect_failed:{first_line[:60]}"
                    with ssl_ctx.wrap_socket(raw_sock, server_hostname="oauth2.googleapis.com"):
                        pass
                    res = (True, f"proxy:{p_host}:{p_port}")
                    break
                except Exception:
                    try:
                        raw_sock.close()
                    except Exception:
                        pass
                    raise
            else:
                # TUN / Direct mode: prefer IPv4 first to avoid domestic unproxied IPv6 blackholes
                addrs = socket.getaddrinfo("oauth2.googleapis.com", 443, socket.AF_INET, socket.SOCK_STREAM)
                target_ip = addrs[0][4][0] if addrs else "oauth2.googleapis.com"
                raw_sock = socket.create_connection((target_ip, 443), timeout=timeout)
                raw_sock.settimeout(timeout)
                with ssl_ctx.wrap_socket(raw_sock, server_hostname="oauth2.googleapis.com"):
                    pass
                res = (True, f"direct:{target_ip}")
                break
        except ConnectionRefusedError as exc:
            # 本地代理端口根本未监听时立即速败，无需重试
            return False, f"{type(exc).__name__}:{exc}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}:{exc}"
            if attempt < attempts - 1:
                time.sleep(0.15)
                continue
            return False, last_err

    assert res is not None
    if cache_ttl_sec > 0.0:
        with _OAUTH_REACH_LOCK:
            _OAUTH_REACH_CACHE = (time.monotonic(), cache_key, res[0], res[1])
    return res


def inspect_agy_credential_metadata(*, wincred_target: str = "gemini:antigravity") -> dict[str, Any]:
    """仅检查本机 WinCred 凭据结构布尔态与修改时间（严禁向外返回、记录或缓存任何密钥明文）。"""
    info: dict[str, Any] = {
        "exists": False,
        "has_refresh_token": False,
        "last_written": 0.0,
    }
    if sys.platform != "win32":
        return info
    try:
        pcred = ctypes.POINTER(_CREDENTIALW)()
        if _advapi32.CredReadW(wincred_target, 1, 0, ctypes.byref(pcred)):
            try:
                c = pcred.contents
                info["exists"] = True
                ft = (c.LastWritten.dwHighDateTime << 32) | c.LastWritten.dwLowDateTime
                if ft > 116444736000000000:
                    info["last_written"] = (ft - 116444736000000000) / 10_000_000.0
                if c.CredentialBlobSize and c.CredentialBlob:
                    blob_bytes = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
                    obj = json.loads(blob_bytes.decode("utf-8", errors="replace"))
                    if isinstance(obj, dict):
                        tok = obj.get("token")
                        if isinstance(tok, dict):
                            info["has_refresh_token"] = bool(tok.get("refresh_token"))
                        else:
                            info["has_refresh_token"] = bool(obj.get("refresh_token"))
            finally:
                _advapi32.CredFree(pcred)
    except Exception:
        pass
    return info


def get_agy_credential_mtime(
    *,
    wincred_target: str = "gemini:antigravity",
    extra_cred_files: Sequence[Path] | None = None,
) -> float:
    """获取本机 agy OAuth 凭据最新修改时间戳（仅读取元数据，严禁读取任何密钥内容）。"""
    newest = 0.0

    if sys.platform == "win32":
        try:
            pcred = ctypes.POINTER(_CREDENTIALW)()
            if _advapi32.CredReadW(wincred_target, 1, 0, ctypes.byref(pcred)):
                try:
                    ft = (pcred.contents.LastWritten.dwHighDateTime << 32) | pcred.contents.LastWritten.dwLowDateTime
                    if ft > 116444736000000000:
                        newest = max(newest, (ft - 116444736000000000) / 10_000_000.0)
                finally:
                    _advapi32.CredFree(pcred)
        except Exception:
            pass

    cli_dir = Path.home() / ".gemini" / "antigravity-cli"
    candidates: list[Path] = list(extra_cred_files) if extra_cred_files is not None else [
        cli_dir / "auth.json",
        cli_dir / "credentials.json",
        cli_dir / "tokens.json",
        cli_dir / "oauth_creds.json",
    ]
    for fp in candidates:
        try:
            if fp.is_file():
                newest = max(newest, fp.stat().st_mtime)
        except OSError:
            pass

    return newest


def is_agy_auth_error_text(text: str) -> bool:
    return bool(text and AGY_AUTH_FAIL_RE.search(text))


def _load_breaker_state_unlocked(state_file: Path) -> dict[str, Any]:
    global _CACHED_STATE_MTIME, _CACHED_STATE_DATA
    if not state_file.is_file():
        if state_file == AGY_AUTH_STATE_FILE:
            _CACHED_STATE_MTIME = -1.0
            _CACHED_STATE_DATA = {}
        return {}
    try:
        st_mtime = state_file.stat().st_mtime
        if state_file == AGY_AUTH_STATE_FILE and st_mtime == _CACHED_STATE_MTIME and _CACHED_STATE_DATA:
            return dict(_CACHED_STATE_DATA)
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        if state_file == AGY_AUTH_STATE_FILE:
            _CACHED_STATE_MTIME = st_mtime
            _CACHED_STATE_DATA = dict(data)
        return data
    except Exception:
        return {}


def clear_agy_auth_breaker(*, state_file: Path = AGY_AUTH_STATE_FILE) -> None:
    """清除 agy 认证熔断状态文件。"""
    global _CACHED_STATE_MTIME, _CACHED_STATE_DATA
    with _BREAKER_LOCK:
        try:
            state_file.unlink(missing_ok=True)
        except OSError:
            pass
        if state_file == AGY_AUTH_STATE_FILE:
            _CACHED_STATE_MTIME = -1.0
            _CACHED_STATE_DATA = {}


def trip_agy_auth_breaker(
    reason: str,
    *,
    state_file: Path = AGY_AUTH_STATE_FILE,
    cred_mtime_fn: Callable[[], float] = get_agy_credential_mtime,
) -> dict[str, Any]:
    """触发并持久化 agy 认证熔断器，阻断后续一切后台/前台 agy.exe 派生直至重新登录。"""
    global _CACHED_STATE_MTIME, _CACHED_STATE_DATA
    clean_reason = re.sub(r"\s+", " ", (reason or "Authentication required")).strip()[:240]
    cred_mtime = float(cred_mtime_fn())
    payload = {
        "tripped": True,
        "tripped_at": time.time(),
        "cred_mtime_at_trip": cred_mtime,
        "network_verified": True,
        "reason": clean_reason,
    }
    with _BREAKER_LOCK:
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = state_file.with_name(f".{state_file.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, state_file)
            if state_file == AGY_AUTH_STATE_FILE:
                _CACHED_STATE_MTIME = state_file.stat().st_mtime
                _CACHED_STATE_DATA = dict(payload)
        except OSError:
            pass
    if state_file == AGY_AUTH_STATE_FILE:
        try:
            from scripts.blackbox_trim import append_blackbox

            append_blackbox(
                "AGY 认证熔断器已触发",
                f"- reason: `{clean_reason}`\n- cred_mtime_at_trip: `{cred_mtime:.0f}`\n- 已阻断后续 agy.exe 拉起，待终端运行 `agy` 更新凭据后自动恢复。",
            )
        except Exception:
            pass
    return payload


def is_agy_auth_tripped(
    *,
    state_file: Path = AGY_AUTH_STATE_FILE,
    cred_mtime_fn: Callable[[], float] = get_agy_credential_mtime,
) -> tuple[bool, str]:
    """检查 agy 认证熔断器是否处于打开状态；若用户已完成 agy login 更新凭据，自动复位放行。"""
    with _BREAKER_LOCK:
        state = _load_breaker_state_unlocked(state_file)

    if state.get("tripped"):
        cur_mtime = float(cred_mtime_fn())
        trip_cred_mtime = float(state.get("cred_mtime_at_trip") or 0.0)
        if cur_mtime > trip_cred_mtime + 0.5:
            clear_agy_auth_breaker(state_file=state_file)
            return False, ""
        # 自愈保护：若旧版在断网时误触熔断（network_verified 缺失/False）且本机 WinCred 仍保有 refresh_token，自动放行静默刷新
        if (
            not state.get("network_verified")
            and state_file == AGY_AUTH_STATE_FILE
            and cred_mtime_fn is get_agy_credential_mtime
            and inspect_agy_credential_metadata().get("has_refresh_token")
        ):
            clear_agy_auth_breaker(state_file=state_file)
            return False, ""
        return True, str(state.get("reason") or AGY_REAUTH_HINT)

    return False, ""


def _is_real_agy_command(cmd: Sequence[str]) -> bool:
    if not cmd:
        return False
    try:
        return Path(str(cmd[0])).stem.lower() == "agy"
    except Exception:
        return False


def _should_treat_auth_fail_as_offline(
    env: Mapping[str, str],
    *,
    enforce_network_guard: bool,
    cred_mtime_fn: Callable[[], float],
) -> tuple[bool, str]:
    """认证失败后复查官方 OAuth 端点连通性，区分刷新超时和凭据失效。"""
    if not enforce_network_guard and cred_mtime_fn is not get_agy_credential_mtime:
        return False, ""
    meta = inspect_agy_credential_metadata()
    if sys.platform == "win32" and not meta.get("has_refresh_token"):
        return False, ""
    ok, net_info = is_google_oauth_reachable(env, timeout=2.5, cache_ttl_sec=0.0, retries=1)
    if not ok:
        return True, net_info
    return False, ""


def check_agy_ready(
    *,
    env: Mapping[str, str] | None = None,
    state_file: Path = AGY_AUTH_STATE_FILE,
    cred_mtime_fn: Callable[[], float] = get_agy_credential_mtime,
    enforce_game_guard: bool = True,
    enforce_network_guard: bool = False,
) -> None:
    """在拉起 agy.exe 前执行门禁检查（游戏全屏拦截 + 认证熔断拦截 + 可选 Google OAuth 连通性预检）。"""
    if enforce_game_guard:
        game_on, game_reason = is_fullscreen_or_game_active()
        if game_on:
            raise GameGuardActiveError(f"GameGuard 已拦截本地 agy.exe ({game_reason})，自动切换纯内存 HTTPS 通道。")
    tripped, reason = is_agy_auth_tripped(state_file=state_file, cred_mtime_fn=cred_mtime_fn)
    if tripped:
        raise AgyAuthRejected(FailureSignal("auth"), f"Authentication required (熔断生效中: {reason})。{AGY_REAUTH_HINT}")
    if enforce_network_guard:
        ok, net_reason = is_google_oauth_reachable(env, timeout=2.8, cache_ttl_sec=90.0, retries=1)
        if not ok:
            raise AgyOfflineError(
                f"OfflineGuard: Google OAuth 不可达 ({net_reason})，跳过 agy.exe 并切换备用通道。"
            )


async def run_agy_async(
    cmd: Sequence[str],
    input_bytes: bytes = b"",
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 240.0,
    idle_timeout: float | None = None,
    on_conversation: Callable[[str], None] | None = None,
    on_proc: Callable[[asyncio.subprocess.Process | None], None] | None = None,
    state_file: Path = AGY_AUTH_STATE_FILE,
    cred_mtime_fn: Callable[[], float] = get_agy_credential_mtime,
    enforce_game_guard: bool = True,
    enforce_network_guard: bool | None = None,
) -> tuple[int, str, str]:
    """异步执行 agy.exe：内置代理自愈、断网防掉登预检、全屏游戏拦截、rundll32 物理静音与流式毫秒级熔断。"""
    # 1. 零套接字开销快速门禁 (<0.5ms)：游戏全屏或熔断打开时瞬间拦截，绝不探测端口
    check_agy_ready(
        state_file=state_file,
        cred_mtime_fn=cred_mtime_fn,
        enforce_game_guard=enforce_game_guard,
        enforce_network_guard=False,
    )
    net_guard = _is_real_agy_command(cmd) if enforce_network_guard is None else bool(enforce_network_guard)
    child_env = prepare_agy_headless_env(env)
    if net_guard:
        check_agy_ready(
            env=child_env,
            state_file=state_file,
            cred_mtime_fn=cred_mtime_fn,
            enforce_game_guard=False,
            enforce_network_guard=True,
        )
    win_kw = win_subprocess_kwargs(below_normal=True)

    with WinJobProcessGuard() as job_guard:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd or ROOT_DIR),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=child_env,
            **win_kw,
        )
        if getattr(proc, "pid", None):
            job_guard.assign_pid(int(proc.pid))
        if on_proc is not None:
            on_proc(proc)

        streamed = CliResult("agy", on_conversation) if "stream-json" in cmd else None
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        rolling = {"stdout": "", "stderr": ""}
        auth_hit = False
        invalid_model = False
        quota_exhausted = False

        def terminate() -> None:
            job_guard.terminate_and_close()
            if proc.returncode is None:
                kill_process_tree(proc.pid)
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

        def consume(chunk: bytes, pipe: str) -> None:
            nonlocal auth_hit, invalid_model, quota_exhausted
            if streamed is not None and pipe == "stdout":
                streamed.feed(chunk)
                if streamed.has_frames:
                    # User input, tool calls and thinking may quote login errors.
                    text = streamed.error
                else:
                    text = rolling[pipe] + chunk.decode("utf-8", errors="replace")
            else:
                text = rolling[pipe] + chunk.decode("utf-8", errors="replace")
            rolling[pipe] = text[-1200:]
            if not auth_hit and is_agy_auth_error_text(text):
                auth_hit = True
                terminate()
            if "invalid model" in text.lower():
                invalid_model = True
            if pipe == "stderr" and streamed is not None:
                quota_exhausted |= is_agy_quota_429(text)
            if streamed is None:
                (stdout_chunks if pipe == "stdout" else stderr_chunks).append(chunk)

        try:
            await drain_cli_process(
                proc, input_bytes, lambda b: consume(b, "stdout"), lambda b: consume(b, "stderr"),
                idle=timeout if idle_timeout is None else idle_timeout,
                wall=timeout, terminate=terminate,
            )
        finally:
            if on_proc is not None:
                on_proc(None)

    if streamed is not None:
        answer = streamed.finish()
        from app.desktop_actions import CURRENT
        turn = CURRENT.get()
        if streamed.rejection:
            if streamed.rejection.kind != "auth":
                await reject_before_work(streamed.rejection)
            auth_hit = True
            if turn and turn.cli_pending and not turn.rows:
                await asyncio.to_thread(turn.rejected)
        if turn and turn.cli_pending:
            if not streamed.work_seen and (
                (streamed.failed and is_agy_quota_429(streamed.error))
                or ((proc.returncode != 0 or streamed.failed) and (invalid_model or quota_exhausted))
            ):
                await asyncio.to_thread(turn.rejected)
            elif proc.returncode == 0 and streamed.terminal and not streamed.failed:
                turn.cli_routing_only = streamed.routing_only
        out_str = json.dumps({
            "response": answer if streamed.terminal else "",
            "conversation_id": streamed.conversation_id,
            "status": "ERROR" if streamed.failed else "OK",
        }, ensure_ascii=False)
        err_str = "invalid model" if invalid_model else ""
        if (proc.returncode or streamed.failed) and (quota_exhausted or is_agy_quota_429(streamed.error)):
            err_str = "HTTP 429"
        auth_hit = auth_hit or is_agy_auth_error_text(streamed.error)
    else:
        out_str = b"".join(stdout_chunks).decode("utf-8", errors="replace").strip()
        err_str = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()

    if auth_hit or (streamed is None and proc.returncode != 0 and is_agy_auth_error_text(f"{err_str}\n{out_str}")):
        if streamed and streamed.work_seen:
            # A downstream tool can report its own login error. It neither
            # proves the CLI account expired nor authorizes future paid turns.
            from app.desktop_actions import NoAnswer

            raise NoAnswer
        is_off, off_reason = _should_treat_auth_fail_as_offline(
            child_env, enforce_network_guard=net_guard, cred_mtime_fn=cred_mtime_fn
        )
        if is_off:
            raise AgyOfflineError(f"OfflineGuard: agy 刷新时网络中断 ({off_reason})，保留原凭据不熔断。")
        trip_agy_auth_breaker("Authentication required", state_file=state_file, cred_mtime_fn=cred_mtime_fn)
        if streamed and streamed.rejection:
            raise AgyAuthRejected(streamed.rejection, AGY_REAUTH_HINT)
        raise AgyAuthCircuitOpenError(f"Authentication required: {AGY_REAUTH_HINT}")

    # 若 JSON 输出为 status=ERROR 且含认证失败文案，同样触发熔断
    if streamed is None and is_agy_auth_error_text(out_str) and '"status"' in out_str and '"ERROR"' in out_str:
        is_off, off_reason = _should_treat_auth_fail_as_offline(
            child_env, enforce_network_guard=net_guard, cred_mtime_fn=cred_mtime_fn
        )
        if is_off:
            raise AgyOfflineError(f"OfflineGuard: agy 刷新时网络中断 ({off_reason})，保留原凭据不熔断。")
        trip_agy_auth_breaker("Authentication required", state_file=state_file, cred_mtime_fn=cred_mtime_fn)
        raise AgyAuthCircuitOpenError(f"Authentication required: {AGY_REAUTH_HINT}")

    return int(proc.returncode or 0), out_str, err_str


def run_agy_sync(
    cmd: Sequence[str],
    input_text: str = "",
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 90.0,
    state_file: Path = AGY_AUTH_STATE_FILE,
    cred_mtime_fn: Callable[[], float] = get_agy_credential_mtime,
    enforce_game_guard: bool = True,
    enforce_network_guard: bool | None = None,
) -> tuple[int, str, str]:
    """同步执行 agy.exe：内置代理自愈、断网防掉登预检、全屏游戏拦截、rundll32 物理静音与流式毫秒级熔断。"""
    # 1. 零套接字开销快速门禁 (<0.5ms)：游戏全屏或熔断打开时瞬间拦截，绝不探测端口
    check_agy_ready(
        state_file=state_file,
        cred_mtime_fn=cred_mtime_fn,
        enforce_game_guard=enforce_game_guard,
        enforce_network_guard=False,
    )
    net_guard = _is_real_agy_command(cmd) if enforce_network_guard is None else bool(enforce_network_guard)
    child_env = prepare_agy_headless_env(env)
    if net_guard:
        check_agy_ready(
            env=child_env,
            state_file=state_file,
            cred_mtime_fn=cred_mtime_fn,
            enforce_game_guard=False,
            enforce_network_guard=True,
        )
    win_kw = win_subprocess_kwargs(below_normal=True)

    with WinJobProcessGuard() as job_guard:
        proc = jarvis_proc.popen(
            list(cmd),
            cwd=str(cwd or ROOT_DIR),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            **win_kw,
        )
        job_guard.assign_popen(proc)

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        auth_hit: list[str] = []

        def _feed_stdin() -> None:
            if proc.stdin is None:
                return
            try:
                if input_text:
                    proc.stdin.write(input_text.encode("utf-8"))
                    proc.stdin.flush()
            except Exception:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        def _pump_pipe(pipe: Any, sink: list[bytes]) -> None:
            if pipe is None:
                return
            rolling = ""
            try:
                while True:
                    chunk = os.read(pipe.fileno(), 1024)
                    if not chunk:
                        break
                    sink.append(chunk)
                    rolling = (rolling + chunk.decode("utf-8", errors="replace"))[-1200:]
                    if not auth_hit and is_agy_auth_error_text(rolling):
                        auth_hit.append(rolling.strip())
                        job_guard.terminate_and_close()
                        kill_process_tree(proc.pid)
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        break
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        t_in = threading.Thread(target=_feed_stdin, daemon=True)
        t_out = threading.Thread(target=_pump_pipe, args=(proc.stdout, stdout_chunks), daemon=True)
        t_err = threading.Thread(target=_pump_pipe, args=(proc.stderr, stderr_chunks), daemon=True)
        t_in.start()
        t_out.start()
        t_err.start()

        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            job_guard.terminate_and_close()
            kill_process_tree(proc.pid)
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
            raise
        finally:
            job_guard.terminate_and_close()
            t_in.join(timeout=1.0)
            t_out.join(timeout=1.5)
            t_err.join(timeout=1.5)

    out_str = b"".join(stdout_chunks).decode("utf-8", errors="replace").strip()
    err_str = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()

    if auth_hit or (proc.returncode != 0 and is_agy_auth_error_text(f"{err_str}\n{out_str}")):
        is_off, off_reason = _should_treat_auth_fail_as_offline(
            child_env, enforce_network_guard=net_guard, cred_mtime_fn=cred_mtime_fn
        )
        if is_off:
            raise AgyOfflineError(f"OfflineGuard: agy 刷新时网络中断 ({off_reason})，保留原凭据不熔断。")
        snippet = auth_hit[0] if auth_hit else (err_str or out_str)
        trip_agy_auth_breaker(snippet, state_file=state_file, cred_mtime_fn=cred_mtime_fn)
        raise AgyAuthCircuitOpenError(f"Authentication required: {AGY_REAUTH_HINT}")

    if is_agy_auth_error_text(out_str) and '"status"' in out_str and '"ERROR"' in out_str:
        is_off, off_reason = _should_treat_auth_fail_as_offline(
            child_env, enforce_network_guard=net_guard, cred_mtime_fn=cred_mtime_fn
        )
        if is_off:
            raise AgyOfflineError(f"OfflineGuard: agy 刷新时网络中断 ({off_reason})，保留原凭据不熔断。")
        trip_agy_auth_breaker(out_str, state_file=state_file, cred_mtime_fn=cred_mtime_fn)
        raise AgyAuthCircuitOpenError(f"Authentication required: {AGY_REAUTH_HINT}")

    return int(proc.returncode or 0), out_str, err_str
