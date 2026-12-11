"""Measure 20 real desktop orb resize transitions and report P95 frame spacing."""
from __future__ import annotations

import math
from pathlib import Path
import sys
import time
import tkinter as tk

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.hud_motion import HudAnimation
from app.hud_orb import _LayeredParticleOrb
from app.hud_orb_mode import OrbFrame, OrbTransition
from app.hud_orb_surface import ORB_PIXELS, OrbSurface
from app.hud_theme import HUD_THEMES
from app.hud_win32 import _enable_dpi_awareness
from app.hud_win32_guard import clamp_to_visible_workarea


def main() -> int:
    if sys.platform != "win32":
        print("Skipped: the layered orb benchmark requires Windows and a display.")
        return 0
    _enable_dpi_awareness()
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Skipped: no Tk display is available ({exc}).")
        return 0
    root.withdraw()
    overlay = None
    surface = None
    try:
        from ctypes import windll

        if not windll.user32.GetForegroundWindow():
            print("No foreground HWND is available. Measuring layered window calls in this desktop session.")
        root.update_idletasks()
        noop = lambda *_args: None
        overlay = _LayeredParticleOrb(root, 368, noop, noop, noop, noop, noop)
        surface = OrbSurface(overlay, noop, noop)
        intervals = []
        last_frame = None
        count = 0
        callback_errors = []

        def report_callback_exception(_kind, value, _traceback):
            callback_errors.append(value)
            root.quit()

        root.report_callback_exception = report_callback_exception
        x, y = clamp_to_visible_workarea(root.winfo_screenwidth() - 420, 40, 368, 368)
        full = OrbFrame(x, y, 368, 0.96)
        orb = OrbFrame(x + 128, y + 128, ORB_PIXELS, 0.0)

        def paint(frame):
            nonlocal last_frame
            now = time.perf_counter()
            if last_frame is not None:
                intervals.append((now - last_frame) * 1000)
            last_frame = now
            surface.present(frame.x, frame.y, frame.size, now % 100, HUD_THEMES["standard"], 1, .4, badge=True)

        def settled(_state):
            nonlocal count, last_frame
            count += 1
            last_frame = None
            if count == 20:
                root.quit()
            else:
                growing = count % 2
                root.after(0, mode.move, not growing, full if growing else orb)

        mode = OrbTransition(HudAnimation(root), paint, settled)
        mode.move(True, orb, origin=full)
        watchdog = root.after(20000, root.quit)
        root.mainloop()
        root.after_cancel(watchdog)
        if callback_errors:
            raise callback_errors[0]
        if count != 20:
            raise RuntimeError(f"Timed out after {count} resizes")
        ordered = sorted(intervals)
        p95 = ordered[math.ceil(len(ordered) * .95) - 1]
        print(f"{count} resizes, {len(ordered)} frame intervals, P95 {p95:.2f} ms")
        return 0
    finally:
        if surface is not None:
            surface.close()
        if overlay is not None:
            overlay.destroy()
        root.destroy()


if __name__ == "__main__":
    raise SystemExit(main())
