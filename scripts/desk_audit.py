#!/usr/bin/env python3
"""
Jarvis OS — 桌面与下载目录杂物透视 & 智能归档建议器（严格只读）

安全铁律：
- 本脚本仅执行只读扫描与统计，绝不移动、重命名、修改或删除任何目标目录文件。
- 仅依赖 Python 3.13 标准库，零外部依赖。

用法示例：
  py -3 scripts/desk_audit.py
  py -3 scripts/desk_audit.py --min-mb 30 --stale-days 14 --top 12
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

# 强制 UTF-8 输出，防止 Windows 终端编码报错
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

IGNORED_NAMES = {"desktop.ini", "thumbs.db", ".ds_store"}

CATEGORY_EXTS: dict[str, set[str]] = {
    "安装包": {".exe", ".msi", ".msix", ".apk", ".aab", ".dmg", ".deb", ".rpm"},
    "压缩包/镜像": {".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".iso", ".img"},
    "文档/论文": {
        ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".csv",
        ".md", ".txt", ".rtf", ".tex", ".bib", ".epub", ".caj", ".wps",
    },
    "图片/截图": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".ico", ".heic", ".tif", ".tiff"},
    "音视频": {".mp4", ".mkv", ".mov", ".avi", ".wmv", ".flv", ".mp3", ".wav", ".flac", ".m4a", ".aac"},
    "代码/数据": {
        ".py", ".kt", ".java", ".c", ".cpp", ".h", ".js", ".ts", ".html", ".css",
        ".json", ".xml", ".yaml", ".yml", ".toml", ".ini", ".sql", ".sh", ".ps1",
        ".bat", ".ipynb", ".db", ".sqlite", ".log",
    },
    "快捷方式": {".lnk", ".url"},
}

DUPLICATE_PATTERN = re.compile(r" \(\d+\)(?=\.[^.]+$|$)")


@dataclass(frozen=True)
class FileRecord:
    path: Path
    root_name: str
    size: int
    mtime: float
    age_days: float
    category: str
    is_top_level: bool


def classify_ext(path: Path) -> str:
    ext = path.suffix.lower()
    for category, exts in CATEGORY_EXTS.items():
        if ext in exts:
            return category
    return "其他"


def format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def safe_scan_root(root: Path, now_ts: float) -> tuple[list[FileRecord], list[tuple[Path, int, int]], list[str]]:
    """只读扫描单个目录，返回 (所有文件记录, 顶层子目录汇总[(path, files, bytes)], 权限/读取告警)."""
    records: list[FileRecord] = []
    top_dirs: list[tuple[Path, int, int]] = []
    warnings: list[str] = []

    if not root.exists():
        warnings.append(f"目录不存在：{root}")
        return records, top_dirs, warnings

    dir_stats: dict[Path, list[int]] = {}  # top_dir -> [file_count, total_bytes]

    try:
        top_entries = list(root.iterdir())
    except OSError as exc:
        warnings.append(f"无法读取目录 {root}: {exc}")
        return records, top_dirs, warnings

    for entry in top_entries:
        name_lower = entry.name.lower()
        if name_lower in IGNORED_NAMES:
            continue
        try:
            if entry.is_symlink():
                # 快捷方式/符号链接不深入递归，避免死循环
                st = entry.lstat()
                age = max(0.0, (now_ts - st.st_mtime) / 86400.0)
                records.append(
                    FileRecord(
                        path=entry,
                        root_name=root.name,
                        size=st.st_size,
                        mtime=st.st_mtime,
                        age_days=age,
                        category=classify_ext(entry),
                        is_top_level=True,
                    )
                )
            elif entry.is_file():
                st = entry.stat()
                age = max(0.0, (now_ts - st.st_mtime) / 86400.0)
                records.append(
                    FileRecord(
                        path=entry,
                        root_name=root.name,
                        size=st.st_size,
                        mtime=st.st_mtime,
                        age_days=age,
                        category=classify_ext(entry),
                        is_top_level=True,
                    )
                )
            elif entry.is_dir():
                dir_stats[entry] = [0, 0]
                for dirpath, _dirnames, filenames in os.walk(entry, followlinks=False):
                    for fname in filenames:
                        if fname.lower() in IGNORED_NAMES:
                            continue
                        fpath = Path(dirpath) / fname
                        try:
                            st = fpath.lstat() if fpath.is_symlink() else fpath.stat()
                        except OSError as exc:
                            warnings.append(f"跳过不可读文件 {fpath}: {exc}")
                            continue
                        age = max(0.0, (now_ts - st.st_mtime) / 86400.0)
                        dir_stats[entry][0] += 1
                        dir_stats[entry][1] += st.st_size
                        records.append(
                            FileRecord(
                                path=fpath,
                                root_name=root.name,
                                size=st.st_size,
                                mtime=st.st_mtime,
                                age_days=age,
                                category=classify_ext(fpath),
                                is_top_level=False,
                            )
                        )
        except OSError as exc:
            warnings.append(f"跳过异常条目 {entry}: {exc}")

    top_dirs = sorted(
        [(p, cnt, sz) for p, (cnt, sz) in dir_stats.items()],
        key=lambda x: x[2],
        reverse=True,
    )
    return records, top_dirs, warnings


def build_report(
    targets: Iterable[Path],
    min_mb: float,
    stale_days: int,
    top_n: int,
) -> str:
    now = datetime.now()
    now_ts = now.timestamp()
    min_bytes = int(min_mb * 1024 * 1024)

    all_records: list[FileRecord] = []
    all_warnings: list[str] = []
    lines: list[str] = [
        f"# Jarvis 本地桌面/下载巡检报告（严格只读）",
        f"> 扫描时间：{now.strftime('%Y-%m-%d %H:%M:%S')} | 大文件阈值：≥ {min_mb:g} MB | 过期安装包阈值：> {stale_days} 天",
        "",
    ]

    # 1. 分目录总览
    lines.append("## 1. 目录总览")
    for root in targets:
        recs, top_dirs, warns = safe_scan_root(root, now_ts)
        all_records.extend(recs)
        all_warnings.extend(warns)

        top_files = [r for r in recs if r.is_top_level]
        total_bytes = sum(r.size for r in recs)
        lines.append(
            f"- **{root}**：顶层散落文件 `{len(top_files)}` 个、顶层文件夹 `{len(top_dirs)}` 个；"
            f"递归总计 `{len(recs)}` 个文件，占用 **{format_size(total_bytes)}**"
        )
        if top_dirs:
            preview_dirs = ", ".join(
                f"`{p.name}/` ({format_size(sz)}, {cnt}文件)" for p, cnt, sz in top_dirs[:5]
            )
            lines.append(f"  - 最大顶层文件夹：{preview_dirs}")
    lines.append("")

    # 2. 按类型分布（顶层散落 vs 全局）
    lines.append("## 2. 文件类型分布")
    cat_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # [all_cnt, top_cnt, all_bytes]
    for r in all_records:
        cat_stats[r.category][0] += 1
        cat_stats[r.category][1] += 1 if r.is_top_level else 0
        cat_stats[r.category][2] += r.size

    lines.append("| 类型 | 总文件数 | 顶层散落数 | 总占用 |")
    lines.append("| :--- | ---: | ---: | ---: |")
    for cat, (cnt, top_cnt, sz) in sorted(cat_stats.items(), key=lambda kv: kv[1][2], reverse=True):
        lines.append(f"| {cat} | {cnt} | {top_cnt} | {format_size(sz)} |")
    lines.append("")

    # 3. 大文件排行
    big_files = sorted([r for r in all_records if r.size >= min_bytes], key=lambda r: r.size, reverse=True)
    lines.append(f"## 3. 大文件透视（≥ {min_mb:g} MB，共 {len(big_files)} 个，展示前 {top_n}）")
    if big_files:
        for idx, r in enumerate(big_files[:top_n], 1):
            lines.append(
                f"{idx}. **{format_size(r.size)}** | `{r.category}` | {int(r.age_days)}天前 | `{r.path}`"
            )
    else:
        lines.append("- 无超过阈值的大文件。")
    lines.append("")

    # 4. 过期安装包与压缩包（高价值释放空间候选）
    stale_installers = sorted(
        [
            r for r in all_records
            if r.category in {"安装包", "压缩包/镜像"} and r.age_days > stale_days
        ],
        key=lambda r: r.size,
        reverse=True,
    )
    stale_bytes = sum(r.size for r in stale_installers)
    lines.append(
        f"## 4. 过期安装包/压缩包候选（> {stale_days} 天，共 {len(stale_installers)} 个，可释放约 **{format_size(stale_bytes)}**）"
    )
    if stale_installers:
        for idx, r in enumerate(stale_installers[:top_n], 1):
            lines.append(
                f"{idx}. **{format_size(r.size)}** | {int(r.age_days)}天前 | `{r.path}`"
            )
        if len(stale_installers) > top_n:
            lines.append(f"- ……其余 {len(stale_installers) - top_n} 个已折叠")
    else:
        lines.append("- 无过期安装包或压缩包。")
    lines.append("")

    # 5. 疑似重复下载文件
    dup_files = sorted(
        [r for r in all_records if r.is_top_level and DUPLICATE_PATTERN.search(r.path.name)],
        key=lambda r: r.size,
        reverse=True,
    )
    dup_bytes = sum(r.size for r in dup_files)
    lines.append(
        f"## 5. 疑似重复下载（文件名含 `(1)/(2)`，共 {len(dup_files)} 个，占用 {format_size(dup_bytes)}）"
    )
    if dup_files:
        for r in dup_files[:top_n]:
            lines.append(f"- **{format_size(r.size)}** | {int(r.age_days)}天前 | `{r.path}`")
    else:
        lines.append("- 未检测到明显重复下载副本。")
    lines.append("")

    # 6. 智能归档建议方案（DRY-RUN）
    top_loose = [r for r in all_records if r.is_top_level and r.category != "快捷方式"]
    lines.append("## 6. [DRY-RUN 只读建议] 分类归档与清理方案（未执行任何改动）")
    if not top_loose and not stale_installers:
        lines.append("- 当前桌面与下载目录整体整洁，无需整理。")
    else:
        by_root_cat: dict[tuple[str, str], list[FileRecord]] = defaultdict(list)
        for r in top_loose:
            by_root_cat[(r.root_name, r.category)].append(r)

        bucket_map = {
            "安装包": "建议核对后直接清理（已安装软件无需保留安装包）",
            "压缩包/镜像": "建议移至 `Downloads/_Archive_Packages/` 或确认解压后清理",
            "文档/论文": "建议归档至 `Downloads/_Docs/`（论文相关单独移入课题目录）",
            "图片/截图": "建议归档至 `Downloads/_Media/` 或清理临时截图",
            "音视频": "建议移至非系统盘（如 D 盘媒体目录）释放 C 盘空间",
            "代码/数据": "建议核对是否属于正式项目，临时样本移入 `_Scratch/`",
            "其他": "建议人工快速扫一眼决定去留",
        }

        for (root_name, cat), items in sorted(
            by_root_cat.items(), key=lambda kv: sum(x.size for x in kv[1]), reverse=True
        ):
            sz = sum(x.size for x in items)
            advice = bucket_map.get(cat, "建议人工确认")
            sample = ", ".join(f"`{x.path.name}`" for x in sorted(items, key=lambda x: x.size, reverse=True)[:3])
            lines.append(
                f"- **[{root_name} / {cat}]** {len(items)} 个顶层文件（{format_size(sz)}）→ {advice}"
            )
            lines.append(f"  - 代表文件：{sample}")

    if all_warnings:
        lines.append("")
        lines.append("## 扫描告警")
        for w in all_warnings[:10]:
            lines.append(f"- {w}")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 桌面/下载目录只读透视与归档建议器")
    parser.add_argument(
        "--paths",
        nargs="+",
        type=Path,
        default=[Path.home() / "Desktop", Path.home() / "Downloads"],
        help="要扫描的目录列表（默认：桌面与下载目录）",
    )
    parser.add_argument("--min-mb", type=float, default=50.0, help="大文件阈值 MB（默认 50）")
    parser.add_argument("--stale-days", type=int, default=14, help="过期安装包/压缩包天数阈值（默认 14）")
    parser.add_argument("--top", type=int, default=10, help="各类列表最多展示条数（默认 10）")
    parser.add_argument("--out", type=Path, default=None, help="可选：将 Markdown 报告写入指定路径")
    args = parser.parse_args()

    report = build_report(args.paths, args.min_mb, args.stale_days, args.top)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report + "\n", encoding="utf-8")
        print(f"报告已生成：{args.out}")
    else:
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
