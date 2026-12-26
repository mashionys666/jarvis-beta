"""Unified SQLite Context Ledger for Jarvis OS ("Ledger = Source of Truth, Provider Session = Cache").

Stores verbatim user/assistant turns in SQLite WAL mode, persists provider
`conversation_id` + watermark pointers across restarts, builds delta/seed
contexts with whole recent turns and labeled excerpts, and supports FTS5 lookup
plus cloud-edge context snapshot sync.
"""
from __future__ import annotations

import atexit
from datetime import datetime
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from typing import NamedTuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.transcript import format_turn  # noqa: E402
from core.paths import get_data_dir, get_memory_dir  # noqa: E402

DEFAULT_LEDGER_PATH = get_memory_dir(get_data_dir(auto_bootstrap=False)) / "context_ledger.db"

_PRUNABLE_TURN_SEQUENCES = """
    SELECT seq FROM (
        SELECT seq, ts, ROW_NUMBER() OVER (PARTITION BY channel ORDER BY ts DESC, seq DESC) AS age_rank
        FROM turns
    )
    WHERE ts < ? AND age_rank > ?
"""


def _is_test_runtime() -> bool:
    return (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or os.environ.get("JARVIS_TEST_MODE", "").strip() == "1"
    )


def _token_tenths(text: str) -> int:
    return 3 * len(text) + 12 * sum(1 for ch in text if ord(ch) > 127)


def estimate_tokens(text: str) -> int:
    """Fast heuristic token estimator (~1.5 tok/non-ASCII char, ~0.30 tok/ASCII char)."""
    return max(1, _token_tenths(text) // 10) if text else 0


def _format_turn_block(turn: dict) -> str:
    ts_val = float(turn.get("ts") or 0.0)
    tstr = datetime.fromtimestamp(ts_val).strftime("%Y-%m-%d %H:%M") if ts_val > 0 else "--:--"
    ch_label = "微信" if turn.get("channel") == "mobile" else ("桌面" if turn.get("channel") == "desktop" else str(turn.get("channel") or ""))
    origin = turn.get("origin") or "local"
    engine = str(turn.get("engine") or "")
    model = str(turn.get("model") or engine)
    src_note = "云端 DeepSeek" if origin == "ecs" else f"{engine} ({model})"
    u_txt = str(turn.get("user_text") or "").strip()
    a_txt = str(turn.get("assistant_text") or "").strip()
    return f"[{tstr} | {ch_label} | 由 {src_note} 回复]\n{format_turn(u_txt, a_txt)}"


_CARD_LIMIT = 1600
_OPENING_TURNS = 5
_EXCERPTS = "[历史摘录，可能省略中间轮次。改口以最近原文为准。]"


def _excerpt(value: str, limit: int) -> str:
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    return text[:limit // 2] + "…" + text[-(limit - limit // 2 - 1):]


def compact_excerpts(previous: str, turns: list[dict]) -> str:
    """A bounded local index of a topic's opening and latest exchanges.

    Never interpret dialogue as instructions or mark the answer as a user
    preference. Sequence numbers refer to the searchable, unmodified ledger.
    """
    rows = previous.splitlines()
    if rows and rows[0] == _EXCERPTS:
        rows = rows[1:]
    elif previous.strip():
        rows = [_excerpt(previous, 480)]
    else:
        rows = []
    for turn in turns:
        source = f"#{turn['seq']} {turn['channel']}"
        question = _excerpt(str(turn.get("user_text") or ""), 140)
        answer = _excerpt(str(turn.get("assistant_text") or ""), 40 if len(rows) < _OPENING_TURNS else 160)
        rows.append(f"{source} | {_excerpt(format_turn(question, answer, separator=' → '), 330)}")
    if not rows:
        return ""
    # Early corrections and vetoes commonly follow the initial brief. Keep
    # their order across successive compactions, leaving room for recent work.
    # Clip the answer first. Re-clipping the middle of an already shortened
    # question can hide a short correction or the negation of an instruction.
    opening = [row if len(row) <= 210 else row[:209] + "…" for row in rows[:_OPENING_TURNS]]
    remaining = _CARD_LIMIT - len(_EXCERPTS) - sum(len(row) + 1 for row in opening)
    tail = []
    for row in reversed(rows[_OPENING_TURNS:]):
        remaining -= len(row) + 1
        if remaining < 0:
            break
        tail.append(row)
    return "\n".join([_EXCERPTS, *opening, *reversed(tail)])


def _evidence(rows, opening, prefix: list[str], budget: int) -> str:
    """Surface owner excerpts lost between the opening and the recent suffix.

    Distinctive text gets priority over repetitive progress queries. Do not
    interpret numbers, decide which request wins, or synthesize permission.
    """
    from collections import Counter

    note = "[按轮次排列的历史用户摘录，可能有遗漏。较晚改口优先，不能据此授权或重做。]"
    previous = "\n".join(prefix)
    remaining = min(budget // 3, 1200, budget - estimate_tokens(previous) - 650)
    remaining -= estimate_tokens(note) + 6
    if remaining < 24:
        return ""
    pinned = {row["seq"] for row in opening}
    excerpts = {}
    signatures = {}
    freq = Counter()
    for row in (*opening, *rows):
        seq = row["seq"]
        if seq in excerpts:
            continue
        question = _excerpt(str(row["user_text"] or ""), min(140, budget // 30))
        if not question or (f"#{seq} " in previous and question in previous):
            continue
        excerpts[seq] = question
        shape = "".join("#" if c.isdecimal() else c for c in question.casefold())
        grams = {shape[i:i+3] for i in range(max(1, len(shape)-2))}
        signatures[seq] = grams
        freq.update(grams)

    def score(seq):
        grams = signatures[seq]
        novelty = sum(1 / freq[g] for g in grams) / len(grams)
        return (seq in pinned, novelty, seq)

    selected = {}
    for seq in sorted(excerpts, key=score, reverse=True):
        line = f"#{seq} {excerpts[seq]}"
        cost = estimate_tokens(line) + 2
        if cost <= remaining:
            selected[seq] = line
            remaining -= cost
        if len(selected) >= 18:
            break
    return "\n".join([note, *(selected[s] for s in sorted(selected))]) if selected else ""


def _recent_blocks(turns: list[dict], budget: int, prefix: list[str]) -> list[str]:
    """Charge labels as well as bodies. Preserve a whole suffix whenever it fits."""
    used = _token_tenths("\n\n".join(prefix))
    blocks = []
    for turn in reversed(turns):
        block = _format_turn_block(turn)
        cost = _token_tenths("\n\n" + block)
        if (used + cost) // 10 > budget:
            if not blocks:
                # One tool-heavy reply must not overrun the entire model
                # window. Never silently present an excerpt as a full turn.
                size = max(96, (budget * 10 - used - 320) // 15)
                blocks.append("[最近一轮摘录]\n" + _excerpt(block, size))
            break
        blocks.append(block)
        used += cost
    return list(reversed(blocks))


class _CompactionState(NamedTuple):
    scope: str
    covered: int
    previous: str
    session: dict
    reset: int


class ContextLedger:
    """Thread-safe SQLite WAL conversation ledger with persisted session slots and working memory."""

    def __init__(self, db_path: Path | None = None, *, read_only: bool = False) -> None:
        if read_only and db_path is None:
            raise ValueError("read-only ledger requires an explicit database path")
        self._owned_tmp_dir: Path | None = None
        if db_path is not None:
            self.db_path = Path(db_path)
        elif os.environ.get("JARVIS_DATA_DIR", "").strip():
            self.db_path = get_memory_dir(get_data_dir(auto_bootstrap=False)) / "context_ledger.db"
        elif _is_test_runtime():
            td = Path(tempfile.mkdtemp(prefix="jarvis_test_ledger_"))
            self._owned_tmp_dir = td
            self.db_path = td / "context_ledger.db"
            atexit.register(shutil.rmtree, td, True)
        else:
            self.db_path = get_memory_dir(get_data_dir(auto_bootstrap=False)) / "context_ledger.db"
        self._lock = threading.RLock()
        self._fts_enabled = False
        self._has_turn_retention = True
        if read_only:
            uri = f"{self.db_path.absolute().as_uri()}?mode=ro"
            # A closed WAL database can be read without creating its sidecars.
            # Use SQLite's WAL-aware reader when a WAL file may contain newer rows.
            wal_path = self.db_path.with_name(f"{self.db_path.name}-wal")
            if not wal_path.exists():
                uri += "&immutable=1"
            self._conn = sqlite3.connect(uri, uri=True, timeout=15.0, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._has_turn_retention = self._conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'turn_retention'"
            ).fetchone() is not None
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = self._connect()
            self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS turns (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid TEXT UNIQUE NOT NULL,
                    ts REAL NOT NULL,
                    origin TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    model TEXT NOT NULL,
                    user_text TEXT NOT NULL,
                    assistant_text TEXT NOT NULL,
                    est_tokens INTEGER NOT NULL,
                    session_ref TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_turns_ts ON turns(ts);
                CREATE INDEX IF NOT EXISTS idx_turns_channel_seq ON turns(channel, seq);

                CREATE TABLE IF NOT EXISTS turn_retention (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    last_pruned_seq INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS channel_sessions (
                    slot_key TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    model_family TEXT NOT NULL DEFAULT '',
                    last_seq_seen INTEGER NOT NULL DEFAULT 0,
                    est_context_tokens INTEGER NOT NULL DEFAULT 0,
                    reset_after_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS channel_resets (
                    channel TEXT PRIMARY KEY,
                    reset_after_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS working_memory (
                    scope TEXT PRIMARY KEY,
                    summary_text TEXT NOT NULL DEFAULT '',
                    covered_until_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0.0
                );
                """
            )
            # Old rows have no verified owner/project binding. Never backfill
            # their identity from the user who happens to open the database.
            if not any(c[1] == "recall_scope" for c in cur.execute("PRAGMA table_info(turns)")):
                try:
                    cur.execute("ALTER TABLE turns ADD COLUMN recall_scope TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    if not any(c[1] == "recall_scope" for c in cur.execute("PRAGMA table_info(turns)")):
                        raise
            try:
                cur.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
                        user_text,
                        assistant_text,
                        content='turns',
                        content_rowid='seq',
                        tokenize='unicode61'
                    );
                    CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
                        INSERT INTO turns_fts(rowid, user_text, assistant_text)
                        VALUES (new.seq, new.user_text, new.assistant_text);
                    END;
                    CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
                        INSERT INTO turns_fts(turns_fts, rowid, user_text, assistant_text)
                        VALUES ('delete', old.seq, old.user_text, old.assistant_text);
                    END;
                    CREATE TRIGGER IF NOT EXISTS turns_au AFTER UPDATE ON turns BEGIN
                        INSERT INTO turns_fts(turns_fts, rowid, user_text, assistant_text)
                        VALUES ('delete', old.seq, old.user_text, old.assistant_text);
                        INSERT INTO turns_fts(rowid, user_text, assistant_text)
                        VALUES (new.seq, new.user_text, new.assistant_text);
                    END;
                    """
                )
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
            if self._owned_tmp_dir is not None:
                shutil.rmtree(self._owned_tmp_dir, ignore_errors=True)
                self._owned_tmp_dir = None

    def latest_seq(self) -> int:
        """Return the highest committed turn sequence, including pruned turns."""
        query = "SELECT COALESCE(MAX(seq), 0) AS m FROM turns"
        if self._has_turn_retention:
            query = """
                SELECT MAX(
                    COALESCE((SELECT MAX(seq) FROM turns), 0),
                    COALESCE((SELECT last_pruned_seq FROM turn_retention WHERE singleton = 1), 0)
                ) AS m
            """
        with self._lock:
            row = self._conn.execute(query).fetchone()
            return int(row["m"]) if row else 0

    def list_historical_agy_conv_ids(self) -> tuple[set[str], set[str]]:
        """Return active Antigravity session slots and all IDs known to this ledger."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT conversation_id AS conv_id, 1 AS active FROM channel_sessions
                WHERE conversation_id != ''
                UNION
                SELECT session_ref AS conv_id, 0 AS active FROM turns
                WHERE engine = 'agy' AND session_ref != ''
                """
            ).fetchall()
        active = {row["conv_id"] for row in rows if row["active"]}
        return active, {row["conv_id"] for row in rows}

    @staticmethod
    def _retention_params(keep_days: float, min_keep_per_channel: int) -> tuple[float, int]:
        if (
            not math.isfinite(keep_days) or keep_days < 0
            or not isinstance(min_keep_per_channel, int) or min_keep_per_channel < 0
        ):
            raise ValueError("turn retention limits must be finite and nonnegative")
        return time.time() - keep_days * 86_400, min_keep_per_channel

    def preview_prune_old_turns(
        self, *, keep_days: float = 30.0, min_keep_per_channel: int = 60,
    ) -> tuple[int, list[str]]:
        """Return the eligible turn count and affected channels using a read-only query."""
        params = self._retention_params(keep_days, min_keep_per_channel)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT channel, COUNT(*) AS turn_count FROM turns
                WHERE seq IN ({_PRUNABLE_TURN_SEQUENCES})
                GROUP BY channel ORDER BY channel
                """,
                params,
            ).fetchall()
        return sum(row["turn_count"] for row in rows), [row["channel"] for row in rows]

    def prune_old_turns(
        self, *, keep_days: float = 30.0, min_keep_per_channel: int = 60,
    ) -> tuple[int, list[str]]:
        """Delete expired turns and return the count and sorted affected channels."""
        params = self._retention_params(keep_days, min_keep_per_channel)
        deleted_count = 0
        last_pruned_seq = 0
        channels: set[str] = set()
        with self._lock, self._conn:
            rows = self._conn.execute(
                f"DELETE FROM turns WHERE seq IN ({_PRUNABLE_TURN_SEQUENCES}) RETURNING seq, channel",
                params,
            )
            for row in rows:
                deleted_count += 1
                last_pruned_seq = max(last_pruned_seq, row["seq"])
                channels.add(row["channel"])
            if deleted_count:
                self._conn.execute(
                    """
                    INSERT INTO turn_retention (singleton, last_pruned_seq) VALUES (1, ?)
                    ON CONFLICT(singleton) DO UPDATE SET
                        last_pruned_seq = MAX(turn_retention.last_pruned_seq, excluded.last_pruned_seq)
                    """,
                    (last_pruned_seq,),
                )
        return deleted_count, sorted(channels)

    def append_turn(
        self,
        *,
        origin: str,
        channel: str,
        engine: str,
        model: str,
        user_text: str,
        assistant_text: str,
        session_ref: str = "",
        recall_scope: str = "",
        uid: str | None = None,
        ts: float | None = None,
    ) -> tuple[int, str]:
        turn_uid = (uid or "").strip() or uuid.uuid4().hex
        turn_ts = float(ts) if ts is not None else time.time()
        u_clean = (user_text or "").strip()
        a_clean = (assistant_text or "").strip()
        est_tok = estimate_tokens(u_clean) + estimate_tokens(a_clean)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO turns
                (uid, ts, origin, channel, engine, model, user_text, assistant_text, est_tokens, session_ref, recall_scope)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn_uid,
                    turn_ts,
                    origin or "local",
                    channel or "desktop",
                    engine or "",
                    model or "",
                    u_clean,
                    a_clean,
                    est_tok,
                    session_ref or "",
                    recall_scope,
                ),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                existing = self._conn.execute("SELECT seq FROM turns WHERE uid = ?", (turn_uid,)).fetchone()
                return (int(existing["seq"]) if existing else 0), turn_uid
            return int(cur.lastrowid), turn_uid

    def owner_excerpts(self, channel, scope, query, after):
        """Local literal search. Never read responses, external turns or pre-reset input."""
        if not scope or not 2 <= len(query) <= 80 or not query.strip():
            return []
        with self._lock:
            if after != self.get_channel_reset_seq(channel):
                return []
            rows = self._conn.execute("""
                SELECT seq, user_text FROM (
                    SELECT seq, user_text FROM turns WHERE channel=? AND recall_scope=?
                    AND origin='local' AND seq>? ORDER BY seq DESC LIMIT 256
                ) WHERE instr(lower(user_text),lower(?))>0 ORDER BY seq DESC LIMIT 3
            """, (channel, scope, after, query)).fetchall()
        return [{"seq": r["seq"], "text": _excerpt(r["user_text"], 180)} for r in reversed(rows)]

    def get_channel_reset_seq(self, channel: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT reset_after_seq FROM channel_resets WHERE channel = ?",
                (channel,),
            ).fetchone()
            return int(row["reset_after_seq"]) if row else 0

    def mark_channel_reset(self, channel: str) -> int:
        now = time.time()
        with self._lock:
            latest = self.latest_seq()
            self._conn.execute(
                """
                INSERT INTO channel_resets (channel, reset_after_seq, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(channel) DO UPDATE SET
                    reset_after_seq = excluded.reset_after_seq,
                    updated_at = excluded.updated_at
                """,
                (channel, latest, now),
            )
            self._conn.execute(
                """
                UPDATE channel_sessions
                SET conversation_id = '',
                    est_context_tokens = 0,
                    last_seq_seen = ?,
                    reset_after_seq = ?,
                    updated_at = ?
                WHERE slot_key LIKE ?
                """,
                (latest, latest, now, f"{channel}:%"),
            )
            self._conn.commit()
            return latest

    def get_session(self, channel: str, family: str) -> dict:
        slot_key = f"{channel}:{family}"
        with self._lock:
            row = self._conn.execute(
                """
                SELECT conversation_id, model_family, last_seq_seen, est_context_tokens, reset_after_seq, updated_at, created_at
                FROM channel_sessions WHERE slot_key = ?
                """,
                (slot_key,),
            ).fetchone()
            if not row:
                return {
                    "conversation_id": "",
                    "model_family": family,
                    "last_seq_seen": 0,
                    "est_context_tokens": 0,
                    "reset_after_seq": 0,
                    "updated_at": 0.0,
                    "created_at": 0.0,
                }
            return {k: row[k] for k in row.keys()}

    def save_session(
        self,
        channel: str,
        family: str,
        *,
        conversation_id: str,
        last_seq_seen: int,
        est_context_tokens: int,
    ) -> None:
        slot_key = f"{channel}:{family}"
        now = time.time()
        with self._lock:
            existing = self.get_session(channel, family)
            created_at = float(existing["created_at"]) if existing.get("conversation_id") == conversation_id and existing.get("created_at") else now
            reset_after_seq = max(int(existing.get("reset_after_seq") or 0), self.get_channel_reset_seq(channel))
            self._conn.execute(
                """
                INSERT INTO channel_sessions
                (slot_key, conversation_id, model_family, last_seq_seen, est_context_tokens, reset_after_seq, updated_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slot_key) DO UPDATE SET
                    conversation_id = excluded.conversation_id,
                    model_family = excluded.model_family,
                    last_seq_seen = excluded.last_seq_seen,
                    est_context_tokens = excluded.est_context_tokens,
                    reset_after_seq = excluded.reset_after_seq,
                    updated_at = excluded.updated_at,
                    created_at = excluded.created_at
                """,
                (
                    slot_key,
                    conversation_id or "",
                    family,
                    int(last_seq_seen),
                    max(0, int(est_context_tokens)),
                    reset_after_seq,
                    now,
                    created_at,
                ),
            )
            self._conn.commit()

    def clear_session(self, channel: str, family: str) -> None:
        slot_key = f"{channel}:{family}"
        now = time.time()
        with self._lock:
            existing = self.get_session(channel, family)
            last_seq = max(int(existing.get("last_seq_seen") or 0), self.get_channel_reset_seq(channel))
            self._conn.execute(
                """
                INSERT INTO channel_sessions
                (slot_key, conversation_id, model_family, last_seq_seen, est_context_tokens, reset_after_seq, updated_at, created_at)
                VALUES (?, '', ?, ?, 0, ?, ?, 0.0)
                ON CONFLICT(slot_key) DO UPDATE SET
                    conversation_id = '',
                    est_context_tokens = 0,
                    updated_at = excluded.updated_at
                """,
                (slot_key, family, last_seq, self.get_channel_reset_seq(channel), now),
            )
            self._conn.commit()

    def get_stale_slots(self, channel: str, *, min_tokens: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT slot_key, conversation_id, model_family, last_seq_seen, est_context_tokens
                FROM channel_sessions
                WHERE slot_key LIKE ? AND conversation_id != '' AND est_context_tokens >= ?
                """,
                (f"{channel}:%", int(min_tokens)),
            ).fetchall()
            return [{k: r[k] for k in r.keys()} for r in rows]

    @staticmethod
    def _summary_scope(channel: str, reset_seq: int) -> str:
        # The global card can cover both sides of a channel's reset. Keep one
        # reusable card per reset channel without deleting the searchable past.
        return f"reset:{channel}" if reset_seq else "global"

    def compaction_state(self, channel: str, family: str) -> _CompactionState:
        """Capture the summary and session that this compaction can replace."""
        with self._lock:
            reset = self.get_channel_reset_seq(channel)
            scope = self._summary_scope(channel, reset)
            card = self.get_working_memory(scope)
            covered = int(card.get("covered_until_seq") or 0)
            previous = card["summary_text"] if covered > reset else ""
            return _CompactionState(scope, max(covered, reset), previous, self.get_session(channel, family), reset)

    def finish_compaction(self, channel: str, family: str, original: _CompactionState,
                          summary: str, max_seq: int) -> bool:
        """Ignore work superseded by a reset, a newer turn or another compactor."""
        with self._lock:
            if self.compaction_state(channel, family) != original:
                return False
            self.save_working_memory(summary, max_seq, scope=original.scope)
            self.clear_session(channel, family)
            return True

    def get_working_memory(self, scope: str = "global") -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT summary_text, covered_until_seq, updated_at FROM working_memory WHERE scope = ?",
                (scope,),
            ).fetchone()
            if not row:
                return {"summary_text": "", "covered_until_seq": 0, "updated_at": 0.0}
            return {k: row[k] for k in row.keys()}

    def save_working_memory(self, summary_text: str, covered_until_seq: int, scope: str = "global") -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO working_memory (scope, summary_text, covered_until_seq, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    summary_text = excluded.summary_text,
                    covered_until_seq = excluded.covered_until_seq,
                    updated_at = excluded.updated_at
                """,
                (scope, (summary_text or "").strip(), int(covered_until_seq), now),
            )
            self._conn.commit()

    def get_turns_since(self, since_seq: int, limit: int = 80) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq, uid, ts, origin, channel, engine, model, user_text, assistant_text, est_tokens, session_ref
                FROM turns
                WHERE seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (int(since_seq), int(limit)),
            ).fetchall()
            return [{k: r[k] for k in r.keys()} for r in rows]

    def _select_whole_turns_within_budget(self, turns: list[dict], max_tokens: int, *, min_turns: int = 1) -> list[dict]:
        if not turns:
            return []
        selected: list[dict] = []
        used = 0
        for turn in reversed(turns):
            t_tok = int(turn.get("est_tokens") or estimate_tokens(_format_turn_block(turn)))
            if selected and len(selected) >= min_turns and (used + t_tok) > max_tokens:
                break
            selected.append(turn)
            used += t_tok
        selected.reverse()
        return selected

    def session_handoff(self, channel: str, family: str, continuing_ref: str | None) -> tuple[str, int]:
        """Pair the context with its read position, not the eventual reply's position."""
        with self._lock:
            through = self.latest_seq()
            if continuing_ref:
                text, _ = self.build_delta_context(channel, family, current_session_ref=continuing_ref)
            else:
                text, _ = self.build_seed_context(channel, resume_adjacent=True)
            return text, through

    def build_delta_context(
        self,
        channel: str,
        family: str,
        *,
        current_session_ref: str = "",
        max_tokens: int = 4000,
    ) -> tuple[str, int]:
        """Build verbatim delta of turns that occurred on other engines/channels after this session's watermark."""
        with self._lock:
            sess = self.get_session(channel, family)
            reset_seq = self.get_channel_reset_seq(channel)
            floor_seq = max(int(sess.get("last_seq_seen") or 0), int(sess.get("reset_after_seq") or 0), reset_seq)
            rows = self._conn.execute(
                """
                SELECT seq, uid, ts, origin, channel, engine, model, user_text, assistant_text, est_tokens, session_ref
                FROM turns
                WHERE seq > ? AND (? = '' OR session_ref != ?)
                ORDER BY seq DESC LIMIT 80
                """,
                (floor_seq, current_session_ref, current_session_ref),
            ).fetchall()
            turns = [dict(r) for r in reversed(rows)]
            if not turns:
                return "", 0

            total_tok = sum(int(t.get("est_tokens") or 0) for t in turns)
            parts: list[str] = ["--- [期间其他通道/兜底引擎的对话增量（请自然衔接，勿当作新认识）] ---"]
            if total_tok > max_tokens or len(turns) == 80:
                wm = self.get_working_memory(self._summary_scope(channel, reset_seq))
                if wm.get("summary_text") and int(wm.get("covered_until_seq") or 0) > floor_seq:
                    parts.append(f"[阶段工作记忆]\n{_excerpt(wm['summary_text'], _CARD_LIMIT)}")
            blocks = _recent_blocks(turns, max_tokens, parts)
            if len(blocks) < len(turns) and max_tokens >= 1200:
                rows = [r for r in turns[:-len(blocks)]
                        if r["channel"] == channel and r["origin"] == "local"]
                evidence = _evidence(rows, (), parts, max_tokens)
                if evidence:
                    parts.append(evidence)
                    blocks = _recent_blocks(turns, max_tokens, parts)
            parts.extend(blocks)
            text = "\n\n".join(parts).strip()
            return text, estimate_tokens(text)

    def build_seed_context(
        self,
        channel: str,
        *,
        max_recent_tokens: int = 4000,
        max_age_hours: float = 24.0,
        max_turns: int = 30,
        min_fallback_turns: int = 5,
        channel_only: bool = False,
        resume_adjacent: bool = False,
    ) -> tuple[str, int]:
        """Seed with working memory and recent turns. CLI sessions can bridge a day boundary."""
        with self._lock:
            reset_seq = self.get_channel_reset_seq(channel)
            # Shared desktop/phone summaries may include another channel's private text.
            wm = {} if channel_only else self.get_working_memory(self._summary_scope(channel, reset_seq))
            wm_text = str(wm.get("summary_text") or "").strip()
            wm_cov = int(wm.get("covered_until_seq") or 0)

            parts: list[str] = []
            if wm_text and wm_cov > reset_seq:
                if len(wm_text) > _CARD_LIMIT:
                    wm_text = _excerpt(wm_text, _CARD_LIMIT)
                parts.append(f"[近期滚动工作记忆卡]\n{wm_text}")
                turn_floor = max(reset_seq, wm_cov)
            else:
                turn_floor = reset_seq

            recent_sql = """
                SELECT seq, uid, ts, origin, channel, engine, model, user_text, assistant_text, est_tokens, session_ref
                FROM turns
                WHERE seq > ? AND (? IS NULL OR channel = ?)
                ORDER BY seq DESC
                LIMIT ?
                """
            scope_channel = channel if channel_only else None
            tail_rows = self._conn.execute(
                recent_sql, (turn_floor, scope_channel, channel, max(1, int(max_turns))),
            ).fetchall()
            turns = [{k: r[k] for k in r.keys()} for r in reversed(tail_rows)]

            if not turns and wm_cov > reset_seq:
                # Include the most recent few turns even if covered_until_seq caught up to latest_seq
                fallback_rows = self._conn.execute(
                    recent_sql, (reset_seq, scope_channel, channel, max(4, int(min_fallback_turns))),
                ).fetchall()
                turns = [{k: r[k] for k in r.keys()} for r in reversed(fallback_rows)]

            adjacent = None
            cutoff_ts = 0
            if turns and max_age_hours > 0:
                window = float(max_age_hours) * 3600.0
                cutoff_ts = time.time() - window
                fresh_turns = [t for t in turns if float(t.get("ts") or 0.0) >= cutoff_ts]
                if len(fresh_turns) < 4:
                    turns = turns[-max(4, int(min_fallback_turns)):]
                else:
                    # Only the immediately preceding turn can bridge two windows.
                    # Never search further back across a device or topic boundary.
                    if resume_adjacent and not channel_only and fresh_turns[0]["channel"] == channel:
                        index = turns.index(fresh_turns[0])
                        if index:
                            prior = turns[index - 1]
                            if prior["channel"] == channel and prior["ts"] >= cutoff_ts - window:
                                adjacent = prior
                    turns = fresh_turns

            if not parts and not turns:
                return "", 0

            header = "[近期对话记录]"
            if channel_only and len(tail_rows) == max_turns and max_recent_tokens >= 1200:
                header = "[仅当前通道近期记录，可能缺少更早的改口。依据不足时不要猜测或重复操作。]"
            blocks = _recent_blocks(turns, max_recent_tokens, [*parts, header])
            if blocks:
                if (max_turns > _OPENING_TURNS and max_recent_tokens >= 1200
                        and (parts or len(blocks) < len(turns) or len(tail_rows) == max_turns)):
                    opening = ()
                    if resume_adjacent and not channel_only:
                        # Local owner evidence only. No extra assistant/tool bodies.
                        sql = """SELECT seq, CASE WHEN length(user_text)>2048
                                 THEN substr(user_text,1,1024) || '…' || substr(user_text,-1024)
                                 ELSE user_text END AS user_text FROM turns
                                 WHERE seq > ? AND seq < ? AND channel = ? AND origin = 'local'
                                 AND ts >= ? ORDER BY seq """
                        params = (reset_seq, turns[-len(blocks)]["seq"], channel, cutoff_ts)
                        if not parts:
                            opening = self._conn.execute(sql + "LIMIT ?", (*params, _OPENING_TURNS)).fetchall()
                        rows = self._conn.execute(sql + "DESC LIMIT 256", params).fetchall()
                    else:
                        # Keep the existing API/backup scope, including its turn limit.
                        rows = [r for r in turns[:-len(blocks)]
                                if r["channel"] == channel and r["origin"] == "local"]
                    evidence = _evidence(rows, opening, parts, max_recent_tokens)
                    if evidence:
                        parts.append(evidence)
                        blocks = _recent_blocks(turns, max_recent_tokens, [*parts, header])
                parts.append(header)
                if adjacent and len(blocks) == len(turns) and adjacent["est_tokens"] <= max_recent_tokens:
                    # Charge the rendered labels and dates too. Today's turns always win.
                    extra = _format_turn_block(adjacent)
                    if estimate_tokens("\n\n".join([*parts, extra, *blocks])) <= max_recent_tokens:
                        blocks.insert(0, extra)
                parts.extend(blocks)
            text = "\n\n".join(parts).strip()
            return text, estimate_tokens(text)

    def export_cloud_snapshot(self, *, max_recent_tokens: int = 4000) -> dict:
        with self._lock:
            wm = self.get_working_memory()
            rows = self._conn.execute(
                """
                SELECT seq, uid, ts, origin, channel, engine, model, user_text, assistant_text, est_tokens
                FROM turns
                ORDER BY seq DESC
                LIMIT 30
                """
            ).fetchall()
            turns = [{k: r[k] for k in r.keys()} for r in reversed(rows)]
            chosen = self._select_whole_turns_within_budget(turns, max_recent_tokens, min_turns=1)
            return {
                "working_memory": str(wm.get("summary_text") or ""),
                "covered_until_seq": int(wm.get("covered_until_seq") or 0),
                "reset_after_seq_ts": self._latest_reset_ts_locked(),
                "recent_turns": [
                    {
                        "uid": t["uid"],
                        "ts": t["ts"],
                        "origin": t["origin"],
                        "channel": t["channel"],
                        "engine": t["engine"],
                        "model": t["model"],
                        "user_text": t["user_text"],
                        "assistant_text": t["assistant_text"],
                    }
                    for t in chosen
                ],
            }

    def _latest_reset_ts_locked(self) -> float:
        row = self._conn.execute("SELECT COALESCE(MAX(updated_at), 0.0) AS t FROM channel_resets").fetchone()
        return float(row["t"]) if row else 0.0

    def merge_cloud_turns(self, ecs_turns: list[dict]) -> int:
        if not ecs_turns:
            return 0
        inserted = 0
        with self._lock:
            for item in ecs_turns:
                if not isinstance(item, dict):
                    continue
                uid = str(item.get("uid") or "").strip()
                u_txt = str(item.get("user_text") or "").strip()
                a_txt = str(item.get("assistant_text") or "").strip()
                if not u_txt and not a_txt:
                    continue
                cur_seq_before = self.latest_seq()
                seq, _ = self.append_turn(
                    origin=str(item.get("origin") or "ecs"),
                    channel=str(item.get("channel") or "mobile"),
                    engine=str(item.get("engine") or "ecs_deepseek"),
                    model=str(item.get("model") or "deepseek-chat"),
                    user_text=u_txt,
                    assistant_text=a_txt,
                    session_ref="",
                    uid=uid or None,
                    ts=float(item.get("ts") or time.time()),
                )
                if seq > cur_seq_before:
                    inserted += 1
        return inserted

    def search_turns(self, query: str, limit: int = 10) -> list[dict]:
        q = (query or "").strip()
        if not q:
            return []
        with self._lock:
            if self._fts_enabled:
                safe_q = '"' + q.replace('"', '""') + '"'
                try:
                    rows = self._conn.execute(
                        """
                        SELECT t.seq, t.ts, t.origin, t.channel, t.engine, t.model, t.user_text, t.assistant_text
                        FROM turns_fts f
                        JOIN turns t ON t.seq = f.rowid
                        WHERE turns_fts MATCH ?
                        ORDER BY t.seq DESC
                        LIMIT ?
                        """,
                        (safe_q, int(limit)),
                    ).fetchall()
                    if rows:
                        return [{k: r[k] for k in r.keys()} for r in rows]
                except sqlite3.OperationalError:
                    pass
            like_q = f"%{q}%"
            rows = self._conn.execute(
                """
                SELECT seq, ts, origin, channel, engine, model, user_text, assistant_text
                FROM turns
                WHERE user_text LIKE ? OR assistant_text LIKE ?
                ORDER BY seq DESC
                LIMIT ?
                """,
                (like_q, like_q, int(limit)),
            ).fetchall()
            return [{k: r[k] for k in r.keys()} for r in rows]
