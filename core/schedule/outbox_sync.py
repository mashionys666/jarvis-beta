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
from core.schedule import delivery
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
_STATIC_DAYS: dict[Path, int] = {}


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


def _handoff_enabled(base: Path) -> bool:
    from core.peer_settings import get_relay_settings, host_handoff_enabled
    url, bridge = get_relay_settings(base)
    return bridge or host_handoff_enabled(base, url)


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
    day = now.date().isoformat()
    path = _path(base)
    try:
        with _lock(path):
            state = read_json(path, {})
            if any(e["plan_id"] == plan_id and e["due_key"] == day for e in _items(state).values()):
                return None
            plan = next((p for p in cron_plans.list_plans(base) if p["id"] == plan_id), None)
            if not plan or not cron_plans.is_due(plan, now):
                return None
            local = state.setdefault("local", {})
            attempt = local.get(plan_id, {})
            edited_before_delivery = (
                attempt.get("day") == day and attempt.get("rev") != plan.get("updated_at", 0)
                and attempt.get("delivery", {}).get("state") in {
                    "retry", "generation_failed", "source_unavailable", "rejected", "superseded", "destination_changed"
                }
            )
            if attempt.get("day", "") < day or edited_before_delivery:
                attempt = local[plan_id] = {"day": day, "rev": plan.get("updated_at", 0)}
            if attempt["day"] != day or attempt["rev"] != plan.get("updated_at", 0):
                return None
            token = delivery.reserve(attempt, now)
            if not token:
                return None
            write_json(path, state)
            return {**plan, "_attempt": token, "_cached": attempt.get("cached")}
    except (OSError, ValueError):
        return None


def finish_local_occurrence(plan, result, now, base, *, progress="", cached=None):
    """Advance a series from an accepted receipt, never from generation or a timeout."""
    path = _path(base)
    with _lock(path):
        state = read_json(path, {})
        attempt = state.get("local", {}).get(plan["id"])
        if not attempt or attempt["delivery"].get("token") != plan["_attempt"]:
            return None
        delivery.settle(attempt, result, now)
        status = attempt["delivery"]["state"]
        if status == "accepted":
            receipt = {"plan_id": plan["id"], "item_id": plan["_attempt"], "due_key": attempt["day"],
                       "progress": progress}
            if plan["mode"] == "fresh_digest" and cached:
                receipt["checked_at"] = cached["checked_at"]
            cron_plans.apply_delivery_receipts([receipt], data_dir=base, revisions={plan["_attempt"]: attempt["rev"]})
            del state["local"][plan["id"]]
        elif status == "retry" and cached:
            attempt["cached"] = cached
        else:
            attempt.pop("cached", None)
        write_json(path, state)
        return status, attempt["delivery"]["attempt"]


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
        if client is None and not entries and not _handoff_enabled(base):
            return []
        with _TICK_GUARD:
            already_synced = base in _RECEIPTS_STARTED
        if client is None and already_synced and not any(item["due_ts"] <= now.timestamp() for item in entries.values()):
            return []
        if (relay := _client(base, client)) is None:
            if entries:
                _warn_overdue(path, base, now, [])
            return []
        try:
            reply = relay.post(_ROUTE + "receipts", {}, timeout=4)
        except (OSError, RuntimeError, ValueError):
            if entries:
                _warn_overdue(path, base, now, [])
            return []
        receipts = reply.get("receipts")
        if not isinstance(receipts, list):
            if entries:
                _warn_overdue(path, base, now, [])
            return []
        with _TICK_GUARD:
            _RECEIPTS_STARTED.add(base)
            days = reply.get("static_days")
            _STATIC_DAYS[base] = days if type(days) is int and 1 <= days <= 7 else 1
        receipts = [r for r in receipts if isinstance(r, dict) and isinstance(r.get("item_id"), str)
                    and (staged := entries.get(r["item_id"])) is not None
                    and all(staged[k] == r.get(k) for k in ("plan_id", "due_key"))]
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
                    elif entry.get("notice") and not entry.get("warned"):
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
            _warn_overdue(path, base, now, reply.get("issues", []))
        return applied
    except (OSError, RuntimeError, ValueError):
        return []


def _warn_overdue(path, base, now, issues):
    """Show a local copy once, never take back a relay's right to deliver."""
    problems = set()
    for row in issues if isinstance(issues, list) else ():
        if isinstance(row, dict) and row.get("status") in ("uncertain", "unbound"):
            key = (row.get("item_id"), row.get("plan_id"), row.get("due_key"))
            if all(isinstance(field, str) for field in key):
                problems.add(key)
    with _lock(path):
        state = read_json(path, {})
        dirty = False
        for item_id, entry in _items(state).items():
            if entry.get("warned") or entry["due_ts"] > now.timestamp():
                continue
            if ((item_id, entry["plan_id"], entry["due_key"]) not in problems
                    and now.timestamp() - entry["due_ts"] < 600):
                continue
            body = (entry.get("notice") or {}).get("text", "")
            hint = "未能确认本期微信投递。为避免重复，本机未补发。请检查「身份与互联」。"
            enqueue_bg_notification(f"{hint}\n\n{body}".strip(), data_dir=base, notification_id="pending-" + item_id)
            entry["warned"] = dirty = True
        if dirty:
            write_json(path, state)


def _next_due(plan: dict, now: datetime) -> datetime | None:
    if not plan["enabled"] or plan["mode"] == "fresh_digest":
        return None
    _, hm = plan["schedule"].split("@", 1)
    hour, minute = map(int, hm.split(":"))
    for offset in range(2):
        candidate = (now + timedelta(days=offset)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < candidate <= now + _HORIZON and cron_plans.is_due(plan, candidate):
            return candidate
    return None


def _reserve(plan: dict, due: datetime, prepared, base: Path, *, today: str) -> tuple[str, dict] | None:
    if plan["mode"] == "fresh_digest":
        return None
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
                or state.get("local", {}).get(plan_id, {}).get("day") == due_key
                or any(entry["plan_id"] == plan_id and (entry["due_key"] == due_key or
                        (plan["mode"] != "static_remind" and entry["due_key"] >= today)) for entry in items.values())):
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
        static_days = _STATIC_DAYS.get(base, 1)
    try:
        from core.state_sync import _local_only
        # A known server address alone is not consent to upload tomorrow's agenda.
        if _local_only(base) or (client is None and not _handoff_enabled(base)):
            return 0
        relay = _client(base, client)
        if relay is None or should_stop():
            return 0
        flush_plan_cancellations(data_dir=base, client=relay)
        entries = _items(read_json(_path(base), {}))
        today = now.date().isoformat()
        reserved = {(e["plan_id"], e["due_key"]) for e in entries.values() if e["due_key"] >= today}
        reserved_plans = {key for key, _ in reserved}
        upcoming = []
        for plan in cron_plans.list_plans(base):
            if plan["mode"] == "static_remind":
                for offset in range(static_days):
                    due = _next_due(plan, now + timedelta(days=offset))
                    if due and (plan["id"], due.date().isoformat()) not in reserved:
                        upcoming.append((due, plan))
            elif plan["id"] not in reserved_plans and (due := _next_due(plan, now)) is not None:
                upcoming.append((due, plan))
        tomorrow = (now + timedelta(days=1)).replace(hour=8, minute=30, second=0, microsecond=0)
        until_due = tomorrow.timestamp() - now.timestamp()
        if (SPECIAL_DATES_PLAN_ID not in reserved_plans and 0 < until_due <= _HORIZON.total_seconds()
                and not is_skill_lit("cloud.standby") and collect_due_alerts(tomorrow.date(), data_dir=base)):
            upcoming.append((tomorrow, {"id": SPECIAL_DATES_PLAN_ID}))
    except (OSError, RuntimeError, ValueError):
        return 0

    count = 0
    for due, plan in sorted(upcoming, key=lambda entry: entry[0]):
        if should_stop() or count >= max(0, 8 - len(reserved)):
            break
        if plan.get("mode") == "agent_prompt" and idle is not None and not idle():
            continue
        reservation = None
        try:
            if plan["id"] == SPECIAL_DATES_PLAN_ID:
                reservation = _reserve_special_dates(due, base)
            else:
                prepared = prepare_plan_delivery(plan, orchestrator, should_stop, data_dir=base)
                if prepared is not None and due > now + _HORIZON and prepared.images:
                    continue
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
            before_handshake = getattr(relay, "_transport_key", False) is None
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
            if exc.status in {0, 426, 429} or exc.status >= 500:
                break
        except (OSError, RuntimeError, ValueError):
            continue
    return count


if __name__ == "__main__":
    flush_plan_cancellations()
