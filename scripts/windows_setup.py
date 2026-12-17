"""Build the per-user Windows installer from an already sanitized application."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile
import zipfile

from core import proc
from core.paths import require_plain_path
from scripts.windows_launcher import assembly_version_source, find_csc


_SOURCE = Path(__file__).resolve().parents[1] / "launchers" / "windows"


def _files(payload: Path):
    """Never follow a junction out of the staging tree, even on older Python."""
    for folder, dirs, files in os.walk(payload, onerror=_raise_io_error):
        for name in [*dirs, *files]:
            path = Path(folder, name)
            relative = path.relative_to(payload)
            info = path.lstat()
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(f"Refusing reparse point {relative}")
            if relative.parts[0] not in ("engine", "runtime") and relative.parts != ("Jarvis.exe",):
                raise ValueError(f"Unexpected application file {relative}")
            if (name.lower() in (".env", "instance", ".git", ".venv", "agents.local.md")
                    or relative.as_posix().lower() in ("engine/memory", "engine/dashboard")):
                raise ValueError(f"Private file in application {relative}")
            if stat.S_ISREG(info.st_mode):
                yield path, relative.as_posix()


def _raise_io_error(exc: OSError):
    raise exc


def build_setup(payload: Path, output: Path, version: str) -> None:
    """Compile two GUI executables and embed the verified application ZIP in Setup."""
    metadata = assembly_version_source(version)
    payload, output = require_plain_path(payload), require_plain_path(output)
    if output.is_relative_to(payload):
        raise ValueError("Installer output must be outside the payload")
    csc = find_csc()
    entries = sorted(_files(payload), key=lambda item: item[1])
    icon = payload / "engine/app/jarvis.ico"
    for required in (icon, payload / "Jarvis.exe", payload / "runtime/pythonw.exe"):
        if not required.is_file():
            raise FileNotFoundError(required)

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="jarvis-setup-", dir=output.parent) as folder:
        work = Path(folder)
        info = work / "BuildInfo.cs"
        archive = work / "payload.zip"

        def compile_gui(name: str, digest: str = "") -> Path:
            executable = work / name
            info.write_text(
                metadata +
                '[assembly: AssemblyProduct("Jarvis")]\n'
                f'[assembly: AssemblyTitle("{name}")]\n'
                'internal static class BuildInfo {\n'
                f'    public const string Version = "{version}";\n'
                f'    public const string Sha256 = "{digest}";\n'
                '}\n',
                encoding="utf-8",
            )
            command = [
                str(csc), "/nologo", "/noconfig", "/target:winexe", "/platform:x64", "/optimize+",
                "/codepage:65001", "/utf8output", "/reference:System.dll", "/reference:System.Core.dll",
                "/reference:System.Drawing.dll", "/reference:System.Windows.Forms.dll",
                "/reference:System.IO.Compression.dll",
                f"/win32icon:{icon}", f"/out:{executable}",
                "/resource:payload.zip,application.zip" if digest else "/define:UNINSTALLER",
                str(info), str(_SOURCE / "Setup.cs"), str(_SOURCE / "SetupShell.cs"),
            ]
            result = proc.run(command, cwd=work, capture_output=True, encoding="utf-8", timeout=300,
                              errors="replace", env=dict(os.environ, TMP=folder, TEMP=folder))
            if result.returncode:
                raise RuntimeError(f"Failed to compile {name}\n{result.stdout}\n{result.stderr}")
            return executable

        uninstall = compile_gui("Uninstall.exe")
        with zipfile.ZipFile(archive, "w", allowZip64=False) as package:
            for src, name in [*entries, (uninstall, uninstall.name)]:
                item = zipfile.ZipInfo(name)  # Fixed timestamp, stable archive order.
                item.compress_type = zipfile.ZIP_DEFLATED
                with src.open("rb") as source, package.open(item, "w") as target:
                    shutil.copyfileobj(source, target, 1024 * 1024)
        with archive.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        compile_gui("Jarvis-Setup.exe", digest).replace(output)
