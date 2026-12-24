"""Desktop dictation regressions using synthetic, in-memory microphone frames."""

from __future__ import annotations

from array import array
import json
from hashlib import sha256
import math
from pathlib import Path
from queue import Queue
import random
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from core import proc as jarvis_proc
from app.voice import VoiceController

try:
    from app import voice_aliases_private as private_aliases
except ImportError:
    private_aliases = None


class Capture:
    def __init__(self):
        self.opened = Queue()
        self.cancelled = Event()
        self.release_decode = Event()
        self.ticket = 0

    def start_listening(self, on_level):
        self.opened.put(True)
        on_level(0.12)

    def prepare_transcription(self):
        self.ticket += 1
        ticket = self.ticket

        def decode():
            if not self.release_decode.wait(5):
                raise TimeoutError("test decoder timed out")
            return str(ticket)

        return decode

    def cancel(self):
        self.cancelled.set()


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.capture = Capture()
        self.voice = VoiceController(self.capture)
        self.addCleanup(self.voice.close)
        self.addCleanup(self.capture.release_decode.set)
        self.messages = Queue()

    def start(self):
        self.assertTrue(self.voice.start(lambda level: None, self.fail, self.messages.put))
        self.capture.opened.get(timeout=3)
        self.assertEqual(self.voice.state, "recording")

    def stop(self):
        self.assertTrue(self.voice.stop(self.messages.put, self.messages.put))

    def test_queue_capture_while_transcribing(self):
        self.assertEqual(self.voice.state, "idle")
        self.start()
        self.stop()
        self.assertEqual(self.voice.state, "transcribing")
        self.start()
        self.stop()
        self.capture.release_decode.set()
        self.assertEqual([self.messages.get(timeout=3) for _ in range(2)], ["1", "2"])
        self.assertEqual(self.voice.state, "idle")

    def test_cancel_discards_current_capture(self):
        self.start()
        self.assertTrue(self.voice.cancel())
        self.assertTrue(self.capture.cancelled.wait(3))
        self.assertFalse(self.voice.stop(self.messages.put, self.messages.put))
        self.assertEqual(self.capture.ticket, 0)
        self.assertEqual(self.voice.state, "idle")
        self.assertTrue(self.messages.empty())


class InputEditingTests(unittest.TestCase):
    def test_cursor_spacing_and_language_boundaries(self):
        from app.hud_voice import spaced_transcript

        for left, text, right, expected in (
            ("hello", "there", "friend", " there "),
            ("hello ", "there", ".", "there"),
            ("René", "said", "hello", " said "),
            ("请把", "PDF", "发给我", "PDF"),
            ("", "你好。\n", "", "你好。"),
        ):
            with self.subTest(left=left, right=right):
                self.assertEqual(spaced_transcript(left, text, right), expected)

    def test_f9_repeat_and_distinct_press(self):
        from app.hud_voice import f9_press_action

        self.assertEqual(f9_press_action(False, None, 1), "start")
        self.assertEqual(f9_press_action(True, None, 1.04), "repeat")
        self.assertEqual(f9_press_action(True, 1, 1.01), "repeat")
        self.assertEqual(f9_press_action(True, 1, 1.2), "restart")

    def test_idle_imports_do_not_load_audio_runtime(self):
        script = (
            "import sys; import app.hud_voice, app.voice, app.voice_stt, core.voice_assets; "
            "app.voice.VoiceController(); "
            "assert not {'numpy', 'sounddevice', 'sherpa_onnx'}.intersection(sys.modules)"
        )
        proc = jarvis_proc.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
                              capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class SegmenterTests(unittest.TestCase):
    @staticmethod
    def energy(level):
        rng = random.Random(410)
        frame = array("f", (rng.uniform(-level, level) for _ in range(480)))
        return math.sqrt(sum(value * value for value in frame) / len(frame))

    def test_pause_commits_at_510_ms_with_five_frames_padding(self):
        from app.voice_stt import Segmenter

        vad = Segmenter()
        silence, speech = self.energy(0.001), self.energy(0.12)
        commits = []
        levels = [silence] * 20 + [speech] * 11 + [silence] * 20 + [speech] * 15 + [silence] * 17
        for index, rms in enumerate(levels):
            if span := vad.feed(rms):
                commits.append((index + 1, span))
        self.assertEqual(commits, [(48, (15 * 480, 36 * 480)), (83, (46 * 480, 71 * 480))])

    def test_background_drift_short_click_and_continued_speech(self):
        from app.voice_stt import Segmenter

        vad = Segmenter()
        # A rising background crosses the fixed speech RMS by the end of the ramp.
        floor = [self.energy(0.001 + i * 0.00003) for i in range(400)]
        noise, speech = floor[-1], self.energy(0.16)
        for rms in [*floor, *([noise] * 55), *([speech] * 3), *([noise] * 18)]:
            self.assertIsNone(vad.feed(rms))
        self.assertFalse(vad.speech_detected)
        for rms in [*([speech] * 12), *([noise] * 15), *([speech] * 12), *([noise] * 16)]:
            self.assertIsNone(vad.feed(rms))
        self.assertIsNotNone(vad.feed(noise))
        self.assertTrue(vad.speech_detected)

    def test_switching_on_a_quiet_fan_does_not_commit_speech(self):
        from app.voice_stt import Segmenter

        vad = Segmenter()
        ambient = self.energy(0.020)
        for rms in [*([0.001] * 52), *([ambient] * 70), *([0] * 17)]:
            self.assertIsNone(vad.feed(rms))
        self.assertFalse(vad.speech_detected)

    def test_forced_cut_uses_quietest_recent_window_and_keeps_remainder(self):
        from app.voice_stt import Segmenter

        vad = Segmenter()
        loud, soft = self.energy(0.2), self.energy(0.06)
        spans = []
        for i in range(667):
            if span := vad.feed(soft if 577 <= i < 587 else loud):
                spans.append(span)
        self.assertEqual(len(spans), 1)
        start, cut = spans[0]
        self.assertEqual(start, 0)
        self.assertGreaterEqual(cut, 577 * 480)
        self.assertLessEqual(cut, 587 * 480)
        self.assertEqual(vad.open_range, (cut, 667 * 480))
        for _ in range(16):
            self.assertIsNone(vad.feed(0))
        self.assertEqual(vad.feed(0), (cut, 672 * 480))


class StabilityTests(unittest.TestCase):
    def test_lcp_rewrite_and_suppressed_noise(self):
        from app.voice_stt import stable_partial

        self.assertEqual(stable_partial("请打开日历", "请打开邮件。"), ("请打开", "邮件"))
        for hypothesis in ("？……", "a.", "嗯", "...", " "):
            self.assertEqual("".join(stable_partial("", hypothesis)), "")
        self.assertEqual("".join(stable_partial("明确安排", "完全不同。")), "完全不同")

    def test_late_shrink_limits_regression_but_allows_an_early_correction(self):
        from app.voice_stt import stable_partial

        previous = "请把今天下午的会议推迟十分钟"
        self.assertGreaterEqual(len("".join(stable_partial(previous, "请把今天下午"))), len(previous) - 3)
        self.assertEqual("".join(stable_partial(previous, "明天上午")), "明天上午")


class TimedRecognizer:
    """SenseVoice-shaped fixture. Distinct amplitudes label each synthetic sentence."""

    def __init__(self, delay=0):
        self.delay = delay
        self.calls = []
        self.started = Event()
        self.gate = Event()
        self.gate.set()

    def create_stream(self):
        stream = SimpleNamespace(result=SimpleNamespace(text=""))
        stream.accept_waveform = lambda rate, samples: setattr(stream, "samples", samples)
        return stream

    def decode_stream(self, stream):
        samples = stream.samples
        first = any(0.07 < value < 0.09 for value in samples)
        second = any(value > 0.15 for value in samples)
        if not (first or second):
            return  # warmup silence
        self.calls.append((first, second, len(samples)))
        self.started.set()
        if not self.gate.wait(3):
            raise TimeoutError("test did not release fake recognizer")
        if self.delay:
            time.sleep(self.delay)
        if first and second:
            stream.result.text = "Combined final."
        else:
            stream.result.text = "Meet nOvA at 3 PMm." if first else "Next sentence."


class LiveDecodeTests(unittest.TestCase):
    def test_name_is_corrected_in_live_partial_and_final(self):
        model, updates = TimedRecognizer(), Queue()
        decode_stream = model.decode_stream

        def recognize(stream):
            decode_stream(stream)
            if stream.result.text:
                stream.result.text = "嘿 nOvA今天。"

        model.decode_stream = recognize
        provider, callback = self.open_capture(model, lambda *parts: updates.put(parts))
        self.feed(callback, 0.08, 20)
        self.assertEqual(updates.get(timeout=3), ("", "嘿 Nova 今天"))
        self.assertEqual(provider.stop_and_transcribe(), "嘿 Nova 今天。")

    def test_segment_final_join_preserves_language_spacing_and_sentence_marks(self):
        from app.voice_stt import join_transcripts

        for parts, expected in (
            (["你好，", "。明天见"], "你好。明天见。"),
            (["明天出门。", "Please bring notes", "Next meeting?"], "明天出门。 Please bring notes. Next meeting?"),
            (["Ready?", ".Next", ", "], "Ready? Next."),
            (["你好", "明天见，"], "你好。明天见。"),
            (["“好了！”", "。Next."], "“好了！” Next."),
            (["Please ask René", "Émile agrees."], "Please ask René. Émile agrees."),
            (["First.", "然后出门"], "First. 然后出门。"),
            (["Hello", ","], "Hello."),
        ):
            spans = [(i * 100, i * 100 + 50) for i in range(len(parts))]
            with self.subTest(parts=parts):
                self.assertEqual(join_transcripts(parts, spans=spans, final=True), expected)
        # A forced length cut has no silent gap and often falls mid-clause.
        self.assertEqual(join_transcripts(["bring", "the notes"], spans=[(0, 5), (5, 12)], final=True),
                         "bring the notes.")
        self.assertEqual(join_transcripts(["Done.", "new hypo"]), "Done. new hypo")

    def open_capture(self, model, preview, tick=0.09, factory=None):
        from app.voice_stt import LocalSTTProvider

        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("app.voice_stt.LIVE_TICK_SECONDS", tick))
        stream_factory = Mock(return_value=Mock())
        provider = LocalSTTProvider(directory, persona_name="Nova", stream_factory=stream_factory,
                                    recognizer_factory=factory or (lambda: model))
        self.addCleanup(provider.close)
        self.addCleanup(model.gate.set)
        provider.start_capture(lambda level: None, lambda: None, preview)
        return provider, stream_factory.call_args.kwargs["callback"]

    @staticmethod
    def feed(callback, level, blocks):
        block = array("f", [level]) * 480
        for _ in range(blocks):
            callback(block, 480, None, None)

    def test_slow_partial_coalesces_ticks_and_widens_interval(self):
        model = TimedRecognizer(delay=0.065)
        model.gate.clear()
        previews = Queue()
        provider, callback = self.open_capture(model, lambda *parts: previews.put(parts))
        self.feed(callback, 0.08, 24)
        self.assertTrue(model.started.wait(3))
        captured_at_start = model.calls[0][2]
        for _ in range(4):
            self.feed(callback, 0.08, 12)
            time.sleep(0.1)
        self.assertEqual(len(model.calls), 1)
        model.gate.set()
        deadline = time.monotonic() + 3
        while len(model.calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([c[2] for c in model.calls], [captured_at_start, 72 * 480])
        self.assertGreater(provider._capture.live.interval, 0.09)
        self.assertLessEqual(provider._capture.live.interval, 1.2)
        # Growing by only 150 ms must not schedule a third decode at any tick.
        self.feed(callback, 0.08, 5)
        time.sleep(provider._capture.live.interval + 0.10)
        self.assertEqual(len(model.calls), 2)
        _, partial = previews.get(timeout=3)
        self.assertIn("Nova at 3 PM", partial)
        self.assertNotIn("PMm", partial)

    def test_cold_model_first_partial_includes_buffered_audio(self):
        model = TimedRecognizer()
        loading, ready = Event(), Event()

        def build():
            loading.set()
            if not ready.wait(3):
                raise TimeoutError("fixture warmup timed out")
            return model

        previews = Queue()
        provider, callback = self.open_capture(model, lambda *parts: previews.put(parts), factory=build)
        self.addCleanup(ready.set)
        self.feed(callback, 0.08, 20)
        self.assertTrue(loading.wait(3))
        self.assertFalse(provider.model_ready)
        self.feed(callback, 0.08, 26)
        ready.set()
        previews.get(timeout=3)
        self.assertTrue(provider.model_ready)
        self.assertEqual(model.calls, [(True, False, 46 * 480)])

    def test_cold_first_publication_includes_both_frozen_sentence_and_open_tail(self):
        for supports_batch in (True, False):
            with self.subTest(supports_batch=supports_batch):
                model, updates = TimedRecognizer(), Queue()
                loading, ready = Event(), Event()

                def build():
                    loading.set()
                    if not ready.wait(3):
                        raise TimeoutError("fixture warmup timed out")
                    return model

                batches = []
                if supports_batch:
                    def decode_batch(streams):
                        batches.append(len(streams))
                        for stream in streams:
                            model.decode_stream(stream)
                    model.decode_streams = decode_batch

                provider, callback = self.open_capture(model, lambda *parts: updates.put(parts), factory=build)
                self.addCleanup(ready.set)
                self.assertTrue(loading.wait(3))
                self.feed(callback, 0.08, 20)
                self.feed(callback, 0, 17)
                self.feed(callback, 0.16, 22)
                ready.set()
                self.assertEqual(updates.get(timeout=3), ("Meet Nova at 3 PM.", "Next sentence"))
                self.assertEqual(model.calls, [(True, False, 25 * 480), (False, True, 27 * 480)])
                self.assertEqual(batches, [2] if supports_batch else [])
                self.assertEqual(provider.stop_and_transcribe(), "Combined final.")

    def test_whole_take_through_eight_seconds_then_frozen_segments(self):
        for extra, expected in [(-1, "Combined final."), (0, "Combined final."),
                                (1, "Meet Nova at 3 PM. Next sentence.")]:
            with self.subTest(extra=extra):
                model = TimedRecognizer()
                committed = Event()

                def observe(frozen, tail):
                    if frozen == "Meet Nova at 3 PM.":
                        committed.set()

                provider, callback = self.open_capture(model, observe)
                self.feed(callback, 0.08, 20)
                self.feed(callback, 0, 17)
                self.assertTrue(committed.wait(3))
                before_tail = list(model.calls)
                self.feed(callback, 0, 209)
                self.feed(callback, 0.16, 20)
                # 266 blocks plus 320 samples is exactly 8 seconds at 16 kHz.
                callback(array("f", [0.16]) * (320 + extra), 320 + extra, None, None)
                self.assertEqual(provider.stop_and_transcribe(), expected)
                self.assertEqual(before_tail.count((True, False, 25 * 480)), 1)
                calls_after_commit = model.calls[len(before_tail):]
                self.assertFalse(any(first and not second for first, second, size in calls_after_commit))
                full_passes = [size for first, second, size in model.calls if first and second]
                self.assertEqual(full_passes, [] if extra > 0 else [128_000 + extra])

    def test_identical_preview_and_commit_span_reuses_punctuated_decode(self):
        model, updates = TimedRecognizer(), Queue()
        _, callback = self.open_capture(model, lambda *parts: updates.put(parts), tick=0.2)
        padded = array("f", [0.08]) * (20 * 480) + array("f", [0]) * (5 * 480)
        callback(padded, len(padded), None, None)  # The first snapshot contains the complete post-roll.
        self.assertEqual(updates.get(timeout=3), ("", "Meet Nova at 3 PM"))
        self.feed(callback, 0, 12)
        self.assertEqual(updates.get(timeout=3), ("Meet Nova at 3 PM.", ""))
        self.assertEqual(model.calls, [(True, False, 25 * 480)])

    def test_long_recording_retains_short_open_answer_at_release(self):
        model, frozen = TimedRecognizer(), Event()
        provider, callback = self.open_capture(model, lambda committed, partial: frozen.set() if committed else None)
        self.feed(callback, 0.08, 20)
        self.feed(callback, 0, 820)
        self.assertTrue(frozen.wait(3))
        calls_before_tail = len(model.calls)
        self.feed(callback, 0.16, 4)  # 120 ms, below the threshold for live preview.
        self.assertEqual(provider.stop_and_transcribe(), "Meet Nova at 3 PM. Next sentence.")
        self.assertEqual(model.calls[calls_before_tail:], [(False, True, 9 * 480)])


class HudPreviewTests(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
        except ImportError:
            self.skipTest("Tk unavailable")
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        from app.hud_theme import HUD_THEMES
        from app.hud_voice import HudVoice

        self.addCleanup(root.destroy)
        root.withdraw()
        entry = self.entry = tk.Text(root, undo=True)
        entry.insert("1.0", "前文😀\nleftright\n后文")
        entry.mark_set("insert", "2.4")
        self.original = entry.get("1.0", "end-1c")
        self.voice = Mock(spec=VoiceController)
        self.voice.is_ready = True
        hud = SimpleNamespace(root=root, input_text=entry, voice=self.voice, _ui_lang="zh-CN",
                              THEME=HUD_THEMES["sovereign"], _quitting=False, _placeholder_active=False,
                              trigger_voice=lambda: self.ui.toggle(), _clear_placeholder=Mock(),
                              _post_ui=lambda fn, *args: fn(*args))
        self.ui = HudVoice(hud, root)
        self.addCleanup(self.ui.close)
        self.root = root

    def update_preview(self, committed, partial):
        call = self.voice.start.call_args
        call.args[0](0.1)
        call.kwargs["on_preview"](committed, partial)
        self.root.after(220, self.root.quit)
        self.root.mainloop()

    def test_voice_repair_requires_explicit_consent_and_idle_capture(self):
        self.assertTrue(self.ui.button.bind("<Button-3>"))
        with patch("app.hud_voice.messagebox.askyesno", side_effect=[False, True]) as confirm, \
             patch.object(self.ui, "_install") as install:
            self.ui.repair()
            install.assert_not_called()
            self.assertFalse(self.ui.dialog_open)
            self.ui.repair()
            install.assert_called_once()
            self.ui.toggle()
            self.ui.repair()
            self.assertEqual(confirm.call_count, 2)
            self.voice.start.assert_called_once()
            self.voice.stop.assert_not_called()

    def test_partial_install_preserves_voice_without_claiming_decoder_ready(self):
        with patch.object(self.ui, "_notice") as notice:
            self.ui._installed("voice_no_codec", None)
        notice.assert_called_once_with("voice_no_codec")
        self.voice.warm_up.assert_called_once()

    def test_inline_preview_edit_guard_and_final_replacement(self):
        self.ui.toggle()
        self.update_preview("Meet.", "tomorrow")
        self.assertEqual(self.entry.get("voice_start", "voice_end").strip(), "Meet. tomorrow")
        self.assertEqual(self.entry.mark_gravity("voice_start"), "left")
        self.assertEqual(self.entry.mark_gravity("voice_end"), "right")
        self.assertEqual(self.entry.cget("state"), "disabled")
        self.assertTrue(self.entry.tag_ranges("voice_committed"))
        self.assertTrue(self.entry.tag_ranges("voice_partial"))
        self.entry.tag_add("sel", "1.0", "2.2")
        self.entry.event_generate("<<Clear>>")
        self.assertEqual(self.entry.get("1.0", "voice_start"), "前文😀\nleft")
        self.assertEqual(self.entry.get("voice_end", "end-1c"), "right\n后文")
        self.ui.toggle()
        finish, _ = self.voice.stop.call_args.args
        finish("Revised words")
        expected = self.original.replace("leftright", "left Revised words right")
        self.assertEqual(self.entry.get("1.0", "end-1c"), expected)
        self.assertEqual(self.entry.get("insert", "end-1c"), "right\n后文")
        self.root.after(300, self.root.quit)
        self.root.mainloop()
        self.assertFalse(any(self.entry.tag_ranges(tag) for tag in self.entry.tag_names()
                             if tag.startswith("voice_")))
        self.entry.edit_undo()
        self.assertEqual(self.entry.get("1.0", "end-1c"), self.original)
        self.entry.edit_redo()
        self.entry.insert("insert", "!")
        self.assertEqual(self.entry.get("1.0", "end-1c"), expected.replace("right", "!right"))

    def test_escape_in_recording_and_final_restores_original_cursor(self):
        for after_release in (False, True):
            with self.subTest(after_release=after_release):
                self.ui.toggle()
                self.update_preview("", "temporary words")
                self.entry.mark_set("insert", "1.0")
                if after_release:
                    self.ui.toggle()
                self.assertTrue(self.ui.cancel())
                if after_release:
                    self.voice.stop.call_args.args[0]("late result")
                self.assertEqual(self.entry.get("1.0", "end-1c"), self.original)
                self.assertEqual(self.entry.index("insert"), "2.4")

    def test_focus_loss_finalizes_empty_and_rapid_repress_waits_for_insert(self):
        self.ui.press()
        with patch.object(self.root, "focus_displayof", return_value=None):
            self.ui._check_focus()
        self.voice.stop.assert_called_once()
        self.ui.press()
        self.ui.press()
        self.voice.start.assert_called_once()
        seen_at_start = []
        self.voice.start.side_effect = lambda *args, **kw: seen_at_start.append(
            self.entry.get("1.0", "end-1c")
        ) or True
        self.voice.stop.call_args.args[0]("first")
        self.assertEqual(seen_at_start, [self.original.replace("leftright", "left first right")])
        self.update_preview("", "empty candidate")
        self.ui._end_hold()
        self.voice.stop.call_args.args[0]("")
        self.assertEqual(self.entry.get("1.0", "end-1c"), seen_at_start[0])
        self.assertEqual(self.ui.notice_key, "voice_empty")

    def test_warming_then_one_silence_hint_and_minimize_finalizes(self):
        self.ui.toggle()
        self.ui.started = 100.0
        self.voice.model_ready = self.voice.speech_detected = False
        with patch("app.hud_voice.time.monotonic", return_value=101) as clock:
            self.ui.refresh()
            self.assertEqual(self.ui.status, "正在准备识别…")
            self.voice.model_ready = True
            for now, expected in [(102.9, "聆听中"), (103.1, "请开始说话"), (106.0, "聆听中"), (110.0, "聆听中")]:
                clock.return_value = now
                self.ui.refresh()
                self.assertEqual(self.ui.status, expected)
        self.ui.started = time.monotonic()
        self.root.deiconify()
        self.root.update()
        # The next meter tick observes the mapped root. A native minimize or
        # withdraw is picked up on Tk's own event loop.
        self.root.after(100, self.root.quit)
        self.root.mainloop()
        self.voice.stop.assert_not_called()
        self.root.withdraw()
        self.root.after(100, self.root.quit)
        self.root.mainloop()
        self.voice.stop.assert_called_once()
        self.assertEqual(self.ui.status, "识别中…")
        self.voice.stop.call_args.args[0]("已保存")
        self.assertEqual(self.entry.get("1.0", "end-1c"), self.original.replace("leftright", "left已保存right"))


class EngineTests(unittest.TestCase):
    def setUp(self):
        from app.voice_stt import LocalSTTProvider

        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.stream = Mock()
        self.input = Mock(return_value=self.stream)
        self.model = Mock()
        self.model.create_stream.return_value.result.text = " hello "
        self.factory = Mock(return_value=self.model)
        self.provider = LocalSTTProvider(self.root, stream_factory=self.input, recognizer_factory=self.factory)
        self.addCleanup(self.provider.close)

    def record(self, *, ended=lambda: None):
        level = Mock()
        self.provider.start_capture(level, ended)
        kwargs = self.input.call_args.kwargs
        self.assertEqual((kwargs["samplerate"], kwargs["channels"], kwargs["dtype"], kwargs["blocksize"]),
                         (16000, 1, "float32", 480))
        return kwargs["callback"]

    def test_silence_and_subthreshold_speech(self):
        for amplitude, blocks in ((0.001, 15), (0.1, 9)):
            with self.subTest(amplitude=amplitude):
                callback = self.record()
                for _ in range(blocks):
                    callback(array("f", [amplitude]) * 480, 480, None, None)
                self.assertEqual(self.provider.stop_and_transcribe(), "")
        self.model.decode_stream.assert_not_called()

    def test_bounded_capture_auto_stops_and_preserves_partial_audio(self):
        from app import voice_stt

        ended = Mock()
        with patch.object(voice_stt, "MAX_RECORD_SECONDS", 1):
            callback = self.record(ended=ended)
            block = array("f", [0.1]) * 480
            for _ in range(40):
                callback(block, 480, None, None)
            ended.assert_called_once_with()
            self.assertEqual(self.provider.stop_and_transcribe(), "hello")
        stream = self.model.create_stream.return_value
        self.assertEqual([len(call.args[1]) for call in stream.accept_waveform.call_args_list], [8000, 16000])
        self.stream.close.assert_called_once()

    def test_disconnected_microphone_retains_speech(self):
        ended = Mock()
        callback = self.record(ended=ended)
        for _ in range(11):
            callback(array("f", [0.25]) * 480, 480, None, None)
        self.input.call_args.kwargs["finished_callback"]()
        ended.assert_called_once_with()
        decode = self.provider.prepare_transcription()
        self.assertEqual(decode(), "hello")
        self.assertEqual(decode.capture_error.code, "device")

    def test_quietest_window_and_no_lost_samples(self):
        from app.voice_stt import split_chunks

        audio = array("f", [1]) * 5700
        for start in [2000, 4000]:
            audio[start:start + 30] = array("f", [0]) * 30
        chunks = list(split_chunks(audio, sample_rate=100))
        self.assertEqual([len(chunk) for chunk in chunks], [2015, 2000, 1685])
        self.assertEqual(sum(chunks, array("f")), audio)

    def test_keepalive_reuses_then_reloads_recognizer(self):
        from app.voice_stt import LocalSTTProvider

        released = Event()
        provider = LocalSTTProvider(self.root, recognizer_factory=self.factory, idle_timeout=0.1)
        self.addCleanup(provider.close)
        with patch("app.voice_stt.gc.collect", side_effect=released.set):
            provider.warm_up()
            provider.warm_up()
            self.factory.assert_called_once()
            self.assertTrue(released.wait(3))
            provider.warm_up()
            self.assertEqual(self.factory.call_count, 2)

    def test_persona_corrections_whole_tokens_and_invalid_file(self):
        from app.voice_stt import apply_corrections, load_corrections

        defaults = load_corrections(self.root, "Nova")
        self.assertEqual(apply_corrections("请叫nOvA", defaults), "请叫Nova")
        path = self.root / "voice_corrections.json"
        # A previously seeded or explicitly customized persona alias is retained.
        saved = {"Al": "Alice", "星航": "Nova", "noVA": "Chief", "Nova": "Nova", "US": "USA", "OK": "OK"}
        path.write_text(json.dumps(saved), encoding="utf-8")
        merged = load_corrections(self.root, "Nova")
        self.assertTrue(saved.items() <= json.loads(path.read_text(encoding="utf-8")).items())
        self.assertEqual(apply_corrections("Al met Alan, US vs us ok", merged), "Alice met Alan, USA vs us ok")
        self.assertEqual(apply_corrections("星航叫NOVA、Nova", merged), "Nova叫Chief、Chief")
        path.write_text("{oops", encoding="utf-8")
        with self.assertLogs("app.voice_stt", "WARNING"):
            self.assertEqual(load_corrections(self.root, "Nova"), defaults)
        self.assertEqual(path.read_text(encoding="utf-8"), "{oops")

    def test_acronyms_are_exact_but_active_names_and_lowercase_aliases_fold(self):
        from app.voice_stt import apply_corrections, load_corrections

        path = self.root / "voice_corrections.json"
        path.write_text(json.dumps({"ID": "identifier", "custom": "mine"}), encoding="utf-8")
        mapping = load_corrections(self.root, "HAL")
        self.assertEqual(apply_corrections("id ID Id CUSTOM hal", mapping), "id identifier Id mine HAL")

    def test_name_boundaries_and_existing_spacing(self):
        from app.voice_stt import apply_corrections, load_corrections

        path = self.root / "voice_corrections.json"
        path.write_text(json.dumps({"星航": "Nova"}), encoding="utf-8")
        mapping = load_corrections(self.root, "Nova")
        for raw, expected in (
            ("nova帮我打开邮箱。", "Nova帮我打开邮箱。"),
            ("请星航查看", "请Nova查看"),
            ("把这个PDF发给NOVA。", "把这个PDF发给Nova。"),
            ("嘿 星航今天", "嘿 Nova 今天"), ("嘿nOvA 今天", "嘿 Nova 今天"),
            ("nova2 Novason énova nova_1 星空", "nova2 Novason énova nova_1 星空"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(apply_corrections(raw, mapping), expected)

    @unittest.skipUnless(private_aliases is not None, "private dictation aliases unavailable")
    def test_private_brand_seeds_and_overrides(self):
        from app.voice_stt import apply_corrections, load_corrections

        mapping = load_corrections(self.root, "Nova")
        self.assertTrue(private_aliases.BRAND_ALIASES)
        for alias, canonical in private_aliases.BRAND_ALIASES.items():
            with self.subTest(alias=alias):
                self.assertEqual(apply_corrections(f"请{alias.swapcase()}查看", mapping), f"请{canonical}查看")
                if alias.isascii():
                    override = {alias.swapcase(): "Captain"}
                    for table in (override, {**mapping, **override}):
                        self.assertEqual(apply_corrections(alias.lower(), table), "Captain")

    def test_corrections_refresh_from_paired_names_without_overwriting_edits(self):
        from app.voice_stt import load_corrections

        peers = self.root / "memory" / "peers.json"
        peers.parent.mkdir()
        records = {"one": {"agent_name": "Atlas", "owner_alias": "Mira"}}
        peers.write_text(json.dumps(records), encoding="utf-8")
        initial = load_corrections(self.root, "Nova")
        self.assertEqual((initial["Nova"], initial["Atlas"]), ("Nova", "Atlas"))
        self.assertNotIn("Mira", initial)

        path = self.root / "voice_corrections.json"
        self.assertFalse(path.exists())
        custom = {"别名": "客户", "custom": "mine"}
        path.write_text(json.dumps(custom), encoding="utf-8")
        records["two"] = {"agent_name": "Mira"}
        peers.write_text(json.dumps(records), encoding="utf-8")
        current_name = "Nova"
        self.provider.persona_name = lambda: current_name
        self.model.create_stream.return_value.result.text = "请mIrA、别名和custom来"
        sample = array("f", [0.1]) * 480
        self.assertEqual(self.provider.transcribe(sample), "请Mira、客户和mine来")
        merged = load_corrections(self.root, current_name)
        self.assertEqual(merged["Mira"], "Mira")
        self.assertEqual(merged["别名"], "客户")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), custom)
        current_name = "Jules"
        custom["Mira"] = "客人"
        path.write_text(json.dumps(custom), encoding="utf-8")
        self.assertEqual(self.provider.transcribe(sample), "请客人、客户和mine来")
        self.assertIn("Jules", load_corrections(self.root, current_name))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), custom)

    @patch("app.voice_stt._NAME_HOMOPHONES", {"星桥": ("星乔", "新桥")})
    def test_private_homophones_require_a_matching_persona_or_peer(self):
        from app.voice_stt import _NAME_HOMOPHONES, load_corrections

        for name, aliases in _NAME_HOMOPHONES.items():
            with self.subTest(name=name), TemporaryDirectory() as directory:
                root = Path(directory)
                peers = root / "memory" / "peers.json"
                peers.parent.mkdir()
                peers.write_text(json.dumps({"one": {"agent_name": "Mira", "owner_alias": name}}), encoding="utf-8")
                initial = load_corrections(root, "Nova")
                self.assertTrue(set(aliases).isdisjoint(initial))
                mapping = load_corrections(root, name)
                self.assertEqual({mapping[alias] for alias in aliases}, {name})

                custom = aliases[0]
                (root / "voice_corrections.json").write_text(json.dumps({custom: "客户"}), encoding="utf-8")
                peers.write_text(json.dumps({"one": {"agent_name": name}}), encoding="utf-8")
                merged = load_corrections(root, "Nova")
                self.assertEqual(merged[name], name)
                for alias in aliases:
                    self.assertEqual(merged[alias], "客户" if alias == custom else name)

    def test_english_itn_time_suffix(self):
        from app.voice_stt import normalize_english_time

        for original, expected in (
            ("3 PMm", "3 PM"), ("10 amm", "10 AM"), ("at 3 PM", "at 3 PM"),
            ("at 9a.m.", "at 9 AM."), ("log123 PMm or 3 amps", "log123 PMm or 3 amps"),
        ):
            with self.subTest(original=original):
                self.assertEqual(normalize_english_time(original), expected)
        self.model.create_stream.return_value.result.text = "Meet at 3 PMm."
        self.assertEqual(self.provider.transcribe(array("f", [0.1]) * 480), "Meet at 3 PM.")


class AssetTests(unittest.TestCase):
    def test_status_cleans_stale_voice_staging_and_preserves_installed_files(self):
        from core import voice_assets as assets

        root = Path(self.enterContext(TemporaryDirectory()))
        deps, model = assets._deps(root), assets.model_dir(root)
        deps.mkdir(parents=True)
        model.mkdir(parents=True)
        for stage in (deps.with_suffix(".installing"), deps.parent / ".voice-abcdefgh", model.with_suffix(".installing")):
            stage.mkdir()
            (stage / "wheel").touch()
        for name in ("release.tar.bz2", "release.tar.bz2.part", "model.int8.onnx.extract", "tokens.txt.part"):
            (model / name).touch()
        (model / "tokens.txt").touch()
        (deps / "installed.py").touch()
        (root / "unrelated.part").touch()

        assets.status(root)
        self.assertEqual(list(deps.parent.iterdir()), [deps])
        self.assertEqual(list(model.iterdir()), [model / "tokens.txt"])
        self.assertFalse(model.with_suffix(".installing").exists())
        self.assertTrue((deps / "installed.py").is_file())
        self.assertTrue((root / "unrelated.part").is_file())

    def test_install_cleans_stale_and_current_work_on_all_exits(self):
        from core import voice_assets as assets

        for failure in (None, RuntimeError("install failed"), assets.InstallCancelled()):
            with self.subTest(failure=failure), TemporaryDirectory() as tmp:
                root = Path(tmp)
                stage = assets._deps(root).with_suffix(".installing")
                stage.mkdir(parents=True)
                model = assets.model_dir(root)
                model.mkdir(parents=True)
                archive = model / "release.tar.bz2.part"
                archive.touch()

                def download(directory, cancel, report):
                    self.assertFalse(stage.exists())
                    self.assertFalse(archive.exists())
                    archive.touch()
                    stage.mkdir()
                    (stage / "wheel").touch()
                    (directory / "tokens.txt.extract").touch()
                    if failure:
                        raise failure
                    for name in assets.FILES:
                        (directory / name).touch()

                with patch.object(assets, "_install_deps"), patch.object(assets, "_install_optional_codec"), \
                     patch.object(assets, "_from_archive", download):
                    if failure:
                        with self.assertRaises(type(failure)):
                            assets.install(root)
                    else:
                        assets.install(root)
                        self.assertTrue(all((model / name).exists() for name in assets.FILES))
                self.assertFalse(stage.exists())
                self.assertFalse(archive.exists())
                self.assertFalse((model / "tokens.txt.extract").exists())

    def test_status_waits_for_installer_before_sweeping(self):
        from concurrent.futures import ThreadPoolExecutor
        from core import voice_assets as assets

        root = Path(self.enterContext(TemporaryDirectory()))
        stage = assets._deps(root).with_suffix(".installing")
        pending = Event()
        acquire = assets.managed_tool_update

        def status_lock(data_dir):
            pending.set()
            return acquire(data_dir)

        with ThreadPoolExecutor(1) as executor:
            with acquire(root), patch.object(assets, "managed_tool_update", status_lock):
                stage.mkdir(parents=True)
                work = executor.submit(assets.status, root)
                self.assertTrue(pending.wait(2))
                self.assertTrue(stage.is_dir())
            work.result(timeout=3)
        self.assertFalse(stage.exists())

    def test_importable_dependencies_skip_pip_and_survive_uninstall(self):
        from core import voice_assets as assets

        root = Path(self.enterContext(TemporaryDirectory()))
        external = root / "external"
        external.mkdir()
        for name in assets.PACKAGES:
            (external / (name + ".py")).write_text("", encoding="utf-8")
        self.enterContext(patch.object(sys, "path", [str(external), *sys.path]))
        (external / "imageio_ffmpeg.py").write_text("", encoding="utf-8")
        model_dir = assets.model_dir(root)
        model_dir.mkdir(parents=True)
        files = {}
        for name in assets.FILES:
            raw = name.encode("utf-8")
            (model_dir / name).write_bytes(raw)
            files[name] = (len(raw), sha256(raw).hexdigest())
        self.enterContext(patch.object(assets, "FILES", files))
        with patch.object(assets, "_run", wraps=assets._run) as run, patch.object(assets, "urlopen") as network:
            self.assertTrue(assets.install(root)["ready"])
            self.assertFalse(any("pip" in call.args[0] for call in run.call_args_list))
            network.assert_not_called()
        self.assertFalse((root / "toolchain" / "python" / "voice").exists())
        manifest = root / "toolchain" / "manifest.json"
        self.assertIn("voice-sensevoice", json.loads(manifest.read_text(encoding="utf-8"))["tools"])
        self.assertFalse(assets.uninstall(root)["ready"])
        self.assertFalse(model_dir.exists())
        self.assertTrue(all((external / (name + ".py")).is_file() for name in assets.PACKAGES))
        self.assertNotIn("voice-sensevoice", json.loads(manifest.read_text(encoding="utf-8"))["tools"])
