"""Member-only timer handoff. Never project the agenda, memory or primary alarm set."""
from __future__ import annotations

from datetime import datetime
import os
import threading
import time

from core.cloud_zoning import REMINDERS
from core.identity import read_private_json
from core.peer_settings import get_relay_settings, member_timer_grant
from core.schedule import reminder_handoff as alarms
from core.secure_relay import pinned_key

ROUTE = "/api/tenant/reminders"
_lock = threading.Lock()
_retry = {}


def check_capability(base, client):
    if not pinned_key(client.url, base):
        raise ValueError("请先核验中继公钥。")
    result = client.post(ROUTE, {"check": True}, timeout=5)
    if result.get("handoff") != alarms.PROTOCOL or not result.get("binding"):
        raise ValueError("未确认成员的个人提醒通道。")
    if result.get("offset") != datetime.now().astimezone().strftime("%z"):
        raise ValueError("本机与服务器时区不同，暂不托管。")
    return result


def scope(base, *, explicit=False):
    url, bridge = get_relay_settings(base)
    if not bridge or not url:
        return None
    key = pinned_key(url, base)
    if not key or not (explicit or member_timer_grant(base, url)):
        return None
    return alarms._hash([url, key])


def _needs_sync(row, now):
    marker = row.get("handoff")
    if not marker:
        return row.get("cloud") is True and row["status"] == "pending" and not row.get("delivery")
    if row.get("cloud") is not True or marker.get("state") == "pending":
        return True
    if marker.get("state") in {"unknown", "rejected"} and not row.get("repeat"):
        return False
    return datetime.fromisoformat(row["fire_at"]) <= now


def tick(base, *, client=None, force=False):
    """No requests for empty or already handed-off future slots."""
    from app.peer_bridge import PeerRelayClient
    if client is None and os.environ.get("JARVIS_TEST_MODE") == "1":
        return False
    url, bridge = get_relay_settings(base)
    if not bridge or not url or not (base / REMINDERS).is_file():
        return False
    route = scope(base, explicit=True)
    if not route or not _lock.acquire(False):
        return False
    try:
        key = base, route
        until, delay = _retry.get(key, (0, 0))
        if not force and time.monotonic() < until:
            return False
        rows = alarms._subset(read_private_json(base / REMINDERS, []), route)
        now = datetime.now()
        if not any(_needs_sync(r, now) for r in rows):
            return False
        delay = min(3600, max(60, delay * 2))
        _retry[key] = time.monotonic() + delay, delay
        conn = client or PeerRelayClient(url, data_dir=base)
        if conn.url != url:
            return False
        check = check_capability(base, conn)
        offset = now.astimezone().strftime("%z")
        if check["offset"] != offset or route != scope(base, explicit=True):
            return False
        # A fresh installation with only part of the ledger cannot erase older bookings.
        live = {k for k, v in check["custody"].items() if v["outcome"] != "accepted"}
        if live - {r["id"] for r in rows}:
            return False
        parent = check["rev_ms"]
        rev = max(int(time.time()*1000), parent+1,
                  max((r.get("handoff", {}).get("rev_ms", 0) for r in rows), default=0)+1)
        files = {}
        pending = alarms.stage(base, files, check, url, rev, member=route)
        if pending or any(v["outcome"] == "accepted" for v in check["custody"].values()):
            data = {"binding": check["binding"], "offset": offset, "parent": parent,
                    "rev_ms": rev, "view": alarms.custody_digest(check),
                    "timers": files.get(REMINDERS, "[]")}
            result = conn.post(ROUTE, data, timeout=6)
            if result.get("binding") != check["binding"] or result.get("rev_ms") != rev:
                return False
            alarms.reconcile(base, result, url, member=route)
        if not any(r.get("outcome") in {"sending", "retry"} for r in check["custody"].values()):
            _retry.pop(key, None)
        return True
    finally:
        _lock.release()
