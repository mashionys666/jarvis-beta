"""Prepare directory drops as bounded text attachments."""

from __future__ import annotations

import os
import re
import stat
from collections import deque
from itertools import islice
from pathlib import Path

from app.doc_extract import ARCHIVE_EXTS, IMAGE_EXTS, READABLE_TEXT_EXTS, decode_readable_preview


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


def _visible(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    return not stat.S_ISLNK(info.st_mode) and not attributes & (
        stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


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
