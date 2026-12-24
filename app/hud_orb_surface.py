"""Present the shared particle renderer in its nonactivating desktop window."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import lru_cache
import logging
import math

from app import hud_win32_guard as win32
from app.hud_tray_log import tray_logger
from app.hud_win32 import _USER32, _ensure_win32_sigs

ORB_MODE_SIZE = 260
ORB_MODE_SIZES = {"s": 210, "m": ORB_MODE_SIZE, "l": 320}
HOVER_SECONDS = 0.6
HOVER_FADE_SECONDS = 0.18
_WM_MOUSEACTIVATE = 0x0021
_WM_NCHITTEST = 0x0084
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_MOUSEMOVE = 0x0200
_WM_RBUTTONUP = 0x0205
_WM_CAPTURECHANGED = 0x0215
_WM_DPICHANGED = 0x02E0


def expand_hit(x: int, y: int, size: int) -> bool:
    return math.hypot(x / size - 0.5, y / size - 0.5) <= 0.345


def badge_scale(pulse: float) -> float:
    if pulse <= 0:
        return 1.0
    elapsed = 1.0 - pulse
    if elapsed < 0.65:
        return 0.6 + 0.5 * elapsed / 0.65
    return 1.1 - 0.1 * (elapsed - 0.65) / 0.35


def _badge_geometry(size, scale):
    # The visible ball occupies 69% of its transparent window.
    diameter = round(max(18, round(size * 0.69 * 0.15)) * scale)
    return round(size * 0.76), round(size * 0.24), diameter


@lru_cache(maxsize=8)
def _badge_font(size):
    from PIL import ImageFont

    try:
        return ImageFont.truetype("segoeui.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def _composite(frame, image, x, y):
    import numpy as np

    rgba = np.asarray(image, dtype=np.uint16)
    alpha = rgba[..., 3:4]
    height, width = rgba.shape[:2]
    dst = frame[y:y + height, x:x + width]
    premult = (rgba[..., [2, 1, 0]] * alpha + 127) // 255
    dst[..., :3] = premult + (dst[..., :3] * (255 - alpha) + 127) // 255
    dst[..., 3:4] = alpha + (dst[..., 3:4] * (255 - alpha) + 127) // 255


@lru_cache(maxsize=24)
def _badge_image(diameter, count):
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (diameter, diameter))
    draw = ImageDraw.Draw(image)
    draw.ellipse((0, 0, diameter - 1, diameter - 1), fill="#F04438", outline="#651D1A", width=1)
    draw.text(
        (diameter / 2, diameter / 2), count, font=_badge_font(max(5, round(diameter * (0.42 if len(count) > 2 else 0.60)))),
        fill="white", anchor="mm", stroke_width=0,
    )
    return image


def decorate_orb(frame, theme, dpi, *, unread=0, pulse=0.0, hint=0.0):
    """Composite only the small regions occupied by the optional decorations."""
    from PIL import Image, ImageDraw

    size = frame.shape[0]
    px = dpi / 96
    if unread:
        center_x, center_y, diameter = _badge_geometry(size, badge_scale(pulse))
        count = "99+" if unread > 99 else str(unread)
        image = _badge_image(diameter, count)
        _composite(frame, image, center_x - diameter // 2, center_y - diameter // 2)
    if hint > 0:
        extent = max(3, round(11 * px))
        image = Image.new("RGBA", (extent, extent))
        draw = ImageDraw.Draw(image)
        rgb = tuple(bytes.fromhex(theme["bright"][1:]))
        ink = (*rgb, round(140 * hint))
        end = extent - 2
        elbow = (end, 1)
        width = max(1, round(px))
        draw.line(((1, end), elbow), fill=ink, width=width)
        draw.line(((extent // 2, 1), elbow, (end, extent // 2)), fill=ink, width=width)
        _composite(frame, image, round(size * 0.80), round(size * 0.80))


class OrbSurface:
    """Use the full HUD's HWND, model, renderer, and drawing buffers."""

    def __init__(self, overlay, on_pointer, on_dpi) -> None:
        self.overlay = overlay
        self.hwnd = overlay._hwnd
        self.on_pointer = on_pointer
        self.on_dpi = on_dpi
        self.visible = False
        self._frame = None
        self._badge_scale = 0
        self._main_size = overlay.size
        self._style = None
        self._windows = []
        self._install_hook()

    def hit(self, point) -> bool:
        if point is None or self._frame is None:
            return False
        x, y, size = self._frame
        dx, dy = point[0] - x, point[1] - y
        if self._badge_scale:
            bx, by, diameter = _badge_geometry(size, self._badge_scale)
            if math.hypot(dx - bx, dy - by) <= diameter / 2:
                return True
        return expand_hit(dx, dy, size)

    def hovered(self, point) -> bool:
        return self.hit(point) and win32.window_at(point) in self._windows

    def track(self, point, now):
        if point is None or self._frame is None:
            self.overlay.set_pointer(None, now)
        else:
            x, y, _ = self._frame
            self.overlay.set_pointer((point[0] - x, point[1] - y), now)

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
                    if msg == _WM_NCHITTEST:
                        point = ctypes.c_short(lparam).value, ctypes.c_short(lparam >> 16).value
                        if not self.hit(point):
                            return -1  # HTTRANSPARENT
                    if msg == _WM_RBUTTONUP:
                        point = win32.cursor_position()
                        if self.hit(point):
                            tray_logger().info("Orb context callback hwnd=%s", hwnd)
                            self.on_pointer("menu", point)
                        return 0
                    if msg == _WM_MOUSEACTIVATE:
                        return 3  # MA_NOACTIVATE
                    if msg == _WM_DPICHANGED and hwnd == self.hwnd:
                        self.on_dpi(int(wparam) & 0xFFFF)
                        return 0
                    if msg == _WM_CAPTURECHANGED:
                        self.on_pointer("cancel", None)
                    if msg in (_WM_LBUTTONDOWN, _WM_LBUTTONDBLCLK, _WM_LBUTTONUP, _WM_MOUSEMOVE):
                        # Use the actual event, even if the pointer has already moved on.
                        x, y, _ = self._frame
                        point = x + ctypes.c_short(lparam).value, y + ctypes.c_short(lparam >> 16).value
                        if msg in (_WM_LBUTTONDOWN, _WM_LBUTTONDBLCLK):
                            if self.hit(point):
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

    def present(self, x, y, size, motion, style, decoration, *, busy, tightness, badge_scale=0, mic_level=0., cue=None) -> None:
        overlay = self.overlay
        self._frame = x, y, size
        self._badge_scale = badge_scale
        if not self.visible:
            self._style = _USER32.GetWindowLongW(self.hwnd, -20)
            win32.set_noactivate(self.hwnd)
            overlay._gesture.reset()
            overlay.set_pointer(None, 0)
        if overlay.size != size:
            overlay.release_buffers()
            overlay.size = size
        overlay._screen_x, overlay._screen_y = x, y
        overlay.render_and_blit(
            angle_y=motion.angle_y, angle_x=motion.angle_x, pulse_phase=motion.pulse_phase,
            busy=busy, voice_blend=motion.voice, tightness=tightness,
            compact=style, decorate=decoration, mic_level=mic_level, cue=cue,
        )
        if not self.visible:
            self.visible = True
            _USER32.ShowWindow(self.hwnd, 4)  # SW_SHOWNOACTIVATE

    def move_to(self, x, y, size) -> bool:
        """Move the live bitmap between animation frames without rendering on mousemove."""
        if not self.visible or size != self.overlay.size:
            return False
        if not _USER32.SetWindowPos(self.hwnd, None, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010):
            return False
        self.overlay._screen_x, self.overlay._screen_y = x, y
        self._frame = x, y, size
        return True

    def release_capture(self) -> None:
        user = ctypes.windll.user32
        if user.GetCapture() in self._windows:
            user.ReleaseCapture()

    def hide(self) -> None:
        self.visible = False
        self._frame = None
        if self._style is not None:
            self.release_capture()
            self.overlay.hide_and_release()
            _USER32.ShowWindow(self.hwnd, 0)
            _USER32.SetWindowLongW(self.hwnd, -20, self._style)
            self._style = None
        self.overlay.size = self._main_size

    def hand_back(self) -> None:
        """Keep the last frame mapped while the full HUD takes over the same HWND."""
        self.visible = False
        self.overlay.set_pointer(None, 0)
        self._frame = None
        self.release_capture()
        if self._style is not None:
            _USER32.SetWindowLongW(self.hwnd, -20, self._style)
            self._style = None
        if self.overlay.size != self._main_size:
            self.overlay.release_buffers()
            self.overlay.size = self._main_size

    def close(self) -> None:
        self.hide()
        for hwnd in self._windows:
            self._controls.RemoveWindowSubclass(hwnd, self._callback, 1)
        self._windows.clear()
