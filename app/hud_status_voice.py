"""Event-only HUD speech, with Win32 SAPI as the local TTS provider."""
from __future__ import annotations

from collections import deque
import ctypes
from dataclasses import dataclass
import logging
import sys
import time
from uuid import UUID

from core.addressing import get_owner_title
from core.i18n import t
from core.identity import get_agent_profile

WAIT_SECONDS = 10
COOLDOWN_SECONDS = 45
EXPIRY_SECONDS = 60
_LOG = logging.getLogger(__name__)


def configured_title() -> str:
    # The identity getter supplies a legacy default before identity setup.
    try:
        return get_owner_title() if get_agent_profile().get("instance_id") else ""
    except (OSError, ValueError):
        return ""


@dataclass(frozen=True)
class _Event:
    kind: str
    created: float
    request_id: str = ""
    task: str = ""


class StatusVoice:
    def __init__(self, voice, *, lang, muted, clock=time.monotonic, owner_title=configured_title):
        self.voice = voice
        self.lang = lang
        self.muted = muted
        self.clock = clock
        self.owner_title = owner_title
        self.enabled = False
        self._requests: dict[str, float] = {}
        self._announced: set[str] = set()
        self._queue: deque[_Event] = deque(maxlen=64)
        self._last: dict[str, float] = {}
        self._playing = False

    def request_started(self, request_id: str) -> None:
        self._requests.setdefault(request_id, self.clock())

    def request_finished(self, request_id: str) -> bool:
        if self._requests.pop(request_id, None) is None:
            return False
        self._announced.discard(request_id)
        self._queue = deque((event for event in self._queue if event.request_id != request_id), maxlen=64)
        return True

    def task_finished(self, task: str = "", *, watching: bool, created: float | None = None) -> None:
        if not watching and self._can_speak():
            task = " ".join(task.split())
            if len(task) > 16:
                task = task[:15] + "…"
            self._queue.append(_Event("task", self.clock() if created is None else created, task=task))

    def peer_received(self, *, high_priority: bool) -> None:
        if high_priority and self._can_speak():
            self._queue.append(_Event("peer", self.clock()))

    def _can_speak(self) -> bool:
        return (self.enabled and self.voice.tts_enabled and self.voice.tts_available
                and not self.voice.listening and not self.muted())

    def _text(self, event: _Event) -> str:
        lang = self.lang()
        key = "task_named" if event.task else event.kind
        body = t(f"hud_status_voice.{key}", lang, task=event.task)
        title = (self.owner_title() or "").strip()
        return t("hud_status_voice.addressed", lang, title=title, body=body) if title else body

    def silence(self) -> None:
        self._queue.clear()
        if self._playing:
            self.voice.stop_speaking()
            self._playing = False

    def tick(self) -> None:
        now = self.clock()
        allowed = self._can_speak()
        for request, start in self._requests.items():
            if request not in self._announced and now >= start + WAIT_SECONDS:
                self._announced.add(request)
                if allowed:
                    self._queue.append(_Event("wait", start + WAIT_SECONDS, request))

        if not allowed:
            self.silence()
            return
        self._queue = deque((event for event in self._queue if now - event.created <= EXPIRY_SECONDS), maxlen=64)
        self._playing = self._playing and self.voice.tts_speaking
        if self._playing:
            return
        for event in self._queue:
            if now - self._last.get(event.kind, float("-inf")) < COOLDOWN_SECONDS:
                continue
            self._queue.remove(event)
            try:
                self.voice.speak_if_enabled(self._text(event))
            except OSError:
                _LOG.exception("Status speech failed")
            else:
                self._last[event.kind] = now
                self._playing = True
            break


class WindowsStatusTTS:
    """Standard Windows voice. Calls are made from the HUD's COM apartment."""

    _CLSID = UUID("96749377-3391-11D2-9EE3-00C04F797396").bytes_le
    _IID = UUID("6C44DF74-72B9-4992-A1EC-EF996E0422D4").bytes_le
    _ASYNC = 1
    _PURGE = 2
    _PLAIN_TEXT = 16

    def __init__(self) -> None:
        self._voice = ctypes.c_void_p()
        self._ole = None
        if sys.platform != "win32":
            return
        ole = ctypes.windll.ole32
        if ole.CoInitializeEx(None, 2) < 0:
            return
        create = ole.CoCreateInstance
        create.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        create.restype = ctypes.c_long
        if create(self._CLSID, None, 1, self._IID, ctypes.byref(self._voice)) < 0:
            ole.CoUninitialize()
            return
        self._ole = ole

    @property
    def available(self) -> bool:
        return bool(self._voice)

    def _method(self, index, result, *args):
        table = ctypes.cast(self._voice, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *args)(table[index])

    def _speak(self, text, flags) -> None:
        speak = self._method(20, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_void_p)
        if speak(self._voice, text, flags, None) < 0:
            raise OSError("Windows speech synthesis failed")

    def speak(self, text: str) -> None:
        if self.available:
            self._speak(text, self._ASYNC | self._PLAIN_TEXT)

    @property
    def speaking(self) -> bool:
        if not self.available:
            return False
        wait = self._method(32, ctypes.c_long, ctypes.c_ulong)
        return wait(self._voice, 0) == 1  # S_FALSE: an utterance is still in progress.

    def stop(self) -> None:
        if self.available:
            try:
                self._speak(None, self._ASYNC | self._PURGE)
            except OSError:
                _LOG.debug("Windows speech could not be stopped", exc_info=True)

    def close(self) -> None:
        if self.available:
            self.stop()
            self._method(2, ctypes.c_ulong)(self._voice)  # IUnknown::Release
            self._voice = ctypes.c_void_p()
            self._ole.CoUninitialize()
            self._ole = None
