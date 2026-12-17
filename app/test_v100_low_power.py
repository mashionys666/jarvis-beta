from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.hud_low_power import LowPowerGuard, LowPowerSensitivity
from app.hud_orb_mode import HudOrbMode
from app.hud_win32 import _Win32TrayIcon


class LowPowerTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.idle = self.total = 0
        self.game = Mock(return_value=False)
        self.suspend, self.wake = Mock(), Mock()
        self.guard = LowPowerGuard(
            self.suspend, self.wake, clock=lambda: self.now,
            system_times=lambda: (self.idle, self.total), game=self.game,
        )

    def sample(self, now, cpu):
        elapsed = now - self.now
        self.now = now
        self.total += elapsed * 100
        self.idle += elapsed * (100 - cpu)
        self.guard.poll()

    def test_cpu_requires_twenty_continuous_seconds_and_never_auto_wakes(self):
        for now, cpu in ((0, 0), (5, 70), (10, 71), (15, 69), (20, 70), (25, 75), (30, 90)):
            self.sample(now, cpu)
            self.assertFalse(self.guard.suspended)
        self.sample(35, 70)
        self.assertEqual(self.guard.reason, "cpu")
        self.suspend.assert_called_once()
        self.sample(100, 0)
        self.assertTrue(self.guard.suspended)
        self.wake.assert_not_called()
        self.assertTrue(self.guard.wake())

    def test_wake_has_cpu_grace_but_not_game_grace_and_game_debounces(self):
        self.guard.suspend()
        self.assertTrue(self.guard.wake())
        self.wake.assert_called_once()
        for now in range(0, 601, 5):
            self.sample(now, 95)
            self.assertFalse(self.guard.suspended)
        self.sample(605, 95)
        self.sample(610, 95)
        self.sample(615, 95)
        self.assertFalse(self.guard.suspended)
        self.sample(620, 95)
        self.assertEqual(self.guard.reason, "cpu")
        self.guard.wake()
        self.game.return_value = True
        self.sample(625, 0)
        self.assertFalse(self.guard.suspended)
        self.game.return_value = False
        self.sample(630, 0)
        self.game.return_value = True
        self.sample(635, 0)
        self.assertFalse(self.guard.suspended)
        self.sample(640, 0)
        self.assertEqual(self.guard.reason, "game")

    def test_missed_samples_reset_streak_and_switch_does_not_reverse_manual_suspend(self):
        self.game.return_value = True
        self.sample(0, 75)
        self.sample(60, 75)
        self.assertFalse(self.guard.suspended)
        self.guard.toggle()
        self.sample(65, 100)
        self.assertFalse(self.guard.suspended)
        self.assertTrue(self.guard.suspend())
        self.guard.toggle()
        self.sample(70, 0)
        self.assertEqual(self.guard.reason, "manual")
        self.assertFalse(self.guard.suspend())
        self.assertTrue(self.guard.wake())

    def test_instance_sensitivity_rejects_invalid_values(self):
        loaded = LowPowerSensitivity.from_state({"cpu_threshold": 82, "cpu_sustain_seconds": 30,
                                                 "poll_seconds": True, "game_sustain_seconds": -5})
        self.assertEqual((loaded.cpu_threshold, loaded.cpu_sustain_seconds), (82, 30))
        self.assertEqual((loaded.poll_seconds, loaded.game_sustain_seconds), (5, 5))

    def test_hud_suspension_keeps_services_and_queues_unread_for_explicit_wake(self):
        # Game suspension can outlast the foreground game's fullscreen window.
        for fullscreen in (True, False):
            with self.subTest(fullscreen=fullscreen), patch(
                "app.hud_orb_mode.win32.fullscreen_busy", return_value=fullscreen
            ):
                self._check_explicit_wake(fullscreen)

    def _check_explicit_wake(self, fullscreen):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            hud = Mock(_ui_lang="en", _visible=True, _minimizing=False)
            hud._peer_tooltip.return_value = "Ready"
            with patch("app.hud_orb_mode.get_data_dir", return_value=data):
                mode = HudOrbMode(hud)
            mode.pinned, mode.position = True, (-80, 100)
            mode._transition.state = "orb"
            mode._surface = Mock()
            beacon = data / "pending.json"
            beacon.write_text(json.dumps(["Reminder"]), encoding="utf-8")
            with patch("app.hud_orb_mode._pending_path", return_value=beacon):
                self.assertTrue(mode.low_power.suspend("game"))
                mode.note_mobile_message()
                mode.note_message("peer:1", watching=True)
                mode.tick()
            self.assertEqual((mode._badge.count, mode._badge.pulse), (3, 0))
            mode._surface.hide.assert_called_once()
            hud.hide_window.assert_called_once()
            hud._set_taskbar_minimized.assert_called_once_with(True, hide=True)
            hud.mobile_gateway.stop.assert_not_called()
            hud.orchestrator.shutdown.assert_not_called()
            hud._stop_peer_bridge.assert_not_called()
            hud._show_bg_notifications.assert_not_called()
            hud.show_window.assert_not_called()
            with patch.object(mode, "start", return_value=True) as restore:
                mode.wake_or(hud.activate_window)
            restore.assert_called_once()
            hud.activate_window.assert_not_called()
            expected_tooltip = None if fullscreen else "Ready · 3 unread alerts"
            hud._tray.set_suspended_tooltip.assert_called_with(expected_tooltip)
            self.assertEqual(mode.position, (-80, 100))
            self.assertEqual(mode._badge.count, 3)

    def test_tray_checked_and_tooltip_keeps_suspend_status_across_profile_updates(self):
        tray = _Win32TrayIcon(ico_path=None, tooltip="Ready", on_low_power=Mock(), on_suspend=Mock())
        tray.set_menu_state(dnd=False, low_power=True, orb_size="m", alerts=True, idle_collapse=True)
        self.assertTrue(tray._checked(1010))
        self.assertTrue(tray._checked(1015))
        self.assertFalse(tray._checked(1016))
        tray.set_suspended_tooltip("Suspended")
        tray.set_tooltip("New identity")
        self.assertEqual(tray._tooltip, "Suspended")
        tray.set_suspended_tooltip(None)
        self.assertEqual(tray._tooltip, "New identity")


if __name__ == "__main__":
    unittest.main()
