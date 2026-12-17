"""Local projections. Private defaults must hold even with a malformed capsule header."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path

from core.i18n import get_lang
from core.identity import canonical_json
from core.paths import require_plain_path
from core.personal_vault import checked

BRIEF = "memory/cloud_brief.md"
TODAY = "dashboard/TODAY.md"
DATES = "memory/special_dates.json"
REMINDERS = "memory/reminders.json"
CAPSULE = re.compile(r"memory/vault/(?!index\.md|(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\.md)[a-z0-9_-]{1,48}\.md")
MAX_FILE_BYTES = 128 * 1024
MAX_BUNDLE_BYTES = 384 * 1024
_SCHEDULE = re.compile(r"^(?:-|\*|\d+\.) \[ \] .{1,512}$")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def capsule_header(text):
    lines = text.splitlines()
    if not lines:
        return "none", []
    if lines[0] == "---":
        try:
            header = lines[1:lines.index("---", 1, 42)]
        except ValueError:
            return "none", []
    else:
        header = []
        for line in lines[:40]:
            if not line.startswith(("cloud:", "cloud-summary:")):
                break
            header.append(line)
    flags = [s for s in header if s.strip().casefold().startswith("cloud:")]
    if len(flags) != 1 or flags[0] not in {"cloud: brief", "cloud: full"}:
        return "none", []
    summaries = [s[15:].strip() for s in header if s.startswith("cloud-summary: ")]
    return flags[0][7:], [s for s in summaries if 0 < len(s) <= 240 and s.isprintable()]


def _json(value):
    return canonical_json(value).decode("utf-8")


def _dates(text):
    rows = []
    for item in json.loads(text)["items"]:
        if item.get("enabled", True) is not True:
            continue
        name, month, day = item["title"], item["month"], item["day"]
        calendar = item.get("calendar", "solar")
        lead = item.get("lead_days", [0])
        if (not isinstance(name, str) or not name.isprintable() or not 1 <= len(name) <= 200
                or calendar not in ("solar", "lunar") or type(month) is not int or type(day) is not int
                or not 1 <= month <= 12 or not 1 <= day <= 31 or not isinstance(lead, list)
                or not all(type(n) is int and 0 <= n <= 365 for n in lead)):
            raise ValueError("Invalid cloud date")
        rows.append(dict(title=name, calendar=calendar, month=month, day=day,
                         leap_month=item.get("leap_month") is True, lead_days=lead))
    return _json({"items": rows})


def _reminders(text):
    rows = []
    for it in json.loads(text):
        if it.get("status", "pending") != "pending":
            continue
        row = {key: it.get(key, "") for key in ("id", "text", "fire_at", "repeat")}
        if not all(isinstance(v, str) for v in row.values()) or not row["text"]:
            raise ValueError("Invalid reminder")
        if datetime.fromisoformat(row["fire_at"]).tzinfo is not None:
            raise ValueError("Expected local reminder time")
        rows.append(row)
    return _json(rows)


def _today(text):
    lines = []
    for line in text.splitlines():
        if _SCHEDULE.fullmatch(line) and "[cloud]" in line and "[mail:" not in line.casefold():
            match = _DATE.search(line)
            if match:
                date.fromisoformat(match[0])
                lines.append(line)
    return "\n".join(lines)


_PROJECT = {DATES: _dates, REMINDERS: _reminders, TODAY: _today}


def _read(path):
    path = checked(path)
    if not path.is_file():
        return ""
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("Input too large")
    return path.read_text(encoding="utf-8")


def _capsule_projection(path):
    # Do not load the bodies of unmarked or summary-only capsules.
    path = checked(path)
    if not path.is_file():
        return "none", [], ""
    with path.open("rb") as stream:
        header = []
        for _ in range(42):
            line = stream.readline(1025)
            if not line or len(line) > 1024:
                break
            if header and header[0].strip() != b"---" and not line.startswith((b"cloud:", b"cloud-summary:")):
                break
            header.append(line)
            if len(header) > 1 and line.strip() == b"---":
                break
            if len(header) == 1 and not line.startswith((b"---", b"cloud:")):
                return "none", [], ""
    mode, summary = capsule_header(b"".join(header).decode("utf-8", errors="replace"))
    return mode, summary, _read(path) if mode == "full" else ""


def project(base: Path, *, include_schedules=False):
    base = require_plain_path(base)
    files = {}
    for rel, transform in _PROJECT.items():
        # Only offline import can project legacy, blanket schedule permissions.
        # Online handoff selects authorized occurrences under the reminder lock.
        if not include_schedules and rel in (DATES, REMINDERS):
            continue
        text = _read(base / rel)
        if text and (result := transform(text)):
            files[rel] = result
    from core.agenda import cloud_rows
    local = cloud_rows(base)
    if local:
        lines = files.get(TODAY, "").splitlines() + local
        files[TODAY] = "\n".join(dict.fromkeys(lines))
    brief = ["language: " + get_lang(base)]
    vault = require_plain_path(base / "memory" / "vault")
    for path in sorted(vault.glob("*.md")):
        rel = "memory/vault/" + path.name
        if not CAPSULE.fullmatch(rel):
            continue
        mode, summary, content = _capsule_projection(path)
        if mode == "full":
            files[rel] = content
        elif mode == "brief":
            brief.extend(summary)
    files[BRIEF] = "\n".join(brief[:40]) + "\n"
    validate(files)
    return files


def validate(files):
    if not isinstance(files, dict) or len(files) > 512:
        raise ValueError("Invalid snapshot")
    total = 0
    for rel, text in files.items():
        if not isinstance(text, str) or not isinstance(rel, str):
            raise ValueError("Invalid file")
        size = len(text.encode("utf-8"))
        total += size
        if size > MAX_FILE_BYTES or total > MAX_BUNDLE_BYTES:
            raise ValueError("Snapshot too large")
        if rel == BRIEF:
            lines = text.splitlines()
            if not 1 <= len(lines) <= 40 or any(len(s) > 240 or not s.isprintable() for s in lines):
                raise ValueError("Invalid summary")
        elif rel in _PROJECT:
            try:
                if _PROJECT[rel](text) != text:
                    raise ValueError("Unprojected private data")
            except (KeyError, AttributeError, TypeError, OverflowError) as exc:
                raise ValueError("Invalid projection") from exc
        elif not CAPSULE.fullmatch(rel) or capsule_header(text)[0] != "full":
            raise ValueError("Disallowed state")
