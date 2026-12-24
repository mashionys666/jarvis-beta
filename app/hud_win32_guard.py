"""Physical-pixel monitor geometry and nonactivating window operations."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import lru_cache
import os
import sys

WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
TOPMOST_FLAGS = SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE

_GWL_EXSTYLE = -20
_MONITOR_DEFAULTTONEAREST = 2
_BUSY_STATES = {1, 2, 3, 4}  # Locked, busy, exclusive D3D, presentation.


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("monitor", wintypes.RECT),
        ("work", wintypes.RECT), ("flags", wintypes.DWORD),
    ]


class _LastInput(ctypes.Structure):
    _fields_ = [("size", wintypes.UINT), ("stamp", wintypes.DWORD)]


@lru_cache(maxsize=1)
def _user32():
    if sys.platform != "win32":
        return None
    # ctypes.windll caches mutable function signatures shared by every GUI thread.
    user = ctypes.WinDLL("user32")
    user.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetWindowLongW.restype = ctypes.c_long
    user.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user.SetWindowLongW.restype = ctypes.c_long
    user.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user.SetWindowPos.restype = wintypes.BOOL
    user.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user.MonitorFromPoint.restype = wintypes.HANDLE
    user.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
    user.MonitorFromRect.restype = wintypes.HANDLE
    user.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
    user.GetMonitorInfoW.restype = wintypes.BOOL
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetLastInputInfo.argtypes = [ctypes.POINTER(_LastInput)]
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user.GetCursorPos.restype = wintypes.BOOL
    user.WindowFromPoint.argtypes = [wintypes.POINT]
    user.WindowFromPoint.restype = wintypes.HWND
    user.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user.GetAsyncKeyState.restype = ctypes.c_short
    if hasattr(user, "GetDpiForSystem"):
        user.GetDpiForSystem.restype = wintypes.UINT
    return user


def apply_topmost_noactivate(hwnd: int) -> bool:
    user = _user32()
    if not hwnd or user is None:
        return False
    set_noactivate(hwnd)
    return bool(user.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, TOPMOST_FLAGS))


def set_noactivate(hwnd: int) -> None:
    user = _user32()
    if hwnd and user is not None:
        style = user.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        if not style & WS_EX_NOACTIVATE:
            user.SetWindowLongW(hwnd, _GWL_EXSTYLE, style | WS_EX_NOACTIVATE)


def fullscreen_busy(*, exclusive_only=False) -> bool:
    if sys.platform != "win32":
        return False
    state = ctypes.c_int()
    busy_states = {3, 4} if exclusive_only else _BUSY_STATES
    return ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0 and state.value in busy_states


def clamp_to_rect(x, y, w, h, workarea):
    left, top, right, bottom = workarea
    return min(max(x, left), max(left, right - w)), min(max(y, top), max(top, bottom - h))


def _monitor_at(x, y, w=0, h=0):
    user = _user32()
    if user is None:
        return None
    if w > 0 and h > 0:
        bounds = wintypes.RECT(x, y, x + w, y + h)
        return user.MonitorFromRect(ctypes.byref(bounds), _MONITOR_DEFAULTTONEAREST)
    return user.MonitorFromPoint(wintypes.POINT(x, y), _MONITOR_DEFAULTTONEAREST)


def _workarea_for_rect(x, y, w, h):
    monitor = _monitor_at(x, y, w, h)
    if not monitor:
        return None
    info = _MonitorInfo()
    info.size = ctypes.sizeof(info)
    if not _user32().GetMonitorInfoW(monitor, ctypes.byref(info)):
        return None
    rect = info.work
    return rect.left, rect.top, rect.right, rect.bottom


def clamp_to_visible_workarea(x, y, w, h):
    """Return physical coordinates on the monitor with the most overlap."""
    work = _workarea_for_rect(x, y, w, h)
    return clamp_to_rect(x, y, w, h, work) if work is not None else (x, y)


def monitor_dpi(x, y) -> int:
    monitor = _monitor_at(x, y)
    if monitor:
        dx, dy = wintypes.UINT(), wintypes.UINT()
        try:
            query = ctypes.windll.shcore.GetDpiForMonitor
            query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
            query.restype = ctypes.c_long
            if query(monitor, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0 and dx.value:
                return dx.value
        except (AttributeError, OSError):
            pass
    return 96


def drag_threshold(dpi: int) -> tuple[int, int]:
    user = _user32()
    if user is None:
        return (4, 4)
    query_dpi = getattr(user, "GetDpiForSystem", lambda: 96)
    system_dpi = query_dpi() or 96
    return tuple(max(1, round(user.GetSystemMetrics(metric) * dpi / system_dpi)) for metric in (68, 69))


def cursor_position() -> tuple[int, int] | None:
    user = _user32()
    point = wintypes.POINT()
    return (point.x, point.y) if user is not None and user.GetCursorPos(ctypes.byref(point)) else None


def window_at(point) -> int | None:
    user = _user32()
    return user.WindowFromPoint(wintypes.POINT(*point)) if user is not None else None


def left_button_down() -> bool:
    user = _user32()
    return user is not None and bool(user.GetAsyncKeyState(0x01) & 0x8000)


def foreground_is(hwnd: int) -> bool:
    user = _user32()
    return user is not None and user.GetForegroundWindow() == hwnd


def request_interaction_timer():
    """Request finer scheduling for a short drag, only on per-process Windows."""
    if sys.platform != "win32" or sys.getwindowsversion().build < 19041:
        return None
    try:
        timer = ctypes.windll.winmm
        end = timer.timeEndPeriod
        if timer.timeBeginPeriod(1) == 0:
            return lambda: end(1)
    except (AttributeError, OSError):
        pass
    return None


def other_app_in_use() -> bool:
    """Sample input age and foreground ownership only. No hooks or window titles."""
    user = _user32()
    if user is None:
        return False
    last = _LastInput(ctypes.sizeof(_LastInput), 0)
    if not user.GetLastInputInfo(ctypes.byref(last)):
        return False
    age = (ctypes.windll.kernel32.GetTickCount() - last.stamp) & 0xffffffff
    if age >= 5000:
        return False
    hwnd, pid = user.GetForegroundWindow(), wintypes.DWORD()
    if not hwnd or not user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or pid.value == os.getpid():
        return False
    name = ctypes.create_unicode_buffer(40)
    user.GetClassNameW(hwnd, name, len(name))
    return name.value not in {"Progman", "WorkerW"}


def cursor_in_window(hwnd: int) -> bool:
    user = _user32()
    point = cursor_position()
    bounds = wintypes.RECT()
    if point is None or user is None or not user.GetWindowRect(hwnd, ctypes.byref(bounds)):
        return False
    return bounds.left <= point[0] < bounds.right and bounds.top <= point[1] < bounds.bottom


def cockpit_foreground() -> bool:
    from core.i18n import t
    from core.identity import get_agent_display_name

    user = _user32()
    if user is None:
        return False
    title = ctypes.create_unicode_buffer(256)
    hwnd = user.GetForegroundWindow()
    if not hwnd or not user.GetWindowTextW(hwnd, title, len(title)):
        return False
    if not title.value.endswith((" 后台", " Console")):
        return False
    name = get_agent_display_name()
    return any(title.value == t("cockpit.topbar.title", lang, agent_name=name) for lang in ("zh-CN", "en"))
