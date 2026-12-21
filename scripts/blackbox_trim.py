#!/usr/bin/env python3
r"""
Jarvis OS — 黑匣子日志写入与控容滚动清理器

规则：
- 存储路径：<JARVIS_ROOT>\logs\blackbox\YYYY-MM-DD.md
- 保留天数：默认含今天在内的 14 天
- 单日上限：默认 400 行，优先按事件完整保留
- 总量上限：默认 5 MiB；单个超大事件明确标记节选，原始对话账本不受影响
"""

from __future__ import annotations

import argparse
import contextlib
import re
import stat
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.file_store import atomic_write_text, file_lock  # noqa: E402
from core.paths import get_blackbox_dir, get_data_dir, require_plain_path  # noqa: E402

BLACKBOX_DIR = get_blackbox_dir(get_data_dir(auto_bootstrap=False))
_INIT_BLACKBOX_DIR = BLACKBOX_DIR
KEEP_DAYS = 14
MAX_LINES_PER_DAY = 400
MAX_TOTAL_MB = 5.0
DATE_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
# Includes the legacy Wake Sentinel format. Markdown headings in replies are not records.
ENTRY_HEADER = re.compile(
    r"^## (?P<bracket>\[)?(?P<stamp>\d{2}:\d{2}:\d{2})(?(bracket)\]| ·)[ \t]*(?P<title>[^\r\n]*)\r?$",
    re.MULTILINE,
)
_BB_THREAD_LOCK = threading.Lock()


def _resolve_bb_dir(blackbox_dir: Path | None) -> Path:
    if blackbox_dir is not None:
        return Path(blackbox_dir)
    return BLACKBOX_DIR if BLACKBOX_DIR != _INIT_BLACKBOX_DIR else get_blackbox_dir()


def _plain_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Unsafe blackbox file: {path.name}")
    return True


@contextlib.contextmanager
def _blackbox_lock(blackbox_dir: Path):
    """Use the same interprocess lock for appends and standalone housekeeping."""
    lock_file = require_plain_path(blackbox_dir) / ".bb.lock"
    _plain_file(lock_file)
    with _BB_THREAD_LOCK, file_lock(lock_file, timeout=2.0):
        yield


def _latest_events(text: str, day: str, max_lines: int, max_bytes: int) -> str:
    """Return a contiguous suffix of events. Clip only if the newest alone cannot fit."""
    rows = text.splitlines()
    starts = [i for i, row in enumerate(rows) if ENTRY_HEADER.fullmatch(row)]
    header = rows[0] if rows and rows[0].startswith("# ") else f"# Blackbox {day}"
    if not starts:
        # Older, manually maintained logs contain no machine-readable event headers.
        starts = range(int(bool(rows) and rows[0] == header), len(rows))
    prefix = f"{header}\n> [自动截断：仅保留最新事件]\n"
    if len(prefix.encode("utf-8")) >= max_bytes or max_lines < 4:
        prefix = ""
    available_lines = max_lines - prefix.count("\n")
    available_bytes = max_bytes - len(prefix.encode("utf-8"))
    end = len(rows)
    for start in reversed(starts):
        if len(rows) - start > available_lines:
            break
        size = len(("\n".join(rows[start:end]) + "\n").encode("utf-8"))
        if size > available_bytes:
            break
        available_bytes -= size
        end = start
    if end < len(rows):
        return prefix + "\n".join(rows[end:]) + "\n"

    start = starts[-1] if starts else 0
    notice = "> [超大事件，黑匣子仅保留开头]\n"
    if available_lines < 2 or available_bytes < len(notice.encode("utf-8")) + 1:
        notice = ""
    budget = available_bytes - len(notice.encode("utf-8")) - 1
    excerpt = "\n".join(rows[start:start + available_lines - bool(notice)])
    return prefix + excerpt.encode("utf-8")[:budget].decode("utf-8", errors="ignore") + "\n" + notice


def trim_blackbox(
    blackbox_dir: Path | None = None,
    keep_days: int = KEEP_DAYS,
    max_lines_per_day: int = MAX_LINES_PER_DAY,
    max_total_mb: float = MAX_TOTAL_MB,
) -> dict[str, int]:
    """执行黑匣子日志滚删与单日行数截断，返回清理统计。"""
    blackbox_dir = _resolve_bb_dir(blackbox_dir)
    with _blackbox_lock(blackbox_dir):
        return _trim_locked(blackbox_dir, datetime.now(), keep_days, max_lines_per_day, max_total_mb)


def _trim_locked(
    blackbox_dir: Path, now: datetime, keep_days: int, max_lines_per_day: int, max_total_mb: float,
    *, today_only: bool = False,
) -> dict[str, int]:
    max_bytes = int(max_total_mb * 1024 * 1024) - (blackbox_dir / ".bb.lock").stat().st_size
    if min(keep_days, max_lines_per_day, max_bytes) < 1:
        raise ValueError("Blackbox budgets must be positive")
    cutoff_date = now.date() - timedelta(days=keep_days - 1)
    today_name = f"{now:%Y-%m-%d}.md"

    deleted_expired = 0
    truncated_files = 0
    deleted_overflow = 0

    remaining: list[Path] = []
    total_size = 0
    for f in sorted(blackbox_dir.iterdir()):
        if not DATE_FILE_RE.fullmatch(f.name):
            continue
        try:
            if not _plain_file(f):
                continue
            fdate = datetime.strptime(f.stem, "%Y-%m-%d").date()
        except ValueError:
            continue
        if fdate < cutoff_date:
            f.unlink(missing_ok=True)
            deleted_expired += 1
            continue
        remaining.append(f)
        size = f.stat().st_size
        # Prior dates are immutable during ordinary appends. Audit all on scheduled maintenance.
        if f.name == today_name or not today_only:
            text = f.read_text(encoding="utf-8", errors="replace")
            if size > max_bytes or len(text.splitlines()) > max_lines_per_day:
                atomic_write_text(f, _latest_events(text, f.stem, max_lines_per_day, max_bytes))
                size = f.stat().st_size
                truncated_files += 1
        total_size += size

    # 总容量超限时从最旧文件删起（始终至少保留当日文件）
    for f in remaining:
        if total_size <= max_bytes:
            break
        if f.name == today_name:
            continue
        sz = f.stat().st_size
        f.unlink(missing_ok=True)
        total_size -= sz
        deleted_overflow += 1

    return {
        "deleted_expired": deleted_expired,
        "truncated_files": truncated_files,
        "deleted_overflow": deleted_overflow,
        "remaining_files": len(remaining) - deleted_overflow,
    }


def append_blackbox(
    title: str, details: str, blackbox_dir: Path | None = None, *, once_per_day: bool = False,
) -> Path:
    """向当日黑匣子追加一条记录，并顺手执行控容（线程+跨进程安全）。"""
    blackbox_dir = _resolve_bb_dir(blackbox_dir)
    with _blackbox_lock(blackbox_dir):
        now = datetime.now()
        log_file = blackbox_dir / f"{now:%Y-%m-%d}.md"
        # A pasted log is part of the current event, not a new top-level record.
        title = " ".join(title.splitlines())
        body = ENTRY_HEADER.sub(lambda match: "> " + match[0], details.strip())
        entry = f"## [{now:%H:%M:%S}] {title}\n{body}\n\n"
        existed = _plain_file(log_file)
        if existed and once_per_day:
            text = log_file.read_text(encoding="utf-8", errors="replace")
            if any(m["title"] == title for m in ENTRY_HEADER.finditer(text)):
                return log_file
        if not existed:
            log_file.write_text(f"# Jarvis Blackbox — {now:%Y-%m-%d}\n\n", encoding="utf-8", newline="\n")
        with log_file.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(entry)
        _trim_locked(blackbox_dir, now, KEEP_DAYS, MAX_LINES_PER_DAY, MAX_TOTAL_MB, today_only=existed)
    return log_file


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 黑匣子日志滚删与控容")
    parser.add_argument("--keep-days", type=int, default=KEEP_DAYS)
    parser.add_argument("--max-lines", type=int, default=MAX_LINES_PER_DAY)
    parser.add_argument("--max-mb", type=float, default=MAX_TOTAL_MB)
    args = parser.parse_args()
    stats = trim_blackbox(
        keep_days=args.keep_days,
        max_lines_per_day=args.max_lines,
        max_total_mb=args.max_mb,
    )
    print(f"blackbox_trim ok: {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
