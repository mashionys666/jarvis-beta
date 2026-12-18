"""Bind reusable defaults to real receipts, atomically with the ledger write."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re
import time
import unicodedata

from core.experience import Example, Situation, Source, recommend


def noun(value):
    token = unicodedata.normalize("NFKC", value or "").strip().casefold()
    return token if re.fullmatch(r"[^\W\d_][\w -]{0,31}", token) else ""


def category_name(value):
    return value.strip() if isinstance(value, str) and noun(value) else ""


@dataclass(frozen=True)
class Features:
    item: str
    concept: str = ""
    purpose: str = ""
    shorthand: bool = False
    local: bool = False
    suggested: str = ""


def _ensure(conn):
    # Only labels and provenance. No second copy of the purchase, value or conversation.
    conn.execute("""CREATE TABLE IF NOT EXISTS ledger_habits(
        uid TEXT PRIMARY KEY, item TEXT NOT NULL, concept TEXT NOT NULL, purpose TEXT NOT NULL,
        shorthand INTEGER NOT NULL, source TEXT NOT NULL, marked REAL NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ledger_habit_item ON ledger_habits(item, marked)")
    conn.execute("CREATE INDEX IF NOT EXISTS ledger_habit_concept ON ledger_habits(concept, marked)")


def _situation(code, item, concept="", purpose=""):
    return Situation("ledger.expense.category." + code, noun(item), noun(concept), noun(purpose))


def _history(conn, target):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_habits'").fetchone():
        return []
    # Ordinary shorthand needs just the subject index. A model turn may additionally
    # compare terminology around subjects associated with this concept.
    rows = conn.execute("""
        SELECT h.item,h.concept,h.purpose,h.source,h.shorthand,h.marked,e.category
        FROM ledger_habits h JOIN drawer_entries e ON h.uid=e.uid
        WHERE e.drawer='ledger' AND e.direction='expense' AND e.currency=:currency
          AND (h.item=:subject OR h.concept IN (
              SELECT DISTINCT a.concept FROM ledger_habits a
              WHERE :concept<>'' AND a.concept<>'' AND a.purpose=:purpose
                AND a.marked>=:since AND a.source<>'predicted'
                AND a.item IN (SELECT b.item FROM ledger_habits b
                               WHERE b.concept=:concept AND b.purpose=:purpose
                               AND b.marked>=:since AND b.source<>'predicted')))
          AND h.marked>=:since AND h.source<>'predicted'
        ORDER BY h.marked DESC,h.rowid DESC LIMIT 129
    """, dict(currency=target.scope.rsplit(".", 1)[1], subject=target.subject, concept=target.concept,
              purpose=target.purpose, since=time.time()-180*86400)).fetchall()
    if len(rows) > 128:
        return []  # Don't decide on a truncated conflict set.
    return [(Example(Situation(target.scope, item, concept, purpose), category,
                     date.fromtimestamp(marked).isoformat(), Source(source)), short)
            for item, concept, purpose, source, short, marked, category in rows
            if category_name(category)]


def familiar(conn, item, currency):
    """Recognize only a previously observed short input. No predicted aliases."""
    target = _situation(currency, item)
    history = _history(conn, target)
    if not any(short for _, short in history):
        return None
    return recommend(target, [e for e, _ in history], shorthand=True)


def classify(conn, uid, currency, category, features):
    """Caller owns a write transaction. An explicitly specified category always wins."""
    if not features:
        return category
    target = _situation(currency, features.item, features.concept, features.purpose)
    if not target.subject or (features.purpose and not target.purpose) or (features.concept and not target.concept):
        return category or category_name(features.suggested)
    _ensure(conn)
    history = _history(conn, target)
    choice = None
    if features.local or not category:
        choice = recommend(target, [e for e, _ in history], shorthand=features.local)
    if features.local:
        # Retain the learned semantic identity for a later correction on this receipt.
        known = next((e.situation for e, _ in history if e.situation.concept), None)
        if choice and known:
            target = known
    result = choice.value if choice else category or category_name(features.suggested)
    source = Source.PREDICTED if (choice or features.local or not category_name(result)) else Source.OBSERVED
    conn.execute("INSERT INTO ledger_habits VALUES(?,?,?,?,?,?,?)",
                 (uid, target.subject, target.concept, target.purpose, int(features.shorthand),
                  source.value, time.time()))
    return result


def feedback(conn, row, category):
    """Only a direct user edit can promote a receipt to correction evidence."""
    _ensure(conn)
    if category is None:
        conn.execute("DELETE FROM ledger_habits WHERE uid=?", (row["uid"],))
    else:
        # A direct edit also confirms the literal item supplied by the CLI.
        # Unknown or conflicting contexts remain ineligible for local shorthand.
        conn.execute("UPDATE ledger_habits SET source=?, marked=?, shorthand=1 WHERE uid=?",
                     (Source.CORRECTED.value, time.time(), row["uid"]))
