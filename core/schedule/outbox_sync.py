"""Delegate upcoming desktop plan occurrences to the signed tenant relay."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from core import cron_plans
from core.bg_tasks import enqueue_bg_notification
from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir, require_plain_path
from core.schedule.special_dates_delivery import (
    delivery_fingerprint, format_special_dates_alerts, record_special_dates_delivery,
)
from core.skill_registry import is_skill_lit
from core.special_dates import collect_due_alerts
from core.tenant_media import MAX_OUTBOX_CHUNKS, encode_image

if TYPE_CHECKING:
    from app.peer_bridge import PeerRelayClient

SPECIAL_DATES_PLAN_ID = "__special_dates__"
_ROUTE = "/api/tenant/outbox/"
_HORIZON = timedelta(hours=24)
_KEEP_SECONDS = 7 * 86400
_TICK_GUARD = threading.Lock()
_LAST_PREBAKE: dict[Path, float] = {}
_RECEIPTS_STARTED: set[Path] = set()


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
    from app.peer_bridge import PeerRelayClient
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


def claim_special_dates_alerts(alerts: list[dict], now: datetime, *, data_dir: Path) -> list[dict]:
    if not alerts:
        return []
    path = _path(data_dir)
    with _lock(path):
        entries = _items(read_json(path, {})).values()
        due_key = now.date().isoformat()
        delegated = {
            fingerprint for entry in entries
            if entry["plan_id"] == SPECIAL_DATES_PLAN_ID and entry["due_key"] == due_key
            for fingerprint in entry["alert_fingerprints"]
        }
        return record_special_dates_delivery(
            [alert for alert in alerts if delivery_fingerprint(alert) not in delegated], now, data_dir=data_dir,
        )


def has_delegated_occurrence(plan_id: str, due_key: str, *, data_dir: Path | None = None) -> bool:
    try:
        items = _items(read_json(_path(_base(data_dir)), {}))
        return any(item["plan_id"] == plan_id and item["due_key"] == due_key for item in items.values())
    except (OSError, ValueError):
        # An unreadable delegation record cannot establish local send authority.
        return True


def claim_local_occurrence(plan_id: str, now: datetime, *, data_dir: Path | None = None) -> dict | None:
    base = _base(data_dir)
    try:
        with _lock(_path(base)):
            if has_delegated_occurrence(plan_id, now.date().isoformat(), data_dir=base):
                return None
            return cron_plans.claim_due_plan(plan_id, now, data_dir=base)
    except (OSError, ValueError):
        return None


def sync_outbox_receipts(
    *, data_dir: Path | None = None, now: datetime | None = None, client: PeerRelayClient | None = None,
) -> list[dict]:
    """Complete cloud-owned occurrences before the desktop looks for catch-up work."""
    base = _base(data_dir)
    now = now or datetime.now()
    try:
        path = _path(base)
        state = read_json(path, {})
        entries = _items(state)
        with _TICK_GUARD:
            already_synced = base in _RECEIPTS_STARTED
        if client is None and already_synced and not any(item["due_ts"] <= now.timestamp() for item in entries.values()):
            return []
        if (relay := _client(base, client)) is None:
            return []
        reply = relay.post(_ROUTE + "receipts", {}, timeout=4)
        receipts = reply.get("receipts")
        if not isinstance(receipts, list):
            return []
        with _TICK_GUARD:
            _RECEIPTS_STARTED.add(base)
        revisions = {item_id: entry["rev"] for item_id, entry in entries.items()}
        applied = cron_plans.apply_delivery_receipts(receipts, data_dir=base, revisions=revisions)
        if entries:
            with _lock(path):
                state = read_json(path, {})
                items = _items(state)
                for receipt in receipts:
                    if not isinstance(receipt, dict) or not isinstance(receipt.get("item_id"), str):
                        continue
                    item_id = receipt["item_id"]
                    entry = items.get(item_id)
                    if not entry or any(entry[key] != receipt.get(key) for key in ("plan_id", "due_key")):
                        continue
                    if entry["plan_id"] == SPECIAL_DATES_PLAN_ID:
                        alerts = collect_due_alerts(date.fromisoformat(entry["due_key"]), data_dir=base)
                        fingerprints = set(entry["alert_fingerprints"])
                        fresh = record_special_dates_delivery(
                            [alert for alert in alerts if delivery_fingerprint(alert) in fingerprints],
                            now, data_dir=base,
                        )
                        if fresh:
                            enqueue_bg_notification(format_special_dates_alerts(fresh, data_dir=base),
                                                    data_dir=base, notification_id=item_id)
                    elif entry.get("notice"):
                        notice = entry["notice"]
                        enqueue_bg_notification(
                            notice["text"], data_dir=base, raw_markdown=notice["raw_markdown"],
                            images=[Path(image) for image in notice["images"]], notification_id=item_id,
                        )
                    del items[item_id]
                for item_id in list(items):
                    if items[item_id]["due_ts"] < now.timestamp() - _KEEP_SECONDS:
                        del items[item_id]
                write_json(path, state)
        return applied
    except (OSError, RuntimeError, ValueError):
        return []


def _next_due(plan: dict, now: datetime) -> datetime | None:
    if not plan["enabled"]:
        return None
    _, hm = plan["schedule"].split("@", 1)
    hour, minute = map(int, hm.split(":"))
    for offset in range(2):
        candidate = (now + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < candidate <= now + _HORIZON and cron_plans.is_due(plan, candidate):
            return candidate
    return None


def _reserve(plan: dict, due: datetime, prepared, base: Path, *, today: str) -> tuple[str, dict] | None:
    plan_id, due_key = plan["id"], due.date().isoformat()
    revision = plan.get("updated_at", 0)
    item_id = hashlib.sha256(f"{plan_id}\0{due_key}".encode("utf-8")).hexdigest()[:32]
    chunks = prepared.chunks_with_title()
    if not 1 <= len(chunks) <= MAX_OUTBOX_CHUNKS:
        return None
    payload = {"item_id": item_id, "plan_id": plan_id, "due_key": due_key,
               "due_ts": due.timestamp(), "rev": revision, "title": plan["title"][:160],
               "chunks": chunks, "progress": prepared.progress}
    if prepared.images:
        payload["image"] = encode_image(prepared.images[0])
    path = _path(base)
    with _lock(path):
        state = read_json(path, {})
        items = _items(state)
        current = next((p for p in cron_plans.list_plans(base) if p["id"] == plan_id), None)
        if (current is None or not cron_plans.is_due(current, due) or current.get("updated_at", 0) != revision
                or any(entry["plan_id"] == plan_id and entry["due_key"] >= today for entry in items.values())):
            return None
        items[item_id] = {
            "plan_id": plan_id, "due_key": due_key, "due_ts": due.timestamp(), "rev": revision,
            "notice": prepared.hud_notice(),
        }
        # Take local catch-up out of contention before the signed request can commit.
        write_json(path, state)
    return item_id, payload


def _reserve_special_dates(due: datetime, base: Path) -> tuple[str, dict] | None:
    from core.render.wechat_fmt import chunk_wechat_text

    path = _path(base)
    due_key = due.date().isoformat()
    with _lock(path):
        state = read_json(path, {})
        items = _items(state)
        if SPECIAL_DATES_PLAN_ID in _cancels(state) or any(
            entry["plan_id"] == SPECIAL_DATES_PLAN_ID and entry["due_key"] == due_key for entry in items.values()
        ):
            return None
        revision = time.time_ns()
        alerts = collect_due_alerts(due.date(), data_dir=base)
        if not alerts:
            return None
        chunks = chunk_wechat_text(format_special_dates_alerts(alerts, data_dir=base))
        if len(chunks) > MAX_OUTBOX_CHUNKS:
            return None
        item_id = hashlib.sha256(f"{SPECIAL_DATES_PLAN_ID}\0{due_key}".encode("utf-8")).hexdigest()[:32]
        entry = {"plan_id": SPECIAL_DATES_PLAN_ID, "due_key": due_key, "due_ts": due.timestamp(), "rev": revision}
        items[item_id] = {**entry, "alert_fingerprints": [delivery_fingerprint(alert) for alert in alerts]}
        write_json(path, state)
    return item_id, {**entry, "item_id": item_id, "chunks": chunks}


def _discard_reservation(base: Path, item_id: str, revision: int) -> None:
    path = _path(base)
    with _lock(path):
        state = read_json(path, {})
        entries = _items(state)
        if (entry := entries.get(item_id)) is not None and entry["rev"] == revision:
            del entries[item_id]
            write_json(path, state)


def prebake_upcoming_plans(
    orchestrator, should_stop, *, data_dir: Path | None = None, now: datetime | None = None,
    client: PeerRelayClient | None = None, idle=None,
) -> int:
    """Bake the next occurrence locally, retaining the relay's sole delivery authority."""
    from app.peer_bridge import PeerRelayError
    from app.plan_scheduler import prepare_plan_delivery

    base = _base(data_dir)
    now = now or datetime.now()
    if client is None and os.environ.get("JARVIS_TEST_MODE") == "1":
        return 0
    with _TICK_GUARD:
        check = time.monotonic()
        if client is None and (base not in _RECEIPTS_STARTED or check - _LAST_PREBAKE.get(base, float("-inf")) < 300):
            return 0
        _LAST_PREBAKE[base] = check
    try:
        from core.state_sync import _local_only
        from core.peer_settings import get_relay_settings

        # A known server address alone is not consent to upload tomorrow's agenda.
        if _local_only(base) or (client is None and get_relay_settings(base)[1] is not True):
            return 0
        relay = _client(base, client)
        if relay is None or should_stop():
            return 0
        flush_plan_cancellations(data_dir=base, client=relay)
        entries = _items(read_json(_path(base), {}))
        today = now.date().isoformat()
        reserved_plans = {item["plan_id"] for item in entries.values() if item["due_key"] >= today}
        upcoming = [(due, plan) for plan in cron_plans.list_plans(base)
                    if plan["id"] not in reserved_plans and (due := _next_due(plan, now)) is not None]
        tomorrow = (now + timedelta(days=1)).replace(hour=8, minute=30, second=0, microsecond=0)
        until_due = tomorrow.timestamp() - now.timestamp()
        if (SPECIAL_DATES_PLAN_ID not in reserved_plans and 0 < until_due <= _HORIZON.total_seconds()
                and not is_skill_lit("cloud.standby") and collect_due_alerts(tomorrow.date(), data_dir=base)):
            upcoming.append((tomorrow, {"id": SPECIAL_DATES_PLAN_ID}))
    except (OSError, RuntimeError, ValueError):
        return 0

    count = 0
    for due, plan in sorted(upcoming, key=lambda entry: entry[0])[:max(0, 8 - len(reserved_plans))]:
        if should_stop() or (idle is not None and not idle()):
            break
        reservation = None
        try:
            if plan["id"] == SPECIAL_DATES_PLAN_ID:
                reservation = _reserve_special_dates(due, base)
            else:
                prepared = prepare_plan_delivery(plan, orchestrator, should_stop, data_dir=base)
                if prepared is not None and not should_stop():
                    reservation = _reserve(plan, due, prepared, base, today=today)
            if reservation is None:
                continue
            item_id, body = reservation
            relay.post(_ROUTE + "upsert", body, timeout=8)
            count += 1
        except PeerRelayError as exc:
            # A timeout or server error can leave a committed item. Hold it until a receipt.
            # 426 can also mean a damaged reply to a committed sealed request.
            # Only a failure before the transport key was set proves no handoff.
            before_handshake = exc.status == 426 and getattr(relay, "_transport_key", False) is None
            if reservation and (before_handshake or exc.status in {400, 401, 403, 404, 413, 429} or (
                exc.status == 409 and str(exc) == "outbox_stale_revision"
            )):
                try:
                    _discard_reservation(base, item_id, body["rev"])
                except (OSError, ValueError):
                    pass
            if exc.status in {401, 403, 404}:
                with _TICK_GUARD:
                    _RECEIPTS_STARTED.discard(base)
                break
        except (OSError, RuntimeError, ValueError):
            continue
    return count


if __name__ == "__main__":
    flush_plan_cancellations()
