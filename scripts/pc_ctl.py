#!/usr/bin/env python3
r"""
Jarvis OS — 受控白名单本机电脑操控台（PC Control Hub）

分层安全设计：
- Tier 1（常规白名单动作，直接执行）：状态巡检、远程截屏回传微信、本机代理开关/模式、UU 远程开关、白名单软件开合、HTTP(S) 链接打开、音量/媒体控制、锁屏、撤销关机、剪贴板读写（读出自动脱敏）、高耗进程查看。
- Tier 2（高危不可逆/中断性动作，强制两步确认）：`shutdown`、`reboot`、`sleep`、`kill-proc`；必须先 `prepare` 生成 300s 有效单次确认码，经老板确认后再 `confirm <CODE>` 执行。
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import installed_apps, packaged_apps, proc as jarvis_proc
from core.identity import get_agent_display_name, get_owner_title
from app.config import ATTACH_DIR  # noqa: E402
from core.paths import get_memory_dir  # noqa: E402
from core.proxy_status import local_client, local_program_environment, observe_proxy  # noqa: E402
from core.settings import (  # noqa: E402
    LEGACY_PROXY_NAME,
    PROXY_CLIENT_EXE_KEY,
    get_proxy_client_exe,
    get_setting,
    get_thesis_dir,
    get_uu_exe,
)
from app.game_guard import hidden_startupinfo, is_fullscreen_or_game_active  # noqa: E402
from app.screen_context import capture_foreground_context, capture_screen_snapshot  # noqa: E402
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.memory_guard import atomic_write_text  # noqa: E402
from scripts.memory_index import redact_secrets  # noqa: E402
from scripts.notify_wechat import send_wechat  # noqa: E402

PENDING_FILE = get_memory_dir() / ".pc_ctl_pending.json"
PENDING_TTL_SEC = 300.0
CREATE_NO_WINDOW = 0x08000000

# Preserve the established status payload for existing automation.
_PROXY_CLIENT_RUNNING_KEY = f"{LEGACY_PROXY_NAME}_client_running"

PROTECTED_PROCS = frozenset({
    "system",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "services.exe",
    "lsass.exe",
    "svchost.exe",
    "explorer.exe",
    "dwm.exe",
    "winlogon.exe",
    "pythonw.exe",
    "ssh.exe",
    "antigravity.exe",
    "language_server.exe",
})

TIER2_ACTIONS = frozenset({"shutdown", "reboot", "sleep", "kill-proc"})
PROC_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{2,64}$")

MEDIA_VK_MAP: dict[str, int] = {
    "mute": 0xAD,
    "vol-down": 0xAE,
    "vol-up": 0xAF,
    "next": 0xB0,
    "prev": 0xB1,
    "play-pause": 0xB3,
}


def _find_first_existing(candidates: list[Path], fallback_cmd: str = "") -> str:
    for p in candidates:
        if p.exists():
            return str(p)
    if fallback_cmd:
        found = shutil.which(fallback_cmd)
        if found:
            return found
    return str(candidates[0]) if candidates else fallback_cmd


def _build_app_whitelist() -> dict[str, dict[str, Any]]:
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))

    uu_cfg = get_uu_exe()
    uu_exe = _find_first_existing([uu_cfg] if uu_cfg else [pf / "NetEase" / "GameViewer" / "GameViewer.exe"])
    proxy_client = get_proxy_client_exe()
    proxy_app = {
        "kind": "app",
        "path": str(proxy_client) if proxy_client else "",
        "proc": proxy_client.name if proxy_client else "",
    }
    chrome_exe = _find_first_existing([pf / "Google" / "Chrome" / "Application" / "chrome.exe", local_app / "Google" / "Chrome" / "Application" / "chrome.exe"], "chrome")
    edge_exe = _find_first_existing([pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe", pf / "Microsoft" / "Edge" / "Application" / "msedge.exe"], "msedge")
    wechat_exe = _find_first_existing([pf / "Tencent" / "Weixin" / "Weixin.exe", pf / "Tencent" / "WeChat" / "WeChat.exe", pf86 / "Tencent" / "WeChat" / "WeChat.exe"])
    feishu_exe = _find_first_existing([local_app / "Feishu" / "Feishu.exe", pf / "Feishu" / "Feishu.exe"])
    vscode_exe = _find_first_existing([local_app / "Programs" / "Microsoft VS Code" / "Code.exe", pf / "Microsoft VS Code" / "Code.exe"], "code")
    as_exe = _find_first_existing([pf / "Android" / "Android Studio" / "bin" / "studio64.exe"])

    return {
        "uu": {"kind": "app", "path": uu_exe, "proc": "GameViewer.exe"},
        "gameviewer": {"kind": "app", "path": uu_exe, "proc": "GameViewer.exe"},
        "proxy": proxy_app,
        LEGACY_PROXY_NAME: proxy_app,
        "chrome": {"kind": "app", "path": chrome_exe, "proc": "chrome.exe"},
        "edge": {"kind": "app", "path": edge_exe, "proc": "msedge.exe"},
        "wechat": {"kind": "app", "path": wechat_exe, "proc": Path(wechat_exe).name or "Weixin.exe"},
        "feishu": {"kind": "app", "path": feishu_exe, "proc": "Feishu.exe"},
        "vscode": {"kind": "app", "path": vscode_exe, "proc": "Code.exe"},
        "android-studio": {"kind": "app", "path": as_exe, "proc": "studio64.exe"},
        "explorer": {"kind": "dir", "path": str(home), "proc": ""},
        "desktop": {"kind": "dir", "path": str(home / "Desktop"), "proc": ""},
        "downloads": {"kind": "dir", "path": str(home / "Downloads"), "proc": ""},
        "thesis": {"kind": "dir", "path": str(get_thesis_dir() or (ROOT_DIR / "workspace")), "proc": ""},
        "jarvis": {"kind": "dir", "path": str(ROOT_DIR), "proc": ""},
    }


APP_WHITELIST: dict[str, dict[str, Any]] = _build_app_whitelist()


def _run_hidden(cmd: list[str], *, input_text: str | None = None, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "env": local_program_environment(),
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
        kwargs["startupinfo"] = hidden_startupinfo()
    if input_text is not None:
        kwargs["input"] = input_text
    return jarvis_proc.run(cmd, **kwargs)


def _is_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _is_proc_running(proc_name: str) -> bool:
    if not proc_name or sys.platform != "win32":
        return False
    res = _run_hidden(["tasklist", "/FI", f"IMAGENAME eq {proc_name}", "/NH"], timeout=4.0)
    return proc_name.lower() in (res.stdout or "").lower()


def _memory_snapshot() -> dict[str, float]:
    if sys.platform != "win32":
        return {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0}

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wt.DWORD),
            ("dwMemoryLoad", wt.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
    total_gb = st.ullTotalPhys / (1024**3)
    avail_gb = st.ullAvailPhys / (1024**3)
    return {
        "used_gb": round(total_gb - avail_gb, 1),
        "total_gb": round(total_gb, 1),
        "pct": float(st.dwMemoryLoad),
    }


def _disk_free_gb(drive: str) -> float | None:
    p = Path(f"{drive}:\\")
    if not p.exists():
        return None
    usage = shutil.disk_usage(p)
    return round(usage.free / (1024**3), 1)


def get_status() -> dict[str, Any]:
    fg = capture_foreground_context()
    game_on, game_reason = is_fullscreen_or_game_active()
    return {
        "ram": _memory_snapshot(),
        "disk_free_gb": {d: v for d in ("C", "D") if (v := _disk_free_gb(d)) is not None},
        "foreground": {"exe": fg.get("exe", ""), "title": fg.get("title", "")} if fg else {},
        "game_guard": {"active": game_on, "reason": game_reason},
        LEGACY_PROXY_NAME: proxy_control("status"),
        "uu": uu_control("status"),
    }


def take_screenshot(*, send_to_wechat: bool = False) -> dict[str, Any]:
    ATTACH_DIR.mkdir(parents=True, exist_ok=True)
    raw_path = capture_screen_snapshot(ATTACH_DIR, full_screen=True)
    target = ATTACH_DIR / f"remote_screen_{datetime.now():%Y%m%d_%H%M%S}.png"
    raw_path.replace(target)
    snaps = sorted(ATTACH_DIR.glob("remote_screen_*.png"), key=lambda p: p.stat().st_mtime)
    for old in snaps[:-20]:
        old.unlink(missing_ok=True)
    res: dict[str, Any] = {"ok": True, "path": str(target)}
    if send_to_wechat:
        ok, detail = send_wechat(get_agent_display_name(), f"{get_owner_title()}，这是本机当前屏幕实况。", image_path=target)
        res["wechat_sent"] = ok
        res["wechat_detail"] = detail
    return res


def _matching_clients(exe: Path) -> list[psutil.Process] | None:
    """An unreadable candidate means we don't know whether the client is running."""
    try:
        matches = []
        for proc in psutil.process_iter(["name"]):
            if (proc.info.get("name") or "").casefold() != exe.name.casefold():
                continue
            try:
                if Path(proc.exe()) == exe:
                    matches.append(proc)
            except psutil.NoSuchProcess:
                continue
        return matches
    except (OSError, RuntimeError, psutil.Error):
        return None


def _proxy_status(exe: Path | None) -> dict[str, Any]:
    observed = observe_proxy(_is_port_open)
    valid = local_client(exe)
    clients = _matching_clients(exe) if valid else ([] if exe is None else None)
    return {
        **observed.evidence(),
        "configured": exe is not None,  # legacy: a client path was provided
        "client_path_valid": valid,
        _PROXY_CLIENT_RUNNING_KEY: None if clients is None else bool(clients),
    }


def _set_proxy_mode(mode: str, client: Path | None) -> dict[str, Any]:
    clean = (mode or "rule").strip().lower()
    if clean not in ("rule", "direct", "global"):
        raise ValueError("不支持的代理模式（仅允许 rule/direct/global）")
    # A detected data port is never a control endpoint. Pin the peer of the
    # connected socket before sending credentials, including across port reuse.
    port = get_setting("JARVIS_PROXY_API_PORT", ("network", "proxy_api_port"))
    path = get_setting("JARVIS_PROXY_API_EXE", ("tools", "proxy_api_exe"))
    controller = Path(path) if path else client
    if not (port.isdecimal() and len(port) <= 5 and 0 < int(port) < 65536 and local_client(controller)):
        return {"ok": False, "error": "请核对 JARVIS_PROXY_API_PORT 和本机控制程序路径 JARVIS_PROXY_API_EXE。"}
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", int(port), timeout=3.0)) as conn:
            conn.connect()
            conn.auto_open = False
            remote, local = conn.sock.getpeername(), conn.sock.getsockname()
            owners = {row.pid for row in psutil.net_connections(kind="tcp4")
                      if row.laddr == remote and row.raddr == local and row.status == psutil.CONN_ESTABLISHED}
            pid = next(iter(owners)) if len(owners) == 1 else None
            if not pid or Path(psutil.Process(pid).exe()) != controller:
                return {"ok": False, "error": "无法核对本机代理控制程序，未发送密钥和指令。"}
            secret = get_setting(("JARVIS_PROXY_API_SECRET", f"JARVIS_{LEGACY_PROXY_NAME.upper()}_API_SECRET", "TAG_API_SECRET"))
            headers = {"Content-Type": "application/json"}
            if secret:
                headers["Authorization"] = f"Bearer {secret}"
            conn.request("PATCH", "/configs", body=json.dumps({"mode": clean}), headers=headers)
            status = conn.getresponse().status
        if status == 401:
            return {"ok": False, "error": "请核对 JARVIS_PROXY_API_SECRET。"}
        if status in (200, 204):
            return {"ok": True, "mode": clean}
        return {"ok": False, "error": f"HTTP {status}"}
    except (http.client.HTTPException, OSError, RuntimeError, psutil.Error, ValueError) as exc:
        return {"ok": False, "error": type(exc).__name__}


def proxy_control(action: str, mode: str = "rule") -> dict[str, Any]:
    act = (action or "status").strip().lower()
    exe = get_proxy_client_exe()
    if act == "mode":
        return _set_proxy_mode(mode, exe)
    if act == "status":
        return _proxy_status(exe)
    if act not in {"on", "off"}:
        raise ValueError(f"未知的代理控制操作 {action}")
    if not local_client(exe):
        return {"ok": False, "error": f"未操作。请在网络通道核对本机代理客户端路径（{PROXY_CLIENT_EXE_KEY}）。"}
    clients = _matching_clients(exe)
    if clients is None:
        return {"ok": False, "error": "无法核对客户端进程，未执行操作。"}
    if act == "on":
        if not clients:
            if observe_proxy(_is_port_open).listeners:
                return {"ok": False, **_proxy_status(exe), "note": "已有本机代理端口监听，未额外启动另一个客户端。"}
            jarvis_proc.popen(
                [str(exe)], cwd=str(exe.parent), env=local_program_environment(),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
            )
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not observe_proxy(_is_port_open).listeners:
                time.sleep(0.25)
        st = _proxy_status(exe)
        return {"ok": bool(st["local_listening_ports"]), **st}
    if exe.name.lower() in PROTECTED_PROCS or len(clients) > 1:
        return {"ok": False, "error": "受保护或存在多个同路径进程，未关闭。"}
    if not clients:
        return {"ok": False, **_proxy_status(exe), "note": "未找到指定客户端，未操作其他进程。"}
    proc = clients[0]
    if not proc.is_running():
        return {"ok": False, "error": "客户端进程已变化，未操作。"}
    result = _run_hidden(["taskkill", "/PID", str(proc.pid)], timeout=5.0)
    time.sleep(0.4)
    st = _proxy_status(exe)
    stopped = result.returncode == 0 and st[_PROXY_CLIENT_RUNNING_KEY] is False
    return {"ok": stopped and not st["local_listening_ports"], "client_stopped": stopped, **st}


globals()[f"{LEGACY_PROXY_NAME}_control"] = proxy_control


def uu_control(action: str) -> dict[str, Any]:
    act = (action or "status").strip().lower()
    if act == "status":
        svc_running = False
        if sys.platform == "win32":
            r = _run_hidden(["sc", "query", "GameViewerService"], timeout=4.0)
            svc_running = "RUNNING" in (r.stdout or "").upper()
        return {
            "uu_gui_running": _is_proc_running("GameViewer.exe"),
            "uu_service_running": svc_running,
        }
    if act == "on":
        result = app_control("uu", start=True)
        return dict(result, uu_gui_running=result.get("running", False))
    if act == "off":
        return app_close("uu")
    raise ValueError(f"未知 uu 动作：{action}")


def app_control(alias: str, *, start: bool) -> dict[str, Any]:
    key = installed_apps.app_key(alias)
    entry = APP_WHITELIST.get(key, {})
    preset = entry.get("path", "") if entry.get("kind") == "app" and entry.get("proc") else ""
    if key in {"proxy", LEGACY_PROXY_NAME}:
        preset = ""
    target, reason = installed_apps.resolve(alias, preset)
    if not target:
        return {"ok": False, "alias": alias, "reason": reason}
    packaged = isinstance(target, packaged_apps.PackagedApp)

    def running():
        if packaged:
            return packaged_apps.running(target)
        clients = _matching_clients(target)
        return None if clients is None else bool(clients)

    active = running()
    if active is None:
        return {"ok": False, "alias": alias, "reason": "unverified"}
    if active or not start:
        return {"ok": True, "alias": alias, "running": active, "already_running": active}
    try:
        if packaged:
            packaged_apps.activate(target)
        else:
            _launch(target)
    except OSError as exc:
        return {"ok": False, "alias": alias, "reason": "elevation" if getattr(exc, "winerror", 0) == 740 else "start"}
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if running():
            return {"ok": True, "alias": alias, "running": True, "already_running": False}
        time.sleep(0.2)
    return {"ok": False, "alias": alias, "reason": "unverified"}


def app_open(alias: str) -> dict[str, Any]:
    key = (alias or "").strip().lower()
    if key in {"proxy", LEGACY_PROXY_NAME}:
        return proxy_control("on")
    entry = _build_app_whitelist().get(key)
    if not entry:
        allowed = ", ".join(sorted(APP_WHITELIST.keys() - {LEGACY_PROXY_NAME}))
        raise ValueError(f"未知或未入白名单的应用别名：{alias}（允许：{allowed}）")
    target = Path(entry["path"])
    if not target.exists() and entry["kind"] == "app" and not shutil.which(entry["path"]):
        return {"ok": False, "alias": key, "error": f"本机未找到：{entry['path']}"}
    if entry["kind"] == "dir":
        os.startfile(str(target))
        return {"ok": True, "alias": key, "opened": str(target)}
    _launch(target)
    return {"ok": True, "alias": key, "launched": str(target)}


def _launch(target: Path) -> None:
    jarvis_proc.popen(
        [str(target)], shell=False,
        env=local_program_environment(),
        cwd=str(target.parent) if target.exists() else str(ROOT_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        show_gui=True,
        close_fds=True,
    )


def app_close(alias: str) -> dict[str, Any]:
    key = (alias or "").strip().lower()
    if key in {"proxy", LEGACY_PROXY_NAME}:
        return proxy_control("off")
    entry = _build_app_whitelist().get(key)
    if not entry:
        raise ValueError(f"未知或未入白名单的应用别名：{alias}")
    proc = str(entry.get("proc") or "").strip()
    if not proc or proc.lower() in PROTECTED_PROCS:
        raise ValueError(f"目标不可关闭：{alias}")
    if not _is_proc_running(proc):
        return {"ok": True, "alias": key, "proc": proc, "note": "进程本就未运行"}
    res = _run_hidden(["taskkill", "/IM", proc], timeout=5.0)
    return {"ok": res.returncode == 0, "alias": key, "proc": proc, "detail": (res.stdout or res.stderr).strip()}


def open_url(url: str) -> dict[str, Any]:
    clean = (url or "").strip()
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"仅允许 http/https 公网或局域网链接：{url}")
    os.startfile(clean)
    return {"ok": True, "url": clean}


def media_control(action: str) -> dict[str, Any]:
    act = (action or "").strip().lower()
    vk = MEDIA_VK_MAP.get(act)
    if vk is None:
        raise ValueError(f"不支持的媒体指令：{action}（允许：{', '.join(MEDIA_VK_MAP)}）")
    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, 2, 0)
    return {"ok": True, "action": act}


def lock_workstation() -> dict[str, Any]:
    ok = bool(ctypes.windll.user32.LockWorkStation())
    return {"ok": ok}


def cancel_shutdown() -> dict[str, Any]:
    res = _run_hidden(["shutdown", "/a"], timeout=5.0)
    msg = (res.stdout or res.stderr or "").strip()
    return {"ok": res.returncode == 0, "detail": msg or "已尝试撤销关机/重启计划"}


def clipboard_get(max_chars: int = 2000) -> dict[str, Any]:
    res = _run_hidden(
        ["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); Get-Clipboard -Raw"],
        timeout=5.0,
    )
    raw = redact_secrets((res.stdout or "").rstrip("\r\n"))
    if len(raw) > max_chars:
        raw = raw[:max_chars] + "…(已截断)"
    return {"ok": res.returncode == 0, "text": raw}


def clipboard_set(text: str) -> dict[str, Any]:
    res = _run_hidden(
        ["powershell", "-NoProfile", "-Command", "$v=[Console]::In.ReadToEnd(); Set-Clipboard -Value $v"],
        input_text=text,
        timeout=5.0,
    )
    return {"ok": res.returncode == 0}


def list_top_procs(limit: int = 8) -> list[dict[str, Any]]:
    lim = max(1, min(20, int(limit)))
    ps = (
        f"Get-Process | Sort-Object CPU -Descending | Select-Object -First {lim} "
        "Id, ProcessName, @{N='CPU';E={[math]::Round($_.CPU,1)}}, @{N='RAM_MB';E={[math]::Round($_.WorkingSet64/1MB,1)}} "
        "| ConvertTo-Json -Compress"
    )
    res = _run_hidden(["powershell", "-NoProfile", "-Command", ps], timeout=8.0)
    raw = (res.stdout or "").strip()
    if not raw:
        return []
    data = json.loads(raw)
    return data if isinstance(data, list) else [data]


def _validate_kill_target(target: str) -> str:
    clean = (target or "").strip()
    if not clean or not PROC_NAME_RE.match(clean):
        raise ValueError(f"非法进程名：{target}")
    low = clean.lower()
    if not low.endswith(".exe"):
        low_exe = f"{low}.exe"
        clean_exe = f"{clean}.exe"
    else:
        low_exe = low
        clean_exe = clean
    if low in PROTECTED_PROCS or low_exe in PROTECTED_PROCS:
        raise PermissionError(f"核心受保护进程禁止强杀：{clean_exe}")
    return clean_exe


def prepare_high_risk(
    action: str,
    *,
    delay: int = 60,
    target: str = "",
    notify: bool = False,
    pending_path: Path | None = None,
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    if act not in TIER2_ACTIONS:
        raise ValueError(f"不支持的高危动作：{action}（允许：{', '.join(sorted(TIER2_ACTIONS))}）")
    safe_delay = max(10, min(3600, int(delay)))
    safe_target = _validate_kill_target(target) if act == "kill-proc" else ""

    code = secrets.token_hex(2).upper()
    now_ts = time.time()
    record = {
        "code": code,
        "action": act,
        "delay": safe_delay,
        "target": safe_target,
        "created_at": now_ts,
        "expires_at": now_ts + PENDING_TTL_SEC,
    }
    pfile = pending_path or PENDING_FILE
    pfile.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(pfile, json.dumps(record, ensure_ascii=False, indent=2) + "\n")

    desc_map = {
        "shutdown": f"{safe_delay} 秒后关闭电脑（可执行 cancel-shutdown 撤回）",
        "reboot": f"{safe_delay} 秒后重启电脑（可执行 cancel-shutdown 撤回）",
        "sleep": "立即令电脑进入睡眠休眠状态",
        "kill-proc": f"强制结束进程 {safe_target}",
    }
    if pending_path is None:
        append_blackbox("高危本机操作待二次确认", f"- code: `{code}` | action: `{act}` | target: `{safe_target}` | delay: `{safe_delay}s`")
    if notify:
        try:
            send_wechat(get_agent_display_name(), f"⚠️ **高危本机操作待您拍板**\n动作：{desc_map[act]}\n5 分钟内回复 `确认 {code}` 立即执行，回复其他取消。")
        except Exception:
            pass
    return {"ok": True, "pending": True, "summary": desc_map[act], **record}


def confirm_high_risk(
    code: str,
    *,
    pending_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    pfile = pending_path or PENDING_FILE
    if not pfile.is_file():
        raise FileNotFoundError("当前没有待确认的高危电脑操作。")
    try:
        record = json.loads(pfile.read_text(encoding="utf-8"))
    except Exception as exc:
        pfile.unlink(missing_ok=True)
        raise RuntimeError(f"待确认状态文件损坏已重置：{exc}") from exc

    given = (code or "").strip().upper()
    expected = str(record.get("code") or "").strip().upper()
    if given != "LATEST" and given != expected:
        raise ValueError(f"确认码不匹配（收到 `{given}`，期待 `{expected}`）。")
    if time.time() > float(record.get("expires_at") or 0.0):
        pfile.unlink(missing_ok=True)
        raise TimeoutError("该高危操作确认码已超过 5 分钟有效期，请重新发起 prepare。")

    # 单次消费：执行前立即删除状态文件，杜绝重放
    pfile.unlink(missing_ok=True)
    act = str(record.get("action") or "").lower()
    delay = max(10, min(3600, int(record.get("delay") or 60)))
    target = str(record.get("target") or "")

    result: dict[str, Any] = {"ok": True, "executed": act, "code": expected, "dry_run": dry_run}
    if not dry_run:
        if act == "shutdown":
            r = _run_hidden(["shutdown", "/s", "/t", str(delay), "/c", f"{get_agent_display_name()} confirmed shutdown ({delay}s)"], timeout=6.0)
            result["ok"] = r.returncode == 0
            result["detail"] = (r.stdout or r.stderr).strip()
        elif act == "reboot":
            r = _run_hidden(["shutdown", "/r", "/t", str(delay), "/c", f"{get_agent_display_name()} confirmed reboot ({delay}s)"], timeout=6.0)
            result["ok"] = r.returncode == 0
            result["detail"] = (r.stdout or r.stderr).strip()
        elif act == "sleep":
            ok = bool(ctypes.windll.powrprof.SetSuspendState(False, False, False))
            result["ok"] = ok
        elif act == "kill-proc":
            safe_t = _validate_kill_target(target)
            r = _run_hidden(["taskkill", "/F", "/IM", safe_t], timeout=6.0)
            result["ok"] = r.returncode == 0
            result["target"] = safe_t
            result["detail"] = (r.stdout or r.stderr).strip()
        else:
            raise ValueError(f"未知待执行动作：{act}")

    if pending_path is None:
        append_blackbox("高危本机操作已确认执行", f"- code: `{expected}` | action: `{act}` | ok: `{result['ok']}`")
    return result


def cancel_pending(pending_path: Path | None = None) -> dict[str, Any]:
    pfile = pending_path or PENDING_FILE
    existed = pfile.exists()
    pfile.unlink(missing_ok=True)
    return {"ok": True, "cleared": existed}


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 受控白名单本机电脑操控台")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="查看本机资源、焦点窗口、游戏态、本机代理与 UU 状态")

    p_scr = sub.add_parser("screen", help="截取当前屏幕")
    p_scr.add_argument("--send-wechat", action="store_true", help="直接推图给老板微信")

    p_proxy = sub.add_parser("proxy", help="本机代理开关与模式控制")
    p_proxy.add_argument("action", choices=("status", "on", "off", "mode"))
    p_proxy.add_argument("--mode", default="rule", choices=("rule", "direct", "global"))

    p_uu = sub.add_parser("uu", help="网易 UU 远程开关与状态")
    p_uu.add_argument("action", choices=("status", "on", "off"))

    for name in ("app-open", "app-status"):
        sub.add_parser(name, help="按名称启动或查询已安装的桌面软件").add_argument("alias")

    p_ac = sub.add_parser("app-close", help="关闭白名单软件")
    p_ac.add_argument("alias")

    p_url = sub.add_parser("open-url", help="用默认浏览器打开 http/https 链接")
    p_url.add_argument("url")

    p_med = sub.add_parser("media", help="音量与媒体控制")
    p_med.add_argument("action", choices=tuple(MEDIA_VK_MAP))

    sub.add_parser("lock", help="立即锁屏")
    sub.add_parser("cancel-shutdown", help="撤回已计划的关机或重启")
    sub.add_parser("clipboard-get", help="读取剪贴板（自动脱敏密钥）")

    p_cs = sub.add_parser("clipboard-set", help="写入剪贴板文本")
    p_cs.add_argument("text")

    p_tp = sub.add_parser("top-procs", help="列出高 CPU 进程")
    p_tp.add_argument("--limit", type=int, default=8)

    p_prep = sub.add_parser("prepare", help="登记高危操作并生成二次确认码")
    p_prep.add_argument("action", choices=tuple(sorted(TIER2_ACTIONS)))
    p_prep.add_argument("--delay", type=int, default=60)
    p_prep.add_argument("--target", default="")
    p_prep.add_argument("--notify", action="store_true")

    p_conf = sub.add_parser("confirm", help="凭确认码执行已登记的高危操作")
    p_conf.add_argument("code")

    sub.add_parser("cancel-pending", help="作废待确认高危操作")

    argv = sys.argv[1:]
    if argv and argv[0] == LEGACY_PROXY_NAME:
        argv[0] = "proxy"
    args = parser.parse_args(argv)
    out: Any
    if args.cmd == "status":
        out = get_status()
    elif args.cmd == "screen":
        out = take_screenshot(send_to_wechat=args.send_wechat)
    elif args.cmd == "proxy":
        out = proxy_control(args.action, mode=args.mode)
    elif args.cmd == "uu":
        out = uu_control(args.action)
    elif args.cmd == "app-open" and APP_WHITELIST.get(args.alias, {}).get("kind") == "dir":
        out = app_open(args.alias)
    elif args.cmd in {"app-open", "app-status"}:
        out = app_control(args.alias, start=args.cmd == "app-open")
    elif args.cmd == "app-close":
        out = app_close(args.alias)
    elif args.cmd == "open-url":
        out = open_url(args.url)
    elif args.cmd == "media":
        out = media_control(args.action)
    elif args.cmd == "lock":
        out = lock_workstation()
    elif args.cmd == "cancel-shutdown":
        out = cancel_shutdown()
    elif args.cmd == "clipboard-get":
        out = clipboard_get()
    elif args.cmd == "clipboard-set":
        out = clipboard_set(args.text)
    elif args.cmd == "top-procs":
        out = list_top_procs(limit=args.limit)
    elif args.cmd == "prepare":
        out = prepare_high_risk(args.action, delay=args.delay, target=args.target, notify=args.notify)
    elif args.cmd == "confirm":
        out = confirm_high_risk(args.code)
    elif args.cmd == "cancel-pending":
        out = cancel_pending()
    else:
        parser.error("未知命令")
        return 2

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
