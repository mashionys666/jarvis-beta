"""Regression gates for the Sprint 1 module boundaries and desktop voice control."""

from __future__ import annotations

import sys
import tkinter as tk
from core import proc as jarvis_proc
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent
MODULE_LINE_LIMITS = {
    "scripts/build_cockpit.py": 1200,
    "app/backends.py": 1600,
    "app/brain_config.py": 1450,
    "app/jarvis_hud.py": 1650,
    "app/runners.py": 1650,
    "app/orchestrator_execution.py": 1650,
    "app/orchestrator_helpers.py": 1650,
    "app/http_providers.py": 1650,
    "app/hud_orb.py": 1650,
    "app/hud_win32.py": 1650,
    "app/hud_widgets.py": 1650,
}


class TestSprint1Modularity(unittest.TestCase):
    def test_module_line_budgets(self) -> None:
        for relative, limit in MODULE_LINE_LIMITS.items():
            with self.subTest(module=relative):
                source = (ROOT / relative).read_text(encoding="utf-8")
                self.assertLessEqual(len(source.splitlines()), limit)

    def test_imports_in_fresh_interpreters(self) -> None:
        for import_order in (
            "app.backends, app.runners, app.brain_config, app.http_providers, app.jarvis_hud",
            "app.runners, app.orchestrator_helpers, app.http_providers, app.hud_orb, "
            "app.hud_widgets, app.hud_win32, app.jarvis_hud, app.brain_config, app.backends",
        ):
            with self.subTest(import_order=import_order):
                result = jarvis_proc.run(
                    [sys.executable, "-c", f"import {import_order}"],
                    cwd=ROOT,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_extracted_runtime_modules_are_ring0_protected(self) -> None:
        from core.isolation_guard import RING0_PROTECTED_REL_PATHS

        self.assertLessEqual(
            {
                "app/runners.py",
                "app/orchestrator_execution.py",
                "app/orchestrator_helpers.py",
                "app/http_providers.py",
                "app/provider_center.py",
                "app/model_sync.py",
                "core/api_catalog.py",
                "core/schedule/fresh.py",
            },
            set(RING0_PROTECTED_REL_PATHS),
        )

@unittest.skipUnless(sys.platform == "win32", "Desktop HUD requires Windows Tk")
class TestHudDictation(unittest.TestCase):
    def setUp(self):
        from app.hud_voice import HudVoice
        from app.jarvis_hud import JarvisHUD
        from app.voice import VoiceController

        hud = self.hud = JarvisHUD.__new__(JarvisHUD)
        try:
            hud.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        # Tk interpreters must be finalized on the creating thread. The mock
        # callbacks can retain the whole HUD until a later asyncio worker runs GC.
        import gc
        self.addCleanup(gc.collect)
        self.addCleanup(delattr, self, "hud")
        self.addCleanup(hud.root.destroy)
        hud.root.withdraw()
        hud._select_theme("standard")
        hud._ui_lang = "zh-CN"
        hud._status_text = ""
        hud._quitting = hud._placeholder_active = False
        hud.input_text = tk.Text(hud.root)
        hud._post_ui = lambda fn, *args: fn(*args)
        hud.voice = mock.Mock(spec=VoiceController)
        hud.voice.is_ready = True
        hud._voice_ui = HudVoice(hud, hud.root)
        self.addCleanup(hud._voice_ui.close)
        hud._voice_ui.refresh()

    def test_voice_button_toggles_in_both_themes_and_languages(self) -> None:
        from app.hud_widgets import hud_text

        hud = self.hud
        button = hud.btn_voice
        self.assertEqual(str(button.cget("state")), "normal")
        self.assertEqual(str(button.cget("takefocus")), "1")
        self.assertIn("F9", hud._tip_voice._text)
        hud.apply_language("en")
        self.assertEqual(hud._tip_voice._text, hud_text("tip_voice", "en"))
        button.invoke()
        hud.voice.start.assert_called_once()
        self.assertEqual(button.cget("text"), hud_text("voice_opening", "en"))
        hud.voice.start.call_args.args[0](0.05)
        hud.root.after(80, hud.root.quit)
        hud.root.mainloop()
        self.assertIn("0:00", button.cget("text"))
        self.assertEqual(button.cget("fg"), hud.THEME["accent"])
        self.assertEqual(hud._voice_ui.meter.winfo_manager(), "pack")

        hud._select_theme("sovereign")
        hud._voice_ui.refresh()
        self.assertEqual(button.cget("fg"), hud.THEME["accent"])
        button.invoke()
        hud.voice.stop.assert_called_once()
        self.assertEqual(button.cget("text"), hud_text("voice_decoding", "en"))
        self.assertEqual(hud._voice_ui.meter.winfo_manager(), "")

    def test_fn_repeat_after_escape_does_not_restart_capture(self):
        hud = self.hud
        hud._voice_ui.press()
        hud._on_escape()
        hud._voice_ui.press()
        hud.voice.cancel.assert_called_once()
        hud.voice.start.assert_called_once()
        self.assertIsNone(hud._voice_ui.source)

    def test_partial_result_then_disconnect_preserves_draft_and_offers_fallback(self):
        from app.voice_stt import VoiceError

        hud = self.hud
        hud.input_text.insert("1.0", "hello world")
        hud.input_text.mark_set("insert", "1.6")
        hud.trigger_voice()
        hud.trigger_voice()
        result, error = hud.voice.stop.call_args.args
        result("new")
        self.assertEqual(hud.input_text.get("1.0", "end-1c"), "hello new world")
        with mock.patch("app.hud_voice.messagebox.askyesno", return_value=False) as offer:
            error(VoiceError("device", "Microphone disconnected"))
        self.assertIn("Win+H", offer.call_args.args[1])
        self.assertFalse(hud._voice_ui.pending)


if __name__ == "__main__":
    unittest.main()
