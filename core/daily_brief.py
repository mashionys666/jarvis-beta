"""One calendar window and formatter for both desktop and standby delivery."""
from __future__ import annotations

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


def short_title(item):
    """Strip scheduling metadata and trailing notes before crossing any boundary."""
    text = re.split(r"<!--|\s+[—–]\s*|[。\n；]|[|｜]", agenda._META.sub("", item.body), 1)[0]
    text = re.sub(r"\[(?:cloud|tier\s*:[^\]]+|due\s*:[^\]]+|snooze\s*:[^\]]+|D[+-]\d+)\]", "", text, flags=re.I)
    text = re.sub(r"[*#\x60]", "", text).replace(item.due.isoformat(), "")
    text = re.sub(r"\s+", " ", text).strip(" ：:，,()（）-")
    return text if len(text) <= TITLE_LIMIT else text[:TITLE_LIMIT - 1].rstrip() + "…"


def select(items, today):
    end = today + timedelta(days=DAYS)
    tasks = set()
    for item in items:
        if item.active and item.due and today <= item.due <= end:
            title = short_title(item)
            if title:
                tasks.add(Task(item.due, title))
    return sorted(tasks)


def local(paths, today):
    return select((item for _, item in agenda.open_items(paths, today)), today)


def render(tasks, today):
    """Re-evaluate the window at delivery time. Never print stale or undated items."""
    end = today + timedelta(days=DAYS)
    tasks = sorted({t for t in tasks if today <= t.due <= end})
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
