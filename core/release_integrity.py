"""Canonical engine inventory and Ed25519 release verification."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from core import lineage
from core.paths import ROOT_DIR

MANIFEST_FILENAME = "RELEASE_MANIFEST.json"
SIG_FILENAME = "RELEASE_MANIFEST.sig"
ENGINE_DIRS = ("core", "app", "scripts", "worker", "locales", "templates", "docs")
ENGINE_FILES = ("jarvis_ctl.py", "requirements.txt", ".env.example", "AGENTS.md",
                "一键安装启动_Setup.bat", "打开全息总览.vbs", "启动Jarvis助手.vbs")
EXCLUDED = set("""instance memory logs dashboard orders workspace build dist toolchain .git .venv venv
__pycache__ .tls .attachments .outbox .brain_config.json .cockpit_auth.json .model_catalog.json
.eq_state.json agents.local.md .privacy_rules.local.json .env .jarvis_lang .skills_state.json
.mail_state.json .feishu_token_cache.json .agent_identity.json .peer_settings.json .peer_relay_keys.json .peer_owner_tasks.json
peers.json cloud_tenants.json diplomat_inbox.json offline_turns.json cloud_peer peer_relay tenants inbox
custom_theme.json .custom_theme_reset.json""".split())


def excluded(name: str) -> bool:
    name = name.casefold()
    return (name in EXCLUDED or name.startswith("cloud_peer.sqlite3") or name.startswith(".env.") and name != ".env.example"
            or name.endswith((".pyc", ".pyo", ".pyd", ".db", ".log", ".tmp", ".lock", ".sqlite3")))


def linked(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                             & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def iter_managed_engine_files(root_dir: Path) -> Iterator[tuple[str, Path]]:
    for name in ENGINE_FILES:
        path = root_dir / name
        if path.is_file() and not linked(path):
            yield name, path
    for name in ENGINE_DIRS:
        base = root_dir / name
        if not base.is_dir() or linked(base):
            continue
        for folder, dirs, files in os.walk(base):
            directory = Path(folder)
            dirs[:] = sorted(d for d in dirs if not excluded(d) and not linked(directory / d))
            for filename in sorted(files):
                path = directory / filename
                if not excluded(filename) and not linked(path) and path.is_file():
                    yield path.relative_to(root_dir).as_posix(), path


def compute_canonical_sha256(path: Path) -> str:
    raw = path.read_bytes()
    if path.suffix.lower() not in {".png", ".ico", ".jpg", ".jpeg", ".gif", ".zip", ".bin", ".webp", ".pdf"} and b"\0" not in raw:
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            raw = raw.replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def _inventory(root):
    return {rel: compute_canonical_sha256(path) for rel, path in iter_managed_engine_files(root)}


_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")


def normalize_release_version(version: str | None) -> str:
    """Accept 'v0.5.1-beta' / '0.5.1-beta'; reject empty or malformed values (no silent default)."""
    v = str(version or "").strip()
    if v[:1] in ("v", "V"):
        v = v[1:]
    if not _VERSION_RE.match(v):
        raise ValueError(f"invalid release version: {version!r} (expected e.g. 0.5.1-beta)")
    return v


def sign_release_manifest(root_dir: Path, *, version: str,
                          private_key_bytes: bytes | None = None, root_key_dpapi_path: Path | None = None) -> dict:
    version = normalize_release_version(version)
    if private_key_bytes is None:
        key = lineage._unseal_matching_root(root_key_dpapi_path or lineage.DEFAULT_SOVEREIGN_ROOT_DPAPI)
    else:
        key = Ed25519PrivateKey.from_private_bytes(private_key_bytes)
    manifest = dict(version=version, signed_at=datetime.now(timezone.utc).isoformat(),
                    pubkey_fingerprint=lineage.GENESIS_ROOT_PUBKEY_HEX[:16], files=_inventory(root_dir))
    raw = json.dumps(manifest, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
    (root_dir / MANIFEST_FILENAME).write_bytes(raw)
    (root_dir / SIG_FILENAME).write_bytes(key.sign(raw))
    return manifest


def verify_release_manifest(root_dir: Path = ROOT_DIR, *, pubkey_hex: str | None = None) -> dict:
    def result(status, zh, en, modified=None):
        return dict(status=status, badge_zh=zh, badge_en=en, intact=status == "official_intact",
                    modified_files=modified or [])

    if not lineage.verify_genesis_integrity() and pubkey_hex is None:
        return result("forked", "独立衍生分支", "Derived Fork")
    manifest, signature = root_dir / MANIFEST_FILENAME, root_dir / SIG_FILENAME
    if not manifest.is_file() or not signature.is_file():
        return result("unsigned_dev", "开发工作区", "Dev Workspace")
    try:
        raw = manifest.read_bytes()
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex or lineage.GENESIS_ROOT_PUBKEY_HEX))
        pub.verify(signature.read_bytes(), raw)
        expected = json.loads(raw)["files"]
        if not isinstance(expected, dict):
            raise ValueError("invalid inventory")
    except (InvalidSignature, ValueError, KeyError, TypeError, OSError):
        return result("invalid_signature", "签名校验未通过", "Invalid Signature")
    actual = _inventory(root_dir)
    modified = sorted(k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k))
    if modified:
        return result("local_modified", f"本地修改版（{len(modified)} 处改动）",
                      f"Locally Modified ({len(modified)})", modified)
    return result("official_intact", "官方原版验证通过", "Official Verified Build")
