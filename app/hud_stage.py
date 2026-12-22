"""Responsive desktop composition. All geometry is in physical work-area pixels."""
from __future__ import annotations

import ctypes
import math
import time
import sys
import tkinter as tk
from dataclasses import dataclass

from app import hud_win32_guard as win32
from app.hud_controls import light_rail, spectrum
from app.hud_motion import HudAnimation, lerp
from app.hud_widgets import _bind_hover, _draw_rounded_rect, hud_text


@dataclass(frozen=True)
class Stage:
    x: int
    y: int
    width: int
    height: int
    dock: int
    panel: int
    side: str

    @property
    def core_x(self):
        return self.width - self.dock if self.side == "left" else 0

    @property
    def panel_x(self):
        return self.width - self.panel if self.side == "right" else 0


def compose(area, anchor=None, preferred="right"):
    """Keep the brain over the editor. Prefer flipping to moving a dragged brain."""
    left, top, right, bottom = area
    margin = 16 if right - left >= 1000 else 6
    width = right - left - 2 * margin
    height = min(bottom - top - 24, max(740, min(884, round((bottom - top) * .78))))
    gap = 24 if width >= 1140 else 12
    stacked = width < 730 or (width < 970 and height >= 842)
    if stacked:
        height = min(bottom - top - 24, 1220)
    dock = min(660, width) if stacked else min(660, max(364, round(width * .452)))
    panel = dock if stacked else min(820, width - dock - gap)
    side = "down" if stacked else "right"
    if anchor is None:
        x = right - margin - (dock if stacked else dock + gap + panel)
        y = bottom - height - min(28, (bottom - top - height) // 2)
    else:
        x, y = anchor
        if not stacked:
            space = {"left": x - left - margin - gap, "right": right - margin - x - dock - gap}
            side = max(space, key=space.get)
            if preferred in space and space[preferred] >= min(panel, 500):
                side = preferred
            panel = min(panel, max(min(422, panel), space[side]))
            if side == "left":
                x -= panel + gap
    total = dock if stacked else dock + gap + panel
    x, y = win32.clamp_to_rect(x, y, total, height, (left + margin, top + 12, right - margin, bottom - 12))
    return Stage(x, y, total, height, dock, panel, side)


def motion_allowed():
    if sys.platform == "win32":
        enabled = ctypes.c_int()
        # SPI_GETCLIENTAREAANIMATION. Never override the system setting.
        if ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0):
            return bool(enabled.value)
    return True


def initial_stage(root):
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    area = win32._workarea_for_rect(0, 0, sw, sh) or (0, 0, sw, sh)
    return compose(area)


class ConversationPanel:
    """Clip one pre-laid-out transcript during motion. No per-frame Text reflow."""

    def __init__(self, hud, stage, core, title_bar):
        self.hud, self.core = hud, core
        self.motion = motion_allowed()
        self.animation = HudAnimation(hud.root)
        self.shift = HudAnimation(hud.root)
        self.amount = 0.0
        self.opened = self.unread = self.dismissed = False
        self.content_height = 150
        self.box = None
        self.clip = tk.Frame(stage, bg=stage["bg"], bd=0, highlightthickness=0)
        self.shell = tk.Canvas(self.clip, bg=stage["bg"], bd=0, highlightthickness=0)
        self.body = tk.Frame(self.shell, bd=0)
        self.heading = tk.Frame(self.shell, bd=0, cursor="fleur")
        self.wave = tk.Canvas(self.heading, width=28, height=28, bd=0, highlightthickness=0)
        self.wave.pack(side="left", padx=(0, 9))
        self.label = tk.Label(self.heading, font=("Microsoft YaHei UI", 11, "bold"))
        for surface in (self.heading, self.wave, self.label, self.shell):
            hud._bind_drag_surface(surface)
        opts = dict(relief="flat", bd=0, highlightthickness=0, cursor="hand2",
                    font=("Microsoft YaHei UI", 9), padx=8, pady=4)
        self.fold = tk.Button(self.heading, command=self.toggle, **opts)
        self.fold.pack(side="right")
        self.new = tk.Button(self.heading, command=hud.trigger_reset, **opts)
        self.new.pack(side="right", padx=8)
        self.add_input = tk.Button(self.heading, command=self._add_input, **opts)
        self._pressed_input = self._input_target = None
        self.add_input.bind("<ButtonPress-1>", self._arm_input)
        self.add_input.bind("<ButtonRelease-1>", self._release_input)
        self.stop = tk.Button(self.heading, command=self.stop_reply, **opts)
        self._stop_target = self._pressed_target = None
        self.stop.bind("<ButtonPress-1>", self._arm_stop)
        self.stop.bind("<ButtonRelease-1>", self._release_stop)
        self.label.pack(side="left")
        # Fixed-height slot keeps the brain and its hit target stationary when
        # the reopen button appears, including when the unread dot is added.
        self.reopen = tk.Canvas(title_bar, width=78, height=34, bg=stage["bg"],
                                highlightthickness=0, bd=0, cursor="hand2")
        self.switch = tk.Button(self.reopen, command=self.toggle, **{**opts, "pady": 0, "padx": 0})
        self.reopen.create_window(39, 17, window=self.switch, height=26)
        self.reopen.bind("<ButtonRelease-1>", self.toggle)
        self.labels()
        for widget in (hud.root, hud.input_text):
            widget.bind("<Control-j>", self.toggle)
            widget.bind("<Control-J>", self.toggle)

    def labels(self):
        h = self.hud
        self._status = None
        self.new.configure(text="＋ " + hud_text("act_new", h._ui_lang))
        self.fold.configure(text=hud_text("fold_chat", h._ui_lang))
        self.add_input.configure(text="＋ Add · Alt ↵" if h._ui_lang == "en" else "＋ 补充 · Alt ↵")
        self.stop.configure(text="■  Stop" if h._ui_lang == "en" else "■  停止")
        self._title()
        self.switch.configure(text=("● " if self.unread else "") + hud_text("conversation", h._ui_lang))
        if not self.opened and h._bubbles:
            self.reopen.pack(side="left", padx=(7, 0))
        else:
            self.reopen.pack_forget()

    def style(self):
        t = self.hud.THEME
        bg = t["bubble_bg"]
        for item in (self.heading, self.wave, self.body, self.hud.chat_canvas, self.hud.chat_scroll_canvas):
            item.configure(bg=bg)
        self.wave.delete("all")
        self.bars = []
        colors = spectrum(t)
        for i, v in enumerate((3, 7, 11, 5, 8, 3)):
            x = 4 + i * 4
            item = self.wave.create_line(x, 14 - v, x, 14 + v, fill=colors[i // 2],
                                         width=2, capstyle=tk.ROUND)
            self.bars.append((item, x, v))
        self.reopen.delete("cap")
        _draw_rounded_rect(self.reopen, 1, 2, 76, 32, r=20, fill=t["pill_active"],
                           outline=t["mid"], tags="cap")
        self.reopen.tag_lower("cap")
        self.label.configure(bg=bg, fg=t["FG"])
        for button in (self.switch, self.fold, self.new, self.stop, self.add_input):
            base = t["pill_active"] if button is self.switch else bg
            ink = t["primary"] if button is not self.fold else t["FG_SOFT"]
            button.configure(bg=base, fg=ink, activebackground=t["pill_active"], activeforeground=t["bright"])
            _bind_hover(button, base, t["pill_active"], ink, t["bright"])
        self.box = None
        self.layout()

    def _arm_input(self, _event):
        self._pressed_input = self._input_target

    def _release_input(self, _event):
        self.add_input.after_idle(lambda: setattr(self, "_pressed_input", None))

    def _add_input(self):
        target = self._pressed_input or self._input_target
        if target:
            self.hud._submit_from_input(supplement=target)

    def _arm_stop(self, _event):
        # A quick completion between press and release must never stop the next turn.
        self._pressed_target = self._stop_target

    def _release_stop(self, _event):
        self.stop.after_idle(self._clear_press)

    def _clear_press(self):
        self._pressed_target = None

    def stop_reply(self):
        stream = self._pressed_target or self._stop_target
        if stream and stream is self.hud._reply_stream and stream.cancellable:
            stream.handle.cancel()
        self._title()

    def _title(self):
        h = self.hud
        stream = getattr(h, "_reply_stream", None)
        elapsed = int(time.monotonic() - stream.started) if stream else 0
        pending = len(getattr(h, "_pending_streams", ())) - 1
        phase = stream.phase if stream else ""
        target = stream if stream and stream.cancellable else None
        width = self.box[2] - 42 if self.box else 0
        updates = getattr(stream, "updates", None)
        adding = stream if updates and updates.accepting and phase not in ("stopping", "closing") else None
        status = bool(stream), bool(stream and stream.preview), elapsed, phase, pending, target, width, adding
        if self._status == status:
            return
        self._status = status
        label = hud_text("conversation", h._ui_lang)
        en = h._ui_lang == "en"
        self._stop_target = target
        # Keep buttons stationary as the reply starts and ends. On narrow docks
        # New topic is also available from the main toolbar and Ctrl+N.
        available = width - self.fold.winfo_reqwidth() - self.stop.winfo_reqwidth() - 37
        self._input_target = adding
        if adding:
            available -= self.add_input.winfo_reqwidth() + 8
            if not self.add_input.winfo_manager():
                self.add_input.pack(side="right", before=self.label, padx=4)
        else:
            self.add_input.pack_forget()
        new_width = self.new.winfo_reqwidth() + 16
        if available < new_width + 164:
            self.new.pack_forget()
        else:
            available -= new_width
            if not self.new.winfo_manager():
                self.new.pack(side="right", after=self.fold, padx=8)
        if target:
            if not self.stop.winfo_manager():
                self.stop.pack(side="right", before=self.label)
        else:
            self.stop.pack_forget()
            available += self.stop.winfo_reqwidth()
        suffix = ""
        if stream:
            waiting = "Waiting" if en else "等待回复"
            writing = "Writing" if en else "正在回复"
            label = writing if stream.preview else waiting
            if phase == "queued":
                label = "Queued" if en else "排队中"
            elif phase in ("stopping", "closing"):
                label = "Stopping" if en else "正在停止"
            if pending > 0:
                suffix = f"  ·  +{pending}"
            elif elapsed:
                suffix = f"  ·  {elapsed}s"
        self.label.configure(text=label + suffix)
        if suffix and self.label.winfo_reqwidth() > available:
            self.label.configure(text=label)
        if self.label.winfo_reqwidth() > available:
            self.wave.pack_forget()
        elif not self.wave.winfo_manager():
            self.wave.pack(side="left", before=self.label, padx=(0, 9))

    def activity(self, phase=None):
        # Reuse the particle renderer's clock. No idle timer or simulated progress.
        if not self.opened:
            return
        self._title()
        if not self.motion:
            return
        for item, x, v in self.bars:
            radius = v if phase is None else 7 + 4 * math.sin(phase * 2.4 + x * .36)
            self.wave.coords(item, x, 14 - radius, x, 14 + radius)
        if not self.box:
            return
        if phase is None:
            self.shell.itemconfigure("glint", state="hidden")
            return
        speed = .38 if self._status[1] else .22
        u = .5 - .5 * math.cos(phase * speed * 2)
        if self.box[4] == "left":
            u = 1 - u
        x = round(44 + (self.box[2] - 88) * u)
        for i, item in enumerate(self.glints):
            half = (17, 8, 2)[i]
            self.shell.coords(item, x-half, 63, x+half, 63)
        self.shell.itemconfigure("glint", state="normal")

    def fit_brain(self, maximum):
        # The live brain is a separate layered HWND. Clipping its Tk anchor alone
        # leaves a full-size hit target over the input on a smaller monitor.
        h = self.hud
        size = max(96, min(418, h._stage_layout.dock, maximum))
        if h._orb_size == size:
            return
        h._orb_size = size
        h.orb_canvas.configure(width=size, height=size)
        overlay = h._orb_overlay
        if overlay is None:
            from app.hud_orb import _build_orb_glow_photo

            h._orb_glow_photos = {
                mode: _build_orb_glow_photo(size, mode, h.THEME, master=h.root)
                for mode in ("idle", "busy", "voice")
            }
        else:
            if h._orb_mode._surface is not None:
                h._orb_mode._surface._main_size = size
            if not h._orb_mode.compact:
                overlay.release_buffers()
                overlay.size = size

    def layout(self):
        h = self.hud
        frame = h._stage_layout
        dock_h = max(h.dock_canvas.winfo_reqheight(), self.core.winfo_reqheight())
        stacked = frame.side == "down"
        # The control column has an independent anchor. Expanding chat cannot displace it.
        start = 10
        room = frame.height - dock_h - 24
        self.fit_brain(room - 88 - (198 if stacked else 0))
        brain_h = h._orb_size + 88
        # Leave room for attachments and multiline input without a large empty gap.
        brain_y = 0 if stacked else max(0, min((frame.height - brain_h - 150) // 2, room - brain_h))
        h._left_col.place(x=frame.core_x, y=brain_y, width=frame.dock, height=max(1, brain_h))
        editor_y = frame.height - dock_h - 10
        if not stacked:
            editor_y = min(editor_y, brain_y + brain_h + 18)
        self.core.place(x=frame.core_x, y=editor_y, width=frame.dock)
        # A size change can move the anchor inside an otherwise unchanged root.
        h.root.after_idle(h._sync_orb_position)
        if stacked:
            start = max(0, brain_h + 4)
        limit = max(1, room - start if stacked else frame.height - 2 * start)
        height = min(limit, max(208, self.content_height + 92))
        width = frame.panel
        top = start if stacked else max(start, (frame.height - height) // 2)
        geometry = frame.panel_x, top, width, height, frame.side
        if self.box == geometry:
            return
        slide = (self.box and self.box[0] == frame.panel_x and self.box[2] == width
                 and self.opened and self.amount == 1 and h._visible and self.motion)
        origin = self.clip.winfo_y() if slide else top
        self.shift.cancel()
        self.box = geometry
        self.clip.place(y=origin)
        if origin != top:
            self.shift.start(172, lambda t: self.clip.place(y=round(lerp(origin, top, t))), interval_ms=12)
        self.shell.place(width=width, height=height)
        self.paint(self.amount)
        self.shell.delete("chrome")
        t = h.THEME
        _draw_rounded_rect(self.shell, 1, 1, width-2, height-2, r=40, fill=t["bubble_bg"],
                           outline=t["bubble_bd"], width=1, tags="chrome")
        light_rail(self.shell, t, width-43, 21, 63, "chrome", active=False)
        self.glints = [
            self.shell.create_line(0, 63, 0, 63, fill=color, width=1 if i < 2 else 2,
                                   tags=("chrome", "glint"), state="hidden")
            for i, color in enumerate((t["accent"], t["primary"], t["bright"]))
        ]
        self.heading.place(x=22, y=10, width=width-42, height=46)
        self._title()
        self.body.place(x=16, y=72, width=width-24, height=max(1, height-88))

    def measure(self, height):
        if height != self.content_height:
            self.content_height = height
            self.layout()

    def paint(self, amount):
        self.amount = amount
        x, _, w, h, side = self.box
        # Grow the viewport from the edge next to the brain. The text itself
        # travels just a few pixels, independent of monitor width.
        drift = round(28 * (1 - amount))
        if side == "down":
            self.clip.place(x=x, width=w, height=max(1, round(h * amount)))
            self.shell.place(x=0, y=-drift if amount else -h)
        else:
            reveal = max(1, round(w * amount))
            offset = (w - reveal) if side == "left" else 0
            self.clip.place(x=x + offset, width=reveal, height=h)
            local = drift - offset if side == "left" else -drift
            self.shell.place(x=local if amount else -w, y=0)

    def settle(self):
        self.animation.cancel()
        self.shift.cancel()
        self.clip.place(y=self.box[1])
        self.paint(float(self.opened))

    def show(self, opened, *, animate=True):
        if self.opened == opened:
            return
        self.opened = opened
        self.unread = False
        self.motion = motion_allowed()
        self.labels()
        if opened:
            self.activity()
        # Do not tab into clipped buttons or a text selection behind the folded surface.
        for widget in (self.fold, self.new, self.stop, self.add_input):
            widget.configure(takefocus=opened)
        for widget in self.hud._bubble_widgets:
            widget.configure(takefocus=opened)
        if latest := getattr(self.hud, "_latest_button", None):
            latest.configure(takefocus=opened)
        start, end = self.amount, float(opened)
        if not animate or not self.hud._visible or not self.motion:
            self.settle()
            return
        duration = max(85, abs(end-start) * (270 if opened else 210))
        self.animation.start(duration, lambda t: self.paint(lerp(start, end, t)), interval_ms=12)

    def toggle(self, _event=None):
        if self.hud._bubbles:
            self.dismissed = self.opened
            self.show(not self.opened)
            if not self.opened:
                self.hud.input_text.focus_set()
        return "break"

    def incoming(self, role, *, animate=True):
        if role == "user":
            self.dismissed = False
        if not self.dismissed:
            self.show(True, animate=animate)
        elif role != "thinking" and not self.unread:
            self.unread = True
            self.labels()

    def reflow(self, *, work=None, orb_center=None):
        h = self.hud
        old = h._stage_layout
        root = h.root
        x, y = h._floating_position or (old.x, old.y)
        anchor = x + old.core_x, y
        center = orb_center or (anchor[0] + old.dock // 2, y + old.height // 2)
        area = work or win32._workarea_for_rect(*center, 1, 1)
        if not area:
            return
        if orb_center is not None:
            # Follow a dragged or restored orb, choosing a panel side on its monitor.
            dock = compose(area).dock
            offset = h.orb_canvas.winfo_rooty() - root.winfo_rooty() + h._orb_size // 2
            anchor = center[0] - dock // 2, center[1] - offset
        new = compose(area, anchor, old.side)
        if new == old and (x, y) == (old.x, old.y):
            return
        h._stage_layout = new
        h._width, h._height, h._dock_width = new.width, new.height, new.dock
        h._floating_position = new.x, new.y
        root.geometry(f"{new.width}x{new.height}+{new.x}+{new.y}")
        h.dock_canvas.configure(width=new.dock)
        if new.dock != old.dock:
            from app.hud_controls import style_tools

            style_tools(h)
            h._render_attachments()
            h._render_startup_actions()
            h._schedule_input_height()
        self.layout()
