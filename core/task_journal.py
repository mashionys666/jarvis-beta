"""Local checkpoints for interrupted tasks, separated by channel and task ID."""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path

from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir, require_plain_path


def _checkpoint_path(data_dir: Path | None) -> Path:
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    return require_plain_path(base / "task_journal" / "latest.json")


def _channel(channel: str) -> str:
    if channel not in ("desktop", "mobile"):
        raise ValueError("invalid checkpoint channel")
    return channel


def _task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
        raise ValueError("invalid checkpoint task ID")
    return task_id


def _entry_path(data_dir: Path | None, channel: str, task_id: str) -> Path:
    return require_plain_path(_checkpoint_path(data_dir).parent / _channel(channel) / (_task_id(task_id) + ".json"))


def _read(path: Path) -> dict | None:
    try:
        value = read_json(path, {})
    except (OSError, ValueError):
        return None
    prompt = value.get("prompt") if isinstance(value, dict) else None
    return value if isinstance(prompt, str) and prompt.strip() else None


def _entries(data_dir: Path | None, channel: str) -> list[tuple[Path, dict]]:
    channel = _channel(channel)
    root = require_plain_path(_checkpoint_path(data_dir).parent / channel)
    entries = []
    if channel == "desktop":
        legacy = _checkpoint_path(data_dir)
        value = _read(legacy)
        if value is not None and "task_id" not in value and value.get("channel", "desktop") == "desktop":
            entries.append((legacy, value))
    if root.is_dir():
        for path in root.glob("*.json"):
            try:
                path = require_plain_path(path)
                value = _read(path)
            except (OSError, ValueError):
                continue
            if (value is not None and value.get("channel") == channel
                    and value.get("task_id") == path.stem and isinstance(value.get("revision"), str)
                    and value["revision"]):
                entries.append((path, value))

    def saved_at(entry: tuple[Path, dict]) -> float:
        value = entry[1].get("saved_at", 0)
        return value if isinstance(value, (int, float)) else 0
    return sorted(entries, key=saved_at, reverse=True)


def save_task_checkpoint(
    prompt: str,
    *,
    last_step: str = "",
    action_turn: str | None = None,
    outcome: str = "",
    attachments: Sequence[Path] = (),
    digests: Sequence[str] = (),
    project_dirs: Sequence[str] = (),
    task_id: str | None = None,
    channel: str = "desktop",
    owner: str = "",
    expected_revision: str | None = None,
    data_dir: Path | None = None,
) -> dict:
    channel = _channel(channel)
    task_id = _task_id(task_id) if task_id is not None else uuid.uuid4().hex
    path = _entry_path(data_dir, channel, task_id)
    with file_lock(require_plain_path(_checkpoint_path(data_dir).with_suffix(".lock"))):
        existing = _read(path)
        if existing and expected_revision is None:
            raise ValueError("revision required to replace a checkpoint")
        if expected_revision is not None and (existing is None or existing.get("revision") != expected_revision):
            raise ValueError("checkpoint revision mismatch")
        if existing and existing.get("owner", "") != owner:
            raise ValueError("checkpoint owner mismatch")
        record = {
            "prompt": prompt,
            **({"action_turn": action_turn} if action_turn else {}),
            **({"outcome": outcome} if action_turn and outcome else {}),
            "last_step": last_step,
            "attachments": [str(attachment.absolute()) for attachment in attachments],
            "digests": list(digests),
            "project_dirs": list(project_dirs),
            "saved_at": time.time(),
            "channel": channel,
            "owner": owner,
            "task_id": task_id,
            "revision": uuid.uuid4().hex,
        }
        write_json(path, record)
        return record


def claim_task_checkpoint(checkpoint: dict, action_turn: str, *, channel: str, data_dir=None,
                          prompt: str | None = None) -> dict:
    """Before dispatch, make a crash leave only a receipt lookup, never a replay."""
    path = (_entry_path(data_dir, channel, checkpoint["task_id"]) if "task_id" in checkpoint
            else _checkpoint_path(data_dir))
    with file_lock(require_plain_path(_checkpoint_path(data_dir).with_suffix(".lock"))):
        if (not action_turn or checkpoint.get("action_turn") or _read(path) != checkpoint
                or checkpoint.get("channel", "desktop") != _channel(channel)):
            raise ValueError("checkpoint no longer resumable")
        claimed = dict(checkpoint, revision=uuid.uuid4().hex, action_turn=action_turn,
                       prompt=prompt or checkpoint["prompt"])
        write_json(path, claimed)
        return claimed


def list_task_checkpoints(*, channel: str = "desktop", data_dir: Path | None = None) -> list[dict]:
    with file_lock(require_plain_path(_checkpoint_path(data_dir).with_suffix(".lock"))):
        return [value for _, value in _entries(data_dir, channel)]


def load_task_checkpoint(*, task_id: str | None = None, channel: str = "desktop", data_dir: Path | None = None) -> dict | None:
    with file_lock(require_plain_path(_checkpoint_path(data_dir).with_suffix(".lock"))):
        if task_id is not None:
            return _read(_entry_path(data_dir, channel, task_id))
        entries = _entries(data_dir, channel)
        return entries[0][1] if entries else None


def clear_task_checkpoint(checkpoint: dict | None = None, *, task_id: str | None = None,
                          channel: str = "desktop", expected_revision: str | None = None,
                          data_dir: Path | None = None) -> bool:
    """Clear only the selected revision; a newer checkpoint is never removed."""
    _channel(channel)
    if task_id is not None:
        _task_id(task_id)
    with file_lock(require_plain_path(_checkpoint_path(data_dir).with_suffix(".lock"))):
        if task_id is not None:
            path = _entry_path(data_dir, channel, task_id)
            current = _read(path)
        elif checkpoint is not None:
            matches = [(path, value) for path, value in _entries(data_dir, channel) if value == checkpoint]
            if not matches:
                return False
            path, current = matches[0]
        else:
            entries = _entries(data_dir, channel)
            if not entries:
                return False
            path, current = entries[0]
        if current is None or (checkpoint is not None and current != checkpoint):
            return False
        if expected_revision is not None and current.get("revision") != expected_revision:
            return False
        path.unlink(missing_ok=True)
        return True


def clear_channel_checkpoints(*, channel: str = "desktop", data_dir: Path | None = None,
                              owner: str | None = None) -> None:
    """Remove all readable checkpoints in one channel, including desktop legacy data."""
    with file_lock(require_plain_path(_checkpoint_path(data_dir).with_suffix(".lock"))):
        for path, value in _entries(data_dir, channel):
            if owner is None or value.get("owner", "") == owner:
                path.unlink(missing_ok=True)
