"""Seasonal decoration shares the existing pin-mode compositor and clock."""
from datetime import date
from unittest import TestCase, mock

import numpy as np
from app import hud_winter
from app.hud_motion import OrbMotion
from app.hud_orb_mode import HudOrbMode, OrbFrame
from app.hud_orb_surface import decorate_orb
from app.hud_theme import HUD_THEMES


class WinterTests(TestCase):
    def test_local_calendar(self):
        for year in (2026, 2027):
            for month, day, expected in ((1,1,False),(12,17,False),(12,18,True),
                                         (12,25,True),(12,26,True),(12,27,False)):
                self.assertEqual(hud_winter.in_season(date(year,month,day).timetuple()), expected)

    def test_snow_moves_without_covering_center_or_badge(self):
        for size in (210,260,320,325,480,640):
            pixels = np.zeros((size,size,4), dtype=np.uint8)
            hud_winter.paint(pixels, 1, 0)
            self.assertFalse(pixels.any())
            for t in (0, .2, 5.0, 45000.0):
                frame = pixels.copy()
                hud_winter.paint(frame,t)
                self.assertTrue(np.all(frame[...,:3] <= frame[...,3:]))
                self.assertFalse(frame[size//2,size//2].any())
                self.assertFalse(frame[0].any())
                self.assertGreater(frame[:size//3,:,2].max(),200)
                if t:
                    self.assertTrue((frame[size//2:] != prev[size//2:]).any())
                prev = frame
            badge = pixels.copy()
            for image in (badge, frame):
                decorate_orb(image,HUD_THEMES["sovereign"],96,unread=17,pulse=.35)
            solid = badge[...,3] == 255
            self.assertTrue(np.array_equal(frame[solid],badge[solid]))

    def test_only_pinned_and_in_season(self):
        from app.hud_orb_play import OrbPlay
        mode = mock.Mock(size="m", _dpi=96, _display_unread=0, dnd=False)
        mode._play = OrbPlay()
        mode._motion = OrbMotion(0,0,.34,0)
        mode._hover.opacity = 0
        mode.hud._orb_tightness = 1
        mode.hud._orb_size = 200
        mode.hud._busy = mode.hud.voice.listening = False
        for state, season, enabled in (("full", True, False),("orb", False, False),("orb", True, True)):
            mode._transition.state = state
            with mock.patch.object(hud_winter, "in_season", return_value=season):
                HudOrbMode._paint(mode, OrbFrame(0,0,260,0))
            decoration = mode._surface.present.call_args.args[5]
            self.assertEqual(callable(decoration), enabled)
            if enabled:
                pixels = np.zeros((260,260,4),dtype=np.uint8)
                decoration(pixels)
                self.assertTrue(pixels.any())
