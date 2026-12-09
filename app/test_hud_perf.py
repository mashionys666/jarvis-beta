"""Performance & regression tests for Jarvis HUD layered particle orb and Win32 taskbar helpers."""
from __future__ import annotations

import gc
import py_compile
import sys
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import jarvis_hud  # noqa: E402
from app.config import HudSettings  # noqa: E402


class TestHudPerfAndOrb(unittest.TestCase):
    def tearDown(self) -> None:
        gc.collect()

    def test_hud_compiles_cleanly(self) -> None:
        py_compile.compile(str(ROOT / "app" / "jarvis_hud.py"), doraise=True)

    def test_layered_orb_half_res_no_geometry_flicker_and_fast_frame(self) -> None:
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
            return
        root.withdraw()
        orb = None
        try:
            orb = jarvis_hud._LayeredParticleOrb(
                parent_root=root,
                size=360,
                on_drag_start=lambda _e: None,
                on_drag_move=lambda _e: None,
                on_drag_end=lambda: None,
                on_double_click=lambda: None,
                on_right_click=lambda: None,
                on_escape=lambda: None,
            )
            self.assertEqual(orb._rsize, 360)
            orb.show(120, 120)

            # set_position with unchanged coords must be a zero-cost no-op and never call geometry()
            with (
                mock.patch.object(orb._top, "geometry") as geom_mock,
                mock.patch.object(jarvis_hud._USER32, "SetWindowPos") as swp_mock,
            ):
                orb.set_position(120, 120)
                geom_mock.assert_not_called()
                swp_mock.assert_not_called()

                orb.set_position(145, 160)
                geom_mock.assert_not_called()
                swp_mock.assert_called_once()

            # Benchmark 10 frames of half-res render_and_blit
            t0 = time.perf_counter()
            for i in range(10):
                orb.step_particles(active=False)
                orb.render_and_blit(
                    angle_y=0.1 * i,
                    angle_x=0.35,
                    pulse_phase=0.2 * i,
                    busy=False,
                    voice_blend=0.0,
                    tightness=1.0,
                )
            avg_ms = (time.perf_counter() - t0) * 1000.0 / 10.0
            self.assertLess(avg_ms, 25.0, f"Half-res orb frame too slow: {avg_ms:.2f} ms")

            # Verify hide -> re-show -> render cycle never crashes
            orb.hide_and_release()
            orb.show(120, 120)
            orb.render_and_blit(angle_y=0.5, angle_x=0.35, pulse_phase=1.0, busy=False, voice_blend=0.0, tightness=1.0)
        finally:
            if orb is not None:
                orb.destroy()
            try:
                root.destroy()
            except Exception:
                pass

    def test_tray_icon_and_taskbar_window_lifecycle(self) -> None:
        tray = jarvis_hud._Win32TrayIcon(ico_path=ROOT / "app" / "jarvis.ico")
        tray.start()
        time.sleep(0.15)
        tray.stop()

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
            return
        root.overrideredirect(True)
        root.withdraw()
        try:
            tb = tk.Toplevel(root)
            tb.withdraw()
            tb.title("Jarvis")
            tb.geometry("1x1+-32000+-32000")
            tb.update_idletasks()
            tb_hwnd = jarvis_hud._USER32.GetAncestor(tb.winfo_id(), 2) or tb.winfo_id()
            jarvis_hud._setup_taskbar_window(int(tb_hwnd))
            tb.deiconify()
            tb.update()
            tb.iconify()
            tb.update()
            self.assertEqual(tb.state(), "iconic")
            tb.deiconify()
            tb.update()
            tb.destroy()
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_overflowing_bubbles_hide_show_no_relayout_storm(self) -> None:
        settings = HudSettings(mode="auto", hotkey="", idle_timeout_sec=1800)
        calls_after_restore: list[float] = []
        recording = {"on": False}

        with (
            mock.patch.object(jarvis_hud, "SessionOrchestrator"),
            mock.patch.object(jarvis_hud, "MobileGatewayServer"),
            mock.patch.object(jarvis_hud, "LocalWakeServer"),
            mock.patch.object(jarvis_hud, "_Win32TrayIcon"),
            mock.patch.object(jarvis_hud.JarvisHUD, "_silent_cloud_pull"),
            mock.patch.object(jarvis_hud.JarvisHUD, "_local_reminder_ticker"),
        ):
            try:
                hud = jarvis_hud.JarvisHUD(settings=settings, start_hidden=False)
            except tk.TclError as exc:
                self.skipTest(f"Tk display unavailable: {exc}")
                return

            orig_render = hud._render_bubbles_impl

            def spy_render(*args, **kwargs):
                if recording["on"]:
                    calls_after_restore.append(time.perf_counter())
                return orig_render(*args, **kwargs)

            hud._render_bubbles_impl = spy_render

            def populate() -> None:
                for i in range(10):
                    role = "user" if i % 2 == 0 else "jarvis"
                    hud._add_bubble(
                        role,
                        f"第 {i + 1} 轮较长对话内容，包含多行文字与详细信息用来撑满右侧气泡滚动区域。\n" * 4,
                        "15:30 · 测试",
                    )

            def do_restore() -> None:
                recording["on"] = True
                hud.show_window()

            hud.root.after(120, populate)
            hud.root.after(350, hud.hide_window)
            hud.root.after(550, do_restore)
            hud.root.after(1650, hud.quit_app)
            hud.run()

        self.assertLessEqual(
            len(calls_after_restore),
            3,
            f"Infinite bubble relayout storm after restore: {len(calls_after_restore)} calls",
        )


if __name__ == "__main__":
    unittest.main()
