"""Durable outbox records and cancellations, independent of plan producers."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir, require_plain_path

if TYPE_CHECKING:
    from core.peer_relay import PeerRelayClient

SPECIAL_DATES_PLAN_ID = "__special_dates__"
_ROUTE = "/api/tenant/outbox/"


def _base(data_dir: Path | None) -> Path:
    return Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)


def _path(data_dir: Path) -> Path:
    return require_plain_path(data_dir / "memory" / ".outbox_staged.json")


def _lock(path: Path):
    return file_lock(require_plain_path(path.with_suffix(".lock")))


def _client(data_dir: Path, client: PeerRelayClient | None = None) -> PeerRelayClient | None:
    if client is not None:
        return client
    if os.environ.get("JARVIS_TEST_MODE") == "1":
        return None
    from core.peer_relay import PeerRelayClient
    from core.peer_settings import get_relay_settings

    relay_url, _ = get_relay_settings(data_dir)
    return PeerRelayClient(relay_url, data_dir=data_dir) if relay_url else None


def _items(state: dict) -> dict:
    return state.setdefault("items", {})


def _cancels(state: dict) -> dict:
    return state.setdefault("cancels", {})


def flush_plan_cancellations(*, data_dir: Path | None = None, client: PeerRelayClient | None = None) -> None:
    """Drain durable cancellation requests with short network timeouts."""
    base = _base(data_dir)
    try:
        path = _path(base)
        if not path.is_file():
            return
        with _lock(path):
            requests = dict(_cancels(read_json(path, {})))
        if not requests or (relay := _client(base, client)) is None:
            return
        for plan_id, rev in requests.items():
            reply = relay.post(_ROUTE + "cancel", {"plan_id": plan_id, "rev": rev}, timeout=4)
            with _lock(path):
                state = read_json(path, {})
                if _cancels(state).get(plan_id) == rev:
                    _cancels(state).pop(plan_id)
                for item_id in reply.get("item_ids", []):
                    entry = _items(state).get(item_id)
                    if entry and entry["plan_id"] == plan_id and entry["rev"] <= rev:
                        _items(state).pop(item_id)
                write_json(path, state)
    except (OSError, RuntimeError, ValueError):
        return


def cancel_plan_outbox(
    plan_id: str, *, data_dir: Path | None = None, rev: int | None = None, client: PeerRelayClient | None = None,
) -> None:
    """Record edits before returning, then try the relay asynchronously."""
    base = _base(data_dir)
    try:
        path = _path(base)
        if not path.is_file() and os.environ.get("JARVIS_TEST_MODE") == "1" and client is None:
            return
        revision = time.time_ns() if rev is None else rev
        with _lock(path):
            state = read_json(path, {})
            local = state.get("local", {}).get(plan_id)
            if local and local.get("rev", 0) <= revision:
                local.pop("cached", None)
            # A local edit must not reveal a plan identifier to a chat-only relay.
            if not any(e["plan_id"] == plan_id for e in _items(state).values()):
                if local:
                    write_json(path, state)
                return
            requests = _cancels(state)
            requests[plan_id] = max(revision, requests.get(plan_id, 0))
            write_json(path, state)
    except (OSError, ValueError):
        return
    if client is not None:
        flush_plan_cancellations(data_dir=base, client=client)
    elif os.environ.get("JARVIS_TEST_MODE") != "1":
        threading.Thread(target=flush_plan_cancellations, kwargs={"data_dir": base},
                         name="JarvisOutboxCancel", daemon=True).start()


def cancel_special_dates_outbox(data_dir: Path | None = None) -> None:
    cancel_plan_outbox(SPECIAL_DATES_PLAN_ID, data_dir=data_dir)
