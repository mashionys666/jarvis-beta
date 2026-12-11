"""Debounced, manually latched suspension for desktop HUD rendering."""
from __future__ import annotations

import ctypes
import math
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass, fields

POLL_SECONDS = 5.0
CPU_THRESHOLD = 70.0
CPU_SUSTAIN_SECONDS = 20.0
CPU_WAKE_GRACE_SECONDS = 600.0
GAME_SUSTAIN_SECONDS = 5.0


@dataclass(frozen=True)
class LowPowerSensitivity:
    poll_seconds: float = POLL_SECONDS
    cpu_threshold: float = CPU_THRESHOLD
    cpu_sustain_seconds: float = CPU_SUSTAIN_SECONDS
    cpu_wake_grace_seconds: float = CPU_WAKE_GRACE_SECONDS
    game_sustain_seconds: float = GAME_SUSTAIN_SECONDS

    @classmethod
    def from_state(cls, values):
        if not isinstance(values, dict):
            return cls()
        values = {field.name: values.get(field.name) for field in fields(cls)}
        return cls(**{
            key: float(value) for key, value in values.items()
            if type(value) in (int, float) and 1 <= value <= (100 if key == "cpu_threshold" else 3600)
            and math.isfinite(value)
        })


def get_system_times() -> tuple[int, int] | None:
    """Return idle and kernel+user FILETIME ticks; kernel includes idle."""
    if sys.platform != "win32":
        return None
    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None

    def ticks(value):
        return (value.dwHighDateTime << 32) | value.dwLowDateTime

    return ticks(idle), ticks(kernel) + ticks(user)


def game_active() -> bool:
    from app.game_guard import is_fullscreen_or_game_active
    from app.hud_win32_guard import fullscreen_busy

    return fullscreen_busy(exclusive_only=True) or is_fullscreen_or_game_active()[0]


class LowPowerGuard:
    def __init__(self, on_suspend, on_wake, *, enabled=True, sensitivity=None,
                 clock=time.monotonic, system_times=get_system_times, game=game_active):
        self.on_suspend, self.on_wake = on_suspend, on_wake
        self.enabled = enabled
        self.sensitivity = sensitivity or LowPowerSensitivity()
        self.clock, self.system_times, self.game = clock, system_times, game
        self.reason = None
        self._cpu_allowed_at = float("-inf")
        self._reset_sampling()

    @property
    def suspended(self) -> bool:
        return self.reason is not None

    def _reset_sampling(self):
        self._next_poll = float("-inf")
        self._last_poll = self._game_since = self._high_since = self._times = None

    def toggle(self) -> None:
        self.enabled = not self.enabled
        self._reset_sampling()

    def suspend(self, reason="manual") -> bool:
        if self.suspended:
            return False
        self.reason = reason
        self._reset_sampling()
        self.on_suspend()
        return True

    def wake(self) -> bool:
        if not self.suspended:
            return False
        self.reason = None
        self._cpu_allowed_at = self.clock() + self.sensitivity.cpu_wake_grace_seconds
        self._reset_sampling()
        self.on_wake()
        return True

    def poll(self) -> None:
        if not self.enabled or self.suspended:
            return
        now = self.clock()
        if now < self._next_poll:
            return
        limits = self.sensitivity
        previous = self._last_poll
        if previous is not None and now - previous > limits.poll_seconds * 1.5:
            self._reset_sampling()
            previous = None
        self._last_poll, self._next_poll = now, now + limits.poll_seconds

        if self.game():
            if self._game_since is None:
                self._game_since = now
            elif now - self._game_since >= limits.game_sustain_seconds:
                self.suspend("game")
                return
        else:
            self._game_since = None

        last_times, self._times = self._times, self.system_times()
        if now < self._cpu_allowed_at or last_times is None or self._times is None:
            self._high_since = None
            return
        idle = self._times[0] - last_times[0]
        total = self._times[1] - last_times[1]
        if total <= 0 or not 0 <= idle <= total or 100 * (total - idle) < limits.cpu_threshold * total:
            self._high_since = None
            return
        if self._high_since is None:
            self._high_since = max(previous, self._cpu_allowed_at)
        if now - self._high_since >= limits.cpu_sustain_seconds:
            self.suspend("cpu")
