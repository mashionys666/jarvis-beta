"""Shared timing and color interpolation for HUD transitions."""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
import tkinter as tk

GRID = 8


def ease_out_cubic(t: float) -> float:
    return 1.0 - (1.0 - min(1.0, max(0.0, t))) ** 3


def lerp(start: float, end: float, progress: float) -> float:
    return start + (end - start) * progress


ORB_BACKGROUND_FPS = 12
ORB_VISIBLE_FPS = 60
ORB_IDLE_PERIOD = 5.5
ORB_ACTIVE_PERIOD = 2.2
ORB_IDLE_SPEED = 0.7
ORB_ACTIVE_SPEED = 2.2


class OrbCadence:
    """Use wall time for motion, and one deadline per visible window for painting."""
    def __init__(self, request_timer=None):
        self._request_timer = request_timer
        self._release = None
        self.deadline = None
        self.last_fps = None

    def reset(self):
        if self._release is not None:
            self._release()
            self._release = None
        self.deadline = self.last_fps = None

    def delay(self, start, end, *, interacting, background):
        # Pointer motion only overrides power saving. Both visible modes share the same cadence.
        fps = ORB_BACKGROUND_FPS if background and not interacting else ORB_VISIBLE_FPS
        if fps != self.last_fps:
            # Keep one timer lease while visible to avoid coarse Windows timer jitter.
            if fps == ORB_BACKGROUND_FPS:
                self.reset()
            elif self._release is None and self._request_timer is not None:
                self._release = self._request_timer()
            self.deadline = start
            self.last_fps = fps
        self.deadline += 1 / fps
        # Never spin to catch up after a stalled compositor or a display change.
        if self.deadline <= end:
            self.deadline = end + min(1 / fps, max(.002, (end - start) * .4))
        return max(1, round((self.deadline - end) * 1000))


@dataclass(frozen=True)
class OrbRenderStyle:
    amount: float
    activity: float
    phase: float
    unread_tint: float
    inner_scale: float = 1.0

    @property
    def breath(self) -> float:
        return 1.0 + 0.04 * math.sin(self.phase)

    @property
    def core_brightness(self) -> float:
        return (1.0 + 0.15 * math.sin(self.phase)) * (1.0 + 0.35 * self.activity)


class OrbMotion:
    """Keep rotation and breathing phase continuous across activity changes."""

    def __init__(self, now, angle_y, angle_x, pulse_phase, *, busy=False, listening=False, voice_blend=None):
        self.now = self.changed = now
        self.angle_y, self.angle_x = angle_y, angle_x
        self.pulse_phase = pulse_phase
        self.phase = pulse_phase * 1.15
        self.activity = self._from_activity = float(busy or listening)
        self.target = busy or listening
        self.voice = self._from_voice = float(listening) if voice_blend is None else voice_blend
        self._voice_target = listening
        self._voice_changed = now
        self.unread_tint = self._from_unread = 0.0
        self._unread_target = False
        self._unread_changed = now

    @staticmethod
    def _blend(start, target, elapsed):
        progress = min(1.0, max(0.0, elapsed / (0.65 if target else 0.8)))
        return lerp(start, float(target), progress * progress * (3.0 - 2.0 * progress))

    def step(self, now, *, busy, listening, unread=False):
        elapsed = min(0.10, max(0.0, now - self.now))
        self.now = now
        self.activity = self._blend(self._from_activity, self.target, now - self.changed)
        self.voice = self._blend(self._from_voice, self._voice_target, now - self._voice_changed)
        if (busy or listening) != self.target:
            self._from_activity, self.target, self.changed = self.activity, busy or listening, now
        if listening != self._voice_target:
            self._from_voice, self._voice_target, self._voice_changed = self.voice, listening, now
        self.unread_tint = self._blend(self._from_unread, self._unread_target, now - self._unread_changed)
        if unread != self._unread_target:
            self._from_unread, self._unread_target, self._unread_changed = self.unread_tint, unread, now
        frames = elapsed / 0.042
        speed = ORB_IDLE_SPEED * lerp(1.0, ORB_ACTIVE_SPEED, self.activity)
        self.angle_y += 0.015 * speed * frames
        self.pulse_phase += 0.048 * speed * frames
        self.phase += math.tau * elapsed * lerp(1 / ORB_IDLE_PERIOD, 1 / ORB_ACTIVE_PERIOD, self.activity)
        target_x = 0.34 + 0.12 * math.sin(self.pulse_phase * 0.38)
        self.angle_x = lerp(self.angle_x, target_x, min(1.0, elapsed / 0.65))
        return speed * frames

    def style(self, amount, *, inner_scale=1.0):
        return OrbRenderStyle(amount, self.activity, self.phase, self.unread_tint, inner_scale)


def mix_color(widget: tk.Misc, start: str, end: str, progress: float) -> str:
    a, b = widget.winfo_rgb(start), widget.winfo_rgb(end)
    return "#" + "".join(f"{round(lerp(x, y, progress) / 257):02x}" for x, y in zip(a, b))


class HudAnimation:
    def __init__(self, scheduler, clock=time.perf_counter):
        self.scheduler = scheduler
        self.clock = clock
        self._job = None
        self._generation = 0

    def cancel(self) -> None:
        self._generation += 1
        if self._job is not None:
            self.scheduler.after_cancel(self._job)
            self._job = None

    def start(self, duration_ms, paint, done=lambda: None, *, interval_ms=16) -> None:
        self.cancel()
        generation = self._generation
        started = self.clock()

        def frame():
            if generation != self._generation:
                return
            self._job = None
            frame_started = self.clock()
            elapsed = (frame_started - started) * 1000
            progress = min(1.0, elapsed / duration_ms)
            paint(ease_out_cubic(progress))
            if generation != self._generation:
                return
            if progress >= 1.0:
                done()
            else:
                render_ms = (self.clock() - frame_started) * 1000
                self._job = self.scheduler.after(max(1, round(interval_ms - render_ms)), frame)

        frame()
