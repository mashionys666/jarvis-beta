"""SQLite WAL five-table state engine, nightly DB/order maintenance, PLAYBOOK synonym compaction,
one-way Markdown projections (`QUEUE.md`, `PLAYBOOK.md`, `LEDGER.md`, `WORK_CAPS.md`), and blackbox trimmer.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from worker.config import (
    BLACKBOX_KEEP_DAYS,
    BLACKBOX_MAX_LINES_PER_DAY,
    BLACKBOX_MAX_TOTAL_MB,
    LEDGER_MD_MAX_LINES,
    PLAYBOOK_MD_MAX_LINES,
    QUEUE_MD_MAX_LINES,
    WORK_CAPS_MD_MAX_LINES,
    get_worker_home,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    prio INTEGER DEFAULT 5,
    payload TEXT NOT NULL,
    attempts INTEGER DEFAULT 0,
    cost TEXT DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    ts REAL NOT NULL,
    ev_type TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rules (
    id TEXT PRIMARY KEY,
    rule_text TEXT NOT NULL,
    scope TEXT NOT NULL,
    hits INTEGER DEFAULT 0,
    last_hit_at TEXT,
    expires_at TEXT
);

CREATE TABLE IF NOT EXISTS ledger (
    job_id TEXT PRIMARY KEY,
    pipeline TEXT NOT NULL,
    title TEXT NOT NULL,
    amount REAL DEFAULT 0.0,
    currency TEXT DEFAULT 'CNY',
    settle_state TEXT NOT NULL,
    model_calls TEXT DEFAULT '{}',
    elapsed_min REAL DEFAULT 0.0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    file_path TEXT DEFAULT '',
    deliver_after REAL NOT NULL,
    sent_at REAL DEFAULT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_prio ON jobs(status, prio, created_at);
CREATE INDEX IF NOT EXISTS idx_events_job_ts ON events(job_id, ts);
CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox(sent_at, deliver_after);
"""

ALLOWED_RULE_SOURCES = frozenset({"boss_wechat", "boss_ctl"})
ALLOWED_JOB_STATUSES = frozenset(
    {"queued", "running", "awaiting_boss", "approved", "rejected", "done", "failed", "dropped"}
)
ALLOWED_SETTLE_STATES = frozenset({"quoted", "submitted", "settled", "dropped"})
DATE_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
_BB_LOCK = threading.Lock()


def _clamp_lines(lines: list[str], max_lines: int, footer_fmt: str = "> ...（已截断，共 {total} 行，硬限 {cap} 行）") -> list[str]:
    if len(lines) <= max_lines:
        return lines
    kept = lines[: max_lines - 1]
    kept.append(footer_fmt.format(total=len(lines), cap=max_lines))
    return kept


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _one_line(text: str, max_chars: int = 72) -> str:
    cleaned = re.sub(r"[\r\n\t|]+", " ", (text or "").strip())
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1] + "…"


class WorkerDB:
    """Thread-safe SQLite WAL manager with automatic one-way Markdown projections."""

    def __init__(self, db_path: Path | None = None, state_dir: Path | None = None) -> None:
        wh = get_worker_home()
        self.state_dir = state_dir or (db_path.parent if db_path else (wh / "state"))
        self.db_path = db_path or (self.state_dir / "worker.db")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextlib.contextmanager
    def _tx(self, write: bool = False):
        with self._lock:
            conn = self._connect()
            try:
                if write:
                    conn.execute("BEGIN IMMEDIATE;")
                yield conn
                if write:
                    conn.execute("COMMIT;")
            except Exception:
                if write and conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
            finally:
                conn.close()
        self.render_projections()

    # -------------------- Jobs & Events --------------------

    def next_job_id(self, kind: str, now: datetime | None = None) -> str:
        dt = now or datetime.now()
        prefix_char = "P" if "paper" in kind else ("B" if "bounty" in kind else "W")
        day_prefix = f"{prefix_char}{dt.strftime('%y%m%d')}-"
        with self._tx(write=False) as conn:
            rows = conn.execute(
                "SELECT id FROM jobs WHERE id LIKE ?",
                (f"{day_prefix}%",),
            ).fetchall()
        max_seq = 0
        for r in rows:
            tail = str(r["id"])[len(day_prefix) :]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))
        return f"{day_prefix}{max_seq + 1:02d}"

    def create_job(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        job_id: str | None = None,
        stage: str = "INGEST",
        status: str = "queued",
        prio: int = 5,
    ) -> dict[str, Any]:
        if status not in ALLOWED_JOB_STATUSES:
            raise ValueError(f"Invalid job status: {status}")
        now = time.time()
        with self._lock:
            jid = job_id or self.next_job_id(kind)
            payload_json = json.dumps(payload, ensure_ascii=False)
            with self._tx(write=True) as conn:
                conn.execute(
                    """
                    INSERT INTO jobs (id, kind, stage, status, prio, payload, attempts, cost, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 0, '{}', ?, ?)
                    """,
                    (jid, kind, stage, status, int(prio), payload_json, now, now),
                )
                conn.execute(
                    "INSERT INTO events (job_id, ts, ev_type, detail) VALUES (?, ?, ?, ?)",
                    (jid, now, "job_created", json.dumps({"kind": kind, "stage": stage, "prio": prio}, ensure_ascii=False)),
                )
            self.render_projections()
            return self.get_job(jid) or {"id": jid}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._tx(write=False) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._decode_job_row(row) if row else None

    def list_jobs(
        self,
        *,
        statuses: tuple[str, ...] | list[str] | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM jobs {where} ORDER BY prio ASC, created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._tx(write=False) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode_job_row(r) for r in rows]

    def claim_next_queued_job(self) -> dict[str, Any] | None:
        now = time.time()
        claimed_id: str | None = None
        with self._tx(write=True) as conn:
            row = conn.execute(
                "SELECT id, attempts FROM jobs WHERE status = 'queued' ORDER BY prio ASC, created_at ASC LIMIT 1"
            ).fetchone()
            if row:
                claimed_id = str(row["id"])
                new_attempts = int(row["attempts"] or 0) + 1
                conn.execute(
                    "UPDATE jobs SET status = 'running', attempts = ?, updated_at = ? WHERE id = ?",
                    (new_attempts, now, claimed_id),
                )
                conn.execute(
                    "INSERT INTO events (job_id, ts, ev_type, detail) VALUES (?, ?, ?, ?)",
                    (claimed_id, now, "job_claimed", json.dumps({"attempt": new_attempts})),
                )
        if claimed_id:
            self.render_projections()
            return self.get_job(claimed_id)
        return None

    def update_job(
        self,
        job_id: str,
        *,
        stage: str | None = None,
        status: str | None = None,
        payload: dict[str, Any] | None = None,
        payload_patch: dict[str, Any] | None = None,
        attempts: int | None = None,
        cost_delta: dict[str, float | int] | None = None,
        event_type: str | None = None,
        event_detail: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if status is not None and status not in ALLOWED_JOB_STATUSES:
            raise ValueError(f"Invalid job status: {status}")

        now = time.time()
        with self._tx(write=True) as conn:
            cur = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not cur:
                return None

            cur_payload = self._safe_json_dict(cur["payload"])
            if payload is not None:
                cur_payload = dict(payload)
            if payload_patch:
                cur_payload.update(payload_patch)

            cur_cost = self._safe_json_dict(cur["cost"])
            if cost_delta:
                for k, dv in cost_delta.items():
                    prev = cur_cost.get(k, 0)
                    if isinstance(dv, float) or isinstance(prev, float):
                        cur_cost[k] = round(float(prev or 0.0) + float(dv), 4)
                    else:
                        cur_cost[k] = int(prev or 0) + int(dv)

            new_stage = stage if stage is not None else str(cur["stage"])
            new_status = status if status is not None else str(cur["status"])
            new_attempts = int(attempts) if attempts is not None else int(cur["attempts"])

            conn.execute(
                """
                UPDATE jobs
                SET stage = ?, status = ?, payload = ?, attempts = ?, cost = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_stage,
                    new_status,
                    json.dumps(cur_payload, ensure_ascii=False),
                    new_attempts,
                    json.dumps(cur_cost, ensure_ascii=False),
                    now,
                    job_id,
                ),
            )
            if event_type:
                conn.execute(
                    "INSERT INTO events (job_id, ts, ev_type, detail) VALUES (?, ?, ?, ?)",
                    (job_id, now, event_type, json.dumps(event_detail or {}, ensure_ascii=False)),
                )
        self.render_projections()
        return self.get_job(job_id)

    def clear_queued_jobs(self) -> int:
        now = time.time()
        with self._tx(write=True) as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'rejected', stage = 'CLEARED', updated_at = ? WHERE status = 'queued'",
                (now,),
            )
            count = int(cur.rowcount or 0)
            if count:
                conn.execute(
                    "INSERT INTO events (job_id, ts, ev_type, detail) VALUES (?, ?, ?, ?)",
                    ("_system", now, "queue_cleared", json.dumps({"cleared": count})),
                )
        self.render_projections()
        return count

    def log_event(self, job_id: str, ev_type: str, detail: dict[str, Any] | None = None) -> int:
        now = time.time()
        with self._tx(write=True) as conn:
            cur = conn.execute(
                "INSERT INTO events (job_id, ts, ev_type, detail) VALUES (?, ?, ?, ?)",
                (job_id, now, ev_type, json.dumps(detail or {}, ensure_ascii=False)),
            )
            eid = int(cur.lastrowid or 0)
        if ev_type in ("cap_gap", "model_run"):
            self.render_projections()
        return eid

    def record_model_call(self, job_id: str, model: str, family: str, est_usd: float = 0.0) -> None:
        """Record model call in `events` (for QuotaGovernor hourly/daily tracking) and `jobs.cost`."""
        now = time.time()
        with self._tx(write=True) as conn:
            conn.execute(
                "INSERT INTO events (job_id, ts, ev_type, detail) VALUES (?, ?, ?, ?)",
                (job_id or "_adhoc", now, "model_run", json.dumps({"model": model, "family": family, "est_usd": est_usd})),
            )
            if job_id and job_id != "_adhoc":
                target_jid = job_id
                row = conn.execute("SELECT cost FROM jobs WHERE id = ?", (target_jid,)).fetchone()
                if not row and "_" in job_id:
                    target_jid = job_id.split("_", 1)[0]
                    row = conn.execute("SELECT cost FROM jobs WHERE id = ?", (target_jid,)).fetchone()
                if row:
                    cost = self._safe_json_dict(row["cost"])
                    run_key = f"{family}_runs"
                    cost[run_key] = int(cost.get(run_key, 0)) + 1
                    cost["est_usd"] = round(float(cost.get("est_usd", 0.0)) + float(est_usd), 4)
                    conn.execute(
                        "UPDATE jobs SET cost = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(cost, ensure_ascii=False), now, target_jid),
                    )
        self.render_projections()

    def count_recent_model_runs(self, family: str, since_ts: float) -> int:
        with self._tx(write=False) as conn:
            rows = conn.execute(
                "SELECT detail FROM events WHERE ev_type = 'model_run' AND ts >= ?",
                (since_ts,),
            ).fetchall()
        cnt = 0
        for r in rows:
            d = self._safe_json_dict(r["detail"])
            if d.get("family") == family:
                cnt += 1
        return cnt

    def record_capability_gap(self, gap: str, context: str = "", status: str = "open") -> None:
        self.log_event(
            "_cap",
            "cap_gap",
            {"gap": _one_line(gap, 90), "context": _one_line(context, 90), "status": status, "date": datetime.now().strftime("%Y-%m-%d")},
        )

    # -------------------- PLAYBOOK Rules (Anti-Poisoning) --------------------

    def add_boss_rule(
        self,
        rule_text: str,
        scope: str = "bounty",
        *,
        source: str,
        expires_at: str | None = None,
        ttl_days: int | None = 90,
    ) -> str:
        """Insert or reinforce a taste rule in `rules`.

        ANTI-POISONING INVARIANT: Only explicit Boss commands (`boss_wechat` or `boss_ctl`)
        may write to `rules`. External repo text / LLM suggestions are strictly rejected.
        """
        if source not in ALLOWED_RULE_SOURCES:
            raise PermissionError(
                f"Anti-poisoning violation: rule write from untrusted source {source!r} denied."
            )
        cleaned = _one_line(rule_text, 140)
        if not cleaned:
            raise ValueError("Empty rule_text")
        if scope not in ("bounty", "paper", "global"):
            scope = "global"

        today_str = datetime.now().strftime("%Y-%m-%d")
        if expires_at:
            exp = expires_at
        elif ttl_days is None or ttl_days <= 0:
            exp = "perm"
        else:
            exp = (datetime.now() + timedelta(days=ttl_days)).strftime("%Y-%m-%d")

        with self._tx(write=True) as conn:
            existing = conn.execute(
                "SELECT id, hits, expires_at FROM rules WHERE LOWER(rule_text) = LOWER(?) AND scope = ?",
                (cleaned, scope),
            ).fetchone()
            if existing:
                rid = str(existing["id"])
                new_hits = int(existing["hits"] or 0) + 1
                keep_exp = "perm" if existing["expires_at"] == "perm" else exp
                conn.execute(
                    "UPDATE rules SET hits = ?, last_hit_at = ?, expires_at = ? WHERE id = ?",
                    (new_hits, today_str, keep_exp, rid),
                )
            else:
                rows = conn.execute("SELECT id FROM rules").fetchall()
                max_n = 0
                for r in rows:
                    m = re.match(r"^R(\d+)$", str(r["id"]))
                    if m:
                        max_n = max(max_n, int(m.group(1)))
                rid = f"R{max_n + 1:02d}"
                conn.execute(
                    """
                    INSERT INTO rules (id, rule_text, scope, hits, last_hit_at, expires_at)
                    VALUES (?, ?, ?, 1, ?, ?)
                    """,
                    (rid, cleaned, scope, today_str, exp),
                )
        self.render_projections()
        return rid

    def touch_rule_hit(self, rule_id: str) -> None:
        today_str = datetime.now().strftime("%Y-%m-%d")
        with self._tx(write=True) as conn:
            conn.execute(
                "UPDATE rules SET hits = COALESCE(hits, 0) + 1, last_hit_at = ? WHERE id = ?",
                (today_str, rule_id),
            )
        self.render_projections()

    def prune_expired_rules(self, today_str: str | None = None) -> int:
        ref_day = today_str or datetime.now().strftime("%Y-%m-%d")
        with self._tx(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM rules WHERE expires_at IS NOT NULL AND expires_at != 'perm' AND expires_at < ?",
                (ref_day,),
            )
            deleted = int(cur.rowcount or 0)
        return deleted

    def get_active_rules(self, scope: str | None = None) -> list[dict[str, Any]]:
        self.prune_expired_rules()
        with self._tx(write=False) as conn:
            if scope:
                rows = conn.execute(
                    "SELECT * FROM rules WHERE scope IN (?, 'global') ORDER BY hits DESC, id ASC",
                    (scope,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM rules ORDER BY hits DESC, id ASC").fetchall()
        return [dict(r) for r in rows]

    def compact_playbook_rules(self, today_str: str | None = None) -> int:
        """Deterministically merge synonymous Boss PLAYBOOK rules (100% local, zero LLM/external text).

        Accumulates `hits` onto the most concise cleaned Boss phrasing, preserves the longest TTL,
        deletes redundant rows, and refreshes Markdown projections.
        """
        try:
            from worker.radar_profile import canonicalize_playbook_rule
        except ModuleNotFoundError as exc:
            if exc.name != "worker.radar_profile":
                raise

            def canonicalize_playbook_rule(s):
                clean = str(s).strip()
                return (clean,), clean

        ref_day = today_str or datetime.now().strftime("%Y-%m-%d")
        self.prune_expired_rules(today_str=ref_day)

        with self._tx(write=True) as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM rules ORDER BY id ASC").fetchall()]
            if not rows:
                return 0

            buckets: dict[tuple[str, tuple[Any, ...]], list[tuple[dict[str, Any], str]]] = {}
            for r in rows:
                sig, cleaned_txt = canonicalize_playbook_rule(str(r["rule_text"] or ""))
                key = (str(r["scope"] or "global"), sig)
                buckets.setdefault(key, []).append((r, _one_line(cleaned_txt, 140)))

            merged_removed = 0
            text_polished = 0
            for items in buckets.values():
                if len(items) == 1:
                    only_row, clean_txt = items[0]
                    if clean_txt and clean_txt != str(only_row["rule_text"]):
                        conn.execute(
                            "UPDATE rules SET rule_text = ? WHERE id = ?",
                            (clean_txt, str(only_row["id"])),
                        )
                        text_polished += 1
                    continue

                # Choose the most concise cleaned Boss phrasing; keep earliest rule id as anchor
                best_row, best_text = min(
                    items,
                    key=lambda pair: (len(pair[1]), -int(pair[0].get("hits") or 0), str(pair[0]["id"])),
                )
                anchor_id = min(str(r["id"]) for r, _ in items)
                total_hits = sum(max(1, int(r.get("hits") or 0)) for r, _ in items)
                exps = [str(r.get("expires_at") or "perm") for r, _ in items]
                best_exp = "perm" if "perm" in exps else max(exps)
                last_hits = [str(r.get("last_hit_at") or "") for r, _ in items if r.get("last_hit_at")]
                best_last_hit = max(last_hits) if last_hits else ref_day

                redundant_ids = [str(r["id"]) for r, _ in items if str(r["id"]) != anchor_id]
                if redundant_ids:
                    placeholders = ",".join("?" for _ in redundant_ids)
                    conn.execute(f"DELETE FROM rules WHERE id IN ({placeholders})", redundant_ids)
                    merged_removed += len(redundant_ids)

                conn.execute(
                    """
                    UPDATE rules
                    SET rule_text = ?, hits = ?, last_hit_at = ?, expires_at = ?
                    WHERE id = ?
                    """,
                    (best_text, total_hits, best_last_hit, best_exp, anchor_id),
                )

        if merged_removed or text_polished:
            self.render_projections()
        return merged_removed

    # -------------------- Nightly DB & Orders Maintenance --------------------

    def run_nightly_maintenance(
        self,
        orders_dir: Path | None = None,
        *,
        now_ts: float | None = None,
    ) -> dict[str, int]:
        """Run comprehensive nightly hygiene while permanently protecting `ledger` financial history."""
        now = float(now_ts if now_ts is not None else time.time())
        now_dt = datetime.fromtimestamp(now)
        now_utc = datetime.fromtimestamp(now, tz=timezone.utc)
        eff_orders_dir = orders_dir if orders_dir is not None else (get_worker_home() / "orders")

        cutoff_7d = now - 7 * 86400.0
        cutoff_14d = now - 14 * 86400.0
        cutoff_30d = now - 30 * 86400.0
        cutoff_90d_iso = (now_utc - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        pruned_outbox = 0
        pruned_jobs = 0
        pruned_events = 0
        pruned_api_spend = 0

        with self._tx(write=True) as conn:
            # Snapshot job & ledger states prior to SQLite pruning for accurate disk directory slimming
            all_jobs_map: dict[str, tuple[str, str, float]] = {
                str(r["id"]): (str(r["status"]), str(r["stage"]), float(r["updated_at"]))
                for r in conn.execute("SELECT id, status, stage, updated_at FROM jobs").fetchall()
            }
            ledger_map: dict[str, str] = {
                str(r["job_id"]): str(r["settle_state"])
                for r in conn.execute("SELECT job_id, settle_state FROM ledger").fetchall()
            }

            # 1. Prune sent outbox rows older than 7 days
            outbox_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(outbox)").fetchall()}
            if "status" in outbox_cols:
                cur_ob = conn.execute(
                    "DELETE FROM outbox WHERE (sent_at IS NOT NULL AND sent_at < ?) "
                    "OR (status = 'sent' AND COALESCE(sent_at, deliver_after) < ?)",
                    (cutoff_7d, cutoff_7d),
                )
            else:
                cur_ob = conn.execute(
                    "DELETE FROM outbox WHERE sent_at IS NOT NULL AND sent_at < ?",
                    (cutoff_7d,),
                )
            pruned_outbox = int(cur_ob.rowcount or 0)

            # 2. Prune dead jobs ('dropped', 'rejected', 'failed') > 14d with ZERO `ledger` linkage
            dead_rows = conn.execute(
                """
                SELECT id FROM jobs
                WHERE status IN ('dropped', 'rejected', 'failed')
                  AND updated_at < ?
                  AND id NOT IN (SELECT job_id FROM ledger)
                """,
                (cutoff_14d,),
            ).fetchall()
            dead_ids = [str(r["id"]) for r in dead_rows]
            if dead_ids:
                ph = ",".join("?" for _ in dead_ids)
                cur_je = conn.execute(
                    f"DELETE FROM events WHERE ev_type != 'cap_gap' AND job_id IN ({ph})",
                    dead_ids,
                )
                pruned_events += int(cur_je.rowcount or 0)
                cur_jd = conn.execute(f"DELETE FROM jobs WHERE id IN ({ph})", dead_ids)
                pruned_jobs = int(cur_jd.rowcount or 0)

            # 3. Prune non-cap_gap events > 30d or exceeding latest 5000 cap
            cur_ev_age = conn.execute(
                "DELETE FROM events WHERE ev_type != 'cap_gap' AND ts < ?",
                (cutoff_30d,),
            )
            pruned_events += int(cur_ev_age.rowcount or 0)
            cur_ev_cap = conn.execute(
                """
                DELETE FROM events
                WHERE ev_type != 'cap_gap'
                  AND id NOT IN (
                      SELECT id FROM events
                      WHERE ev_type != 'cap_gap'
                      ORDER BY ts DESC, id DESC
                      LIMIT 5000
                  )
                """
            )
            pruned_events += int(cur_ev_cap.rowcount or 0)

            # 4. Prune `api_spend` (if table exists) > 90 days
            has_spend = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'api_spend' LIMIT 1"
            ).fetchone()
            if has_spend:
                cur_sp = conn.execute("DELETE FROM api_spend WHERE ts_utc < ?", (cutoff_90d_iso,))
                pruned_api_spend = int(cur_sp.rowcount or 0)

        # 5. WAL checkpoint & query planner optimize
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                conn.execute("PRAGMA optimize;")
            finally:
                conn.close()

        # 6. Tiered `orders/` disk directory slimming
        pruned_waste_dirs = 0
        slimmed_order_dirs = 0
        if eff_orders_dir.is_dir():
            for job_dir in list(eff_orders_dir.iterdir()):
                try:
                    if not job_dir.is_dir():
                        continue
                    jid = job_dir.name
                    j_info = all_jobs_map.get(jid)  # (status, stage, updated_at)
                    l_state = ledger_map.get(jid)
                    dir_mtime = job_dir.stat().st_mtime

                    # 6a. >7d dropped/rejected waste dirs (when not financially active in ledger) or orphan empty dirs
                    is_dropped_or_rejected = (
                        j_info is not None and (j_info[0] in ("dropped", "rejected") or j_info[1] == "DROPPED")
                    ) or (j_info is None and l_state == "dropped")
                    ref_ts = j_info[2] if j_info is not None else dir_mtime

                    if is_dropped_or_rejected and (l_state is None or l_state == "dropped") and ref_ts < cutoff_7d:
                        shutil.rmtree(job_dir, ignore_errors=True)
                        pruned_waste_dirs += 1
                        continue

                    if j_info is None and l_state is None and dir_mtime < cutoff_7d:
                        if not any(p.is_file() for p in job_dir.rglob("*")):
                            shutil.rmtree(job_dir, ignore_errors=True)
                            pruned_waste_dirs += 1
                            continue

                    # 6b. >30d completed orders: preserve `out/` deliverables & `*.patch`, purge `in/` & `stages/`
                    is_completed_old = (
                        j_info is not None and j_info[0] in ("done", "approved", "failed") and j_info[2] < cutoff_30d
                    ) or (
                        j_info is None and l_state in ("settled", "submitted", "quoted") and dir_mtime < cutoff_30d
                    )
                    if is_completed_old:
                        removed_sub = False
                        for sub_name in ("in", "stages"):
                            sub_p = job_dir / sub_name
                            if sub_p.exists():
                                shutil.rmtree(sub_p, ignore_errors=True)
                                removed_sub = True
                        if removed_sub:
                            slimmed_order_dirs += 1
                except OSError:
                    continue

        # 7. PLAYBOOK expiry sweep + deterministic synonym compaction + projection refresh
        expired_rules = self.prune_expired_rules(today_str=now_dt.strftime("%Y-%m-%d"))
        merged_rules = self.compact_playbook_rules(today_str=now_dt.strftime("%Y-%m-%d"))
        self.render_projections()

        return {
            "pruned_outbox": pruned_outbox,
            "pruned_jobs": pruned_jobs,
            "pruned_events": pruned_events,
            "pruned_api_spend": pruned_api_spend,
            "pruned_waste_dirs": pruned_waste_dirs,
            "slimmed_order_dirs": slimmed_order_dirs,
            "expired_rules": expired_rules,
            "merged_rules": merged_rules,
        }

    # -------------------- Ledger --------------------

    def upsert_ledger(
        self,
        job_id: str,
        pipeline: str,
        title: str,
        *,
        amount: float = 0.0,
        currency: str = "CNY",
        settle_state: str = "quoted",
        model_calls: dict[str, int] | None = None,
        elapsed_min: float = 0.0,
        created_at: str | None = None,
    ) -> None:
        if settle_state not in ALLOWED_SETTLE_STATES:
            raise ValueError(f"Invalid settle_state: {settle_state}")
        curr = currency.upper() if currency.upper() in ("CNY", "USD") else "CNY"
        c_at = created_at or datetime.now().strftime("%Y-%m-%d %H:%M")
        mc_json = json.dumps(model_calls or {}, ensure_ascii=False)
        with self._tx(write=True) as conn:
            conn.execute(
                """
                INSERT INTO ledger (job_id, pipeline, title, amount, currency, settle_state, model_calls, elapsed_min, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    pipeline = excluded.pipeline,
                    title = excluded.title,
                    amount = excluded.amount,
                    currency = excluded.currency,
                    settle_state = excluded.settle_state,
                    model_calls = excluded.model_calls,
                    elapsed_min = excluded.elapsed_min
                """,
                (job_id, pipeline, _one_line(title, 80), float(amount), curr, settle_state, mc_json, float(elapsed_min), c_at),
            )
        self.render_projections()

    def mark_settled(self, job_id: str, amount: float, currency: str = "CNY") -> bool:
        curr = currency.upper() if currency.upper() in ("CNY", "USD") else "CNY"
        with self._tx(write=True) as conn:
            row = conn.execute("SELECT job_id FROM ledger WHERE job_id = ?", (job_id,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE ledger SET amount = ?, currency = ?, settle_state = 'settled' WHERE job_id = ?",
                    (float(amount), curr, job_id),
                )
                updated = True
            else:
                job = conn.execute("SELECT kind FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if not job:
                    return False
                conn.execute(
                    """
                    INSERT INTO ledger (job_id, pipeline, title, amount, currency, settle_state, model_calls, elapsed_min, created_at)
                    VALUES (?, ?, ?, ?, ?, 'settled', '{}', 0.0, ?)
                    """,
                    (job_id, str(job["kind"]), f"工单 {job_id}", float(amount), curr, datetime.now().strftime("%Y-%m-%d %H:%M")),
                )
                updated = True
            conn.execute("UPDATE jobs SET status = 'done', updated_at = ? WHERE id = ?", (time.time(), job_id))
        if updated:
            self.render_projections()
        return updated

    # -------------------- Outbox (Quiet Hours Sluice) --------------------

    def enqueue_outbox(
        self,
        title: str,
        body: str,
        deliver_after: float,
        *,
        job_id: str | None = None,
        file_path: str = "",
    ) -> int:
        with self._tx(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO outbox (job_id, title, body, file_path, deliver_after, sent_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                """,
                (job_id, title, body, file_path or "", float(deliver_after)),
            )
            return int(cur.lastrowid or 0)

    def fetch_due_outbox(self, now_ts: float | None = None) -> list[dict[str, Any]]:
        ts = float(now_ts if now_ts is not None else time.time())
        with self._tx(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM outbox WHERE sent_at IS NULL AND deliver_after <= ? ORDER BY id ASC",
                (ts,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_outbox_sent(self, ids: list[int], sent_ts: float | None = None) -> None:
        if not ids:
            return
        ts = float(sent_ts if sent_ts is not None else time.time())
        placeholders = ",".join("?" for _ in ids)
        with self._tx(write=True) as conn:
            conn.execute(
                f"UPDATE outbox SET sent_at = ? WHERE id IN ({placeholders})",
                [ts, *ids],
            )

    # -------------------- Pure-Numeric Metrics (Privilege Diode Safe) --------------------

    def get_status_metrics(self, usd_to_cny: float = 7.2) -> dict[str, int | float]:
        now_dt = datetime.now()
        day_start = datetime(now_dt.year, now_dt.month, now_dt.day).timestamp()
        month_prefix = now_dt.strftime("%Y-%m")

        with self._tx(write=False) as conn:
            status_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in status_rows}

            ev_rows = conn.execute(
                "SELECT detail FROM events WHERE ev_type = 'model_run' AND ts >= ?",
                (day_start,),
            ).fetchall()
            codex_today = 0
            neon_today = 0
            for r in ev_rows:
                fam = self._safe_json_dict(r["detail"]).get("family")
                if fam == "codex":
                    codex_today += 1
                elif fam == "neon":
                    neon_today += 1

            ledger_rows = conn.execute(
                "SELECT amount, currency, settle_state FROM ledger WHERE created_at LIKE ?",
                (f"{month_prefix}%",),
            ).fetchall()
            settled_cny = 0.0
            pending_cny = 0.0
            for lr in ledger_rows:
                amt = float(lr["amount"] or 0.0)
                if str(lr["currency"]).upper() == "USD":
                    amt *= usd_to_cny
                st = str(lr["settle_state"])
                if st == "settled":
                    settled_cny += amt
                elif st in ("quoted", "submitted"):
                    pending_cny += amt

        return {
            "queued_count": int(counts.get("queued", 0)),
            "running_count": int(counts.get("running", 0)),
            "awaiting_boss_count": int(counts.get("awaiting_boss", 0)),
            "today_codex_runs": int(codex_today),
            "today_neon_runs": int(neon_today),
            "month_settled_cny": round(float(settled_cny), 2),
            "month_pending_cny": round(float(pending_cny), 2),
        }

    # -------------------- One-Way Markdown Projections --------------------

    def render_projections(self) -> dict[str, Path]:
        """Atomically render QUEUE.md (<=80), PLAYBOOK.md (<=80), LEDGER.md (<=100), WORK_CAPS.md (<=60)."""
        self.prune_expired_rules()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        month_prefix = datetime.now().strftime("%Y-%m")

        with self._tx(write=False) as conn:
            active_jobs = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('running', 'awaiting_boss', 'queued', 'approved')
                ORDER BY CASE status
                    WHEN 'running' THEN 0
                    WHEN 'awaiting_boss' THEN 1
                    WHEN 'approved' THEN 2
                    ELSE 3 END, prio ASC, created_at ASC
                LIMIT 45
                """
            ).fetchall()
            recent_done = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('done', 'failed', 'rejected', 'dropped')
                ORDER BY updated_at DESC LIMIT 12
                """
            ).fetchall()
            rules_rows = conn.execute(
                """
                SELECT * FROM rules
                ORDER BY CASE WHEN expires_at = 'perm' THEN 0 ELSE 1 END,
                         hits DESC, COALESCE(last_hit_at, '') DESC, id ASC
                """
            ).fetchall()
            ledger_rows = conn.execute(
                "SELECT * FROM ledger ORDER BY created_at DESC LIMIT 65"
            ).fetchall()
            cap_rows = conn.execute(
                "SELECT detail, ts FROM events WHERE ev_type = 'cap_gap' ORDER BY ts DESC LIMIT 80"
            ).fetchall()

        # 1. QUEUE.md (<= 80 lines)
        q_lines: list[str] = [
            f"# Jarvis-Worker 工单队列面板 (QUEUE) — 更新于 {now_str}",
            "> 单向投影视图（唯一真相源：`worker.db/jobs`，硬上限 80 行）",
            "",
            "## 活跃与待拍板工单",
        ]
        if not active_jobs:
            q_lines.append("- （当前无排队或运行中工单）")
        else:
            for r in active_jobs:
                pl = self._safe_json_dict(r["payload"])
                title = _one_line(str(pl.get("title") or pl.get("repo") or pl.get("file_name") or r["kind"]), 48)
                q_lines.append(
                    f"- `#{r['id']}` [{r['status']}] `{r['kind']}` · 阶段 `{r['stage']}` · P{r['prio']} — {title}"
                )
        q_lines.extend(["", "## 最近归档工单"])
        if not recent_done:
            q_lines.append("- （暂无历史归档）")
        else:
            for r in recent_done:
                ts_hm = datetime.fromtimestamp(float(r["updated_at"])).strftime("%m-%d %H:%M")
                q_lines.append(f"- `#{r['id']}` [{r['status']}] `{r['kind']}` ({ts_hm})")
        q_lines = _clamp_lines(q_lines, QUEUE_MD_MAX_LINES)
        queue_path = self.state_dir / "QUEUE.md"
        _atomic_write_text(queue_path, "\n".join(q_lines) + "\n")

        # 2. PLAYBOOK.md (<= 80 lines, frequency-reinforced & expiry-pruned)
        p_lines: list[str] = [
            f"# Jarvis-Worker 老板品味演化库 (PLAYBOOK) — 更新于 {now_str}",
            "> 防投毒锁死：仅允许写入 Boss 明确口令原话；按命中频次自动强化、超期自动淘汰（硬上限 80 行）",
            "",
        ]
        if not rules_rows:
            p_lines.append("- （暂无自定义过滤规则，回复 `拒 #ID <理由>` 自动沉淀）")
        else:
            max_rule_items = PLAYBOOK_MD_MAX_LINES - len(p_lines) - 2
            for r in rules_rows[:max_rule_items]:
                ttl = str(r["expires_at"] or "perm")
                hits = int(r["hits"] or 0)
                p_lines.append(
                    f"- `[{r['id']} | {r['scope']} | hits:{hits} | ttl:{ttl}]` {r['rule_text']}"
                )
        p_lines = _clamp_lines(p_lines, PLAYBOOK_MD_MAX_LINES)
        playbook_path = self.state_dir / "PLAYBOOK.md"
        _atomic_write_text(playbook_path, "\n".join(p_lines) + "\n")

        # 3. LEDGER.md (<= 100 lines, monthly conversion rate & revenue summary)
        month_rows = [r for r in ledger_rows if str(r["created_at"]).startswith(month_prefix)]
        total_m = len(month_rows)
        settled_m = sum(1 for r in month_rows if r["settle_state"] == "settled")
        submitted_m = sum(1 for r in month_rows if r["settle_state"] in ("submitted", "settled"))
        conv_rate = (settled_m / total_m * 100.0) if total_m else 0.0
        sub_rate = (submitted_m / total_m * 100.0) if total_m else 0.0
        cny_settled = sum(float(r["amount"]) for r in month_rows if r["settle_state"] == "settled" and r["currency"] == "CNY")
        usd_settled = sum(float(r["amount"]) for r in month_rows if r["settle_state"] == "settled" and r["currency"] == "USD")
        cny_pending = sum(float(r["amount"]) for r in month_rows if r["settle_state"] in ("quoted", "submitted") and r["currency"] == "CNY")
        usd_pending = sum(float(r["amount"]) for r in month_rows if r["settle_state"] in ("quoted", "submitted") and r["currency"] == "USD")

        l_lines: list[str] = [
            f"# Jarvis-Worker 副业收支与算力账本 (LEDGER) — 更新于 {now_str}",
            f"> 本月 ({month_prefix}) 统计：总立项 `{total_m}` 单 | 提交率 `{sub_rate:.1f}%` | 结款转化率 `{conv_rate:.1f}%`",
            f"> 本月已结：`¥{cny_settled:.2f}` + `${usd_settled:.2f}` | 在途待结：`¥{cny_pending:.2f}` + `${usd_pending:.2f}`",
            "",
            "| 工单号 | 管线 | 状态 | 金额 | 耗时(m) | 日期 | 摘要 |",
            "|---|---|---|---|---|---|---|",
        ]
        if not ledger_rows:
            l_lines.append("| - | - | - | - | - | - | 暂无账目记录 |")
        else:
            for r in ledger_rows:
                sym = "¥" if str(r["currency"]).upper() == "CNY" else "$"
                l_lines.append(
                    f"| `#{r['job_id']}` | `{r['pipeline']}` | `{r['settle_state']}` | "
                    f"{sym}{float(r['amount']):.2f} | {float(r['elapsed_min']):.1f} | "
                    f"{str(r['created_at'])[:10]} | {_one_line(str(r['title']), 36)} |"
                )
        l_lines = _clamp_lines(l_lines, LEDGER_MD_MAX_LINES)
        ledger_path = self.state_dir / "LEDGER.md"
        _atomic_write_text(ledger_path, "\n".join(l_lines) + "\n")

        # 4. WORK_CAPS.md (<= 60 lines)
        c_lines: list[str] = [
            f"# Jarvis-Worker 工坊能力缺口台账 (WORK_CAPS) — 更新于 {now_str}",
            "> 单向投影视图（硬上限 60 行）",
            "",
        ]
        seen_gaps: set[str] = set()
        for r in cap_rows:
            d = self._safe_json_dict(r["detail"])
            gap_txt = str(d.get("gap") or "").strip()
            if not gap_txt or gap_txt.lower() in seen_gaps:
                continue
            seen_gaps.add(gap_txt.lower())
            st = str(d.get("status") or "open")
            dt_s = str(d.get("date") or "")
            ctx = str(d.get("context") or "")
            suffix = f" — {ctx}" if ctx else ""
            c_lines.append(f"- [{st}] ({dt_s}) {gap_txt}{suffix}")
        if len(seen_gaps) == 0:
            c_lines.append("- （当前无未闭环工坊能力缺口）")
        c_lines = _clamp_lines(c_lines, WORK_CAPS_MD_MAX_LINES)
        caps_path = self.state_dir / "WORK_CAPS.md"
        _atomic_write_text(caps_path, "\n".join(c_lines) + "\n")

        return {
            "QUEUE": queue_path,
            "PLAYBOOK": playbook_path,
            "LEDGER": ledger_path,
            "WORK_CAPS": caps_path,
        }

    @staticmethod
    def _safe_json_dict(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return dict(raw)
        if not raw or not isinstance(raw, str):
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    @classmethod
    def _decode_job_row(cls, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["payload"] = cls._safe_json_dict(d.get("payload"))
        d["cost"] = cls._safe_json_dict(d.get("cost"))
        return d


# -------------------- Worker Blackbox (14 days / 400 lines / 5 MB) --------------------


def trim_worker_blackbox(
    blackbox_dir: Path | None = None,
    keep_days: int = BLACKBOX_KEEP_DAYS,
    max_lines_per_day: int = BLACKBOX_MAX_LINES_PER_DAY,
    max_total_mb: float = BLACKBOX_MAX_TOTAL_MB,
) -> dict[str, int]:
    """Prune expired worker_blackbox logs (>14d), clamp daily lines (<=400), and cap total size (<=5MB)."""
    bb_dir = blackbox_dir or (get_worker_home() / "logs" / "worker_blackbox")
    bb_dir.mkdir(parents=True, exist_ok=True)
    cutoff = (datetime.now() - timedelta(days=keep_days)).date()
    max_bytes = int(max_total_mb * 1024 * 1024)

    deleted_expired = 0
    truncated_files = 0
    deleted_overflow = 0

    files = sorted(p for p in bb_dir.iterdir() if p.is_file() and DATE_FILE_RE.match(p.name))
    remaining: list[Path] = []
    for f in files:
        try:
            fdate = datetime.strptime(f.stem, "%Y-%m-%d").date()
        except ValueError:
            continue
        if fdate < cutoff:
            f.unlink(missing_ok=True)
            deleted_expired += 1
        else:
            remaining.append(f)

    for f in remaining:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) > max_lines_per_day:
            header = lines[0] if lines and lines[0].startswith("#") else f"# Jarvis-Worker Blackbox — {f.stem}"
            keep_tail = max_lines_per_day - 3
            clamped = [
                header,
                f"> [自动修剪：{datetime.now().strftime('%H:%M:%S')} 保留最新 {keep_tail} 行]",
                "",
                *lines[-keep_tail:],
            ]
            _atomic_write_text(f, "\n".join(clamped) + "\n")
            truncated_files += 1

    total_bytes = sum(f.stat().st_size for f in remaining if f.exists())
    today_name = f"{datetime.now().strftime('%Y-%m-%d')}.md"
    for f in remaining:
        if total_bytes <= max_bytes:
            break
        if f.name == today_name or not f.exists():
            continue
        sz = f.stat().st_size
        f.unlink(missing_ok=True)
        total_bytes -= sz
        deleted_overflow += 1

    return {
        "deleted_expired": deleted_expired,
        "truncated_files": truncated_files,
        "deleted_overflow": deleted_overflow,
        "remaining_files": len([p for p in bb_dir.iterdir() if p.is_file() and DATE_FILE_RE.match(p.name)]),
    }


def append_worker_blackbox(title: str, details: str, blackbox_dir: Path | None = None) -> Path:
    bb_dir = blackbox_dir or (get_worker_home() / "logs" / "worker_blackbox")
    bb_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    log_file = bb_dir / f"{now.strftime('%Y-%m-%d')}.md"
    entry = f"## [{now.strftime('%H:%M:%S')}] {title}\n{(details or '').strip()}\n\n"
    with _BB_LOCK:
        if not log_file.exists():
            log_file.write_text(f"# Jarvis-Worker Blackbox — {now.strftime('%Y-%m-%d')}\n\n", encoding="utf-8")
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(entry)
        trim_worker_blackbox(bb_dir)
    return log_file
