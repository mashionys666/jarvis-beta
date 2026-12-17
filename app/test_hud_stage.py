"""Regression checks for a reversible desktop panel, with no live accounts."""
import sys
import unittest
from unittest.mock import patch

from app.hud_stage import compose


class StageGeometryTests(unittest.TestCase):
    def test_adapts_on_both_sides_of_the_primary_display(self):
        for width, height in [(800, 590), (1024, 720), (1280, 676), (1366, 728), (1920, 1040),
                              (2560, 1360), (900, 1400), (600, 1024)]:
            for left in (-width, 0, 1920):
                area = left, 30, left + width, 30 + height
                for anchor in (None, (left+10, 50), (left + width - 360, height), (-4000, -200)):
                    with self.subTest(area=area, anchor=anchor):
                        frame = compose(area, anchor)
                        self.assertGreaterEqual(frame.x, left)
                        self.assertGreaterEqual(frame.y, 30)
                        self.assertLessEqual(frame.x+frame.width, area[2])
                        self.assertLessEqual(frame.y+frame.height, area[3])
                        self.assertGreaterEqual(frame.panel, 340)
                        if frame.side == "down":
                            self.assertEqual(frame.dock, frame.panel)
                        else:
                            self.assertGreaterEqual(frame.width, frame.dock + frame.panel + 12)

    def test_flip_keeps_the_screen_anchor(self):
        area = (0, 0, 1920, 1040)
        for x, direction in ((70, "right"), (1180, "left")):
            frame = compose(area, (x, 80))
            self.assertEqual(frame.side, direction)
            self.assertEqual(frame.x + frame.core_x, x)
        self.assertGreater(compose(area).width, 1160)


@unittest.skipUnless(sys.platform == "win32", "Windows desktop")
class ConversationTests(unittest.TestCase):
    def setUp(self):
        from app.test_product_ux_v03 import Win32HudTests

        fixture = Win32HudTests()
        self.addCleanup(fixture.doCleanups)
        self.hud = h = fixture._make_hud(fallback=False)
        self.panel = h._conversation
        self.enterContext(patch("app.hud_stage.motion_allowed", return_value=False))
        h.show_window()
        h.root.update()
        h._add_bubble("user", "周五的车次", "08:10")
        h._add_bubble("jarvis", "九点十分。", "08:11")
        h.root.update()

    def test_fold_key_preserves_draft_focus_and_anchor(self):
        h, panel = self.hud, self.panel
        e, c = h.input_text, h.orb_canvas
        h._clear_placeholder()
        e.insert("1.0", "unsent")
        e.focus_force()
        h.root.update()
        anchor = c.winfo_rootx(), c.winfo_rooty()
        original = [row.widgets[0] for row in h._chat_rows.values()]
        self.assertTrue(panel.opened)
        for opened in (False, True):
            e.event_generate("<Control-j>")
            h.root.update()
            self.assertEqual(opened, panel.opened)
            self.assertEqual(e.get("1.0", "end-1c"), "unsent")
            self.assertEqual(panel.amount, float(opened))
            self.assertIsNone(panel.animation._job)
            self.assertEqual(anchor, (c.winfo_rootx(), c.winfo_rooty()))
            self.assertEqual(original, [row.widgets[0] for row in h._chat_rows.values()])

    def test_collapsed_reply_does_not_interrupt(self):
        h, panel = self.hud, self.panel
        panel.fold.invoke()
        h._add_bubble("jarvis", "订座信息。", "10:10")
        h.root.update()
        self.assertFalse(h._orb_mode.watching)
        self.assertTrue(panel.unread)
        self.assertFalse(panel.opened)
        self.assertTrue(panel.switch.winfo_ismapped())
        panel.switch.invoke()
        self.assertFalse(panel.unread)
        self.assertTrue(panel.opened)
        panel.toggle()
        h._add_bubble("user", "Next", "10:15")
        self.assertTrue(panel.opened)

    def test_midflight_reversal_and_hide_cancel_stale_jobs(self):
        p, h = self.panel, self.hud
        with patch("app.hud_stage.motion_allowed", return_value=True):
            p.toggle()
            p.paint(.42)
            p.toggle()
            self.assertAlmostEqual(p.amount, .42, places=2)
            self.assertTrue(p.animation._job)
            h.hide_window()
            self.assertIsNone(p.animation._job)
            self.assertIsNone(p.shift._job)
            self.assertEqual(p.amount, 1.0)

    def test_larger_reply_starts_at_top_and_folding_does_not_rebuild(self):
        h = self.hud
        c = h.chat_canvas
        h._add_bubble("jarvis", "Long reply " * 500, "10:10")
        last = h._bubbles[-1]
        if not last.expanded:
            h._toggle_bubble(last)
        h.root.update()
        h._scroll_to_latest()
        h.root.update()
        h._add_bubble("jarvis", "长文" * 325, "10:11")
        h.root.update()
        row = h._chat_rows[id(h._bubbles[-1])]
        if row.height > c.winfo_height():
            self.assertLessEqual(c.canvasy(0), row.top)
        c.yview_moveto(.4)
        h.root.update()
        anchor = c.canvasy(0)
        self.panel.toggle()
        h._add_bubble("jarvis", "Next", "10:12")
        self.panel.toggle()
        h.root.update()
        self.assertEqual(anchor, c.canvasy(0))
        self.assertTrue(row.widgets[0].winfo_exists())

    def test_moving_to_small_display_resizes_the_actual_layer(self):
        h, panel = self.hud, self.panel
        for width, height in ((800, 590), (900, 1370), (1920, 1040)):
            h._floating_position = (32000, 32000)
            panel.reflow(work=(32000, 32000, 32000 + width, 32000 + height))
            h._clear_placeholder()
            h.input_text.insert("1.0", "Line\n" * 4)
            h.root.update()
            self.assertEqual(h.orb_canvas.winfo_height(), h._orb_size)
            self.assertEqual(h._orb_overlay.size, h._orb_size)
            self.assertLessEqual(h.orb_canvas.winfo_rooty()+h._orb_size, h.status_canvas.winfo_rooty())
            self.assertLessEqual(h.status_canvas.winfo_rooty()+h.status_canvas.winfo_height(),
                                 h.dock_canvas.winfo_rooty())
            self.assertTrue(h.btn_send.winfo_ismapped())
            if h._stage_layout.side == "down":
                self.assertLessEqual(panel.clip.winfo_rooty()+panel.clip.winfo_height(),
                                     h.dock_canvas.winfo_rooty())
        self.assertEqual(h._orb_size, 418)
