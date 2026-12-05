"""Exercise the recording equalizer in a real Tk canvas with synthetic RMS."""

import math
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class VoiceMeterTests(unittest.TestCase):
    def test_rounded_bars_track_voice_and_breathe_between_phrases(self):
        try:
            import tkinter as tk
            root = tk.Tk()
        except (ImportError, RuntimeError) as exc:
            self.skipTest(str(exc))
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        root.withdraw()
        from app.hud_theme import HUD_THEMES
        from app.hud_voice import HudVoice
        from app.voice import VoiceController

        voice = Mock(spec=VoiceController)
        hud = SimpleNamespace(root=root, input_text=tk.Text(root), voice=voice,
                              THEME=HUD_THEMES["standard"], _ui_lang="en", _quitting=False,
                              trigger_voice=Mock(), _placeholder_active=False, _clear_placeholder=Mock())
        ui = HudVoice(hud, root)
        self.addCleanup(ui.close)
        with patch("app.hud_voice.time.monotonic", return_value=0) as clock:
            ui.toggle()
            level_callback = voice.start.call_args.args[0]
            bars = ui.meter.find_all()
            self.assertEqual(len(bars), 7)

            def frame(now, rms):
                root.after_cancel(ui.tick_job)
                ui.tick_job = None
                level_callback(rms)
                clock.return_value = now
                with patch.object(root, "after", wraps=root.after) as schedule:
                    ui._level_tick()
                    delay, callback = schedule.call_args.args
                    self.assertEqual(callback, ui._next_tick)
                    self.assertTrue(1 <= delay <= 34)
                coords = [ui.meter.coords(item) for item in bars]
                for x1, top, x2, bottom in coords:
                    self.assertEqual(x1, x2)
                    self.assertAlmostEqual((top + bottom) / 2, 10.5)
                self.assertEqual(ui.meter.find_all(), bars)
                return [bottom - top for _, top, _, bottom in coords], delay

            idle, delay = frame(0.047, 0)
            self.assertEqual(delay, 20)  # Recover a late Windows timer on the next frame.
            self.assertTrue(all(0 < span < 4 for span in idle))
            rest, delay = frame(1, 0)
            self.assertEqual(delay, 33)  # A long stall skips all missed frames.
            self.assertNotEqual(idle, rest)
            loud, _ = frame(1.040, 0.20)
            self.assertAlmostEqual(ui.level, 1 - math.exp(-1))
            self.assertGreater(loud[3], max(loud[0], loud[-1]))
            self.assertNotEqual(loud[0], loud[-1])
            self.assertGreater(min(loud), max(idle))
            frame(1.220, 0)
            self.assertAlmostEqual(ui.level, (1 - math.exp(-1)) * math.exp(-1))
            for theme in ("standard", "sovereign"):
                hud.THEME = HUD_THEMES[theme]
                ui.refresh()
                for item in bars:
                    self.assertEqual(ui.meter.itemcget(item, "fill"), hud.THEME["accent"])
                    self.assertEqual(ui.meter.itemcget(item, "capstyle"), "round")
            ui.toggle()
            self.assertIsNone(ui.tick_job)
            self.assertFalse(ui.meter.winfo_manager())
            ui.cancel()
