"""Prepare directory drops and maintain the local attachment cache."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
import math
import os
import re
import stat
import time
from collections import deque
from collections.abc import Collection, Sequence
from contextlib import suppress
from itertools import islice
from pathlib import Path

from app.doc_extract import ARCHIVE_EXTS, AUDIO_EXTS, IMAGE_EXTS, READABLE_TEXT_EXTS, decode_readable_preview
from core.paths import ROOT_DIR, require_plain_path, resolve_project_workspace


VIDEO_EXTS = frozenset({".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"})
DROP_FILE_EXTS = ARCHIVE_EXTS | AUDIO_EXTS | IMAGE_EXTS | READABLE_TEXT_EXTS | {".pdf", ".doc", ".ppt", ".xls"}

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


@dataclass(frozen=True)
class MediaSelection:
    files: tuple[Path, ...]
    rejected: bool
    video: bool


def select_files(paths: Sequence[Path]) -> MediaSelection:
    """Apply the same local input policy to picker, clipboard and file drop."""
    files = []
    rejected = video = False
    for path in dict.fromkeys(paths):
        ext = path.suffix.lower()
        if ext in VIDEO_EXTS:
            video = True
            continue
        try:
            if ext not in DROP_FILE_EXTS and path.name.casefold() not in _KEY_TEXT_NAMES:
                raise ValueError("Unsupported file type")
            _plain_attachment(path)
            files.append(path)
        except (OSError, ValueError):
            rejected = True
    return MediaSelection(tuple(files), rejected, video)


def _plain_attachment(path: Path) -> tuple[Path, os.stat_result]:
    src = require_plain_path(path)
    info = src.lstat()
    name = src.name.rstrip(" .").lower()
    if name == ".env" or name.startswith((".env.", ".env-")):
        raise ValueError("Refusing to stage sensitive env file")
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError("Unavailable attachment")
    return src, info


def get_attachment_cache_dir(data_dir: Path) -> Path:
    """Locate the dedicated attachment cache for an instance."""
    data_dir = data_dir.absolute()
    base = ROOT_DIR / "app" if data_dir == ROOT_DIR else data_dir
    return base / ".attachments"


SCOPES_SUBDIR = "scopes"
_COPY_CHUNK_BYTES = 65536


def resolve_attach_root(data_dir: Path | None = None) -> Path:
    """Resolve the active attachment cache root, honoring patched config.ATTACH_DIR and JARVIS_DATA_DIR."""
    from app import config as _cfg
    from core.paths import get_data_dir

    if data_dir is not None:
        return get_attachment_cache_dir(data_dir)
    if _cfg.ATTACH_DIR != _cfg._INIT_ATTACH_DIR:
        return _cfg.ATTACH_DIR
    return get_attachment_cache_dir(get_data_dir(auto_bootstrap=False))


def _safe_scope_dirname(scope_key: str) -> str:
    raw = (scope_key or "default").strip() or "default"
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_-")[:32] or "scope"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{slug}_{digest}"


def _ensure_plain_dir(path: Path, *, create: bool) -> Path:
    resolved = require_plain_path(path)
    try:
        info = resolved.lstat()
    except FileNotFoundError:
        if not create:
            return resolved
        resolved.mkdir(parents=True, exist_ok=True)
        resolved = require_plain_path(path)
        info = resolved.lstat()
    if _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Unsafe attachment directory: {resolved}")
    return resolved


def get_scoped_attachment_dir(attach_root: Path, scope_key: str, *, create: bool = False) -> Path:
    """Return an isolated per-(channel, owner, topic) subdirectory under ``<attach_root>/scopes``."""
    root = _ensure_plain_dir(attach_root, create=create)
    scopes_root = _ensure_plain_dir(root / SCOPES_SUBDIR, create=create)
    scope_dir = scopes_root / _safe_scope_dirname(scope_key)
    if scope_dir.parent != scopes_root:
        raise ValueError("Scoped attachment directory escapes scopes root")
    return _ensure_plain_dir(scope_dir, create=create)


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_COPY_CHUNK_BYTES):
            hasher.update(chunk)
    return hasher.hexdigest()


def sha256_regular_file(path: Path) -> str:
    """Verify ``path`` is a plain regular file (no symlinks/reparse points) and return its SHA-256 hex digest."""
    plain = require_plain_path(Path(path))
    info = plain.lstat()
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Attachment must be a plain regular file: {path}")
    hasher = hashlib.sha256()
    with plain.open("rb") as stream:
        finfo = os.fstat(stream.fileno())
        if not stat.S_ISREG(finfo.st_mode) or (
            info.st_ino and finfo.st_ino and not os.path.samestat(info, finfo)
        ):
            raise ValueError(f"Attachment must be a plain regular file: {path}")
        while chunk := stream.read(_COPY_CHUNK_BYTES):
            hasher.update(chunk)
    return hasher.hexdigest()


def stage_attachments_for_scope(
    attach_root: Path,
    scope_key: str,
    attachments: Sequence[Path],
) -> tuple[Path, list[Path]]:
    """Copy plain regular attachments into the isolated scope directory without exposing source parents."""
    scope_dir = get_scoped_attachment_dir(attach_root, scope_key, create=True)
    staged: list[Path] = []
    for raw in attachments:
        src, info = _plain_attachment(Path(raw))
        low_name = src.name.rstrip(" .").lower()
        if os.path.normcase(str(src.parent)) == os.path.normcase(str(scope_dir)):
            staged.append(src)
            continue
        sanitized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", src.name).strip(" .").lstrip(".")
        stem, ext = os.path.splitext(sanitized)
        stem = (stem or "file")[:80].rstrip(" .") or "file"
        ext = ext[:16]
        if stem.lower() == "env" and low_name.startswith(".env"):
            raise ValueError(f"Refusing to stage sensitive env file: {src.name}")
        tmp = scope_dir / f".{os.getpid()}.{time.time_ns()}.{os.urandom(4).hex()}.tmp"
        hasher = hashlib.sha256()
        copied_size = 0
        try:
            with src.open("rb") as src_fh:
                finfo = os.fstat(src_fh.fileno())
                if not stat.S_ISREG(finfo.st_mode) or (
                    info.st_ino and finfo.st_ino and not os.path.samestat(info, finfo)
                ):
                    raise ValueError(f"Attachment must be a plain regular file: {raw}")
                with tmp.open("xb") as dst_fh:
                    while chunk := src_fh.read(_COPY_CHUNK_BYTES):
                        hasher.update(chunk)
                        dst_fh.write(chunk)
                        copied_size += len(chunk)
            full_digest = hasher.hexdigest()
            dest = scope_dir / f"{full_digest[:12]}_{stem}{ext}"
            reuse_dest = False
            try:
                dinfo = dest.lstat()
            except FileNotFoundError:
                dinfo = None
            if dinfo is not None:
                if _is_reparse(dinfo) or not stat.S_ISREG(dinfo.st_mode):
                    raise ValueError(f"Unsafe staged destination: {dest}")
                if dinfo.st_size == copied_size and _sha256_file(dest) == full_digest:
                    reuse_dest = True
            if not reuse_dest:
                os.replace(tmp, dest)
        finally:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
        staged.append(dest)
    return scope_dir, staged


def cleanup_scoped_attachment_dir(
    attach_root: Path,
    scope_dir: Path,
    *,
    protected_paths: Collection[Path] = (),
) -> int:
    """Remove unprotected staged files in ``scope_dir`` and delete the dir if empty; never follow symlinks."""
    if ".." in Path(scope_dir).parts:
        return 0
    try:
        root = require_plain_path(attach_root)
        scopes_root = root / SCOPES_SUBDIR
        sroot_info = scopes_root.lstat()
        if _is_reparse(sroot_info) or not stat.S_ISDIR(sroot_info.st_mode):
            return 0
        target = Path(scope_dir).expanduser().absolute()
        if os.path.normcase(str(target.parent)) != os.path.normcase(str(scopes_root.absolute())):
            return 0
        tinfo = target.lstat()
        if _is_reparse(tinfo) or not stat.S_ISDIR(tinfo.st_mode):
            return 0
    except (FileNotFoundError, OSError, ValueError):
        return 0

    protected = {os.path.normcase(str(Path(p).expanduser().absolute())) for p in protected_paths}
    removed = 0
    try:
        entries = list(target.iterdir())
    except OSError:
        return 0
    for child in entries:
        try:
            cinfo = child.lstat()
            if _is_reparse(cinfo) or not stat.S_ISREG(cinfo.st_mode):
                continue
            if os.path.normcase(str(child.absolute())) in protected:
                continue
            child.unlink()
            removed += 1
        except (FileNotFoundError, OSError):
            continue
    try:
        if not any(target.iterdir()):
            target.rmdir()
    except OSError:
        pass
    return removed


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
    scope_dirs: list[tuple[Path, os.stat_result]] = []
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
        elif stat.S_ISDIR(info.st_mode) and path.name == SCOPES_SUBDIR:
            try:
                scope_entries = list(path.iterdir())
            except OSError:
                report["errors"] += 1
                continue
            for sentry in scope_entries:
                try:
                    sinfo = sentry.lstat()
                except FileNotFoundError:
                    continue
                except OSError:
                    report["errors"] += 1
                    continue
                if _is_reparse(sinfo):
                    report["skipped_unsafe"] += 1
                elif stat.S_ISREG(sinfo.st_mode):
                    files.append((sentry, sinfo))
                elif stat.S_ISDIR(sinfo.st_mode):
                    scope_dirs.append((sentry, sinfo))
                    try:
                        children = list(sentry.iterdir())
                    except OSError:
                        report["errors"] += 1
                        continue
                    for child in children:
                        try:
                            cinfo = child.lstat()
                        except FileNotFoundError:
                            continue
                        except OSError:
                            report["errors"] += 1
                            continue
                        if _is_reparse(cinfo):
                            report["skipped_unsafe"] += 1
                        elif stat.S_ISREG(cinfo.st_mode):
                            files.append((child, cinfo))
                        elif stat.S_ISDIR(cinfo.st_mode):
                            report["skipped_unsafe"] += 1

    protected = {os.path.normcase(str(path.absolute())) for path in protected_paths}
    cutoff = time.time() - max_age_days * 86_400
    max_bytes = max_total_mb * 1024 * 1024
    remaining_files = len(files)
    remaining_bytes = sum(info.st_size for _, info in files)
    files.sort(key=lambda item: (item[1].st_mtime_ns, str(item[0])))
    touched_scope_dirs: set[Path] = set()

    for path, info in files:
        if info.st_mtime >= cutoff and remaining_files <= max_files and remaining_bytes <= max_bytes:
            break
        if os.path.normcase(str(path.absolute())) in protected:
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
                if path.parent != directory:
                    require_plain_path(path.parent)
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
                if path.parent != directory:
                    touched_scope_dirs.add(path.parent)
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

    if not dry_run and scope_dirs:
        for sdir, sinfo in scope_dirs:
            try:
                if os.path.normcase(str(sdir.absolute())) in protected:
                    continue
                cur_sinfo = sdir.lstat()
                if _is_reparse(cur_sinfo) or not stat.S_ISDIR(cur_sinfo.st_mode):
                    continue
                if (sdir in touched_scope_dirs or sinfo.st_mtime < cutoff) and not any(sdir.iterdir()):
                    sdir.rmdir()
            except (FileNotFoundError, OSError):
                continue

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
