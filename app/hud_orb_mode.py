"""Desktop orb transitions, pointer gestures, unread events, and HUD integration."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import logging
from pathlib import Path
import time
from uuid import uuid4

from app import hud_win32_guard as win32
from app.hud_motion import GRID, HudAnimation, lerp
from app.hud_orb_surface import ORB_PIXELS, OrbSurface, expand_hit
from app.hud_status_voice import StatusVoice, WindowsStatusTTS
from app.hud_widgets import hud_text
from app.hud_win32 import _USER32
from core.bg_tasks import _pending_path
from core.file_store import read_json, write_json
from core.paths import get_data_dir, require_plain_path

FULL_ALPHA = 0.96
TRANSITION_MS = 220
PULSE_SECONDS = 2.2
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

    def press(self, point, position, threshold, *, on_badge: bool) -> None:
        self.start = point
        self.position = position
        self.threshold = threshold
        self.on_badge = on_badge
        self.dragging = False

    def move(self, point):
        if self.start is None:
            return None
        dx, dy = point[0] - self.start[0], point[1] - self.start[1]
        self.dragging |= abs(dx) > self.threshold[0] or abs(dy) > self.threshold[1]
        if self.dragging:
            return self.position[0] + dx, self.position[1] + dy
        return None

    def release(self, point, *, on_badge: bool):
        position = self.move(point)
        expand = self.start is not None and not self.dragging and self.on_badge and on_badge
        self.cancel()
        return position, expand


class UnreadBadge:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._seen: dict[str, None] = {}
        self._unread: set[str] = set()
        self._pulse = None

    def notify(self, event_id: str, *, watching: bool) -> bool:
        if event_id in self._seen:
            return False
        self._seen[event_id] = None
        if len(self._seen) > 2048:
            self._seen.pop(next(iter(self._seen)))
        if watching:
            return False
        self._unread.add(event_id)
        self._pulse = self.clock()
        return True

    @property
    def count(self) -> int:
        return len(self._unread)

    @property
    def pulse(self) -> float:
        return max(0.0, 1.0 - (self.clock() - self._pulse) / PULSE_SECONDS) if self._pulse is not None else 0.0

    def mark_read(self, *, watching: bool) -> None:
        if watching:
            self._unread.clear()
            self._pulse = None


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
        self.pinned = state.get("orb_pinned") is True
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
            hud.voice, lang=lambda: hud._ui_lang, muted=lambda: self.dnd or win32.fullscreen_busy(),
        )
        self.status_voice.enabled = state.get("status_voice") is True
        self._controls = {}
        self._next_check = 0.0
        self._next_background_poll = 0.0
        self._background_pending = False
        self._background_seen: set[str] = set()
        self._last_interaction = time.monotonic()
        self._voice_started = False

    @property
    def compact(self) -> bool:
        return self._transition.state != "full"

    @property
    def watching(self) -> bool:
        hud = self.hud
        return (not self.compact and hud._visible and not hud._minimizing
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
            write_json(self._state_path, {
                "orb_pinned": self.pinned, "orb_position": self.position,
                "status_voice": self.status_voice.enabled, "do_not_disturb": self.dnd,
            })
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
        size = round(ORB_PIXELS * self._dpi / 96)
        clamped = win32.clamp_to_visible_workarea(x, y, size, size)
        if clamped != (x, y):
            x, y = clamped
            self._dpi = win32.monitor_dpi(x + GRID, y + GRID)
            size = round(ORB_PIXELS * self._dpi / 96)
            clamped = win32.clamp_to_visible_workarea(x, y, size, size)
        self.position = clamped
        return OrbFrame(*clamped, size, 0.0)

    def _orb_frame(self) -> OrbFrame:
        full = self._full_frame()
        delta = (full.size - ORB_PIXELS) // 2
        return self._place(*(self.position or (full.x + delta, full.y + delta)))

    def _change_mode(self, to_orb: bool, *, restoring=False) -> bool:
        hud = self.hud
        if to_orb and hud._orb_overlay is None:
            return False
        if self._surface is None:
            try:
                self._surface = OrbSurface(hud._orb_overlay, self._pointer, self._dpi_changed)
            except (AttributeError, OSError):
                _LOG.exception("Floating orb is unavailable")
                return False
        self._stop_orb_tick()
        self._drag.cancel()
        self._last_interaction = time.monotonic()
        self.pinned = to_orb
        if to_orb:
            self._focus_on_expand = False
        self.refresh_controls()
        previous = self._transition.state
        self.cancel_fade()
        # Set the transition state before any Tk geometry callbacks can paint the full orb.
        self._transition.state = "shrinking" if to_orb else "growing"
        if to_orb:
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
        now = time.monotonic()
        try:
            self._surface.present(
                frame.x, frame.y, frame.size, now % 100.0, self.hud.THEME,
                self._badge.count, self._badge.pulse, badge=True,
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
            hud._orb_overlay.release_buffers()
            self._topmost.tick(self._surface.hwnd, urgent=True)
            self._transition.frame = self._orb_frame()
            self._save()
            self._orb_tick()
        else:
            self._surface.hide()
            activate, self._focus_on_expand = self._focus_on_expand, False
            hud._finish_full_window(activate=activate)

    def fade_out(self, done) -> None:
        self._animation.start(108, lambda progress: self.root.attributes("-alpha", FULL_ALPHA * (1 - progress)), done)

    def cancel_fade(self) -> None:
        if self._transition.state == "full":
            self._animation.cancel()

    def _stop_orb_tick(self) -> None:
        if self._orb_job is not None:
            self.root.after_cancel(self._orb_job)
            self._orb_job = None

    def _orb_tick(self) -> None:
        self._orb_job = None
        if self._transition.state != "orb":
            return
        self._topmost.tick(self._surface.hwnd)
        if self._drag.start is not None:
            # A background HWND can lose drag messages when the cursor leaves its hit region.
            point = win32.cursor_position()
            if point is not None:
                if win32.left_button_down():
                    self._pointer("move", point)
                else:
                    self._pointer("release", point)
                    self._surface.release_capture()
        self._paint(self._transition.frame)
        if self._transition.state != "orb":
            return
        active = self._badge.pulse or time.monotonic() - self._last_interaction < 1.5
        self._orb_job = self.root.after(33 if active else 80, self._orb_tick)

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
        on_badge = expand_hit(point[0] - frame.x, point[1] - frame.y, frame.size)
        if action == "press":
            self._last_interaction = time.monotonic()
            self._drag.press(point, self.position, win32.drag_threshold(self._dpi), on_badge=on_badge)
        elif action == "move":
            position = self._drag.move(point)
            if position is not None:
                self._reposition(position)
        elif action == "release":
            position, expand = self._drag.release(point, on_badge=on_badge)
            if position is not None:
                self._reposition(position)
                self._save()
            if expand:
                self.hud._post_ui(self.expand)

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
        if not self.pinned:
            self._change_mode(True)
        self.display_changed()
        if self._surface is not None:
            self._topmost.tick(self._surface.hwnd, urgent=True)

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
            self.status_voice.silence()
        self._save()

    def note_message(self, event_id: str, *, watching=None) -> None:
        self._badge.notify(event_id, watching=self.watching if watching is None else watching)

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
        now = time.monotonic()
        if now < self._next_check:
            return
        self._next_check = now + 0.2
        if not self._voice_started:
            self._sync_voice()
        if now >= self._next_background_poll:
            self._next_background_poll = now + 0.8
            self._poll_background(now)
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
            if isinstance(item, str):
                continue  # Legacy reminders carry no completion metadata.
            if not isinstance(item, dict):
                continue
            event_id = item.get("id") or ""
            text = item.get("text", "")
            raw = item.get("raw_markdown", "")
            if not (isinstance(raw, str) and isinstance(text, str) and raw.startswith("# ") and raw != text):
                continue
            title = raw.split("\n", 1)[0][2:].strip()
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
            if self._badge.notify(display_id, watching=watching):
                self.status_voice.task_finished(title, watching=False, created=now - age)
        self._background_seen = current

    def close(self) -> None:
        self._animation.cancel()
        self._stop_orb_tick()
        self.status_voice.silence()
        if self._voice_provider is not None:
            self._voice_provider.close()
        if self._surface is not None:
            self._surface.close()
