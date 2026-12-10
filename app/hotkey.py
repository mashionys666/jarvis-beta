"""Windows 全局快捷键监听（纯 ctypes Win32 API，零第三方依赖）."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import ntpath
import threading
import time
from functools import lru_cache
from typing import Callable

user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WM_TIMER = 0x0113

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

VK_MAP: dict[str, int] = {
    "space": 0x20,
    "j": 0x4A,
    "k": 0x4B,
    "enter": 0x0D,
    "esc": 0x1B, "escape": 0x1B,
    "printscreen": 0x2C, "prtsc": 0x2C,
    "f1": 0x70,
    "f2": 0x71,
    **{f"f{key}": 0x6F + key for key in range(3, 12)},
    "f12": 0x7B,
}

MOD_MAP: dict[str, int] = {
    "alt": MOD_ALT,
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
}


def parse_hotkey(spec: str) -> tuple[int, int]:
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"无效快捷键格式：{spec}")
    mods = MOD_NOREPEAT
    for m in parts[:-1]:
        if m not in MOD_MAP:
            raise ValueError(f"不支持的修饰键：{m}")
        mods |= MOD_MAP[m]
    key = parts[-1]
    if key in VK_MAP:
        vk = VK_MAP[key]
    elif len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    else:
        raise ValueError(f"不支持的按键：{key}")
    return mods, vk


class GlobalHotkeyListener:
    """在独立线程中注册 Win32 全局快捷键并在触发时执行回调。"""

    def __init__(
        self,
        callback: Callable[[], None],
        candidates: tuple[str, ...] = ("alt+space", "ctrl+alt+space", "alt+j"),
    ) -> None:
        self._callback = callback
        self._candidates = candidates
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._ready = threading.Event()
        self.active_hotkey: str | None = None
        self.error: str | None = None

    def start(self) -> str | None:
        self._thread = threading.Thread(target=self._run, name="JarvisHotkey", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self.active_hotkey

    def _run(self) -> None:
        self._thread_id = kernel32.GetCurrentThreadId()
        registered_id = 1
        registered = False

        for spec in self._candidates:
            try:
                mods, vk = parse_hotkey(spec)
            except ValueError:
                continue
            if user32.RegisterHotKey(None, registered_id, mods, vk):
                self.active_hotkey = spec.upper()
                registered = True
                break

        if not registered:
            self.error = f"未能注册任何全局快捷键（候选：{', '.join(self._candidates)}）"
            self._ready.set()
            return

        self._ready.set()
        msg = wt.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                if msg.message == WM_HOTKEY and msg.wParam == registered_id:
                    try:
                        self._callback()
                    except Exception:
                        pass
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.UnregisterHotKey(None, registered_id)

    def stop(self) -> None:
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)


def force_foreground(hwnd: int) -> None:
    """将指定窗口可靠置顶并获取键盘输入焦点。"""
    if not hwnd:
        return
    try:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        if fg_tid and fg_tid != cur_tid:
            user32.AttachThreadInput(fg_tid, cur_tid, True)
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
            user32.AttachThreadInput(fg_tid, cur_tid, False)
        else:
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
    except Exception:
        pass


@lru_cache(maxsize=None)
def _load_win32(name: str):
    # Use separate DLL wrappers so the HUD's legacy signatures stay intact.
    loader = getattr(ctypes, "WinDLL", None)
    return loader(name) if loader is not None else None


def _win32_fn(api, name, result_type, *arg_types):
    function = getattr(api, name)
    if isinstance(function, ctypes._CFuncPtr):
        function.argtypes = arg_types
        function.restype = result_type
    return function


def is_wechat_login_active(*, user32_api=None, kernel32_api=None) -> bool:
    """Identify WeChat's foreground login dialog across desktop versions."""
    try:
        u32 = _load_win32("user32") if user32_api is None else user32_api
        foreground = _win32_fn(u32, "GetForegroundWindow", wt.HWND)()
        if not foreground:
            return False
        visible = _win32_fn(u32, "IsWindowVisible", wt.BOOL, wt.HWND)
        iconic = _win32_fn(u32, "IsIconic", wt.BOOL, wt.HWND)
        if not visible(foreground) or iconic(foreground):
            return False

        name = ctypes.create_unicode_buffer(128)
        read_class = _win32_fn(u32, "GetClassNameW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
        if read_class(foreground, name, len(name)):
            if name.value in {"WeChatLoginWndForPC", "WeixinLoginWndForPC"}:
                return True
            if name.value == "WeChatMainWndForPC":
                return False

        pid = wt.DWORD()
        window_pid = _win32_fn(u32, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
        window_pid(foreground, ctypes.byref(pid))
        if not pid.value:
            return False
        k32 = _load_win32("kernel32") if kernel32_api is None else kernel32_api
        open_process = _win32_fn(k32, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
        close_handle = _win32_fn(k32, "CloseHandle", wt.BOOL, wt.HANDLE)
        query_image = _win32_fn(
            k32, "QueryFullProcessImageNameW", wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR,
            ctypes.POINTER(wt.DWORD),
        )
        process = open_process(0x1000, False, pid.value)
        if not process:
            return False
        try:
            image_path = ctypes.create_unicode_buffer(32768)
            size = wt.DWORD(len(image_path))
            if not query_image(process, 0, image_path, ctypes.byref(size)):
                return False
        finally:
            close_handle(process)

        if ntpath.basename(image_path.value).lower() not in {"wechat.exe", "weixin.exe"}:
            return False
        rect = wt.RECT()
        window_rect = _win32_fn(u32, "GetWindowRect", wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
        return bool(window_rect(foreground, ctypes.byref(rect))
                    and 180 <= rect.right - rect.left <= 560
                    and 220 <= rect.bottom - rect.top <= 720)
    except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
        return False


class SnipHotkeyManager:
    HOTKEY_ID_PRIMARY = 0x4A51
    HOTKEY_ID_FALLBACK = 0x4A52
    TIMER_ID = 0x4A53

    def __init__(
        self,
        callback: Callable[[], None],
        primary: str = "ctrl+alt+a",
        fallback: str = "ctrl+alt+x",
        *,
        poll_interval_ms: int = 1500,
        wechat_yield_grace_sec: float = 12.0,
        debounce_sec: float = 0.18,
        user32_api=None,
        kernel32_api=None,
        login_detector: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._callback = callback
        self._primary, self._fallback = primary.strip(), fallback.strip()
        self._primary_keys = self._parse_optional(self._primary)
        self._fallback_keys = self._parse_optional(self._fallback)
        self._poll_interval_ms = poll_interval_ms
        self._wechat_yield_grace_sec = wechat_yield_grace_sec
        self._debounce_sec = debounce_sec
        self._u32 = _load_win32("user32") if user32_api is None else user32_api
        self._k32 = _load_win32("kernel32") if kernel32_api is None else kernel32_api
        self._login_detector = login_detector if login_detector is not None else (
            lambda: is_wechat_login_active(user32_api=self._u32, kernel32_api=self._k32)
        )
        self._clock = clock
        self._yield_until = float("-inf")
        self._last_fire_mono = float("-inf")
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self.holding_primary = self.holding_fallback = False
        self.active_hotkey: str | None = None

    @staticmethod
    def _parse_optional(spec: str) -> tuple[int, int] | None:
        if spec.lower() not in {"", "none", "off", "0", "false"}:
            try:
                return parse_hotkey(spec)
            except ValueError:
                pass
        return None

    def _clear_hotkeys(self) -> None:
        if self.holding_primary:
            self._u32.UnregisterHotKey(None, self.HOTKEY_ID_PRIMARY)
        if self.holding_fallback:
            self._u32.UnregisterHotKey(None, self.HOTKEY_ID_FALLBACK)
        self.holding_primary = self.holding_fallback = False
        self.active_hotkey = None

    def reconcile_once(self) -> str | None:
        if self._primary_keys is None or self._u32 is None:
            self._clear_hotkeys()
            return None

        login_active = self._login_detector()
        now = self._clock()
        if login_active:
            self._yield_until = max(self._yield_until, now + self._wechat_yield_grace_sec)
        if now < self._yield_until:
            if self.holding_primary:
                self._u32.UnregisterHotKey(None, self.HOTKEY_ID_PRIMARY)
                self.holding_primary = False
        elif not self.holding_primary:
            self.holding_primary = bool(self._u32.RegisterHotKey(None, self.HOTKEY_ID_PRIMARY, *self._primary_keys))
            if self.holding_primary and self.holding_fallback:
                self._u32.UnregisterHotKey(None, self.HOTKEY_ID_FALLBACK)
                self.holding_fallback = False

        if not self.holding_primary and self._fallback_keys and not self.holding_fallback:
            self.holding_fallback = bool(self._u32.RegisterHotKey(None, self.HOTKEY_ID_FALLBACK, *self._fallback_keys))
        active = self._primary if self.holding_primary else self._fallback if self.holding_fallback else ""
        self.active_hotkey = active.upper() or None
        return self.active_hotkey

    def start(self) -> str | None:
        if self._u32 is None or self._k32 is None or self._primary_keys is None:
            return None
        if self._thread is None or not self._thread.is_alive():
            self._ready.clear()
            self._stopping.clear()
            self._last_fire_mono = float("-inf")
            self._thread = threading.Thread(target=self._run, name="JarvisSnipHotkey", daemon=True)
            self._thread.start()
        self._ready.wait(timeout=3.0)
        return self.active_hotkey

    def _run(self) -> None:
        u32 = self._u32
        msg = wt.MSG()
        timer_id = 0
        try:
            u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # Create the queue before publishing the ID.
            self._thread_id = self._k32.GetCurrentThreadId()
            if self._stopping.is_set():
                return
            self.reconcile_once()
            set_timer = _win32_fn(u32, "SetTimer", ctypes.c_size_t, wt.HWND, ctypes.c_size_t,
                                   wt.UINT, ctypes.c_void_p)
            timer_id = set_timer(None, self.TIMER_ID, self._poll_interval_ms, None)
            self._ready.set()
            while not self._stopping.is_set() and u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if timer_id and msg.message == WM_TIMER and msg.wParam == timer_id:
                    self.reconcile_once()
                elif msg.message == WM_HOTKEY:
                    self._fire(msg.wParam)
        finally:
            if timer_id:
                kill_timer = _win32_fn(u32, "KillTimer", wt.BOOL, wt.HWND, ctypes.c_size_t)
                kill_timer(None, timer_id)
            self._clear_hotkeys()
            self._thread_id = 0
            self._ready.set()

    def _fire(self, hotkey_id: int) -> None:
        if not ((hotkey_id == self.HOTKEY_ID_PRIMARY and self.holding_primary)
                or (hotkey_id == self.HOTKEY_ID_FALLBACK and self.holding_fallback)):
            return
        now = self._clock()
        if now - self._last_fire_mono >= self._debounce_sec:
            self._last_fire_mono = now
            try:
                self._callback()
            except Exception:
                pass

    def stop(self) -> None:
        self._stopping.set()
        if self._thread_id:
            self._u32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.5)
