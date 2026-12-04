"""Prepare directory drops and maintain the local attachment cache."""

from __future__ import annotations

import math
import os
import re
import stat
import time
from collections import deque
from collections.abc import Collection
from itertools import islice
from pathlib import Path

from app.doc_extract import ARCHIVE_EXTS, IMAGE_EXTS, READABLE_TEXT_EXTS, decode_readable_preview
from core.paths import ROOT_DIR, require_plain_path, resolve_project_workspace


VIDEO_EXTS = frozenset({".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"})
DROP_FILE_EXTS = ARCHIVE_EXTS | IMAGE_EXTS | READABLE_TEXT_EXTS | {".pdf", ".doc", ".ppt", ".xls"}

MAX_DIRECTORY_MANIFEST_BYTES = 1024 * 1024
_MAX_ENTRIES = 3000
_MAX_DEPTH = 12
_MAX_EXCERPT_BYTES = 64 * 1024
_MAX_EXCERPTS = 8
_SKIP_DIRS = {"node_modules", "venv", "__pycache__", "dist", "build", "target"}
_SKIP_FILES = {"agents.local.md", "context_ledger.db", "context_ledger.db-wal", "context_ledger.db-shm"}
_KEY_TEXT_NAMES = {"readme", "license", "changelog", "makefile", "dockerfile"}
_KEY_CONFIG_NAMES = {"pyproject.toml", "package.json", "requirements.txt", "go.mod", "cargo.toml", "pom.xml"}
_TRUNCATED = "\n[目录清单已截断]\n".encode("utf-8")


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _visible(info: os.stat_result) -> bool:
    return not _is_reparse(info) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN


def get_attachment_cache_dir(data_dir: Path) -> Path:
    """Locate the dedicated attachment cache for an instance."""
    data_dir = data_dir.absolute()
    base = ROOT_DIR / "app" if data_dir == ROOT_DIR else data_dir
    return base / ".attachments"


def prune_attachment_cache(
    attach_dir: Path,
    *,
    max_age_days: float = 7.0,
    max_total_mb: float = 50.0,
    max_files: int = 40,
    dry_run: bool = False,
    protected_paths: Collection[Path] = (),
) -> dict:
    """Prune staged files oldest first, reporting projected totals in a dry run."""
    if (
        not math.isfinite(max_age_days) or max_age_days < 0
        or not math.isfinite(max_total_mb) or max_total_mb < 0
        or not isinstance(max_files, int) or max_files < 0
    ):
        raise ValueError("attachment retention limits must be finite and nonnegative")

    report = {
        "dry_run": dry_run,
        "deleted_count": 0,
        "freed_bytes": 0,
        "remaining_files": 0,
        "remaining_bytes": 0,
        "skipped_unsafe": 0,
        "errors": 0,
    }
    try:
        directory = require_plain_path(attach_dir)
        directory_info = directory.lstat()
        if _is_reparse(directory_info) or not stat.S_ISDIR(directory_info.st_mode):
            report["skipped_unsafe"] += 1
            return report
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return report
    except ValueError:
        report["skipped_unsafe"] += 1
        return report
    except OSError:
        report["errors"] += 1
        return report

    files: list[tuple[Path, os.stat_result]] = []
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            report["errors"] += 1
            continue
        if _is_reparse(info):
            report["skipped_unsafe"] += 1
        elif stat.S_ISREG(info.st_mode):
            files.append((path, info))

    protected = {path.absolute() for path in protected_paths}
    cutoff = time.time() - max_age_days * 86_400
    max_bytes = max_total_mb * 1024 * 1024
    remaining_files = len(files)
    remaining_bytes = sum(info.st_size for _, info in files)
    files.sort(key=lambda item: (item[1].st_mtime_ns, item[0].name))

    for path, info in files:
        if info.st_mtime >= cutoff and remaining_files <= max_files and remaining_bytes <= max_bytes:
            break
        if path in protected:
            continue
        if not dry_run:
            try:
                checked_dir = require_plain_path(attach_dir)
                current_dir = directory.lstat()
                if (
                    checked_dir != directory or _is_reparse(current_dir)
                    or not os.path.samestat(directory_info, current_dir)
                ):
                    report["skipped_unsafe"] += 1
                    break
            except ValueError:
                report["skipped_unsafe"] += 1
                break
            except OSError:
                report["errors"] += 1
                break

            try:
                current = path.lstat()
                if (
                    _is_reparse(current) or not stat.S_ISREG(current.st_mode)
                    or not os.path.samestat(info, current)
                    or (info.st_size, info.st_mtime_ns) != (current.st_size, current.st_mtime_ns)
                ):
                    report["skipped_unsafe"] += 1
                    continue
                path.unlink()
            except FileNotFoundError:
                remaining_files -= 1
                remaining_bytes -= info.st_size
                continue
            except OSError:
                report["errors"] += 1
                continue

        report["deleted_count"] += 1
        report["freed_bytes"] += info.st_size
        remaining_files -= 1
        remaining_bytes -= info.st_size

    report["remaining_files"] = remaining_files
    report["remaining_bytes"] = remaining_bytes
    return report


def _directory_manifest(directory: Path) -> bytearray:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or not _visible(info) or directory.name.startswith("."):
        raise ValueError("directory drop must be a visible directory")

    manifest = bytearray()

    def append_line(text: str) -> bool:
        raw = (text + "\n").encode("utf-8", errors="replace")
        if len(manifest) + len(raw) > MAX_DIRECTORY_MANIFEST_BYTES - len(_TRUNCATED):
            return False
        manifest.extend(raw)
        return True

    append_line(f"目录：{directory.name or directory.anchor}\n\n文件树")
    pending = deque([(directory, 0)])
    candidates: list[tuple[bool, int, Path]] = []
    remaining = _MAX_ENTRIES
    truncated = False
    while pending and remaining:
        parent, depth = pending.popleft()
        try:
            if not _visible(parent.lstat()):
                continue
            with os.scandir(parent) as children:
                batch = list(islice(children, remaining + 1))
        except OSError:
            if parent == directory:
                raise
            continue
        if len(batch) > remaining:
            truncated = True
            batch.pop()
        remaining -= len(batch)
        for entry in sorted(batch, key=lambda entry: (entry.name.casefold(), entry.name)):
            name = entry.name.casefold()
            if name.startswith(".") or name in _SKIP_FILES or not entry.name.isprintable():
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not _visible(info):
                continue
            path = Path(entry.path)
            relative = path.relative_to(directory).as_posix()
            if stat.S_ISDIR(info.st_mode):
                if name in _SKIP_DIRS:
                    continue
                if not append_line(f"- {relative}/"):
                    truncated = True
                    remaining = 0
                    break
                if depth < _MAX_DEPTH:
                    pending.append((path, depth + 1))
                else:
                    truncated = True
            elif stat.S_ISREG(info.st_mode):
                if not append_line(f"- {relative}"):
                    truncated = True
                    remaining = 0
                    break
                key_file = name.split(".", 1)[0] in _KEY_TEXT_NAMES or name in _KEY_CONFIG_NAMES
                if 0 < info.st_size <= _MAX_EXCERPT_BYTES and (key_file or path.suffix.lower() in READABLE_TEXT_EXTS):
                    candidates.append((not key_file, depth, path))

    previews = 0
    for _, _, path in sorted(candidates):
        if previews >= _MAX_EXCERPTS:
            break
        try:
            info = path.lstat()
            if not _visible(info) or not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_EXCERPT_BYTES:
                continue
            with path.open("rb") as stream:
                raw = stream.read(_MAX_EXCERPT_BYTES + 1)
        except OSError:
            continue
        preview = decode_readable_preview(raw) if len(raw) <= _MAX_EXCERPT_BYTES else None
        if preview:
            excerpt = f"\n--- {path.relative_to(directory).as_posix()} ---\n{preview[:1200]}"
            if not append_line(excerpt):
                truncated = True
                break
            previews += 1

    if truncated or pending:
        manifest.extend(_TRUNCATED)
    return manifest


def build_directory_attachment(directory: Path, output_dir: Path) -> Path:
    """Stage the directory's relative tree and small text excerpts for attachment."""
    manifest = _directory_manifest(directory)
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", directory.name)[:80].rstrip(" .") or "folder"
    attempt = 1
    while True:
        suffix = "" if attempt == 1 else f"_{attempt}"
        path = output_dir / f"{stem}{suffix}_目录清单.txt"
        try:
            with path.open("xb") as stream:
                stream.write(manifest)
        except FileExistsError:
            attempt += 1
            continue
        return path


def stage_directory_drop(directory: Path, output_dir: Path) -> tuple[Path, Path]:
    """Keep the live project path separate from its cached static manifest."""
    original = resolve_project_workspace(directory)
    if original is None:
        raise ValueError("directory drop requires a safe local project workspace")
    return build_directory_attachment(original, output_dir), original
