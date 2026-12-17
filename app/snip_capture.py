"""Frozen Windows desktop region capture, annotation, and clipboard delivery."""

from __future__ import annotations

import ctypes
import math
import time
import tkinter as tk
from collections.abc import Collection, Sequence
from contextlib import closing, contextmanager
from ctypes import wintypes as wt
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tkinter import filedialog

from PIL import Image, ImageDraw, ImageEnhance, ImageGrab, ImageTk

from app.hotkey import _load_win32, _win32_fn, force_foreground
from app.hud_attachments import prune_attachment_cache
from app.hud_win32_guard import monitor_dpi
from app.screen_context import capture_foreground_context
from app.snip_toolbar import SnipToolbar

Rect = tuple[int, int, int, int]
Point = tuple[int, int]
INK = "#FF3B30"
SELECTION = "#00E676"
HANDLE_SIZE = 4


def _trim_working_set() -> None:
    if _load_win32("user32"):
        from app.hud_win32 import _trim_working_set as trim

        trim()


def _clipboard_owner(u32, k32):
    create = _win32_fn(
        u32, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU,
        wt.HINSTANCE, ctypes.c_void_p,
    )
    module = _win32_fn(k32, "GetModuleHandleW", wt.HMODULE, wt.LPCWSTR)
    # EmptyClipboard requires a window owner for subsequent SetClipboardData.
    return create(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, module(None), None)


def _set_clipboard_payload(u32, k32, data_format: int, payload: bytes) -> bool:
    alloc = _win32_fn(k32, "GlobalAlloc", wt.HGLOBAL, wt.UINT, ctypes.c_size_t)
    lock = _win32_fn(k32, "GlobalLock", ctypes.c_void_p, wt.HGLOBAL)
    unlock = _win32_fn(k32, "GlobalUnlock", wt.BOOL, wt.HGLOBAL)
    free = _win32_fn(k32, "GlobalFree", wt.HGLOBAL, wt.HGLOBAL)
    publish = _win32_fn(u32, "SetClipboardData", wt.HANDLE, wt.UINT, wt.HANDLE)
    handle = alloc(0x0002, len(payload))  # GMEM_MOVEABLE
    if not handle:
        return False
    transferred = False
    try:
        address = lock(handle)
        if not address:
            return False
        try:
            ctypes.memmove(address, payload, len(payload))
        finally:
            unlock(handle)
        transferred = bool(publish(data_format, handle))
        return transferred
    finally:
        if not transferred:
            free(handle)


def copy_image_to_clipboard(img: Image.Image, *, user32_api=None, kernel32_api=None) -> bool:
    u32 = _load_win32("user32") if user32_api is None else user32_api
    k32 = _load_win32("kernel32") if kernel32_api is None else kernel32_api
    if u32 is None or k32 is None:
        return False
    with BytesIO() as bmp, BytesIO() as png:
        img.convert("RGB").save(bmp, format="BMP")
        png_image = img if img.mode in {"1", "L", "LA", "I", "I;16", "P", "RGB", "RGBA"} else img.convert("RGB")
        png_image.save(png, format="PNG")
        dib_bytes, png_bytes = bmp.getvalue()[14:], png.getvalue()

    open_clipboard = _win32_fn(u32, "OpenClipboard", wt.BOOL, wt.HWND)
    empty = _win32_fn(u32, "EmptyClipboard", wt.BOOL)
    close = _win32_fn(u32, "CloseClipboard", wt.BOOL)
    register = _win32_fn(u32, "RegisterClipboardFormatW", wt.UINT, wt.LPCWSTR)
    native = isinstance(u32, ctypes.CDLL)
    owner = _clipboard_owner(u32, k32) if native else None
    if native and not owner:
        return False
    try:
        for attempt in range(5):
            if open_clipboard(owner):
                break
            if attempt < 4:
                time.sleep(0.015)
        else:
            return False
        try:
            if not empty():
                return False
            copied = _set_clipboard_payload(u32, k32, 8, dib_bytes)  # CF_DIB
            png_format = register("PNG")
            if png_format:
                _set_clipboard_payload(u32, k32, png_format, png_bytes)
            return copied
        finally:
            close()
    finally:
        if owner:
            _win32_fn(u32, "DestroyWindow", wt.BOOL, wt.HWND)(owner)


@contextmanager
def _per_monitor_dpi():
    u32 = _load_win32("user32")
    switch = None
    previous = None
    if hasattr(u32, "SetThreadDpiAwarenessContext"):
        switch = _win32_fn(u32, "SetThreadDpiAwarenessContext", ctypes.c_void_p, ctypes.c_void_p)
        previous = switch(-4) or switch(-3)  # Per-monitor v2, then v1.
    try:
        yield
    finally:
        if previous:
            switch(previous)


def get_virtual_screen_bounds(user32_api=None) -> Rect:
    u32 = _load_win32("user32") if user32_api is None else user32_api
    if u32 is None:
        return 0, 0, 0, 0
    metric = _win32_fn(u32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
    vx, vy, vw, vh = (metric(index) for index in (76, 77, 78, 79))
    return (vx, vy, vw, vh) if vw > 0 and vh > 0 else (0, 0, metric(0), metric(1))


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


def get_monitor_local_rect(canvas_x: int, canvas_y: int, virtual_bounds: Rect, user32_api=None) -> Rect:
    vx, vy, vw, vh = virtual_bounds
    u32 = _load_win32("user32") if user32_api is None else user32_api
    if u32 is not None:
        monitor_at = _win32_fn(u32, "MonitorFromPoint", wt.HMONITOR, wt.POINT, wt.DWORD)
        info_for = _win32_fn(u32, "GetMonitorInfoW", wt.BOOL, wt.HMONITOR, ctypes.POINTER(_MonitorInfo))
        monitor = monitor_at(wt.POINT(vx + canvas_x, vy + canvas_y), 2)
        info = _MonitorInfo(cbSize=ctypes.sizeof(_MonitorInfo))
        if monitor and info_for(monitor, ctypes.byref(info)):
            rect = info.rcMonitor
            return rect.left - vx, rect.top - vy, rect.right - vx, rect.bottom - vy
    return 0, 0, vw, vh


def enumerate_snap_windows(virtual_bounds: Rect, exclude_hwnds: Collection[int] = ()) -> list[Rect]:
    u32 = _load_win32("user32")
    if u32 is None:
        return []
    try:
        dwm = _load_win32("dwmapi")
        attribute = _win32_fn(dwm, "DwmGetWindowAttribute", wt.LONG, wt.HWND, wt.DWORD,
                              ctypes.c_void_p, wt.DWORD)
    except (AttributeError, OSError):
        attribute = None
    visible = _win32_fn(u32, "IsWindowVisible", wt.BOOL, wt.HWND)
    iconic = _win32_fn(u32, "IsIconic", wt.BOOL, wt.HWND)
    style = _win32_fn(u32, "GetWindowLongW", wt.LONG, wt.HWND, ctypes.c_int)
    title_length = _win32_fn(u32, "GetWindowTextLengthW", ctypes.c_int, wt.HWND)
    read_class = _win32_fn(u32, "GetClassNameW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
    class_name = ctypes.create_unicode_buffer(128)
    window_rect = _win32_fn(u32, "GetWindowRect", wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
    vx, vy, vw, vh = virtual_bounds
    excluded = set(exclude_hwnds)
    rects: list[Rect] = []

    def visit(hwnd, _param):
        if hwnd in excluded or not visible(hwnd) or iconic(hwnd):
            return True
        if read_class(hwnd, class_name, len(class_name)) and class_name.value in {"Progman", "WorkerW"}:
            return True  # Leave the desktop available for full-monitor selection.
        if style(hwnd, -20) & 0x80 and not title_length(hwnd):  # Untitled WS_EX_TOOLWINDOW.
            return True
        cloaked = wt.DWORD()
        if attribute and attribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
            return True
        rect = wt.RECT()
        if attribute is None or attribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) != 0:
            if not window_rect(hwnd, ctypes.byref(rect)):
                return True
        left, top = max(0, rect.left - vx), max(0, rect.top - vy)
        right, bottom = min(vw, rect.right - vx), min(vh, rect.bottom - vy)
        if right - left >= 40 and bottom - top >= 30:
            rects.append((left, top, right, bottom))
        return True

    callback_type = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(wt.BOOL, wt.HWND, wt.LPARAM)
    enum = _win32_fn(u32, "EnumWindows", wt.BOOL, callback_type, wt.LPARAM)
    enum(callback_type(visit), 0)
    return rects


def _contains(rect: Rect, x: int, y: int) -> bool:
    left, top, right, bottom = rect
    return left <= x < right and top <= y < bottom


def pick_hover_window(cx: int, cy: int, rects: Sequence[Rect]) -> Rect | None:
    return next((rect for rect in rects if _contains(rect, cx, cy)), None)


def normalize_selection_rect(x1: int, y1: int, x2: int, y2: int, max_w: int, max_h: int) -> Rect:
    left, right = sorted((x1, x2))
    top, bottom = sorted((y1, y2))
    return (
        min(max_w, max(0, left)), min(max_h, max(0, top)),
        min(max_w, max(0, right)), min(max_h, max(0, bottom)),
    )


def clamp_toolbar_position(sel_rect: Rect, bar_w: int, bar_h: int, monitor_rect: Rect,
                           gap: int = 8) -> Point:
    _, top, right, bottom = sel_rect
    mx1, my1, mx2, my2 = monitor_rect
    x = max(mx1 + 6, min(mx2 - bar_w - 6, right - bar_w))
    y = bottom + gap
    if y + bar_h > my2 - 6:
        y = top - bar_h - gap
        if y < my1 + 6:
            y = min(my2 - bar_h - 10, bottom - bar_h - 10)
    return x, max(my1 + 6, y)


def _pixel_box(full_img: Image.Image, rect: Rect, logical_size: Point) -> Rect:
    sx = full_img.width / max(1, logical_size[0])
    sy = full_img.height / max(1, logical_size[1])
    x1, y1, x2, y2 = rect
    left = min(full_img.width - 1, max(0, round(x1 * sx)))
    top = min(full_img.height - 1, max(0, round(y1 * sy)))
    right = min(full_img.width, max(left + 1, round(x2 * sx)))
    bottom = min(full_img.height, max(top + 1, round(y2 * sy)))
    return left, top, right, bottom


def _arrow_head(start, end, width):
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if not length:
        return None
    ux, uy = dx / length, dy / length
    size = min(length, width * 4)
    bx, by = end[0] - ux * size, end[1] - uy * size
    return [end, (bx - uy * size * 0.45, by + ux * size * 0.45),
            (bx + uy * size * 0.45, by - ux * size * 0.45)]


def render_annotated_crop(full_img: Image.Image, sel_logical: Rect, logical_size: Point,
                          annotations: Sequence[dict]) -> Image.Image:
    """Render annotations with canvas-space point pairs and an optional stroke width."""
    left, top, right, bottom = _pixel_box(full_img, sel_logical, logical_size)
    crop = full_img.crop((left, top, right, bottom))
    if not annotations:
        return crop
    if crop.mode not in {"RGB", "RGBA"}:
        crop = crop.convert("RGB")
    sx = full_img.width / max(1, logical_size[0])
    sy = full_img.height / max(1, logical_size[1])
    for annotation in annotations:
        points = annotation.get("points")
        if not points or annotation.get("kind") not in {"rect", "arrow", "pen"}:
            continue
        points = [(x * sx - left, y * sy - top) for x, y in points]
        width = max(1, annotation.get("width", 3) * math.sqrt(sx * sy))
        x_coords, y_coords = zip(*points)
        pad = math.ceil(width * 4) + 2
        box = (max(0, math.floor(min(x_coords)) - pad), max(0, math.floor(min(y_coords)) - pad),
               min(crop.width, math.ceil(max(x_coords)) + pad), min(crop.height, math.ceil(max(y_coords)) + pad))
        bx, by, br, bb = box
        if br <= bx or bb <= by:
            continue
        w, h = br - bx, bb - by
        # Bound the temporary mask on large virtual desktops.
        aa = 3 if w * h <= 8_000_000 else 2 if w * h <= 24_000_000 else 1
        mask = Image.new("L", (w * aa, h * aa))
        draw = ImageDraw.Draw(mask)
        scaled = [((x - bx) * aa, (y - by) * aa) for x, y in points]
        stroke = round(width * aa)
        kind = annotation["kind"]
        if kind == "rect" and len(scaled) > 1:
            x1, y1 = scaled[0]
            x2, y2 = scaled[-1]
            draw.rectangle((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)), outline=255, width=stroke)
        elif kind == "arrow" and (head := _arrow_head(scaled[0], scaled[-1], stroke)):
            draw.line((scaled[0], ((head[1][0] + head[2][0]) / 2, (head[1][1] + head[2][1]) / 2)),
                      fill=255, width=stroke)
            draw.polygon(head, fill=255)
        else:
            draw.line(scaled, fill=255, width=stroke, joint="curve")
            radius = stroke / 2
            for x, y in (scaled[0], scaled[-1]):
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=255)
        if aa > 1:
            mask = mask.resize((w, h), Image.Resampling.LANCZOS)
        crop.paste(INK, box, mask)
    return crop


def _foreground_hwnd() -> int:
    u32 = _load_win32("user32")
    return (_win32_fn(u32, "GetForegroundWindow", wt.HWND)() or 0) if u32 else 0


def _restore_foreground(hwnd: int) -> None:
    u32 = _load_win32("user32")
    if u32 and hwnd and _win32_fn(u32, "IsWindow", wt.BOOL, wt.HWND)(hwnd):
        force_foreground(hwnd)


class SnipController:
    def __init__(self, hud, attach_dir: Path):
        self.hud = hud
        self.attach_dir = attach_dir
        self.overlay: SnipOverlay | None = None
        self.is_active = False
        self.was_visible = False
        self.prior_fg_hwnd = 0
        self.prior_ctx: dict = {}
        self._alpha: float | None = None
        self._orb = None
        self._finishing = False

    def start_snip(self) -> None:
        if self.is_active:
            if self.overlay and not self._finishing:
                self.overlay.activate()
            return
        self.is_active = True
        hud = self.hud
        opened = False
        self.was_visible = bool(getattr(hud, "_visible", False) and not getattr(hud, "_minimizing", False))
        try:
            hud_hwnd = hud._get_hwnd()
            orb = getattr(hud, "_orb_overlay", None)
            excluded = {hud_hwnd, getattr(hud, "_taskbar_hwnd", 0), getattr(orb, "_hwnd", 0)}
            foreground = _foreground_hwnd()
            self.prior_fg_hwnd = foreground if foreground not in excluded else 0
            self.prior_ctx = capture_foreground_context(exclude_hwnd=hud_hwnd)
            if foreground and foreground in excluded:
                self.prior_ctx = getattr(hud, "_prior_window_ctx", {}) or {}
            with _per_monitor_dpi():
                bounds = get_virtual_screen_bounds()
                snap_rects = enumerate_snap_windows(bounds, excluded)
            if self.was_visible:
                self._alpha = float(hud.root.attributes("-alpha"))
                if orb is not None:
                    orb._top.withdraw()
                    self._orb = orb
                hud.root.attributes("-alpha", 0.0)
                hud.root.update_idletasks()
                time.sleep(0.035)
            with _per_monitor_dpi():
                full_img = ImageGrab.grab(all_screens=True)
                if full_img.width and full_img.height:
                    if bounds[2] <= 0 or bounds[3] <= 0:
                        bounds = (0, 0, *full_img.size)
                    self.overlay = SnipOverlay(self, full_img, bounds, snap_rects)
                    self.overlay.open()
                    opened = True
                else:
                    full_img.close()
        except (OSError, tk.TclError):
            pass
        finally:
            if not opened:
                self.close()

    def _restore_hud(self) -> None:
        if self._alpha is not None:
            alpha, self._alpha = self._alpha, None
            self.hud.root.attributes("-alpha", alpha)
        if self._orb is not None:
            orb, self._orb = self._orb, None
            canvas = self.hud.orb_canvas
            orb.show(canvas.winfo_rootx(), canvas.winfo_rooty())

    def close(self, *, wake: bool = False) -> None:
        if not self.is_active:
            return
        overlay, self.overlay = self.overlay, None
        try:
            if overlay is not None:
                overlay.destroy()
            self._restore_hud()
            if not getattr(self.hud, "_quitting", False):
                if self.was_visible:
                    self.hud.activate_window()
                elif wake:
                    self.hud.show_window()
                else:
                    _restore_foreground(self.prior_fg_hwnd)
        except tk.TclError:
            pass  # Tk may already be shutting down.
        finally:
            self.is_active = self._finishing = False
            if not self.was_visible and not wake:
                _trim_working_set()

    def finish_copy(self, *, send_to_hud: bool) -> None:
        self._finish(send_to_hud=send_to_hud)

    def save_as(self) -> None:
        self._finish(save_dialog=True)

    def _finish(self, *, send_to_hud: bool = False, save_dialog: bool = False) -> None:
        if not self.overlay or not self.overlay.selection or self._finishing:
            return
        self._finishing = True
        save_path = None
        try:
            with closing(self.overlay.render_final()) as final_img:
                if save_dialog:
                    target = filedialog.asksaveasfilename(
                        parent=self.overlay.top, defaultextension=".png", filetypes=[("PNG", "*.png")],
                        initialfile=f"snip_{datetime.now():%Y%m%d_%H%M%S}.png",
                    )
                    if not target:
                        return  # The dialog was cancelled. Keep editing the same selection.
                    final_img.save(target, format="PNG")
                elif send_to_hud:
                    self.attach_dir.mkdir(parents=True, exist_ok=True)
                    candidate = self.attach_dir / f"snip_{datetime.now():%Y%m%d_%H%M%S_%f}.png"
                    final_img.save(candidate, format="PNG")
                    save_path = candidate
                elif not copy_image_to_clipboard(final_img):
                    self.overlay.report("copy_error")
                    return
        except (OSError, tk.TclError):
            if self.overlay is not None:
                self.overlay.report("save_error" if save_dialog else "attach_error" if send_to_hud else "copy_error")
            return
        finally:
            self._finishing = False
        self.close(wake=save_path is not None)
        if save_path is not None:
            hud = self.hud
            prune_attachment_cache(self.attach_dir, protected_paths=(*hud._attachments, save_path))
            if self.prior_ctx:
                exe = self.prior_ctx.get("exe") or "unknown"
                title = self.prior_ctx.get("title") or "untitled"
                hud._snap_ctx_map[save_path] = f"[截图来源：{exe} | {title}]"
            hud._clear_placeholder()
            hud._add_attachment(save_path)
            hud.input_text.focus_force()


class SnipOverlay:
    def __init__(self, controller: SnipController, full_img: Image.Image, bounds: Rect,
                 snap_rects: Sequence[Rect]):
        self.controller = controller
        self.full_img = full_img
        self.bounds = bounds
        self.snap_rects = snap_rects
        self.width, self.height = bounds[2:]
        self.top = None
        self.hwnd = 0
        self.selection: Rect | None = None
        self.tool: str | None = None
        self.annotations: list[dict] = []
        self._gesture: tuple[str, Point, Rect | None] | None = None
        self._draft: list[Point] = []
        self._moved = False
        self._shown_rect = None
        self.display_img = self.dim_photo = self.sel_photo = None
        self._tools = None

    def open(self) -> None:
        vx, vy, vw, vh = self.bounds
        top = self.top = tk.Toplevel(self.controller.hud.root)
        top.withdraw()
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        top.geometry(f"{vw}x{vh}+{vx}+{vy}")
        self.display_img = (self.full_img if self.full_img.size == (vw, vh)
                            else self.full_img.resize((vw, vh), Image.Resampling.BILINEAR))
        self.canvas = tk.Canvas(top, highlightthickness=0, bd=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        with closing(ImageEnhance.Brightness(self.display_img).enhance(0.45)) as dim_img:
            self.dim_photo = ImageTk.PhotoImage(dim_img, master=top)
        self.canvas.create_image(0, 0, image=self.dim_photo, anchor="nw")
        self._selection_item = self.canvas.create_image(0, 0, anchor="nw", state="hidden")
        self._make_toolbar()
        for event, callback in (
            ("<Motion>", self._on_motion), ("<ButtonPress-1>", self._on_press),
            ("<B1-Motion>", self._on_drag), ("<ButtonRelease-1>", self._on_release),
            ("<Double-Button-1>", self._on_double_click), ("<ButtonPress-3>", self._on_right_click),
        ):
            self.canvas.bind(event, callback)
        top.bind("<Escape>", lambda _: self._key(self.controller.close))
        top.bind("<Return>", lambda _: self._run(self._confirm))
        top.bind("<Control-Return>", lambda _: self._run(self._send))
        for shortcut, command in (("Control-s", "save"), ("Control-z", "undo"), ("Control-c", "copy"),
                                  ("r", "rect"), ("a", "arrow"), ("p", "pen")):
            for suffix in (shortcut[-1].lower(), shortcut[-1].upper()):
                top.bind(f"<{shortcut[:-1]}{suffix}>", lambda _, name=command: self._run(self._commands[name]))
        top.protocol("WM_DELETE_WINDOW", self.controller.close)
        top.deiconify()
        top.update_idletasks()
        u32 = _load_win32("user32")
        if u32:
            ancestor = _win32_fn(u32, "GetAncestor", wt.HWND, wt.HWND, wt.UINT)
            self.hwnd = ancestor(top.winfo_id(), 2) or top.winfo_id()  # GA_ROOT
            place = _win32_fn(u32, "SetWindowPos", wt.BOOL, wt.HWND, wt.HWND,
                              ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
            place(self.hwnd, None, vx, vy, vw, vh, 0x0014)  # SWP_NOACTIVATE | SWP_NOZORDER
        self.activate()
        self._draw(pick_hover_window(self.canvas.winfo_pointerx() - vx, self.canvas.winfo_pointery() - vy,
                                     self.snap_rects))

    def activate(self) -> None:
        if self.top is not None:
            self.top.lift()
            force_foreground(self.hwnd)
            self.canvas.focus_force()

    def destroy(self) -> None:
        try:
            if self._tools is not None:
                self._tools.clear_hint()
            if self.top is not None:
                self.top.destroy()
        finally:
            self.top = None
            self.dim_photo = self.sel_photo = None
            if self.display_img is not None and self.display_img is not self.full_img:
                self.display_img.close()
            self.full_img.close()
            self.display_img = self.full_img = None

    def _make_toolbar(self) -> None:
        self._commands = {
            **{tool: (lambda name=tool: self._select_tool(name)) for tool in ("rect", "arrow", "pen")},
            "undo": self._undo, "save": self.controller.save_as, "attach": self._send,
            "cancel": self.controller.close, "copy": lambda: self.controller.finish_copy(send_to_hud=False),
        }
        default = "attach" if self.controller.was_visible else "copy"
        self._tools = SnipToolbar(self.canvas, self.controller.hud, default, self._commands)
        self._bar = self._tools.frame
        self._toolbar = self.canvas.create_window(0, 0, window=self._bar, anchor="nw", state="hidden")

    def _run(self, action) -> str:
        if self.selection and self._gesture is None and not self.controller._finishing:
            return self._key(action)
        return "break"

    def report(self, error):
        if self._tools is not None:
            self._tools.report(error)

    @staticmethod
    def _key(action) -> str:
        action()
        return "break"

    def _confirm(self) -> None:
        self.controller.finish_copy(send_to_hud=self.controller.was_visible)

    def _send(self) -> None:
        self.controller.finish_copy(send_to_hud=True)

    def _select_tool(self, tool: str | None) -> None:
        self.tool = None if self.tool == tool else tool
        if self._tools is not None:
            self._tools.refresh(self.tool, bool(self.annotations))

    def _undo(self) -> None:
        if self.annotations:
            self.annotations.pop()
            self._draw(self.selection, refresh=True)

    def _monitor(self, x: int, y: int) -> Rect:
        with _per_monitor_dpi():
            return get_monitor_local_rect(x, y, self.bounds)

    @staticmethod
    def _handles(rect: Rect):
        x1, y1, x2, y2 = rect
        mx, my = (x1 + x2) // 2, (y1 + y2) // 2
        yield from (("nw", (x1, y1)), ("ne", (x2, y1)), ("se", (x2, y2)), ("sw", (x1, y2)))
        if x2 - x1 >= 24:
            yield from (("n", (mx, y1)), ("s", (mx, y2)))
        if y2 - y1 >= 24:
            yield from (("e", (x2, my)), ("w", (x1, my)))

    def _hit_handle(self, point: Point) -> str | None:
        hits = [(math.dist(point, center), name) for name, center in self._handles(self.selection)]
        distance, name = min(hits)
        radius = HANDLE_SIZE + 3
        if _contains(self.selection, *point):
            if self.tool:
                return None
            left, top, right, bottom = self.selection
            radius = min(radius, min(right - left, bottom - top) // 3)
        return name if distance <= radius else None

    def _on_motion(self, event) -> None:
        if self.selection is None and self._gesture is None:
            hover = pick_hover_window(event.x, event.y, self.snap_rects)
            if hover != self._shown_rect:
                self._draw(hover)

    def _on_press(self, event) -> None:
        self.canvas.focus_set()
        point = event.x, event.y
        rect = self.selection
        mode = "select"
        if rect is not None:
            handle = self._hit_handle(point)
            if handle:
                mode = handle
            elif not _contains(rect, *point):
                return
            elif self.tool:
                mode = "ink"
                self._draft = [point]
            else:
                mode = "move"
        self._gesture = mode, point, rect
        self._moved = False

    def _on_drag(self, event) -> None:
        if self._gesture is None:
            return
        mode, (x0, y0), rect = self._gesture
        x, y = event.x, event.y
        if mode == "select":
            self._moved = self._moved or math.hypot(x - x0, y - y0) > 4
            if self._moved:
                self._draw(self._drag_rect(x0, y0, x, y))
            return
        x1, y1, x2, y2 = rect
        if mode == "ink":
            point = min(x2 - 1, max(x1, x)), min(y2 - 1, max(y1, y))
            if self.tool == "pen":
                if point != self._draft[-1]:
                    self._draft.append(point)
            else:
                self._draft[1:] = [point]
            self._draw_draft()
            return
        if mode == "move":
            dx = min(self.width - x2, max(-x1, x - x0))
            dy = min(self.height - y2, max(-y1, y - y0))
            last_x, last_y = self.selection[:2]
            shift_x, shift_y = x1 + dx - last_x, y1 + dy - last_y
            for ink in self.annotations:
                ink["points"] = [(px + shift_x, py + shift_y) for px, py in ink["points"]]
            self.selection = x1 + dx, y1 + dy, x2 + dx, y2 + dy
        else:
            self.selection = (
                max(0, min(x2 - 1, x1 + x - x0)) if "w" in mode else x1,
                max(0, min(y2 - 1, y1 + y - y0)) if "n" in mode else y1,
                min(self.width, max(x1 + 1, x2 + x - x0)) if "e" in mode else x2,
                min(self.height, max(y1 + 1, y2 + y - y0)) if "s" in mode else y2,
            )
        self._draw(self.selection)

    def _drag_rect(self, x1: int, y1: int, x2: int, y2: int) -> Rect:
        left, top, right, bottom = normalize_selection_rect(x1, y1, x2, y2, self.width, self.height)
        left, top = min(left, self.width - 1), min(top, self.height - 1)
        return left, top, max(left + 1, right), max(top + 1, bottom)

    def _on_release(self, event) -> None:
        if self._gesture is None:
            return
        mode, (x0, y0), _ = self._gesture
        self._on_drag(event)
        self._gesture = None
        if mode == "select":
            x, y = event.x, event.y
            self.selection = (self._drag_rect(x0, y0, x, y) if self._moved
                              else pick_hover_window(x, y, self.snap_rects) or self._monitor(x, y))
        elif mode == "ink":
            if self.tool == "pen" or self._draft[0] != self._draft[-1]:
                self.annotations.append({"kind": self.tool, "points": self._draft})
            self._draft = []
            self.canvas.delete("draft")
        self._draw(self.selection, refresh=mode == "ink")

    def _on_double_click(self, event):
        if self.selection and self.tool is None and _contains(self.selection, event.x, event.y):
            return self._key(self._confirm)
        self._on_press(event)

    def _on_right_click(self, event) -> str:
        if self.selection is None:
            return self._key(self.controller.close)
        self.selection = self._gesture = None
        self.annotations.clear()
        self._draft = []
        self._select_tool(None)
        self.canvas.delete("draft")
        self._draw(pick_hover_window(event.x, event.y, self.snap_rects), refresh=True)
        return "break"

    def _draw_draft(self) -> None:
        self.canvas.delete("draft")
        if len(self._draft) < 2:
            return
        if self.tool == "rect":
            self.canvas.create_rectangle(*self._draft[0], *self._draft[-1], outline=INK, width=3, tags="draft")
        else:
            coords = [coord for point in self._draft for coord in point]
            self.canvas.create_line(*coords, fill=INK, width=3, capstyle="round", joinstyle="round",
                                    arrow="last" if self.tool == "arrow" else "none", tags="draft")
        self.canvas.tag_raise(self._toolbar)

    def _draw(self, rect: Rect | None, *, refresh: bool = False) -> None:
        canvas = self.canvas
        canvas.delete("outline")
        self._tools.clear_hint()
        canvas.itemconfigure(self._toolbar, state="hidden")
        if rect is None:
            canvas.itemconfigure(self._selection_item, image="", state="hidden")
            self.sel_photo = self._shown_rect = None
            return
        x1, y1, x2, y2 = rect
        if refresh or rect != self._shown_rect:
            with closing(render_annotated_crop(self.display_img, rect, self.bounds[2:], self.annotations)) as selected:
                self.sel_photo = ImageTk.PhotoImage(selected, master=self.top)
            canvas.coords(self._selection_item, x1, y1)
            canvas.itemconfigure(self._selection_item, image=self.sel_photo, state="normal")
            self._shown_rect = rect
        canvas.create_rectangle(x1, y1, x2 - 1, y2 - 1, outline=SELECTION, width=1.5, tags="outline")
        toolbar = None
        label_bounds = (0, 0, self.width, self.height)
        if self.selection is not None:
            r = min(HANDLE_SIZE, max(1, min(x2 - x1, y2 - y1) // 5))
            for _, (x, y) in self._handles(rect):
                canvas.create_rectangle(x - r, y - r, x + r, y + r, fill=SELECTION,
                                        outline="#11161D", tags="outline")
            if self._gesture is None:
                monitor = self._monitor(x2 - 1, y2 - 1)
                with _per_monitor_dpi():
                    dpi = monitor_dpi(x2 - 1 + self.bounds[0], y2 - 1 + self.bounds[1])
                bar_w, bar_h = self._tools.layout(monitor, dpi)
                bx, by = clamp_toolbar_position(rect, bar_w, bar_h, monitor, max(8, round(dpi / 12)))
                self._tools.refresh(self.tool, bool(self.annotations))
                self._tools.place(bx, by, monitor)
                toolbar = (bx, by, bx + bar_w, by + bar_h)
                label_bounds = monitor if _contains(monitor, x1, y1) else self._monitor(x1, y1)
                canvas.coords(self._toolbar, bx, by)
                canvas.itemconfigure(self._toolbar, state="normal")
                canvas.tag_raise(self._toolbar)
        px1, py1, px2, py2 = _pixel_box(self.full_img, rect, (self.width, self.height))
        label = canvas.create_text(x1 + 15, y1, anchor="w", fill="white",
                                   text=f"{px2 - px1} × {py2 - py1}", tags="outline")
        left, top, right, bottom = canvas.bbox(label)
        radius = (bottom - top + 4) // 2
        mx, my, mr, mb = label_bounds
        shift = max(mx + 9 - left, min(0, mr - right - 9))
        badge_y = y1 - radius - 5
        if badge_y < my + radius:
            badge_y = y1 + radius + 5
        if toolbar is not None:
            bx, by, br, bb = toolbar
            if (by < badge_y + radius and bb > badge_y - radius
                    and bx < right + shift + 8 and br > left + shift - 8):
                badge_y = by - radius - 4 if by - my > 2 * radius + 4 else bb + radius + 4
        badge_y = max(my + radius, min(mb - radius, badge_y))
        canvas.move(label, shift, badge_y - y1)
        pill = canvas.create_line(left + shift - 8 + radius, badge_y, right + shift + 8 - radius, badge_y,
                                  fill="#11161D", width=2 * radius, capstyle="round", tags="outline")
        canvas.tag_lower(pill, label)

    def render_final(self) -> Image.Image:
        return render_annotated_crop(self.full_img, self.selection, (self.width, self.height), self.annotations)
