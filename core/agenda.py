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
_PAUSED = re.compile(r"\[(?:ack|mute|done|x|nodue)\]", re.I)
_SNOOZE = re.compile(r"\[snooze\s*:\s*(\d{4}-\d{2}-\d{2})\]", re.I)
_DUE = re.compile(r"\[due\s*:\s*(\d{4}-\d{2}-\d{2})\]", re.I)
_META = re.compile(r"\[(?:\d{4}-\d{2}-\d{2}\s*\|\s*)?ttl:[^\]]*\]", re.I)
_SHARE = re.compile(r" <!--jv-view:([a-f0-9]{64}):(context|cloud|both|private)-->$")


@dataclass(frozen=True)
class Entry:
    index: int
    body: str
    due: date | None
    key: str
    scope: str
    active: bool
    exclude_brief: bool = False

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
        if not body or not body.isprintable() or re.search(r"\[mail\s*:", body, re.I):
            continue
        explicit = _DUE.search(body)
        dates = _DATE.findall(_SNOOZE.sub("", _META.sub("", body)))
        try:
            due = date.fromisoformat(explicit[1]) if explicit else date.fromisoformat(dates[-1]) if dates else None
            snooze = _SNOOZE.search(body)
            active = not _PAUSED.search(body) and (not snooze or date.fromisoformat(snooze[1]) <= now)
            if not snooze and re.search(r"\[snooze\s*:", body, re.I):
                active = False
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
        exclude = "<!--jv-view:" in raw and scope not in {"cloud", "both"}
        records.append(Entry(idx, body, due, key, scope, active, exclude))
    return records


def read_file(path, now):
    path = safe(Path(path))
    if not path.is_file():
        return []
    return entries(path.read_text(encoding="utf-8"), now)


def read(base, now):
    return read_file(Path(base)/"dashboard"/"todos.md", now)


def sources(base):
    """Only one write target for new rows. Keep the editable board as a legacy input."""
    dashboard = Path(base) / "dashboard"
    return dashboard / "todos.md", dashboard / "TODAY.md"


def open_items(paths, now):
    for path in paths:
        for item in read_file(path, now):
            if item.active:
                yield path, item


def tool_view(paths, now):
    # The tool output may be sent back to a provider. Default-deny private titles.
    items, private = [], 0
    for path, item in open_items(paths, now):
        if path.name == "TODAY.md" or (item.scope in {"context", "both"} and shareable(item)):
            items.append(item.body)
        else:
            private += 1
    if private:
        items.append(f"另有 {private} 项仅本机可见。")
    return "\n".join(items) or "TODOS_EMPTY"


class AmbiguousTodo(ValueError):
    """An edit needs one current row, never a bulk substring replacement."""


def change(paths, keyword, mode, target=None):
    """Edit one task in place. Never touch mail rules, special dates or capsules."""
    if mode not in {"ack", "mute", "snooze", "defer"}:
        raise ValueError("Unsupported edit")
    if mode in {"snooze", "defer"}:
        target = date.fromisoformat(target).isoformat()
    needle = keyword.strip().casefold()
    if not needle:
        return []
    now = date.today()
    with todo_lock(paths[0]):
        matches = [(path, entry) for path in paths for entry in read_file(path, now)
                   if needle in entry.body.casefold()]
        if not matches:
            return []
        if len(matches) > 1:
            raise AmbiguousTodo
        path, item = matches[0]
        source = safe(path).read_text(encoding="utf-8")
        if item not in entries(source, now):
            raise AmbiguousTodo
        lines = source.splitlines()
        line = _SHARE.sub("", lines[item.index])
        if mode in {"ack", "mute"}:
            if f"[{mode}]" in line.casefold():
                return []
            line = f"{line.rstrip()} [{mode}]"
        else:
            line = re.sub(r"\s*\[(?:ack|mute)\]", "", _SNOOZE.sub("", line), flags=re.I).rstrip()
            if mode == "snooze":
                line += f" [snooze:{target}]"
            elif _DUE.search(line):
                line = _DUE.sub(f"[due:{target}]", line, count=1)
            elif item.due:
                masked = _META.sub(lambda m: " " * len(m[0]), line)
                pos = masked.rfind(item.due.isoformat())
                if pos < 0:
                    raise AmbiguousTodo
                line = line[:pos] + target + line[pos + 10:]
            else:
                line += f" [due:{target}]"
        # Preserve the local restriction, never carry a disclosure grant across edits.
        if _SHARE.search(lines[item.index]):
            marker = _ID.search(line)
            if not marker:
                raise AmbiguousTodo
            key = checksum(marker[1] + "\n" + _ROW.fullmatch(line)[1])
            line += f" <!--jv-view:{key}:private-->"
        lines[item.index] = line
        if safe(path).read_text(encoding="utf-8") != source:
            raise AmbiguousTodo
        atomic_write_text(path, "\n".join(lines) + "\n")
        return [visible(line)]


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
        else:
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
