from __future__ import annotations

import math
from pathlib import Path
import sys
import tomllib
import unittest
from unittest.mock import Mock, patch

from app.hud_motion import ORB_ACTIVE_PERIOD, ORB_IDLE_PERIOD, OrbCadence, OrbMotion, OrbRenderStyle
from app.hud_orb import MAX_LAYERED_PARTICLES, NeuralSphereModel, _LayeredParticleOrb, _subpixel_kernel
from app.hud_orbits import OrbitDust
from app.hud_orb_play import HOLD_SECONDS, OrbPlay, silhouettes
from app.hud_orb_mode import HudOrbMode, OrbDrag, OrbFrame, OrbHover, UnreadBadge
from app.hud_orb_surface import ORB_MODE_SIZE, ORB_MODE_SIZES, OrbSurface, decorate_orb
from app.hud_theme import HUD_THEMES


class LivingOrbTests(unittest.TestCase):
    def test_hold_cycles_shapes_and_returns_without_opening(self):
        play = OrbPlay()
        for i in range(len(silhouettes()) + 1):
            start = i * 5
            play.press((20, 20), start)
            self.assertGreater(play.sample(start + .40).charge, .5)
            self.assertFalse(play.release((20, 20), start + HOLD_SECONDS + .02, tap=True))
            cue = play.sample(start + 1.5)
            self.assertEqual((cue.form, cue.blend), (i % len(silhouettes()), 1.))
            self.assertEqual(play.sample(start + 4).blend, 0.)
            self.assertFalse(play.open_due(start + 4))

    def test_double_tap_never_opens_and_drag_does_not_count_as_a_tap(self):
        play = OrbPlay()
        point = (120, 130)
        play.press(point, 0.)
        self.assertFalse(play.release(point, .06, tap=True))
        self.assertFalse(play.open_due(.1))
        play.press(point, .2)
        self.assertTrue(play.release(point, .24, tap=True))
        self.assertFalse(play.open_due(1.))
        play.press(point, 2.)
        play.cancel_press()
        play.release((190, 130), 2.85, tap=False, drag_dx=70)
        self.assertGreater(play.sample(2.95).swing, 0.)
        self.assertFalse(play.open_due(3.5))
        self.assertEqual(play.sample(5.).swing, 0.)
        play.press(point, 6.)
        play.release(point, 6.03, tap=True)
        play.reset()
        self.assertFalse(play.open_due(7.))

    def test_extended_dust_moves_continuously_and_does_not_steal_clicks(self):
        import numpy as np
        from app.hud_orb_surface import expand_hit

        dust = OrbitDust()
        self.assertTrue(np.any(dust.rate > 0) and np.any(dust.rate < 0))
        x, y, strength = dust.project(.6, .0, .0, .0)
        # The outer wings are visible, but the area outside the original sphere
        # must still let clicks through to another app.
        wide = np.flatnonzero((np.hypot(x, y) > .41) & (strength > .1))
        self.assertGreater(wide.size, dust.count // 4)
        self.assertTrue(all(not expand_hit(int((x[i]+.5)*260), int((y[i]+.5)*260), 260) for i in wide))
        next_x, next_y, _ = dust.project(.601, .0, .0, .0)
        motion = np.hypot(next_x - x, next_y - y)
        self.assertGreater(motion.mean(), 0.)
        self.assertLess(motion.max(), .002)
        for tilt in (-.30, 0, .30):
            px, py, gain = dust.project(15., tilt, -.25, 1.)
            self.assertTrue(np.isfinite(gain).all() and (gain >= 0).all())
            self.assertFalse(gain[np.maximum(np.abs(px), np.abs(py)) >= .493].any())
        # Any number of intermediate frames yields the same final pose.
        np.testing.assert_array_equal(dust.project(.6, .0, .0, .0), (x, y, strength))

    def test_orbit_pixels_at_all_compact_sizes_preserve_transparent_edges(self):
        import numpy as np

        dust = OrbitDust()
        orb = object.__new__(_LayeredParticleOrb)
        orb._kerns = (_subpixel_kernel(1, .68), _subpixel_kernel(2, 1.04))
        tint = np.array([.4, .6, 1.], dtype=np.float32)
        for size in (*ORB_MODE_SIZES.values(), 390, 640):
            orb.size = size
            buf = np.zeros((4, size, size), dtype=np.float32).transpose(1, 2, 0)
            dust.paint(buf, 1.2, -.24, .16, 1., tint, tint, tint, orb._splat)
            self.assertFalse(buf[[0, -1], :, :].any() or buf[:, [0, -1], :].any())
            self.assertTrue(np.all(buf[..., 0] <= buf[..., 1]))
            self.assertTrue(np.all(buf[..., 1] <= buf[..., 2]))
            self.assertGreater(np.count_nonzero(buf[..., 3]), 500)

    def test_one_timer_while_visible_released_on_fullscreen_or_hide(self):
        request = Mock()
        clock = OrbCadence(request)
        for i, contact in enumerate([False, True, True, False]):
            clock.delay(i, i+.001, interacting=contact, background=False)
            self.assertEqual(clock.last_fps, 60)
            request.assert_called_once_with()
            request.return_value.assert_not_called()
        clock.delay(4, 4.001, interacting=False, background=True)
        request.return_value.assert_called_once_with()
        clock.delay(5, 5.001, interacting=False, background=False)
        clock.reset()
        clock.reset()
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.return_value.call_count, 2)

    def test_rate_switches_compensate_render_time_without_catchup_bursts(self):
        clock = OrbCadence()
        now = 0.
        for touch, fullscreen, target in [
            (False, False, 60), (True, False, 60), (False, False, 60),
            (False, True, 12), (True, True, 60), (False, True, 12), (False, False, 60),
        ]:
            start = now
            for i in range(120):
                done = now + (i % 7 + 1) * .001
                delay = clock.delay(now, done, interacting=touch, background=fullscreen)
                self.assertGreater(delay, 0)
                now = done + delay / 1000
            self.assertAlmostEqual(120 / (now - start), target, delta=.02)
        self.assertGreater(clock.delay(now, now + 1, interacting=False, background=False), 1)

    def test_only_motion_on_exposed_sphere_activates_pointer_response(self):
        overlay = object.__new__(_LayeredParticleOrb)
        overlay.size = 260
        surface = object.__new__(OrbSurface)
        surface.overlay = overlay
        surface._frame = (100, 200, 260)
        surface._windows, surface._badge_scale = [20], 0
        with patch("app.hud_orb_surface.win32.window_at", return_value=20) as window:
            for t, point, touching in [(0, (101, 201), False), (1, (230, 330), True),
                                       (2, (230, 330), False), (3, (231, 330), True)]:
                surface.track(point if surface.hovered(point) else None, t)
                self.assertEqual(overlay.interacting(t), touching)
            self.assertEqual((overlay.pointer_x, overlay.pointer_y), (131, 130))
            window.return_value = 42
            self.assertFalse(surface.hovered((230, 330)))
            surface.track(None, 3.1)
            self.assertFalse(overlay.interacting(3.1))

    @unittest.skipUnless(sys.platform == "win32", "Windows notification state")
    def test_visible_orb_does_not_treat_notification_suppression_as_render_throttling(self):
        mode = object.__new__(HudOrbMode)
        mode.hud = Mock(_visible=True, _minimizing=False, _busy=False)
        mode.low_power = Mock(suspended=False)
        mode._transition = Mock(state="orb")
        mode._next_background_poll = math.inf
        mode._sync_voice, mode._sync_alert_visibility, mode._poll_idle = Mock(), Mock(), Mock()
        mode._alerts = mode.status_voice = Mock(enabled=False)

        def notification_state(output):
            output._obj.value = state
            return 0

        # Exercise the real guard, including QUNS_BUSY, rather than replacing both
        # notification and exclusive-fullscreen queries with the same boolean.
        with patch("app.hud_win32_guard.ctypes.windll.shell32.SHQueryUserNotificationState",
                   side_effect=notification_state):
            for state in (2, 5, 3, 4, 1, 6, 7, 2):
                for enabled in (True, False):
                    for thinking in (False, True):
                        with self.subTest(state=state, enabled=enabled, thinking=thinking):
                            mode._next_check = 0
                            mode.low_power.enabled = enabled
                            mode.hud._busy = thinking
                            mode.tick()
                            self.assertEqual(mode.coasting, enabled and state in (1, 3, 4))
                            self.assertEqual(mode._sync_alert_visibility.call_args.kwargs["fullscreen"],
                                             state in (1, 2, 3, 4))
                            clock = OrbCadence()
                            for now, touching in ((0., False), (.1, True), (1., False)):
                                clock.delay(now, now+.004, interacting=touching, background=mode.coasting)
                                self.assertEqual(clock.last_fps, 12 if mode.coasting and not touching else 60)
        from app import hud_win32_guard as guard
        with patch("app.hud_win32_guard.ctypes.windll.shell32.SHQueryUserNotificationState", return_value=-1):
            self.assertFalse(guard.animation_background())
            self.assertFalse(guard.fullscreen_busy())
            self.assertFalse(guard.fullscreen_busy(exclusive_only=True))

    def test_dust_moves_by_fractions_of_a_pixel(self):
        import numpy as np
        orb = object.__new__(_LayeredParticleOrb)
        orb.size = 24
        orb._kerns = (_subpixel_kernel(1, .68),)
        centers = []
        for x in (10., 10.25, 10.5, 10.75, 11.):
            buf = np.zeros((4, 24, 24), dtype=np.float32).transpose(1, 2, 0)
            orb._splat(buf, np.array([x]), np.array([10.]), np.ones((1, 4)), 0)
            alpha = buf[..., 3]
            centers.append(float((alpha * np.arange(24)).sum() / alpha.sum()))
        self.assertTrue(all(.10 < b - a < .40 for a, b in zip(centers, centers[1:])))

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
        total = sum(map(len, (model._net_xyz, model._core_theta, model._dust_theta,
                              model._sparks, model.fiber_u, model.orbits.theta)))
        self.assertLessEqual(total, MAX_LAYERED_PARTICLES)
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
        mode._play = OrbPlay()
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
        mode._play = OrbPlay()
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
            self.assertTrue(mode._play.open_due(math.inf))
            self.assertFalse(mode._play.open_due(math.inf))
            mode._surface._badge_scale = 1
            mode._pointer("press", badge)
            mode._pointer("release", badge)
            self.assertTrue(mode._play.open_due(math.inf))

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
