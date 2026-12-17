"""Exercise transcript interaction with real Tk widgets and synthetic replies."""
from __future__ import annotations

import gc
from types import SimpleNamespace
import tkinter as tk
from tkinter import font as tkfont
import unittest
from unittest.mock import patch

from app.hud_theme import HUD_THEMES
from app.hud_widgets import ChatBubble, _HudChatWidgets


class HistoryTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        # Tk must be finalized on this thread, before subsequent tests start workers.
        self.addCleanup(gc.collect)
        self.addCleanup(self._release_widgets)
        self.addCleanup(self.root.destroy)
        self.root.geometry("540x380+32000+32000")
        hud = self.hud = _HudChatWidgets()
        hud.root = self.root
        hud._ui_lang, hud._visible = "en", True
        hud._bubble_widgets, hud._bubble_relayout_job = [], None
        hud._last_chat_size, hud._rendering_bubbles = (0, 0), False
        hud.THEME = HUD_THEMES["standard"].copy()
        hud.chat_scroll_canvas = tk.Canvas(self.root, width=12, bd=0, highlightthickness=0)
        hud.chat_scroll_canvas.pack(fill="y", side="right")
        hud._bind_chat_scrollbar()
        self.canvas = hud.chat_canvas = tk.Canvas(
            self.root, bd=0, highlightthickness=0, yscrollincrement=1, yscrollcommand=hud._on_chat_yscroll,
        )
        self.canvas.pack(fill="both", expand=True)
        hud._bubbles = [ChatBubble("jarvis", f"**Reply {i}**\n" + "Demo line\n" * 6, "")
                        for i in range(11)]
        self.root.update()
        self.render(follow=True)

    def _release_widgets(self):
        self.canvas = self.hud = self.root = None

    def render(self, follow=False):
        self.hud._render_bubbles(scroll_to_bottom=follow)
        self.root.update()

    def test_scroll_callback_during_window_teardown(self):
        self.hud.chat_scroll_canvas.destroy()
        self.hud._on_chat_yscroll("0", "1")
        self.hud._quitting = True
        self.hud._on_chat_yscroll("0", "0.4")

    def test_progress_and_trim_preserve_reader_and_selection(self):
        hud = self.hud
        bubble = hud._bubbles[5]
        row = hud._chat_rows[id(bubble)]
        text = row.widgets[0]
        self.canvas.yview_moveto((row.top + 39) / hud._chat_content_height)
        self.root.update()
        offset = text.winfo_rooty()
        text.tag_add("sel", "1.0", "1.5")
        for i in range(6):
            hud._bubbles[11:] = [ChatBubble("thinking", f"Progress {i}", "")]
            self.render(hud._chat_following())
        hud._bubbles = hud._bubbles[1:-1] + [ChatBubble("jarvis", "Next", "")]
        self.render(hud._chat_following())
        self.assertIs(hud._chat_rows[id(bubble)].widgets[0], text)
        self.assertEqual(offset, text.winfo_rooty())
        self.assertEqual("Reply", text.get("sel.first", "sel.last"))
        self.assertTrue(hud._latest_button.winfo_ismapped())
        hud._latest_button.invoke()
        self.root.update()
        self.assertTrue(hud._chat_following())
        self.assertFalse(hud._latest_button.winfo_ismapped())

    def test_wheel_small_deltas_and_drag_do_not_recreate_scroll_thumb(self):
        hud = self.hud
        thumb = hud._chat_thumb
        top = self.canvas.canvasy(0)
        for _ in range(4):
            self.assertEqual("break", hud._on_chat_wheel(SimpleNamespace(delta=30)))
        self.root.update()
        self.assertEqual(48, top - self.canvas.canvasy(0))
        self.assertEqual(thumb, hud._chat_thumb)
        hud._press_chat_scrollbar(SimpleNamespace(y=160))
        hud._drag_chat_scrollbar(SimpleNamespace(y=400))
        self.root.update()
        self.assertFalse(hud._chat_following())
        hud._release_chat_scrollbar(None)
        self.assertTrue(hud._chat_following())
        self.assertEqual(thumb, hud._chat_thumb)

    def test_large_reply_strip_reaches_end_and_keeps_full_text(self):
        hud = self.hud
        full = "\n".join(f"Line {i}: Hello world." for i in range(3090))
        bubble = ChatBubble("jarvis", full, "", expanded=True)
        hud._bubbles = [bubble]
        self.render(follow=True)
        text = hud._bubble_widgets[0]
        self.assertLess(text.winfo_height(), 2048)
        self.assertIsNotNone(text.dlineinfo("end-1c"))
        self.assertEqual(full, text.get("1.0", "end-1c"))
        self.canvas.yview_moveto(0.5)
        self.root.update()
        y = self.canvas.winfo_rooty() - text.winfo_rooty()
        self.assertIn(int(text.index(f"@5,{y}").split(".")[0]), range(1543, 1549))
        self.canvas.yview_moveto(0)
        self.root.update()
        self.assertIsNotNone(text.dlineinfo("1.0"))
        self.assertIs(hud._bubble_widgets[0], text)

    def test_growing_reply_reuses_preview_and_copies_current_tail(self):
        hud = self.hud
        reply = ChatBubble("jarvis", "Header\n" + "data\n" * 1000, "")
        hud._bubbles = [reply]
        self.render()
        preview, button = hud._bubble_widgets[:2]
        for i in range(5):
            reply.text += f"Update {i}\n"
            self.render()
        self.assertIs(hud._bubble_widgets[0], preview)
        with patch.object(hud, "_copy_to_clipboard") as copy:
            button.invoke()
            copy.assert_called_once_with(reply.text, button)
        hud._toggle_bubble(reply)
        self.assertIn("Update 4", hud._bubble_widgets[0].get("1.0", "end-1c"))
        self.assertFalse(preview.winfo_exists())

    def test_short_chinese_ending_uses_spare_width_without_altering_content(self):
        font = tkfont.Font(root=self.root, family="Microsoft YaHei UI", size=10)
        limit = int(self.canvas.winfo_width() * 0.84)
        line = "桌" * ((limit - 2) // font.measure("桌")) + "。"
        self.hud._bubbles = [ChatBubble("jarvis", line + "\n" + line, "")]
        self.render()
        text = self.hud._bubble_widgets[0]
        self.assertEqual(line + "\n" + line, text.get("1.0", "end-1c"))
        self.assertEqual("2.0", text.index("end-1c display linestart"))

    def test_resize_and_palette_invalidation(self):
        hud = self.hud
        self.canvas.bind("<Configure>", hud._on_chat_configure)
        last = hud._bubble_widgets[-2]
        self.root.geometry("540x310+32000+32000")
        self.root.update()
        self.assertTrue(hud._chat_following())
        self.assertIs(hud._bubble_widgets[-2], last)
        hud.THEME = HUD_THEMES["sovereign"].copy()
        self.render()
        self.assertFalse(last.winfo_exists())
        self.assertEqual(hud._bubble_widgets[-2].cget("bg"), hud.THEME["bubble_bg"])
        hud._bubbles.clear()
        self.render()
        self.assertFalse(hud._bubble_widgets)
        self.assertFalse(self.canvas.find_all())
