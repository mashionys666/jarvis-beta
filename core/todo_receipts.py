"""Correlate a local todo with a host nonce, independent of title and model call id."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from pathlib import Path
import re

from core.file_store import file_lock
from core.paths import require_plain_path

_MARK = re.compile(r" <!--jv-todo:([0-9a-f]{32})-->")


def safe(path: Path) -> Path:
    path = require_plain_path(path)
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("Unexpected local store")
    return path


def todo_lock(path: Path):
    lock = (path.parent.parent / "task_journal" / "local_todos.lock"
            if path.name == "todos.md" and path.parent.name == "dashboard"
            else path.with_suffix(".md.lock"))
    return file_lock(safe(lock))


def todo_body(text: str, due=None, tier=None) -> str:
    body = text.strip()
    if not body or len(body.splitlines()) != 1 or "<!--jv-" in body.casefold():
        raise ValueError("Expected one plain todo")
    if due:
        datetime.strptime(due, "%Y-%m-%d")
        body += " " + due
    if tier in ("hard", "soft"):
        body += f" [tier:{tier}]"
    return body


def marked(body: str, token: str) -> str:
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("Invalid action id")
    return body + f" <!--jv-todo:{token}-->"


_VIEW = re.compile(r" <!--jv-view:[0-9a-f]{64}:(?:cloud|context|both|private)-->")
_FLAGS = re.compile(r"(?: \[(?:ack|mute|snooze:\d{4}-\d{2}-\d{2})\])+$", re.I)


def visible(line: str) -> str:
    return _VIEW.sub("", _MARK.sub("", line))


def checksum(body: str) -> str:
    return sha256(body.encode("utf-8")).hexdigest()


def present(base: Path, token: str, expected: str) -> bool:
    """Exactly one matching row. Absence, corruption or a later edit is inconclusive."""
    marker = marked("", token)
    path = safe(base / "dashboard" / "todos.md")
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    if text.count(marker) != 1:
        return False
    for line in text.splitlines():
        line = _FLAGS.sub("", _VIEW.sub("", line))
        if line.endswith(marker):
            match = re.fullmatch(r"\d+\. \[ \] (.+)", line[:-len(marker)])
            return bool(match and checksum(match[1]) == expected)
    return False
