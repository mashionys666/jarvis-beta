"""Build the per-user Windows application from the strict public export."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import proc
from core.paths import ROOT_DIR, require_plain_path
from scripts.export_public_repo import export_public_repo
from scripts.privacy_scan import is_link
from scripts.windows_launcher import assembly_version_source, build_launcher, find_csc
from scripts.windows_runtime import LOCK, VERSION, build_runtime, probe_runtime, sha256
from scripts.windows_setup import build_setup

# A change to the public Python dependencies requires reviewing the wheel lock.
REQUIREMENTS_SHA256 = "0faa9fa782ff8977d3d373f401dfb3c4d8678d3eb1910b5294836cbf8a9e9c1e"
PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9-]+ )*PRIVATE " rb"KEY-----\s+[a-zA-Z0-9/+]{12,}")
PRIVATE_DIRS = {
    "instance", "memory", "logs", "orders", "inbox", "workspace", "dashboard", "scratch",
    "toolchain", ".git", ".venv", ".tls", ".ssh", ".jarvis_sovereign", ".aws",
}
PRIVATE_NAMES = {
    "agents.local.md", ".privacy_rules.local.json", "brain_config.json", ".brain_config.json",
    ".cockpit_auth.json", ".model_catalog.json", ".agent_identity.json", ".jarvis_lang",
    "persona_model.md", "special_dates.json", "cloud_brief.md", "id_rsa", "id_ed25519",
}


def check_file(rel: str, content: bytes) -> None:
    parts = rel.replace("\\", "/").casefold().split("/")
    name = parts[-1]
    template = parts[:2] == ["engine", "templates"]
    if (set(parts) & PRIVATE_DIRS or name in PRIVATE_NAMES
            or name == ".env" or name.startswith(".env.") and parts != ["engine", "templates", ".env.example"]
            or name.endswith((".pfx", ".p12", ".key", ".dpapi", ".kdbx", ".sqlite", ".sqlite3", ".db"))
            or name.endswith(".pem") and rel.casefold() != "runtime/lib/site-packages/pip/_vendor/certifi/cacert.pem"
            or (parts[0] == "engine" and not template and
                ("vault" in parts or name in {"today.md", "profile.md", "rules.md", "heartbeat.md", "config.toml"}))
            or PRIVATE_KEY.search(content) or PRIVATE_KEY.search(content.replace(b"\x00", b""))):
        raise ValueError(f"Private artifact in payload: {rel}")


def inventory(payload: Path) -> dict:
    """Independently check the final files, including binary and hidden paths."""
    hashes = {}
    size = 0
    for path in payload.rglob("*"):
        rel = path.relative_to(payload).as_posix()
        if is_link(path):
            raise ValueError(f"Unexpected link: {rel}")
        if path.is_dir():
            if set(rel.casefold().split("/")) & PRIVATE_DIRS:
                raise ValueError(f"Unexpected data directory: {rel}")
            continue
        if rel != "Jarvis.exe" and not rel.startswith(("engine/", "runtime/")):
            raise ValueError(f"Unexpected payload file: {rel}")
        if path.stat().st_nlink > 1:
            raise ValueError(f"Unexpected hard link: {rel}")
        raw = path.read_bytes()
        check_file(rel, raw)
        hashes[rel] = hashlib.sha256(raw).hexdigest()
        size += len(raw)
    return {"sha256": dict(sorted(hashes.items())), "bytes": size, "count": len(hashes)}


def _stage_engine(target: Path) -> int:
    report = export_public_repo(target, strict_scan=True)
    scan = report.get("privacy_scan", {})
    if (not report["ok"] or not scan.get("strict") or scan.get("blocking_findings") != []
            or scan.get("profile", "public") != "public"):
        locations = [(f["file"], f["line"], f["rule"]) for f in scan.get("blocking_findings", [])]
        raise ValueError(f"Public export failed: {report.get('error', '')} {locations[:10]}")
    from app.cockpit_native import validate_bundle

    validate_bundle(target)
    requirements = (target / "requirements.txt").read_text(encoding="utf-8").encode("utf-8")
    if hashlib.sha256(requirements).hexdigest() != REQUIREMENTS_SHA256:
        raise ValueError("requirements.txt changed. Review scripts/windows-runtime.lock.txt first.")
    for path in ("jarvis_ctl.py", "app/jarvis_hud.py", "scripts/cockpit_server.py", "launchers/windows_entry.py",
                 "core/windows_install.py", "app/jarvis.ico", "core/updater.py", "templates/.env.example"):
        if not (target / path).is_file():
            raise ValueError("Incomplete public export: " + path)
    return scan["files_scanned"]


def test_environment(user: Path) -> dict[str, str]:
    environment = {k: os.environ[k] for k in (
        "SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "ProgramFiles", "ProgramFiles(x86)",
        "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
    ) if k in os.environ}
    for name in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "HOME"):
        environment[name] = str(user)
    environment.update(PATH=str(Path(environment["SystemRoot"]) / "System32"),
                       JARVIS_TEST_MODE="1", JARVIS_BOOTSTRAP_HEADLESS="1")
    return environment


def _attach_signature(engine: Path, source: Path, version: str) -> None:
    """Only import metadata. Verify it against a fresh, strictly screened export."""
    from core.release_integrity import RELEASE_FILES, MANIFEST_FILENAME, verify_release_manifest

    for rel in RELEASE_FILES:
        src = require_plain_path(source / rel)
        dest = engine / rel
        dest.parent.mkdir(exist_ok=True, parents=True)
        with dest.open("xb") as writer:
            writer.write(src.read_bytes())
    if (verify_release_manifest(engine)["status"] != "official_intact"
            or json.loads((engine / MANIFEST_FILENAME).read_bytes())["version"] != version
            or (engine / RELEASE_FILES[1]).read_bytes() != (engine / RELEASE_FILES[2]).read_bytes()):
        raise ValueError("Signed version or engine inventory mismatch")


def build(version: str, *, offline: bool = False, signed_source: Path | None = None) -> Path:
    assembly_version_source(version)
    build_dir = require_plain_path(ROOT_DIR / "build")
    dist = require_plain_path(ROOT_DIR / "dist")
    for folder in (build_dir, dist):
        folder.mkdir(exist_ok=True)
    stem = "Jarvis-Setup-" + version
    with tempfile.TemporaryDirectory(prefix="win-", dir=build_dir) as temp:
        workspace = Path(temp)
        payload = workspace / "payload"
        scanned = _stage_engine(payload / "engine")
        # Keep the installer baseline for both signed releases and development builds.
        from core.release_integrity import compute_canonical_sha256, iter_managed_engine_files
        engine = payload / "engine"
        if signed_source is not None:
            _attach_signature(engine, signed_source, version)
        baseline = {rel: compute_canonical_sha256(path) for rel, path in iter_managed_engine_files(engine)}
        (engine / ".setup-baseline.json").write_text(
            json.dumps(dict(version=version, files=baseline), sort_keys=True), encoding="utf-8")
        print(f"Strict public export passed ({scanned} scanned)", flush=True)
        inputs = build_runtime(payload, build_dir / "windows-cache", offline=offline)
        print("Bundled Python, Tcl, NumPy, Pillow:", probe_runtime(payload), flush=True)
        build_launcher(payload, version)
        profile = workspace / "test-profile"
        profile.mkdir()
        proc.run([str(payload / "Jarvis.exe"), "--self-test"], cwd=profile, env=test_environment(profile),
                 check=True, timeout=90)
        if (profile / "JarvisOS").exists():
            raise ValueError("Self-test unexpectedly initialized user data")
        files = inventory(payload)
        setup = workspace / (stem + ".exe")
        build_setup(payload, setup, version)
        digest = sha256(setup)
        manifest = {
            "version": version, "platform": "win-amd64", "python": VERSION,
            "inputs": inputs, "compiler_sha256": sha256(find_csc()), "lock_sha256": sha256(LOCK),
            "requirements_sha256": REQUIREMENTS_SHA256, "authenticode": False, "engine_signed": signed_source is not None,
            "public_strict_scan": {"scanned": scanned, "blocking": 0},
            "payload": files, "installer": {"name": setup.name, "bytes": setup.stat().st_size, "sha256": digest},
        }
        checksum = workspace / (setup.name + ".sha256")
        checksum.write_text(f"{digest}  {setup.name}\n", encoding="utf-8", newline="\n")
        record = workspace / (stem + ".manifest.json")
        record.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        for file in (record, checksum, setup):
            file.replace(require_plain_path(dist / file.name))
    print(f"{dist / setup.name}\nSHA256 {digest}")
    return dist / setup.name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default="1.5.0", help="numeric major.minor.patch")
    parser.add_argument("--offline", action="store_true", help="only use verified files from build/windows-cache")
    parser.add_argument("--signed-source", type=Path, help="public export with the matching signed release inventory")
    args = parser.parse_args()
    build(args.version, offline=args.offline, signed_source=args.signed_source)
