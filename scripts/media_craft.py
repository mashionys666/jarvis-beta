"""Create local animated cards and WAV audio for workspace delivery."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import wave
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.local_workspace import _confined_path, _path_input
from core import proc as jarvis_proc
from core.paths import get_data_dir, require_plain_path

_STYLES = ("pulse", "wave", "progress", "cards")
_PATTERNS = {
    "chime": (523.25, 659.25, 783.99, 1046.50),
    "melody": (440.00, 523.25, 659.25, 587.33, 523.25, 440.00),
    "alert": (659.25, 880.00, 659.25, 880.00),
    "focus": (261.63, 329.63, 392.00, 329.63),
}
_SAMPLE_RATE = 24000
_SAPI_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; Add-Type -AssemblyName System.Speech; "
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "try { $s.Rate = [int]$env:JARVIS_TTS_RATE; $s.SetOutputToWaveFile($env:JARVIS_TTS_OUT); "
    "$s.Speak($env:JARVIS_TTS_TEXT) } finally { $s.Dispose() }"
)


def _synthesize_windows_sapi(text: str, out_path: Path, rate: int) -> bool:
    powershell = shutil.which("powershell") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    try:
        result = jarvis_proc.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", _SAPI_SCRIPT],
            env={**os.environ, "JARVIS_TTS_TEXT": text, "JARVIS_TTS_OUT": str(out_path), "JARVIS_TTS_RATE": str(rate)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=45, check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _synthesize_tone_wav(out_path: Path, pattern: str, duration_ms: int) -> None:
    notes = _PATTERNS[pattern]
    sample_count = _SAMPLE_RATE * duration_ms // 1000
    pcm = bytearray(sample_count * 2)
    for i in range(sample_count):
        position = i * len(notes) / sample_count
        note = int(position)
        phase = position - note
        if phase < 0.10:
            envelope = phase / 0.10
        elif phase < 0.30:
            envelope = 1 - 2 * (phase - 0.10)
        elif phase < 0.69:
            envelope = 0.60
        else:
            envelope = 0.60 * (1 - phase) / 0.31
        angle = math.tau * notes[note] * i / _SAMPLE_RATE
        sample = envelope * (math.sin(angle) + 0.16 * math.sin(2 * angle))
        struct.pack_into("<h", pcm, i * 2, round(16000 * sample))
    with wave.open(str(out_path), "wb") as stream:
        stream.setparams((1, 2, _SAMPLE_RATE, 0, "NONE", "not compressed"))
        stream.writeframes(pcm)


def _card_text(draw, text: str, width: int, font) -> str:
    while text and draw.textlength(text, font=font) > width:
        text = text.removesuffix("…")[:-1].rstrip() + "…"
        if len(text) == 1:
            break
    return text


def _render_gif(path: Path, title: str, subtitle: str, style: str, frames: int) -> None:
    from PIL import Image, ImageDraw, ImageFont

    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    font_path = next((p for p in (fonts / "msyh.ttc", fonts / "arial.ttf",
                                 Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
                                 Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")) if p.is_file()), None)
    title_font, subtitle_font = [
        ImageFont.truetype(str(font_path), size) if font_path else ImageFont.load_default()
        for size in (36, 19)
    ]
    images = []
    for frame in range(frames):
        progress = frame / (frames - 1)
        phase = progress * math.tau
        img = Image.new("RGB", (640, 360), "#0b1220")
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((24, 24, 615, 335), radius=30, fill="#162338", outline="#2b425a", width=2)
        heading = _card_text(draw, " ".join(title.split()), 520, title_font)
        sub = _card_text(draw, " ".join(subtitle.split()), 520, subtitle_font)
        draw.text((58, 65), heading, font=title_font, fill="#f4f7fd")
        draw.text((60, 120), sub, font=subtitle_font, fill="#9cb6cf")
        accent = "#5eead4"
        if style == "progress":
            draw.rounded_rectangle((60, 238, 580, 260), radius=11, fill="#304760")
            draw.rounded_rectangle((60, 238, 82 + int(498 * progress), 260), radius=11, fill=accent)
        elif style == "wave":
            for index in range(24):
                x = 62 + index * 22
                height = 8 + 36 * (1 + math.sin(phase - index / 3)) / 2
                draw.rounded_rectangle((x, 244 - height, x + 10, 244 + height), radius=5, fill=accent)
        elif style == "cards":
            for index in range(5):
                x = 62 + index * 105
                offset = round(10 * math.sin(phase + index))
                draw.rounded_rectangle((x, 200 + offset, x + 92, 284 + offset), radius=12,
                                       fill=accent if index == frame % 5 else "#304760")
        else:
            for index in range(9):
                x = 80 + index * 60
                radius = 8 + 12 * (1 + math.sin(phase - index / 2)) / 2
                draw.ellipse((x - radius, 245 - radius, x + radius, 245 + radius), fill=accent)
        images.append(img)
    images[0].save(path, save_all=True, append_images=images[1:], duration=90, loop=0)


def craft_media(action: str, *, data_dir: Path | None = None, **kwargs) -> dict:
    if action not in {"gif", "speech", "tone"}:
        raise ValueError("无效的媒体操作。")
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    root = require_plain_path(base / "workspace" / "media")
    suffix = ".gif" if action == "gif" else ".wav"
    name = _path_input(kwargs.get("filename") or f"{action}-{uuid.uuid4().hex[:12]}{suffix}")
    if len(name.parts) != 1 or name.suffix.lower() not in {"", suffix}:
        raise ValueError("文件名必须使用所选媒体格式，且不能包含目录。")
    path = _confined_path(root / name.with_suffix(suffix), root, blocked=frozenset(), must_exist=False)
    root.mkdir(parents=True, exist_ok=True)
    result = {"path": str(path)}
    with tempfile.TemporaryDirectory(prefix=".media-", dir=root) as temp:
        staged = Path(temp) / path.name
        if action == "gif":
            style, title = kwargs.get("style", "pulse"), kwargs.get("title", "")
            if style not in _STYLES or not title.strip():
                raise ValueError("动图需要标题和有效的样式。")
            frames = max(4, min(36, int(kwargs.get("frames", 16))))
            _render_gif(staged, title[:240], kwargs.get("subtitle", "")[:300], style, frames)
        elif action == "speech":
            text = kwargs.get("text", "")
            if not 1 <= len(text) <= 1000 or not text.strip():
                raise ValueError("语音文本长度须为 1 到 1000 字符。")
            rate = max(-5, min(5, int(kwargs.get("rate", 0))))
            if not (os.name == "nt" and os.environ.get("JARVIS_TEST_MODE") != "1"
                    and _synthesize_windows_sapi(text, staged, rate)
                    and staged.is_file() and staged.stat().st_size >= 64):
                _synthesize_tone_wav(staged, "melody", 1600)
                result["fallback"] = "tone"
        else:
            pattern = kwargs.get("pattern", "chime")
            if pattern not in _PATTERNS:
                raise ValueError("无效的铃声样式。")
            _synthesize_tone_wav(staged, pattern, max(300, min(8000, int(kwargs.get("duration_ms", 1600)))))
        if not staged.is_file() or staged.stat().st_size < 64:
            raise OSError("媒体生成失败。")
        result["bytes"] = staged.stat().st_size
        staged.replace(path)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a GIF, spoken WAV, or tone WAV in workspace/media.")
    parser.add_argument("action", choices=("gif", "speech", "tone"))
    parser.add_argument("--filename")
    gif = parser.add_argument_group("GIF")
    gif.add_argument("--title")
    gif.add_argument("--subtitle")
    gif.add_argument("--style", choices=_STYLES)
    gif.add_argument("--frames", type=int)
    audio = parser.add_argument_group("WAV")
    audio.add_argument("--text")
    audio.add_argument("--rate", type=int)
    audio.add_argument("--pattern", choices=_PATTERNS)
    audio.add_argument("--duration-ms", type=int)
    args = {key: value for key, value in vars(parser.parse_args()).items() if value is not None}
    try:
        result = craft_media(**args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
