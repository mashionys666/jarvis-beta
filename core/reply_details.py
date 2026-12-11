"""Short-lived, instance-local originals for authorized reply follow-ups."""

from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path

from core.file_store import file_lock, read_json, write_json
from core.paths import ROOT_DIR, get_data_dir, require_plain_path

MAX_REPLIES = 20
TTL_SECONDS = 7 * 24 * 60 * 60
MAX_REPLY_BYTES = 64 * 1024
MAX_STORE_BYTES = 1024 * 1024
LOCK_WAIT_SECONDS = 0.05
CHANNELS = frozenset({"desktop", "mobile", "scheduled"})


def private_style_dir(data_dir: Path | None = None) -> Path:
    base = require_plain_path(Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False))
    root = ROOT_DIR.resolve()
    instance = root / "instance"
    if base == root:
        return require_plain_path(instance / "reply_style")
    if base.is_relative_to(root) and not base.is_relative_to(instance):
        # A custom data directory inside the checkout still needs ignored, per-instance storage.
        tag = reply_digest(base.relative_to(root).as_posix())[:24]
        return require_plain_path(instance / "reply_style" / tag)
    return require_plain_path(base / "reply_style")


def reply_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _paths(channel: str, data_dir: Path | None) -> tuple[Path, Path]:
    if channel not in CHANNELS:
        raise ValueError("Unsupported reply archive channel")
    directory = private_style_dir(data_dir)
    return (
        require_plain_path(directory / f"{channel}.json"),
        require_plain_path(directory / f"{channel}.lock"),
    )


def _load(path: Path, now: float) -> tuple[list, list]:
    if path.exists() and path.stat().st_size > MAX_STORE_BYTES:
        return [], []
    stored = read_json(path, [])
    valid = [
        item for item in stored
        if isinstance(item, dict)
        and isinstance(item.get("time"), (float, int))
        and math.isfinite(item["time"])
        and 0 <= now - item["time"] < TTL_SECONDS
        and all(isinstance(item.get(key), str) for key in ("scope", "reply", "digest"))
        and isinstance(item.get("turn"), int)
    ]
    return stored, valid[-MAX_REPLIES:]


def _fits(entries: list) -> bool:
    payload = json.dumps(entries, ensure_ascii=False, indent=2) + "\n"
    return len(payload.encode("utf-8")) <= MAX_STORE_BYTES


def remember_reply(
    channel: str, scope: str, turn: int, original: str, *,
    data_dir: Path | None = None, now: float | None = None,
) -> bool:
    """Save a complete original, or decline when it exceeds the storage bound."""
    if not scope or not original or len(original.encode("utf-8")) > MAX_REPLY_BYTES:
        return False
    now = time.time() if now is None else now
    try:
        path, lock = _paths(channel, data_dir)
        with file_lock(lock, timeout=LOCK_WAIT_SECONDS):
            _, entries = _load(path, now)
            entries = [entry for entry in entries if (entry["scope"], entry["turn"]) != (scope, turn)]
            entries.append({"scope": scope, "turn": turn, "time": now,
                            "digest": reply_digest(original), "reply": original})
            entries = entries[-MAX_REPLIES:]
            while entries and not _fits(entries):
                entries.pop(0)
            if not entries:
                return False
            write_json(path, entries)
            return True
    except (OSError, ValueError):
        return False


def previous_reply(
    channel: str, scope: str, turn: int, digest: str, *,
    data_dir: Path | None = None, now: float | None = None,
) -> str | None:
    """Only read the immediately preceding reply in the caller's own scope."""
    if not scope or not digest:
        return None
    now = time.time() if now is None else now
    try:
        path, lock = _paths(channel, data_dir)
        if not path.is_file():
            return None
        with file_lock(lock, timeout=LOCK_WAIT_SECONDS):
            stored, entries = _load(path, now)
            if entries != stored:
                write_json(path, entries)
            for item in reversed(entries):
                if (item["scope"], item["turn"], item["digest"]) == (scope, turn, digest):
                    return item["reply"]
    except (OSError, ValueError):
        pass
    return None
