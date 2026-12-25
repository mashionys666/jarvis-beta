"""Measure the real Windows HUD with external integrations disabled.

Run from the repository root with python -m scripts.hud_orb_perf_bench.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
import tkinter as tk
from unittest.mock import patch

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("page_faults", wintypes.DWORD),
        ("peak_working_set", ctypes.c_size_t), ("working_set", ctypes.c_size_t),
        ("quota_peak_paged_pool", ctypes.c_size_t), ("quota_paged_pool", ctypes.c_size_t),
        ("quota_peak_nonpaged_pool", ctypes.c_size_t), ("quota_nonpaged_pool", ctypes.c_size_t),
        ("pagefile_usage", ctypes.c_size_t), ("peak_pagefile_usage", ctypes.c_size_t),
    ]


def rss_mib() -> float:
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    query = ctypes.windll.psapi.GetProcessMemoryInfo
    query.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD]
    query.restype = wintypes.BOOL
    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    if not query(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise OSError("GetProcessMemoryInfo failed")
    return counters.working_set / (1024 * 1024)


def pump_until(root, predicate, *, timeout=3.0):
    """Use Tk's normal scheduler, including transition and frame callbacks."""
    deadline = time.perf_counter() + timeout

    def poll():
        if predicate() or time.perf_counter() >= deadline:
            root.quit()
        else:
            root.after(8, poll)

    root.after(0, poll)
    root.mainloop()
    if not predicate():
        raise RuntimeError("Timed out waiting for HUD mode")


def p95(times):
    return round(sorted(times)[math.ceil(0.95 * len(times)) - 1] * 1000, 1)


def sample_interaction(hud, seconds):
    """Drive the normal HWND compositor without moving the system pointer."""
    from app import hud_win32_guard as guard

    mode = hud._orb_mode
    overlay = hud._orb_overlay
    pinned = mode.compact
    x, y, size = mode._surface._frame if pinned else (0, 0, overlay.size)
    center = (x + size // 2, y + size // 2)
    present = overlay.render_and_blit
    results = {}
    stamps = []
    render_times = []
    coasting = []

    def record(*args, **kwargs):
        started = time.perf_counter()
        present(*args, **kwargs)
        stamps.append(time.perf_counter())
        render_times.append(stamps[-1] - started)
        coasting.append(mode.coasting)
        if not pinned and name == "touch":
            overlay.set_pointer(point(), stamps[-1])

    def move():
        return center[0] + round(size * .17 * math.sin(time.perf_counter() * 4)), center[1]

    outside = (x - 1, y - 1)
    # Keep real shell observations, then exercise actual notification enum decoding.
    # QUNS_BUSY (2) must not act like exclusive fullscreen (3). Mocking the guard
    # itself used to hide this distinction and missed the visible 12 FPS regression.
    samples = (("live_idle", lambda: outside, None, False),
               ("live_thinking", lambda: outside, None, True),
               ("idle", lambda: outside, 2, False), ("touch", move, 2, False),
               ("parked", lambda: center, 2, False), ("thinking", lambda: outside, 2, True),
               ("fullscreen", lambda: outside, 3, False), ("recovered", lambda: outside, 5, False))
    with ExitStack() as stack:
        stack.enter_context(patch.object(mode.low_power, "enabled", True))
        stack.enter_context(patch.object(mode.low_power, "poll", lambda: None))
        stack.enter_context(patch.object(mode, "_poll_idle", lambda *_: None))
        stack.enter_context(patch.object(guard, "window_at", lambda pos: overlay._hwnd))
        stack.enter_context(patch.object(overlay, "render_and_blit", record))
        stack.callback(hud._set_busy, hud._busy)
        for name, point, shell_state, busy in samples:
            hud._set_busy(busy)
            if not pinned:
                overlay.set_pointer(None, 0)
                if name in ("touch", "parked"):
                    overlay.set_pointer(center, time.monotonic())
            with ExitStack() as state:
                state.enter_context(patch.object(guard, "cursor_position", point))
                if shell_state is not None:
                    def notification_state(output):
                        output._obj.value = shell_state
                        return 0
                    state.enter_context(patch.object(ctypes.windll.shell32, "SHQueryUserNotificationState",
                                                     notification_state))
                # Let any contact easing or power polling finish before measuring.
                hud.root.after(950, hud.root.quit)
                hud.root.mainloop()
                stamps.clear()
                render_times.clear()
                coasting.clear()
                wall, cpu = time.perf_counter(), time.process_time()
                hud.root.after(round(seconds * 1000), hud.root.quit)
                hud.root.mainloop()
                duration = time.perf_counter() - wall
                if len(stamps) < 2:
                    raise RuntimeError(f"Orb did not paint in {name}")
                intervals = [b-a for a, b in zip(stamps, stamps[1:])]
                observed = ctypes.c_int()
                ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(observed))
                results[name] = {
                    "fps": round((len(stamps)-1) / (stamps[-1]-stamps[0]), 2),
                    "p95_frame_ms": p95(intervals),
                    "p95_render_ms": p95(render_times),
                    "coasting_fraction": round(sum(coasting) / len(coasting), 3),
                    "notification_state": observed.value,
                    "jitter_ms": round(statistics.pstdev(intervals)*1000, 2),
                    "over_50ms": sum(dt > .050 for dt in intervals),
                    "cpu_one_core_pct": round(100 * (time.process_time()-cpu) / duration, 2),
                }
    return results


def measure(hud, cycles, idle_seconds, interaction_seconds=0):
    mode = hud._orb_mode
    mode.low_power.enabled = False
    pump_until(hud.root, lambda: hud._visible and hud._orb_overlay is not None and hud._orb_overlay._shown)
    overlay = hud._orb_overlay
    if interaction_seconds:
        hud.set_dormant(False)
        full = sample_interaction(hud, interaction_seconds)
    user = ctypes.windll.user32
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.IsWindowVisible.restype = wintypes.BOOL
    orb_hwnd = overlay._hwnd

    timings = {"enter": [], "exit": []}
    frame_times = []
    paint = mode._transition.paint

    def sample_frame(frame):
        frame_times.append(time.perf_counter())
        paint(frame)

    for _ in range(cycles):
        for label, state in (("enter", "orb"), ("exit", "full")):
            started = time.perf_counter()
            frame_times.append(None)
            with patch.object(mode._transition, "paint", sample_frame):
                mode.toggle()
                pump_until(hud.root, lambda: mode._transition.state == state)
            timings[label].append(time.perf_counter() - started)
            if not user.IsWindowVisible(orb_hwnd):
                raise RuntimeError(f"The layered HWND is hidden after {label}")

    mode.toggle()
    pump_until(hud.root, lambda: mode._transition.state == "orb")
    frames = 0
    render = overlay.render_and_blit

    def counted_render(*args, **kwargs):
        nonlocal frames
        frames += 1
        return render(*args, **kwargs)

    memory = []
    elapsed = time.perf_counter()
    cpu = time.process_time()

    def sample():
        memory.append(rss_mib())
        if time.perf_counter() - elapsed >= idle_seconds:
            hud.root.quit()
        else:
            hud.root.after(1000, sample)

    with patch.object(overlay, "render_and_blit", counted_render), patch.object(mode._surface, "hovered", lambda pos: False):
        hud.root.after(0, sample)
        hud.root.mainloop()
    cpu = time.process_time() - cpu
    elapsed = time.perf_counter() - elapsed
    if mode._transition.state != "orb" or not user.IsWindowVisible(orb_hwnd):
        raise RuntimeError("Floating orb became hidden during idle sampling")

    orb_size = overlay.size
    interaction = sample_interaction(hud, interaction_seconds) if interaction_seconds else {}
    position = mode.position
    hud_hwnd = hud._get_hwnd()
    for pinned in (True, False):
        if mode.pinned != pinned:
            mode.toggle()
            pump_until(hud.root, lambda: mode._transition.state == "full")
        mode.low_power.suspend()
        if user.IsWindowVisible(orb_hwnd) or user.IsWindowVisible(hud_hwnd) or overlay._buf is not None:
            raise RuntimeError("Suspended HUD still owns drawing buffers or visible windows")
        hud.toggle_visibility()
        target = "orb" if pinned else "full"
        pump_until(hud.root, lambda: mode._transition.state == target and user.IsWindowVisible(orb_hwnd))
        if pinned and mode.position != position:
            raise RuntimeError("Suspension changed the floating orb position")

    return {
        "cycles": cycles,
        "orb_size_px": orb_size,
        "p95_enter_ms": p95(timings["enter"]),
        "p95_exit_ms": p95(timings["exit"]),
        "p95_transition_frame_ms": p95([b - a for a, b in zip(frame_times, frame_times[1:]) if a and b]),
        "idle_seconds": round(elapsed, 2),
        "idle_fps": round(frames / elapsed, 2),
        "full_window": full if interaction_seconds else {},
        "interaction": interaction,
        "rss_median_mib": round(statistics.median(memory), 2),
        "rss_peak_mib": round(max(memory), 2),
        "cpu_one_core_pct": round(100 * cpu / elapsed, 2),
        "native_suspend_resume": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=20)
    parser.add_argument("--idle-seconds", type=float, default=30)
    parser.add_argument("--interaction-seconds", type=float, default=0, help="Seconds per simulated input state")
    args = parser.parse_args()
    if not math.isfinite(args.interaction_seconds) or args.interaction_seconds < 0 or 0 < args.interaction_seconds < 1:
        parser.error("interaction-seconds must be zero or at least one second")
    if args.cycles < 1 or not math.isfinite(args.idle_seconds) or args.idle_seconds <= 0:
        parser.error("cycles and idle-seconds must be positive")
    if sys.platform != "win32":
        print("Skipped: Windows desktop required")
        return 0
    with tempfile.TemporaryDirectory(prefix="hud-orb-perf-") as tmp, ExitStack() as setup:
        # Set paths before importing the app: this is a GUI benchmark, not a second
        # running instance with the owner's memory, integrations or hotkeys.
        env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
        if os.environ.get("JARVIS_INSTALLED") == "1":
            env["JARVIS_INSTALLED"] = "1"
        env.update(JARVIS_TEST_MODE="1", JARVIS_DATA_DIR=tmp, JARVIS_ENV_FILE=str(Path(tmp)/"settings"),
                   JARVIS_CONFIG_TOML=str(Path(tmp)/"config.toml"), JARVIS_WORKER_ROOT=str(Path(tmp)/"worker"))
        (Path(tmp) / "config.toml").write_text("", encoding="utf-8")
        setup.enter_context(patch.dict(os.environ, env, clear=True))
        from app import hud_orb_mode, jarvis_hud

        jarvis_hud._enable_dpi_awareness()
        try:
            probe = tk.Tk()
            probe.withdraw()
            probe.destroy()
        except tk.TclError as exc:
            print(f"Skipped: no accessible Windows display ({exc})")
            return 0

        setup.enter_context(patch.object(hud_orb_mode, "get_data_dir", return_value=Path(tmp)))
        setup.enter_context(patch.object(hud_orb_mode, "_pending_path", return_value=Path(tmp) / "pending.json"))
        setup.enter_context(patch.object(jarvis_hud.LocalWakeServer, "start", return_value=False))
        setup.enter_context(patch.object(jarvis_hud.JarvisHUD, "_start_peer_bridge"))
        setup.enter_context(patch.object(jarvis_hud, "should_start_mobile_gateway", return_value=False))
        setup.enter_context(patch.object(jarvis_hud, "maybe_trigger_background_radar_check"))
        setup.enter_context(patch.object(jarvis_hud._Win32TrayIcon, "start"))
        hud = jarvis_hud.JarvisHUD(jarvis_hud.HudSettings(hotkey="", snip_hotkey=None), start_hidden=True)
        try:
            hud.root.after(0, hud.show_window)
            print(json.dumps(measure(hud, args.cycles, args.idle_seconds, args.interaction_seconds), indent=2))
        finally:
            hud.quit_app()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
