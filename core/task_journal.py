"""Local checkpoint for the latest interrupted desktop task."""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path

from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir, require_plain_path


def _checkpoint_path(data_dir: Path | None) -> Path:
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    return require_plain_path(base / "task_journal" / "latest.json")


def save_task_checkpoint(
    prompt: str,
    *,
    last_step: str = "",
    action_turn: str | None = None,
    attachments: Sequence[Path] = (),
    project_dirs: Sequence[str] = (),
    data_dir: Path | None = None,
) -> None:
    path = _checkpoint_path(data_dir)
    with file_lock(require_plain_path(path.with_suffix(".lock"))):
        write_json(path, {
            "prompt": prompt,
            **({"action_turn": action_turn} if action_turn else {}),
            "last_step": last_step,
            "attachments": [str(attachment.absolute()) for attachment in attachments],
            "project_dirs": list(project_dirs),
            "saved_at": time.time(),
        })


def load_task_checkpoint(*, data_dir: Path | None = None) -> dict | None:
    try:
        checkpoint = read_json(_checkpoint_path(data_dir), {})
    except (OSError, ValueError):
        return None
    prompt = checkpoint.get("prompt")
    return checkpoint if isinstance(prompt, str) and prompt.strip() else None


def clear_task_checkpoint(checkpoint: dict | None = None, *, data_dir: Path | None = None) -> None:
    """Clear a completed checkpoint if a newer task has not replaced it."""
    path = _checkpoint_path(data_dir)
    if not path.is_file():
        return
    with file_lock(require_plain_path(path.with_suffix(".lock"))):
        if checkpoint is None or read_json(path, {}) == checkpoint:
            path.unlink(missing_ok=True)
