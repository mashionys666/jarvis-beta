"""Desktop orb transitions, pointer gestures, unread events, and HUD integration."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
from hashlib import sha256
import logging
from pathlib import Path
import time
from uuid import uuid4

from app import hud_win32_guard as win32
from app import hud_winter
from app.hud_alerts import BackgroundAlerts, migrate_alerts, peer_card_source
from app.hud_idle_collapse import IdleCollapse
from app.hud_low_power import LowPowerGuard, LowPowerSensitivity
from app.hud_motion import GRID, HudAnimation, OrbCadence, OrbMotion, lerp
from app.hud_orb_play import OrbPlay
from app.hud_orb_surface import (
    HOVER_FADE_SECONDS, HOVER_SECONDS, ORB_MODE_SIZES, OrbSurface, badge_scale, decorate_orb,
)
from app.hud_status_voice import StatusVoice, WindowsStatusTTS
from app.hud_widgets import hud_text
from app.hud_win32 import _USER32
from core.bg_tasks import _pending_path, enqueue_bg_notification
from core.file_store import read_json, write_json
from core.paths import get_data_dir, require_plain_path

FULL_ALPHA = 0.96
TRANSITION_MS = 220
PULSE_SECONDS = 0.18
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
            self.start_pulse()
        return True

    @property
    def count(self) -> int:
        return len(self._unread)

    @property
    def pulse(self) -> float:
        return max(0.0, 1.0 - (self.clock() - self._pulse) / PULSE_SECONDS) if self._pulse is not None else 0.0

    def start_pulse(self) -> None:
        self._pulse = self.clock()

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
        migrated = migrate_alerts(state)
        self.idle_collapse = IdleCollapse(state)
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
        self._follow_on_expand = self.position is not None
        self._dpi = 96
        self._surface: OrbSurface | None = None
        self._drag = OrbDrag()
        self._play = OrbPlay()
        self._badge = UnreadBadge()
        self._display_unread = 0
        self._alerts = BackgroundAlerts()
        self._request_names: dict[str, str] = {}
        self._topmost = TopmostRefresh()
        self._animation = HudAnimation(self.root)
        self._transition = OrbTransition(self._animation, self._paint, self._settled)
        self._orb_job = None
        self._focus_on_expand = False
        self._voice_provider = None
        self.status_voice = StatusVoice(
            hud.voice, lang=lambda: hud._ui_lang,
            muted=lambda: self.background or self.dnd or win32.fullscreen_busy(),
        )
        self.status_voice.enabled = state.get("alerts_enabled") is not False
        if "tts_enabled" in state:
            hud.voice.tts_enabled = state["tts_enabled"] is True
        if migrated:
            self._save()
        self._controls = {}
        self._next_check = 0.0
        self._next_background_poll = 0.0
        self._background_pending = False
        self._background_seen: set[str] = set()
        self._motion = None
        self._hover = OrbHover()
        self._cadence = OrbCadence(win32.request_animation_timer)
        self.coasting = False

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
                and getattr(getattr(hud, "_conversation", None), "opened", True) is not False
                and hud.chat_canvas.winfo_viewable() and hud.chat_canvas.yview()[1] >= 0.999
                and win32.foreground_is(hud._get_hwnd()))

    def add_controls(self, parent, button_config, tooltip) -> None:
        import tkinter as tk

        for name, glyph, command in (
            ("orb_pin", "\ue718", self.toggle),
            ("alerts_enabled", "🔔", self.toggle_alerts),
        ):
            button = tk.Button(parent, text=glyph, command=command, **button_config)
            if name == "orb_pin":
                button.configure(font=("Segoe MDL2 Assets", 11), padx=8)
            button.pack(side="left")
            self._controls[name] = button, tooltip(button, "")
        self.refresh_controls()

    def refresh_controls(self) -> None:
        from app.hud_widgets import _bind_hover

        self._refresh_tray_status()
        states = {"orb_pin": self.pinned, "alerts_enabled": self.status_voice.enabled}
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
                "alerts_enabled": self.status_voice.enabled, "do_not_disturb": self.dnd,
                "idle_collapse_enabled": self.idle_collapse.enabled,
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
        self._stop_orb_tick()
        self._drag.cancel()
        self._play.reset()
        self._hover = OrbHover()
        self.pinned = to_orb
        self._clear_background_alerts()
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
            if panel := getattr(hud, "_conversation", None):
                panel.settle()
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
            if previous == "orb" and self._follow_on_expand:
                frame = self._transition.frame
                if panel := getattr(hud, "_conversation", None):
                    panel.reflow(orb_center=(frame.x + frame.size // 2, frame.y + frame.size // 2))
                    self.root.update_idletasks()
                self._follow_on_expand = False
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
            time.monotonic(), busy=hud._busy, listening=hud.voice.listening, unread=self._display_unread > 0,
        )
        self._surface.overlay.model.step_all(0.9 * speed, 0.85 * speed, 0.85 * speed)
        amount = max(0.0, min(1.0, 1.0 - frame.alpha / FULL_ALPHA))
        compact_size = ORB_MODE_SIZES[self.size] * self._dpi / 96
        # Interpolate the visible brain diameter independently of the transparent margins.
        inner_scale = lerp(hud._orb_size, compact_size * ORB_INNER_SCALE, amount) / frame.size
        style = motion.style(amount, inner_scale=inner_scale)
        decoration = None
        unread = self._display_unread if self._transition.state == "orb" else 0
        pulse = self._badge.pulse if unread and not self.dnd else 0
        settled = self._transition.state == "orb"
        cue = self._play.sample(motion.now) if settled else None
        winter = (max(0.0, (amount - .68) / .32)
                  if self._transition.state != "full" and hud_winter.in_season() else 0.0)
        if winter or (settled and (unread or self._hover.opacity)):
            def decoration(pixels):
                if winter:
                    hud_winter.paint(pixels, motion.now, winter, cue=cue)
                if settled and (unread or self._hover.opacity):
                    decorate_orb(pixels, hud.THEME, self._dpi, unread=unread, pulse=pulse, hint=self._hover.opacity)
        try:
            self._surface.present(
                frame.x, frame.y, frame.size, motion, style, decoration,
                busy=hud._busy, tightness=lerp(hud._orb_tightness, 1.0, amount),
                mic_level=getattr(getattr(hud, "_voice_ui", None), "level", 0.) if hud.voice.listening else 0.,
                badge_scale=badge_scale(pulse) if unread else 0,
                cue=cue,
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
            if activate:
                self.mark_read()

    def fade_out(self, done) -> None:
        self._animation.start(108, lambda progress: self.root.attributes("-alpha", FULL_ALPHA * (1 - progress)), done)

    def cancel_fade(self) -> None:
        if self._transition.state == "full":
            self._animation.cancel()

    def _stop_orb_tick(self) -> None:
        self._cadence.reset()
        if self._orb_job is not None:
            self.root.after_cancel(self._orb_job)
            self._orb_job = None

    def _orb_tick(self) -> None:
        self._orb_job = None
        if self._transition.state != "orb":
            return
        now = time.monotonic()
        if self._play.open_due(now):
            self.expand_from_menu()
            return
        try:
            point = win32.cursor_position()
            hovered = self._drag.start is None and self._surface.hovered(point)
            down = self._drag.start is not None and win32.left_button_down()
            self._pointer_failed = False
        except (OSError, ctypes.ArgumentError):
            if not getattr(self, "_pointer_failed", False):
                _LOG.exception("Could not sample the floating orb pointer")
            self._pointer_failed = True
            point, hovered, down = None, False, False
        self._hover.step(now, hovered)
        if self._drag.start is not None:
            # A background HWND can lose drag messages when the cursor leaves its hit region.
            if point is not None:
                if down:
                    self._pointer("move", point)
                else:
                    self._pointer("release", point)
                    self._surface.release_capture()
        if self._transition.state != "orb":
            return
        pressed = self._drag.start is not None
        self._surface.track(point if hovered or pressed else None, now)
        self._paint(self._transition.frame)
        if self._transition.state != "orb":
            return
        self._topmost.tick(self._surface.hwnd)
        engaged = pressed or self._surface.overlay.interacting(now)
        coast = self.coasting and self._play.started is None and not self._play.kick
        delay = self._cadence.delay(now, time.monotonic(), interacting=engaged, background=coast)
        self._orb_job = self.root.after(delay, self._orb_tick)

    def _reposition(self, point=None, *, dpi=None) -> None:
        if self._transition.state != "orb":
            return
        frame = self._place(*(point or self.position), dpi=dpi)
        if point is not None:
            if frame == self._transition.frame:
                return
            self._follow_on_expand = True
        self._transition.frame = frame
        if point is None or not self._surface.move_to(frame.x, frame.y, frame.size):
            self._paint(frame)

    def _pointer(self, action, point) -> None:
        if action == "cancel":
            if self._drag.dragging:
                self._save()
            if self._drag.start is not None:
                self._play.cancel_press()
            self._drag.cancel()
        if point is None or self._transition.state != "orb":
            return
        on_orb = self._surface.hit(point)
        if action == "menu" and on_orb:
            self._play.reset()
            self.hud._post_ui(self._show_menu, point)
        elif action == "press" and on_orb:
            self._drag.press(point, self.position, win32.drag_threshold(self._dpi), on_orb=on_orb)
            self._play.press(point, time.monotonic())
        elif action == "move":
            position = self._drag.move(point)
            if position is not None:
                self._play.cancel_press()
                self._reposition(position)
        elif action == "release" and self._drag.start is not None:
            dx = point[0] - self._drag.start[0]
            position, expand = self._drag.release(point, on_orb=on_orb)
            hide = self._play.release(point, time.monotonic(), tap=expand, drag_dx=dx if position else 0)
            if position is not None:
                self._reposition(position)
                self._save()
            if hide:
                self.hud._post_ui(self._hide_pinned)

    def _hide_pinned(self):
        if self._transition.state == "orb" and not self.suspended:
            self.pinned = False
            self._save()
            self._hide_to_tray()
            self.refresh_controls()

    def _dpi_changed(self, dpi: int) -> None:
        # Handling via the Tk pump avoids recursive messages from UpdateLayeredWindow.
        self.hud._post_ui(self._apply_dpi, dpi)

    def _apply_dpi(self, dpi: int) -> None:
        if self._transition.state == "orb" and dpi != self._dpi:
            self._reposition(dpi=dpi)
            self._save()

    def display_changed(self) -> None:
        if panel := getattr(self.hud, "_conversation", None):
            panel.reflow()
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
            self._refresh_tray_status()
            self._save()

    def _show_menu(self, point) -> None:
        if not self.suspended and self._transition.state == "orb":
            self.hud._tray.show_orb_menu(point)

    def toggle_low_power(self) -> None:
        self.low_power.toggle()
        self._refresh_tray_status()
        self._save()

    def wake_or(self, action) -> None:
        if not self.low_power.wake():
            action()

    def _refresh_tray_status(self) -> None:
        tray = getattr(self.hud, "_tray", None)
        if tray is None:
            return
        tray.set_menu_state(
            dnd=self.dnd, low_power=self.low_power.enabled, orb_size=self.size,
            alerts=self.status_voice.enabled, idle_collapse=self.idle_collapse.enabled,
        )
        reason, lang = self.low_power.reason, self.hud._ui_lang
        status = hud_text("low_power_suspended_" + reason, lang) if reason else ""
        count = self._display_unread
        if count:
            unread = hud_text("alerts_unread", lang, count=min(count, 999))
            status = (status or self.hud._peer_tooltip()) + " · " + unread
        tray.set_suspended_tooltip(status or None)

    def _enter_suspend(self) -> None:
        self._hide_to_tray()

    def _hide_to_tray(self) -> None:
        self._animation.cancel()
        self._stop_orb_tick()
        self._drag.cancel()
        self._play.reset()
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
        self.hud._mark_interact()
        self._clear_background_alerts()
        self._refresh_tray_status()
        if not (self.pinned and self.start()):
            self.hud.show_window()

    def toggle_alerts(self) -> None:
        self.status_voice.enabled = not self.status_voice.enabled
        self._sync_voice()
        if not self.status_voice.enabled:
            self._clear_background_alerts()
        self._sync_alert_visibility(animate=False)
        self.refresh_controls()
        self._save()

    def _sync_voice(self) -> None:
        if self.status_voice.enabled and self.hud.voice.tts_enabled:
            if self._voice_provider is None and not self.hud.voice.tts_available:
                self._voice_provider = WindowsStatusTTS()
                self.hud.voice.set_tts_provider(self._voice_provider)
        else:
            self.status_voice.silence()

    def toggle_dnd(self) -> None:
        self.dnd = not self.dnd
        if self.dnd:
            self._badge.stop_pulse()
            self.status_voice.silence()
            self._clear_background_alerts()
        self._sync_alert_visibility(animate=False)
        self._refresh_tray_status()
        self._save()

    def toggle_idle_collapse(self) -> None:
        self.idle_collapse.enabled = not self.idle_collapse.enabled
        self.hud._mark_interact()
        self._refresh_tray_status()
        self._save()

    @property
    def background(self) -> bool:
        return self.suspended or (not self.compact and (not self.hud._visible or self.hud._minimizing))

    def _clear_background_alerts(self):
        if self._alerts.clear():
            tray = getattr(self.hud, "_tray", None)
            if tray is not None:
                tray.dismiss_notifications()

    def _sync_alert_visibility(self, *, animate, fullscreen=None):
        if fullscreen is None:
            fullscreen = win32.fullscreen_busy()
        count = self._display_unread
        if not self.status_voice.enabled:
            count = 0
        elif not self.dnd and not fullscreen:
            count = self._badge.count
        if count != self._display_unread:
            if animate and count > self._display_unread and self.compact and not self.suspended:
                self._badge.start_pulse()
            self._display_unread = count
            self._refresh_tray_status()

    def mark_read(self):
        self._badge.mark_read(watching=True)
        self._clear_background_alerts()
        if self._display_unread:
            self._display_unread = 0
            self._refresh_tray_status()

    def open_alert(self):
        self.low_power.wake()
        self.hud.show_window()
        self.mark_read()

    def note_message(self, event_id: str, *, watching=None, kind="message", name="", created=None) -> bool:
        fullscreen = win32.fullscreen_busy()
        watching = self.watching if watching is None else watching
        if not self._badge.notify(event_id, watching=watching and not (self.suspended or fullscreen), animate=False):
            return False
        self._sync_alert_visibility(animate=True, fullscreen=fullscreen)
        if self.status_voice.enabled and not (self.dnd or fullscreen):
            if self.background or (kind == "alarm" and self.compact):
                tray = getattr(self.hud, "_tray", None)
                self._alerts.note(kind, name, time.monotonic(), self.hud._ui_lang,
                                  None if tray is None else tray.notify)
            elif kind == "task":
                self.status_voice.task_finished(name, watching=False, created=created)
        return True

    def note_mobile_message(self) -> None:
        self.note_message("mobile:" + uuid4().hex, name=hud_text("alerts_mobile", self.hud._ui_lang))

    def note_group_task(self, task: str) -> None:
        self.note_message("group-task:" + uuid4().hex, kind="task", name=task.partition("\n")[0])

    def present_peer_card(self, text: str) -> None:
        # The inbox has already verified and deduplicated the signed event ID.
        self.note_message("peer:" + uuid4().hex, name=peer_card_source(text))
        if self.hud._visible and not self.hud._minimizing and not self.compact:
            self.hud._add_bubble("peer", text, self.hud._now_hm())
        else:
            enqueue_bg_notification(text)

    def request_started(self, task="") -> str:
        event_id = uuid4().hex
        self.status_voice.request_started(event_id)
        self._request_names[event_id] = task
        return event_id

    def discard_request(self, event_id: str) -> None:
        """Release a superseded turn without notifying in the new conversation."""
        self.status_voice.request_finished(event_id)
        self._request_names.pop(event_id, None)

    def finish_request(self, event_id: str, handler, result, failed=False) -> None:
        if not self.status_voice.request_finished(event_id):
            return
        name = self._request_names.pop(event_id, "")
        try:
            self.note_message("reply:" + event_id, kind="reply_error" if failed else "task", name="" if failed else name)
        finally:
            handler(result)

    def _poll_idle(self, now, fullscreen):
        hud = self.hud
        blocked = (self.suspended or self.compact or self.pinned or not hud._visible or hud._minimizing
                   or fullscreen or hud.voice.listening or hud._voice_ui.preview.active or hud._drag_origin is not None)
        # Waiting for a desktop answer is active reading time. Background
        # jobs may still be busy and must not keep the window expanded.
        blocked = blocked or getattr(hud, "_reply_stream", None) is not None
        if not blocked:
            blocked = (win32.left_button_down() or win32.cursor_in_window(hud._get_hwnd())
                       or win32.cockpit_foreground())
        if self.idle_collapse.due(now, hud._last_interact_mono, blocked=blocked):
            self.toggle()

    def tick(self) -> None:
        self.low_power.poll()
        now = time.monotonic()
        if now < self._next_check:
            return
        self._next_check = now + 0.2
        fullscreen = win32.fullscreen_busy()
        # Notification suppression also covers ordinary foreground windows (QUNS_BUSY).
        # Absence or exclusive/presentation state may reduce animation cadence;
        # keep the broader signal below for notifications, not rendering.
        self.coasting = (not self.suspended and self.low_power.enabled
                         and win32.animation_background())
        if not self.suspended:
            self._sync_voice()
            self.status_voice.tick()
        if now >= self._next_background_poll:
            self._next_background_poll = now + 0.8
            self._poll_background(now)
        if (self.background or self.compact) and self.status_voice.enabled and not (self.dnd or fullscreen):
            tray = getattr(self.hud, "_tray", None)
            self._alerts.flush(now, self.hud._ui_lang, None if tray is None else tray.notify)
        else:
            self._clear_background_alerts()
        self._sync_alert_visibility(animate=True, fullscreen=fullscreen)
        if not fullscreen and self.watching:
            if not self.hud._busy and self._background_pending and self.hud._show_bg_notifications():
                self._background_pending = False
                self._background_seen.clear()
            if not self._background_pending:
                self.mark_read()
        self._poll_idle(now, fullscreen)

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
            if isinstance(item, str) and self.suspended and not peer_card_source(item):
                item = {"text": item, "raw_markdown": item}
            if not isinstance(item, dict):
                continue
            event_id = item.get("id") or ""
            text = item.get("text", "")
            raw = item.get("raw_markdown", "")
            if not (isinstance(event_id, str) and isinstance(raw, str) and isinstance(text, str)):
                continue
            alarm = event_id.startswith("alarm:")
            completion = not alarm and raw.startswith("# ") and raw != text
            if not (completion or alarm or self.suspended):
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
            kind = "alarm" if alarm else "task" if completion else "message"
            self.note_message(display_id, watching=watching, kind=kind, name=title, created=now - age)
        self._background_seen = current

    def close(self) -> None:
        self._clear_background_alerts()
        self._animation.cancel()
        self._stop_orb_tick()
        self.status_voice.silence()
        if self._voice_provider is not None:
            self._voice_provider.close()
        if self._surface is not None:
            self._surface.close()
