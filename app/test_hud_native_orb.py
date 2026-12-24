"""Windows regression for tray startup, compact interaction and UI pump recovery."""
import ctypes
import sys
import threading
import unittest
from unittest.mock import patch


@unittest.skipUnless(sys.platform == "win32", "Windows desktop")
class NativeOrbTests(unittest.TestCase):
    def test_pin_hold_double_tap_to_tray_then_restore(self):
        from app.test_product_ux_v03 import Win32HudTests
        fixture = Win32HudTests()
        self.addCleanup(fixture.doCleanups)
        h = fixture._make_hud(taskbar=True)
        mode = h._orb_mode
        self.enterContext(patch.object(mode, "_save"))
        h.show_window()
        h.root.update()
        self.assertFalse(hasattr(h, "btn_hide"))
        mode._controls["orb_pin"][0].invoke()
        fixture._pump_until(h, lambda: mode._transition.state == "orb")
        x, y, size = mode._surface._frame
        point = x + size // 2, y + size // 2
        with patch("app.hud_orb_mode.win32.left_button_down", return_value=True), \
             patch("app.hud_orb_mode.win32.cursor_position", return_value=point):
            mode._pointer("press", point)
            fixture._pump_until(h, lambda: mode._play.held)
            mode._pointer("release", point)
            self.assertFalse(mode._play.open_due(float("inf")))
            self.assertEqual(mode._transition.state, "orb")
        for _ in range(2):
            mode._pointer("press", point)
            mode._pointer("release", point)
            mode._pointer("cancel", None)  # WM_CAPTURECHANGED after releasing the mouse
        fixture._pump_until(h, lambda: not mode.compact)
        self.assertFalse(h._visible or mode.pinned or mode.suspended or mode._surface.visible)
        self.assertIsNone(mode._orb_job)
        h.toggle_visibility()
        fixture._pump_until(h, lambda: h._visible)

    def test_tray_worker_cannot_change_the_live_pointer_abi(self):
        from app import hud_win32 as native, hud_win32_guard as guard

        guard.cursor_position()  # Window layout initializes the guard before the tray.
        ready = threading.Event()
        tray = native._Win32TrayIcon(ico_path=None)
        # Exercise the real window class, message loop and function bindings without
        # publishing a notification icon or talking to the user's Explorer.
        with patch.object(tray, "_notify", return_value=True), patch.object(
            tray, "_check_registration", side_effect=lambda **kw: ready.set()
        ):
            try:
                tray.start()
                self.assertTrue(ready.wait(4))
                self.assertTrue(tray._hwnd)
                self.assertTrue(tray._thread.is_alive())
                guard.cursor_position()  # No cursor on non-interactive desktops is OK.
                self.assertIs(native._POINT, ctypes.wintypes.POINT)
            finally:
                tray.stop()
        self.assertFalse(tray._thread.is_alive())

    def test_transient_pointer_and_poll_failure_do_not_strand_window_or_replies(self):
        from app.test_product_ux_v03 import Win32HudTests

        fixture = Win32HudTests()
        self.addCleanup(fixture.doCleanups)
        h = fixture._make_hud(taskbar=True)
        mode = h._orb_mode
        self.enterContext(patch.object(mode, "_save"))
        h.show_window()
        h.root.update()

        def pump(ms):
            h.root.after(ms, h.root.quit)
            h.root.mainloop()

        with patch("app.hud_orb_mode._LOG"), patch("app.jarvis_hud.tray_logger"):
            with patch.object(mode, "tick", side_effect=OSError("display changed")) as poll:
                pump(290)
                self.assertGreaterEqual(poll.call_count, 2)
            replies = []
            h._post_ui(replies.append, "delivered")
            with patch("app.hud_orb_mode.win32.cursor_position", side_effect=ctypes.ArgumentError("pointer")):
                mode._controls["orb_pin"][0].invoke()
                pump(640)
                self.assertEqual(mode._transition.state, "orb")
                self.assertTrue(mode._surface.visible)
                self.assertTrue(mode._orb_job)
                job = mode._orb_job
            pump(240)
            self.assertNotEqual(mode._orb_job, job)
            self.assertEqual(replies, ["delivered"])
            x, y, size = mode._surface._frame
            center = x + size // 2, y + size // 2
            mode._pointer("press", center)
            mode._pointer("release", center)
            pump(650)
            self.assertEqual(mode._transition.state, "full")
            self.assertTrue(h._visible)
            self.assertIsNone(mode._orb_job)
