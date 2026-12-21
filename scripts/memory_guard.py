#!/usr/bin/env python3
r"""
Jarvis OS — 自动记忆自净与容量守卫（零 Token 本地执行）

职责：
1. 自动清扫 TODAY.md / memory/inbox.md / memory/vault/*.md 中已过期的 `[ttl:YYYY-MM-DD]` 条目并归档至 logs/YYYY-MM.md。
2. 自动清扫 TODAY.md 中已完成（`- [x]` / `1. [x]`）的条目并归档至 logs/YYYY-MM.md。
3. 自动同步刷新 memory/vault/INDEX.md 中的各胶囊行数与最后修改日期。
4. 审计冷启动总行数是否触碰红线（TODAY ≤ 100 / profile+rules ≤ 120 / INDEX ≤ 25 / 单胶囊 ≤ 60）。
5. 联动执行混合式抽屉记忆引擎向上折叠汇总（app/memory_tree.py）与 INDEX.md 抽屉指针刷新。
6. 联动执行黑匣子滚删控容（scripts/blackbox_trim.py）。
7. 审计 Agy 两个技能作用域，并归档 60 天零命中的技能。
8. 清理 Jarvis 的附件缓存、过期对话和已退役 Antigravity 会话。
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

_IO_LOCK = threading.Lock()


def atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + os.replace 原子写入（含 Windows 跨进程短暂占用重试）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _IO_LOCK:
        tmp.write_text(text, encoding="utf-8")
        try:
            for attempt in range(6):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.03 * (attempt + 1))
        finally:
            tmp.unlink(missing_ok=True)

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.context_ledger import ContextLedger  # noqa: E402
from app.hud_attachments import get_attachment_cache_dir, prune_attachment_cache  # noqa: E402
from app.memory_tree import (  # noqa: E402
    POINTER_SECTION_HEADER,
    MemoryTreeEngine,
    _is_test_runtime,
    compact_and_rollup,
    format_empty_pointer_block,
    get_default_engine,
    has_active_default_engine,
    render_ram_pointer_block,
)
from core.agy_janitor import sweep_jarvis_agy_brain  # noqa: E402
from core.contracts import COLD_MEMORY_LINES, MEMORY_LINES as BUDGETS  # noqa: E402
from core.paths import (  # noqa: E402
    get_dashboard_dir,
    get_data_dir,
    get_logs_dir,
    get_memory_dir,
    get_vault_dir,
    require_plain_path,
)
from scripts.blackbox_trim import append_blackbox, trim_blackbox  # noqa: E402

_ORIG_ROOT_DIR = ROOT_DIR


def _dd() -> Path:
    return get_data_dir(auto_bootstrap=False)


_DD0 = _dd()
TODAY_FILE = get_dashboard_dir(_DD0) / "TODAY.md"
PROFILE_FILE = get_memory_dir(_DD0) / "profile.md"
RULES_FILE = get_memory_dir(_DD0) / "rules.md"
PERSONA_FILE = get_memory_dir(_DD0) / "persona_model.md"
INBOX_FILE = get_memory_dir(_DD0) / "inbox.md"
VAULT_DIR = get_vault_dir(_DD0)
VAULT_INDEX = VAULT_DIR / "INDEX.md"
LOGS_DIR = get_logs_dir(_DD0)

_INIT_TODAY_FILE = TODAY_FILE
_INIT_PROFILE_FILE = PROFILE_FILE
_INIT_RULES_FILE = RULES_FILE
_INIT_PERSONA_FILE = PERSONA_FILE
_INIT_INBOX_FILE = INBOX_FILE
_INIT_VAULT_DIR = VAULT_DIR
_INIT_VAULT_INDEX = VAULT_INDEX
_INIT_LOGS_DIR = LOGS_DIR


def _eff(cur, init, fn):
    """Patched module attr (cur != init) wins; otherwise resolve dynamically (JARVIS_DATA_DIR may change)."""
    return cur if cur != init else fn()


def _base() -> Path:
    return _eff(ROOT_DIR, _ORIG_ROOT_DIR, _dd)


def _today_file() -> Path:
    return _eff(TODAY_FILE, _INIT_TODAY_FILE, lambda: get_dashboard_dir(_dd()) / "TODAY.md")


def _profile_file() -> Path:
    return _eff(PROFILE_FILE, _INIT_PROFILE_FILE, lambda: get_memory_dir(_dd()) / "profile.md")


def _rules_file() -> Path:
    return _eff(RULES_FILE, _INIT_RULES_FILE, lambda: get_memory_dir(_dd()) / "rules.md")


def _persona_file() -> Path:
    return _eff(PERSONA_FILE, _INIT_PERSONA_FILE, lambda: get_memory_dir(_dd()) / "persona_model.md")


def _inbox_file() -> Path:
    return _eff(INBOX_FILE, _INIT_INBOX_FILE, lambda: get_memory_dir(_dd()) / "inbox.md")


def _vault_dir() -> Path:
    return _eff(VAULT_DIR, _INIT_VAULT_DIR, lambda: get_vault_dir(_dd()))


def _vault_index() -> Path:
    return _eff(VAULT_INDEX, _INIT_VAULT_INDEX, lambda: _vault_dir() / "INDEX.md")


def _logs_dir() -> Path:
    return _eff(LOGS_DIR, _INIT_LOGS_DIR, lambda: get_logs_dir(_dd()))


def _rel(path: Path) -> str:
    try:
        return path.relative_to(_base()).as_posix()
    except ValueError:
        return path.name


TTL_DATE_RE = re.compile(r"ttl:(\d{4}-\d{2}-\d{2})")
PERSONA_TAG_RE = re.compile(r"\[×(\d+)\s*\|\s*(\d{4}-\d{2}-\d{2})\]")
DONE_TASK_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+\[[xX]\]\s+")


def _archive_lines(entries: list[str], source_label: str) -> None:
    if not entries:
        return
    _logs_dir().mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    log_file = _logs_dir() / f"{now.strftime('%Y-%m')}.md"
    if not log_file.exists():
        log_file.write_text(
            f"# {now.strftime('%Y-%m')} 历史归档（冷存储）\n\n"
            "> 存放从活跃记忆迁出的已完结或过期条目，新会话严禁主动读取。\n\n",
            encoding="utf-8",
        )
    stamp = now.strftime("%Y-%m-%d")
    with log_file.open("a", encoding="utf-8") as fh:
        for item in entries:
            clean = item.strip().lstrip("-* ").strip()
            fh.write(f"- [{stamp}] ({source_label}) {clean}\n")


def _sweep_file(path: Path, today: date, sweep_done: bool = False) -> int:
    if not path.exists():
        return 0
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    kept: list[str] = []
    archived: list[str] = []

    for line in lines:
        expired = False
        m = TTL_DATE_RE.search(line)
        if m:
            try:
                exp_date = datetime.strptime(m.group(1), "%Y-%m-%d").date()
                if exp_date < today:
                    expired = True
            except ValueError:
                pass
        if expired or (sweep_done and DONE_TASK_RE.match(line)):
            archived.append(line)
        else:
            kept.append(line)

    if archived:
        _archive_lines(archived, _rel(path))
        atomic_write_text(path, "\n".join(kept).rstrip() + "\n")
    return len(archived)


def _resolve_pointer_block(
    *,
    max_lines: int,
    tree_engine: MemoryTreeEngine | None = None,
    reference_date: date | None = None,
) -> tuple[str, dict[str, Any]]:
    """执行抽屉向上折叠汇总并生成严守行数预算的 RAM 指针树摘要。"""
    empty_stats: dict[str, Any] = {"ok": True, "drawers_count": 0, "total_entries": 0, "drawers": []}
    if tree_engine is not None:
        stats = tree_engine.compact_and_rollup(reference_date=reference_date)
        block = tree_engine.render_ram_pointer_block(max_lines=max_lines, reference_date=reference_date)
        return block, stats

    tree_db = get_memory_dir(_base()) / "memory_tree.db"
    drawers_dir = get_memory_dir(_base()) / "drawers"
    is_real_index = _vault_index().resolve() == _INIT_VAULT_INDEX.resolve()

    if tree_db.exists():
        stats = compact_and_rollup(
            db_path=tree_db,
            drawers_dir=drawers_dir,
            reference_date=reference_date,
        )
        block = render_ram_pointer_block(
            max_lines=max_lines,
            db_path=tree_db,
            drawers_dir=drawers_dir,
            reference_date=reference_date,
        )
        return block, stats

    # 测试态若操作沙箱 INDEX.md 且默认临时引擎已有数据，可直接联动；对真实 INDEX.md 则严防写入测试态假数据
    if _is_test_runtime() and not is_real_index and has_active_default_engine():
        eng = get_default_engine()
        stats = eng.compact_and_rollup(reference_date=reference_date)
        block = eng.render_ram_pointer_block(max_lines=max_lines, reference_date=reference_date)
        return block, stats

    return format_empty_pointer_block(), empty_stats


def _refresh_vault_index(
    *,
    tree_engine: MemoryTreeEngine | None = None,
    reference_date: date | None = None,
) -> tuple[dict[str, int], dict[str, Any]]:
    """同步更新 memory/vault/INDEX.md 中的各胶囊行数、修改日期及底部精简抽屉指针摘要（总长严控 ≤ 25 行）。"""
    card_lines: dict[str, int] = {}
    empty_stats: dict[str, Any] = {"ok": True, "drawers_count": 0, "total_entries": 0, "drawers": []}
    if not _vault_dir().exists():
        return card_lines, empty_stats

    for card in sorted(_vault_dir().glob("*.md")):
        if card.name.upper() == "INDEX.MD":
            continue
        cnt = len(card.read_text(encoding="utf-8", errors="replace").splitlines())
        card_lines[card.name] = cnt

    if not _vault_index().exists():
        return card_lines, empty_stats

    index_lines = _vault_index().read_text(encoding="utf-8", errors="replace").splitlines()
    # 剥离旧的底部抽屉指针块，仅保留上方胶囊索引主表
    base_lines: list[str] = []
    for ln in index_lines:
        if ln.strip().startswith(POINTER_SECTION_HEADER):
            break
        base_lines.append(ln)
    while base_lines and not base_lines[-1].strip():
        base_lines.pop()

    updated: list[str] = []
    row_re = re.compile(r"^(\|\s*\[([^\]]+)\]\([^)]+\)\s*\|[^|]+\|)\s*\d+\s*\|\s*[\d-]+\s*\|$")

    for ln in base_lines:
        m = row_re.match(ln)
        if m and m.group(2) in card_lines:
            fname = m.group(2)
            card_path = _vault_dir() / fname
            mtime = datetime.fromtimestamp(card_path.stat().st_mtime).strftime("%Y-%m-%d")
            updated.append(f"{m.group(1)} {card_lines[fname]} | {mtime} |")
        else:
            updated.append(ln)

    # 预留 1 个空行分隔符，动态卡死指针块最大行数，确保 INDEX.md 绝不越过 25 行红线
    avail_ptr_lines = max(2, BUDGETS["vault_index"] - len(updated) - 1)
    ptr_block, tree_stats = _resolve_pointer_block(
        max_lines=avail_ptr_lines,
        tree_engine=tree_engine,
        reference_date=reference_date,
    )
    ptr_lines = ptr_block.splitlines()[:avail_ptr_lines]
    if len(updated) + 1 + len(ptr_lines) <= BUDGETS["vault_index"]:
        final_lines = updated + [""] + ptr_lines
    else:
        # 极端情况下胶囊表已接近上限，省略中间空行仍严守 <= 25 行
        tight_cap = max(0, BUDGETS["vault_index"] - len(updated))
        final_lines = updated + ptr_lines[:tight_cap]

    new_text = "\n".join(final_lines).rstrip() + "\n"
    if new_text != _vault_index().read_text(encoding="utf-8", errors="replace"):
        atomic_write_text(_vault_index(), new_text)

    return card_lines, tree_stats


def _line_count(path: Path) -> int:
    if not path.exists():
        return 0
    return len(path.read_text(encoding="utf-8", errors="replace").splitlines())


def _open_existing_ledger(data_dir: Path, *, read_only: bool) -> ContextLedger | None:
    path = require_plain_path(get_memory_dir(data_dir) / "context_ledger.db")
    if path.is_file():
        return ContextLedger(path, read_only=read_only)
    return None


def _sweep_agy_with_ledger(
    ledger: ContextLedger | None, *, data_dir: Path, brain_dir: Path | None = None, dry_run: bool = False,
) -> dict:
    from app.agy_warm_pool import live_agy_conversation_ids

    active_ids, known_ids = ledger.list_historical_agy_conv_ids() if ledger is not None else (set(), set())
    return sweep_jarvis_agy_brain(
        brain_dir=brain_dir, data_dir=data_dir, active_ids=active_ids | live_agy_conversation_ids(),
        seeded_owned_ids=known_ids, dry_run=dry_run,
    )


def run_agy_brain_janitor() -> dict:
    """Run only the brain sweep after a runner reset."""
    if _is_test_runtime():
        return {"skipped": True}
    data_dir = _base()
    ledger = None
    try:
        ledger = _open_existing_ledger(data_dir, read_only=False)
        return _sweep_agy_with_ledger(ledger, data_dir=data_dir)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return {"skipped": True, "error": type(exc).__name__}
    finally:
        if ledger is not None:
            ledger.close()


def run_storage_janitor(
    *, data_dir: Path | None = None, brain_dir: Path | None = None, dry_run: bool = False,
) -> dict:
    """Sweep the instance's three stores, using a read-only ledger for previews."""
    ledger_report = {"deleted_count": 0, "channels": [], "dry_run": dry_run}
    result = {
        "agy_brain": {"deleted_count": 0, "dry_run": dry_run, "skipped": True},
        "attachments": {"deleted_count": 0, "dry_run": dry_run, "skipped": True},
        "ledger": ledger_report,
    }
    base = data_dir if data_dir is not None else _base()
    if _is_test_runtime() and (
        (brain_dir is None and not os.environ.get("JARVIS_AGY_BRAIN_DIR"))
        or base.resolve() in (_ORIG_ROOT_DIR, _ORIG_ROOT_DIR / "instance")
    ):
        ledger_report["skipped"] = True
        return result

    result["attachments"] = prune_attachment_cache(get_attachment_cache_dir(base), dry_run=dry_run)
    ledger = None
    try:
        ledger = _open_existing_ledger(base, read_only=dry_run)
        # Capture ownership while historical rows are still present.
        result["agy_brain"] = _sweep_agy_with_ledger(ledger, data_dir=base, brain_dir=brain_dir, dry_run=dry_run)
        if ledger is not None:
            prune = ledger.preview_prune_old_turns if dry_run else ledger.prune_old_turns
            ledger_report["deleted_count"], ledger_report["channels"] = prune()
    except (OSError, sqlite3.Error, ValueError) as exc:
        ledger_report["error"] = type(exc).__name__
    finally:
        if ledger is not None:
            ledger.close()
    return result


def _archive_local_todos():
    """Share the writer lock and archive first. Keep an intact source if archival fails."""
    from core.todo_receipts import safe, todo_lock, visible
    path = safe(_today_file().with_name("todos.md"))
    if not path.exists():
        return 0
    with todo_lock(path):
        lines = safe(path).read_text(encoding="utf-8").splitlines()
        done = [visible(line) for line in lines if DONE_TASK_RE.match(line)]
        if done:
            _archive_lines(done, "dashboard/todos.md")
            kept = [line for line in lines if not DONE_TASK_RE.match(line)]
            atomic_write_text(path, "\n".join(kept).rstrip()+"\n")
        return len(done)


def run_memory_guard(
    sweep_done_today: bool = True,
    *,
    tree_engine: MemoryTreeEngine | None = None,
    reference_date: date | None = None,
    brain_dir: Path | None = None,
) -> dict:
    """执行一次零 Token 记忆自净、抽屉折叠汇总与红线巡检。"""
    today = reference_date or date.today()
    archived_count = 0

    archived_count += _sweep_file(_today_file(), today, sweep_done=sweep_done_today)
    if sweep_done_today:
        archived_count += _archive_local_todos()
    archived_count += _sweep_file(_inbox_file(), today, sweep_done=False)
    if _vault_dir().exists():
        for card in sorted(_vault_dir().glob("*.md")):
            if card.name.upper() == "INDEX.MD":
                continue
            archived_count += _sweep_file(card, today, sweep_done=False)

    card_lines, tree_stats = _refresh_vault_index(
        tree_engine=tree_engine,
        reference_date=today,
    )
    alerts: list[str] = []
    try:
        bb_stats = trim_blackbox()
    except (OSError, ValueError) as exc:
        bb_stats = {}
        alerts.append(f"黑匣子清理未完成 ({type(exc).__name__})")
    try:
        from scripts.memory_index import sync_index

        sync_index(force=False)
    except Exception as exc:
        alerts.append(f"记忆索引未刷新 ({type(exc).__name__})")

    today_n = _line_count(_today_file())
    core_n = _line_count(_profile_file()) + _line_count(_rules_file())
    persona_n = _line_count(_persona_file())
    index_n = _line_count(_vault_index())
    cold_total = today_n + core_n + persona_n + index_n

    # 默契画像自然代谢：超过 60 天未复现且频次 <= 2 的边缘习惯自动归档淡出
    if _persona_file().exists():
        plines = _persona_file().read_text(encoding="utf-8", errors="replace").splitlines()
        pkept, pdecayed = [], []
        for ln in plines:
            m = PERSONA_TAG_RE.search(ln)
            if m and int(m.group(1)) <= 2:
                try:
                    last_d = datetime.strptime(m.group(2), "%Y-%m-%d").date()
                    if (today - last_d).days > 60:
                        pdecayed.append(ln)
                        continue
                except ValueError:
                    pass
            pkept.append(ln)
        if pdecayed:
            _archive_lines(pdecayed, "memory/persona_model.md")
            atomic_write_text(_persona_file(), "\n".join(pkept).rstrip() + "\n")
            archived_count += len(pdecayed)
            persona_n = len(pkept)
            cold_total = today_n + core_n + persona_n + index_n

    if cold_total > COLD_MEMORY_LINES:
        alerts.append(f"冷启动记忆原文超限 ({cold_total}/{COLD_MEMORY_LINES})")
    if today_n > BUDGETS["today"]:
        alerts.append(f"TODAY.md 超限 ({today_n}/{BUDGETS['today']})")
    if core_n > BUDGETS["core_l2a"]:
        alerts.append(f"profile+rules 超限 ({core_n}/{BUDGETS['core_l2a']})")
    if persona_n > BUDGETS["persona"]:
        alerts.append(f"persona_model.md 超限 ({persona_n}/{BUDGETS['persona']})")
    if index_n > BUDGETS["vault_index"]:
        alerts.append(f"vault/INDEX.md 超限 ({index_n}/{BUDGETS['vault_index']})")
    for fname, cnt in card_lines.items():
        if cnt > BUDGETS["vault_card"]:
            alerts.append(f"vault/{fname} 超限 ({cnt}/{BUDGETS['vault_card']})")

    from core.skill_governance import archive_stale_skills, audit_skills

    archived_skills = []
    try:
        # An isolated profile owns its runtime skills only. Workshop skills are
        # part of the shared engine and may be read-only in an installation.
        profile = _base()
        scope = "both" if profile.resolve() == _ORIG_ROOT_DIR.resolve() else "runtime"
        archived_skills = archive_stale_skills(scope=scope, data_dir=profile)
    except (ImportError, OSError, ValueError) as exc:
        alerts.append(f"技能归档失败 ({exc})")
    try:
        skill_audit = audit_skills(data_dir=_base())
    except ImportError as exc:
        skill_audit = {}
        alerts.append(f"技能预算审计失败 ({exc})")
    for scope, detail in skill_audit.items():
        alerts.extend(f"skills/{scope} {message}" for message in detail["violations"])

    janitor = run_storage_janitor(data_dir=_base(), brain_dir=brain_dir)
    if error := janitor["ledger"].get("error"):
        alerts.append(f"对话账本清理失败 ({error})")

    # Leave a content-free receipt in the existing viewer, not another growing log.
    try:
        append_blackbox(
            "本地记忆维护完成" if not alerts else "本地记忆维护有告警",
            f"本次归档 {archived_count} 条 · 当前索引 {index_n} 行 · 告警 {len(alerts)} 项",
            _logs_dir() / "blackbox", once_per_day=True,
        )
    except (OSError, ValueError) as exc:
        alerts.append(f"记忆维护回执未写入 ({type(exc).__name__})")

    return {
        "archived_entries": archived_count,
        "cold_start_lines": cold_total,
        "breakdown": {"today": today_n, "core_l2a": core_n, "persona": persona_n, "vault_index": index_n},
        "vault_cards": card_lines,
        "memory_tree": tree_stats,
        "alerts": alerts,
        "blackbox": bb_stats,
        "skill_audit": skill_audit,
        "archived_skills": archived_skills,
        "janitor": janitor,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 零 Token 自动记忆自净与红线巡检")
    parser.add_argument("--keep-done", action="store_true", help="暂不归档 TODAY.md 中已勾选 [x] 条目")
    args = parser.parse_args()
    res = run_memory_guard(sweep_done_today=not args.keep_done)
    print(f"memory_guard ok: cold={res['cold_start_lines']}/245 archived={res['archived_entries']} alerts={res['alerts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
