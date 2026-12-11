"""HUD speech input controller. Capture and decoding run on separate serial workers."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from typing import Callable, Protocol


class STTProvider(Protocol):
    def start_listening(self, on_level: Callable[[float], None]) -> None: ...
    def stop_and_transcribe(self) -> str: ...


class TTSProvider(Protocol):
    """文字转语音提供者协议（如 edge-tts / piper / Windows SAPI）."""

    def speak(self, text: str) -> None: ...
    def stop(self) -> None: ...


@dataclass
class VoiceStatus:
    available: bool = False
    listening: bool = False
    tts_enabled: bool = False
    hint: str = ""


@dataclass
class _Session:
    opened: bool = False
    discarded: bool = False


class VoiceController:
    """Serialize hardware operations while previously captured audio decodes independently."""

    def __init__(self, stt: STTProvider | None = None, tts: TTSProvider | None = None) -> None:
        self._stt = stt
        self._tts = tts
        self.tts_enabled = False
        self._lock = Lock()
        self._session: _Session | None = None
        self._pending = 0
        self._closed = False
        self._warming = False
        # Executors and their threads are allocated only on voice use.
        self._capture = None
        self._inference = None

    @property
    def is_ready(self) -> bool:
        return self._stt is not None and not self._closed

    @property
    def listening(self) -> bool:
        return self._session is not None

    @property
    def model_ready(self) -> bool:
        return getattr(self._stt, "model_ready", self.is_ready)

    @property
    def speech_detected(self) -> bool:
        return getattr(self._stt, "speech_detected", False)

    @property
    def state(self) -> str:
        with self._lock:
            if self.listening:
                return "recording"
            return "transcribing" if self._pending else "idle"

    def _workers(self):
        # Called under _lock.
        if self._capture is None:
            from concurrent.futures import ThreadPoolExecutor

            self._capture = ThreadPoolExecutor(1, thread_name_prefix="voice-capture")
            self._inference = ThreadPoolExecutor(1, thread_name_prefix="voice-decode")
        return self._capture, self._inference

    def warm_up(self, on_error=None) -> None:
        warm = getattr(self._stt, "warm_up", None)
        with self._lock:
            if not self.is_ready or not warm or self._warming:
                return
            self._warming = True
            self._workers()[1].submit(self._warm, warm, on_error)

    def _warm(self, warm, on_error) -> None:
        try:
            warm()
        except Exception as exc:
            if on_error and not self._closed:
                on_error(exc)
        finally:
            with self._lock:
                self._warming = False

    def start(self, on_level, on_end, on_error, on_preview=None) -> bool:
        with self._lock:
            if self.listening or not self.is_ready:
                return False
            self._session = session = _Session()
            self._workers()[0].submit(self._open, session, on_level, on_end, on_error, on_preview)
        self.warm_up()
        return True

    def _open(self, session, on_level, on_end, on_error, on_preview):
        if session.discarded or self._closed:
            return
        try:
            if start_capture := getattr(self._stt, "start_capture", None):
                if on_preview is None:
                    start_capture(on_level, on_end)
                else:
                    start_capture(on_level, on_end, on_preview=on_preview)
            else:
                self._stt.start_listening(on_level)
            session.opened = True
        except Exception as exc:
            with self._lock:
                if self._session is session:
                    self._session = None
            if not session.discarded and not self._closed:
                on_error(exc)

    def stop(self, on_text, on_error) -> bool:
        with self._lock:
            session = self._session
            if session is None:
                return False
            self._session = None
            self._pending += 1
            self._capture.submit(self._detach, session, on_text, on_error)
        return True

    def _detach(self, session, on_text, on_error):
        # The capture worker has completed _open before reaching here.
        if not session.opened or self._closed:
            self._complete()
            return
        try:
            if prepare := getattr(self._stt, "prepare_transcription", None):
                decode = prepare()
                self._inference.submit(self._decode, decode, on_text, on_error)
            else:
                self._decode(self._stt.stop_and_transcribe, on_text, on_error)
        except Exception as exc:
            self._complete()
            if not self._closed:
                on_error(exc)

    def _complete(self):
        with self._lock:
            self._pending -= 1

    def _decode(self, decode, on_text, on_error):
        try:
            if self._closed:
                self._complete()
                return
            text = decode().strip()
        except Exception as exc:
            self._complete()
            if not self._closed:
                on_error(exc)
        else:
            self._complete()
            if not self._closed:
                on_text(text)
                if capture_error := getattr(decode, "capture_error", None):
                    on_error(capture_error)

    def cancel(self) -> bool:
        with self._lock:
            if self._session is None:
                return False
            session, self._session = self._session, None
            session.discarded = True
            self._capture.submit(self._discard, session)
        return True

    def _discard(self, session):
        if session.opened:
            if discard := getattr(self._stt, "cancel", None):
                discard()
            else:
                self._stt.stop_and_transcribe()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._session = None
            if self._capture:
                self._capture.submit(self._close_workers)
                self._capture.shutdown(wait=False)

    def _close_workers(self):
        try:
            if discard := getattr(self._stt, "cancel", None):
                discard()
        finally:
            self._inference.shutdown(wait=True)
            if close := getattr(self._stt, "close", None):
                close()

    def toggle_listen(self, on_level, on_transcript, on_notice) -> bool:
        if not self.is_ready:
            on_notice("请先安装本地语音输入。")
            return False
        on_error = lambda exc: on_notice(str(exc))
        if self.listening:
            self.stop(on_transcript, on_error)
            return False
        return self.start(on_level, lambda: self.stop(on_transcript, on_error), on_error)

    def set_tts_provider(self, provider: TTSProvider) -> None:
        self._tts = provider

    @property
    def tts_available(self) -> bool:
        return self.tts_enabled and self._tts is not None and getattr(self._tts, "available", True)

    @property
    def tts_speaking(self) -> bool:
        return self._tts is not None and getattr(self._tts, "speaking", False)

    def stop_speaking(self) -> None:
        if self._tts is not None:
            self._tts.stop()

    def speak_if_enabled(self, text: str) -> None:
        if self.tts_enabled and self._tts is not None and text.strip():
            self._tts.speak(text)
