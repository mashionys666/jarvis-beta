"""Build the installed Windows launcher with the in-box .NET Framework compiler."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from core import proc
from core.paths import ROOT_DIR


def find_csc() -> Path:
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        raise FileNotFoundError(f".NET Framework compiler unavailable: {compiler}")
    return compiler


def assembly_version_source(version: str) -> str:
    if not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", version) or any(
        int(number) > 65534 for number in version.split(".")
    ):
        raise ValueError("Expected a numeric major.minor.patch version")
    return (
        "using System.Reflection;\n"
        f'[assembly: AssemblyVersion("{version}.0")]\n'
        f'[assembly: AssemblyFileVersion("{version}.0")]\n'
        f'[assembly: AssemblyInformationalVersion("{version}")]\n'
    )


def build_launcher(payload: Path, version: str) -> None:
    """Compile outside the payload, then replace only the finished Jarvis.exe."""
    payload = payload.resolve()
    metadata = assembly_version_source(version)
    icon = payload / "engine/app/jarvis.ico"
    if not icon.is_file():
        raise FileNotFoundError(icon)
    compiler = find_csc()
    with tempfile.TemporaryDirectory(dir=payload.parent) as work:
        attributes = Path(work) / "Version.cs"
        attributes.write_text(metadata, encoding="utf-8")
        output = Path(work) / "Jarvis.exe"
        proc.run([
            str(compiler), "/nologo", "/noconfig", "/target:winexe", "/platform:x64",
            "/codepage:65001", "/optimize+", "/reference:System.dll",
            "/reference:System.Windows.Forms.dll", f"/win32icon:{icon}", f"/out:{output}",
            str(ROOT_DIR / "launchers/windows/Launcher.cs"), str(attributes),
        ], cwd=work, check=True, timeout=120)
        output.replace(payload / "Jarvis.exe")
