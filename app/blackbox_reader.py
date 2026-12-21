"""Read-only, bounded snapshots of local daily logs. No database or model access."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from core.paths import require_plain_path
from scripts.blackbox_trim import DATE_FILE_RE, ENTRY_HEADER, MAX_TOTAL_MB
from core.redaction import redact_secrets


@dataclass(frozen=True, slots=True)
class Event:
    day: str
    stamp: str
    title: str
    body: str

    def transcript(self) -> tuple[str, str, str] | None:
        """Identify the structured HUD/phone fields, leaving other records intact."""
        details, user_field, turn = ("\n" + self.body).partition("\n- **User**:")
        question, reply_field, reply = turn.partition("\n- **Full Reply**:")
        if user_field and reply_field:
            return question.strip(), reply.strip(), details.strip()
        return None

    def timing(self, english=False) -> str:
        """Show only measurements actually present in the transport record."""
        first = self.body.partition("\n")[0]
        if not first.startswith("- Intent:"):
            return ""
        summaries = []
        for raw in re.findall(r"\bagy\(([^()]{1,400})\)", first):
            metrics = dict(pair.split("=", 1) for pair in raw.split(",") if "=" in pair)
            fields = []
            if metrics.get("warm") in ("0", "1"):
                fields.append((("Cold start", "Warm session") if english else ("冷启动", "已热启动"))[int(metrics["warm"])])
            if match := re.fullmatch(r"([0-9]{1,9})ms", metrics.get("ttft", "")):
                secs = int(match[1]) / 1000
                fields.append(f"First text {secs:.2f}s" if english else f"首段文字 {secs:.2f} 秒")
            if re.fullmatch(r"[0-9]{1,5}", count := metrics.get("calls", "")):
                fields.append(f"{count} model steps" if english else f"模型处理 {count} 步")
            if fields:
                summaries.append("    ·    ".join(fields))
        return "\n".join(summaries)

    def label(self, include_day: bool) -> str:
        when = self.stamp[:5] or "—"
        if include_day:
            when = f"{self.day[5:]}  {when}"
        turn = self.transcript()
        preview = turn[0] if turn and turn[0] else (self.title or self.body)
        return f"{when}   {' '.join(preview[:100].split())}"

    def plain_text(self) -> str:
        return f"{self.day} {self.stamp}  {self.title}\n{self.body}"


@dataclass(frozen=True, slots=True)
class Snapshot:
    events: tuple[Event, ...] = ()
    size: int = 0
    skipped: int = 0

    @property
    def days(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(e.day for e in self.events))

    def search(self, day: str = "", query: str = "") -> list[Event]:
        needle = query.strip().casefold()
        return [e for e in self.events if (not day or e.day == day)
                and (not needle or needle in e.plain_text().casefold())]


def _events(day: str, raw: bytes):
    text = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\x00", "�")
    text = redact_secrets(text)
    end = len(text)
    for header in reversed(list(ENTRY_HEADER.finditer(text))):
        yield Event(day, header["stamp"], header["title"].strip(), text[header.end():end].strip())
        end = header.start()
    # Preserve a trim notice, an older partial event or a legacy free-form log.
    preamble = text[:end].strip()
    if preamble.startswith("# "):
        preamble = preamble.partition("\n")[2].strip()
    if preamble:
        yield Event(day, "", "", preamble)


def _read(path: Path, limit: int) -> bytes:
    path = require_plain_path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise ValueError("Not a single, bounded log file")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("File changed during open")
        raw = stream.read(info.st_size)
    return raw


def read_snapshot(directory: Path) -> Snapshot:
    """Read newest files first. Accept only real calendar days directly in this folder."""
    try:
        root = require_plain_path(directory)
        files = sorted((p for p in root.iterdir() if DATE_FILE_RE.fullmatch(p.name)), reverse=True)
    except FileNotFoundError:
        return Snapshot()
    except (OSError, ValueError):
        return Snapshot(skipped=1)
    events = []
    size = skipped = 0
    for path in files:
        try:
            day = date.fromisoformat(path.stem).isoformat()
            raw = _read(path, int(MAX_TOTAL_MB * 1024**2) - size)
        except (OSError, ValueError):
            skipped += 1
            continue
        size += len(raw)
        events.extend(_events(day, raw))
    return Snapshot(tuple(events), size, skipped)
