"""Read-only desktop summary for the local overview. No text or identifiers on the wire."""
from __future__ import annotations

import threading
import time
from collections import Counter
from pathlib import Path

from app import desktop_actions
from app.task_path import DESKTOP_STATES, instance_key
from core import task_journal
from core.ipc_bus import IpcBusClient
from core.paths import require_plain_path

_reading = threading.Lock()
_UNAVAILABLE = (OSError, EOFError, RuntimeError, ValueError, TypeError, AttributeError, KeyError)
_OUTCOMES = {"verified": "verified", "reported": "reported", "approval": "requested",
             "blocked": "blocked", "repeat": "blocked"}


def _live(base: Path) -> dict | None:
    # On Windows the IPC timeout only covers connection setup. Bound the HTTP
    # wait as well, even if the HUD is suspended after accepting a request.
    if not _reading.acquire(blocking=False):
        return None
    response = []

    def read():
        try:
            data = IpcBusClient().call("hud.activity", {"instance": instance_key(base)}, timeout=0.1)
            if (isinstance(data, dict) and data.keys() == {"state", "approvals", "can_stop", "can_add"}
                    and data["state"] in DESKTOP_STATES
                    and type(data["approvals"]) is int and 0 <= data["approvals"] <= 64
                    and type(data["can_stop"]) is bool and type(data["can_add"]) is bool):
                response.append(data)
        except _UNAVAILABLE:
            pass
        finally:
            _reading.release()

    worker = threading.Thread(target=read, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _reading.release()
        return None
    worker.join(0.2)
    return response[0] if response else None


def _receipts(base: Path, live: dict | None) -> dict:
    # Follow the same last-operation selection as /receipts. Never call recall()
    # here because that command can reconcile and update the local journal.
    journal = desktop_actions._load(desktop_actions._path(base))
    if journal.get("cli_pending"):
        return {} if live and live["state"] != "idle" else {"unknown": 1}
    turns = journal["turns"]
    latest = turns.get(next(reversed(turns), None), ())
    counts = Counter()
    for row in latest:
        # A verified to-do may have changed since the write. A tool's own
        # success report never constitutes independent verification.
        status = desktop_actions._current(base, row)["status"]
        counts[_OUTCOMES.get(status, "unknown")] += 1
    return dict(counts)


def public_activity(data_dir: Path) -> dict:
    """Read only the selected instance's desktop recovery records and receipts."""
    snapshot = {"as_of": time.time_ns() // 1_000_000, "live": None, "receipts": {}}
    try:
        base = require_plain_path(Path(data_dir))
    except _UNAVAILABLE:
        return {**snapshot, "unavailable": True}
    snapshot["live"] = _live(base)
    try:
        snapshot["receipts"] = _receipts(base, snapshot["live"])
    except _UNAVAILABLE:
        snapshot["unavailable"] = True
    try:
        # Atomic snapshots only. The regular list API creates a lock file on
        # empty installations. Do not take the write lock from the overview.
        rows = task_journal._entries(base, "desktop")
        paused = review = 0
        for _, row in rows:
            if row.get("owner", "") != "":
                continue
            if row.get("action_turn"):
                review += 1
            else:
                paused += 1
        snapshot.update(paused=paused, review=review)
    except _UNAVAILABLE:
        snapshot["unavailable"] = True
    return snapshot
