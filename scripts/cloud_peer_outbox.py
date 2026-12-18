"""Dispatch desktop-prepared tenant messages using one deadline-driven worker."""

from __future__ import annotations

import base64
import json
import logging
import re
import sqlite3
import threading
import time
from collections import deque

from core.tenant_media import MAX_OUTBOX_CHUNKS, decode_images, validate_chunks
from core.schedule.delivery import PRE_SEND_DELAYS
from scripts.cloud_peer_wecom import TokenUnavailable, owner_binding, push_delivery

_LOG = logging.getLogger(__name__)
_DAY = 86400
_MAX_PENDING = 8
_STATIC_DAYS = 7
_VALID_KEY = re.compile(r"[a-zA-Z0-9_.:@+/-]{1,120}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS tenant_outbox (
    instance_id TEXT NOT NULL, item_id TEXT NOT NULL, plan_id TEXT NOT NULL, due_key TEXT NOT NULL,
    due_ts REAL NOT NULL, rev INTEGER NOT NULL, title TEXT NOT NULL, chunks_json TEXT NOT NULL,
    image_name TEXT, image_blob BLOB, progress TEXT NOT NULL, created_ts REAL NOT NULL,
    delivered_ts REAL, status TEXT NOT NULL, binding TEXT NOT NULL,
    PRIMARY KEY (instance_id, item_id), UNIQUE (instance_id, plan_id, due_key)
);
CREATE INDEX IF NOT EXISTS tenant_outbox_due ON tenant_outbox (status, due_ts);
CREATE TABLE IF NOT EXISTS tenant_outbox_cancel (
    instance_id TEXT NOT NULL, plan_id TEXT NOT NULL, rev INTEGER NOT NULL, created_ts REAL NOT NULL,
    PRIMARY KEY (instance_id, plan_id)
);
"""


class OutboxRejected(ValueError):
    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status = status


def _key(value: object) -> str:
    if not isinstance(value, str) or not _VALID_KEY.fullmatch(value):
        raise ValueError("invalid_outbox_key")
    return value


def _revision(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("invalid_outbox_revision")
    return value


class OutboxDispatcher:
    def __init__(self, db, binding, wecom, vaults):
        self._vaults = vaults
        self._db = db
        self._binding = binding
        self._wecom = wecom
        self._changed = threading.Condition()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._upserts: dict[str, deque[float]] = {}

    def _record(self, row):
        vault = self._vaults.for_identity(row["instance_id"])
        return vault, vault.message_name("outbox", row["item_id"], row["rev"])

    def _payload(self, row):
        if row["chunks_json"] == "@vault":
            vault, name = self._record(row)
            return vault.get(name)
        blob = row["image_blob"]
        return {"title": row["title"], "chunks": json.loads(row["chunks_json"]), "image_name": row["image_name"],
                "image": base64.b64encode(blob).decode("ascii") if blob else None, "progress": row["progress"]}

    def start(self) -> None:
        with self._changed:
            if self._thread is not None or self._closed:
                return
            with self._db() as conn:
                conn.executescript(_SCHEMA)
            # A terminated worker may have reached WeCom before recording success.
            with self._db(write=True) as conn:
                columns = {field["name"] for field in conn.execute("PRAGMA table_info(tenant_outbox)")}
                if "retry_at" not in columns:
                    conn.execute("ALTER TABLE tenant_outbox ADD COLUMN retry_at REAL NOT NULL DEFAULT 0")
                if "attempts" not in columns:
                    conn.execute("ALTER TABLE tenant_outbox ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE tenant_outbox SET status='uncertain' WHERE status='sending'")
                for row in conn.execute("SELECT * FROM tenant_outbox WHERE chunks_json <> '@vault'"):
                    vault, name = self._record(row)
                    if vault.create().info()["status"] != "active":
                        continue
                    vault.put(name, self._payload(row))
                    conn.execute("UPDATE tenant_outbox SET title='', chunks_json='@vault', image_name=NULL, "
                                 "image_blob=NULL, progress='' WHERE instance_id=? AND item_id=?",
                                 (row["instance_id"], row["item_id"]))
            self._thread = threading.Thread(target=self._run, name="JarvisTenantOutbox", daemon=True)
            self._thread.start()

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
            worker = self._thread
        if worker is not None:
            worker.join(timeout=2)

    def _take_rate_slot(self, instance_id: str) -> None:
        now = time.monotonic()
        for ident, times in list(self._upserts.items()):
            while times and now - times[0] >= 60:
                times.popleft()
            if not times:
                del self._upserts[ident]
        times = self._upserts.setdefault(instance_id, deque())
        if len(times) >= 16:
            raise OutboxRejected(429, "outbox_upsert_rate_limited")
        times.append(now)

    def upsert(self, tenant: dict, data: dict) -> dict:
        if set(data) - {"instance_id", "item_id", "plan_id", "due_key", "due_ts", "rev", "title",
                        "chunks", "image", "progress"}:
            raise ValueError("invalid_outbox_fields")
        ident = tenant["instance_id"]
        item, plan, due_key = (_key(data.get(key)) for key in ("item_id", "plan_id", "due_key"))
        due, rev, now = data.get("due_ts"), _revision(data.get("rev")), time.time()
        if type(due) not in (int, float) or not now - 300 <= due <= now + _STATIC_DAYS * _DAY:
            raise ValueError("invalid_outbox_due")
        if due > now + 2 * _DAY and ("image" in data or data.get("progress")):
            raise ValueError("invalid_outbox_horizon")
        title, progress = data.get("title", ""), data.get("progress", "")
        if not isinstance(title, str) or len(title) > 160 or not isinstance(progress, str) or len(progress) > 500:
            raise ValueError("invalid_outbox_metadata")
        chunks_json = json.dumps(validate_chunks(data.get("chunks"), maximum=MAX_OUTBOX_CHUNKS), ensure_ascii=False)
        images = decode_images([data["image"]] if "image" in data else [], maximum=1)
        name, blob = images[0] if images else (None, None)
        binding = owner_binding(tenant)
        payload = {"title": title, "chunks": json.loads(chunks_json), "image_name": name,
                   "image": base64.b64encode(blob).decode("ascii") if blob else None, "progress": progress}
        vault = self._vaults.for_identity(ident).create()
        record = vault.message_name("outbox", item, rev)
        with self._changed:
            if self._closed:
                raise OutboxRejected(503, "outbox_unavailable")
            self._take_rate_slot(ident)
            with self._db(write=True) as conn:
                previous = conn.execute(
                    "SELECT * FROM tenant_outbox WHERE instance_id=? AND (item_id=? OR (plan_id=? AND due_key=?))",
                    (ident, item, plan, due_key),
                ).fetchall()
                old = previous[0] if len(previous) == 1 else None
                if previous and (old is None or (old["item_id"], old["plan_id"], old["due_key"]) != (item, plan, due_key)):
                    raise OutboxRejected(409, "outbox_occurrence_conflict")
                if old is not None and old["status"] != "pending":
                    return {"item_id": item, "status": old["status"]}
                floor = conn.execute("SELECT rev FROM tenant_outbox_cancel WHERE instance_id=? AND plan_id=?",
                                     (ident, plan)).fetchone()
                if (floor is not None and rev <= floor["rev"]) or (old is not None and rev < old["rev"]):
                    raise OutboxRejected(409, "outbox_stale_revision")
                if old is not None and rev == old["rev"]:
                    if old["due_ts"] != due or old["binding"] != binding or self._payload(old) != payload:
                        raise OutboxRejected(409, "outbox_revision_conflict")
                    return {"item_id": item, "status": "pending"}
                pending = conn.execute(
                    "SELECT COUNT(*) FROM tenant_outbox WHERE instance_id=? AND status IN ('pending','sending')", (ident,),
                ).fetchone()[0]
                if old is None and pending >= _MAX_PENDING:
                    raise OutboxRejected(429, "outbox_pending_limit")
                vault.put(record, payload)
                conn.execute(
                    """INSERT INTO tenant_outbox
                        (instance_id, item_id, plan_id, due_key, due_ts, rev, title, chunks_json,
                         image_name, image_blob, progress, created_ts, status, binding)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                       ON CONFLICT(instance_id, item_id) DO UPDATE SET due_ts=excluded.due_ts, rev=excluded.rev,
                           title=excluded.title, chunks_json=excluded.chunks_json, image_name=excluded.image_name,
                           image_blob=excluded.image_blob, progress=excluded.progress, binding=excluded.binding,
                           retry_at=0, attempts=0""",
                    (ident, item, plan, due_key, due, rev, "", "@vault", None, None, "", now, binding),
                )
            if old:
                vault.record(vault.message_name("outbox", item, old["rev"])).unlink(missing_ok=True)
            self._changed.notify()
        return {"item_id": item, "status": "pending"}

    def cancel(self, tenant: dict, data: dict) -> dict:
        if set(data) - {"instance_id", "plan_id", "item_id", "rev"} or ("item_id" in data) == ("plan_id" in data):
            raise ValueError("invalid_outbox_cancel")
        ident = tenant["instance_id"]
        field = "item_id" if "item_id" in data else "plan_id"
        target = _key(data[field])
        revision = _revision(data["rev"]) if "rev" in data else None
        with self._changed:
            with self._db(write=True) as conn:
                if field == "plan_id" and revision is not None:
                    conn.execute(
                        """INSERT INTO tenant_outbox_cancel VALUES (?, ?, ?, ?)
                           ON CONFLICT(instance_id, plan_id) DO UPDATE SET rev=MAX(rev, excluded.rev),
                               created_ts=excluded.created_ts""", (ident, target, revision, time.time()),
                    )
                query = f"DELETE FROM tenant_outbox WHERE instance_id=? AND {field}=? AND status='pending'"
                args = (ident, target)
                if revision is not None:
                    query += " AND rev<=?"
                    args += (revision,)
                removed = conn.execute(query + " RETURNING item_id, rev", args).fetchall()
            ids = [row["item_id"] for row in removed]
            vault = self._vaults.for_identity(ident)
            for row in removed:
                vault.record(vault.message_name("outbox", row["item_id"], row["rev"])).unlink(missing_ok=True)
            self._changed.notify()
        return {"cancelled": len(ids), "item_ids": ids}

    def receipts(self, tenant: dict, data: dict) -> dict:
        if set(data) - {"instance_id"}:
            raise ValueError("invalid_outbox_receipts")
        ident, binding = tenant["instance_id"], owner_binding(tenant)
        cutoff = time.time() - 7 * _DAY
        with self._db(write=True) as conn:
            conn.execute("""DELETE FROM tenant_outbox WHERE status NOT IN ('pending','sending')
                            AND COALESCE(delivered_ts, due_ts) < ?""", (cutoff,))
            conn.execute("DELETE FROM tenant_outbox_cancel WHERE created_ts < ?", (cutoff,))
            rows = conn.execute(
                """SELECT * FROM tenant_outbox
                    WHERE instance_id=? AND binding=? AND status='delivered' ORDER BY delivered_ts, item_id""",
                (ident, binding),
            ).fetchall()
            issues = [dict(row) for row in conn.execute(
                """SELECT item_id,plan_id,due_key,status FROM tenant_outbox
                   WHERE instance_id=? AND binding=? AND status IN ('uncertain','unbound')""", (ident, binding))]
        receipts = []
        for row in rows:
            payload = self._payload(row)
            if payload is not None:
                meta = {field: row[field] for field in ("item_id", "plan_id", "due_key", "delivered_ts")}
                receipts.append({**meta, "progress": payload["progress"]})
        # Older desktops consume only receipts. A failure can never advance progress.
        return {"receipts": receipts, "static_days": _STATIC_DAYS, **({"issues": issues} if issues else {})}

    def health(self) -> dict:
        """Recent aggregate only. No message bodies, task IDs, owners, or account information."""
        result = {"queued": 0, "accepted": 0, "unconfirmed": 0}
        with self._db() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tenant_outbox'").fetchone():
                return result
            for row in conn.execute(
                "SELECT status, COUNT(*) AS count FROM tenant_outbox "
                "WHERE status IN ('pending','sending') OR COALESCE(delivered_ts, due_ts)>=? GROUP BY status",
                (time.time() - _DAY,),
            ):
                key = {"pending": "queued", "sending": "queued", "delivered": "accepted"}.get(row["status"], "unconfirmed")
                result[key] += row["count"]
        return result

    def _claim(self, now: float):
        with self._db(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM tenant_outbox WHERE status='pending' AND due_ts<=? AND retry_at<=? "
                "ORDER BY due_ts, instance_id, item_id LIMIT 1", (now, now),
            ).fetchone()
            if row is not None:
                conn.execute("UPDATE tenant_outbox SET status='sending' WHERE instance_id=? AND item_id=?",
                             (row["instance_id"], row["item_id"]))
        return row

    def _send(self, row) -> None:
        def current_tenant():
            tenant = self._binding(row["instance_id"])
            return tenant if tenant and not tenant.get("paused") and owner_binding(tenant) == row["binding"] else None

        status, retry_at = "uncertain", 0
        try:
            if (tenant := current_tenant()) is None:
                status = "unbound"
            else:
                payload = self._payload(row)
                if payload is None:
                    return
                images = [(payload["image_name"], base64.b64decode(payload["image"]))] if payload["image"] else []
                if push_delivery(self._wecom, tenant, payload["chunks"], images, check=current_tenant,
                                 report_preflight=True):
                    status = "delivered"
                    vault, name = self._record(row)
                    vault.put(name, {"progress": payload["progress"]})
        except TokenUnavailable:
            # The first text never left the relay. Never replay a partial or ambiguous send.
            attempt = row["attempts"]
            if attempt < len(PRE_SEND_DELAYS):
                retry_at = time.time() + PRE_SEND_DELAYS[attempt]
                if retry_at < row["due_ts"] + 2 * 3600:
                    status = "pending"
        finally:
            with self._db(write=True) as conn:
                conn.execute(
                    """UPDATE tenant_outbox SET status=?, delivered_ts=?, retry_at=?, attempts=attempts+1,
                       image_name=NULL, image_blob=NULL, chunks_json='@vault'
                       WHERE instance_id=? AND item_id=? AND status='sending'""",
                    (status, time.time() if status == "delivered" else None, retry_at, row["instance_id"], row["item_id"]),
                )

    def _run(self) -> None:
        while True:
            try:
                with self._changed:
                    if self._closed:
                        return
                    with self._db() as conn:
                        next_due = conn.execute("SELECT MIN(MAX(due_ts, retry_at)) FROM tenant_outbox "
                                                "WHERE status='pending'").fetchone()[0]
                    if next_due is None:
                        self._changed.wait()
                        continue
                    now = time.time()
                    if now < next_due:
                        self._changed.wait(timeout=max(0.05, next_due - now))
                        continue
                    row = self._claim(now)
                if row is not None:
                    self._send(row)
            except (OSError, sqlite3.Error, ValueError):
                _LOG.warning("Tenant outbox dispatch failed", exc_info=True)
                with self._changed:
                    if not self._closed:
                        self._changed.wait(timeout=1)
