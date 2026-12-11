"""Paint and handle the desktop orb in the existing layered particle HWND."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import lru_cache
import logging
import math
import random

from app import hud_win32_guard as win32
from app.hud_win32 import (
    _BITMAPINFO, _BITMAPINFOHEADER, _BLENDFUNCTION, _GDI32, _POINT, _SIZE,
    _USER32, _ensure_win32_sigs,
)

ORB_PIXELS = 112
PARTICLE_LIMIT = 84
BADGE_CENTER = (0.76, 0.76)
BADGE_RADIUS = 0.12
_RASTER_SIZE = 192
_WM_MOUSEACTIVATE = 0x0021
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_MOUSEMOVE = 0x0200
_WM_CAPTURECHANGED = 0x0215
_WM_DPICHANGED = 0x02E0


def expand_hit(x: int, y: int, size: int) -> bool:
    cx, cy = BADGE_CENTER
    return math.hypot(x / size - cx, y / size - cy) <= BADGE_RADIUS


@lru_cache(maxsize=8)
def _glow(halo: str):
    import numpy as np

    s = _RASTER_SIZE
    y, x = np.ogrid[:s, :s]
    distance = np.hypot(x - s / 2, y - s / 2) / s
    strength = 0.44 * np.exp(-(distance / 0.22) ** 2)
    strength += 0.28 * np.exp(-(distance / 0.089) ** 2)
    alpha = np.where(distance < 0.45, np.maximum(strength, 2 / 255), 0)
    rgba = np.empty((s, s, 4), dtype=np.uint8)
    rgb = [int(halo[i:i + 2], 16) for i in (1, 3, 5)]
    rgba[..., :3] = rgb
    rgba[..., 3] = alpha * 255
    return rgba


class OrbPainter:
    def __init__(self) -> None:
        sampler = random.Random(4)
        self._points = [
            (sampler.uniform(-1, 1), sampler.uniform(0.3, 1.1), sampler.uniform(0, math.tau))
            for _ in range(PARTICLE_LIMIT)
        ]

    def paint(self, size, phase, theme, unread, pulse, *, badge):
        import numpy as np
        from PIL import Image, ImageDraw

        s = _RASTER_SIZE
        center = s / 2
        image = Image.fromarray(_glow(theme["halo"]), "RGBA").copy()
        draw = ImageDraw.Draw(image)
        radius = s * 0.253
        for index, (z, spread, azimuth) in enumerate(self._points):
            orbit = radius * math.sqrt(1 - z * z) * spread
            angle = azimuth + phase * (0.6 + spread)
            depth = math.sin(angle)
            x = center + math.cos(angle) * orbit
            y = center + z * radius * 0.95 + depth * orbit * 0.25
            r = 1 if depth < 0.3 else 2
            color = theme["bright"] if index % 9 == 0 else theme["primary"]
            draw.ellipse((x - r, y - r, x + r, y + r), fill=color)
        bounds = (center - radius, center - radius, center + radius, center + radius)
        draw.arc(bounds, phase * 40, phase * 40 + 104, fill=theme["mid"], width=2)
        draw.arc(bounds, phase * 40 + 180, phase * 40 + 213, fill=theme["bright"], width=1)
        if pulse > 0:
            r = s * (0.27 + (1.0 - pulse) * 0.16)
            outline = (*bytes.fromhex(theme["accent"][1:]), round(pulse * 180))
            draw.ellipse((center - r, center - r, center + r, center + r), outline=outline, width=2)
        if badge:
            x, y = (component * s for component in BADGE_CENTER)
            r = BADGE_RADIUS * s - 1
            draw.ellipse((x - r, y - r, x + r, y + r), fill=theme["pill_active"], outline=theme["bright"], width=2)
            draw.line((x - 7, y + 7, x + 7, y - 7), fill=theme["bright"], width=3)
            draw.line((x - 2, y - 7, x + 7, y - 7, x + 7, y + 2), fill=theme["bright"], width=3)
            if unread:
                # Offset the red dot so the expand glyph remains legible.
                draw.ellipse((x + 13, y - 28, x + 25, y - 16), fill="#ff5269", outline=theme["bright"], width=1)
        if size != s:
            image = image.resize((size, size), Image.Resampling.BILINEAR)
        pixels = np.asarray(image)
        bgra = pixels[..., [2, 1, 0, 3]].copy(order="C")
        bgra[..., :3] = (bgra[..., :3].astype(np.uint16) * bgra[..., 3:4] + 127) // 255
        return bgra


class OrbSurface:
    """Reuse the native overlay, with a single grow-only DIB for scaled frames."""

    def __init__(self, overlay, on_pointer, on_dpi) -> None:
        self.overlay = overlay
        self.hwnd = overlay._hwnd
        self.on_pointer = on_pointer
        self.on_dpi = on_dpi
        self.visible = False
        self._painter = OrbPainter()
        self._capacity = 0
        self._screen = self._dc = self._bitmap = self._old = self._pixels = None
        self._windows = []
        self._install_hook()

    def _install_hook(self) -> None:
        _ensure_win32_sigs()
        user = ctypes.windll.user32
        user.SetCapture.argtypes = [wintypes.HWND]
        user.SetCapture.restype = wintypes.HWND
        user.GetCapture.restype = wintypes.HWND
        user.ReleaseCapture.restype = wintypes.BOOL
        controls = ctypes.windll.comctl32
        callback = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            ctypes.c_size_t, ctypes.c_size_t,
        )
        controls.SetWindowSubclass.argtypes = [wintypes.HWND, callback, ctypes.c_size_t, ctypes.c_size_t]
        controls.SetWindowSubclass.restype = wintypes.BOOL
        controls.RemoveWindowSubclass.argtypes = [wintypes.HWND, callback, ctypes.c_size_t]
        controls.RemoveWindowSubclass.restype = wintypes.BOOL
        controls.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        controls.DefSubclassProc.restype = ctypes.c_ssize_t

        def process(hwnd, msg, wparam, lparam, _id, _ref):
            if self.visible:
                try:
                    if msg == _WM_MOUSEACTIVATE:
                        return 3  # MA_NOACTIVATE
                    if msg == _WM_DPICHANGED and hwnd == self.hwnd:
                        self.on_dpi(int(wparam) & 0xFFFF)
                        return 0
                    if msg == _WM_CAPTURECHANGED:
                        self.on_pointer("cancel", None)
                    if msg in (_WM_LBUTTONDOWN, _WM_LBUTTONDBLCLK, _WM_LBUTTONUP, _WM_MOUSEMOVE):
                        point = win32.cursor_position()
                        if msg in (_WM_LBUTTONDOWN, _WM_LBUTTONDBLCLK):
                            user.SetCapture(hwnd)
                            self.on_pointer("press", point)
                        elif msg == _WM_LBUTTONUP:
                            try:
                                self.on_pointer("release", point)
                            finally:
                                user.ReleaseCapture()
                        else:
                            self.on_pointer("move", point)
                        return 0
                except Exception:
                    logging.getLogger(__name__).exception("Floating orb window message failed")
            return controls.DefSubclassProc(hwnd, msg, wparam, lparam)

        self._callback = callback(process)
        self._controls = controls
        for hwnd in {self.hwnd, self.overlay._top.winfo_id()}:
            if not controls.SetWindowSubclass(hwnd, self._callback, 1, 0):
                self.close()
                raise OSError("Could not attach floating orb window procedure")
            self._windows.append(hwnd)

    def _allocate(self, size: int) -> None:
        if size <= self._capacity:
            return
        import numpy as np

        self._release()
        self._screen = _USER32.GetDC(None)
        self._dc = _GDI32.CreateCompatibleDC(self._screen)
        info = _BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        info.bmiHeader.biWidth = size
        info.bmiHeader.biHeight = -size
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        bits = ctypes.c_void_p()
        self._bitmap = _GDI32.CreateDIBSection(self._dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        if not (self._screen and self._dc and self._bitmap and bits):
            self._release()
            raise OSError("Could not allocate floating orb bitmap")
        self._old = _GDI32.SelectObject(self._dc, self._bitmap)
        self._pixels = np.ctypeslib.as_array((ctypes.c_uint8 * (size * size * 4)).from_address(bits.value))
        self._pixels = self._pixels.reshape(size, size, 4)
        self._capacity = size

    def present(self, x, y, size, phase, theme, unread, pulse, *, badge) -> None:
        self._allocate(size)
        self._pixels[:size, :size] = self._painter.paint(size, phase, theme, unread, pulse, badge=badge)
        if not self.visible:
            win32.set_noactivate(self.hwnd)
            style = _USER32.GetWindowLongW(self.hwnd, -20)
            _USER32.SetWindowLongW(self.hwnd, -20, style | 0x00080000 | 0x00000080)
        dest, source = _POINT(x, y), _POINT(0, 0)
        bounds, blend = _SIZE(size, size), _BLENDFUNCTION(0, 0, 255, 1)
        if not _USER32.UpdateLayeredWindow(
            self.hwnd, self._screen, ctypes.byref(dest), ctypes.byref(bounds), self._dc,
            ctypes.byref(source), 0, ctypes.byref(blend), 2,
        ):
            raise OSError("Could not present floating orb frame")
        if not self.visible:
            self.visible = True
            _USER32.ShowWindow(self.hwnd, 4)  # SW_SHOWNOACTIVATE

    def _release(self) -> None:
        self._pixels = None
        if self._old:
            _GDI32.SelectObject(self._dc, self._old)
        if self._bitmap:
            _GDI32.DeleteObject(self._bitmap)
        if self._dc:
            _GDI32.DeleteDC(self._dc)
        if self._screen:
            _USER32.ReleaseDC(None, self._screen)
        self._screen = self._dc = self._bitmap = self._old = None
        self._capacity = 0

    def release_capture(self) -> None:
        user = ctypes.windll.user32
        if user.GetCapture() in self._windows:
            user.ReleaseCapture()

    def hide(self) -> None:
        if self.visible:
            self.visible = False
            self.release_capture()
            self.overlay.hide_and_release()
            _USER32.ShowWindow(self.hwnd, 0)
        self._release()

    def close(self) -> None:
        self.hide()
        for hwnd in self._windows:
            self._controls.RemoveWindowSubclass(hwnd, self._callback, 1)
        self._windows.clear()
