"""Retain only explicitly owned Antigravity headless session caches."""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Collection
from contextlib import nullcontext
from pathlib import Path

from core import proc as jarvis_proc
from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir, require_plain_path

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_REGISTRY_LIMIT = 2000
_LOG = logging.getLogger(__name__)


def _brain_locations() -> tuple[Path, Path]:
    base = Path.home() / ".gemini"
    return base / "antigravity-cli" / "brain", base / "antigravity" / "brain"


def _default_brain_dir() -> Path:
    # New CLI installations separate their caches from IDE conversations.
    # Only choose one tree. Never scan both trees to fill a deletion quota.
    cli, legacy = _brain_locations()
    return cli if cli.is_dir() else legacy


def resolve_agy_brain_dir(override: Path | None = None) -> Path:
    if override is not None:
        return require_plain_path(override)
    if configured := os.environ.get("JARVIS_AGY_BRAIN_DIR"):
        return require_plain_path(Path(configured))
    return require_plain_path(_default_brain_dir())


def _test_mode() -> bool:
    return os.environ.get("JARVIS_TEST_MODE") == "1"


def _sweep_root(override: Path | None = None) -> Path | None:
    if not _test_mode():
        return resolve_agy_brain_dir(override)
    requested = override if override is not None else os.environ.get("JARVIS_AGY_BRAIN_DIR")
    if not requested:
        return None
    candidate = Path(os.path.abspath(requested))
    if any(candidate.is_relative_to(p.absolute()) for p in (_default_brain_dir(), *_brain_locations())):
        return None
    return require_plain_path(candidate)


def _registry_path(data_dir: Path | None) -> Path:
    base = data_dir if data_dir is not None else get_data_dir(auto_bootstrap=False)
    return require_plain_path(base / "logs" / "agy_owned_sessions.json")


def _registry_lock(path: Path, *, timeout: float = 5):
    return file_lock(require_plain_path(path.with_suffix(".lock")), timeout=timeout)


def _ids(values: Collection[str]) -> set[str]:
    return {value.lower() for value in values if isinstance(value, str) and UUID_RE.fullmatch(value)}


def _read_registry(path: Path) -> dict:
    records = read_json(path, {})
    return {key.lower(): record for key, record in records.items()
            if UUID_RE.fullmatch(key) and isinstance(record, dict)}


def _retired_at(record: dict) -> float | None:
    value = record.get("retired_at")
    return value if type(value) in (int, float) else None


def _make_registry_room(records: dict) -> None:
    brain = _sweep_root()
    if brain is None:
        return
    try:
        with os.scandir(brain) as entries:
            present = {entry.name.lower() for entry in entries}
    except FileNotFoundError:
        present = set()
    absent_retired = sorted(
        (key for key, entry in records.items() if key not in present and _retired_at(entry) is not None),
        key=lambda key: _retired_at(records[key]),
    )
    for key in absent_retired[:max(0, len(records) - _REGISTRY_LIMIT + 1)]:
        del records[key]


def register_jarvis_agy_session(
    conversation_id: str, *, active: bool = True, data_dir: Path | None = None,
) -> None:
    if not UUID_RE.fullmatch(conversation_id) or (_test_mode() and data_dir is None):
        return
    key = conversation_id.lower()
    try:
        path = _registry_path(data_dir)
        with _registry_lock(path, timeout=0.25):
            records = _read_registry(path)
            if key not in records and len(records) >= _REGISTRY_LIMIT:
                _make_registry_room(records)
                if len(records) >= _REGISTRY_LIMIT:
                    return  # Preserve ownership evidence for every extant session.
            now = time.time()
            records[key] = {
                "first_seen": records.get(key, {}).get("first_seen", now),
                "last_used": now,
                "retired_at": None if active else now,
            }
            write_json(path, records)
    except (OSError, ValueError, RuntimeError) as exc:
        _LOG.warning("Could not register Antigravity session ownership (%s)", type(exc).__name__)


def retire_jarvis_agy_session(conversation_id: str, *, data_dir: Path | None = None) -> None:
    if not UUID_RE.fullmatch(conversation_id) or (_test_mode() and data_dir is None):
        return
    key = conversation_id.lower()
    try:
        path = _registry_path(data_dir)
        if not path.exists():
            return
        with _registry_lock(path, timeout=0.25):
            records = _read_registry(path)
            if key in records:
                records[key]["retired_at"] = time.time()
                write_json(path, records)
    except (OSError, ValueError, RuntimeError) as exc:
        _LOG.warning("Could not retire Antigravity session ownership (%s)", type(exc).__name__)


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _plain_session_dir(folder: Path, brain: Path) -> os.stat_result | None:
    try:
        if not UUID_RE.fullmatch(folder.name) or folder.parent.resolve() != brain:
            return None
        info = folder.lstat()
        if stat.S_ISDIR(info.st_mode) and not _is_reparse(info):
            return info
    except (OSError, RuntimeError):
        pass
    return None


def _tree_size(folder: Path) -> int | None:
    """Inspect every child without following links. A failed inspection vetoes deletion."""
    size = 0
    pending = [folder]
    try:
        while pending:
            directory = pending.pop()
            if _is_reparse(directory.lstat()):
                return None
            with os.scandir(directory) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if _is_reparse(info):
                        return None
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode):
                        size += info.st_size
    except OSError:
        return None
    return size


def _choose_retired(
    brain: Path, records: dict, owned: set[str], active: set[str], summary: dict,
) -> list[tuple[float, Path, os.stat_result, int]]:
    candidates = []
    for folder in brain.iterdir():
        key = folder.name.lower()
        if key not in owned or (info := _plain_session_dir(folder, brain)) is None:
            continue
        summary["scanned_owned"] += 1
        record = records.get(key)
        if key in active or (record is not None and _retired_at(record) is None):
            summary["skipped_active"] += 1
            continue
        if any(folder.glob("*.metadata.json")):
            summary["skipped_ide_guard"] += 1
            continue
        if (size := _tree_size(folder)) is not None:
            last_used = (record or {}).get("last_used", info.st_mtime)
            if not isinstance(last_used, (float, int)):
                last_used = info.st_mtime
            candidates.append((last_used, folder, info, size))
    candidates.sort(key=lambda entry: (entry[0], entry[1].name))
    return candidates


def _delete_session(folder: Path, brain: Path, scanned: os.stat_result, summary: dict) -> int | None:
    current = _plain_session_dir(folder, brain)
    if current is None or not os.path.samestat(scanned, current):
        return None
    size = _tree_size(folder)
    current = _plain_session_dir(folder, brain)
    if size is None or current is None or not os.path.samestat(scanned, current):
        return None
    if any(folder.glob("*.metadata.json")):
        summary["skipped_ide_guard"] += 1
        return None
    try:
        shutil.rmtree(folder)
    except OSError:
        return None
    return size


def _clean_agy_conversation(conversation_id: str) -> None:
    exe = shutil.which("agy")
    if not exe and (local := os.environ.get("LOCALAPPDATA")):
        candidate = Path(local) / "agy" / "bin" / "agy.EXE"
        if candidate.is_file():
            exe = str(candidate)
    if not exe:
        return
    windows = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    jarvis_proc.run([exe, "conversations", "clean", "-y", conversation_id], capture_output=True,
                   text=True, encoding="utf-8", errors="replace", timeout=10, **windows)


def _cleanup_retired(folder, brain, info, size, summary, clean_cli_fn) -> int | None:
    if clean_cli_fn is not None:
        current = _plain_session_dir(folder, brain)
        if current is None or not os.path.samestat(info, current):
            return None
        if any(folder.glob("*.metadata.json")):
            summary["skipped_ide_guard"] += 1
            return None
        try:
            clean_cli_fn(folder.name)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if not folder.exists():
            summary["cli_cleaned_count"] += 1
            return size
    return _delete_session(folder, brain, info, summary)


def sweep_jarvis_agy_brain(
    *, brain_dir: Path | None = None, data_dir: Path | None = None,
    active_ids: Collection[str] = (), seeded_owned_ids: Collection[str] = (),
    keep_recent_retired: int = 3, max_retired_age_hours: float = 12.0,
    max_total_mb: float = 30.0, dry_run: bool = False,
    clean_cli_fn: Callable[[str], None] | None = None,
) -> dict:
    """Apply age, count and size caps to eligible retired folders under one registry lock."""
    if not (keep_recent_retired >= 0 and max_retired_age_hours >= 0 and max_total_mb >= 0):
        raise ValueError("Antigravity retention limits must be nonnegative")
    summary = dict(scanned_owned=0, deleted_count=0, freed_bytes=0, skipped_active=0, skipped_ide_guard=0,
                   cli_cleaned_count=0, dry_run=dry_run)
    if _test_mode() and brain_dir is None and not os.environ.get("JARVIS_AGY_BRAIN_DIR"):
        return summary
    active = _ids(active_ids) | _ids((os.environ.get("AGY_CONVERSATION_ID", ""),))
    pool = sys.modules.get("app.agy_warm_pool")
    if pool is not None:
        active.update(pool.live_agy_conversation_ids() | pool.get_parked_agy_session_ids())
    seeded = _ids(seeded_owned_ids)
    try:
        path = None if _test_mode() and data_dir is None else _registry_path(data_dir)
        if not seeded and (path is None or not path.is_file()):
            return summary
        brain = _sweep_root(brain_dir)
        if brain is None or not brain.is_dir():
            return summary

        clean = clean_cli_fn
        if clean is None and not _test_mode() and brain == _default_brain_dir().resolve():
            clean = _clean_agy_conversation

        # Atomic writes let previews read a complete snapshot without creating a lock file.
        with _registry_lock(path) if path is not None and not dry_run else nullcontext():
            records = _read_registry(path) if path is not None else {}
            candidates = _choose_retired(brain, records, records.keys() | seeded, active, summary)
            total = sum(entry[3] for entry in candidates)
            max_bytes = max_total_mb * 1024 * 1024
            now = time.time()
            cutoff = now - max_retired_age_hours * 3600
            overflow = max(0, len(candidates) - keep_recent_retired)
            removed: set[str] = set()
            for index, (used_at, folder, info, scanned_size) in enumerate(candidates):
                if index >= overflow and used_at >= cutoff and total <= max_bytes:
                    break
                freed = scanned_size if dry_run else _cleanup_retired(folder, brain, info, scanned_size, summary, clean)
                if freed is None:
                    continue
                total -= scanned_size
                summary["deleted_count"] += 1
                summary["freed_bytes"] += freed
                removed.add(folder.name.lower())

            if path is not None and not dry_run:
                registry_changed = bool(records.keys() & removed)
                for key in records.keys() & removed:
                    del records[key]
                # Keep ownership of surviving legacy folders after their ledger turns expire.
                for used_at, folder, _, _ in reversed(candidates):
                    key = folder.name.lower()
                    if len(records) >= _REGISTRY_LIMIT:
                        break
                    if key not in records and key not in removed:
                        records[key] = {"first_seen": now, "last_used": used_at, "retired_at": now}
                        registry_changed = True
                if registry_changed:
                    write_json(path, records)
    except (OSError, ValueError, RuntimeError) as exc:
        _LOG.warning("Could not complete Antigravity brain sweep (%s)", type(exc).__name__)
    return summary
