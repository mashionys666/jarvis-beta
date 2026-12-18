"""Normalize untranscribed WeCom voice messages without writing plaintext audio to disk."""
from __future__ import annotations

import io
import shutil
import subprocess
import wave

from core import proc


UNREADABLE = "没有读到这条语音，请重新发送，或在微信里长按语音转文字后发送。"
OFFLINE = "电脑未连接，微信也没有提供转写。请长按语音转文字后发送，或等电脑上线再发语音。"


def desktop_audio(raw: bytes) -> tuple[bytes, str]:
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return raw, ".wav"
    if not raw.startswith((b"#!AMR\n", b"#!AMR-WB\n")):
        raise ValueError("Unsupported WeCom voice format")
    # Keep the original on hosts without ffmpeg or when conversion would truncate it.
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        try:
            result = proc.run(
                [ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "pipe",
                 "-f", "amr", "-i", "pipe:0", "-t", "121", "-ar", "16000", "-ac", "1",
                 "-f", "s16le", "pipe:1"],
                input=raw, capture_output=True, timeout=10,
            )
            if not result.returncode and 0 < len(result.stdout) <= 120 * 32000:
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wav:
                    wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    wav.writeframes(result.stdout)
                return buf.getvalue(), ".wav"
        except (OSError, subprocess.SubprocessError):
            pass
    return raw, ".amr"
