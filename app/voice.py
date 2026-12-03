"""Jarvis 语音交互预留接口（STT 语音输入 + TTS 语音播报槽位）.

设计目标：
- 当前版本零第三方依赖、零后台麦克风占用（0% CPU / 0 MB 额外内存）。
- 后续接入离线 Whisper / FunASR（语音转文字）与 Edge-TTS / Piper（文字转语音）时，
  只需实现 STTProvider / TTSProvider 并注册到 VoiceController，无需改动 HUD 界面。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol


class STTProvider(Protocol):
    """语音转文字提供者协议（如 faster-whisper / sherpa-onnx / Windows SAPI）."""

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
    hint: str = "语音槽位已就绪（待接入本地 STT/TTS）"


class VoiceController:
    """HUD 语音控制器（预留占位，支持热插拔 STT/TTS 实现）。"""

    def __init__(
        self,
        stt: STTProvider | None = None,
        tts: TTSProvider | None = None,
    ) -> None:
        self._stt = stt
        self._tts = tts
        self.listening = False
        self.tts_enabled = False

    @property
    def is_ready(self) -> bool:
        return self._stt is not None

    def toggle_listen(
        self,
        on_level: Callable[[float], None],
        on_transcript: Callable[[str], None],
        on_notice: Callable[[str], None],
    ) -> bool:
        """切换语音采集状态；未安装语音后端时返回轻量提示。"""
        if self._stt is None:
            on_notice("语音模块槽位已预留（待接入：本地离线 STT + TTS，随时让我一键装好）。")
            return False

        if not self.listening:
            self.listening = True
            self._stt.start_listening(on_level)
            return True

        self.listening = False
        text = self._stt.stop_and_transcribe().strip()
        if text:
            on_transcript(text)
        return False

    def speak_if_enabled(self, text: str) -> None:
        if self.tts_enabled and self._tts is not None and text.strip():
            self._tts.speak(text)
