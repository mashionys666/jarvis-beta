"""Win32 window and tray support, single-instance mutex, and local wake IPC."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import socket
import sys
import threading
import time
import tkinter as tk
from io import BytesIO
from pathlib import Path
from typing import Callable

from app.config import IPC_HOST, IPC_PORT
from app.hud_widgets import build_tray_menu_items as _base_tray_menu_items, hud_text
from core.i18n import get_lang


ERROR_ALREADY_EXISTS = 183
DRAG_PX = 5


def _enable_dpi_awareness() -> None:
    try:
        enable = ctypes.windll.user32.SetProcessDpiAwarenessContext
        enable.argtypes = [ctypes.c_void_p]
        enable.restype = wintypes.BOOL
        if enable(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _trim_working_set() -> None:
    try:
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.EmptyWorkingSet.argtypes = [ctypes.c_void_p]
        psapi.EmptyWorkingSet.restype = ctypes.c_int
        psapi.EmptyWorkingSet(k32.GetCurrentProcess())
    except Exception:
        pass


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_byte),
        ("BlendFlags", ctypes.c_byte),
        ("SourceConstantAlpha", ctypes.c_byte),
        ("AlphaFormat", ctypes.c_byte),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


_WIN32_READY = False
_USER32 = ctypes.windll.user32
_GDI32 = ctypes.windll.gdi32
_SHELL32 = ctypes.windll.shell32
_KERNEL32 = ctypes.windll.kernel32


WM_DROPFILES = 0x0233
WM_NCDESTROY = 0x0082
WM_SYSCOMMAND = 0x0112
WM_ACTIVATE = 0x0006
SC_MINIMIZE = 0xF020
SC_RESTORE = 0xF120
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7
GWLP_WNDPROC = -4
GWLP_HWNDPARENT = -8
GWL_STYLE = -16
GWL_EXSTYLE = -20
MSGFLT_ALLOW = 1
_WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t
)


class Win32DropTarget:
    """Receive Explorer file drops on existing Tk window wrappers."""

    def __init__(self, root, on_drop: Callable[[list[Path]], None]) -> None:
        self._root = root
        self._on_drop = on_drop
        self._windows: dict[int, tuple[Callable, int]] = {}

        _SHELL32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        _SHELL32.DragAcceptFiles.restype = None
        _SHELL32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        _SHELL32.DragQueryFileW.restype = wintypes.UINT
        _SHELL32.DragFinish.argtypes = [wintypes.HANDLE]
        _SHELL32.DragFinish.restype = None

        self._set_window_long_ptr = _window_long_ptr_api(_USER32)
        _set_call_window_proc_signature(_USER32)
        self._change_filter = getattr(_USER32, "ChangeWindowMessageFilterEx", None)
        if self._change_filter is not None:
            self._change_filter.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p]
            self._change_filter.restype = wintypes.BOOL

    def attach(self, hwnd: int) -> bool:
        if not hwnd:
            return False
        if hwnd in self._windows:
            return True
        wndproc = _WNDPROC(self._window_proc)
        address = ctypes.cast(wndproc, ctypes.c_void_p).value
        original = self._set_window_long_ptr(hwnd, GWLP_WNDPROC, address)
        if not original:
            return False
        self._windows[hwnd] = (wndproc, original)
        if self._change_filter is not None:
            for message in (WM_DROPFILES, 0x004A, 0x0049):  # WM_COPYDATA, WM_COPYGLOBALDATA
                self._change_filter(hwnd, message, MSGFLT_ALLOW, None)
        _SHELL32.DragAcceptFiles(hwnd, True)
        return True

    def detach(self, hwnd: int | None = None) -> None:
        for window in (hwnd,) if hwnd is not None else tuple(self._windows):
            if window not in self._windows:
                continue
            _wndproc, original = self._windows[window]
            _SHELL32.DragAcceptFiles(window, False)
            if self._set_window_long_ptr(window, GWLP_WNDPROC, original):
                del self._windows[window]

    @staticmethod
    def _drop_paths(hdrop: int) -> list[Path]:
        try:
            paths: list[Path] = []
            count = _SHELL32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
            for index in range(count):
                length = _SHELL32.DragQueryFileW(hdrop, index, None, 0)
                if not length:
                    continue
                buffer = ctypes.create_unicode_buffer(length + 1)
                if _SHELL32.DragQueryFileW(hdrop, index, buffer, len(buffer)):
                    paths.append(Path(buffer.value))
            return paths
        finally:
            _SHELL32.DragFinish(hdrop)

    def _window_proc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == WM_DROPFILES:
            try:
                paths = self._drop_paths(wparam)
                if paths:
                    self._root.after(0, self._on_drop, paths)
            except Exception:
                pass  # Native callbacks must return even after the Tk event loop closes.
            return 0

        # Hold the callback alive through WM_NCDESTROY even after detach removes it.
        _wndproc, original = self._windows[hwnd]
        if message == WM_NCDESTROY:
            self.detach(hwnd)
            try:
                return _USER32.CallWindowProcW(original, hwnd, message, wparam, lparam)
            finally:
                self._windows.pop(hwnd, None)
        return _USER32.CallWindowProcW(original, hwnd, message, wparam, lparam)


def _window_long_ptr_api(user32):
    set_window_long = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    set_window_long.restype = ctypes.c_ssize_t
    return set_window_long


def _set_call_window_proc_signature(user32) -> None:
    user32.CallWindowProcW.argtypes = [
        ctypes.c_void_p, wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t,
    ]
    user32.CallWindowProcW.restype = ctypes.c_ssize_t


def with_taskbar_bits(style: int, exstyle: int) -> tuple[int, int]:
    return style | 0x00020000 | 0x00080000, (exstyle | 0x00040000) & ~0x00000080


def _setup_taskbar_window(hwnd: int, *, user32=None) -> None:
    """Give the offscreen proxy the taskbar button and its Minimize command."""
    if not hwnd or sys.platform != "win32":
        return
    if user32 is None:
        _ensure_win32_sigs()
        user32 = _USER32
    _window_long_ptr_api(user32)(hwnd, GWLP_HWNDPARENT, 0)
    style, exstyle = with_taskbar_bits(user32.GetWindowLongW(hwnd, GWL_STYLE), user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
    user32.SetWindowLongW(hwnd, GWL_STYLE, style)
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, exstyle)
    user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0027)


def set_hud_window_owner(hwnd: int, proxy_hwnd: int) -> None:
    """Keep the HUD's outer wrapper attached to the single taskbar proxy."""
    _ensure_win32_sigs()
    _window_long_ptr_api(_USER32)(hwnd, GWLP_HWNDPARENT, proxy_hwnd)
    exstyle = _USER32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    _USER32.SetWindowLongW(hwnd, GWL_EXSTYLE, (exstyle | 0x00000080) & ~0x00040000)
    _USER32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0027)


def create_taskbar_proxy(root, icon_path: Path | None, on_close) -> tuple[tk.Toplevel, int]:
    """Create a mapped, offscreen window that can carry the shell button."""
    proxy = tk.Toplevel(root)
    try:
        proxy.withdraw()
        proxy.overrideredirect(True)
        proxy.title(root.title())
        if icon_path is not None and icon_path.exists():
            try:
                proxy.iconbitmap(str(icon_path))
            except tk.TclError:
                pass
        proxy.geometry("1x1+32000+32000")
        proxy.attributes("-alpha", 0.0)
        proxy.protocol("WM_DELETE_WINDOW", on_close)
        proxy.deiconify()
        proxy.update_idletasks()
        hwnd = proxy.winfo_id()
        _ensure_win32_sigs()
        hwnd = int(_USER32.GetAncestor(hwnd, 2) or _USER32.GetParent(hwnd) or hwnd)
        _USER32.SetWindowPos(hwnd, None, 32000, 32000, 1, 1, 0x0014)  # SWP_NOACTIVATE | SWP_NOZORDER
        return proxy, hwnd
    except Exception:
        proxy.destroy()
        raise


class Win32SysCmdHook:
    """Subclass the Tk wrappers for minimize and taskbar activation."""

    def __init__(
        self,
        on_minimize,
        on_restore,
        is_syncing=lambda: False,
        *,
        is_visible=lambda: False,
        last_shown_mono=lambda: float("-inf"),
        last_hidden_mono=lambda: float("-inf"),
        user32=None,
    ) -> None:
        if user32 is None:
            _ensure_win32_sigs()
        self._user32 = _USER32 if user32 is None else user32
        self._set_window_long_ptr = _window_long_ptr_api(self._user32)
        _set_call_window_proc_signature(self._user32)
        self._on_minimize = on_minimize
        self._on_restore = on_restore
        self._is_syncing = is_syncing
        self._is_visible = is_visible
        self._last_shown_mono = last_shown_mono
        self._last_hidden_mono = last_hidden_mono
        self._last_action = None
        self._last_action_at = 0.0
        self._windows: dict[int, tuple[Callable, int, bool]] = {}

    def attach(self, hwnd: int, *, owner: bool = False) -> bool:
        if not hwnd:
            return False
        if hwnd in self._windows:
            return True
        if owner:
            _setup_taskbar_window(hwnd, user32=self._user32)
        proc = _WNDPROC(self._wndproc)
        address = ctypes.cast(proc, ctypes.c_void_p).value
        original = self._set_window_long_ptr(hwnd, GWLP_WNDPROC, address)
        if not original:
            return False
        self._windows[hwnd] = (proc, original, owner)
        return True

    def detach(self, hwnd: int | None = None) -> None:
        for window in (hwnd,) if hwnd is not None else reversed(tuple(self._windows)):
            entry = self._windows.get(window)
            if entry and self._set_window_long_ptr(window, GWLP_WNDPROC, entry[1]):
                del self._windows[window]

    def _dispatch(self, action: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        action_key = action, self._last_shown_mono()
        if self._is_syncing() or (self._last_action == action_key and now - self._last_action_at < 0.25):
            return False
        self._last_action, self._last_action_at = action_key, now
        callback = self._on_minimize if action == SC_MINIMIZE else self._on_restore
        callback()
        return True

    def _wndproc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        # The local reference keeps the native callback alive while it unhooks.
        _proc, original, owner = self._windows[hwnd]
        command = wparam & 0xFFF0 if message == WM_SYSCOMMAND else None
        if command == SC_MINIMIZE:
            try:
                if self._dispatch(SC_MINIMIZE) and owner:
                    self._user32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
            except Exception:
                pass
            return 0
        activated = message == WM_ACTIVATE and bool(wparam & 0xFFFF)
        if owner and (command == SC_RESTORE or activated):
            try:
                if not self._is_syncing():
                    now = time.monotonic()
                    if not self._is_visible():
                        if command == SC_RESTORE or (activated and now - self._last_hidden_mono() > 0.40):
                            self._dispatch(SC_RESTORE, now)
                    elif activated and now - self._last_shown_mono() > 0.30 and self._dispatch(SC_MINIMIZE, now):
                        self._user32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
            except Exception:
                pass
        if message == WM_NCDESTROY:
            self.detach(hwnd)
            try:
                return self._user32.CallWindowProcW(original, hwnd, message, wparam, lparam)
            finally:
                self._windows.pop(hwnd, None)
        return self._user32.CallWindowProcW(original, hwnd, message, wparam, lparam)


def _ensure_win32_sigs() -> None:
    global _WIN32_READY
    if _WIN32_READY:
        return
    _USER32.GetDC.argtypes = [ctypes.c_void_p]
    _USER32.GetDC.restype = ctypes.c_void_p
    _USER32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _USER32.ReleaseDC.restype = ctypes.c_int
    _USER32.GetParent.argtypes = [ctypes.c_void_p]
    _USER32.GetParent.restype = ctypes.c_void_p
    _USER32.GetAncestor.argtypes = [ctypes.c_void_p, wintypes.UINT]
    _USER32.GetAncestor.restype = ctypes.c_void_p
    _USER32.GetForegroundWindow.restype = ctypes.c_void_p
    _USER32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _USER32.GetWindowLongW.restype = ctypes.c_long
    _USER32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
    _USER32.SetWindowLongW.restype = ctypes.c_long
    _USER32.SetWindowPos.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _USER32.SetWindowPos.restype = wintypes.BOOL
    _USER32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _USER32.ShowWindow.restype = wintypes.BOOL
    _USER32.IsIconic.argtypes = [ctypes.c_void_p]
    _USER32.IsIconic.restype = wintypes.BOOL
    _USER32.UpdateLayeredWindow.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(_POINT),
        ctypes.POINTER(_SIZE),
        ctypes.c_void_p,
        ctypes.POINTER(_POINT),
        wintypes.DWORD,
        ctypes.POINTER(_BLENDFUNCTION),
        wintypes.DWORD,
    ]
    _USER32.UpdateLayeredWindow.restype = wintypes.BOOL
    _GDI32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _GDI32.CreateCompatibleDC.restype = ctypes.c_void_p
    _GDI32.CreateDIBSection.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _GDI32.CreateDIBSection.restype = ctypes.c_void_p
    _GDI32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _GDI32.SelectObject.restype = ctypes.c_void_p
    _GDI32.DeleteObject.argtypes = [ctypes.c_void_p]
    _GDI32.DeleteObject.restype = wintypes.BOOL
    _GDI32.DeleteDC.argtypes = [ctypes.c_void_p]
    _GDI32.DeleteDC.restype = wintypes.BOOL
    _WIN32_READY = True


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


def _icon_from_image(image):
    size = 32
    with BytesIO() as buffer:
        image.resize((size, size)).save(buffer, format="ICO", sizes=[(size, size)], bitmap_format="bmp")
        ico = buffer.getvalue()
    # The single ICO directory entry ends with the byte offset of the bitmap resource.
    resource = ico[int.from_bytes(ico[18:22], "little"):]
    # Supply the DWORD-aligned, 1-bit mask after Pillow's 32-bit alpha bitmap.
    resource += bytes(size * 4)
    create_icon = _USER32.CreateIconFromResourceEx
    create_icon.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD, ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    create_icon.restype = wintypes.HICON
    return create_icon(ctypes.create_string_buffer(resource), len(resource), True, 0x00030000, size, size, 0)


_WM_TRAY_REFRESH_ICON = 0x8000


_ORB_SIZE_COMMANDS = {1014: "s", 1015: "m", 1016: "l"}


def build_tray_menu_items(lang: str | None = None, *, orb: bool = False, low_power: bool = False):
    items = _base_tray_menu_items(lang, orb=orb)
    extra = []
    if orb:
        extra.extend((command, hud_text(key, lang)) for command, key in (
            (1012, "orb_expand"), (1013, "orb_size"), (1017, "orb_unpin"),
        ))
    if low_power:
        extra.extend((command, hud_text(key, lang)) for command, key in (
            (1010, "low_power_auto"), (1011, "low_power_suspend"),
        ))
    return items[:-2] + extra + items[-2:]


class _Win32TrayIcon:
    """Windows tray icon with a left-click toggle and a right-click menu."""

    def __init__(
        self,
        *,
        ico_path: Path | None,
        image=None,
        tooltip: str | None = None,
        on_toggle=None,
        on_cockpit=None,
        on_blackbox=None,
        on_reset=None,
        on_quit=None,
        on_switch_lang=None,
        on_recover_orb=None,
        on_toggle_orb=None,
        on_dnd=None,
        dnd_checked=None,
        on_display_change=None,
        on_low_power=None,
        on_suspend=None,
        low_power_checked=None,
        on_orb_size=None,
        orb_size=None,
        on_expand_orb=None,
        on_unpin_orb=None,
    ) -> None:
        self._ico_path = ico_path
        self._image = image
        self._base_tooltip = (hud_text("tray_tooltip") if tooltip is None else tooltip)[:120]
        self._tooltip = self._base_tooltip
        self._suspended_tooltip = None
        self._callbacks = {
            1001: on_toggle,
            1002: on_cockpit,
            1003: on_blackbox,
            1004: on_reset,
            1005: on_quit,
            1006: on_switch_lang,
            1007: on_recover_orb,
            1008: on_toggle_orb,
            1009: on_dnd,
            1010: on_low_power,
            1011: on_suspend,
            1012: on_expand_orb,
            1017: on_unpin_orb,
        }
        if on_orb_size is not None:
            self._callbacks.update({
                cmd: lambda size=size: on_orb_size(size) for cmd, size in _ORB_SIZE_COMMANDS.items()
            })
        self._dnd_checked = dnd_checked
        self._low_power_checked = low_power_checked
        self._orb_size = orb_size
        self._on_display_change = on_display_change
        self._hwnd: int | None = None
        self._nid: _NOTIFYICONDATAW | None = None
        self._hicon = None
        self._owns_hicon = False
        self._pystray_icon = None
        self._wndproc_ref = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None or self._pystray_icon is not None:
            return
        if self._on_display_change is None and self._image is not None and self._start_pystray():
            return
        self._thread = threading.Thread(target=self._run, name="JarvisTrayIcon", daemon=True)
        self._thread.start()

    def _start_pystray(self) -> bool:
        try:
            import pystray
        except ImportError:
            return False

        def item(cmd_id, label):
            toggle = cmd_id in (1009, 1010) or cmd_id in _ORB_SIZE_COMMANDS
            return pystray.MenuItem(
                label, lambda _icon, _item: self._callbacks[cmd_id](),
                default=cmd_id == 1001, radio=cmd_id in _ORB_SIZE_COMMANDS,
                checked=(lambda _item: self._checked(cmd_id)) if toggle else None,
            )

        def items():
            lang = get_lang()
            for cmd_id, label in self._menu_items(lang):
                if cmd_id == 1013 and self._orb_size is not None:
                    submenu = pystray.Menu(lambda: [item(cmd, name) for cmd, name in self._size_items(get_lang())])
                    yield pystray.MenuItem(label, submenu)
                elif self._callbacks.get(cmd_id) is not None:
                    yield item(cmd_id, label)
                elif not cmd_id:
                    yield pystray.Menu.SEPARATOR

        def setup(tray):
            if self._stop.is_set():
                tray.stop()
            else:
                tray.visible = True

        try:
            icon = pystray.Icon("JarvisOS", self._image, self._tooltip, pystray.Menu(items))
            icon.run_detached(setup=setup)
        except (OSError, RuntimeError):
            return False
        self._pystray_icon = icon
        return True

    def set_tooltip(self, text: str) -> None:
        """热更新托盘提示文案（NIM_MODIFY），语言切换后即时生效。"""
        self._base_tooltip = (text or "")[:120]
        self._apply_tooltip()

    def set_suspended_tooltip(self, text: str | None) -> None:
        if text != self._suspended_tooltip:
            self._suspended_tooltip = text
            self._apply_tooltip()

    def _apply_tooltip(self) -> None:
        self._tooltip = (self._suspended_tooltip or self._base_tooltip)[:120]
        if self._pystray_icon is not None:
            self._pystray_icon.title = self._tooltip
            self._pystray_icon.update_menu()
            return
        nid = self._nid
        if nid is None or sys.platform != "win32":
            return
        try:
            nid.szTip = self._tooltip
            _SHELL32.Shell_NotifyIconW(0x01, ctypes.byref(nid))  # NIM_MODIFY
        except Exception:
            pass

    def set_image(self, image) -> None:
        self._image = image
        if self._pystray_icon is not None:
            self._pystray_icon.icon = image
        elif self._hwnd:
            _USER32.PostMessageW(self._hwnd, _WM_TRAY_REFRESH_ICON, 0, 0)

    def _refresh_native_icon(self) -> None:
        if self._nid is None or self._image is None:
            return
        icon = _icon_from_image(self._image)
        if not icon:
            return
        previous, owned = self._hicon, self._owns_hicon
        self._hicon, self._owns_hicon = icon, True
        self._nid.hIcon = icon
        try:
            _SHELL32.Shell_NotifyIconW(0x01, ctypes.byref(self._nid))  # NIM_MODIFY
        finally:
            if owned:
                _USER32.DestroyIcon(previous)

    def stop(self) -> None:
        self._stop.set()
        if self._pystray_icon is not None:
            self._pystray_icon.stop()
        hwnd = self._hwnd
        if hwnd and sys.platform == "win32":
            try:
                _USER32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass

    _menu_user32 = staticmethod(lambda: _USER32)

    def _menu_items(self, lang):
        return build_tray_menu_items(
            lang, orb=self._callbacks.get(1007) is not None, low_power=self._callbacks.get(1010) is not None,
        )

    @staticmethod
    def _size_items(lang):
        return [(cmd, hud_text("orb_size_" + size, lang)) for cmd, size in _ORB_SIZE_COMMANDS.items()]

    def _checked(self, cmd):
        if cmd == 1009 and self._dnd_checked:
            return bool(self._dnd_checked())
        if cmd == 1010 and self._low_power_checked:
            return bool(self._low_power_checked())
        return bool(cmd in _ORB_SIZE_COMMANDS and self._orb_size and self._orb_size() == _ORB_SIZE_COMMANDS[cmd])

    def _show_menu(self, hwnd: int) -> None:
        user32 = self._menu_user32()
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            mf_string = 0x0000
            mf_sep = 0x0800
            # 每次右键都实时读取当前语言，实现免重启热切换
            lang = get_lang()
            for cmd_id, label in self._menu_items(lang):
                if cmd_id == 0:
                    user32.AppendMenuW(hmenu, mf_sep, 0, None)
                elif cmd_id == 1013 and self._orb_size is not None:
                    submenu = user32.CreatePopupMenu()
                    if submenu:
                        for size_cmd, name in self._size_items(lang):
                            user32.AppendMenuW(submenu, 0x0008 if self._checked(size_cmd) else 0, size_cmd, name)
                        if not user32.AppendMenuW(hmenu, 0x0010, submenu, label):
                            user32.DestroyMenu(submenu)
                elif cmd_id < 1010 or self._callbacks.get(cmd_id) is not None:
                    checked = self._checked(cmd_id)
                    user32.AppendMenuW(hmenu, mf_string | (0x0008 if checked else 0), cmd_id, label)
            pt = _POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = user32.TrackPopupMenu(hmenu, 0x0100 | 0x0002, pt.x, pt.y, 0, hwnd, None)
            user32.PostMessageW(hwnd, 0x0000, 0, 0)
            cb = self._callbacks.get(int(cmd))
            if cb is not None:
                cb()
        finally:
            user32.DestroyMenu(hmenu)

    def _run(self) -> None:
        wm_tray = 0x0400 + 20
        wm_destroy = 0x0002
        wm_close = 0x0010
        wm_lbuttonup = 0x0202
        wm_rbuttonup = 0x0205
        wm_contextmenu = 0x007B

        wndproc_t = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        class _WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", wndproc_t),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        _USER32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        _USER32.DefWindowProcW.restype = ctypes.c_ssize_t
        _USER32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
        _USER32.RegisterClassW.restype = wintypes.ATOM
        _USER32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
        ]
        _USER32.CreateWindowExW.restype = wintypes.HWND
        _USER32.DestroyWindow.argtypes = [wintypes.HWND]
        _USER32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        _USER32.PostQuitMessage.argtypes = [ctypes.c_int]
        _USER32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        _USER32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        _USER32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        _USER32.CreatePopupMenu.restype = wintypes.HMENU
        _USER32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        _USER32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
        _USER32.DestroyMenu.argtypes = [wintypes.HMENU]
        _USER32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        _USER32.SetForegroundWindow.argtypes = [wintypes.HWND]
        _USER32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        _USER32.LoadImageW.restype = wintypes.HICON
        _USER32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        _USER32.LoadIconW.restype = wintypes.HICON
        _USER32.DestroyIcon.argtypes = [wintypes.HICON]
        _USER32.DestroyIcon.restype = wintypes.BOOL
        _USER32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        _USER32.RegisterWindowMessageW.restype = wintypes.UINT
        _SHELL32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        _SHELL32.Shell_NotifyIconW.restype = wintypes.BOOL
        _KERNEL32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        _KERNEL32.GetModuleHandleW.restype = wintypes.HMODULE

        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        try:
            wm_taskbar_created = _USER32.RegisterWindowMessageW("TaskbarCreated")

            def _wndproc(hwnd, msg, wparam, lparam):
                try:
                    if msg == wm_tray:
                        ev = int(lparam) & 0xFFFF
                        if ev == wm_lbuttonup:
                            cb = self._callbacks.get(1001)
                            if cb is not None:
                                cb()
                            return 0
                        if ev in (wm_rbuttonup, wm_contextmenu):
                            self._show_menu(hwnd)
                            return 0
                    elif wm_taskbar_created and msg == wm_taskbar_created:
                        if self._nid is not None:
                            _SHELL32.Shell_NotifyIconW(0x00, ctypes.byref(self._nid))
                        return 0
                    elif msg == 0x007E or (msg == 0x0218 and wparam in {7, 18}):
                        # WM_DISPLAYCHANGE, PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC
                        if self._on_display_change is not None:
                            self._on_display_change()
                        return 1
                    elif msg == _WM_TRAY_REFRESH_ICON:
                        self._refresh_native_icon()
                        return 0
                    elif msg == wm_close:
                        _USER32.DestroyWindow(hwnd)
                        return 0
                    elif msg == wm_destroy:
                        if self._nid is not None:
                            _SHELL32.Shell_NotifyIconW(0x02, ctypes.byref(self._nid))  # NIM_DELETE
                        _USER32.PostQuitMessage(0)
                        return 0
                except Exception:
                    return 0
                return _USER32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc_ref = wndproc_t(_wndproc)
            hinst = _KERNEL32.GetModuleHandleW(None)
            cls_name = f"JarvisOSTrayCls_{os.getpid()}_{id(self)}"
            wc = _WNDCLASSW()
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            _USER32.RegisterClassW(ctypes.byref(wc))

            hwnd = _USER32.CreateWindowExW(0, cls_name, "JarvisTrayMsg", 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                return
            self._hwnd = hwnd

            hicon = _icon_from_image(self._image) if self._image is not None else None
            if not hicon and self._ico_path is not None and self._ico_path.exists():
                hicon = _USER32.LoadImageW(None, str(self._ico_path), 1, 16, 16, 0x0010)
            self._owns_hicon = bool(hicon)
            if not hicon:
                hicon = _USER32.LoadIconW(None, ctypes.c_void_p(32512))
            self._hicon = hicon

            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = 0x01 | 0x02 | 0x04  # NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = wm_tray
            nid.hIcon = hicon
            nid.szTip = self._tooltip
            self._nid = nid
            # Explorer may not be ready during early startup. Keep the broadcast listener alive.
            _SHELL32.Shell_NotifyIconW(0x00, ctypes.byref(nid))  # NIM_ADD

            msg = wintypes.MSG()
            while not self._stop.is_set():
                ret = _USER32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                _USER32.TranslateMessage(ctypes.byref(msg))
                _USER32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._nid is not None:
                try:
                    _SHELL32.Shell_NotifyIconW(0x02, ctypes.byref(self._nid))
                except Exception:
                    pass
            if self._hicon and self._owns_hicon:
                try:
                    _USER32.DestroyIcon(self._hicon)
                except Exception:
                    pass
            self._hwnd = None
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


class SingleInstanceGuard:
    def __init__(self, name: str = "Local\\JarvisOS_DesktopHUD_Mutex") -> None:
        self._handle = ctypes.windll.kernel32.CreateMutexW(None, False, name)
        self.already_running = ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS

    def release(self) -> None:
        if self._handle:
            ctypes.windll.kernel32.CloseHandle(self._handle)
            self._handle = None


class LocalWakeServer:
    """纯阻塞式本机回环监听（闲置 0.00% CPU、0 定时唤醒）。"""

    def __init__(self, on_command) -> None:
        self._on_command = on_command
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((IPC_HOST, IPC_PORT))
            sock.listen(5)
            self._sock = sock
        except OSError:
            return False

        self._thread = threading.Thread(target=self._serve, name="JarvisWakeIPC", daemon=True)
        self._thread.start()
        return True

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(1.0)
                    data = conn.recv(128).decode("utf-8", errors="ignore").strip().upper()
                    if data:
                        self._on_command(data)
                    conn.sendall(b"OK\n")
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
