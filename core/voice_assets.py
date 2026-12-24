"""On-demand installation of the private speech runtime and verified SenseVoice files."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from http.client import HTTPException
from importlib.machinery import PathFinder
from pathlib import Path
from urllib.request import Request, urlopen

from core import proc as jarvis_proc
from core.file_store import FileLockBusy
from core.paths import get_data_dir, require_plain_path
from core.toolchain import managed_tool_update

PACKAGES = {
    "sherpa_onnx": "sherpa-onnx==2.0.3",
    "sounddevice": "sounddevice==0.5.6",
    "numpy": "numpy==2.2.6",
}
CODEC_PACKAGE = "imageio-ffmpeg==0.6.0"
RELEASE = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
ARCHIVE_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{RELEASE}.tar.bz2"
MIRROR = "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
ARCHIVE = (163002883, "7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e")
FILES = {
    "model.int8.onnx": (239233841, "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"),
    "tokens.txt": (315894, "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"),
}
MARKER = ".jarvis-voice"
BLOCK = 1024 * 1024


class InstallCancelled(Exception):
    pass


def data_root(data_dir=None) -> Path:
    return require_plain_path(Path(data_dir or os.environ.get("JARVIS_DATA_DIR") or get_data_dir(auto_bootstrap=False)))


def model_dir(data_dir=None) -> Path:
    return require_plain_path(data_root(data_dir) / "toolchain" / "models" / "sensevoice")


def _deps(data_dir=None) -> Path:
    return require_plain_path(data_root(data_dir) / "toolchain" / "python" / "voice")


def activate(data_dir=None) -> None:
    target = _deps(data_dir)
    if target.is_dir() and str(target) not in sys.path:
        sys.path.insert(0, str(target))
        importlib.invalidate_caches()


def _size(path: Path) -> int:
    return path.stat().st_size if path.is_file() else -1


def _installer_remnants(deps, directory):
    # Current and older private pip staging names, directly under toolchain/python.
    yield from deps.parent.glob("*.installing")
    for old_stage in deps.parent.glob(".voice-????????"):
        if old_stage.is_dir():
            yield old_stage
    yield from directory.parent.glob(directory.name + ".installing")
    for pattern in ("*.part", "*.extract", "*.tar.bz2", "*.installing"):
        yield from directory.glob(pattern)


def _clean_installer_remnants(deps, directory):
    """Remove abandoned work only while holding the shared managed-tool lock."""
    for candidate in _installer_remnants(deps, directory):
        path = require_plain_path(candidate)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def _availability(deps, directory) -> dict:
    paths = [str(deps), *sys.path]
    dependencies = all(PathFinder.find_spec(name, paths) is not None for name in PACKAGES)
    model = all(_size(require_plain_path(directory / name)) == size for name, (size, _) in FILES.items())
    return {"ready": dependencies and model, "dependencies": dependencies, "model": model}


def status(data_dir=None) -> dict:
    """Sweep stale installer files and check availability without loading native libraries."""
    root = data_root(data_dir)
    deps, directory = _deps(root), model_dir(root)
    if next(_installer_remnants(deps, directory), None) is not None:
        try:
            with managed_tool_update(root):
                _clean_installer_remnants(deps, directory)
        except FileLockBusy:
            pass  # The active installer owns its staging files and cleans them on exit.
    return _availability(deps, directory)


def is_voice_ready(data_dir=None) -> bool:
    return status(data_dir)["ready"]


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise InstallCancelled()


def _run(args, cancel, *, capture=False):
    # Probe in a child so the installer never holds DLLs open in its target directory.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with jarvis_proc.popen(
        [sys.executable, *args], creationflags=flags, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        encoding="utf-8",
    ) as proc:
        try:
            while proc.poll() is None:
                _check_cancel(cancel)
                time.sleep(0.1)
            if proc.returncode:
                raise RuntimeError(f"Python voice dependency setup failed (exit {proc.returncode})")
            return proc.stdout.read() if capture else ""
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def _missing(paths, cancel):
    probe = """import importlib, json, sys
sys.path[:] = json.loads(sys.argv[1])
missing = []
for name in sys.argv[2:]:
    try:
        importlib.import_module(name)
    except (ImportError, OSError, RuntimeError):
        missing.append(name)
print(json.dumps(missing))
"""
    return json.loads(_run(["-c", probe, json.dumps(paths), *PACKAGES], cancel, capture=True))


def _install_deps(target, cancel):
    system_paths = [p for p in sys.path if p != str(target)]
    paths = [str(target), *system_paths] if target.exists() else system_paths
    missing = _missing(paths, cancel)
    if not missing:
        return
    if target.exists():
        if not require_plain_path(target / MARKER).is_file():
            raise RuntimeError("Private voice package directory already exists and is unmanaged")
        missing = _missing(system_paths, cancel)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".voice-", suffix=".installing", dir=target.parent) as temp:
        stage = Path(temp) / "packages"
        packages = [PACKAGES[name] for name in missing]
        if packages:
            _run(["-m", "pip", "--disable-pip-version-check", "install", "--no-cache-dir",
                  "--only-binary=:all:", "--timeout", "15", "--retries", "1",
                  "--target", str(stage), *packages], cancel)
        stage.mkdir(exist_ok=True)
        if _missing([str(stage), *system_paths], cancel):
            raise RuntimeError("Installed speech dependencies could not be loaded")
        (stage / MARKER).write_text("Jarvis voice runtime\n", encoding="utf-8")
        _check_cancel(cancel)
        previous = Path(temp) / "previous"
        if target.exists():
            target.rename(previous)
        try:
            stage.rename(target)
        except OSError:
            if previous.exists():
                previous.rename(target)
            raise
    importlib.invalidate_caches()


def _has_codec(target):
    paths = [str(target), *[p for p in sys.path if p != str(target)]]
    return bool(shutil.which("ffmpeg")) or PathFinder.find_spec("imageio_ffmpeg", paths) is not None


def _install_optional_codec(target, cancel):
    """Add a decoder only during explicit setup; failure must not disable PCM voice."""
    if _has_codec(target):
        return
    if target.exists() and not require_plain_path(target / MARKER).is_file():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".voice-", suffix=".installing", dir=target.parent) as temp:
        stage = Path(temp) / "packages"
        try:
            _run(["-m", "pip", "--disable-pip-version-check", "install", "--no-cache-dir",
                  "--only-binary=:all:", "--timeout", "15", "--retries", "1",
                  "--no-deps", "--target", str(stage), CODEC_PACKAGE], cancel)
        except RuntimeError:
            return
        package = stage / "imageio_ffmpeg"
        if not (package / "__init__.py").is_file():
            return
        _check_cancel(cancel)
        if target.exists():
            # Keep loaded recognizer DLLs and the current install in place.
            # The codec wheel is self-contained. Publish its import directory last.
            for metadata in stage.glob("imageio_ffmpeg-*.dist-info"):
                if not (target / metadata.name).exists():
                    metadata.rename(target / metadata.name)
            package.rename(target / package.name)
        else:
            (stage / MARKER).write_text("Jarvis voice runtime\n", encoding="utf-8")
            stage.rename(target)
    importlib.invalidate_caches()


def _verified(path, expected, cancel):
    size, digest = expected
    if _size(path) != size:
        return False
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(BLOCK):
            _check_cancel(cancel)
            sha.update(block)
    return sha.hexdigest() == digest


def _download(url, part, expected, cancel, report):
    size, _ = expected
    offset = max(0, _size(part))
    if offset >= size:
        if _verified(part, expected, cancel):
            report(1)
            return
        part.unlink()
        offset = 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    _check_cancel(cancel)
    with urlopen(Request(url, headers=headers), timeout=15) as response:
        if response.status == 206:
            if not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                raise ValueError("Invalid download range")
        elif response.status == 200:
            offset = 0
        else:
            raise ValueError(f"Unexpected download response {response.status}")
        with part.open("ab" if offset else "wb") as stream:
            while block := response.read(BLOCK):
                _check_cancel(cancel)
                offset += len(block)
                if offset > size:
                    raise ValueError("Unexpected voice asset size")
                stream.write(block)
                report(offset / size)
    if offset != size:
        raise OSError("Voice download interrupted")
    if not _verified(part, expected, cancel):
        part.unlink()
        raise ValueError("Voice asset checksum mismatch")


def _from_archive(directory, cancel, report):
    archive = require_plain_path(directory / "release.tar.bz2.part")
    _download(ARCHIVE_URL, archive, ARCHIVE, cancel, lambda f: report(10 + int(62 * f)))
    names = {f"{RELEASE}/{name}": name for name in FILES}
    with archive.open("rb") as source, tarfile.open(fileobj=source, mode="r|bz2") as tar:
        for member in tar:
            _check_cancel(cancel)
            if member.name not in names:
                continue
            name = names.pop(member.name)
            if not member.isfile() or member.size != FILES[name][0]:
                raise ValueError("Invalid release member")
            part = require_plain_path(directory / (name + ".extract"))
            with tar.extractfile(member) as src, part.open("wb") as dst:
                while block := src.read(BLOCK):
                    _check_cancel(cancel)
                    dst.write(block)
                    report(72 + int(25 * source.tell() / ARCHIVE[0]))
            if not _verified(part, FILES[name], cancel):
                raise ValueError("Extracted voice asset checksum mismatch")
            part.replace(require_plain_path(directory / name))
            if not names:
                return
    raise ValueError("Incomplete voice archive")


def _from_mirror(directory, cancel, report):
    base = os.environ.get("JARVIS_VOICE_MODEL_MIRROR", "").strip().rstrip("/") or MIRROR
    if not base.startswith("https://"):
        raise ValueError("Voice mirror requires HTTPS")
    total = sum(size for size, _ in FILES.values())
    done = 0
    for name, expected in FILES.items():
        path = require_plain_path(directory / name)
        if not _verified(path, expected, cancel):
            part = require_plain_path(directory / (name + ".part"))
            _download(f"{base}/{name}", part, expected, cancel,
                      lambda f: report(10 + int(87 * (done + expected[0] * f) / total)))
            part.replace(path)
        done += expected[0]


def install(data_dir=None, *, progress=None, cancel=None) -> dict:
    """Install or verify, removing staging files on completion, failure or cancellation."""
    last = -1

    def report(percent):
        nonlocal last
        if percent != last and progress:
            progress(percent)
        last = percent

    root = data_root(data_dir)
    with managed_tool_update(root) as inventory:
        deps, directory = _deps(root), model_dir(root)
        _clean_installer_remnants(deps, directory)
        try:
            _check_cancel(cancel)
            report(0)
            _install_deps(deps, cancel)
            try:
                _install_optional_codec(deps, cancel)
            except OSError:
                pass  # Optional codec failure must not disable the PCM runtime.
            marker = require_plain_path(deps / MARKER)
            if marker.is_file():
                inventory.record("voice-python", marker, "pip")
            report(10)
            directory.mkdir(parents=True, exist_ok=True)
            if not all(_verified(require_plain_path(directory / name), expected, cancel)
                       for name, expected in FILES.items()):
                try:
                    _from_archive(directory, cancel, report)
                except (OSError, EOFError, ValueError, tarfile.TarError, HTTPException):
                    _from_mirror(directory, cancel, report)
            inventory.record("voice-sensevoice", directory / "model.int8.onnx", "release")
        finally:
            _clean_installer_remnants(deps, directory)
        report(100)
        return {**_availability(deps, directory), "codec": _has_codec(deps)}


def uninstall(data_dir=None) -> dict:
    """Remove only the model tree and the package target created by this installer."""
    root = data_root(data_dir)
    with managed_tool_update(root) as inventory:
        deps, directory = _deps(root), model_dir(root)
        marker = require_plain_path(deps / MARKER)
        if marker.is_file():
            try:
                shutil.rmtree(deps)
            except PermissionError as exc:
                # Windows can delete the marker before reaching a DLL held by a HUD.
                marker.touch(exist_ok=True)
                raise RuntimeError("Close the desktop HUD and retry voice uninstall") from exc
        if directory.exists():
            shutil.rmtree(directory)
        inventory.forget("voice-python", "voice-sensevoice")
    importlib.invalidate_caches()
    return status(root)
