"""In-memory 16 kHz microphone capture and offline SenseVoice decoding."""

from __future__ import annotations

import asyncio
from array import array
from collections import deque
from collections.abc import Callable, Iterator
import gc
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import wave

try:
    from app.voice_aliases_private import BRAND_ALIASES as _BRAND_ALIASES
    from app.voice_aliases_private import NAME_HOMOPHONES as _NAME_HOMOPHONES
except ImportError:
    _BRAND_ALIASES = {}
    _NAME_HOMOPHONES = {}

SAMPLE_RATE = 16_000
BLOCK_FRAMES = 480
MAX_RECORD_SECONDS = 60
MIN_SPEECH_SECONDS = 0.3
SPEECH_RMS = 0.004
IDLE_TIMEOUT_SECONDS = 600
LIVE_TICK_SECONDS = 0.6
FULL_PASS_SECONDS = 8
_LOG = logging.getLogger(__name__)
_TIME_SUFFIX = re.compile(r"\b(\d{1,2})\s?([AaPp])\.?\s?[Mm]+\b")
_FOLDED_BRAND_NAMES = frozenset(key.casefold() for key in _BRAND_ALIASES if key.isascii())
_HAN_ON_LEFT = re.compile(r"[\u3400-\u9fff] +$")
_HAN_ON_RIGHT = re.compile(r" +[\u3400-\u9fff]")


class _VoiceCorrections(dict):
    """Preserve the editable dictionary and identify its case-insensitive name rows."""

    def __init__(self, entries, folded_names):
        super().__init__(entries)
        self.folded_names = folded_names


class VoiceError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _mic_error(exc: Exception) -> VoiceError:
    message = str(exc)
    denied = isinstance(exc, PermissionError) or any(term in message.lower() for term in (
        "permission", "access denied", "access is denied", "e_accessdenied", "0x80070005",
        "-2147024891", "拒绝访问", "权限",
    ))
    # Windows sometimes wraps denied microphone access in a generic host error.
    if not denied and os.name == "nt":
        import winreg

        key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
        for hive, subkey in [(winreg.HKEY_CURRENT_USER, key + r"\NonPackaged"),
                             (winreg.HKEY_CURRENT_USER, key), (winreg.HKEY_LOCAL_MACHINE, key)]:
            try:
                with winreg.OpenKey(hive, subkey) as handle:
                    if winreg.QueryValueEx(handle, "Value")[0] == "Deny":
                        denied = True
                        break
            except OSError:
                pass
    return VoiceError("permission" if denied else "device", message)


def load_corrections(data_dir: Path, persona_name: str | None = None) -> dict[str, str]:
    from core.file_store import file_lock, read_json, write_json
    from core.identity import get_agent_display_name, list_peer_agent_names
    from core.paths import require_plain_path

    name = (persona_name or "").strip() or get_agent_display_name(data_dir)
    try:
        names = [name, *list_peer_agent_names(data_dir)]
    except (OSError, ValueError, AttributeError):
        _LOG.warning("Could not refresh peer names for dictation")
        names = [name]
    seeds = dict(_BRAND_ALIASES)
    for canonical in names:
        seeds.setdefault(canonical, canonical)
    for canonical in names:
        for alias in _NAME_HOMOPHONES.get(canonical, ()):
            seeds.setdefault(alias, canonical)
    folded_names = {key.casefold() for key in seeds if any(_latin_edge(ch) for ch in key)}
    try:
        path = require_plain_path(Path(data_dir) / "voice_corrections.json")
        with file_lock(require_plain_path(path.with_suffix(".lock.tmp"))):
            mapping = read_json(path, {})
            if not all(key.strip() and isinstance(value, str) for key, value in mapping.items()):
                raise ValueError
            # A differently cased spelling already in the file can be a user override.
            present = {key.casefold() for key in mapping}
            refreshed = {key: value for key, value in seeds.items() if key.casefold() not in present} | mapping
            if refreshed != mapping:
                write_json(path, refreshed)
            return _VoiceCorrections(refreshed, folded_names)
    except (OSError, ValueError):
        _LOG.warning("Ignoring unreadable or invalid voice_corrections.json")
        return {}


def normalize_english_time(text: str) -> str:
    return _TIME_SUFFIX.sub(lambda m: f"{m[1]} {m[2].upper()}M", text)


def _latin_word(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch == "_")


def apply_corrections(text: str, mapping: dict[str, str]) -> str:
    """Match complete Latin words and complete CJK character-token sequences in one pass."""
    if not mapping:
        return text
    folded_names = getattr(mapping, "folded_names", _FOLDED_BRAND_NAMES)
    folded = {}
    for key, value in mapping.items():
        name = key.casefold()
        if name in folded_names:
            if key == value or _BRAND_ALIASES.get(key) == value:
                folded.setdefault(name, value)
            else:
                folded[name] = value
    patterns = []
    for key in sorted(filter(None, mapping), key=len, reverse=True):
        left = r"(?<![A-Za-z0-9_])" if _latin_edge(key[0]) else ""
        right = r"(?![A-Za-z0-9_])" if _latin_edge(key[-1]) else ""
        literal = re.escape(key)
        if key.casefold() in folded:
            literal = f"(?i:{literal})"
        patterns.append(left + literal + right)

    def replace(match):
        raw = match[0]
        before, after = text[:match.start()], text[match.end():]
        if ((_latin_edge(raw[0]) and _latin_edge(before[-1:]))
                or (_latin_edge(raw[-1]) and _latin_edge(after[:1]))):
            return raw
        value = mapping.get(raw)
        if value is None or raw == value or _BRAND_ALIASES.get(raw) == value:
            value = folded.get(raw.casefold(), value if value is not None else raw)
        # Mirror a space on the opposite Han/name boundary only when the
        # surrounding phrase already uses that style.
        if _latin_edge(value[:1]) and "\u3400" <= before[-1:] <= "\u9fff" and _HAN_ON_RIGHT.match(after):
            value = " " + value
        if _latin_edge(value[-1:]) and "\u3400" <= after[:1] <= "\u9fff" and _HAN_ON_LEFT.search(before):
            value += " "
        return value

    return re.sub("|".join(patterns), replace, text) if patterns else text


def split_chunks(samples, sample_rate: int = SAMPLE_RATE) -> Iterator:
    """Cut in the centre of the quietest full 300 ms window between 15 and 25 seconds."""
    offset = 0
    limit = sample_rate * 25
    window = max(1, round(sample_rate * 0.3))
    while len(samples) - offset > limit:
        left = offset + sample_rate * 15
        right = offset + limit
        energy = sum(x * x for x in samples[left:left + window])
        best_energy, best = energy, left
        for index in range(left + window, right):
            incoming, outgoing = samples[index], samples[index - window]
            energy += incoming * incoming - outgoing * outgoing
            if energy < best_energy:
                best_energy, best = energy, index - window + 1
        cut = best + window // 2
        yield samples[offset:cut]
        offset = cut
    if offset < len(samples):
        yield samples[offset:]


_STOPS = ".!?。！？…"
_PAUSES = ",;:，、；："
_MARKS = _STOPS + _PAUSES
_CLOSERS = "\"'”’」』）》)]"


def _mark_strength(marks: str) -> int:
    if any(ch in "!?！？" for ch in marks):
        return 2
    return int(any(ch in _STOPS for ch in marks))


def _sentence_end(text: str, language_sample: str) -> str:
    core = text.rstrip(_CLOSERS)
    stem = core.rstrip(_MARKS).rstrip()
    marks = core[len(stem):]
    if not stem or any(ch in _STOPS for ch in marks):
        return text
    first_letter = next((ch for ch in language_sample if ch.isalpha()), "")
    stop = "。" if "\u3400" <= first_letter <= "\u9fff" or any(ch in "，、；：" for ch in marks) else "."
    return stem + stop + text[len(core):]


def _latin_edge(ch: str) -> bool:
    return bool(ch) and (_latin_word(ch) or unicodedata.name(ch, "").startswith("LATIN "))


def join_transcripts(parts: list[str], *, spans=None, final=False) -> str:
    """Reconcile punctuation only at ASR seams; adjacent PCM ranges are forced cuts."""
    pieces = [(i, part.strip()) for i, part in enumerate(parts) if part.strip()]
    result = ""
    last_words = ""
    for index, (i, part) in enumerate(pieces):
        if final and any(ch.isalnum() for ch in part):
            last_words = part
        if spans is not None and index + 1 < len(pieces):
            j, following = pieces[index + 1]
            if (spans[i][1] < spans[j][0] and following[0] not in _MARKS
                    and part.rstrip(_CLOSERS)[-1:] not in _MARKS):
                part = _sentence_end(part, part)
        if result:
            left = result.rstrip(_CLOSERS)
            left_marks = left[len(left.rstrip(_MARKS)):]
            right_marks = part[:len(part) - len(part.lstrip(_MARKS))]
            if right_marks:
                # A sentence stop takes precedence over a comma predicted
                # for the same pause. Keep the recognizer's question mark.
                if not left_marks or _mark_strength(right_marks) > _mark_strength(left_marks):
                    result = left.rstrip(_MARKS) + right_marks + result[len(left):]
                part = part[len(right_marks):].lstrip()
            next_char = part.lstrip("\"'“‘(")[:1]
            if _latin_edge(next_char) and (_latin_edge(result[-1]) or result[-1] in _MARKS + _CLOSERS):
                result += " "
            elif "\u3400" <= next_char <= "\u9fff" and result[-1] in ".,!?;:":
                result += " "
        result += part
    return _sentence_end(result, last_words) if final and last_words else result


def stable_partial(previous: str, hypothesis: str) -> tuple[str, str]:
    """Return the unchanged prefix and its replacement suffix for one open segment."""
    candidate = hypothesis.strip()
    while candidate and (candidate[-1].isspace() or unicodedata.category(candidate[-1])[0] in "PS"):
        candidate = candidate[:-1]
    if sum(ch.isalnum() for ch in candidate) < 2:
        return previous, ""
    common = os.path.commonprefix((previous, candidate))
    if len(previous) - len(candidate) > 3 and len(common) >= max(2, len(candidate) // 2):
        return previous, ""
    return common, candidate[len(common):]


class Segmenter:
    """Frame RMS in, half-open sample ranges out. Does not retain any waveform."""

    pad = SAMPLE_RATE * 150 // 1000
    minimum = int(SAMPLE_RATE * MIN_SPEECH_SECONDS)

    def __init__(self):
        self.position = 0
        self.speech_detected = False
        self._start = None
        self._last_voice = self._voiced = self._boundary = 0
        self._noise = deque(maxlen=50)
        self._ambient = deque(maxlen=9)
        self._energy = deque(maxlen=167)

    @property
    def open_range(self):
        return self.tail_range if self._voiced >= self.minimum else None

    @property
    def tail_range(self):
        if self._start is None or self._voiced == 0:
            return None
        return self._start, min(self.position, self._last_voice + self.pad)

    def feed(self, rms: float, samples: int = BLOCK_FRAMES):
        """Consume a 30 ms frame (the last may be short) and possibly commit a segment."""
        begin = self.position
        self.position += samples
        # The 10th percentile ignores peaks. Limit upward drift while a voice
        # is active so a sustained vowel won't train itself into the noise floor.
        quiet = sorted(self._noise)
        floor = quiet[len(quiet) // 10] if quiet else 0.001
        self._ambient.append(rms)
        # A quiet, nearly stationary envelope for 270 ms can also be a fan
        # switching on. Learn it before it qualifies as a 300 ms speech burst.
        peak = max(self._ambient)
        if len(self._ambient) == self._ambient.maxlen and peak < 0.016 and peak < min(self._ambient) * 1.2:
            floor = sum(self._ambient) / len(self._ambient)
        onset = max(SPEECH_RMS, floor * 3)
        speaking = self._start is not None and begin - self._last_voice < self.pad
        voiced = rms >= (max(SPEECH_RMS * 0.62, floor * 1.7) if speaking else onset)
        self._noise.append(min(rms, max(0.001, floor)) if voiced else rms)
        self._energy.append((begin, rms * rms, samples if voiced else 0))
        if voiced:
            if self._start is None:
                self._start = max(self._boundary, begin - self.pad)
            self._last_voice = self.position
            self._voiced += samples
            if self._voiced >= self.minimum:
                self.speech_detected = True
        if self._start is None:
            return None
        if self.position - self._last_voice >= SAMPLE_RATE // 2:
            segment = self.open_range
            self._boundary = self._last_voice + self.pad
            self._start = None
            self._voiced = 0
            return segment
        if self.position - self._start >= 20 * SAMPLE_RATE:
            # Choose the midpoint of the quietest complete 10-frame window.
            frames = list(self._energy)
            index = min(range(len(frames) - 9), key=lambda i: sum(f[1] for f in frames[i:i + 10]))
            cut = frames[index + 5][0]
            segment = self._start, cut
            self._start = self._boundary = cut
            self._voiced = sum(f[2] for f in frames[index + 5:])
            return segment
        return None


class _Capture:
    """One stream and its bounded PCM buffer. PortAudio invokes callbacks serially."""

    def __init__(self, on_level, on_end):
        self.on_level = on_level
        self.on_end = on_end
        self.samples = array("f")
        self.segmenter = Segmenter()
        self.segments = []
        self.changed = threading.Condition()
        self.live = None
        self.stream = None
        self.closing = False
        self.ended = False
        self.error = None
        self.deadline = threading.Timer(MAX_RECORD_SECONDS, self.end)
        self.deadline.daemon = True

    def end(self):
        with self.changed:
            if self.closing or self.ended:
                return
            self.ended = True
        self.on_end()

    def finished(self):
        if not self.closing and not self.ended:
            self.error = VoiceError("device", "Microphone disconnected")
            self.end()

    def callback(self, data, frames, _timing, _status):
        if self.closing or self.ended:
            return
        remaining = MAX_RECORD_SECONDS * SAMPLE_RATE - len(self.samples)
        count = min(frames, remaining)
        if count:
            raw = memoryview(data).cast("B")[:count * self.samples.itemsize]
            rms = math.sqrt(sum(x * x for x in raw.cast("f")) / count)
            with self.changed:
                self.samples.frombytes(raw)
                if count == BLOCK_FRAMES and self.segmenter.position == len(self.samples) - count:
                    self._frame(rms, count)
                else:
                    while len(self.samples) - self.segmenter.position >= BLOCK_FRAMES:
                        start = self.segmenter.position
                        block = self.samples[start:start + BLOCK_FRAMES]
                        self._frame(math.sqrt(sum(x * x for x in block) / BLOCK_FRAMES), BLOCK_FRAMES)
                self.changed.notify()
            self.on_level(rms)
        if count == remaining:
            self.end()

    def _frame(self, rms, count):
        if segment := self.segmenter.feed(rms, count):
            self.segments.append(segment)

    def close(self):
        with self.changed:
            self.closing = True
            self.changed.notify()
        self.deadline.cancel()
        self.deadline = None
        if self.stream is not None:
            try:
                self.stream.abort()
            except Exception as exc:
                self.error = _mic_error(exc)
            try:
                self.stream.close()
            except Exception as exc:
                self.error = _mic_error(exc)
            self.stream = None
        tail = self.samples[self.segmenter.position:]
        if tail:
            self._frame(math.sqrt(sum(x * x for x in tail) / len(tail)), len(tail))


class _LiveDecode:
    """One worker samples the newest tail. Only segment finals survive between ticks."""

    def __init__(self, provider, capture, publish):
        self.provider = provider
        self.capture = capture
        self.publish = publish
        self.finals = []
        self.mapping = None
        self.partial = ""
        self.interval = LIVE_TICK_SECONDS
        self._next = time.monotonic() + self.interval
        self._cache_range = None
        self._cache_text = ""
        self.thread = threading.Thread(target=self._run, name="voice-preview", daemon=True)

    def _next_work(self):
        cap = self.capture
        with cap.changed:
            while not cap.closing:
                if len(self.finals) < len(cap.segments):
                    return True, cap.segments[len(self.finals)]
                span = cap.segmenter.open_range
                if span:
                    start, end = span
                    previous_end = start
                    if self._cache_range and self._cache_range[0] == start:
                        previous_end = self._cache_range[1]
                    if end - previous_end >= Segmenter.minimum:
                        delay = self._next - time.monotonic()
                        if delay <= 0:
                            return False, span
                        cap.changed.wait(delay)
                        continue
                cap.changed.wait()
        return None

    def recognize(self, span, mapping):
        # PCM is append-only. Equal bounds mean identical input to the same
        # offline recognizer, including its original punctuation.
        if self._cache_range != span:
            start, end = span
            with self.capture.changed:
                samples = self.capture.samples[start:end]
            self._cache_text = self.provider._recognize(samples, mapping)
            self._cache_range = span
        return self._cache_text

    def _catch_up(self):
        cap = self.capture
        with cap.changed:
            if cap.closing or not cap.segments:
                return
            spans = cap.segments.copy()
            tail = cap.segmenter.open_range
            if tail:
                spans.append(tail)
            if len(spans) == 1:
                return
            blocks = [cap.samples[start:end] for start, end in spans]
        # Snapshot all eligible ranges at readiness so the first publication
        # already contains both the frozen sentences and the current hypothesis.
        texts = self.provider._recognize_many(blocks, self.mapping)
        self._cache_range, self._cache_text = spans[-1], texts[-1]
        if tail:
            self.partial = "".join(stable_partial("", texts.pop()))
            self._next = time.monotonic() + self.interval
        self.finals.extend(texts)
        if not cap.closing:
            self.publish(join_transcripts(self.finals, spans=cap.segments), self.partial)

    def _run(self):
        try:
            # Warm before taking the first snapshot; frames arriving during model
            # initialization are already available for that decode.
            self.provider.warm_up()
            self.mapping = self.provider._corrections()
            self._catch_up()
            while work := self._next_work():
                committed, span = work
                started = time.monotonic()
                text = self.recognize(span, self.mapping)
                if committed:
                    self.finals.append(text)
                    self.partial = ""
                else:
                    duration = time.monotonic() - started
                    if duration > self.interval * 0.6:
                        self.interval = min(1.2, duration / 0.6)
                    self._next = started + self.interval
                    partial = "".join(stable_partial(self.partial, text))
                    if partial == self.partial or len(self.finals) < len(self.capture.segments):
                        continue
                    self.partial = partial
                if not self.capture.closing:
                    self.publish(join_transcripts(self.finals, spans=self.capture.segments), self.partial)
        except Exception:
            # Finalization retries with the buffered waveform and reports errors
            # through the controller's regular error path.
            _LOG.warning("Dictation preview unavailable for this recording")


class LocalSTTProvider:
    """A single recognizer per HUD. Native dependencies load on first voice use."""

    def __init__(
        self, data_dir=None, persona_name=None, *, stream_factory=None, recognizer_factory=None,
        idle_timeout=IDLE_TIMEOUT_SECONDS,
    ):
        self.data_dir = data_dir
        self.persona_name = persona_name
        self._stream_factory = stream_factory
        self._recognizer_factory = recognizer_factory
        self._capture: _Capture | None = None
        self._recognizer = None
        self._model_lock = threading.Lock()
        self._last_use = time.monotonic()
        self._idle_timeout = idle_timeout
        self._timer: threading.Timer | None = None

    def _root(self):
        if self.data_dir is None:
            from core.voice_assets import data_root

            self.data_dir = data_root()
        return Path(self.data_dir)

    def start_listening(self, on_level: Callable[[float], None]) -> None:
        self.start_capture(on_level, lambda: None)

    @property
    def model_ready(self) -> bool:
        return self._recognizer is not None

    @property
    def speech_detected(self) -> bool:
        capture = self._capture
        return capture is not None and capture.segmenter.speech_detected

    def start_capture(self, on_level, on_end, on_preview=None):
        if self._capture is not None:
            raise VoiceError("device", "Capture already active")
        capture = _Capture(on_level, on_end)
        self._capture = capture
        self._last_use = time.monotonic()
        try:
            factory = self._stream_factory
            if factory is None:
                from core.voice_assets import activate

                activate(self.data_dir)
                import sounddevice

                factory = sounddevice.InputStream
            capture.stream = factory(
                samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=BLOCK_FRAMES,
                callback=capture.callback, finished_callback=capture.finished,
            )
            capture.stream.start()
            capture.deadline.start()
            if on_preview is not None:
                capture.live = _LiveDecode(self, capture, on_preview)
                capture.live.thread.start()
        except Exception as exc:
            self.cancel()
            raise _mic_error(exc) from exc

    def cancel(self) -> None:
        if self._capture is not None:
            self._capture.close()
            if self._capture.live is not None and self._capture.live.thread.ident is not None:
                self._capture.live.thread.join()
            self._capture.samples = array("f")
            self._capture = None
            self._last_use = time.monotonic()

    def prepare_transcription(self) -> Callable[[], str]:
        capture = self._capture
        if capture is None:
            raise VoiceError("device", "No active capture")
        capture.close()
        self._capture = None
        self._last_use = time.monotonic()
        error = capture.error

        def decode():
            live = capture.live
            if live is not None:
                live.thread.join()
            try:
                if not capture.segmenter.speech_detected:
                    if error:
                        raise error
                    return ""
                mapping = live.mapping if live is not None and live.mapping is not None else self._corrections()

                def recognize(span):
                    if live is not None:
                        return live.recognize(span, mapping)
                    start, end = span
                    return self._recognize(capture.samples[start:end], mapping)

                if len(capture.samples) <= FULL_PASS_SECONDS * SAMPLE_RATE:
                    return recognize((0, len(capture.samples)))
                parts = list(live.finals) if live is not None else []
                ranges = capture.segments.copy()
                if tail := capture.segmenter.tail_range:
                    ranges.append(tail)
                parts.extend(recognize(span) for span in ranges[len(parts):])
                return join_transcripts(parts, spans=ranges, final=True)
            finally:
                capture.samples = array("f")

        decode.capture_error = error
        return decode

    def stop_and_transcribe(self) -> str:
        return self.prepare_transcription()()

    def _build_recognizer(self):
        from core.voice_assets import activate, model_dir

        activate(self.data_dir)
        import sherpa_onnx

        directory = model_dir(self.data_dir)
        return sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(directory / "model.int8.onnx"), tokens=str(directory / "tokens.txt"),
            num_threads=min(2, os.cpu_count() or 1), use_itn=True, language="auto",
        )

    @staticmethod
    def _decode(recognizer, samples):
        stream = recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        recognizer.decode_stream(stream)
        return stream.result.text

    def _ready(self):
        if self._recognizer is None:
            start = time.monotonic()
            try:
                recognizer = (self._recognizer_factory or self._build_recognizer)()
                self._decode(recognizer, array("f", [0.0]) * (SAMPLE_RATE // 2))
            except Exception as exc:
                raise VoiceError("model", str(exc)) from exc
            self._recognizer = recognizer
            _LOG.info("Voice warmup %.3fs", time.monotonic() - start)
        return self._recognizer

    def _arm_idle_timer(self):
        self._last_use = time.monotonic()
        self._schedule_release(self._idle_timeout)

    def _schedule_release(self, delay):
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(delay, self.release_if_idle)
        self._timer.daemon = True
        self._timer.start()

    def release_if_idle(self, now=None) -> bool:
        with self._model_lock:
            if self._recognizer is None:
                return False
            since_use = (time.monotonic() if now is None else now) - self._last_use
            if self._capture is not None or since_use < self._idle_timeout:
                self._schedule_release(max(0.1, self._idle_timeout - since_use)
                                       if self._capture is None else self._idle_timeout)
                return False
            self._release()
            return True

    def _release(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._recognizer is not None:
            self._recognizer = None
            gc.collect()

    def warm_up(self) -> None:
        with self._model_lock:
            self._ready()
            self._arm_idle_timer()

    def _corrections(self):
        name = self.persona_name() if callable(self.persona_name) else self.persona_name
        return load_corrections(self._root(), name)

    def _recognize(self, samples, corrections) -> str:
        return self._recognize_many([samples], corrections)[0]

    def _recognize_many(self, blocks, corrections) -> list[str]:
        with self._model_lock:
            recognizer = self._ready()
            try:
                batch = getattr(recognizer, "decode_streams", None)
                if len(blocks) == 1 or not batch:
                    texts = [self._decode(recognizer, samples) for samples in blocks]
                else:
                    texts = []
                    # Limit native padding/workspace if cold loading spanned
                    # many differently sized sentences.
                    for offset in range(0, len(blocks), 4):
                        streams = []
                        for samples in blocks[offset:offset + 4]:
                            stream = recognizer.create_stream()
                            stream.accept_waveform(SAMPLE_RATE, samples)
                            streams.append(stream)
                        batch(streams)
                        texts.extend(stream.result.text for stream in streams)
            except Exception as exc:
                raise VoiceError("model", str(exc)) from exc
            finally:
                self._last_use = time.monotonic()
                if self._timer is None:
                    self._schedule_release(self._idle_timeout)
        return [apply_corrections(normalize_english_time(text.strip()), corrections).strip() for text in texts]

    def transcribe(self, samples) -> str:
        if not len(samples):
            return ""
        corrections = self._corrections()
        return join_transcripts([self._recognize(chunk, corrections) for chunk in split_chunks(samples)])

    def close(self) -> None:
        self.cancel()
        with self._model_lock:
            self._release()


_attachment_stt = LocalSTTProvider()


def _read_pcm_wav(path: Path, np):
    with wave.open(str(path), "rb") as audio:
        width, channels, rate = audio.getsampwidth(), audio.getnchannels(), audio.getframerate()
        pcm = audio.readframes(audio.getnframes())

    if width == 1:
        # 8-bit WAV is unsigned while the other PCM widths are signed.
        samples = np.frombuffer(pcm, dtype=np.uint8).astype(np.int16) - 128
    elif width == 3:
        octets = np.frombuffer(pcm, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        packed = octets[:, 0] | (octets[:, 1] << 8) | (octets[:, 2] << 16)
        samples = (packed ^ 0x800000) - 0x800000
    elif width in (2, 4):
        samples = np.frombuffer(pcm, dtype="<i2" if width == 2 else "<i4")
    else:
        raise ValueError("Unsupported WAV PCM sample width")
    mono = samples.reshape(-1, channels).mean(axis=1, dtype=np.float32)
    mono /= float(1 << (width * 8 - 1))
    if mono.size and rate != SAMPLE_RATE:
        count = max(1, round(mono.size * SAMPLE_RATE / rate))
        positions = np.arange(count) * (rate / SAMPLE_RATE)
        mono = np.interp(positions, np.arange(mono.size), mono).astype(np.float32)
    return mono


def _read_compressed_audio(path: Path, np):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    result = subprocess.run(
        [ffmpeg, "-nostdin", "-y", "-protocol_whitelist", "file,pipe",
         "-i", str(path.resolve()), "-ar", str(SAMPLE_RATE), "-ac", "1", "-f", "s16le", "-"],
        capture_output=True, shell=False, timeout=15, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return np.frombuffer(result.stdout, dtype="<i2").astype(np.float32) / 32768.0


def transcribe_audio_attachment(path: Path) -> str:
    """Decode a local audio attachment with the installed SenseVoice runtime."""
    try:
        from app.doc_extract import AUDIO_EXTS
        from core.voice_assets import activate, is_voice_ready

        suffix = path.suffix.lower()
        if suffix not in AUDIO_EXTS or not is_voice_ready():
            return ""
        activate()
        import numpy as np

        samples = _read_pcm_wav(path, np) if suffix == ".wav" else _read_compressed_audio(path, np)
        return _attachment_stt.transcribe(samples).strip()
    except Exception as exc:
        _LOG.debug("Audio attachment decode failed (%s)", type(exc).__name__)
        return ""


async def transcribe_turn_audio(attachments: list[Path], transcript: str) -> tuple[str, list[Path]]:
    """Reuse WeChat's transcript when present, or decode each audio attachment."""
    from app.doc_extract import AUDIO_EXTS

    remaining = [path for path in attachments if path.suffix.lower() not in AUDIO_EXTS]
    if not transcript:
        parts = [
            (await asyncio.to_thread(transcribe_audio_attachment, path)).strip()
            for path in attachments if path.suffix.lower() in AUDIO_EXTS
        ]
        transcript = "\n".join(filter(None, parts))
    return transcript, remaining
