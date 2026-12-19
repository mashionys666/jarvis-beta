"""Windows 前台窗口上下文感知与屏幕/窗口一键抓取（含敏感标题脱敏）。"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re
from uuid import uuid4
from datetime import datetime
from pathlib import Path
from typing import Any

SENSITIVE_TITLE_RE = re.compile(
    r"(?:\.env\b|1password|keepass|bitwarden|lastpass|密码|凭据|credential|private\s*key)",
    re.IGNORECASE,
)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def sanitize_window_title(title: str) -> str:
    """对含敏感凭据关键字的窗口标题做物理脱敏。"""
    clean = (title or "").strip()
    if not clean:
        return ""
    if SENSITIVE_TITLE_RE.search(clean):
        return "[敏感窗口已脱敏]"
    return clean


def capture_foreground_context(exclude_hwnd: int = 0) -> dict[str, Any]:
    """捕获当前前台窗口的句柄、进程名、脱敏标题与矩形区域（非 Windows 或无有效窗口返回空字典）。"""
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
    except AttributeError:
        return {}

    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd or (exclude_hwnd and hwnd == int(exclude_hwnd)):
        return {}

    length = int(user32.GetWindowTextLengthW(hwnd) or 0)
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 2)
        user32.GetWindowTextW(hwnd, buf, length + 2)
        title = sanitize_window_title(buf.value)

    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = ""
    if pid.value:
        proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if proc:
            try:
                size = wt.DWORD(512)
                pbuf = ctypes.create_unicode_buffer(512)
                if kernel32.QueryFullProcessImageNameW(proc, 0, pbuf, ctypes.byref(size)):
                    exe = Path(pbuf.value).name
            finally:
                kernel32.CloseHandle(proc)

    rect_s = wt.RECT()
    rect: tuple[int, int, int, int] | None = None
    if user32.GetWindowRect(hwnd, ctypes.byref(rect_s)):
        candidate = (int(rect_s.left), int(rect_s.top), int(rect_s.right), int(rect_s.bottom))
        if (candidate[2] - candidate[0]) >= 120 and (candidate[3] - candidate[1]) >= 80:
            rect = candidate

    if not title and not exe:
        return {}
    return {"hwnd": hwnd, "pid": pid.value, "title": title, "exe": exe, "rect": rect}


def _window_bounds(hwnd: int, pid: int) -> tuple[int, int, int, int]:
    user = ctypes.windll.user32
    handle = wt.HWND(hwnd)
    owner, rect = wt.DWORD(), wt.RECT()
    if not (hwnd and pid and user.IsWindowVisible(handle) and not user.IsIconic(handle)
            and user.GetWindowThreadProcessId(handle, ctypes.byref(owner)) and owner.value == pid
            and user.GetWindowRect(handle, ctypes.byref(rect))):
        raise ValueError("Original window unavailable")
    return _checked_bounds((rect.left, rect.top, rect.right, rect.bottom))


def _checked_bounds(rect):
    if not rect or len(rect) != 4:
        raise ValueError("Missing bounds")
    x, y, right, bottom = map(int, rect)
    if right - x < 120 or bottom - y < 80:
        raise ValueError("Invalid bounds")
    return x, y, right, bottom


def capture_screen_snapshot(
    attach_dir: Path,
    target_rect: tuple[int, int, int, int] | None = None,
    *,
    window: dict[str, Any] | None = None,
    full_screen: bool = False,
) -> Path:
    """Require exactly one target. Never widen the requested capture on error."""
    from PIL import ImageGrab

    if sum((window is not None, target_rect is not None, full_screen is True)) != 1:
        raise ValueError("Choose exactly one capture target")
    if window is not None:
        hwnd, pid = int(window.get("hwnd") or 0), int(window.get("pid") or 0)
        bounds = _window_bounds(hwnd, pid)
        # Print the window itself. A desktop crop could include overlapping windows.
        img = ImageGrab.grab(window=hwnd)
        if _window_bounds(hwnd, pid) != bounds:
            raise ValueError("Window changed during capture")
    elif target_rect is not None:
        bounds = _checked_bounds(target_rect)
        img = ImageGrab.grab(bbox=bounds, all_screens=True)
    else:
        bounds = None
        img = ImageGrab.grab(all_screens=True)
    if bounds and img.size != (bounds[2] - bounds[0], bounds[3] - bounds[1]):
        raise ValueError("Unexpected capture dimensions")

    attach_dir.mkdir(parents=True, exist_ok=True)
    path = attach_dir / f"snap_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex}.png"
    with path.open("xb") as output:
        try:
            img.save(output, format="PNG")
        except Exception:
            output.close()
            path.unlink(missing_ok=True)
            raise
    return path
