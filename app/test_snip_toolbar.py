"""Exercise native Tk controls in an isolated Windows desktop with a synthetic image."""

import ctypes
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def _probe():
    # This subprocess never switches the user's active desktop and never starts a capture.
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.CreateDesktopW.restype = ctypes.c_void_p
    user.SetThreadDesktop.argtypes = [ctypes.c_void_p]
    desktop = user.CreateDesktopW("SnipTest" + str(os.getpid()), None, None, 0, 0x1ff, None)
    if not desktop or not user.SetThreadDesktop(desktop):
        raise ctypes.WinError(ctypes.get_last_error())
    import tkinter as tk
    from PIL import Image
    from app import snip_capture as snip
    from app.hud_theme import HUD_THEMES

    root = tk.Tk()
    root.withdraw()
    cases = []
    try:
        for lang in ("zh-CN", "en"):
            hud = SimpleNamespace(root=root, _ui_lang=lang, THEME=HUD_THEMES["standard" if lang == "en" else "sovereign"])
            controller = snip.SnipController(hud, Path.home())
            controller.was_visible = lang == "en"
            controller.finish_copy = Mock()
            overlay = snip.SnipOverlay(controller, Image.new("RGB", (1600, 900), "navy"), (0, 0, 1600, 900), [])
            controller.overlay = overlay
            with (
                patch.object(snip, "_load_win32", return_value=None),
                patch.object(snip, "force_foreground"),
                patch.object(snip.ImageGrab, "grab", side_effect=AssertionError("no live capture")),
                patch.object(snip, "copy_image_to_clipboard", side_effect=AssertionError("no real clipboard")),
                patch.object(snip, "monitor_dpi") as dpi, patch.object(overlay, "_monitor") as monitor,
            ):
                overlay.open()
                try:
                    toolbar = overlay._tools
                    buttons = toolbar.buttons
                    for dpi.return_value in (96, 120, 144):
                        for region, sel in (
                            ((0, 0, 1600, 900), (50, 30, 1300, 575)),
                            ((0, 0, 1600, 900), (1592, 890, 1600, 898)),
                            ((940, 80, 1320, 800), (940, 80, 946, 87)),
                            ((940, 80, 1320, 800), (940, 80, 1320, 800)),
                        ):
                            monitor.return_value = region
                            overlay.selection = sel
                            overlay._draw(sel)
                            root.update()
                            x1, y1, x2, y2 = overlay.canvas.bbox(overlay._toolbar)
                            sizes = [(b.winfo_x(), b.winfo_y(), b.winfo_width(), b.winfo_height(),
                                      b.winfo_reqwidth(), b.winfo_reqheight()) for b in buttons.values()]
                            label, = (i for i in overlay.canvas.find_withtag("outline") if overlay.canvas.type(i) == "text")
                            left, top, right, bottom = overlay.canvas.bbox(label)
                            assert not (x1 < right and x2 > left and y1 < bottom and y2 > top)
                            cases.append(dict(dpi=dpi.return_value, lang=lang, bar=[x1, y1, x2, y2], region=region,
                                              selection=sel, sizes=sizes, labels=[b["text"] for b in buttons.values()]))
                    assert str(buttons["undo"]["state"]) == "disabled"
                    buttons["arrow"].invoke()
                    assert overlay.tool == "arrow"
                    overlay.annotations.append({"kind": "pen", "points": [(990, 100), (995, 105)]})
                    overlay._draw(overlay.selection, refresh=True)
                    assert str(buttons["undo"]["state"]) == "normal"
                    buttons["undo"].invoke()
                    assert not overlay.annotations
                    buttons["copy"].invoke()
                    controller.finish_copy.assert_called_once_with(send_to_hud=False)
                    buttons["attach"].invoke()
                    controller.finish_copy.assert_called_with(send_to_hud=True)
                    toolbar.report("copy_error")
                    root.update()
                    assert toolbar._caption.winfo_ismapped()
                finally:
                    overlay.destroy()
    finally:
        root.destroy()
    print(json.dumps(cases))


@unittest.skipUnless(sys.platform == "win32", "Native Windows controls")
class SnipToolbarTests(unittest.TestCase):
    def test_dpi_targets_rows_and_tiny_corner_selections(self):
        from core import proc

        with tempfile.TemporaryDirectory(prefix="snip-ui-") as folder:
            env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH", "PATHEXT") if k in os.environ}
            env.update({k: folder for k in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "HOME", "JARVIS_DATA_DIR")})
            env.update(JARVIS_ENV_FILE=str(Path(folder) / ".env"), JARVIS_TEST_MODE="1", JARVIS_IDENTITY_ANCHOR_PATH="off")
            result = proc.run([sys.executable, "-B", "-X", "utf8", "-m", "app.test_snip_toolbar"],
                              cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=45, env=env)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        cases = json.loads(result.stdout.decode("utf-8").splitlines()[-1])
        self.assertEqual(len(cases), 24)
        for data in cases:
            with self.subTest(lang=data["lang"], dpi=data["dpi"], selection=data["selection"]):
                left, top, right, bottom = data["region"]
                x1, y1, x2, y2 = data["bar"]
                self.assertTrue(left <= x1 < x2 <= right and top <= y1 < y2 <= bottom, data["bar"])
                self.assertEqual(len(set(data["labels"])), 8)
                self.assertIn("Copy" if data["lang"] == "en" else "复制", data["labels"])
                if data["selection"] != data["region"]:
                    self.assertTrue(y2 <= data["selection"][1] or y1 >= data["selection"][3])
                for x, y, w, h, req_width, req_height in data["sizes"]:
                    self.assertGreaterEqual(min(w, h), round(40 * data["dpi"] / 96))
                    self.assertGreaterEqual(w, req_width)
                    self.assertGreaterEqual(h, req_height)
                    self.assertTrue(0 <= x < x+w <= x2-x1 and 0 <= y < y+h <= y2-y1)


if __name__ == "__main__":
    _probe()
