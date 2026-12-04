"""Regression gates for the Sprint 1 module boundaries and desktop voice control."""

from __future__ import annotations

import subprocess
import sys
import tkinter as tk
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
                result = subprocess.run(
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
            },
            set(RING0_PROTECTED_REL_PATHS),
        )

    def test_trigger_voice_is_inert(self) -> None:
        from app.jarvis_hud import JarvisHUD

        hud = JarvisHUD.__new__(JarvisHUD)
        self.assertIs(hud.trigger_voice(), False)

    @unittest.skipUnless(sys.platform == "win32", "Desktop HUD requires Windows Tk")
    def test_voice_button_is_disabled_and_has_bilingual_tooltip(self) -> None:
        from app import jarvis_hud
        from app.config import HudSettings

        with (
            mock.patch.object(jarvis_hud, "SessionOrchestrator"),
            mock.patch.object(jarvis_hud, "LocalWakeServer"),
            mock.patch.object(jarvis_hud, "_Win32TrayIcon"),
            mock.patch.object(jarvis_hud, "should_start_mobile_gateway", return_value=False),
            mock.patch.object(jarvis_hud, "should_start_memory_sync", return_value=False),
            mock.patch.object(jarvis_hud, "_is_test_runtime", return_value=True),
            mock.patch.object(jarvis_hud, "build_eq_greeting", return_value=("Hello", "")),
            mock.patch.object(jarvis_hud, "get_lang", return_value="zh-CN"),
            mock.patch.object(jarvis_hud, "capture_foreground_context", return_value=None),
            mock.patch.object(jarvis_hud.JarvisHUD, "_init_ipc_bus"),
            mock.patch.object(jarvis_hud.JarvisHUD, "_init_taskbar_host"),
            mock.patch.object(jarvis_hud.JarvisHUD, "_local_reminder_ticker"),
            mock.patch.object(jarvis_hud.JarvisHUD, "activate_window"),
            mock.patch.object(jarvis_hud.JarvisHUD, "trigger_voice", autospec=True) as trigger,
        ):
            settings = HudSettings(mode="auto", hotkey="", idle_timeout_sec=1800)
            try:
                hud = jarvis_hud.JarvisHUD(settings=settings, start_hidden=True)
            except tk.TclError as exc:
                self.skipTest(f"Tk display unavailable: {exc}")
            self.addCleanup(hud.quit_app)

            hud.root.geometry("+32000+32000")
            hud.show_window()
            hud.root.update()
            button = hud.btn_voice
            self.assertTrue(button.winfo_ismapped())
            self.assertEqual(button.cget("state"), "disabled")
            self.assertEqual(button.cget("cursor"), "arrow")
            self.assertEqual(str(button.cget("takefocus")), "0")
            for option in ("foreground", "activeforeground", "disabledforeground"):
                self.assertEqual(button.cget(option), "#3E4C63")
            for option in ("background", "activebackground"):
                self.assertEqual(button.cget(option), hud.BTN_BG)
            button.invoke()
            trigger.assert_not_called()

            button.event_generate("<Enter>", x=2, y=2)
            self.assertIsNotNone(hud._tip_voice._job)
            self.assertEqual(button.cget("foreground"), "#3E4C63")
            button.event_generate("<Leave>", x=2, y=2)
            self.assertIsNone(hud._tip_voice._job)
            self.assertEqual(button.cget("foreground"), "#3E4C63")
            self.assertEqual(hud._tip_voice._text, "桌面语音暂未启用（规划预留）")
            hud.apply_language("en")
            self.assertEqual(hud._tip_voice._text, "Desktop voice disabled (planned)")


if __name__ == "__main__":
    unittest.main()
