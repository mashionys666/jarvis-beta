"""Read-through views of existing local to-dos. No second list, no delivery or model calls."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4
import re

from core.file_store import atomic_write_text
from core.todo_receipts import checksum, safe, todo_lock, visible

_ROW = re.compile(r"^\s*(?:\d+\.|[-*])\s+\[ \]\s+(.+)$")
_ID = re.compile(r" <!--jv-todo:([0-9a-f]{32})-->")
_DATE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
_PAUSED = re.compile(r"\[(?:ack|mute|done|x)\]", re.I)
_SHARE = re.compile(r" <!--jv-view:([a-f0-9]{64}):(context|cloud|both)-->$")


@dataclass(frozen=True)
class Entry:
    index: int
    body: str
    due: date | None
    key: str
    scope: str
    active: bool

    @property
    def code(self):
        return checksum(self.key+self.scope)[:12] if self.key else ""


def entries(source: str, now: date):
    from collections import Counter
    counts = Counter(_ID.findall(source))
    records = []
    for idx, line in enumerate(source.splitlines()):
        row = _ROW.fullmatch(line)
        if not row:
            continue
        raw = row[1]
        marker = _ID.search(raw)
        grant = _SHARE.search(raw)
        body = visible(raw).strip()
        if not body or not body.isprintable():
            continue
        dates = _DATE.findall(re.sub(r"\[ttl:[^\]]*\]", "", body, flags=re.I))
        try:
            due = date.fromisoformat(dates[-1]) if dates else None
            snooze = re.search(r"\[snooze:(\d{4}-\d{2}-\d{2})\]", body, re.I)
            active = not _PAUSED.search(body) and (not snooze or date.fromisoformat(snooze[1]) <= now)
        except ValueError:
            continue
        key = ""
        scope = "private"
        if marker and raw.count("<!--jv-todo:") == 1 and counts[marker[1]] == 1:
            key = checksum(marker[1] + "\n" + _SHARE.sub("", raw))
            if grant and grant[1] == key and grant.start() >= marker.end():
                scope = grant[2]
        elif "<!--jv-" not in raw.casefold():
            # Old unmarked rows get an ID only on first explicit edit.
            key = checksum("legacy\n" + line)
        records.append(Entry(idx, body, due, key, scope, active))
    return records


def read(base, now):
    path = safe(Path(base)/"dashboard"/"todos.md")
    if not path.is_file():
        return []
    return entries(path.read_text(encoding="utf-8"), now)


def update(base, code, mode):
    """Only from a literal desktop command. The code identifies the displayed exact version."""
    if mode not in {"done", "context", "cloud", "both", "private"} or not re.fullmatch("[a-f0-9]{12}", code):
        raise ValueError("Invalid operation")
    path = safe(Path(base)/"dashboard"/"todos.md")
    with todo_lock(path):
        source = safe(path).read_text(encoding="utf-8")
        matches = [e for e in entries(source, date.today()) if e.key and e.code == code]
        if len(matches) != 1:
            raise ValueError("Stale or ambiguous entry")
        item = matches[0]
        if mode in {"cloud","both"} and (not cloud_eligible(item)):
            raise ValueError("Only a dated, active item may be shared")
        if mode == "context" and (not shareable(item) or not item.active):
            raise ValueError("Unshareable item")
        lines = source.splitlines()
        line = _SHARE.sub("", lines[item.index])
        if mode == "done":
            line = line.replace("[ ]","[x]",1)
        elif mode != "private":
            key = item.key
            if not _ID.search(line):
                nonce = uuid4().hex
                line += f" <!--jv-todo:{nonce}-->"
                key = checksum(nonce + "\n" + _ROW.fullmatch(line)[1])
            line += f" <!--jv-view:{key}:{mode}-->"
        lines[item.index] = line
        atomic_write_text(path, "\n".join(lines)+"\n")


def shareable(item):
    return bool(item.key and len(item.body) <= 280 and not re.search(
        r"<!--|\[mail:|\[cloud\]|\[snooze:|\[ttl:|\[context\]", item.body, re.I))


def recent(base, now):
    rows = [e for e in read(base, now) if e.active and (not e.due or e.due <= now+timedelta(days=30))]
    return sorted(rows, key=lambda e: (e.due != now, e.due is None, e.due or now, -e.index))


def cold_summary(base):
    """Project an aggregate by default. Never silently send local titles to a provider."""
    try:
        rows = recent(base, date.today())
    except (ValueError, OSError, RuntimeError):
        return ""
    if not rows:
        return ""
    allowed = [e for e in rows if e.scope in {"context", "both"} and shareable(e)][:8]
    import json
    return json.dumps({"local_open_todos": len(rows), "approved_items": [e.body for e in allowed],
                       "not_listed": len(rows)-len(allowed)}, ensure_ascii=False)


def cloud_eligible(item):
    dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", item.body)
    return item.active and shareable(item) and item.due and dates == [item.due.isoformat()]


def cloud_rows(base):
    return [f"- [ ] {e.body} [cloud]" for e in read(base, date.today())
            if e.scope in {"cloud", "both"} and cloud_eligible(e)]
