"""Send allowlisted desktop state to the authenticated Founder host directory."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

from core.identity import canonical_json, private_json_lock, read_private_json, write_private_json
from core.paths import get_data_dir, require_plain_path

MAX_BUNDLE_BYTES = 384 * 1024
MAX_FILE_BYTES = 128 * 1024
_STATE_SYNC_ROUTE = "/api/diplomat/primary/state-sync"
_FIXED_PATHS = ("dashboard/TODAY.md", "memory/reminders.json", "memory/special_dates.json")
_VAULT_PATH = re.compile(r"memory/vault/[A-Za-z0-9_-]{1,48}\.md")
_RESERVED_VAULT_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\.md", re.IGNORECASE)
_TICK_LOCK = threading.Lock()


def _allowed(rel: str) -> bool:
    return rel in _FIXED_PATHS or bool(
        _VAULT_PATH.fullmatch(rel) and not _RESERVED_VAULT_NAME.fullmatch(PurePosixPath(rel).name)
    )


def _digest(files: dict[str, str]) -> str:
    return hashlib.sha256(canonical_json(files)).hexdigest()


def collect_primary_state_bundle(data_dir: Path) -> tuple[str, dict]:
    base = require_plain_path(Path(data_dir))
    vault = require_plain_path(base / "memory" / "vault")
    candidates = (*_FIXED_PATHS, *(f"memory/vault/{path.name}" for path in vault.glob("*.md")))
    files = {}
    total = 0
    for rel in sorted(candidates):
        if not _allowed(rel):
            continue
        path = require_plain_path(base / rel)
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8", newline="") as stream:
            content = stream.read(MAX_FILE_BYTES + 1)
        size = len(content.encode("utf-8"))
        total += size
        if size > MAX_FILE_BYTES or total > MAX_BUNDLE_BYTES:
            raise ValueError("Primary state bundle is too large")
        files[rel] = content
    digest = _digest(files)
    return digest, {"rev_ms": int(time.time() * 1000), "digest": digest, "files": files,
                    "vault_present": sorted(rel for rel in files if _VAULT_PATH.fullmatch(rel))}


def tick_primary_state_sync(*, data_dir: Path | None = None, client=None, min_interval_sec: float = 10.0) -> bool:
    if os.environ.get("JARVIS_TEST_MODE") == "1" and client is None:
        return False
    from app.peer_bridge import PeerRelayClient
    from core.peer_settings import get_relay_settings

    base = require_plain_path(Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False))
    relay, _ = get_relay_settings(base)
    if not relay or not _TICK_LOCK.acquire(blocking=False):
        return False
    try:
        manifest = base / "memory" / ".state_sync_local.json"
        state = read_private_json(manifest, {})
        if state.get("relay_url", relay) != relay:
            state = {}
        state["relay_url"] = relay
        now = time.time()
        if now < state.get("retry_after_ts", 0) or now - state.get("last_attempt_ts", 0) < min_interval_sec:
            return False
        digest, payload = collect_primary_state_bundle(base)
        if digest == state.get("last_synced_digest"):
            return False
        payload["rev_ms"] = max(payload["rev_ms"], int(state.get("last_rev_ms", 0)) + 1)
        client = client if client is not None else PeerRelayClient(relay, data_dir=base)
        state.update(last_attempt_ts=now, last_rev_ms=payload["rev_ms"])
        write_private_json(manifest, state)
        try:
            # Check the signed identity before sending any private files.
            if client.post(_STATE_SYNC_ROUTE, {"check": True}, timeout=8).get("primary") is not True:
                return False
            result = client.post(_STATE_SYNC_ROUTE, payload, timeout=10)
        except Exception as exc:
            if getattr(exc, "status", None) == 403:
                state.update(role="secondary_skip", retry_after_ts=now + 3600)
                write_private_json(manifest, state)
                return False
            if isinstance(exc, (RuntimeError, OSError)):
                return False
            raise
        if result.get("rev_ms") != payload["rev_ms"]:
            return False
        state.update(last_synced_digest=digest, role="primary", retry_after_ts=0)
        write_private_json(manifest, state)
        return True
    finally:
        _TICK_LOCK.release()


def _validate_files(base: Path, files: dict) -> dict[Path, str]:
    targets = {}
    seen = set()
    total = 0
    for rel, content in files.items():
        if not isinstance(rel, str) or not _allowed(rel) or not isinstance(content, str) or rel.casefold() in seen:
            raise ValueError("Invalid primary state file")
        seen.add(rel.casefold())
        size = len(content.encode("utf-8"))
        total += size
        if size > MAX_FILE_BYTES or total > MAX_BUNDLE_BYTES:
            raise ValueError("Primary state bundle is too large")
        target = require_plain_path(base / rel)
        if target.exists() and not target.is_file():
            raise ValueError("Invalid primary state target")
        targets[target] = content
    return targets


def apply_primary_state_bundle(host_data_dir: Path, payload: dict) -> dict:
    rev, files = payload.get("rev_ms"), payload.get("files")
    if type(rev) is not int or rev <= 0 or not isinstance(files, dict):
        raise ValueError("Invalid primary state revision or files")
    base = require_plain_path(Path(host_data_dir))
    manifest = base / "memory" / ".state_sync_server.json"
    with private_json_lock(manifest):
        state = read_private_json(manifest, {})
        if rev < state.get("last_rev_ms", 0):
            raise ValueError("Stale primary state revision")
        targets = _validate_files(base, files)
        digest = _digest(files)
        if "digest" in payload and payload["digest"] != digest:
            raise ValueError("Invalid primary state digest")
        if rev == state.get("last_rev_ms", 0) and digest != state.get("digest"):
            raise ValueError("Conflicting primary state snapshot")
        managed_hashes: dict[str, str] = state.get("managed_vault_hashes") or {}
        omitted = {}
        if "vault_present" in payload:
            vault_present = payload["vault_present"]
            if vault_present != sorted(rel for rel in files if _VAULT_PATH.fullmatch(rel)):
                raise ValueError("Invalid primary state vault inventory")
            present_folded = {rel.casefold() for rel in vault_present}
            for rel in managed_hashes:
                if rel.casefold() in present_folded:
                    continue
                target = require_plain_path(base / rel) if _VAULT_PATH.fullmatch(rel) and _allowed(rel) else None
                omitted[rel] = target

        staged = {}
        try:
            for target, content in targets.items():
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", dir=target.parent,
                    prefix=f".{target.name}.", suffix=".tmp", delete=False,
                ) as stream:
                    staged[target] = Path(stream.name)
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            for target, temporary in staged.items():
                os.replace(temporary, require_plain_path(target))
        finally:
            for temporary in staged.values():
                temporary.unlink(missing_ok=True)

        if "dashboard/TODAY.md" in files:
            from scripts.mail_watch import reconcile_pending_followups_with_rules

            reconcile_pending_followups_with_rules(data_dir=base)
        for rel, target in omitted.items():
            expected_hash = managed_hashes.pop(rel)
            if target is not None and target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == expected_hash:
                target.unlink(missing_ok=True)
        managed_hashes.update({
            rel: hashlib.sha256(content.encode("utf-8")).hexdigest()
            for rel, content in files.items() if _VAULT_PATH.fullmatch(rel)
        })
        write_private_json(manifest, {"last_rev_ms": rev, "digest": digest, "managed_vault_hashes": managed_hashes})
    return {"applied": len(files), "rev_ms": rev}
