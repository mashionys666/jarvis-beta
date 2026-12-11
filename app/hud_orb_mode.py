"""Desktop orb transitions, pointer gestures, unread events, and HUD integration."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import logging
from pathlib import Path
import time
from uuid import uuid4

from app import hud_win32_guard as win32
from app.hud_low_power import LowPowerGuard, LowPowerSensitivity
from app.hud_motion import GRID, ORB_ACTIVE_FPS, ORB_IDLE_FPS, HudAnimation, OrbMotion, lerp
from app.hud_orb_surface import (
    HOVER_FADE_SECONDS, HOVER_SECONDS, ORB_MODE_SIZES, OrbSurface, decorate_orb, expand_hit,
)
from app.hud_status_voice import StatusVoice, WindowsStatusTTS
from app.hud_widgets import hud_text
from app.hud_win32 import _USER32
from core.bg_tasks import _pending_path
from core.file_store import read_json, write_json
from core.paths import get_data_dir, require_plain_path

FULL_ALPHA = 0.96
TRANSITION_MS = 220
PULSE_SECONDS = 2.2
ORB_INNER_SCALE = 1.46
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class OrbFrame:
    x: int
    y: int
    size: int
    alpha: float

    def blend(self, target: OrbFrame, progress: float) -> OrbFrame:
        return OrbFrame(
            round(lerp(self.x, target.x, progress)), round(lerp(self.y, target.y, progress)),
            round(lerp(self.size, target.size, progress)), lerp(self.alpha, target.alpha, progress),
        )


class OrbTransition:
    def __init__(self, animation: HudAnimation, paint, settled):
        self.animation = animation
        self.paint = paint
        self.settled = settled
        self.state = "full"
        self.frame: OrbFrame | None = None

    def move(self, to_orb: bool, target: OrbFrame, *, origin: OrbFrame | None = None) -> None:
        self.state = "shrinking" if to_orb else "growing"
        start = origin if origin is not None else self.frame

        def paint(progress):
            self.frame = start.blend(target, progress)
            self.paint(self.frame)

        def done():
            self.state = "orb" if to_orb else "full"
            self.settled(self.state)

        self.animation.start(TRANSITION_MS, paint, done)


class OrbDrag:
    def __init__(self):
        self.cancel()

    def cancel(self) -> None:
        self.start = None
        self.dragging = False

    def press(self, point, position, threshold, *, on_orb: bool) -> None:
        self.start = point
        self.position = position
        self.threshold = threshold
        self.on_orb = on_orb
        self.dragging = False

    def move(self, point):
        if self.start is None:
            return None
        dx, dy = point[0] - self.start[0], point[1] - self.start[1]
        self.dragging |= abs(dx) > self.threshold[0] or abs(dy) > self.threshold[1]
        if self.dragging:
            return self.position[0] + dx, self.position[1] + dy
        return None

    def release(self, point, *, on_orb: bool):
        position = self.move(point)
        expand = self.start is not None and not self.dragging and self.on_orb and on_orb
        self.cancel()
        return position, expand


class UnreadBadge:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._seen: dict[str, None] = {}
        self._unread: set[str] = set()
        self._pulse = None

    def notify(self, event_id: str, *, watching: bool, animate: bool = True) -> bool:
        if event_id in self._seen:
            return False
        self._seen[event_id] = None
        if len(self._seen) > 2048:
            self._seen.pop(next(iter(self._seen)))
        if watching:
            return False
        self._unread.add(event_id)
        if animate:
            self._pulse = self.clock()
        return True

    @property
    def count(self) -> int:
        return len(self._unread)

    @property
    def pulse(self) -> float:
        return max(0.0, 1.0 - (self.clock() - self._pulse) / PULSE_SECONDS) if self._pulse is not None else 0.0

    def stop_pulse(self) -> None:
        self._pulse = None

    def mark_read(self, *, watching: bool) -> None:
        if watching:
            self._unread.clear()
            self._pulse = None


class OrbHover:
    def __init__(self):
        self.entered = self.updated = None
        self.opacity = 0.0

    def step(self, now, hovering):
        elapsed = now - self.updated if self.updated is not None else 0.0
        self.updated = now
        if not hovering:
            self.entered = None
        elif self.entered is None:
            self.entered = now
        visible = self.entered is not None and now - self.entered > HOVER_SECONDS
        duration = min(elapsed, now - self.entered - HOVER_SECONDS) if visible else -elapsed
        self.opacity = min(1.0, max(0.0, self.opacity + duration / HOVER_FADE_SECONDS))
        return self.opacity


class TopmostRefresh:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._next = 0.0

    def tick(self, hwnd: int, *, urgent=False) -> bool:
        now = self.clock()
        if not urgent and now < self._next:
            return False
        self._next = now + 0.8
        return False if win32.fullscreen_busy() else win32.apply_topmost_noactivate(hwnd)


class HudOrbMode:
    """Own compact-mode animation and integrate it with HUD and tray entry points."""

    def __init__(self, hud):
        self.hud = hud
        self.root = hud.root
        base = get_data_dir(auto_bootstrap=False)
        if base == Path(__file__).resolve().parents[1]:
            base /= "instance"
        self._state_path = require_plain_path(base / "hud_state.json")
        try:
            state = read_json(self._state_path, {})
        except (OSError, ValueError):
            _LOG.warning("Could not read desktop HUD preferences", exc_info=True)
            state = {}
        if not isinstance(state, dict):
            state = {}
        self._preferences = state
        self.pinned = state.get("orb_pinned") is True
        size = state.get("orb_size")
        self.size = size if isinstance(size, str) and size in ORB_MODE_SIZES else "m"
        self.low_power = LowPowerGuard(
            self._enter_suspend, self._leave_suspend, enabled=state.get("low_power_auto") is not False,
            sensitivity=LowPowerSensitivity.from_state(state.get("low_power_sensitivity")),
        )
        self.dnd = state.get("do_not_disturb") is True
        position = state.get("orb_position")
        self.position = tuple(position) if isinstance(position, list) and len(position) == 2 and all(
            type(value) is int and abs(value) < 2**30 for value in position
        ) else None
        self._dpi = 96
        self._surface: OrbSurface | None = None
        self._drag = OrbDrag()
        self._badge = UnreadBadge()
        self._topmost = TopmostRefresh()
        self._animation = HudAnimation(self.root)
        self._transition = OrbTransition(self._animation, self._paint, self._settled)
        self._orb_job = None
        self._focus_on_expand = False
        self._voice_provider = None
        self.status_voice = StatusVoice(
            hud.voice, lang=lambda: hud._ui_lang, muted=lambda: self.suspended or self.dnd or win32.fullscreen_busy(),
        )
        self.status_voice.enabled = state.get("status_voice") is True
        self._controls = {}
        self._next_check = 0.0
        self._next_background_poll = 0.0
        self._background_pending = False
        self._background_seen: set[str] = set()
        self._motion = None
        self._hover = OrbHover()
        self._context_menu = None
        self._frame_deadline = None
        self._voice_started = False

    @property
    def compact(self) -> bool:
        return self._transition.state != "full"

    @property
    def suspended(self) -> bool:
        return self.low_power.suspended

    @property
    def watching(self) -> bool:
        hud = self.hud
        return (not self.suspended and not self.compact and hud._visible and not hud._minimizing
                and hud.chat_canvas.winfo_viewable() and hud.chat_canvas.yview()[1] >= 0.999
                and win32.foreground_is(hud._get_hwnd()))

    def add_controls(self, parent, button_config, tooltip) -> None:
        import tkinter as tk

        for name, glyph, command in (
            ("orb_pin", "📌", self.toggle),
            ("status_voice", "♪", self.toggle_voice),
        ):
            button = tk.Button(parent, text=glyph, command=command, **button_config)
            button.pack(side="left")
            self._controls[name] = button, tooltip(button, "")
        self.refresh_controls()

    def refresh_controls(self) -> None:
        from app.hud_widgets import _bind_hover

        self._refresh_tray_status()
        states = {"orb_pin": self.pinned, "status_voice": self.status_voice.enabled}
        for name, (button, tip) in self._controls.items():
            enabled = states[name]
            theme = self.hud.THEME
            bg = theme["pill_active"] if enabled else self.hud.DOCK_BG
            fg = theme["bright"] if enabled else self.hud.MUTED
            button.configure(bg=bg, fg=fg, activebackground=theme["pill_hover"], activeforeground=theme["bright"])
            _bind_hover(button, bg, theme["pill_hover"], fg, theme["bright"])
            tip.set_text(hud_text(name + ("_on" if enabled else "_off"), self.hud._ui_lang))
            tip._apply_theme(theme)

    def _save(self) -> None:
        try:
            self._preferences.update({
                "orb_size": self.size, "low_power_auto": self.low_power.enabled,
                "orb_pinned": self.pinned, "orb_position": self.position,
                "status_voice": self.status_voice.enabled, "do_not_disturb": self.dnd,
            })
            write_json(self._state_path, self._preferences)
        except (OSError, ValueError, TypeError):
            _LOG.exception("Could not save desktop HUD preferences")

    def start(self) -> bool:
        if not self.pinned:
            return False
        self.pinned = False
        return self._change_mode(True, restoring=True)

    def toggle(self) -> None:
        self._change_mode(not self.pinned)

    def expand(self, *, activate=False) -> bool:
        if not self.compact:
            return False
        self._focus_on_expand = self._focus_on_expand or activate
        if self.pinned:
            self._change_mode(False)
        return True

    def _full_frame(self) -> OrbFrame:
        canvas = self.hud.orb_canvas
        if not canvas.winfo_ismapped():
            # Saved starts have a withdrawn HUD with unlaid-out children.
            x = self.root.winfo_rootx() + max(0, (self.hud._dock_width - self.hud._orb_size) // 2)
            y = self.root.winfo_rooty() + max(0, (self.hud._height - self.hud._orb_size) // 2)
        else:
            x, y = canvas.winfo_rootx(), canvas.winfo_rooty()
        return OrbFrame(x, y, self.hud._orb_size, FULL_ALPHA)

    def _place(self, x: int, y: int, *, dpi=None) -> OrbFrame:
        self._dpi = dpi or win32.monitor_dpi(x + GRID, y + GRID)
        size = round(ORB_MODE_SIZES[self.size] * self._dpi / 96)
        clamped = win32.clamp_to_visible_workarea(x, y, size, size)
        if clamped != (x, y):
            x, y = clamped
            self._dpi = win32.monitor_dpi(x + GRID, y + GRID)
            size = round(ORB_MODE_SIZES[self.size] * self._dpi / 96)
            clamped = win32.clamp_to_visible_workarea(x, y, size, size)
        self.position = clamped
        return OrbFrame(*clamped, size, 0.0)

    def _orb_frame(self) -> OrbFrame:
        full = self._full_frame()
        dpi = win32.monitor_dpi(full.x + full.size // 2, full.y + full.size // 2)
        delta = (full.size - round(ORB_MODE_SIZES[self.size] * dpi / 96)) // 2
        return self._place(*(self.position or (full.x + delta, full.y + delta)))

    def _change_mode(self, to_orb: bool, *, restoring=False) -> bool:
        hud = self.hud
        if self.suspended or (to_orb and hud._orb_overlay is None):
            return False
        if self._surface is None:
            try:
                self._surface = OrbSurface(hud._orb_overlay, self._pointer, self._dpi_changed)
            except (AttributeError, OSError):
                _LOG.exception("Floating orb is unavailable")
                return False
        self._close_menu()
        self._stop_orb_tick()
        self._drag.cancel()
        self._hover = OrbHover()
        self.pinned = to_orb
        if to_orb:
            self._focus_on_expand = False
        self.refresh_controls()
        previous = self._transition.state
        self.cancel_fade()
        # Set the transition state before any Tk geometry callbacks can paint the full orb.
        self._transition.state = "shrinking" if to_orb else "growing"
        if to_orb:
            if previous == "full":
                self._motion = OrbMotion(
                    time.monotonic(), hud._angle_y, hud._angle_x, hud._pulse_phase,
                    busy=hud._busy, listening=hud.voice.listening, voice_blend=hud._voice_blend,
                )
            hud._cancel_withdraw()
            hud._stop_anim()
            hud._cancel_bubble_relayout()
            hud._voice_ui.finish_on_hide()
            origin = self._full_frame() if previous == "full" else None
            if origin is not None:
                alpha = float(self.root.attributes("-alpha")) if hud._visible else 0.0
                origin = OrbFrame(origin.x, origin.y, origin.size, alpha)
            if restoring:
                self._animation.cancel()
                self._transition.frame = self._orb_frame()
                self._transition.state = "orb"
                self._settled("orb")
                return True
            target = self._orb_frame()
        else:
            # Prepare the existing mapped widgets behind the orb; native show preserves focus.
            hud._prepare_full_window(activate=False, alpha=self._transition.frame.alpha)
            origin = None
            target = self._full_frame()
        self._save()
        self._transition.move(to_orb, target, origin=origin)
        if self.compact and self._surface.visible:
            self._topmost.tick(self._surface.hwnd, urgent=True)
        return True

    def _paint(self, frame: OrbFrame) -> None:
        if self._transition.state in {"shrinking", "growing"}:
            self.root.attributes("-alpha", frame.alpha)
        hud = self.hud
        motion = self._motion
        speed = motion.step(
            time.monotonic(), busy=hud._busy, listening=hud.voice.listening, unread=self._badge.count > 0,
        )
        self._surface.overlay.model.step_all(0.9 * speed, 0.85 * speed, 0.85 * speed)
        amount = max(0.0, min(1.0, 1.0 - frame.alpha / FULL_ALPHA))
        compact_size = ORB_MODE_SIZES[self.size] * self._dpi / 96
        # Interpolate the visible brain diameter independently of the transparent margins.
        inner_scale = lerp(hud._orb_size, compact_size * ORB_INNER_SCALE, amount) / frame.size
        style = motion.style(amount, inner_scale=inner_scale)
        decoration = None
        if self._transition.state == "orb" and (self._badge.count or self._hover.opacity):
            def decoration(pixels):
                decorate_orb(
                    pixels, hud.THEME, self._dpi, unread=self._badge.count,
                    pulse=0 if self.dnd else self._badge.pulse, hint=self._hover.opacity,
                )
        try:
            self._surface.present(
                frame.x, frame.y, frame.size, motion, style, decoration,
                busy=hud._busy, tightness=lerp(hud._orb_tightness, 1.0, amount),
            )
        except OSError:
            _LOG.exception("Could not render the floating orb")
            self._animation.cancel()
            self._surface.hide()
            self.pinned = self._focus_on_expand = False
            self._transition.state = "full"
            self._save()
            self.refresh_controls()
            self.hud._prepare_full_window(activate=False, alpha=FULL_ALPHA)
            self.hud._finish_full_window(activate=False)

    def _settled(self, state: str) -> None:
        hud = self.hud
        if state == "orb":
            hud._visible = False
            hud._last_hidden_mono = time.monotonic()
            _USER32.ShowWindow(hud._get_hwnd(), 0)
            hud._set_taskbar_minimized(True, hide=True)
            self._transition.frame = self._orb_frame()
            self._save()
            self._orb_tick()
        else:
            self._surface.hand_back()
            hud._angle_y, hud._angle_x = self._motion.angle_y, self._motion.angle_x
            hud._pulse_phase = self._motion.pulse_phase
            self._motion = None
            activate, self._focus_on_expand = self._focus_on_expand, False
            hud._finish_full_window(activate=activate)

    def fade_out(self, done) -> None:
        self._animation.start(108, lambda progress: self.root.attributes("-alpha", FULL_ALPHA * (1 - progress)), done)

    def cancel_fade(self) -> None:
        if self._transition.state == "full":
            self._animation.cancel()

    def _stop_orb_tick(self) -> None:
        self._frame_deadline = None
        if self._orb_job is not None:
            self.root.after_cancel(self._orb_job)
            self._orb_job = None

    def _orb_tick(self) -> None:
        self._orb_job = None
        if self._transition.state != "orb":
            return
        now = time.monotonic()
        point = win32.cursor_position()
        self._hover.step(now, self._drag.start is None and self._surface.hovered(point))
        if self._drag.start is not None:
            # A background HWND can lose drag messages when the cursor leaves its hit region.
            if point is not None:
                if win32.left_button_down():
                    self._pointer("move", point)
                else:
                    self._pointer("release", point)
                    self._surface.release_capture()
        self._paint(self._transition.frame)
        if self._transition.state != "orb":
            return
        self._topmost.tick(self._surface.hwnd)
        fps = ORB_ACTIVE_FPS if self._motion.target or self._motion.activity > 0 else ORB_IDLE_FPS
        period = 1 / fps
        deadline = (self._frame_deadline or now) + period
        rendered = time.monotonic()
        self._frame_deadline = max(rendered, deadline)
        self._orb_job = self.root.after(max(1, round((deadline - rendered) * 1000)), self._orb_tick)

    def _reposition(self, point=None, *, dpi=None) -> None:
        if self._transition.state != "orb":
            return
        frame = self._place(*(point or self.position), dpi=dpi)
        self._transition.frame = frame
        self._paint(frame)

    def _pointer(self, action, point) -> None:
        if action == "cancel":
            if self._drag.dragging:
                self._save()
            self._drag.cancel()
        if point is None or self._transition.state != "orb":
            return
        frame = self._transition.frame
        on_orb = expand_hit(point[0] - frame.x, point[1] - frame.y, frame.size)
        if action == "menu" and on_orb:
            self.hud._post_ui(self._show_menu, point)
        elif action == "press" and on_orb:
            self._drag.press(point, self.position, win32.drag_threshold(self._dpi), on_orb=on_orb)
        elif action == "move":
            position = self._drag.move(point)
            if position is not None:
                self._reposition(position)
        elif action == "release":
            position, expand = self._drag.release(point, on_orb=on_orb)
            if position is not None:
                self._reposition(position)
                self._save()
            if expand:
                self.hud._post_ui(self.expand_from_menu)

    def _dpi_changed(self, dpi: int) -> None:
        # Handling via the Tk pump avoids recursive messages from UpdateLayeredWindow.
        self.hud._post_ui(self._apply_dpi, dpi)

    def _apply_dpi(self, dpi: int) -> None:
        if self._transition.state == "orb" and dpi != self._dpi:
            self._reposition(dpi=dpi)
            self._save()

    def display_changed(self) -> None:
        if self._transition.state == "orb":
            self._reposition()
            self._save()

    def recover(self) -> None:
        if self.suspended:
            return
        if not self.pinned:
            self._change_mode(True)
        self.display_changed()
        if self._surface is not None:
            self._topmost.tick(self._surface.hwnd, urgent=True)

    def expand_from_menu(self) -> None:
        if not self.suspended:
            self.expand(activate=True)

    def set_size(self, size: str) -> None:
        if size in ORB_MODE_SIZES and size != self.size:
            self.size = size
            self.display_changed()
            self._save()

    def _close_menu(self) -> None:
        if self._context_menu is not None:
            self._context_menu.destroy()
            self._context_menu = None

    def _show_menu(self, point) -> None:
        import tkinter as tk

        if self.suspended or self._transition.state != "orb":
            return
        self._close_menu()
        menu = self._context_menu = tk.Menu(self.root, tearoff=False)
        low = tk.BooleanVar(menu, self.low_power.enabled)
        dnd = tk.BooleanVar(menu, self.dnd)
        choice = tk.StringVar(menu, self.size)
        menu.variables = low, dnd, choice

        def label(key):
            return hud_text(key, self.hud._ui_lang)

        menu.add_command(label=label("orb_expand"), command=self.expand_from_menu)
        menu.add_checkbutton(label=label("low_power_auto"), variable=low, command=self.toggle_low_power)
        menu.add_command(label=label("low_power_suspend"), command=self.low_power.suspend)
        menu.add_checkbutton(label=label("tray_orb_dnd"), variable=dnd, command=self.toggle_dnd)
        sizes = tk.Menu(menu, tearoff=False)
        for key in ORB_MODE_SIZES:
            sizes.add_radiobutton(
                label=label("orb_size_" + key), value=key, variable=choice,
                command=lambda value=key: self.set_size(value),
            )
        menu.add_cascade(label=label("orb_size"), menu=sizes)
        menu.add_command(label=label("orb_unpin"), command=self.toggle)
        try:
            menu.tk_popup(*point)
        finally:
            menu.grab_release()

    def toggle_low_power(self) -> None:
        self.low_power.toggle()
        self._save()

    def wake_or(self, action) -> None:
        if not self.low_power.wake():
            action()

    def _refresh_tray_status(self) -> None:
        tray = getattr(self.hud, "_tray", None)
        if tray is not None:
            reason = self.low_power.reason
            tray.set_suspended_tooltip(hud_text("low_power_suspended_" + reason, self.hud._ui_lang) if reason else None)

    def _enter_suspend(self) -> None:
        self._close_menu()
        self._animation.cancel()
        self._stop_orb_tick()
        self._drag.cancel()
        self._badge.stop_pulse()
        self._focus_on_expand = False
        self.status_voice.silence()
        self._transition.state = "full"
        self._transition.frame = None
        self._motion = None
        if self._surface is not None:
            self._surface.hide()

        hud = self.hud
        hud._pending_taskbar_restore = False
        hud._cancel_withdraw()
        hud._voice_ui.finish_on_hide()
        if hud._voice_ui.preview.active:
            hud._voice_ui.cancel()
        hud._voice_ui._clear_notice()
        hud._voice_ui.preview.clear_flash()
        hud._toggle_anim.cancel()
        for _, tip in self._controls.values():
            tip._hide()
        hud.hide_window()
        hud._set_taskbar_minimized(True, hide=True)
        self._refresh_tray_status()

    def _leave_suspend(self) -> None:
        self._refresh_tray_status()
        if not (self.pinned and self.start()):
            self.hud.show_window()

    def toggle_voice(self) -> None:
        self.status_voice.enabled = not self.status_voice.enabled
        self._sync_voice()
        self.refresh_controls()
        self._save()

    def _sync_voice(self) -> None:
        self._voice_started = True
        if self.status_voice.enabled and self._voice_provider is None:
            self._voice_provider = WindowsStatusTTS()
            self.hud.voice.set_tts_provider(self._voice_provider)
        self.hud.voice.tts_enabled = self.status_voice.enabled
        if not self.status_voice.enabled:
            self.status_voice.silence()

    def toggle_dnd(self) -> None:
        self.dnd = not self.dnd
        if self.dnd:
            self._badge.stop_pulse()
            self.status_voice.silence()
        self._save()

    def note_message(self, event_id: str, *, watching=None) -> bool:
        return self._badge.notify(
            event_id, watching=False if self.suspended else self.watching if watching is None else watching,
            animate=not (self.dnd or self.suspended),
        )

    def note_mobile_message(self) -> None:
        self.note_message("mobile:" + uuid4().hex)

    def request_started(self) -> str:
        event_id = uuid4().hex
        self.status_voice.request_started(event_id)
        return event_id

    def finish_request(self, event_id: str, handler, result) -> None:
        if not self.status_voice.request_finished(event_id):
            return
        self.note_message("reply:" + event_id)
        handler(result)

    def tick(self) -> None:
        self.low_power.poll()
        now = time.monotonic()
        if now < self._next_check:
            return
        self._next_check = now + 0.2
        if now >= self._next_background_poll:
            self._next_background_poll = now + 0.8
            self._poll_background(now)
        if self.suspended:
            return
        if not self._voice_started:
            self._sync_voice()
        self.status_voice.tick()
        watching = self.watching
        if watching and not self.hud._busy and self._background_pending and self.hud._show_bg_notifications():
            self._background_pending = False
            self._background_seen.clear()
        self._badge.mark_read(watching=self.watching and not self._background_pending)

    def _poll_background(self, now: float) -> None:
        # Observe the scheduler's existing outbox; it is drained only into the chat.
        try:
            path = _pending_path(None)
            stamp = path.stat()
            records = read_json(path, [])
        except (OSError, ValueError, TypeError):
            self._background_pending = False
            self._background_seen.clear()
            return
        self._background_pending = bool(records)
        current = set()
        watching = self.watching
        age = max(0.0, time.time() - stamp.st_mtime)
        previous = {}
        for item in records:
            if isinstance(item, str) and self.suspended:
                item = {"text": item, "raw_markdown": item}
            if not isinstance(item, dict):
                continue
            event_id = item.get("id") or ""
            text = item.get("text", "")
            raw = item.get("raw_markdown", "")
            if not (isinstance(raw, str) and isinstance(text, str)):
                continue
            completion = raw.startswith("# ") and raw != text
            if not completion and not self.suspended:
                continue
            title = raw.split("\n", 1)[0][2:].strip() if completion else ""
            line = text.split("\n", 1)[0].strip()
            if title != line:
                title = ""
            digest = sha256(raw.encode("utf-8")).hexdigest()
            occurrence = previous.get(digest, 0)
            previous[digest] = occurrence + 1
            key = "task:" + (event_id or f"{digest}:{occurrence}")
            current.add(key)
            if key in self._background_seen:
                continue
            display_id = key if event_id else f"{key}:{stamp.st_mtime_ns}"
            if self.note_message(display_id, watching=watching) and completion and not self.suspended:
                self.status_voice.task_finished(title, watching=False, created=now - age)
        self._background_seen = current

    def close(self) -> None:
        self._close_menu()
        self._animation.cancel()
        self._stop_orb_tick()
        self.status_voice.silence()
        if self._voice_provider is not None:
            self._voice_provider.close()
        if self._surface is not None:
            self._surface.close()
