#!/usr/bin/env python3
"""Jarvis OS — 混合式树状记忆引擎（内存留指针 + 硬盘开抽屉 + 时间确定性循迹 + 向上折叠压缩）。

架构双层设计：
1. 底层精确检索引擎：`memory/memory_tree.db`（SQLite WAL + FTS5 2-gram + 根指针表 `drawer_pointers`）。
   - 测试态（`unittest` / `pytest` / `JARVIS_TEST_MODE=1`）且未显式传入路径时，自动隔离至临时目录并在退出时回收，
     绝对零污染正式 `memory/` 目录。
2. 硬盘人类可读抽屉树：`memory/drawers/<drawer>/`
   - `<YYYY-MM>.md`：按日分组的可读月度流水归档（含单日与当月收支小计）。
   - `SUMMARY.md`（硬上限 ≤ 30 行）：当月概览 + 近 5 条最新记录 + 历史月份折叠总账。
   - 顶层 RAM 指针块 `render_ram_pointer_block()`（硬上限 ≤ 12 行）：挂载于 `INDEX.md` 或冷启动上下文，
     只留抽屉目录与账面指针，绝不把流水塞进对话内存。
"""

from __future__ import annotations

import argparse
import atexit
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.memory_tree_parsing import (  # noqa: E402
    _detect_currency_any,
    _match_single_date_in_text,
    currency_symbol,
    extract_ledger_amount_and_direction,
    extract_ledger_money,
    normalize_currency,
    parse_reference_date,
    resolve_date_range,
    resolve_event_date,
)
from core.i18n import get_lang  # noqa: E402
from core.paths import get_data_dir, get_memory_dir  # noqa: E402

DEFAULT_TREE_DB_PATH = get_memory_dir(get_data_dir(auto_bootstrap=False)) / "memory_tree.db"
DEFAULT_DRAWERS_DIR = get_memory_dir(get_data_dir(auto_bootstrap=False)) / "drawers"

SUMMARY_MAX_LINES = 30
RAM_POINTER_MAX_LINES = 12
POINTER_SECTION_HEADER = "## 硬盘动态抽屉指针"

DRAWER_LABELS: dict[str, str] = {
    "ledger": "日常账本",
    "notes": "随手备忘",
    "ideas": "灵感想法",
}

_DRAWER_ALIASES: dict[str, str] = {
    "ledger": "ledger",
    "money": "ledger",
    "finance": "ledger",
    "expense": "ledger",
    "expenses": "ledger",
    "bill": "ledger",
    "bills": "ledger",
    "记账": "ledger",
    "账本": "ledger",
    "账单": "ledger",
    "账目": "ledger",
    "日常账本": "ledger",
    "收支": "ledger",
    "开销": "ledger",
    "花费": "ledger",
    "花销": "ledger",
    "notes": "notes",
    "note": "notes",
    "memo": "notes",
    "memos": "notes",
    "备忘": "notes",
    "备忘录": "notes",
    "随手备忘": "notes",
    "随手记": "notes",
    "笔记": "notes",
    "记录": "notes",
    "ideas": "ideas",
    "idea": "ideas",
    "灵感": "ideas",
    "灵感想法": "ideas",
    "点子": "ideas",
    "想法": "ideas",
    "脑洞": "ideas",
}

_SECRET_REDACT_RE = re.compile(
    r"(?i)(?:sk-[a-zA-Z0-9_-]{12,}|bearer\s+[a-zA-Z0-9._-]{10,}|"
    r"(?:token|secret|password|passwd|api_key)\s*[=:]\s*[\"']?[a-zA-Z0-9._-]{6,}[\"']?)"
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ALNUM_WORD_RE = re.compile(r"[a-zA-Z0-9_#.-]{2,}")

_LEDGER_QUERY_HINT_RE = re.compile(
    r"(?:账单|账本|账目|记账|我的账|的账|查账|算账|花了|花费|花销|开销|支出|收入|进账|收支|消费|多少钱|报销|流水|ledger"
    r"|(?i:\bexpenses?\b|\bspent\b|\bspend(?:ing)?\b|\bincome\b|\bbills?\b|\bhow\s+much\b|\bearned\b|\bsalary\b))"
)
_IDEAS_QUERY_HINT_RE = re.compile(r"(?:灵感|点子|脑洞|新想法|创意|(?i:\bideas?\b))")
_NOTES_QUERY_HINT_RE = re.compile(r"(?:备忘录?|随手记|随手备忘|笔记|记了什么|记的什么|memo|notes?|(?i:\bmemos?\b|\bnotes?\b))")

_EN_QUERY_STOP_RE = re.compile(
    r"\b(?:show|me|my|what|did|i|how|much|was|were|the|a|an|of|on|in|for|to|all|list|check|find|search|look|up|"
    r"query|tell|expenses?|spent|spending|spend|ledger|income|bills?|notes?|memos?|ideas?|entries|records?|total|"
    r"summary|do|have|is|are|there|with|from|about|and|or|at|when|where|which|any|this|last|next|past|week|month|"
    r"year|day|days|ago|today|yesterday|tonight|tomorrow|morning|afternoon|evening|night|before|after)\b",
    re.IGNORECASE,
)

_QUERY_STOPWORDS = (
    "查一下",
    "查一查",
    "帮我查",
    "帮我看",
    "查查",
    "看看",
    "找找",
    "翻翻",
    "请问",
    "告诉我",
    "统计一下",
    "统计",
    "汇总",
    "合计",
    "总共",
    "一共",
    "日常账本",
    "随手备忘",
    "灵感想法",
    "备忘录",
    "账单",
    "账本",
    "账目",
    "记账",
    "查账",
    "流水",
    "明细",
    "收支",
    "花费",
    "花销",
    "开销",
    "消费",
    "支出",
    "收入",
    "进账",
    "多少钱",
    "花了多少",
    "花了",
    "赚了多少",
    "记了什么",
    "记的什么",
    "写了什么",
    "有哪些",
    "有什么",
    "备忘",
    "笔记",
    "灵感",
    "点子",
    "脑洞",
    "想法",
    "记录",
    "情况",
    "我的",
    "我",
    "多少",
    "什么",
    "哪些",
    "怎么",
    "账",
    "钱",
    "元",
    "块",
    "的",
    "了",
    "吗",
    "呢",
    "吧",
    "啊",
    "呀",
)

_FILE_IO_LOCK = threading.Lock()


def _is_test_runtime() -> bool:
    return (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or os.environ.get("JARVIS_TEST_MODE", "").strip() == "1"
    )


def redact_secrets(text: str) -> str:
    """脱敏敏感凭据片段，防止密钥误入抽屉 Markdown 或 FTS 索引。"""
    return _SECRET_REDACT_RE.sub("[REDACTED]", text or "")


def _atomic_write_text(path: Path, text: str) -> None:
    """同目录临时文件 + os.replace 原子写盘（UTF-8 无 BOM，兼容 Windows 文件句柄瞬时竞争）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _FILE_IO_LOCK:
        tmp.write_text(text, encoding="utf-8")
        try:
            for attempt in range(6):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.025 * (attempt + 1))
        finally:
            tmp.unlink(missing_ok=True)


def tokenize_for_fts(text: str) -> str:
    """生成 FTS5 友好的空格分词串：英文/数字词 + 中文 2-gram + 中文单字兜底（支持单字词如“书/酒”与长词精确召回）。"""
    tokens: list[str] = []
    for word in _ALNUM_WORD_RE.findall((text or "").lower()):
        clean = word.strip(".-_")
        if len(clean) >= 2:
            tokens.append(clean)
    for run in _CJK_RUN_RE.findall(text or ""):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
            for ch in run:
                tokens.append(ch)
    return " ".join(dict.fromkeys(tokens))


def related_note_term(base: Path | None, question: str) -> str:
    """Return only a phrase the owner already typed, never a note or a stored value."""
    from contextlib import closing
    from difflib import SequenceMatcher
    from core.paths import require_plain_path

    text = question.casefold().strip()
    if not text or len(text) > 512:
        return ""
    tokens = [t for t in tokenize_for_fts(text).split() if len(t) >= 2][:64]
    if not tokens:
        return ""
    try:
        path = require_plain_path(Path(base or get_data_dir(auto_bootstrap=False)) / "memory" / "memory_tree.db")
        if not path.is_file():
            return ""
        expr = " OR ".join(f'"{term}"' for term in tokens)
        terms = set()
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
            rows = db.execute("""
                SELECT substr(n.content, 1, 512) FROM drawer_entries_fts f
                JOIN drawer_entries n ON n.id = f.entry_id
                WHERE drawer_entries_fts MATCH ? AND n.drawer = 'notes' AND n.direction = 'note'
                ORDER BY rank LIMIT 8""", (expr,))
            for (content,) in rows:
                match = SequenceMatcher(None, text, content.casefold(), autojunk=False).find_longest_match()
                phrase = text[match.a:match.a + match.size].strip()
                if 4 <= len(phrase) <= 48 and sum(c.isalpha() for c in phrase) >= 4:
                    terms.add(phrase)
        return terms.pop() if len(terms) == 1 else ""
    except (OSError, ValueError, sqlite3.Error):
        return ""


def normalize_drawer_name(drawer: str | None) -> str:
    """将任意中英文抽屉名规范化为安全目录名（内置 ledger/notes/ideas 语义归并，禁止路径穿越）。"""
    raw = (drawer or "").strip()
    if not raw:
        return "notes"
    low = raw.lower()
    if low in _DRAWER_ALIASES:
        return _DRAWER_ALIASES[low]
    if raw in _DRAWER_ALIASES:
        return _DRAWER_ALIASES[raw]
    # 过滤非法路径字符，仅保留中英文、数字、下划线与短横线
    cleaned = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+", "_", low).strip("._-")
    cleaned = re.sub(r"_+", "_", cleaned)[:32].strip("._-")
    if not cleaned or cleaned in {".", ".."}:
        return "notes"
    return _DRAWER_ALIASES.get(cleaned, cleaned)


def get_drawer_label(drawer: str) -> str:
    norm = normalize_drawer_name(drawer)
    return DRAWER_LABELS.get(norm, norm)


def _extract_residual_keywords(
    query_text: str,
    matched_time_tokens: list[str],
    known_drawers: set[str],
) -> list[str]:
    """剥离查询句中的时间状语、抽屉名与疑问虚词，仅保留真正的业务内容过滤词（如“包子”、“网关”）。"""
    rem = (query_text or "").strip()
    if not rem:
        return []
    for tok in sorted(set(matched_time_tokens), key=len, reverse=True):
        if tok:
            rem = rem.replace(tok, " ")
    for dname in sorted(known_drawers | set(_DRAWER_ALIASES.keys()), key=len, reverse=True):
        if len(dname) >= 2 and dname.lower() in rem.lower():
            rem = re.sub(re.escape(dname), " ", rem, flags=re.IGNORECASE)
    for sw in sorted(_QUERY_STOPWORDS, key=len, reverse=True):
        rem = rem.replace(sw, " ")

    if re.search(r"[A-Za-z]", rem):
        rem = _EN_QUERY_STOP_RE.sub(" ", rem)
    rem = re.sub(r"[,，。？?!！:：；;、~～()（）\[\]【】\"'“”‘’+\-/\s]+", " ", rem).strip()
    if not rem:
        return []

    keywords: list[str] = []
    for part in rem.split():
        p = part.strip()
        if not p:
            continue
        if p in {"今天", "昨天", "前天", "大前天", "明天", "后天", "本月", "这个月", "上个月", "上月", "本周", "这周", "上周"}:
            continue
        keywords.append(p)
    return list(dict.fromkeys(keywords))


def money_cents(value) -> int:
    """Allow only amounts that round-trip through the legacy SQLite REAL column."""
    text = str(value).strip()
    if not re.fullmatch(r"[0-9]{1,10}(?:[.][0-9]{1,2})?", text):
        raise ValueError("金额应为正数，最多两位小数。")
    cents = int(Decimal(text) * 100)
    if cents <= 0:
        raise ValueError("金额须大于零。")
    return cents


def _sum_money(items: list[dict[str, Any]], direction: str) -> dict[str, float]:
    out: dict[str, int] = {}
    for it in items:
        amt = it.get("amount")
        if amt is None or it.get("direction") != direction:
            continue
        cur = normalize_currency(it.get("currency"))
        out[cur] = out.get(cur, 0) + int(round(Decimal(str(amt)) * 100))
    return {key: value / 100 for key, value in out.items()}


def _sorted_currencies(*maps: dict[str, float]) -> list[str]:
    keys: set[str] = set()
    for m in maps:
        keys.update(m)
    return sorted(keys, key=lambda c: (c != "CNY", c))


def _fmt_money_map(m: dict[str, float], default_cur: str = "CNY") -> str:
    if not m:
        return f"{currency_symbol(default_cur)}0.00"
    return " + ".join(f"{currency_symbol(c)}{m[c]:.2f}" for c in _sorted_currencies(m))


def _fmt_net_map(exp: dict[str, float], inc: dict[str, float]) -> str:
    curs = _sorted_currencies(exp, inc) or ["CNY"]
    parts = []
    for c in curs:
        net = inc.get(c, 0.0) - exp.get(c, 0.0)
        parts.append(f"{'+' if net >= 0 else '-'}{currency_symbol(c)}{abs(net):.2f}")
    return " / ".join(parts)


def _format_entry_line(item: dict[str, Any], *, include_drawer: bool = False) -> str:
    prefix = f"[{item['drawer']}] " if include_drawer else ""
    amt = item.get("amount")
    direction = item.get("direction") or "note"
    cat = f" ({item['category']})" if item.get("category") else ""
    tags = f" #{item['tags']}" if item.get("tags") else ""
    if amt is not None and direction in ("expense", "income"):
        sign = "+" if direction == "income" else "-"
        sym = currency_symbol(item.get("currency"))
        return f"{prefix}{sign}{sym}{float(amt):.2f} | {item['content']}{cat}{tags}"
    return f"{prefix}{item['content']}{cat}{tags}"


class MemoryTreeEngine:
    """SQLite WAL + 硬盘可读抽屉树双层记忆引擎（线程安全，支持测试态自动沙箱隔离）。"""

    def __init__(
        self,
        db_path: Path | str | None = None,
        drawers_dir: Path | str | None = None,
    ) -> None:
        self._owned_tmp_dir: Path | None = None
        if db_path is not None:
            self.db_path = Path(db_path)
            if drawers_dir is not None:
                self.drawers_dir = Path(drawers_dir)
            elif self.db_path.resolve() == DEFAULT_TREE_DB_PATH.resolve():
                self.drawers_dir = DEFAULT_DRAWERS_DIR
            else:
                self.drawers_dir = self.db_path.parent / "drawers"
        elif drawers_dir is not None:
            self.drawers_dir = Path(drawers_dir)
            self.db_path = self.drawers_dir.parent / "memory_tree.db"
        elif os.environ.get("JARVIS_DATA_DIR", "").strip():
            mem_dir = get_memory_dir(get_data_dir(auto_bootstrap=False))
            self.db_path = mem_dir / "memory_tree.db"
            self.drawers_dir = mem_dir / "drawers"
        elif _is_test_runtime():
            td = Path(tempfile.mkdtemp(prefix="jarvis_test_memtree_"))
            self._owned_tmp_dir = td
            self.db_path = td / "memory_tree.db"
            self.drawers_dir = td / "drawers"
            atexit.register(self._cleanup_owned_tmp)
        else:
            mem_dir = get_memory_dir(get_data_dir(auto_bootstrap=False))
            self.db_path = mem_dir / "memory_tree.db"
            self.drawers_dir = mem_dir / "drawers"

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.drawers_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = self._connect()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=12.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS drawer_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid TEXT UNIQUE NOT NULL,
                    drawer TEXT NOT NULL,
                    event_date TEXT NOT NULL,
                    year_month TEXT NOT NULL,
                    content TEXT NOT NULL,
                    amount REAL,
                    direction TEXT NOT NULL DEFAULT 'note',
                    category TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    currency TEXT NOT NULL DEFAULT 'CNY',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drawer_entries_drawer_date
                    ON drawer_entries(drawer, event_date, id);
                CREATE INDEX IF NOT EXISTS idx_drawer_entries_date
                    ON drawer_entries(event_date, id);
                CREATE INDEX IF NOT EXISTS idx_drawer_entries_ym
                    ON drawer_entries(drawer, year_month);

                CREATE TABLE IF NOT EXISTS drawer_pointers (
                    drawer TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    entry_count INTEGER NOT NULL DEFAULT 0,
                    first_date TEXT NOT NULL DEFAULT '',
                    last_date TEXT NOT NULL DEFAULT '',
                    cur_month TEXT NOT NULL DEFAULT '',
                    cur_month_expense REAL NOT NULL DEFAULT 0.0,
                    cur_month_income REAL NOT NULL DEFAULT 0.0,
                    cur_month_count INTEGER NOT NULL DEFAULT 0,
                    summary_rel_path TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0.0
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS drawer_entries_fts USING fts5(
                    entry_id UNINDEXED,
                    drawer UNINDEXED,
                    event_date UNINDEXED,
                    tokens,
                    tokenize='unicode61'
                );
                """
            )
            cols = {str(r[1]) for r in self._conn.execute("PRAGMA table_info(drawer_entries)").fetchall()}
            if "currency" not in cols:
                self._conn.execute("ALTER TABLE drawer_entries ADD COLUMN currency TEXT NOT NULL DEFAULT 'CNY'")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                try:
                    self._conn.close()
                except Exception:
                    pass

    def _cleanup_owned_tmp(self) -> None:
        self.close()
        if self._owned_tmp_dir is not None:
            shutil.rmtree(self._owned_tmp_dir, ignore_errors=True)

    def __enter__(self) -> MemoryTreeEngine:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _summary_rel_path(self, drawer: str) -> str:
        summary_file = self.drawers_dir / drawer / "SUMMARY.md"
        try:
            return summary_file.resolve().relative_to(get_data_dir(auto_bootstrap=False).resolve()).as_posix()
        except ValueError:
            return f"memory/drawers/{drawer}/SUMMARY.md"

    def _render_month_markdown(self, drawer: str, year_month: str) -> Path:
        """重新渲染指定抽屉某个月份的可读流水归档 `<YYYY-MM>.md`。"""
        rows = self._conn.execute(
            """
            SELECT id, uid, drawer, event_date, year_month, content, amount, direction, category, tags, currency
            FROM drawer_entries
            WHERE drawer = ? AND year_month = ?
            ORDER BY event_date DESC, id DESC
            """,
            (drawer, year_month),
        ).fetchall()

        drawer_path = self.drawers_dir / drawer
        drawer_path.mkdir(parents=True, exist_ok=True)
        month_file = drawer_path / f"{year_month}.md"

        if not rows:
            month_file.unlink(missing_ok=True)
            return month_file

        label = get_drawer_label(drawer)
        has_money = drawer == "ledger" or any(r["amount"] is not None for r in rows)
        row_dicts = [dict(r) for r in rows]
        m_exp = _sum_money(row_dicts, "expense")
        m_inc = _sum_money(row_dicts, "income")

        lines: list[str] = [f"# {year_month} {label}归档（{drawer}）", ""]
        if has_money:
            net_str = _fmt_net_map(m_exp, m_inc)
            lines.append(
                f"> 本月共 {len(rows)} 笔 | 总支出：{_fmt_money_map(m_exp, _sorted_currencies(m_exp, m_inc)[0] if (m_exp or m_inc) else 'CNY')} | 总收入：{_fmt_money_map(m_inc, _sorted_currencies(m_exp, m_inc)[0] if (m_exp or m_inc) else 'CNY')} | 净结余：{net_str}"
            )
        else:
            lines.append(f"> 本月共 {len(rows)} 条记录")
        lines.append("")

        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            grouped.setdefault(r["event_date"], []).append(dict(r))

        for day_iso in sorted(grouped.keys(), reverse=True):
            day_items = grouped[day_iso]
            if has_money:
                day_exp_m, day_inc_m = _sum_money(day_items, "expense"), _sum_money(day_items, "income")
                day_cur_m = (_sorted_currencies(day_exp_m, day_inc_m) or ["CNY"])[0]
                d_exp = _fmt_money_map(day_exp_m, day_cur_m)
                d_inc = _fmt_money_map(day_inc_m, day_cur_m)
                lines.append(f"## {day_iso}（{len(day_items)} 笔 | 支 {d_exp} / 收 {d_inc}）")
            else:
                lines.append(f"## {day_iso}（{len(day_items)} 条）")
            for it in sorted(day_items, key=lambda x: x["id"]):
                lines.append(f"- {_format_entry_line(it)}")
            lines.append("")

        _atomic_write_text(month_file, "\n".join(lines).rstrip() + "\n")
        return month_file

    def _refresh_drawer_summary_and_pointer(
        self,
        drawer: str,
        *,
        reference_date: date | datetime | str | None = None,
    ) -> Path:
        """向上折叠生成 `SUMMARY.md`（严格 ≤ 30 行）并同步刷新根指针表 `drawer_pointers`。"""
        ref = parse_reference_date(reference_date)
        cur_ym = ref.strftime("%Y-%m")
        label = get_drawer_label(drawer)
        summary_file = self.drawers_dir / drawer / "SUMMARY.md"

        agg = self._conn.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(MIN(event_date), '') AS first_date,
                COALESCE(MAX(event_date), '') AS last_date
            FROM drawer_entries
            WHERE drawer = ?
            """,
            (drawer,),
        ).fetchone()
        total_cnt = int(agg["cnt"] or 0)
        if total_cnt == 0:
            self._conn.execute("DELETE FROM drawer_pointers WHERE drawer = ?", (drawer,))
            summary_file.unlink(missing_ok=True)
            return summary_file

        first_date = str(agg["first_date"] or "")
        last_date = str(agg["last_date"] or "")

        month_rows = self._conn.execute(
            """
            SELECT
                year_month,
                COUNT(*) AS cnt,
                SUM(CASE WHEN direction = 'expense' AND currency = 'CNY' THEN ROUND(amount * 100) ELSE 0 END) / 100.0 AS exp,
                SUM(CASE WHEN direction = 'income' AND currency = 'CNY' THEN ROUND(amount * 100) ELSE 0 END) / 100.0 AS inc,
                SUM(CASE WHEN amount IS NOT NULL THEN 1 ELSE 0 END) AS money_cnt
            FROM drawer_entries
            WHERE drawer = ?
            GROUP BY year_month
            ORDER BY year_month DESC
            """,
            (drawer,),
        ).fetchall()

        has_money = drawer == "ledger" or any(int(r["money_cnt"] or 0) > 0 for r in month_rows)
        cur_cnt = 0
        cur_exp = 0.0
        cur_inc = 0.0
        for mr in month_rows:
            if mr["year_month"] == cur_ym:
                cur_cnt = int(mr["cnt"] or 0)
                cur_exp = round(float(mr["exp"] or 0.0), 2)
                cur_inc = round(float(mr["inc"] or 0.0), 2)
                break

        recent_rows = self._conn.execute(
            """
            SELECT id, drawer, event_date, content, amount, direction, category, tags, currency
            FROM drawer_entries
            WHERE drawer = ?
            ORDER BY event_date DESC, id DESC
            LIMIT 5
            """,
            (drawer,),
        ).fetchall()

        lines: list[str] = [
            f"# 抽屉摘要：{label} ({drawer})",
            f"> 更新：{ref.isoformat()} | 总计：{total_cnt} 条 | 跨度：{first_date} ~ {last_date}",
            "",
            f"## 当月概览（{cur_ym}）",
        ]
        if has_money:
            net = cur_inc - cur_exp
            net_s = f"+¥{net:.2f}" if net >= 0 else f"-¥{abs(net):.2f}"
            lines.append(f"- 本月 {cur_cnt} 笔 | 人民币支出 ¥{cur_exp:.2f} | 收入 ¥{cur_inc:.2f} | 净额 {net_s}")
        else:
            lines.append(f"- 本月新增 {cur_cnt} 条（明细见 `{cur_ym}.md`）")

        lines.extend(["", "## 近 5 条最新记录"])
        for rr in recent_rows:
            one_line = re.sub(r"\s+", " ", _format_entry_line(dict(rr))).strip()
            if len(one_line) > 76:
                one_line = one_line[:73] + "..."
            lines.append(f"- [{rr['event_date']}] {one_line}")

        lines.extend(["", "## 月度折叠总账（金额仅人民币，外币见当月归档）" if has_money else "## 月度折叠总账"])
        max_month_lines = 10
        shown_months = month_rows[:max_month_lines]
        older_months = month_rows[max_month_lines:]
        for mr in shown_months:
            ym = mr["year_month"]
            cnt = int(mr["cnt"] or 0)
            if has_money:
                lines.append(
                    f"- [{ym}]({ym}.md)：{cnt} 笔 | 支 ¥{float(mr['exp'] or 0.0):.2f} / 收 ¥{float(mr['inc'] or 0.0):.2f}"
                )
            else:
                lines.append(f"- [{ym}]({ym}.md)：{cnt} 条")
        if older_months:
            old_cnt = sum(int(r["cnt"] or 0) for r in older_months)
            if has_money:
                old_exp = sum(float(r["exp"] or 0.0) for r in older_months)
                old_inc = sum(float(r["inc"] or 0.0) for r in older_months)
                lines.append(
                    f"- 更早 {len(older_months)} 个月折叠合计：{old_cnt} 笔 | 支 ¥{old_exp:.2f} / 收 ¥{old_inc:.2f}"
                )
            else:
                lines.append(f"- 更早 {len(older_months)} 个月折叠合计：{old_cnt} 条")

        # 硬锁 <= 30 行红线
        lines = lines[:SUMMARY_MAX_LINES]
        _atomic_write_text(summary_file, "\n".join(lines).rstrip() + "\n")

        rel_summary = self._summary_rel_path(drawer)
        self._conn.execute(
            """
            INSERT INTO drawer_pointers (
                drawer, label, entry_count, first_date, last_date,
                cur_month, cur_month_expense, cur_month_income, cur_month_count,
                summary_rel_path, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(drawer) DO UPDATE SET
                label = excluded.label,
                entry_count = excluded.entry_count,
                first_date = excluded.first_date,
                last_date = excluded.last_date,
                cur_month = excluded.cur_month,
                cur_month_expense = excluded.cur_month_expense,
                cur_month_income = excluded.cur_month_income,
                cur_month_count = excluded.cur_month_count,
                summary_rel_path = excluded.summary_rel_path,
                updated_at = excluded.updated_at
            """,
            (
                drawer,
                label,
                total_cnt,
                first_date,
                last_date,
                cur_ym,
                cur_exp,
                cur_inc,
                cur_cnt,
                rel_summary,
                time.time(),
            ),
        )
        return summary_file

    def record_entry(
        self,
        drawer: str,
        content: str,
        *,
        event_date: date | datetime | str | None = None,
        amount: float | int | str | None = None,
        direction: str = "expense",
        category: str = "",
        tags: str = "",
        reference_date: date | datetime | str | None = None,
        currency: str | None = None,
        features=None,
    ) -> dict[str, Any]:
        """写入一条抽屉记录，自动解析中英文相对日期与多币种记账金额，同步落盘 SQLite + 月度归档 + 折叠摘要。"""
        norm_drawer = normalize_drawer_name(drawer)
        clean_content = redact_secrets(re.sub(r"\s+", " ", (content or "").strip()))
        if not clean_content:
            raise ValueError("record_entry content 不能为空")

        ev_date_iso, matched_date_tok = resolve_event_date(
            clean_content,
            event_date=event_date,
            reference_date=reference_date,
        )
        year_month = ev_date_iso[:7]

        norm_dir_raw = (direction or "").strip().lower()
        amt_val: float | None = None
        final_cur = normalize_currency(currency, default="") or ""
        if amount is not None and str(amount).strip() != "":
            amt_str = str(amount).strip()
            if amt_str.startswith(("+", "＋")) and norm_dir_raw in ("", "expense"):
                final_dir = "income"
            elif amt_str.startswith(("-", "－")):
                final_dir = "expense"
            elif norm_dir_raw in ("income", "in", "收入", "进账"):
                final_dir = "income"
            elif norm_dir_raw in ("note", "memo"):
                final_dir = "note"
            else:
                final_dir = "expense"
            unsigned = amt_str[1:] if amt_str.startswith(("+", "＋", "-", "－")) else amt_str
            amt_val = money_cents(unsigned) / 100 if norm_drawer == "ledger" else round(abs(float(unsigned)), 2)
            if not final_cur:
                final_cur = _detect_currency_any(clean_content) or "CNY"
        elif norm_drawer == "ledger":
            inferred_amt, inferred_dir, inferred_cur = extract_ledger_money(
                clean_content,
                matched_date_token=matched_date_tok,
                default_direction=direction,
            )
            amt_val = inferred_amt
            if not final_cur:
                final_cur = inferred_cur
            if norm_dir_raw in ("income", "in", "收入", "进账"):
                final_dir = "income"
            elif amt_val is not None:
                final_dir = inferred_dir
            else:
                final_dir = "note"
        else:
            final_dir = "note"

        if norm_drawer == "ledger":
            if currency and not normalize_currency(currency, default=""):
                raise ValueError("请选择 CNY、USD 或 GBP。")
            if final_dir == "note" or amt_val is None:
                raise ValueError("没有确认金额和收支方向，未入账。")
            money_cents(amt_val)
        final_cur = final_cur or "CNY"
        clean_cat = redact_secrets((category or "").strip())
        clean_tags = redact_secrets((tags or "").strip())
        uid = uuid.uuid4().hex[:12]
        now_ts = time.time()

        with self._lock, self._conn:
            if norm_drawer == "ledger" and final_dir == "expense" and features:
                from app.ledger_habits import classify
                if not self._conn.in_transaction:
                    self._conn.execute("BEGIN IMMEDIATE")
                clean_cat = classify(self._conn, uid, final_cur, clean_cat, features)
            cur = self._conn.execute(
                """
                INSERT INTO drawer_entries (
                    uid, drawer, event_date, year_month, content,
                    amount, direction, category, tags, currency, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    norm_drawer,
                    ev_date_iso,
                    year_month,
                    clean_content,
                    amt_val,
                    final_dir,
                    clean_cat,
                    clean_tags,
                    final_cur,
                    now_ts,
                ),
            )
            row_id = int(cur.lastrowid)
            fts_tokens = tokenize_for_fts(f"{norm_drawer} {ev_date_iso} {clean_content} {clean_cat} {clean_tags}")
            self._conn.execute(
                "INSERT INTO drawer_entries_fts (entry_id, drawer, event_date, tokens) VALUES (?, ?, ?, ?)",
                (row_id, norm_drawer, ev_date_iso, fts_tokens),
            )
            archive_file = self._render_month_markdown(norm_drawer, year_month)
            summary_file = self._refresh_drawer_summary_and_pointer(
                norm_drawer,
                reference_date=reference_date,
            )

        return {
            "ok": True,
            "id": row_id,
            "uid": uid,
            "drawer": norm_drawer,
            "label": get_drawer_label(norm_drawer),
            "event_date": ev_date_iso,
            "year_month": year_month,
            "content": clean_content,
            "amount": amt_val,
            "direction": final_dir,
            "currency": final_cur,
            "category": clean_cat,
            "tags": clean_tags,
            "archive_path": str(archive_file),
            "summary_path": str(summary_file),
        }

    def list_drawers(self) -> list[dict[str, Any]]:
        """返回根指针表中的所有抽屉元数据（优先排日常高频 ledger/notes/ideas）。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT drawer, label, entry_count, first_date, last_date,
                       cur_month, cur_month_expense, cur_month_income, cur_month_count,
                       summary_rel_path, updated_at
                FROM drawer_pointers
                ORDER BY
                    CASE drawer
                        WHEN 'ledger' THEN 0
                        WHEN 'notes' THEN 1
                        WHEN 'ideas' THEN 2
                        ELSE 3
                    END ASC,
                    updated_at DESC,
                    drawer ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def _infer_query_drawer(self, query_text: str, known_drawers: set[str]) -> str | None:
        q = (query_text or "").strip()
        if not q:
            return None
        q_low = q.lower()
        # 优先匹配已存在的自定义抽屉名（例如“读书笔记”、“健身打卡”）
        for d in sorted(known_drawers - {"ledger", "notes", "ideas"}, key=len, reverse=True):
            if d.lower() in q_low:
                return d
        if _LEDGER_QUERY_HINT_RE.search(q):
            return "ledger"
        if _IDEAS_QUERY_HINT_RE.search(q):
            return "ideas"
        if _NOTES_QUERY_HINT_RE.search(q):
            return "notes"
        for d in ("ledger", "notes", "ideas"):
            if d in q_low:
                return d
        return None

    def query_drawer(
        self,
        query_text: str = "",
        *,
        drawer: str | None = None,
        date_hint: str | None = None,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
        limit: int = 30,
        reference_date: date | datetime | str | None = None,
        lang: str | None = None,
    ) -> dict[str, Any]:
        """确定性时间寻址 + 抽屉指针下钻 + FTS5 关键词联合过滤。"""
        with self._lock:
            known_drawers = {
                r["drawer"] for r in self._conn.execute("SELECT drawer FROM drawer_pointers").fetchall()
            }
            target_drawer = normalize_drawer_name(drawer) if drawer else self._infer_query_drawer(query_text, known_drawers)

            s_iso, e_iso, range_label, matched_time_tokens = resolve_date_range(
                query_text,
                date_hint=date_hint,
                start_date=start_date,
                end_date=end_date,
                reference_date=reference_date,
            )
            keywords = _extract_residual_keywords(query_text, matched_time_tokens, known_drawers)

            # 无任何时间、抽屉或关键词线索时返回空结果（防止无差别倾倒全库）
            if not target_drawer and not s_iso and not e_iso and not keywords and not (query_text or "").strip():
                return {
                    "ok": True,
                    "query": query_text,
                    "drawer": None,
                    "start_date": None,
                    "end_date": None,
                    "range_label": "",
                    "keywords": [],
                    "count": 0,
                    "returned_count": 0,
                    "total_expense": 0.0,
                    "total_income": 0.0,
                    "net_amount": 0.0,
                    "by_date": [],
                    "items": [],
                    "formatted": "未指定检索时间、抽屉或关键词。",
                }

            fts_ids: set[int] | None = None
            if keywords:
                kw_toks = list(dict.fromkeys(tokenize_for_fts(" ".join(keywords)).split()))
                if kw_toks:
                    fts_expr = " OR ".join(f'"{t}"' for t in kw_toks[:24])
                    fts_rows = self._conn.execute(
                        "SELECT entry_id FROM drawer_entries_fts WHERE drawer_entries_fts MATCH ?",
                        (fts_expr,),
                    ).fetchall()
                    fts_ids = {int(r["entry_id"]) for r in fts_rows}
                else:
                    fts_ids = set()

            where_clauses: list[str] = []
            params: list[Any] = []
            if target_drawer:
                where_clauses.append("drawer = ?")
                params.append(target_drawer)
            if s_iso:
                where_clauses.append("event_date >= ?")
                params.append(s_iso)
            if e_iso:
                where_clauses.append("event_date <= ?")
                params.append(e_iso)

            sql = """
                SELECT id, uid, drawer, event_date, year_month, content, amount, direction, category, tags,
                       currency, created_at
                FROM drawer_entries
            """
            if where_clauses:
                sql += " WHERE " + " AND ".join(where_clauses)
            sql += " ORDER BY event_date DESC, id ASC"

            candidates = [dict(r) for r in self._conn.execute(sql, params).fetchall()]

        if keywords:
            filtered: list[dict[str, Any]] = []
            for row in candidates:
                haystack = f"{row['content']} {row['category']} {row['tags']}".lower()
                # 优先要求每个残余关键词词组在正文/分类/标签中命中；若词组较长则回退到 FTS5 2-gram 交集
                if all(kw.lower() in haystack for kw in keywords):
                    filtered.append(row)
                elif fts_ids and int(row["id"]) in fts_ids:
                    # 至少命中半数以上 2-gram 字符，杜绝单字巧合误召回
                    joined_kw = "".join(keywords).lower()
                    overlap = sum(1 for ch in set(joined_kw) if ch in haystack)
                    if overlap >= max(1, (len(set(joined_kw)) + 1) // 2):
                        filtered.append(row)
            candidates = filtered

        total_count = len(candidates)
        exp_map = _sum_money(candidates, "expense")
        inc_map = _sum_money(candidates, "income")
        totals_by_currency = {
            c: {"expense": round(exp_map.get(c, 0.0), 2), "income": round(inc_map.get(c, 0.0), 2)}
            for c in _sorted_currencies(exp_map, inc_map)
        }
        primary_cur = next(iter(totals_by_currency), "CNY")
        total_expense = totals_by_currency.get(primary_cur, {}).get("expense", 0.0)
        total_income = totals_by_currency.get(primary_cur, {}).get("income", 0.0)
        net_amount = round(total_income - total_expense, 2)

        capped_limit = max(1, int(limit))
        sliced = candidates[:capped_limit]

        grouped_map: dict[str, list[dict[str, Any]]] = {}
        for r in sliced:
            grouped_map.setdefault(r["event_date"], []).append(r)

        by_date: list[dict[str, Any]] = []
        for day_iso in sorted(grouped_map.keys(), reverse=True):
            d_items = grouped_map[day_iso]
            d_exp = round(
                sum(
                    float(x["amount"] or 0.0)
                    for x in d_items
                    if x["direction"] == "expense" and x["amount"] is not None and normalize_currency(x.get("currency")) == primary_cur
                ),
                2,
            )
            d_inc = round(
                sum(
                    float(x["amount"] or 0.0)
                    for x in d_items
                    if x["direction"] == "income" and x["amount"] is not None and normalize_currency(x.get("currency")) == primary_cur
                ),
                2,
            )
            by_date.append(
                {
                    "date": day_iso,
                    "count": len(d_items),
                    "expense": d_exp,
                    "income": d_inc,
                    "items": d_items,
                }
            )

        formatted = self._format_query_result(
            target_drawer=target_drawer,
            range_label=range_label,
            keywords=keywords,
            total_count=total_count,
            total_expense=total_expense,
            total_income=total_income,
            net_amount=net_amount,
            by_date=by_date,
            lang=lang,
            totals_by_currency=totals_by_currency,
        )

        return {
            "ok": True,
            "query": query_text,
            "drawer": target_drawer,
            "start_date": s_iso,
            "end_date": e_iso,
            "range_label": range_label,
            "keywords": keywords,
            "count": total_count,
            "returned_count": len(sliced),
            "total_expense": total_expense,
            "total_income": total_income,
            "net_amount": net_amount,
            "currency": primary_cur,
            "totals_by_currency": totals_by_currency,
            "by_date": by_date,
            "items": sliced,
            "formatted": formatted,
        }

    @staticmethod
    def _format_query_result(
        *,
        target_drawer: str | None,
        range_label: str,
        keywords: list[str],
        total_count: int,
        total_expense: float,
        total_income: float,
        net_amount: float,
        by_date: list[dict[str, Any]],
        lang: str | None = None,
        totals_by_currency: dict[str, dict[str, float]] | None = None,
    ) -> str:
        en = (lang == "en") or (lang is None and get_lang() == "en")
        if totals_by_currency is None:
            totals_by_currency = {"CNY": {"expense": total_expense, "income": total_income}}
        exp_map = {c: float(v.get("expense", 0.0)) for c, v in totals_by_currency.items() if v.get("expense")}
        inc_map = {c: float(v.get("income", 0.0)) for c, v in totals_by_currency.items() if v.get("income")}
        base_cur = (_sorted_currencies(exp_map, inc_map) or ["CNY"])[0]
        exp_txt = _fmt_money_map(exp_map, base_cur)
        inc_txt = _fmt_money_map(inc_map, base_cur)
        net_s = _fmt_net_map(exp_map, inc_map)

        if en:
            label_en = {"ledger": "Ledger", "notes": "Notes", "ideas": "Ideas"}
            scope_title = (
                f"{label_en.get(target_drawer, target_drawer)}({target_drawer})" if target_drawer else "All drawers"
            )
            kw_title = f" keywords={'+'.join(keywords)}" if keywords else ""
        else:
            scope_title = f"{get_drawer_label(target_drawer)}({target_drawer})" if target_drawer else "全部抽屉"
            kw_title = f" 关键词={'+'.join(keywords)}" if keywords else ""
        time_title = f" [{range_label}]" if range_label else ""
        tag = "【Drawer search】" if en else "【抽屉检索】"

        if total_count == 0:
            tail = ": 0 matches." if en else "：0 条命中。"
            return f"{tag}{scope_title}{time_title}{kw_title}{tail}"

        has_money = target_drawer == "ledger" or bool(exp_map) or bool(inc_map)
        if has_money:
            if en:
                head = (
                    f"{tag}{scope_title}{time_title}{kw_title}: "
                    f"{total_count} entries | Spent {exp_txt} | Income {inc_txt} | Net {net_s}"
                )
            else:
                head = (
                    f"{tag}{scope_title}{time_title}{kw_title}："
                    f"共 {total_count} 笔 | 总支出 {exp_txt} | 总收入 {inc_txt} | 净额 {net_s}"
                )
        else:
            head = (
                f"{tag}{scope_title}{time_title}{kw_title}: {total_count} entries"
                if en
                else f"{tag}{scope_title}{time_title}{kw_title}：共 {total_count} 条"
            )

        out_lines = [head]
        include_drawer = target_drawer is None
        for day in by_date:
            if has_money:
                day_exp, day_inc = _sum_money(day["items"], "expense"), _sum_money(day["items"], "income")
                day_cur = (_sorted_currencies(day_exp, day_inc) or [base_cur])[0]
                d_exp = _fmt_money_map(day_exp, day_cur)
                d_inc = _fmt_money_map(day_inc, day_cur)
                if en:
                    out_lines.append(
                        f"  [{day['date']}] subtotal {day['count']} entries (spent {d_exp} / income {d_inc}):"
                    )
                else:
                    out_lines.append(f"  [{day['date']}] 小计 {day['count']} 笔（支 {d_exp} / 收 {d_inc}）：")
            else:
                out_lines.append(
                    f"  [{day['date']}] ({day['count']} entries):" if en else f"  [{day['date']}]（{day['count']} 条）："
                )
            for it in day["items"]:
                out_lines.append(f"    - {_format_entry_line(it, include_drawer=include_drawer)}")
        return "\n".join(out_lines)

    def compact_and_rollup(
        self,
        *,
        reference_date: date | datetime | str | None = None,
    ) -> dict[str, Any]:
        """扫描全部抽屉，重算月度流水归档与上层 `SUMMARY.md`（≤ 30 行），保持底层明细全保真、上层指针永精炼。"""
        ref = parse_reference_date(reference_date)
        cur_ym = ref.strftime("%Y-%m")
        with self._lock:
            drawer_rows = self._conn.execute(
                "SELECT DISTINCT drawer FROM drawer_entries ORDER BY drawer ASC"
            ).fetchall()
            active_drawers = [str(r["drawer"]) for r in drawer_rows]

            # 清理已无任何记录的幽灵指针
            if active_drawers:
                placeholders = ",".join("?" for _ in active_drawers)
                self._conn.execute(
                    f"DELETE FROM drawer_pointers WHERE drawer NOT IN ({placeholders})",
                    active_drawers,
                )
            else:
                self._conn.execute("DELETE FROM drawer_pointers")

            # 重建 FTS5 索引确保零漂移，并同步刷新各月归档与 SUMMARY.md
            self._conn.execute("DELETE FROM drawer_entries_fts")
            all_entries = self._conn.execute(
                "SELECT id, drawer, event_date, content, category, tags FROM drawer_entries ORDER BY id ASC"
            ).fetchall()
            for ent in all_entries:
                toks = tokenize_for_fts(
                    f"{ent['drawer']} {ent['event_date']} {ent['content']} {ent['category']} {ent['tags']}"
                )
                self._conn.execute(
                    "INSERT INTO drawer_entries_fts (entry_id, drawer, event_date, tokens) VALUES (?, ?, ?, ?)",
                    (int(ent["id"]), ent["drawer"], ent["event_date"], toks),
                )

            for dname in active_drawers:
                ym_rows = self._conn.execute(
                    "SELECT DISTINCT year_month FROM drawer_entries WHERE drawer = ? ORDER BY year_month DESC",
                    (dname,),
                ).fetchall()
                for yr in ym_rows:
                    self._render_month_markdown(dname, str(yr["year_month"]))
                self._refresh_drawer_summary_and_pointer(dname, reference_date=ref)

            self._conn.commit()
            pointers = self.list_drawers()

        return {
            "ok": True,
            "current_month": cur_ym,
            "drawers_count": len(pointers),
            "total_entries": sum(int(p["entry_count"] or 0) for p in pointers),
            "drawers": pointers,
        }

    def render_ram_pointer_block(
        self,
        *,
        max_lines: int = RAM_POINTER_MAX_LINES,
        reference_date: date | datetime | str | None = None,
    ) -> str:
        """生成挂载进冷启动或 `INDEX.md` 的极简硬盘抽屉指针树（硬上限 ≤ 12 行，绝不携带具体流水）。"""
        capped = max(2, min(RAM_POINTER_MAX_LINES, int(max_lines)))
        ref = parse_reference_date(reference_date)
        cur_ym = ref.strftime("%Y-%m")

        with self._lock:
            pointers = self.list_drawers()
            # 若跨入新自然月导致 cur_month 滞后，即时轻量重算当月账面
            for ptr in pointers:
                if ptr["cur_month"] != cur_ym:
                    self._refresh_drawer_summary_and_pointer(ptr["drawer"], reference_date=ref)
                    self._conn.commit()
            if any(p["cur_month"] != cur_ym for p in pointers):
                pointers = self.list_drawers()

        header = f"{POINTER_SECTION_HEADER}（`memory/drawers/`，流水勿塞内存，按需循迹检索）"
        if not pointers:
            return (
                f"{header}\n"
                "- 状态：已就绪（0 条记录）| 支持 `ledger`(记账) / `notes`(备忘) / `ideas`(灵感) 及动态抽屉："
                "`py -3 -m app.memory_tree query \"<时间或关键词>\"`"
            )

        lines = [header]
        body_slots = capped - 1
        has_overflow = len(pointers) > body_slots
        visible = pointers[: max(1, body_slots - 1)] if has_overflow else pointers[:body_slots]

        for p in visible:
            dname = p["drawer"]
            lbl = p["label"]
            cnt = int(p["entry_count"] or 0)
            span = (
                p["first_date"]
                if p["first_date"] == p["last_date"]
                else f"{p['first_date']}~{p['last_date']}"
            )
            exp = float(p["cur_month_expense"] or 0.0)
            inc = float(p["cur_month_income"] or 0.0)
            cur_cnt = int(p["cur_month_count"] or 0)
            rel_sum = p["summary_rel_path"] or f"memory/drawers/{dname}/SUMMARY.md"
            if dname == "ledger":
                stat = f"{cur_ym} 新增 {cur_cnt} 笔"
            elif exp > 0 or inc > 0:
                stat = f"{cur_ym} 支 ¥{exp:.2f} / 收 ¥{inc:.2f}"
            else:
                stat = f"{cur_ym} 新增 {cur_cnt} 条"
            lines.append(f"- `{dname}`（{lbl}）：共 {cnt} 条 [{span}] | {stat} → `{rel_sum}`")

        if has_overflow:
            rest = pointers[len(visible) :]
            rest_cnt = sum(int(x["entry_count"] or 0) for x in rest)
            rest_names = "/".join(x["drawer"] for x in rest[:3])
            if len(rest) > 3:
                rest_names += "…"
            lines.append(
                f"- 其余 {len(rest)} 个抽屉（{rest_names}，共 {rest_cnt} 条）→ `memory/drawers/*/SUMMARY.md`"
            )

        return "\n".join(lines[:capped])


_DEFAULT_ENGINE_LOCK = threading.Lock()
_DEFAULT_ENGINE: MemoryTreeEngine | None = None


def get_default_engine() -> MemoryTreeEngine:
    """获取进程级默认引擎实例（测试态自动隔离到独立临时目录）。"""
    global _DEFAULT_ENGINE
    with _DEFAULT_ENGINE_LOCK:
        if _DEFAULT_ENGINE is None or _DEFAULT_ENGINE._closed:
            _DEFAULT_ENGINE = MemoryTreeEngine()
        return _DEFAULT_ENGINE


def has_active_default_engine() -> bool:
    """检查当前进程是否已激活默认树引擎实例（或正式库文件已存在）。"""
    with _DEFAULT_ENGINE_LOCK:
        if _DEFAULT_ENGINE is not None and not _DEFAULT_ENGINE._closed:
            return True
    if _is_test_runtime():
        return False
    return DEFAULT_TREE_DB_PATH.exists()


def format_empty_pointer_block() -> str:
    """无抽屉数据时的零 I/O 静态指针块（2 行）。"""
    return (
        f"{POINTER_SECTION_HEADER}（`memory/drawers/`，流水勿塞内存，按需循迹检索）\n"
        "- 状态：已就绪（0 条记录）| 支持 `ledger`(记账) / `notes`(备忘) / `ideas`(灵感) 及动态抽屉："
        "`py -3 -m app.memory_tree query \"<时间或关键词>\"`"
    )


def reset_default_engine_for_tests() -> None:
    """仅供单测重置默认引擎实例，确保不同测试用例间内存/临时库完全洁净。"""
    global _DEFAULT_ENGINE
    with _DEFAULT_ENGINE_LOCK:
        if _DEFAULT_ENGINE is not None:
            _DEFAULT_ENGINE._cleanup_owned_tmp()
            _DEFAULT_ENGINE = None


def _resolve_engine(
    *,
    engine: MemoryTreeEngine | None = None,
    db_path: Path | str | None = None,
    drawers_dir: Path | str | None = None,
) -> tuple[MemoryTreeEngine, bool]:
    if engine is not None:
        return engine, False
    if db_path is not None or drawers_dir is not None:
        return MemoryTreeEngine(db_path=db_path, drawers_dir=drawers_dir), True
    return get_default_engine(), False


def record_entry(
    drawer: str,
    content: str,
    *,
    event_date: date | datetime | str | None = None,
    amount: float | int | str | None = None,
    direction: str = "expense",
    category: str = "",
    tags: str = "",
    reference_date: date | datetime | str | None = None,
    db_path: Path | str | None = None,
    drawers_dir: Path | str | None = None,
    engine: MemoryTreeEngine | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    """模块级快捷接口：写入一条动态抽屉记录并同步刷新月度归档与折叠摘要。"""
    eng, ephemeral = _resolve_engine(engine=engine, db_path=db_path, drawers_dir=drawers_dir)
    try:
        return eng.record_entry(
            drawer,
            content,
            event_date=event_date,
            amount=amount,
            direction=direction,
            category=category,
            tags=tags,
            reference_date=reference_date,
            currency=currency,
        )
    finally:
        if ephemeral:
            eng.close()


def query_drawer(
    query_text: str = "",
    *,
    drawer: str | None = None,
    date_hint: str | None = None,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    limit: int = 30,
    reference_date: date | datetime | str | None = None,
    db_path: Path | str | None = None,
    drawers_dir: Path | str | None = None,
    engine: MemoryTreeEngine | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    """模块级快捷接口：按自然时间词（前天/昨天/本月/上个月/yesterday/last week）+ 关键词精确检索抽屉流水与合计。"""
    eng, ephemeral = _resolve_engine(engine=engine, db_path=db_path, drawers_dir=drawers_dir)
    try:
        return eng.query_drawer(
            query_text,
            drawer=drawer,
            date_hint=date_hint,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            reference_date=reference_date,
            lang=lang,
        )
    finally:
        if ephemeral:
            eng.close()


def compact_and_rollup(
    *,
    reference_date: date | datetime | str | None = None,
    db_path: Path | str | None = None,
    drawers_dir: Path | str | None = None,
    engine: MemoryTreeEngine | None = None,
) -> dict[str, Any]:
    """模块级快捷接口：全抽屉定期向上折叠汇总（刷新各抽屉 `<YYYY-MM>.md`、`SUMMARY.md` 与根指针表）。"""
    eng, ephemeral = _resolve_engine(engine=engine, db_path=db_path, drawers_dir=drawers_dir)
    try:
        return eng.compact_and_rollup(reference_date=reference_date)
    finally:
        if ephemeral:
            eng.close()


def render_ram_pointer_block(
    *,
    max_lines: int = RAM_POINTER_MAX_LINES,
    reference_date: date | datetime | str | None = None,
    db_path: Path | str | None = None,
    drawers_dir: Path | str | None = None,
    engine: MemoryTreeEngine | None = None,
) -> str:
    """模块级快捷接口：生成极简硬盘抽屉指针树（严格 ≤ 12 行）。"""
    eng, ephemeral = _resolve_engine(engine=engine, db_path=db_path, drawers_dir=drawers_dir)
    try:
        return eng.render_ram_pointer_block(max_lines=max_lines, reference_date=reference_date)
    finally:
        if ephemeral:
            eng.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.memory_tree",
        description="Jarvis 混合式树状记忆引擎（内存指针 + 硬盘动态抽屉）CLI",
    )
    parser.add_argument("--db-path", default="", help="可选：指定 SQLite 库路径")
    parser.add_argument("--drawers-dir", default="", help="可选：指定抽屉根目录")
    parser.add_argument("--ref-date", default="", help="可选：基准日期 YYYY-MM-DD")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record", help="写入记账/备忘/灵感或任意动态抽屉")
    p_rec.add_argument("--drawer", "-d", default="notes", help="抽屉名（如 ledger / notes / ideas 或自定义名称）")
    p_rec.add_argument("content", help="记录正文（支持含自然日期与金额，如 '前天早饭包子 12.5'）")
    p_rec.add_argument("--date", default="", help="显式指定发生日期（如 YYYY-MM-DD 或 前天）")
    p_rec.add_argument("--amount", default="", help="显式指定金额")
    p_rec.add_argument("--direction", default="expense", choices=["expense", "income", "note"], help="收支方向")
    p_rec.add_argument("--category", default="", help="可选分类")
    p_rec.add_argument("--item", default="", help="消费主体原词")
    p_rec.add_argument("--concept", default="", help="跨商户的消费类型")
    p_rec.add_argument("--purpose", default="", help="已知的特定场景")
    p_rec.add_argument("--suggested-category", default="", help="未指定分类时的建议")
    p_rec.add_argument("--tags", default="", help="可选标签")
    p_rec.add_argument("--currency", default="", help="可选币种 CNY/USD/GBP（默认从正文推断）")
    p_rec.add_argument("--json", action="store_true", help="输出 JSON")

    p_qry = sub.add_parser("query", help="按自然时间与关键词循迹检索抽屉明细")
    p_qry.add_argument("query_text", nargs="?", default="", help="查询语句（如 '前天我的账'、'本月花了多少'）")
    p_qry.add_argument("--drawer", "-d", default="", help="限定抽屉名")
    p_qry.add_argument("--date-hint", default="", help="补充时间提示词")
    p_qry.add_argument("--start", default="", help="起始日期 YYYY-MM-DD")
    p_qry.add_argument("--end", default="", help="结束日期 YYYY-MM-DD")
    p_qry.add_argument("--limit", type=int, default=30, help="返回明细条数上限")
    p_qry.add_argument("--json", action="store_true", help="输出 JSON")

    p_report = sub.add_parser("report", help="月度或年度收支汇总")
    p_report.add_argument("period", help="YYYY-MM 或 YYYY")
    p_report.add_argument("--json", action="store_true")

    p_cmp = sub.add_parser("compact", help="扫描全部抽屉并向上折叠刷新 SUMMARY.md 与根指针")
    p_cmp.add_argument("--json", action="store_true", help="输出 JSON")

    p_ptr = sub.add_parser("pointers", help="输出极简 RAM 抽屉指针树（≤ 12 行）")
    p_ptr.add_argument("--max-lines", type=int, default=RAM_POINTER_MAX_LINES, help="最大行数（上限 12）")

    p_ls = sub.add_parser("drawers", help="列出当前全部抽屉指针元数据")
    p_ls.add_argument("--json", action="store_true", help="输出 JSON")

    args = parser.parse_args(argv)
    db_arg = Path(args.db_path) if args.db_path else None
    dir_arg = Path(args.drawers_dir) if args.drawers_dir else None
    ref_arg = args.ref_date or None

    eng, ephemeral = _resolve_engine(db_path=db_arg, drawers_dir=dir_arg)
    try:
        if args.cmd == "record":
            from app.ledger_habits import Features, noun
            short = os.environ.get("JARVIS_LEDGER_SHORT_ITEM", "")
            item = noun(short or args.item)
            if not short and item not in args.content.casefold():
                item = ""
            res = eng.record_entry(
                args.drawer,
                args.content,
                event_date=args.date or None,
                amount=args.amount if args.amount != "" else None,
                direction=args.direction,
                category=args.category,
                tags=args.tags,
                reference_date=ref_arg,
                currency=args.currency or None,
                features=Features(item, args.concept, args.purpose, bool(short),
                                  suggested=redact_secrets(args.suggested_category)),
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                amt_part = ""
                if res["amount"] is not None and res["direction"] in ("expense", "income"):
                    sg = "+" if res["direction"] == "income" else "-"
                    amt_part = f" | {sg}{currency_symbol(res.get('currency'))}{res['amount']:.2f}"
                print(f"已记入 [{res['drawer']}/{res['label']}] {res['event_date']}{amt_part}：{res['content']}")
            return 0

        if args.cmd == "query":
            res = eng.query_drawer(
                args.query_text,
                drawer=args.drawer or None,
                date_hint=args.date_hint or None,
                start_date=args.start or None,
                end_date=args.end or None,
                limit=args.limit,
                reference_date=ref_arg,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(res["formatted"])
            return 0

        if args.cmd == "report":
            from app.personal_ledger import describe, report
            result = report(eng, args.period)
            result.pop("entries")
            result.update(unit="integer cents (100 = 1 major unit)", formatted=describe(result))
            print(json.dumps(result, ensure_ascii=False) if args.json else result["formatted"])
            return 0

        if args.cmd == "compact":
            res = eng.compact_and_rollup(reference_date=ref_arg)
            if args.json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(
                    f"memory_tree compact ok: drawers={res['drawers_count']} entries={res['total_entries']} month={res['current_month']}"
                )
            return 0

        if args.cmd == "pointers":
            print(eng.render_ram_pointer_block(max_lines=args.max_lines, reference_date=ref_arg))
            return 0

        if args.cmd == "drawers":
            items = eng.list_drawers()
            if args.json:
                print(json.dumps(items, ensure_ascii=False))
            else:
                if not items:
                    print("暂无活跃抽屉。")
                for it in items:
                    print(
                        f"- {it['drawer']} ({it['label']}): {it['entry_count']} 条 [{it['first_date']}~{it['last_date']}] -> {it['summary_rel_path']}"
                    )
            return 0
    finally:
        if ephemeral:
            eng.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
