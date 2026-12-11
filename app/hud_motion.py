"""Shared timing and color interpolation for HUD transitions."""
from __future__ import annotations

import time
import tkinter as tk

GRID = 8


def ease_out_cubic(t: float) -> float:
    return 1.0 - (1.0 - min(1.0, max(0.0, t))) ** 3


def lerp(start: float, end: float, progress: float) -> float:
    return start + (end - start) * progress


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
