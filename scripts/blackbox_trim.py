#!/usr/bin/env python3
r"""
Jarvis OS — 黑匣子日志写入与控容滚动清理器

规则：
- 存储路径：<JARVIS_ROOT>\logs\blackbox\YYYY-MM-DD.md
- 保留天数：默认 14 天（超期自动删除）
- 单日上限：默认 400 行（超出保留头部标题 + 最新尾部）
- 总量上限：默认 5 MB（超出从最旧日期文件开始删除）
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.paths import get_blackbox_dir, get_data_dir  # noqa: E402

BLACKBOX_DIR = get_blackbox_dir(get_data_dir(auto_bootstrap=False))
_INIT_BLACKBOX_DIR = BLACKBOX_DIR


def _resolve_bb_dir(blackbox_dir: Path | None) -> Path:
    if blackbox_dir is not None:
        return Path(blackbox_dir)
    return BLACKBOX_DIR if BLACKBOX_DIR != _INIT_BLACKBOX_DIR else get_blackbox_dir()
DATE_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
_BB_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _blackbox_lock(blackbox_dir: Path):
    """线程锁 + Windows 跨进程文件锁，防止桌面/手机/Antigravity 并发写黑匣子错乱。"""
    blackbox_dir.mkdir(parents=True, exist_ok=True)
    lock_file = blackbox_dir / ".bb.lock"
    with _BB_THREAD_LOCK:
        fh = lock_file.open("a+b")
        locked = False
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if fh.tell() == 0 and lock_file.stat().st_size == 0:
                    fh.write(b"0")
                    fh.flush()
                for _ in range(40):
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        time.sleep(0.05)
            yield
        finally:
            if locked and os.name == "nt":
                import msvcrt

                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            fh.close()


def trim_blackbox(
    blackbox_dir: Path | None = None,
    keep_days: int = 14,
    max_lines_per_day: int = 400,
    max_total_mb: float = 5.0,
) -> dict[str, int]:
    """执行黑匣子日志滚删与单日行数截断，返回清理统计。"""
    blackbox_dir = _resolve_bb_dir(blackbox_dir)
    blackbox_dir.mkdir(parents=True, exist_ok=True)
    cutoff_date = (datetime.now() - timedelta(days=keep_days)).date()
    max_bytes = int(max_total_mb * 1024 * 1024)

    deleted_expired = 0
    truncated_files = 0
    deleted_overflow = 0

    files = sorted(p for p in blackbox_dir.iterdir() if p.is_file() and DATE_FILE_RE.match(p.name))

    # 1. 删除超期文件
    remaining: list[Path] = []
    for f in files:
        try:
            fdate = datetime.strptime(f.stem, "%Y-%m-%d").date()
        except ValueError:
            continue
        if fdate < cutoff_date:
            f.unlink(missing_ok=True)
            deleted_expired += 1
        else:
            remaining.append(f)

    # 2. 单日行数超限截断（保留第 1 行标题 + 最新内容）
    for f in remaining:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) > max_lines_per_day:
            header = lines[0] if lines and lines[0].startswith("#") else f"# Blackbox {f.stem}"
            keep_tail = max_lines_per_day - 3
            new_lines = [
                header,
                f"> [自动截断：{datetime.now().strftime('%H:%M:%S')} 仅保留最新 {keep_tail} 行]",
                "",
                *lines[-keep_tail:],
            ]
            tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
            tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            os.replace(tmp, f)
            truncated_files += 1

    # 3. 总容量超限时从最旧文件删起（始终至少保留当日文件）
    total_size = sum(f.stat().st_size for f in remaining if f.exists())
    today_name = f"{datetime.now().strftime('%Y-%m-%d')}.md"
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
        "remaining_files": len([f for f in blackbox_dir.iterdir() if f.is_file() and DATE_FILE_RE.match(f.name)]),
    }


def append_blackbox(title: str, details: str, blackbox_dir: Path | None = None) -> Path:
    """向当日黑匣子追加一条记录，并顺手执行控容（线程+跨进程安全）。"""
    blackbox_dir = _resolve_bb_dir(blackbox_dir)
    blackbox_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    log_file = blackbox_dir / f"{now.strftime('%Y-%m-%d')}.md"
    entry = f"## [{now.strftime('%H:%M:%S')}] {title}\n{details.strip()}\n\n"

    with _blackbox_lock(blackbox_dir):
        if not log_file.exists():
            log_file.write_text(f"# Jarvis Blackbox — {now.strftime('%Y-%m-%d')}\n\n", encoding="utf-8")
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(entry)
        trim_blackbox(blackbox_dir)
    return log_file


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 黑匣子日志滚删与控容")
    parser.add_argument("--keep-days", type=int, default=14)
    parser.add_argument("--max-lines", type=int, default=400)
    parser.add_argument("--max-mb", type=float, default=5.0)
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
