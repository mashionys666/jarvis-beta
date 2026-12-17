"""Build an isolated x64 runtime from hash-pinned PSF archives and wheels."""
from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

from core import proc
from core.paths import require_plain_path

VERSION = "3.13.17"
PSF = f"https://www.python.org/ftp/python/{VERSION}/"
EMBED = f"python-{VERSION}-embed-amd64.zip"
TK = f"tcltk-{VERSION}.msi"
SOURCES = {
    EMBED: (PSF + EMBED, "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"),
    TK: (PSF + "amd64/tcltk.msi", "ae3e5f9dd998b36d14655cd3444d0af906c1849c60aee40994eeb1e460a3cabf"),
}
LOCK = Path(__file__).with_name("windows-runtime.lock.txt")


def sha256(file: Path) -> str:
    with file.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def fetch_inputs(cache: Path, offline: bool) -> list[Path]:
    cache = require_plain_path(cache)
    cache.mkdir(exist_ok=True, parents=True)
    for name, (url, digest) in SOURCES.items():
        path = require_plain_path(cache / name)
        if not path.exists() and not offline:
            with tempfile.TemporaryDirectory(dir=cache) as tmp:
                part = Path(tmp) / name
                with urllib.request.urlopen(url, timeout=90) as response, part.open("wb") as out:
                    shutil.copyfileobj(response, out)
                if sha256(part) != digest:
                    raise ValueError(f"Download hash mismatch: {name}")
                part.replace(path)
        if not path.is_file() or sha256(path) != digest:
            raise ValueError(f"Missing or incorrect runtime archive: {name}")
    pins = {}
    for line in LOCK.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            spec, digest = line.split(" --hash=sha256:")
            pins[spec.replace("==", "-") + "-"] = digest
    if not offline and any(not list(cache.glob(prefix + "*.whl")) for prefix in pins):
        proc.run([sys.executable, "-m", "pip", "--isolated", "download", "--disable-pip-version-check",
                  "--no-cache-dir", "--only-binary=:all:", "--require-hashes", "--no-deps",
                  "--dest", str(cache), "-r", str(LOCK)], check=True, timeout=600)
    wheels = []
    for prefix, digest in pins.items():
        matches = list(cache.glob(prefix + "*.whl"))
        if len(matches) != 1 or sha256(require_plain_path(matches[0])) != digest:
            raise ValueError(f"Missing, ambiguous or incorrect wheel: {prefix}*.whl")
        wheels.extend(matches)
    return wheels


def _read_tk_package(msi_file: Path, cab: Path) -> list[tuple[str, Path]]:
    """Read PSF's MSI as a database only, never execute installation actions."""
    msi = ctypes.WinDLL("msi")
    number = ctypes.c_uint
    ref = ctypes.byref

    def check(rc):
        if rc:
            raise OSError(rc, "Cannot read PSF Tcl/Tk package")

    @contextmanager
    def handle(open_fn, *args):
        value = number()
        check(open_fn(*args, ref(value)))
        try:
            yield value
        finally:
            msi.MsiCloseHandle(value)

    def rows(table, columns):
        query = "SELECT " + ",".join(chr(96) + col + chr(96) for col in columns) + " FROM " + chr(96) + table + chr(96)
        with handle(msi.MsiDatabaseOpenViewW, db, query) as view:
            check(msi.MsiViewExecute(view, 0))
            while True:
                record = number()
                rc = msi.MsiViewFetch(view, ref(record))
                if rc == 259:
                    return
                check(rc)
                try:
                    values = []
                    for index in range(1, len(columns) + 1):
                        if columns[index - 1] == "Data":
                            if values[0] == "cab1.cab":
                                with cab.open("xb") as stream:
                                    buf = ctypes.create_string_buffer(65536)
                                    while True:
                                        size = number(len(buf))
                                        check(msi.MsiRecordReadStream(record, index, buf, ref(size)))
                                        if not size.value:
                                            break
                                        stream.write(buf.raw[:size.value])
                            continue
                        buf = ctypes.create_unicode_buffer(1024)
                        size = number(len(buf))
                        check(msi.MsiRecordGetStringW(record, index, buf, ref(size)))
                        values.append(buf.value)
                    yield values
                finally:
                    msi.MsiCloseHandle(record)

    with handle(msi.MsiOpenDatabaseW, str(msi_file), None) as db:
        list(rows("_Streams", ["Name", "Data"]))
        dirs = {key: (parent, name.split("|")[-1]) for key, parent, name in
                rows("Directory", ["Directory", "Directory_Parent", "DefaultDir"])}
        components = dict(rows("Component", ["Component", "Directory_"]))
        files = list(rows("File", ["File", "Component_", "FileName"]))
    result = []
    for key, component, name in files:
        directory = components[component]
        path = Path(name.split("|")[-1])
        while directory not in {"InstallDirectory", "TARGETDIR"}:
            directory, part = dirs[directory]
            path = part / path
        if path.parts[0] == "DLLs" and path.suffix in (".pyd", ".dll"):
            path = Path(path.name)
        elif path.parts[:2] not in (("Lib", "tkinter"), ("tcl", "tcl8.6"), ("tcl", "tk8.6"), ("tcl", "tcl8")):
            continue
        if path.anchor or ".." in path.parts or Path(key).name != key:
            raise ValueError("Unexpected Tcl/Tk file path")
        result.append((key, path))
    return result


def build_runtime(payload: Path, cache: Path, *, offline=False) -> dict:
    if sys.platform != "win32" or sys.version_info[:2] != (3, 13) or sys.maxsize < 2**32:
        raise RuntimeError("Build with 64-bit CPython 3.13 for Windows")
    wheels = fetch_inputs(cache, offline)
    runtime = payload / "runtime"
    runtime.mkdir(parents=True)
    with zipfile.ZipFile(cache / EMBED) as archive:
        archive.extractall(runtime)
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        cab = Path(tmp) / "tk.cab"
        files = _read_tk_package(cache / TK, cab)
        expand = Path(os.environ["SystemRoot"]) / "System32" / "expand.exe"
        proc.run([str(expand), str(cab), "-F:*", tmp], check=True, capture_output=True, timeout=60)
        for key, rel in files:
            dest = runtime / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(tmp) / key, dest)
    # Use only immutable import trees. Do not generate console entry points with
    # absolute build-machine paths. The locked wheels have no .data import files.
    site = runtime / "Lib/site-packages"
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as archive:
            for item in archive.infolist():
                parts = item.filename.split("/")
                if parts[0].endswith(".data"):
                    if parts[1] in {"purelib", "platlib"}:
                        raise ValueError("Unexpected wheel layout: " + wheel.name)
                    continue
                archive.extract(item, site)
    (runtime / "python313._pth").write_text(
        "python313.zip\n.\nLib\nLib/site-packages\n../engine\n", encoding="utf-8", newline="\n")
    return {f.name: sha256(f) for f in [cache / EMBED, cache / TK, *wheels]}


def probe_runtime(payload: Path) -> str:
    code = """
import pathlib, sys, tkinter, sqlite3, ssl, pip
import numpy, psutil, yaml, fpdf, openpyxl, docx, PIL.ImageTk
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
root = pathlib.Path(sys.executable).resolve().parents[1]
assert sys.flags.isolated and sys.flags.no_site and sys.flags.ignore_environment
assert all(pathlib.Path(p).resolve().is_relative_to(root) for p in sys.path)
assert numpy.dot([2], [3]) == 6
assert len(Ed25519PrivateKey.generate().sign(b'probe')) == 64
print(sys.version.split()[0], tkinter.Tcl().eval('info patchlevel'), numpy.__version__, PIL.__version__)
"""
    env = {k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP", "WINDIR") if k in os.environ}
    env["PATH"] = str(Path(env["SystemRoot"]) / "System32")
    result = proc.run([str(payload / "runtime/python.exe"), "-B", "-c", code], cwd=payload, env=env,
                      capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError("Embedded import probe failed: " + result.stderr.decode("utf-8", "replace"))
    return result.stdout.decode("ascii").strip()
