from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import hud_win32_guard as win32
from app.hud_motion import HudAnimation
from app.hud_orb_mode import HudOrbMode, OrbDrag, OrbFrame, OrbTransition, TopmostRefresh, UnreadBadge
from app.hud_orb_surface import ORB_MODE_SIZE, expand_hit


class ManualScheduler:
    def __init__(self):
        self.now = 0.0
        self.jobs = {}
        self.next_id = 0

    def after(self, delay, call):
        self.next_id += 1
        self.jobs[self.next_id] = call
        return self.next_id

    def after_cancel(self, job):
        self.jobs.pop(job, None)

    def advance(self, seconds):
        self.now += seconds
        for job in tuple(self.jobs):
            call = self.jobs.pop(job, None)
            if call is not None:
                call()


class OrbModeTests(unittest.TestCase):
    def test_reversal_continues_from_current_frame_and_ignores_stale_hide(self):
        scheduler = ManualScheduler()
        painted, settled = [], []
        motion = HudAnimation(scheduler, clock=lambda: scheduler.now)
        mode = OrbTransition(motion, painted.append, settled.append)
        full = OrbFrame(10, 20, 368, 0.96)
        orb = OrbFrame(300, 200, ORB_MODE_SIZE, 0.0)
        mode.move(True, orb, origin=full)
        stale_hide = next(iter(scheduler.jobs.values()))
        scheduler.advance(0.09)
        partial = mode.frame
        self.assertEqual(mode.state, "shrinking")
        self.assertLess(partial.alpha, full.alpha)
        mode.move(False, full)
        self.assertEqual(mode.frame, partial)
        self.assertEqual(mode.state, "growing")
        stale_hide()
        self.assertEqual(mode.frame, partial)
        scheduler.advance(0.23)
        self.assertEqual((mode.state, mode.frame, settled), ("full", full, ["full"]))
        mode.move(True, orb)
        scheduler.advance(0.23)
        mode.move(False, full)
        scheduler.advance(0.02)
        mode.move(True, orb)
        scheduler.advance(0.23)
        self.assertEqual((mode.state, mode.frame), ("orb", orb))
        self.assertEqual(settled, ["full", "orb", "orb"])
        self.assertFalse(scheduler.jobs)

    def test_drag_threshold_click_and_dpi_hitbox(self):
        drag = OrbDrag()
        drag.press((100, 50), (-200, 30), (8, 5), on_orb=True)
        self.assertIsNone(drag.move((108, 55)))
        self.assertEqual(drag.release((108, 52), on_orb=True), (None, True))
        drag.press((100, 50), (-200, 30), (8, 5), on_orb=True)
        self.assertEqual(drag.move((110, 51)), (-190, 31))
        self.assertEqual(drag.release((100, 50), on_orb=True), ((-200, 30), False))
        drag.press((100, 50), (-200, 30), (8, 5), on_orb=False)
        self.assertEqual(drag.release((100, 50), on_orb=True), (None, False))
        for dpi in (96, 144, 192):
            size = round(ORB_MODE_SIZE * dpi / 96)
            corner = round(0.76 * size)
            self.assertFalse(expand_hit(corner, corner, size))
            self.assertTrue(expand_hit(size // 2, size // 2, size))
        user = Mock()
        user.GetDpiForSystem.return_value = 96
        user.GetSystemMetrics.side_effect = {68: 4, 69: 6}.__getitem__
        with patch.object(win32, "_user32", return_value=user):
            self.assertEqual(win32.drag_threshold(144), (6, 9))

    def test_unread_dedup_does_not_extend_pulse_and_requires_view(self):
        scheduler = ManualScheduler()
        badge = UnreadBadge(clock=lambda: scheduler.now)
        self.assertTrue(badge.notify("desktop:42", watching=False))
        self.assertTrue(badge.notify("peer:ab", watching=False))
        scheduler.now = 0.09
        pulse = badge.pulse
        self.assertFalse(badge.notify("peer:ab", watching=False))
        self.assertEqual(badge.pulse, pulse)
        self.assertEqual(badge.count, 2)
        badge.mark_read(watching=False)
        self.assertEqual(badge.count, 2)
        scheduler.now = 0.18
        self.assertEqual(badge.pulse, 0)
        badge.mark_read(watching=True)
        self.assertEqual(badge.count, 0)
        self.assertFalse(badge.notify("desktop:42", watching=False))
        self.assertFalse(badge.notify("desktop:43", watching=True))
        self.assertEqual(badge.count, 0)

    def test_workarea_clamp_negative_monitor_and_disconnected_display(self):
        primary = (0, 0, 1920, 1040)
        secondary = (-1440, -130, 0, 760)

        def select(x, y, w, h):
            self.assertEqual((w, h), (112, 112))
            return secondary if x < 0 else primary

        with patch.object(win32, "_workarea_for_rect", side_effect=select):
            self.assertEqual(win32.clamp_to_visible_workarea(-300, 20, 112, 112), (-300, 20))
            self.assertEqual(win32.clamp_to_visible_workarea(-2000, -800, 112, 112), (-1440, -130))
            self.assertEqual(win32.clamp_to_visible_workarea(4300, 1100, 112, 112), (1808, 928))
        with patch.object(win32, "_workarea_for_rect", return_value=primary):
            self.assertEqual(win32.clamp_to_visible_workarea(-300, 20, 112, 112), (0, 20))
        self.assertEqual(win32.clamp_to_rect(-1, 9, 200, 160, (2, 3, 50, 30)), (2, 3))

    def test_topmost_flags_and_fullscreen_pause_resume(self):
        user = Mock()
        user.GetWindowLongW.return_value = 0x80000
        with patch.object(win32, "_user32", return_value=user):
            self.assertTrue(win32.apply_topmost_noactivate(25))
            self.assertEqual(win32.WS_EX_NOACTIVATE, 0x08000000)
            self.assertEqual(win32.SWP_NOACTIVATE, 0x0010)
            user.SetWindowLongW.assert_called_once_with(25, -20, 0x08080000)
            user.SetWindowPos.assert_called_once_with(25, -1, 0, 0, 0, 0, 0x0013)
        scheduler = ManualScheduler()
        refresh = TopmostRefresh(clock=lambda: scheduler.now)
        with patch.object(win32, "fullscreen_busy", side_effect=[True, True, False]), \
             patch.object(win32, "apply_topmost_noactivate", return_value=True) as apply:
            self.assertFalse(refresh.tick(25, urgent=True))
            self.assertFalse(refresh.tick(25, urgent=True))
            apply.assert_not_called()
            scheduler.now = 1
            self.assertTrue(refresh.tick(25))
            apply.assert_called_once_with(25)

    def test_orb_settings_round_trip_without_gui(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.hud_orb_mode.get_data_dir", return_value=Path(directory),
        ):
            hud = Mock()
            mode = HudOrbMode(hud)
            self.assertFalse(mode.pinned)
            self.assertTrue(mode.status_voice.enabled)
            self.assertTrue(mode.idle_collapse.enabled)
            mode.pinned, mode.position, mode.dnd = True, (-210, 42), True
            mode.size, mode.low_power.enabled = "l", False
            mode.status_voice.enabled = False
            mode._save()
            restored = HudOrbMode(hud)
            self.assertEqual(restored.position, (-210, 42))
            self.assertEqual(restored.size, "l")
            self.assertFalse(restored.low_power.enabled)
            self.assertTrue(restored.pinned and restored.dnd)
            self.assertFalse(restored.status_voice.enabled)

    def test_background_delivery_polled_once_and_only_acknowledged_when_seen(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.hud_orb_mode.get_data_dir", return_value=Path(directory),
        ):
            path = Path(directory) / "notifications.json"
            path.write_text(json.dumps([
                "Legacy reminder",
                {"id": "background:1", "text": "Report\n\nBody", "raw_markdown": "# Report\n\nBody"},
            ]), encoding="utf-8")
            hud = Mock()
            hud._busy = False
            hud._visible = False
            mode = HudOrbMode(hud)
            hud._peer_tooltip.return_value = "Ready"
            hud._ui_lang = "en"
            mode.status_voice = Mock()
            with patch("app.hud_orb_mode._pending_path", return_value=path), \
                 patch.object(win32, "foreground_is", return_value=True), \
                 patch.object(win32, "fullscreen_busy", return_value=False):
                mode._poll_background(100)
                mode._poll_background(101)
                mode.status_voice.task_finished.assert_not_called()
                hud._tray.notify.assert_called_once()
                self.assertIn("Report", hud._tray.notify.call_args.args[1])
                self.assertEqual(mode._badge.count, 1)
                hud._show_bg_notifications.assert_not_called()
                hud._visible = True
                hud._minimizing = False
                hud.chat_canvas.yview.return_value = (0.2, 1.0)
                hud.chat_canvas.winfo_viewable.return_value = True
                mode.tick()
                hud._show_bg_notifications.assert_called_once()
                self.assertEqual(mode._badge.count, 0)

    def test_no_hardcoded_vocatives_in_new_modules(self):
        terms = re.compile(r"\b(?:sir|boss|jarvis)\b|贾维斯|星期五", re.IGNORECASE)
        for name in ("hud_orb_mode.py", "hud_orb_surface.py", "hud_status_voice.py", "hud_win32_guard.py", "hud_motion.py", "hud_layout.py", "hud_low_power.py"):
            source = Path(__file__).with_name(name).read_text(encoding="utf-8")
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertIsNone(terms.search(node.value), f"{name}:{node.lineno}")
