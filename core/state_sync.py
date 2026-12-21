"""Primary-only, opt-in state projection over the sealed relay."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path

from core import cloud_zoning as zoning
from core.identity import canonical_json, private_json_lock, read_private_json, write_private_json
from core.paths import get_data_dir, require_plain_path
from core.personal_vault import Vault
from core.schedule import reminder_handoff as alarms

_STATE_SYNC_ROUTE = "/api/diplomat/primary/state-sync"
_TICK_LOCK = threading.Lock()
_LOCAL_ONLY = "memory/.disable_cloud_state_sync"


def _local_only(base: Path) -> bool:
    """An instance-local veto. Never post an empty replacement for an existing mirror."""
    try:
        (base / _LOCAL_ONLY).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _digest(files):
    return hashlib.sha256(canonical_json(files)).hexdigest()


def collect_primary_state_bundle(data_dir: Path) -> tuple[str, dict]:
    if _local_only(data_dir):
        raise PermissionError("Cloud state sync is disabled locally")
    # Historical snapshot builder for offline migration. Never POST this bundle.
    files = zoning.project(data_dir, include_schedules=True)
    digest = _digest(files)
    return digest, {"rev_ms": int(time.time() * 1000), "digest": digest, "files": files,
                    "vault_present": sorted(rel for rel in files if zoning.CAPSULE.fullmatch(rel))}


def primary_sync_status(vault: Vault) -> dict:
    """Advertise custody only over the primary's authenticated channel."""
    with private_json_lock(vault.meta):
        info = vault.info()
        enabled = info["enabled"] and info["status"] == "active"
        mirror = vault.get("mirror.json", {}) if enabled else {}
        return {"primary": True, "enabled": enabled, "digest": mirror.get("digest"),
                "rev_ms": mirror.get("rev_ms", 0), "synced_at": info.get("synced_at") or 0,
                **alarms.receipts(mirror)}


def tick_primary_state_sync(*, data_dir: Path | None = None, client=None, min_interval_sec: float = 10.0) -> bool:
    if os.environ.get("JARVIS_TEST_MODE") == "1" and client is None:
        return False
    from core.peer_relay import PeerRelayClient
    from core.peer_settings import get_relay_settings

    base = require_plain_path(Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False))
    if _local_only(base):
        return False
    relay, _ = get_relay_settings(base)
    if not relay or not _TICK_LOCK.acquire(blocking=False):
        return False
    try:
        manifest = base / "memory" / ".state_sync_local.json"
        state = read_private_json(manifest, {})
        if state.get("relay_url") != relay:
            state = {"relay_url": relay}
        now = time.time()
        if now < state.get("retry_after_ts", 0) or now - state.get("last_attempt_ts", 0) < min_interval_sec:
            return False
        client = client if client is not None else PeerRelayClient(relay, data_dir=base)
        state["last_attempt_ts"] = now
        try:
            auth = client.post(_STATE_SYNC_ROUTE, {"check": True}, timeout=8)
            if auth.get("primary") is not True or auth.get("enabled") is not True:
                state.update(role="disabled", retry_after_ts=now + 60)
                return False
            files = zoning.project(base)
            if _local_only(base):
                return False
            parent = auth.get("rev_ms", 0)
            rev = max(int(time.time() * 1000), parent + 1, state.get("last_rev_ms", 0) + 1)
            negotiated = type(auth.get("handoff")) is int and auth["handoff"] == alarms.PROTOCOL
            if not negotiated:
                # A blind replacement could either wipe or duplicate the older mirror.
                state.update(role="upgrade_required", retry_after_ts=now + 300)
                return False
            pending_release = alarms.stage(base, files, auth, relay, rev)
            digest = _digest(files)
            if not pending_release and digest == auth.get("digest") and now - auth.get("synced_at", 0) < 12 * 3600:
                return False
            payload = {"rev_ms": rev, "digest": digest, "files": files, "parent_rev": parent,
                       "view": alarms.custody_digest(auth),
                       "handoff": alarms.PROTOCOL, "vault_present": sorted(r for r in files if zoning.CAPSULE.fullmatch(r))}
            state.update(last_rev_ms=rev)
            if _local_only(base):
                return False
            result = client.post(_STATE_SYNC_ROUTE, payload, timeout=10)
            if result.get("rev_ms") != rev or result.get("digest") != digest:
                return False
            alarms.reconcile(base, result, relay)
            state.update(last_synced_digest=digest, role="primary", retry_after_ts=0)
            return True
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if getattr(exc, "status", None) == 403:
                state.update(role="secondary_skip", retry_after_ts=now + 3600)
            elif getattr(exc, "status", None) == 426:
                state.update(role="upgrade_required", retry_after_ts=now + 300)
            else:
                state.update(role="sync_error", retry_after_ts=now + 30)
            return False
        finally:
            write_private_json(manifest, state)
    finally:
        _TICK_LOCK.release()


def apply_primary_state_bundle(vault: Vault, payload: dict, *, network=False) -> dict:
    """Replace one authenticated snapshot, including removals, in one atomic write."""
    if not isinstance(vault, Vault) or set(payload) - {
            "rev_ms", "digest", "files", "vault_present", "handoff", "parent_rev", "view"}:
        raise ValueError("Invalid snapshot target")
    rev, files = payload.get("rev_ms"), payload.get("files")
    if type(rev) is not int or not 0 < rev < 2**63:
        raise ValueError("Invalid primary revision")
    zoning.validate(files)
    negotiated = type(payload.get("handoff")) is int and payload["handoff"] == alarms.PROTOCOL
    if "handoff" in payload and not negotiated:
        raise ValueError("Unsupported handoff version")
    if network and (zoning.DATES in files or (not negotiated and zoning.REMINDERS in files)):
        raise ValueError("Legacy alarm projection not accepted")
    inventory = sorted(rel for rel in files if zoning.CAPSULE.fullmatch(rel))
    if payload.get("vault_present", inventory) != inventory:
        raise ValueError("Invalid vault inventory")
    digest = _digest(files)
    if payload.get("digest", digest) != digest:
        raise ValueError("Invalid primary state digest")
    with private_json_lock(vault.meta):
        policy = vault.info()
        current = vault.get("mirror.json", {})
        if rev < current.get("rev_ms", 0):
            raise ValueError("Stale primary revision")
        if rev == current.get("rev_ms") and digest != current["digest"]:
            raise ValueError("Conflicting primary state snapshot")
        if network and not negotiated and current.get("handoff"):
            raise ValueError("A legacy desktop cannot revoke alarm custody")
        if negotiated:
            if rev == current.get("rev_ms"):
                return {"applied": len(files), "rev_ms": rev, "digest": digest, **alarms.receipts(current)}
            parent = payload.get("parent_rev")
            if type(parent) is not int or parent != current.get("rev_ms", 0):
                raise ValueError("Stale handoff parent")
            if current.get("reminder_cursor") and payload.get("view") != alarms.custody_digest(alarms.receipts(current)):
                raise ValueError("Alarm ownership changed during handoff")
        # Preserve the cloud firing cursor across unchanged desktop publications.
        previous = current.get("files", {})
        reminders = files.get(zoning.REMINDERS)
        state = {"rev_ms": rev, "digest": digest, "files": files}
        if files.get(zoning.DATES) == previous.get(zoning.DATES):
            state["date_cursor"] = current.get("date_cursor")
        if negotiated:
            state["handoff"] = alarms.PROTOCOL
            alarms.merge_cursors(current, state)
        elif reminders and current.get("reminder_cursor") is not None:
            import json
            old = {row["id"]: row for row in json.loads(previous.get(zoning.REMINDERS, "[]"))}
            advanced = {row["id"]: row for row in current["reminder_cursor"]}
            state["reminder_cursor"] = [
                advanced.get(row["id"], row) if old.get(row["id"]) == row else row
                for row in json.loads(reminders)
            ]
        vault.put("mirror.json", state)
        policy["synced_at"] = time.time()
        write_private_json(vault.meta, policy)
    return {"applied": len(files), "rev_ms": rev, **({"digest": digest, **alarms.receipts(state)} if negotiated else {})}
