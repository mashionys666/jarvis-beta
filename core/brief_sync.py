"""Short-lived primary briefing. No access to private memory or alarm ownership."""
from __future__ import annotations

from datetime import date
from pathlib import Path
import os
import threading
import time
from dataclasses import dataclass
from uuid import uuid4

from core import agenda, daily_brief as brief, peer_settings
from core.identity import private_json_lock

RECORD = "tasks/daily_brief.json"
MAX_AGE = 30 * 3600
_lock = threading.Lock()
_last = {}


@dataclass
class _Receipt:
    tasks: list | None = None
    parent: str | None = None
    day: date | None = None
    retry_at: float = 0
    delay: int = 0


def _decode(rows, today):
    if type(rows) is not list or len(rows) > 512:
        raise ValueError("Invalid brief")
    tasks = []
    for pair in rows:
        if type(pair) is not list or len(pair) != 2 or not all(isinstance(s, str) for s in pair):
            raise ValueError("Invalid item")
        stamp, title = pair
        due = date.fromisoformat(stamp)
        if not (0 <= (due - today).days <= brief.DAYS and title.strip() and title.isprintable()
                and len(title) <= brief.TITLE_LIMIT and "<!--" not in title):
            raise ValueError("Invalid title or date")
        tasks.append(brief.Task(due, title))
    return tasks


def receive(vault, data):
    """Called only after PeerHub verifies the primary. Server time and revision win."""
    with private_json_lock(vault.meta):
        info = vault.info()
        if not info["encrypted"] or info["status"] != "active":
            raise ValueError("Requires active encrypted storage")
        current = vault.get(RECORD, {})
        if data == "check":
            return {"brief": 1, "parent": current.get("revision")}
        if (type(data) is not dict or set(data) != {"parent", "rows"}
                or current.get("revision") != data["parent"]):
            raise ValueError("Stale brief")
        _decode(data["rows"], date.today())
        revision = uuid4().hex
        vault.put(RECORD, dict(rows=data["rows"], saved=time.time(), revision=revision))
        return {"brief": 1, "revision": revision}


def current(vault, today, *, mirror_only=False):
    """No source on expiry. An empty current view is an authoritative deletion."""
    from core import cloud_zoning as zoning
    from core.schedule.reminder_handoff import PROTOCOL
    with private_json_lock(vault.meta):
        info = vault.info()
        if info["status"] != "active":
            return None
        if not mirror_only and info["encrypted"]:
            record = vault.get(RECORD)
            if record is not None:
                saved = record["saved"]
                if not 0 <= time.time() - saved <= MAX_AGE:
                    return None
                return [t for t in _decode(record["rows"], date.fromtimestamp(saved)) if t.due >= today]
        if not info["enabled"] or not 0 <= time.time() - (info.get("synced_at") or 0) <= MAX_AGE:
            return None
        snapshot = vault.get("mirror.json", {})
        if snapshot.get("handoff") != PROTOCOL:
            return None
        files = snapshot["files"]
        zoning.validate(files)
        rows = agenda.entries(files.get(zoning.TODAY, ""), today)
        if mirror_only:
            return [item for item in rows if item.active and item.due]
        return brief.select(rows, today)


def _projection(base, today):
    return brief.select((item for _, item in agenda.open_items(agenda.sources(base), today)
                         if not item.exclude_brief), today)


def configure(base, enabled, *, client=None):
    """Local desktop consent. On revocation stop reads first, then replace with zero rows."""
    from core.peer_relay import PeerRelayClient
    from core.state_sync import _STATE_SYNC_ROUTE
    relay = peer_settings.get_relay_settings(base)[0]
    if not peer_settings.brief_enabled(base, relay) and not enabled:
        return False
    with _lock:
        peer_settings.set_brief(base, relay, enabled)
        _last.pop((Path(base), relay), None)
        if enabled:
            return True
        try:
            conn = client if client is not None else PeerRelayClient(relay, data_dir=base)
            check = conn.post(_STATE_SYNC_ROUTE, {"daily_brief": "check"}, timeout=6)
            if check.get("brief") != 1:
                return False
            payload = {"daily_brief": {"parent": check["parent"], "rows": []}}
            return bool(conn.post(_STATE_SYNC_ROUTE, payload, timeout=8).get("revision"))
        except (OSError, ValueError, KeyError, RuntimeError):
            return False


def tick(base, client=None, *, force=False):
    """Independent opt-in. Do not even read tasks before checking the pinned grant."""
    from core.peer_relay import PeerRelayClient
    from core.state_sync import _STATE_SYNC_ROUTE
    if client is None and os.environ.get("JARVIS_TEST_MODE") == "1":
        return False
    base = Path(base)
    relay = peer_settings.get_relay_settings(base)[0]
    if not relay or not peer_settings.brief_enabled(base, relay) or not _lock.acquire(False):
        return False
    try:
        today = date.today()
        tasks = _projection(base, today)
        key = base, relay
        state = _last.setdefault(key, _Receipt())
        now = time.monotonic()
        if not force and (now < state.retry_at or
                          (state.tasks == tasks and (not tasks or state.day == today))):
            return False
        # A failed request may already have arrived. Re-read the parent after backoff.
        parent = state.parent
        state.parent = state.tasks = None
        state.delay = min(3600, max(90, state.delay * 2))
        state.retry_at = now + state.delay
        conn = client if client is not None else PeerRelayClient(relay, data_dir=base)
        if conn.url != relay:
            return False
        if not parent:
            check = conn.post(_STATE_SYNC_ROUTE, {"daily_brief": "check"}, timeout=6)
            if check.get("brief") != 1 or "parent" not in check:
                return False
            parent = check["parent"]
        if not peer_settings.brief_enabled(base, relay) or tasks != _projection(base, date.today()):
            return False
        rows = [[task.due.isoformat(), task.title] for task in tasks]
        result = conn.post(_STATE_SYNC_ROUTE, {"daily_brief": {"parent": parent, "rows": rows}}, timeout=8)
        if result.get("brief") != 1 or not result.get("revision"):
            return False
        _last[key] = _Receipt(tasks, result["revision"], today)
        return True
    finally:
        _lock.release()
