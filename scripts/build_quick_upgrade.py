"""Rewrap the exact signed engine and interpreter from a verified official Windows setup."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import zipfile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import proc
from core.paths import ROOT_DIR, require_plain_path
from core.release_integrity import MANIFEST_FILENAME, verify_release_manifest
from scripts.windows_launcher import assembly_version_source, find_csc


def build(setup: Path, expected_sha256: str, output: Path) -> Path:
    data = require_plain_path(setup).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_sha256.lower():
        raise ValueError("The original setup must match the independently verified release digest.")
    output = require_plain_path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    source = ROOT_DIR / "launchers/windows"
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        work = Path(temp)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            # Setup contains a single ZIP resource. Preserve the runtime bytes verbatim.
            start = min(item.header_offset for item in archive.infolist())
            end = data.rfind(b"PK\x05\x06") + 22
            payload = data[start:end]
            for item in archive.infolist():
                if item.filename.startswith("engine/"):
                    archive.extract(item, work)
        engine = work / "engine"
        version = json.loads((engine / MANIFEST_FILENAME).read_bytes())["version"].removeprefix("v")
        if not verify_release_manifest(engine)["intact"]:
            raise ValueError("Invalid engine signature or file inventory")
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            if archive.testzip() or "runtime/pythonw.exe" not in archive.namelist():
                raise ValueError("Invalid bundled runtime")
        (work / "application.zip").write_bytes(payload)
        (work / "BuildInfo.cs").write_text(
            assembly_version_source(version) + 'internal static class BuildInfo {\n'
            f'public const string Version = "{version}";\n'
            f'public const string Sha256 = "{hashlib.sha256(payload).hexdigest()}";\n'
            '}\n', encoding="utf-8")
        args = [str(find_csc()), "/nologo", "/noconfig", "/target:winexe", "/platform:x64", "/optimize+",
                "/main:QuickUpgrade", "/codepage:65001", "/utf8output", "/out:QuickUpgrade.exe",
                *[f"/reference:{lib}.dll" for lib in
                  ("System", "System.Core", "System.Drawing", "System.Windows.Forms", "System.IO.Compression")],
                f"/win32icon:{engine / 'app/jarvis.ico'}", "/resource:application.zip,application.zip",
                f"/resource:{source.parent / 'quick_upgrade.py'},recovery.py", "BuildInfo.cs",
                *[str(source / f) for f in ("Setup.cs", "SetupShell.cs", "QuickUpgrade.cs")]]
        proc.run(args, cwd=work, env=dict(os.environ, TMP=temp, TEMP=temp), timeout=120, check=True)
        (work / "QuickUpgrade.exe").replace(output)
    return output


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("setup", type=Path)
    cli.add_argument("sha256")
    cli.add_argument("output", type=Path)
    options = cli.parse_args()
    print(build(options.setup.resolve(), options.sha256, options.output.resolve()))
