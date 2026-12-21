"""Synthetic-only regression tests for the local blackbox window."""

from __future__ import annotations

import gc
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.blackbox_reader import Snapshot, read_snapshot
from app.blackbox_viewer import BlackboxViewer, PAGE, show_blackbox
from app.hud_theme import HUD_THEMES


class SyntheticLogs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve() / "blackbox"

    def write(self, name, text):
        self.folder.mkdir(exist_ok=True)
        path = self.folder / name
        path.write_text(text, encoding="utf-8")
        return path

    def sample(self):
        self.write("2025-06-05.md", "# Blackbox\n\n## 13:34:56 · Wake Sentinel skipped\n- Neon\n")
        self.write("2025-06-06.md",
                   "# Blackbox\n\n## [08:29:55] First\n- hello\n\n"
                   "## [08:30:00] HUD [Demo] (2.3s)\n- Intent: direct\n"
                   "- **User**: 给我换个模型\n- **Full Reply**:\n\n使用 Neon 🌙\n## Details\n[a+b]\n")


class ReaderTests(SyntheticLogs):
    def test_timing_uses_transport_counters_only(self):
        self.write("2026-02-03.md", "## [08:29:55] HUD [Test] (70s)\n"
                   "- Intent: daily/fast | agy(warm=1,ttft=68640ms,calls=12)\n"
                   "- **User**: agy(warm=0,ttft=25ms,calls=1)\n- **Full Reply**:\nhello")
        item = read_snapshot(self.folder).events[0]
        self.assertIn("热启动", item.timing())
        self.assertIn("68.64", item.timing())
        self.assertIn("12 model steps", item.timing(True))
        self.assertNotIn("冷启动", item.timing())

    def test_browse_and_literal_search(self):
        self.sample()
        snap = read_snapshot(self.folder)
        self.assertEqual(snap.days, ("2025-06-06", "2025-06-05"))
        self.assertEqual([e.stamp for e in snap.events], ["08:30:00", "08:29:55", "13:34:56"])
        self.assertEqual(snap.search(query="  nEoN "), [snap.events[0], snap.events[2]])
        self.assertEqual(snap.search(day="2025-06-06", query="Neon"), [snap.events[0]])
        self.assertEqual(snap.search(query="[a+b]"), [snap.events[0]])
        self.assertEqual(snap.search(query=".*"), [])
        self.assertEqual(snap.search(query="08:29"), [snap.events[1]])
        self.assertEqual(snap.events[0].transcript(), ("给我换个模型", "使用 Neon 🌙\n## Details\n[a+b]", "- Intent: direct"))
        self.assertIn("给我换个模型", snap.events[0].label(False))
        self.assertIn("Wake Sentinel skipped", snap.events[-1].label(True))

    def test_missing_files_and_trimmed_markdown_are_read_only(self):
        self.assertEqual(read_snapshot(self.folder), Snapshot())
        self.assertFalse(self.folder.exists())
        path = self.write("2025-03-01.md", "# Blackbox\n> [自动截断]\n\n## [10:00:00] done\nok\n")
        self.write("2025-03-02.md", "legacy text\n## Heading\n")
        before = path.read_bytes()
        snap = read_snapshot(self.folder)
        self.assertEqual(len(snap.events), 3)
        self.assertIn("legacy text", snap.events[0].body)
        self.assertIn("自动截断", snap.events[-1].body)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(list(self.folder.iterdir())), 2)

    def test_skips_invalid_days_links_and_oversized_files_without_falling_back(self):
        self.write("2025-02-29.md", "invalid")
        self.write("2025-03-05.txt", "wrong format")
        linked = self.write("2025-03-04.md", "linked")
        lstat = Path.lstat

        def with_link_count(path):
            # Locked-down Windows accounts cannot create a real hard link.
            info = lstat(path)
            return SimpleNamespace(st_mode=info.st_mode, st_nlink=2) if path == linked else info

        self.write("2025-03-06.md", "X" * 1025)
        self.write("2025-03-01.md", "expected")
        with mock.patch("app.blackbox_reader.MAX_TOTAL_MB", 1 / 1024), mock.patch.object(Path, "lstat", with_link_count):
            snap = read_snapshot(self.folder)
        self.assertEqual([e.body for e in snap.events], ["expected"])
        self.assertEqual(snap.skipped, 3)
        self.assertEqual(read_snapshot(self.folder / ".." / "blackbox"), Snapshot(skipped=1))

    def test_credential_redaction_precedes_display_search_and_copy(self):
        token = "sk-" + "a" * 22
        self.write("2025-01-01.md", f"## [11:12:13] {token}\napi_key={token}\n")
        snap = read_snapshot(self.folder)
        self.assertFalse(snap.search(query=token))
        self.assertNotIn(token, snap.events[0].plain_text())
        self.assertNotIn(token, snap.events[0].label(True))

    def test_only_authenticated_empty_ipc_action_can_request_local_ui(self):
        from app import jarvis_hud

        hud = object.__new__(jarvis_hud.JarvisHUD)
        hud._post_ui = mock.Mock()
        with mock.patch.object(jarvis_hud, "IpcBusServer") as bus, \
                mock.patch.object(jarvis_hud, "_is_test_runtime", return_value=True):
            hud._init_ipc_bus()
            routes = {call.args[0]: call.args[1] for call in bus.return_value.register.call_args_list}
            hud._handle_ipc_command("BLACKBOX")
            self.assertEqual(routes["hud.blackbox"]({"path": "other"}), {"ok": False})
            hud._post_ui.assert_not_called()
            self.assertEqual(routes["hud.blackbox"]({}), {"ok": True})
            hud._post_ui.assert_called_once_with(hud.open_blackbox)


class ViewerTests(SyntheticLogs):
    def setUp(self):
        super().setUp()
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.addCleanup(gc.collect)
        self.addCleanup(self.root.destroy)
        self.enterContext(mock.patch.object(BlackboxViewer, "deiconify"))
        self.enterContext(mock.patch.object(BlackboxViewer, "lift"))

    def settle(self, win):
        deadline = time.monotonic() + 3
        while win._filter or win._poll:
            self.assertLess(time.monotonic(), deadline)
            self.root.update()
            time.sleep(0.005)

    def test_search_select_refresh_copy_and_dispose_in_hidden_window(self):
        self.sample()
        args = self.root, self.folder, HUD_THEMES["sovereign"], "zh-CN"
        win = show_blackbox(*args)
        self.assertIs(show_blackbox(*args), win)
        self.settle(win)
        self.assertEqual(win.rows.size(), 3)
        self.assertEqual(win.detail.cget("state"), "disabled")
        self.assertNotIn("Intent: direct", win.detail.get("1.0", "end"))
        win.technical.invoke()
        self.assertIn("Intent: direct", win.detail.get("1.0", "end"))
        win.query.set("neON")
        self.settle(win)
        self.assertEqual(win.rows.size(), 2)
        self.assertTrue(win.detail.tag_ranges("hit"))
        win.menu.invoke(2)
        self.assertEqual(win.rows.size(), 1)
        self.assertIn("Wake Sentinel", win.detail.get("1.0", "end"))
        with mock.patch.object(win, "clipboard_clear"), mock.patch.object(win, "clipboard_append") as copy:
            win.copy_btn.invoke()
            self.assertIn("13:34:56", copy.call_args.args[0])
        self.write("2025-06-05.md", "## [16:30:00] revised\nDifferent text\n")
        win.reload.invoke()
        self.settle(win)
        self.assertEqual(win.rows.size(), 0)
        self.assertEqual(win.copy_btn.cget("state"), "disabled")
        self.assertNotIn("Wake Sentinel", win.detail.get("1.0", "end"))
        win.query.set("Different")
        win.refresh()
        win.destroy()
        self.assertFalse(win.matches)
        self.assertNotIn("blackbox", self.root.children)

    def test_big_record_is_paged_without_losing_tail(self):
        self.write("2025-11-02.md", "## [23:59:01] Long\n" + "a" * PAGE + "\nlast match")
        win = show_blackbox(self.root, self.folder, HUD_THEMES["standard"], "en")
        self.settle(win)
        self.assertIn("Blackbox", win.title())
        self.assertEqual(win.page, 0)
        win.query.set("last match")
        self.settle(win)
        self.assertEqual(win.page, 1)
        self.assertTrue(win.detail.tag_ranges("hit"))
        win.prev.invoke()
        self.assertEqual(win.page, 0)
        win.next.invoke()
        self.assertIn("last match", win.detail.get("1.0", "end"))


if __name__ == "__main__":
    unittest.main()
