"""Minimal local activity records for dispatched tools."""

from __future__ import annotations

import json
import math
import os
import stat
from collections.abc import Collection, Iterator
from pathlib import Path

from core.file_store import file_lock
from core.paths import require_plain_path

ACCESS_TIERS = frozenset({"read", "write", "confirm"})


def record_tool_call(data_dir: Path, *, tool: str, tier: str, duration_ms: int, ok: bool) -> None:
    """Append activity metadata without affecting the tool's result on I/O failure."""
    record = {"tool": tool, "tier": tier, "duration_ms": duration_ms, "ok": ok}
    try:
        path = require_plain_path(data_dir / "tool_audit.jsonl")
        with file_lock(require_plain_path(path.with_suffix(".lock")), timeout=0.5):
            if path.exists() and not _is_plain_file(path.stat()):
                return
            with path.open("a", encoding="utf-8", newline="\n") as audit:
                audit.write(json.dumps(record, separators=(",", ":")) + "\n")
    except (OSError, RuntimeError, ValueError):
        pass


def _is_plain_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _latest_lines(path: Path) -> Iterator[bytes]:
    if not _is_plain_file(path.stat()):
        return
    with path.open("rb") as audit:
        remaining = audit.seek(0, os.SEEK_END)
        partial = b""
        while remaining:
            size = min(remaining, 8192)
            remaining -= size
            audit.seek(remaining)
            partial, *lines = (audit.read(size) + partial).split(b"\n")
            yield from reversed(lines)
        yield partial


def recent_tool_calls(data_dir: Path, tool_names: Collection[str]) -> list[dict]:
    """Return up to 50 valid entries in completion order from the instance audit."""
    recent = []
    try:
        path = require_plain_path(data_dir / "tool_audit.jsonl")
        for line in _latest_lines(path):
            try:
                record = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            tool, tier = record.get("tool"), record.get("tier")
            duration, ok = record.get("duration_ms"), record.get("ok")
            if (
                isinstance(tool, str) and tool in tool_names
                and isinstance(tier, str) and tier in ACCESS_TIERS
                and type(duration) in (int, float) and 0 <= duration <= 2**53 - 1 and math.isfinite(duration)
                and type(ok) is bool
            ):
                recent.append({"tool": tool, "tier": tier, "duration_ms": duration, "ok": ok})
                if len(recent) == 50:
                    break
    except (OSError, RuntimeError, ValueError):
        pass
    return recent[::-1]
