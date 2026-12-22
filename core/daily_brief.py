"""One calendar window and formatter for both desktop and standby delivery."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
import re

from core import agenda

DAYS = 15
TITLE_LIMIT = 32


@dataclass(frozen=True, order=True)
class Task:
    due: date
    title: str


def _title_source(item):
    """Strip scheduling metadata and trailing notes before crossing any boundary."""
    text = re.split(r"<!--|\s+[—–]\s*|[。\n；]|[|｜]", agenda._META.sub("", item.body), 1)[0]
    text = re.sub(r"\[(?:cloud|tier\s*:[^\]]+|due\s*:[^\]]+|snooze\s*:[^\]]+|D[+-]\d+)\]", "", text, flags=re.I)
    text = re.sub(r"[*#\x60]", "", text).replace(item.due.isoformat(), "")
    return re.sub(r"\s+", " ", text).strip(" ：:，,-")


def _headline(text):
    """Keep complete headings, including when a legacy client already clipped a note."""
    depth = note = separator = 0
    for i, char in enumerate(text[:TITLE_LIMIT + 1]):
        if char in "（(":
            if not depth:
                note = i
            depth += 1
        elif char in "）)" and depth:
            depth -= 1
        elif not depth and not separator and char in "，,：:" and i:
            # Avoid splitting times and numbers.
            if not (text[i - 1].isdigit() and text[i + 1:i + 2].isdigit()):
                separator = i
    if not depth and len(text) <= TITLE_LIMIT and not text.endswith("…"):
        return text
    return text[:separator or note].rstrip() or "长待办（详情见本机）"


def short_title(item):
    return _headline(_title_source(item))


def _summaries(tasks):
    # Deduplicate matching sources before shortening. Distinct tasks can share a heading.
    counts = Counter(Task(t.due, _headline(t.title)) for t in set(tasks))
    result = []
    for task, count in counts.items():
        title = task.title
        if count > 1:
            title += f"（{count} 项）"
            if len(title) > TITLE_LIMIT:
                title = f"{count} 项同名待办（详情见本机）"
        result.append(Task(task.due, title))
    return sorted(result)


def select(items, today):
    end = today + timedelta(days=DAYS)
    return _summaries(Task(item.due, title) for item in items
                      if item.active and item.due and today <= item.due <= end
                      and (title := _title_source(item)))


def local(paths, today):
    return select((item for _, item in agenda.open_items(paths, today)), today)


def render(tasks, today):
    """Re-evaluate the window at delivery time. Never print stale or undated items."""
    end = today + timedelta(days=DAYS)
    tasks = _summaries(t for t in tasks if today <= t.due <= end)
    if not tasks:
        return "今天和未来 15 天没有到期的待办。"
    lines = []
    for label, rows, limit in (
        ("今天", [t.title for t in tasks if t.due == today], 3),
        ("未来 15 天", [f"{t.due.month}/{t.due.day} {t.title}" for t in tasks if t.due > today], 3),
    ):
        if rows:
            extra = f"（另有 {len(rows)-limit} 项）" if len(rows) > limit else ""
            lines.append(f"{label}{extra}")
            lines.extend("· " + title for title in rows[:limit])
    return "\n".join(lines)
