"""Personal cash flow. One source of truth: the existing local ledger drawer."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import date, timedelta
import json
from pathlib import Path
import re
import sqlite3
import time

from app.memory_tree import MemoryTreeEngine, currency_symbol
from core.paths import get_data_dir, require_plain_path


def ledger_path(base):
    return Path(base or get_data_dir(auto_bootstrap=False)) / "memory" / "memory_tree.db"


def _checked_db(base):
    db = require_plain_path(ledger_path(base))
    for suffix in ("-wal", "-shm", "-journal"):
        require_plain_path(db.with_name(db.name + suffix))
    require_plain_path(db.parent / "drawers/ledger")
    return db


@contextmanager
def book(base, existing=None):
    if existing is not None:
        yield existing
        return
    with MemoryTreeEngine(db_path=_checked_db(base)) as engine:
        yield engine


def enabled(base):
    from app.tools import _api_tool_names
    return "memory_drawer" in _api_tool_names(base, base_only=True)


def money(cents, currency):
    whole, fraction = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{currency_symbol(currency)}{whole:,}.{fraction:02d}"


def bounds(period):
    """Half-open local calendar interval and a comparable previous period."""
    if not isinstance(period, str) or not re.fullmatch(r"20[0-9]{2}(?:-(?:0[1-9]|1[0-2]))?", period):
        raise ValueError("Invalid period")
    year = int(period[:4])
    if len(period) == 4:
        return f"{year-1}-01-01", f"{year}-01-01", f"{year+1}-01-01"
    start = date.fromisoformat(period + "-01")
    return ((start - timedelta(days=1)).replace(day=1).isoformat(), start.isoformat(),
            (start + timedelta(days=31)).replace(day=1).isoformat())


def _bucket():
    return dict(count=0, income=0, expense=0)


def _add(bucket, direction, cents, count):
    bucket[direction] += cents
    bucket["count"] += count


def report(engine, period, *, details=False):
    """Aggregate cents independently by currency. No text search or model call."""
    with engine._lock:
        return _aggregate(engine._conn, period, details)


def tool_report(base, period: str, *, currency: str | None = None, breakdown: bool = False) -> str:
    """Only the default projection excludes all merchant, tag and category text."""
    bounds(period)
    with book(base) as engine:
        rows = report(engine, period)["currencies"]
    if currency is not None:
        rows = [row for row in rows if row["currency"] == currency]
    if breakdown:
        detailed = dict(period=period, currencies=rows, count=sum(r["count"] for r in rows))
        return json.dumps(dict(detailed, unit="integer cents", formatted=describe(detailed)), ensure_ascii=False)
    totals = []
    for row in rows:
        code = row["currency"]
        if code not in {"CNY", "USD", "GBP"}:
            raise ValueError("Unsupported currency")
        item = {"currency": code, "count": int(row["count"])}
        for key in ("income", "expense", "net"):
            cents = row[key]
            if type(cents) is not int:
                raise ValueError("Invalid ledger amount")
            whole, fraction = divmod(abs(cents), 100)
            item[key] = f"{'-' if cents < 0 else ''}{whole}.{fraction:02d}"
        totals.append(item)
    return json.dumps({"period": period, "currencies": totals}, separators=(",", ":"))


def _aggregate(conn, period, details=False):
    previous, start, end = bounds(period)
    currencies, prior = {}, {}
    with conn:
        conn.execute("BEGIN")
        for row in conn.execute("""
            SELECT currency, direction, year_month, category, COUNT(*) AS n,
                   SUM(CAST(ROUND(amount * 100) AS INTEGER)) AS cents
            FROM drawer_entries WHERE drawer='ledger' AND event_date>=? AND event_date<?
              AND direction IN ('expense','income') AND amount>0
            GROUP BY currency, direction, year_month, category
        """, (previous, end)):
            code, direction, month, category, count, cents = row
            if month < start[:7]:
                _add(prior.setdefault(code, _bucket()), direction, cents, count)
                continue
            bucket = currencies.setdefault(code, dict(_bucket(), categories={}, months={}))
            _add(bucket, direction, cents, count)
            _add(bucket["months"].setdefault(month, _bucket()), direction, cents, count)
            if direction == "expense":
                cat = category.strip()[:40]
                bucket["categories"][cat] = bucket["categories"].get(cat, 0) + cents

        entries = []
        if details:
            entries = [dict(r) for r in conn.execute("""
                SELECT uid,event_date,content,category,currency,direction,
                       CAST(ROUND(amount * 100) AS INTEGER) AS cents
                FROM drawer_entries WHERE drawer='ledger' AND event_date>=? AND event_date<?
                  AND direction IN ('expense','income') AND amount>0
                ORDER BY event_date DESC, id DESC LIMIT 40
            """, (start, end))]
    rows = []
    for code in sorted(currencies, key=lambda x: (x != "CNY", x)):
        summary = currencies[code]
        categories = summary.pop("categories")
        ranked = sorted(categories.items(), key=lambda pair: (-pair[1], pair[0]))
        summary.update(currency=code, net=summary["income"] - summary["expense"],
                       prior_expense=prior[code]["expense"] if code in prior else None,
                       categories=[dict(name=k, cents=v) for k, v in ranked[:5]],
                       remaining=sum(v for _, v in ranked[5:]))
        rows.append(summary)
    return dict(period=period, currencies=rows, entries=entries, count=sum(b["count"] for b in rows))


def describe(result, *, en=False, compact=False):
    period = result["period"]
    title = ("Year" if len(period) == 4 else "Month") if en else ("年报" if len(period) == 4 else "月报")
    lines = [f"{period} · {title} · {result['count']} " + ("entries" if en else "笔")]
    if not result["count"]:
        return lines[0] + (" · No entries" if en else " · 暂无收支记录")
    for item in result["currencies"]:
        code = item["currency"]
        words = ("Spent", "Received", "Net") if en else ("支出", "收入", "结余")
        lines.append("   ".join(f"{word} {money(item[k], code)}" for word, k in
                                zip(words, ("expense", "income", "net"))))
        if compact:
            continue
        top = item["categories"][:3]
        if top:
            fallback = "Other" if en else "未分类"
            lines.append(" · ".join(f"{v['name'] or fallback} {money(v['cents'], code)}" for v in top))
        if item["prior_expense"] is not None:
            change = item["expense"] - item["prior_expense"]
            caption = ("Spending vs previous period" if en else
                       ("支出比上年" if len(period) == 4 else "支出比上月"))
            lines.append(f"{caption} {'+' if change > 0 else ''}{money(change, code)}")
    return "\n".join(lines)


def revise(engine, uid, *, cents=None, reference_date=None, expected=None, category=None, old_category=None):
    """Only an explicit receipt can be corrected or withdrawn. Keep the prior row locally."""
    if not isinstance(uid, str) or not re.fullmatch("[a-f0-9]{12}", uid):
        raise ValueError("Invalid receipt")
    if cents is not None and (type(cents) is not int or not 0 < cents < 10**12):
        raise ValueError("Invalid amount")
    from app.ledger_habits import feedback, category_name
    if category is not None and (cents is not None or not category_name(category) or old_category is None):
        raise ValueError("Invalid category")
    with engine._lock, engine._conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM drawer_entries WHERE drawer='ledger' AND uid=?", (uid,)).fetchone()
        if not row or row["direction"] not in ("income", "expense") or row["amount"] is None:
            raise LookupError("Receipt unavailable")
        if expected and (row["event_date"], round(row["amount"] * 100)) != expected:
            raise LookupError("Receipt changed")
        if old_category is not None and old_category != row["category"]:
            raise LookupError("Category changed")
        conn.execute("""CREATE TABLE IF NOT EXISTS ledger_revisions (
                     uid TEXT, changed_at REAL, prior TEXT, replacement_cents INTEGER)""")
        conn.execute("INSERT INTO ledger_revisions VALUES(?,?,?,?)",
                     (uid, time.time(), json.dumps(dict(row), ensure_ascii=False), cents))
        if category is not None:
            from app.memory_tree import tokenize_for_fts
            category = category_name(category)
            conn.execute("UPDATE drawer_entries SET category=? WHERE id=?", (category, row["id"]))
            tokens = tokenize_for_fts(f"ledger {row['event_date']} {row['content']} {category} {row['tags']}")
            conn.execute("UPDATE drawer_entries_fts SET tokens=? WHERE entry_id=?", (tokens, row["id"]))
            feedback(conn, row, category)
        elif cents is None:
            feedback(conn, row, None)
            conn.execute("DELETE FROM drawer_entries_fts WHERE entry_id=?", (row["id"],))
            conn.execute("DELETE FROM drawer_entries WHERE id=?", (row["id"],))
        else:
            conn.execute("UPDATE drawer_entries SET amount=? WHERE id=?", (cents / 100, row["id"]))
        engine._render_month_markdown("ledger", row["year_month"])
        engine._refresh_drawer_summary_and_pointer("ledger", reference_date=reference_date)
        return dict(row)


def cockpit(base, body):
    """For the unlocked local configuration session only. No static HTML export."""
    try:
        period = body.get("period")
        _, start, end = bounds(period)
        if not enabled(base):
            return 403, {"ok": False, "error": "disabled"}
        editing = "edit" in body
        if set(body) not in ({"period"}, {"period", "withdraw", "date", "cents"},
                             {"period", "edit", "date", "cents", "category", "previous"}):
            raise ValueError()
        if not ledger_path(base).is_file():
            if "withdraw" in body or editing:
                raise LookupError()
            return 200, dict(ok=True, period=period, currencies=[], entries=[], count=0)
        with book(base) as engine:
            if "withdraw" in body or editing:
                day, cents = body["date"], body["cents"]
                if not isinstance(day, str) or not start <= day < end or type(cents) is not int:
                    raise ValueError()
                if editing:
                    if not isinstance(body["category"], str) or not isinstance(body["previous"], str):
                        raise ValueError()
                    revise(engine, body["edit"], expected=(day, cents),
                           category=body["category"], old_category=body["previous"])
                else:
                    revise(engine, body["withdraw"], expected=(day, cents))
            return 200, dict(ok=True, **report(engine, period, details=True))
    except ValueError:
        return 400, {"ok": False, "error": "invalid"}
    except LookupError:
        return 409, {"ok": False, "error": "stale"}
    except (OSError, RuntimeError, sqlite3.Error):
        return 503, {"ok": False, "error": "unavailable"}


def due_periods(today):
    return ((today.replace(day=1) - timedelta(days=1)).isoformat()[:7], str(today.year - 1))


def notify_due(base, now):
    """Use the local scheduler. Queue only period references, never amounts or notes."""
    from core.bg_tasks import enqueue_bg_notification
    if (now.day == 1 and now.hour < 9) or not ledger_path(base).is_file():
        return
    if not enabled(base):
        return
    from core.i18n import get_lang
    ready = "Report ready" if get_lang(base) == "en" else "收支报告已就绪"
    with book(base) as engine, engine._conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS ledger_notices(period TEXT PRIMARY KEY)")
        for period in due_periods(now.date()):
            if len(period) == 4 and now.month != 1 and not conn.execute(
                    "SELECT 1 FROM ledger_notices WHERE period < ? LIMIT 1", (str(now.year),)).fetchone():
                continue
            if conn.execute("SELECT 1 FROM ledger_notices WHERE period=?", (period,)).fetchone():
                continue
            _, start, end = bounds(period)
            found = conn.execute("""SELECT 1 FROM drawer_entries WHERE drawer='ledger'
                                 AND event_date>=? AND event_date<? AND direction IN ('income','expense')
                                 AND amount>0 LIMIT 1""", (start, end)).fetchone()
            if not found:
                continue
            enqueue_bg_notification(f"{period} · {ready}", data_dir=base,
                                    notification_id="ledger-report-" + period)
            conn.execute("INSERT INTO ledger_notices VALUES(?)", (period,))


def notice_text(notification_id, base=None):
    """Resolve an up-to-date summary only once the local HUD is open."""
    from core.i18n import get_lang
    if not isinstance(notification_id, str) or not notification_id.startswith("ledger-report-"):
        return None
    period = notification_id.removeprefix("ledger-report-")
    try:
        bounds(period)
        if not ledger_path(base).is_file() or not enabled(base):
            return ""
        # Never wait for a database writer or run schema setup on the HUD thread.
        uri = _checked_db(base).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
            result = _aggregate(conn, period)
        if not result["count"]:
            return ""
        en = get_lang(base) == "en"
        return describe(result, en=en, compact=True) + (
            "\nSee Overview → Ledger for details." if en else "\n分类与明细见「总览 → 账本」。")
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None
