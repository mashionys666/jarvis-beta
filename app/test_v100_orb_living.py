from __future__ import annotations

import math
from pathlib import Path
import tomllib
import unittest
from unittest.mock import Mock, patch

from app.hud_motion import ORB_ACTIVE_PERIOD, ORB_IDLE_PERIOD, OrbMotion, OrbRenderStyle
from app.hud_orb import NeuralSphereModel, _LayeredParticleOrb
from app.hud_orb_mode import HudOrbMode, OrbDrag, OrbFrame, OrbHover, UnreadBadge
from app.hud_orb_surface import ORB_MODE_SIZE, ORB_MODE_SIZES, OrbSurface, decorate_orb
from app.hud_theme import HUD_THEMES


class LivingOrbTests(unittest.TestCase):
    def test_activity_and_listening_interpolate_only_at_frame_boundaries(self):
        motion = OrbMotion(0.0, 0.0, 0.34, 0.0)
        idle = motion.step(0.05, busy=False, listening=False)
        self.assertAlmostEqual(idle, 0.7 * 0.05 / 0.042)
        self.assertAlmostEqual(motion.step(0.10, busy=True, listening=False), idle)
        motion.step(0.425, busy=True, listening=False)
        self.assertAlmostEqual(motion.activity, 0.5)
        motion.step(0.75, busy=True, listening=False)
        active = motion.step(0.80, busy=False, listening=False)
        self.assertAlmostEqual(active / idle, 2.2)
        motion.step(1.20, busy=False, listening=False)
        midway = motion.activity
        self.assertAlmostEqual(midway, 0.5)
        motion.step(1.20, busy=False, listening=True)
        self.assertAlmostEqual(motion.activity, midway)
        self.assertEqual(motion.voice, 0.0)
        motion.step(1.525, busy=False, listening=True)
        self.assertAlmostEqual(motion.voice, 0.5)
        motion.step(1.85, busy=False, listening=True)
        self.assertAlmostEqual(motion.activity, 1.0)
        motion.step(1.90, busy=False, listening=False)
        motion.step(2.70, busy=False, listening=False)
        self.assertAlmostEqual(motion.activity, 0.0)
        self.assertAlmostEqual(motion.voice, 0.0)

    def test_breathing_period_amplitude_and_unread_without_acceleration(self):
        for busy, period in ((False, ORB_IDLE_PERIOD), (True, ORB_ACTIVE_PERIOD)):
            with self.subTest(busy=busy):
                motion = OrbMotion(0.0, 0.0, 0.34, 0.0, busy=busy)
                for index in range(1, 101):
                    motion.step(period * index / 100, busy=busy, listening=False)
                    if index == 25:
                        self.assertAlmostEqual(motion.style(1.0).breath, 1.04)
                    if index == 75:
                        self.assertAlmostEqual(motion.style(1.0).breath, 0.96)
                self.assertAlmostEqual(motion.phase, math.tau)
        new_message, idle = (OrbMotion(0.0, 0.0, 0.34, 0.0) for _ in range(2))
        for i in range(1, 21):
            now = i / 24
            self.assertEqual(
                new_message.step(now, busy=False, listening=False, unread=True),
                idle.step(now, busy=False, listening=False),
            )
            if i == 1:
                self.assertEqual(new_message.style(1.0).unread_tint, 0.0)
        self.assertEqual(new_message.style(1.0).unread_tint, 1.0)
        self.assertEqual(new_message.phase, idle.phase)
        bright = OrbRenderStyle(1.0, 0, math.pi / 2, False)
        dim = OrbRenderStyle(1.0, 0, 3 * math.pi / 2, False)
        self.assertAlmostEqual(bright.core_brightness, 1.15)
        self.assertAlmostEqual(dim.core_brightness, 0.85)

    def test_full_native_topology_is_used_for_compact_steps(self):
        model = NeuralSphereModel(layered=True)
        self.assertEqual((len(model._net_xyz), len(model._core_theta), len(model._dust_theta)), (120, 90, 270))
        self.assertEqual(len(model._sparks), 10)
        self.assertGreater(len(model._edge_a), 200)
        core, dust = model._core_theta.copy(), model._dust_theta.copy()
        model.step_all(1.0, 1.0, 1.0)
        self.assertTrue((core != model._core_theta).all())
        self.assertTrue((dust != model._dust_theta).all())

        mode = object.__new__(HudOrbMode)
        mode.hud = Mock()
        mode.hud._busy = mode.hud.voice.listening = False
        mode.hud._orb_size = 368
        mode.hud._orb_tightness = 1.0
        mode.size, mode._dpi = "m", 96
        mode._transition = Mock(state="orb")
        mode._motion = OrbMotion(0.0, 0.0, 0.34, 0.0)
        mode._hover = OrbHover()
        mode._badge = UnreadBadge()
        mode._display_unread = 0
        mode._surface = Mock()
        mode._surface.overlay.model = model
        with patch("app.hud_orb_mode.hud_winter.in_season", return_value=False):
            mode._paint(OrbFrame(100, 100, ORB_MODE_SIZE, 0.0))
        args = mode._surface.present.call_args.args
        self.assertEqual(args[:3], (100, 100, ORB_MODE_SIZE))
        self.assertEqual(args[4].amount, 1.0)
        self.assertIsNone(args[5])
        self.assertTrue(callable(_LayeredParticleOrb.render_and_blit))

    def test_pointer_expands_only_on_sphere_click_without_drag(self):
        mode = object.__new__(HudOrbMode)
        mode.hud = Mock()
        mode._transition = Mock(state="orb", frame=OrbFrame(10, 20, 260, 0.0))
        mode._drag = OrbDrag()
        mode._dpi = 96
        mode.position = (10, 20)
        mode._reposition, mode._save = Mock(), Mock()
        mode._surface = object.__new__(OrbSurface)
        mode._surface._frame = (10, 20, 260)
        mode._surface._badge_scale = 0
        center, badge = (140, 150), (208, 82)
        with patch("app.hud_orb_mode.win32.drag_threshold", return_value=(4, 4)):
            mode._pointer("press", badge)
            mode._pointer("release", badge)
            mode.hud._post_ui.assert_not_called()
            mode._pointer("press", center)
            mode._pointer("move", (160, 150))
            mode._pointer("release", (160, 150))
            mode.hud._post_ui.assert_not_called()
            mode._reposition.assert_called_with((30, 20))
            mode._save.assert_called_once()
            mode._pointer("press", center)
            mode._pointer("release", center)
            mode.hud._post_ui.assert_called_once_with(mode.expand_from_menu)
            mode.hud._post_ui.reset_mock()
            mode._surface._badge_scale = 1
            mode._pointer("press", badge)
            mode._pointer("release", badge)
            mode.hud._post_ui.assert_called_once_with(mode.expand_from_menu)

    def test_hover_delays_fades_and_empty_raster_has_no_badge(self):
        import numpy as np

        hover = OrbHover()
        self.assertEqual(hover.step(0.0, True), 0.0)
        self.assertEqual(hover.step(0.6, True), 0.0)
        self.assertGreater(hover.step(0.69, True), 0.0)
        self.assertAlmostEqual(hover.step(0.8, True), 1.0)
        self.assertLess(hover.step(0.85, False), 1.0)
        self.assertEqual(hover.step(1.03, False), 0.0)
        pixels = np.zeros((260, 260, 4), dtype=np.uint8)
        theme = HUD_THEMES["standard"]
        decorate_orb(pixels, theme, 96)
        self.assertFalse(pixels.any())
        decorate_orb(pixels, theme, 96, hint=1)
        self.assertLessEqual(pixels[..., 3].max(), 140)
        self.assertFalse(pixels[:190].any())

    def test_unread_red_raster_and_pop(self):
        import numpy as np

        theme = HUD_THEMES["standard"]
        blank = np.zeros((260, 260, 4), dtype=np.uint8)
        pixels, popping = blank.copy(), blank.copy()
        decorate_orb(pixels, theme, 96, unread=100)
        decorate_orb(popping, theme, 96, unread=100, pulse=0.35)
        y, x = np.nonzero(pixels[..., 3])
        self.assertEqual(max(x.max() - x.min(), y.max() - y.min()) + 1, 27)
        self.assertTrue(np.any(np.all(pixels == (0x38, 0x44, 0xF0, 255), axis=2)))
        self.assertGreater(np.count_nonzero(popping[..., 3]), np.count_nonzero(pixels[..., 3]))
        self.assertTrue(np.all(popping[..., :3] <= popping[..., 3:4]))

        now = [0.0]
        badge = UnreadBadge(clock=lambda: now[0])
        self.assertTrue(badge.notify("silent", watching=False, animate=False))
        self.assertEqual((badge.count, badge.pulse), (1, 0))
        self.assertTrue(badge.notify("visible", watching=False))
        now[0] = 0.09
        self.assertAlmostEqual(badge.pulse, 0.5)
        now[0] = 0.18
        self.assertEqual((badge.count, badge.pulse), (2, 0))

    def test_new_menu_keys_exist_in_both_locales(self):
        root = Path(__file__).resolve().parents[1]
        from app.hud_win32 import _Win32TrayIcon, build_tray_menu_items

        for lang in ("zh-CN", "en"):
            with self.subTest(lang=lang):
                text = tomllib.loads((root / "locales" / lang / "ui.toml").read_text(encoding="utf-8"))["hud"]
                menu = dict(build_tray_menu_items(lang, orb=True, low_power=True))
                keys = {1010: "low_power_auto", 1011: "low_power_suspend", 1012: "orb_expand",
                        1013: "orb_size", 1017: "orb_unpin", 1018: "alerts_enabled",
                         1019: "idle_collapse_enabled"}
                for command, key in keys.items():
                    self.assertEqual(menu[command], text[key])
                self.assertEqual(list(dict(_Win32TrayIcon._size_items(lang)).values()),
                                 [text["orb_size_" + key] for key in ORB_MODE_SIZES])
                for reason in ("manual", "cpu", "game"):
                    self.assertTrue(text["low_power_suspended_" + reason])


if __name__ == "__main__":
    unittest.main()
