from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from app.hud_status_voice import StatusVoice, configured_title
from app.voice import VoiceController


class StatusVoiceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.muted = False
        self.title = ""
        self.lang = "zh-CN"
        self.provider = Mock(available=True, speaking=False)
        self.voice = VoiceController(tts=self.provider)
        self.voice.tts_enabled = True
        self.engine = StatusVoice(
            self.voice, lang=lambda: self.lang, muted=lambda: self.muted,
            clock=lambda: self.now, owner_title=lambda: self.title,
        )

    def test_request_wait_is_once_and_only_while_running(self):
        self.assertFalse(self.engine.enabled)
        self.engine.enabled = True
        self.engine.request_started("first")
        self.engine.request_started("early")
        self.now += 9.999
        self.engine.tick()
        self.provider.speak.assert_not_called()
        self.engine.request_finished("early")
        self.now += .001
        self.engine.tick()
        self.provider.speak.assert_called_once_with("稍等，这可能要花一点时间。")
        self.now += 60
        self.engine.tick()
        self.assertEqual(self.provider.speak.call_count, 1)

    def test_background_only_when_unwatched_and_cooldown_applies_by_kind(self):
        self.engine.enabled = True
        self.title = "Lin"
        self.lang = "en"
        self.engine.task_finished("Visible task", watching=True)
        self.engine.tick()
        self.provider.speak.assert_not_called()
        self.engine.task_finished("A" * 20, watching=False)
        self.engine.tick()
        first = self.provider.speak.call_args.args[0]
        self.assertEqual(first, "Lin, The task ‘" + "A" * 15 + "…’ is complete. Please review it when you have a moment.")
        self.engine.task_finished(watching=False)
        self.engine.peer_received(high_priority=False)
        self.engine.peer_received(high_priority=True)
        self.now += 1
        self.engine.tick()
        self.assertEqual(self.provider.speak.call_args.args[0], "Lin, A high-priority message has arrived.")
        self.now += 43
        self.engine.tick()
        self.assertEqual(self.provider.speak.call_count, 2)
        self.now += 1
        self.engine.tick()
        self.assertEqual(self.provider.speak.call_args.args[0], "Lin, The background task is complete. Please review it when you have a moment.")

    def test_expired_and_queued_pending_requests_are_discarded(self):
        self.engine.enabled = True
        self.engine.task_finished("Expired", watching=False, created=self.now - 61)
        self.engine.tick()
        self.provider.speak.assert_not_called()
        self.engine.request_started("shorter")
        self.now += 10
        self.engine.tick()
        self.engine.request_started("queued")
        self.now += 10
        self.engine.tick()
        self.engine.request_finished("queued")
        self.now += 45
        self.engine.tick()
        self.assertEqual(self.provider.speak.call_count, 1)
        self.provider.speaking = True
        self.engine.task_finished("Expires while waiting", watching=False)
        self.now += 61
        self.provider.speaking = False
        self.engine.tick()
        self.assertEqual(self.provider.speak.call_count, 1)

    def test_dnd_fullscreen_dictation_and_missing_tts_discard_without_replay(self):
        self.engine.enabled = True
        self.engine.peer_received(high_priority=True)
        self.engine.tick()
        self.muted = True
        self.engine.tick()
        self.provider.stop.assert_called_once()
        self.provider.speak.reset_mock()
        for gate in ("fullscreen_or_dnd", "listening", "tts_disabled", "no_provider"):
            with self.subTest(gate=gate):
                self.muted = gate == "fullscreen_or_dnd"
                self.voice.tts_enabled = gate != "tts_disabled"
                self.provider.available = gate != "no_provider"
                with patch.object(VoiceController, "listening", gate == "listening"):
                    self.engine.request_started(gate)
                    self.engine.task_finished("Suppressed", watching=False)
                    self.now += 10
                    self.engine.tick()
                self.muted = False
                self.voice.tts_enabled = True
                self.provider.available = True
                self.now += 1
                self.engine.tick()
                self.provider.speak.assert_not_called()

    def test_missing_title_does_not_use_identity_defaults(self):
        with patch("app.hud_status_voice.get_agent_profile", return_value={}), \
             patch("app.hud_status_voice.get_owner_title") as getter:
            self.assertEqual(configured_title(), "")
            getter.assert_not_called()
        with patch("app.hud_status_voice.get_agent_profile", return_value={"instance_id": "instance"}), \
             patch("app.hud_status_voice.get_owner_title", return_value="Lin"):
            self.assertEqual(configured_title(), "Lin")
