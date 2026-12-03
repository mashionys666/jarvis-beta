"""Windows 全局快捷键监听（纯 ctypes Win32 API，零第三方依赖）."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
from typing import Callable

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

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
    "f1": 0x70,
    "f2": 0x71,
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
