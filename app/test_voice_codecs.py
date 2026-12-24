"""Regression checks for attachment codec selection."""

import sys
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from app import voice_stt


class AudioCodecTests(unittest.TestCase):
    def test_pcm_wav_works_without_an_external_decoder(self):
        samples = np.array([0.1], dtype=np.float32)
        with patch("core.voice_assets.is_voice_ready", return_value=True), \
             patch("core.voice_assets.activate"), \
             patch.object(voice_stt, "_read_pcm_wav", return_value=samples), \
             patch.object(voice_stt, "_read_compressed_audio") as compressed, \
             patch.object(voice_stt._attachment_stt, "transcribe", return_value="hello"):
            self.assertEqual(voice_stt.transcribe_audio_attachment(Path("speech.wav")), "hello")
            compressed.assert_not_called()

    def test_non_pcm_wav_uses_available_compressed_decoder(self):
        samples = np.array([0.1], dtype=np.float32)
        with patch("core.voice_assets.is_voice_ready", return_value=True), \
             patch("core.voice_assets.activate"), \
             patch.object(voice_stt, "_read_pcm_wav", side_effect=wave.Error("non-PCM")), \
             patch.object(voice_stt, "_read_compressed_audio", return_value=samples) as compressed, \
             patch.object(voice_stt._attachment_stt, "transcribe", return_value="hello"):
            self.assertEqual(voice_stt.transcribe_audio_attachment(Path("speech.wav")), "hello")
            compressed.assert_called_once()

    def test_imageio_decoder_is_used_when_system_ffmpeg_is_absent(self):
        run = Mock(return_value=SimpleNamespace(stdout=b"\x00\x40"))
        imageio = SimpleNamespace(get_ffmpeg_exe=lambda: "bundled-ffmpeg")
        with patch.object(voice_stt.shutil, "which", return_value=None), \
             patch.dict(sys.modules, {"imageio_ffmpeg": imageio}), \
             patch.object(voice_stt.jarvis_proc, "run", run):
            samples = voice_stt._read_compressed_audio(Path("speech.mp3"), np)
        self.assertEqual(run.call_args.args[0][0], "bundled-ffmpeg")
        self.assertEqual(samples.tolist(), [0.5])


class OptionalCodecInstallTests(unittest.TestCase):
    def test_install_and_failure_preserve_existing_runtime(self):
        from core import voice_assets as assets

        for fail in (False, True):
            with self.subTest(fail=fail), TemporaryDirectory() as tmp:
                target = Path(tmp) / "voice"
                target.mkdir()
                (target / assets.MARKER).touch()
                (target / "existing.py").write_text("kept", encoding="utf-8")

                def install(args, cancel):
                    if fail:
                        raise RuntimeError("network unavailable")
                    stage = Path(args[args.index("--target") + 1])
                    (stage / "imageio_ffmpeg").mkdir(parents=True)
                    (stage / "imageio_ffmpeg/__init__.py").write_text("", encoding="utf-8")

                # Exercise the missing-codec branch even on machines with a global wheel.
                with patch.object(sys, "path", []), patch.object(assets.shutil, "which", return_value=None), \
                     patch.object(assets, "_run", side_effect=install):
                    assets._install_optional_codec(target, None)
                    self.assertEqual(assets._has_codec(target), not fail)
                self.assertEqual((target / "existing.py").read_text(encoding="utf-8"), "kept")
                self.assertEqual((target / "imageio_ffmpeg/__init__.py").exists(), not fail)

    def test_existing_decoder_does_not_run_pip(self):
        from core import voice_assets as assets

        for shared in (False, True):
            with self.subTest(shared=shared), TemporaryDirectory() as tmp:
                target = Path(tmp) / "voice"
                target.mkdir()
                ((Path(tmp) if shared else target) / "imageio_ffmpeg.py").touch()
                with patch.object(sys, "path", [tmp]), patch.object(assets.shutil, "which", return_value=None), \
                     patch.object(assets, "_run") as run:
                    assets._install_optional_codec(target, None)
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
