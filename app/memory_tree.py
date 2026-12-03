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
import calendar
from datetime import date, datetime, timedelta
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

_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_WEEKDAY_MAP = {
    "一": 0,
    "1": 0,
    "二": 1,
    "2": 1,
    "三": 2,
    "3": 2,
    "四": 3,
    "4": 3,
    "五": 4,
    "5": 4,
    "六": 5,
    "6": 5,
    "日": 6,
    "天": 6,
    "7": 6,
}

_ISO_DATE_RE = re.compile(
    r"(?<!\d)(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*(?:[-/.月]\s*(\d{1,2})\s*[日号]?)?(?!\d)"
)
_FULL_DATE_RE = re.compile(
    r"(?<!\d)(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?(?!\d)"
)
_MONTH_ONLY_YEAR_RE = re.compile(r"(?<!\d)(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*月?(?![\d日号-])")
_MONTH_DAY_RE = re.compile(
    r"(?<!\d)(\d{1,2}|[一二三四五六七八九十]{1,3})\s*月\s*(\d{1,2}|[一二三四五六七八九十]{1,3})\s*[日号]?"
)
_MONTH_ONLY_CN_RE = re.compile(
    r"(?<!\d)(\d{1,2}|[一二三四五六七八九十]{1,2})\s*月份?(?!\s*(?:\d|[一二三四五六七八九十])+\s*[日号])"
)
_WEEKDAY_EXPR_RE = re.compile(
    r"(上上周|上周|上星期|上礼拜|这周|本周|这星期|本星期|下周|下星期|周|星期|礼拜)([一二三四五六日天1-7])"
)
_DAYS_AGO_RE = re.compile(r"(\d{1,3}|[一二两三四五六七八九十]{1,3})\s*天前")
_RECENT_DAYS_RE = re.compile(r"(?:近|最近|过去)\s*(\d{1,3}|[一二两三四五六七八九十]{1,3})\s*天")
_SPAN_SPLIT_RE = re.compile(r"^\s*(.+?)\s*(?:到|至|~|～|—|--)\s*(.+?)\s*$")

_INCOME_HINT_RE = re.compile(
    r"(?:进账|收入|到账|入账|回血|收款|工资|薪资|薪水|奖金|红包|退款|退回|报销到账|赚了|收了|闲置出|卖出|分红|稿费|接单收入)"
)
_EXPENSE_HINT_RE = re.compile(
    r"(?:花了|支出|消费|付了|付款|买了|扣款|扣费|充值|续费|交了|买菜|早饭|早餐|午饭|午餐|晚饭|晚餐|夜宵|外卖|打车|地铁)"
)

_SIGNED_AMOUNT_RE = re.compile(
    r"(?<![a-zA-Z0-9_])([+＋\-－])\s*(\d+(?:\.\d{1,2})?)\s*(?:元|块钱?|块|刀|rmb|RMB|¥|￥)?"
)
_CURRENCY_PREFIX_RE = re.compile(r"(?:¥|￥|RMB|rmb)\s*(\d+(?:\.\d{1,2})?)")
_CURRENCY_SUFFIX_RE = re.compile(r"(?<![a-zA-Z0-9_.])(\d+(?:\.\d{1,2})?)\s*(?:元|块钱?|块|毛|刀|rmb|RMB)")
_BARE_AMOUNT_RE = re.compile(
    r"(?<![a-zA-Z0-9_.\-])(\d+(?:\.\d{1,2})?)"
    r"(?!\s*(?:个|只|杯|碗|份|包|瓶|本|张|件|次|趟|天|月|年|日|号|周|点|时|分|秒|楼|层|折|%|[a-zA-Z]))"
)

_LEDGER_QUERY_HINT_RE = re.compile(
    r"(?:账单|账本|账目|记账|我的账|的账|查账|算账|花了|花费|花销|开销|支出|收入|进账|收支|消费|多少钱|报销|流水|ledger"
    r"|(?i:\bexpenses?\b|\bspent\b|\bspend(?:ing)?\b|\bincome\b|\bbills?\b|\bhow\s+much\b|\bearned\b|\bsalary\b))"
)
_IDEAS_QUERY_HINT_RE = re.compile(r"(?:灵感|点子|脑洞|新想法|创意|(?i:\bideas?\b))")
_NOTES_QUERY_HINT_RE = re.compile(r"(?:备忘录?|随手记|随手备忘|笔记|记了什么|记的什么|memo|notes?|(?i:\bmemos?\b|\bnotes?\b))")

# ---- 英文自然日期 / 多币种账本 ------------------------------------------------
_EN_NUM_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
_EN_NUM_BODY = r"\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten"
_EN_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_EN_WEEKDAYS = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}
_EN_MONTH_DAY_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:\s*,?\s*(20\d{2})\b)?",
    re.IGNORECASE,
)
_EN_DBY_RE = re.compile(r"\b(?:the\s+)?day\s+before\s+yesterday\b", re.IGNORECASE)
_EN_DAT_RE = re.compile(r"\b(?:the\s+)?day\s+after\s+tomorrow\b", re.IGNORECASE)
_EN_YESTERDAY_RE = re.compile(r"\b(?:yesterday|last\s+night)\b", re.IGNORECASE)
_EN_TODAY_RE = re.compile(r"\b(?:today|tonight|this\s+(?:morning|afternoon|evening))\b", re.IGNORECASE)
_EN_TOMORROW_RE = re.compile(r"\btomorrow\b", re.IGNORECASE)
_EN_DAYS_AGO_RE = re.compile(r"\b(" + _EN_NUM_BODY + r")\s+days?\s+ago\b", re.IGNORECASE)
_EN_WEEKDAY_FULL_RE = re.compile(
    r"\b(?:(last|this|next|on)\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.IGNORECASE
)
_EN_WEEKDAY_SHORT_RE = re.compile(
    r"\b(last|this|next)\s+(mon|tues?|wed|thu(?:rs?)?|fri|sat|sun)\b", re.IGNORECASE
)
_EN_RECENT_DAYS_RE = re.compile(r"\b(?:past|last)\s+(" + _EN_NUM_BODY + r")\s+days?\b", re.IGNORECASE)
_SPAN_SPLIT_EN_RE = re.compile(
    r"^\s*(?:.*?\bfrom\s+)?(.+?)\s+(?:to|until|through|thru)\s+(.+?)\s*$", re.IGNORECASE
)

_EN_INCOME_RE = re.compile(
    r"\b(?:earned|earn|income|salary|bonus|refund(?:ed)?|reimbursed|received|got\s+paid|payout|sold)\b",
    re.IGNORECASE,
)
_EN_EXPENSE_RE = re.compile(
    r"\b(?:spent|spend|paid|bought|cost|costs|charged|lunch|dinner|coffee|taxi|groceries|rent|subscription|breakfast)\b",
    re.IGNORECASE,
)
_EN_GOT_PAID_RE = re.compile(r"\bgot\s+paid\b", re.IGNORECASE)
_CURRENCY_SYMBOLS: dict[str, str] = {"CNY": "¥", "USD": "$", "GBP": "£"}
_MONEY_NUM = r"(\d+(?:\.\d{1,2})?)"
_MONEY_PREFIX_RE = re.compile(r"(?<![a-zA-Z])(US\$|\$|USD|GBP|£|CNY|RMB|¥|￥)\s*" + _MONEY_NUM, re.IGNORECASE)
_MONEY_SUFFIX_RE = re.compile(
    r"(?<![a-zA-Z0-9_.])" + _MONEY_NUM
    + r"\s*(元|块钱?|块|毛|刀|USD|GBP|CNY|RMB|dollars?|bucks?|pounds?|quid)(?![a-zA-Z])",
    re.IGNORECASE,
)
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


def _cn_num_to_int(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        tens = 1 if parts[0] == "" else _CN_DIGITS.get(parts[0])
        ones = 0 if parts[1] == "" else _CN_DIGITS.get(parts[1])
        if tens is not None and ones is not None:
            return tens * 10 + ones
        return None
    val = 0
    for ch in s:
        d = _CN_DIGITS.get(ch)
        if d is None:
            return None
        val = val * 10 + d
    return val


def parse_reference_date(reference_date: date | datetime | str | None = None) -> date:
    """解析基准日期（默认今日，单测可显式注入以保证时间寻址 100% 确定性）。"""
    if reference_date is None:
        return date.today()
    if isinstance(reference_date, datetime):
        return reference_date.date()
    if isinstance(reference_date, date):
        return reference_date
    s = str(reference_date).strip()
    m = _FULL_DATE_RE.search(s)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return date.fromisoformat(s[:10])


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _shift_months(year: int, month: int, delta: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) + delta
    return total // 12, (total % 12) + 1


def _currency_of_token(token: str) -> str:
    t = (token or "").strip().lower()
    if t in ("us$", "$", "usd") or t.startswith(("dollar", "buck")):
        return "USD"
    if t in ("£", "gbp", "quid") or t.startswith("pound"):
        return "GBP"
    return "CNY"


def normalize_currency(currency: str | None, default: str = "CNY") -> str:
    c = (currency or "").strip().upper()
    if c in _CURRENCY_SYMBOLS:
        return c
    if c in ("RMB", "¥", "￥", "元"):
        return "CNY"
    if c in ("$", "US$", "DOLLAR", "DOLLARS"):
        return "USD"
    if c in ("£", "POUND", "POUNDS"):
        return "GBP"
    return default


def currency_symbol(currency: str | None) -> str:
    return _CURRENCY_SYMBOLS.get(normalize_currency(currency), "¥")


def _detect_currency_any(text: str) -> str | None:
    hits = [(m.start(), m.group(1)) for m in _MONEY_PREFIX_RE.finditer(text or "")]
    hits += [(m.start(), m.group(2)) for m in _MONEY_SUFFIX_RE.finditer(text or "")]
    if not hits:
        return None
    hits.sort()
    return _currency_of_token(hits[-1][1])


def _en_int(token: str) -> int | None:
    t = (token or "").strip().lower()
    if t.isdigit():
        return int(t)
    return _EN_NUM_WORDS.get(t)


def _match_english_date(s: str, ref: date) -> tuple[date | None, str]:
    """英文相对/绝对日期表达（today / yesterday / 3 days ago / last monday / Nov 28th ...）。"""
    m = _EN_MONTH_DAY_RE.search(s)
    if m:
        mo = _EN_MONTHS.get(m.group(1).lower()[:3])
        da = int(m.group(2))
        if mo and 1 <= da <= 31:
            if m.group(3):
                cand = _safe_date(int(m.group(3)), mo, da)
            else:
                cand = _safe_date(ref.year, mo, da)
                if cand is None:
                    cand = _safe_date(ref.year - 1, mo, da)
                elif (cand - ref).days > 60:
                    prev = _safe_date(ref.year - 1, mo, da)
                    if prev is not None:
                        cand = prev
            if cand is not None:
                return cand, m.group(0)
    for pat, offset in (
        (_EN_DBY_RE, -2),
        (_EN_DAT_RE, 2),
        (_EN_YESTERDAY_RE, -1),
        (_EN_TODAY_RE, 0),
        (_EN_TOMORROW_RE, 1),
    ):
        m = pat.search(s)
        if m:
            return ref + timedelta(days=offset), m.group(0)
    m = _EN_DAYS_AGO_RE.search(s)
    if m:
        n = _en_int(m.group(1))
        if n is not None and 0 <= n <= 3650:
            return ref - timedelta(days=n), m.group(0)
    monday = ref - timedelta(days=ref.weekday())
    m = _EN_WEEKDAY_FULL_RE.search(s)
    short = False
    if not m:
        m = _EN_WEEKDAY_SHORT_RE.search(s)
        short = m is not None
    if m:
        if short:
            prefix, name = (m.group(1) or "").lower(), m.group(2).lower()
        else:
            prefix, name = (m.group(1) or "").lower(), m.group(2).lower()
        idx = _EN_WEEKDAYS[name[:3]]
        if prefix == "last":
            target = monday - timedelta(days=7) + timedelta(days=idx)
        elif prefix == "this":
            target = monday + timedelta(days=idx)
        elif prefix == "next":
            target = monday + timedelta(days=7) + timedelta(days=idx)
        else:
            target = monday + timedelta(days=idx)
            if target > ref:
                target -= timedelta(days=7)
        return target, m.group(0)
    return None, ""


def _match_single_date_in_text(text: str, ref: date) -> tuple[date | None, str]:
    """在自然语言文本中提取单日日期表达，返回 (date_obj, matched_substring)。"""
    s = (text or "").strip()
    if not s:
        return None, ""

    # 1. 完整年月日：2026-11-30 / 2026年11月30日
    m_full = _FULL_DATE_RE.search(s)
    if m_full:
        dt = _safe_date(int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3)))
        if dt is not None:
            return dt, m_full.group(0)

    # 2. 相对偏移词（长词优先，避免“大前天”被“前天”截断）
    rel_phrases: tuple[tuple[str, int], ...] = (
        ("大前天", -3),
        ("大后天", 3),
        ("前天", -2),
        ("昨天", -1),
        ("昨日", -1),
        ("昨晚", -1),
        ("昨早", -1),
        ("昨儿", -1),
        ("今天", 0),
        ("今日", 0),
        ("今早", 0),
        ("今晚", 0),
        ("刚才", 0),
        ("刚刚", 0),
        ("后天", 2),
        ("明天", 1),
        ("明日", 1),
    )
    for phrase, offset in rel_phrases:
        if phrase in s:
            return ref + timedelta(days=offset), phrase

    # 3. N 天前（如“3天前”、“三天前”）
    m_ago = _DAYS_AGO_RE.search(s)
    if m_ago:
        n = _cn_num_to_int(m_ago.group(1))
        if n is not None and 0 <= n <= 3650:
            return ref - timedelta(days=n), m_ago.group(0)

    # 4. 星期表达（如“上周三”、“本周一”、“周五”）
    m_wk = _WEEKDAY_EXPR_RE.search(s)
    if m_wk:
        prefix, wk_char = m_wk.group(1), m_wk.group(2)
        idx = _WEEKDAY_MAP[wk_char]
        monday = ref - timedelta(days=ref.weekday())
        if prefix == "上上周":
            target = monday - timedelta(days=14) + timedelta(days=idx)
        elif prefix in ("上周", "上星期", "上礼拜"):
            target = monday - timedelta(days=7) + timedelta(days=idx)
        elif prefix in ("下周", "下星期"):
            target = monday + timedelta(days=7) + timedelta(days=idx)
        elif prefix in ("这周", "本周", "这星期", "本星期"):
            target = monday + timedelta(days=idx)
        else:
            target = monday + timedelta(days=idx)
            if target > ref:
                target -= timedelta(days=7)
        return target, m_wk.group(0)

    # 5. 月日表达（仅匹配显式带“月”字的表达如“11月28号”，绝不误伤“12.5”金额小数！）
    m_md = _MONTH_DAY_RE.search(s)
    if m_md:
        mo = _cn_num_to_int(m_md.group(1))
        da = _cn_num_to_int(m_md.group(2))
        if mo is not None and da is not None and 1 <= mo <= 12 and 1 <= da <= 31:
            cand = _safe_date(ref.year, mo, da)
            if cand is None:
                cand = _safe_date(ref.year - 1, mo, da)
            elif (cand - ref).days > 60:
                prev_cand = _safe_date(ref.year - 1, mo, da)
                if prev_cand is not None:
                    cand = prev_cand
            if cand is not None:
                return cand, m_md.group(0)

    # 6. 英文自然日期（与中文规则并行生效）
    if re.search(r"[A-Za-z]", s):
        return _match_english_date(s, ref)

    return None, ""


def resolve_event_date(
    content: str = "",
    *,
    event_date: date | datetime | str | None = None,
    reference_date: date | datetime | str | None = None,
) -> tuple[str, str]:
    """解析单条记录归属日期，返回 `(YYYY-MM-DD, matched_date_token)`。"""
    ref = parse_reference_date(reference_date)
    if event_date is not None:
        if isinstance(event_date, datetime):
            return event_date.date().isoformat(), ""
        if isinstance(event_date, date):
            return event_date.isoformat(), ""
        ev_str = str(event_date).strip()
        if ev_str:
            dt, tok = _match_single_date_in_text(ev_str, ref)
            if dt is not None:
                return dt.isoformat(), tok
            return parse_reference_date(ev_str).isoformat(), ev_str

    dt, tok = _match_single_date_in_text(content, ref)
    if dt is not None:
        return dt.isoformat(), tok
    return ref.isoformat(), ""


def resolve_date_range(
    query_text: str = "",
    *,
    date_hint: str | None = None,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    reference_date: date | datetime | str | None = None,
) -> tuple[str | None, str | None, str, list[str]]:
    """把口语时间表达确定性映射为 `[start_iso, end_iso]`，返回 `(start_iso, end_iso, label, matched_tokens)`。"""
    ref = parse_reference_date(reference_date)
    matched_tokens: list[str] = []

    if start_date is not None or end_date is not None:
        s_iso = resolve_event_date(event_date=start_date, reference_date=ref)[0] if start_date else None
        e_iso = resolve_event_date(event_date=end_date, reference_date=ref)[0] if end_date else None
        if s_iso and not e_iso:
            e_iso = ref.isoformat()
        elif e_iso and not s_iso:
            s_iso = e_iso
        if s_iso and e_iso and s_iso > e_iso:
            s_iso, e_iso = e_iso, s_iso
        lbl = s_iso if s_iso == e_iso else f"{s_iso}~{e_iso}"
        return s_iso, e_iso, lbl or "", matched_tokens

    combined = f"{date_hint or ''} {query_text or ''}".strip()
    if not combined:
        return None, None, "", matched_tokens

    # 1. 显式起止跨度（如“前天到今天”、“11月1号至11月15号”）
    for candidate_src in ([date_hint.strip()] if date_hint else []) + [combined]:
        m_span = _SPAN_SPLIT_RE.match(candidate_src)
        if m_span:
            left_dt, left_tok = _match_single_date_in_text(m_span.group(1), ref)
            right_dt, right_tok = _match_single_date_in_text(m_span.group(2), ref)
            if left_dt is not None and right_dt is not None:
                if left_dt > right_dt:
                    left_dt, right_dt = right_dt, left_dt
                matched_tokens.extend([t for t in (left_tok, right_tok, "到", "至") if t])
                s_iso, e_iso = left_dt.isoformat(), right_dt.isoformat()
                return s_iso, e_iso, (s_iso if s_iso == e_iso else f"{s_iso}~{e_iso}"), matched_tokens

    # 1b. 英文起止跨度（from X to Y / X to Y，两侧均可解析为单日才生效）
    if re.search(r"[A-Za-z]", combined):
        for candidate_src in ([date_hint.strip()] if date_hint else []) + [combined]:
            m_span_en = _SPAN_SPLIT_EN_RE.match(candidate_src)
            if m_span_en:
                left_dt, left_tok = _match_single_date_in_text(m_span_en.group(1), ref)
                right_dt, right_tok = _match_single_date_in_text(m_span_en.group(2), ref)
                if left_dt is not None and right_dt is not None:
                    if left_dt > right_dt:
                        left_dt, right_dt = right_dt, left_dt
                    matched_tokens.extend([t for t in (left_tok, right_tok, "from", "to") if t])
                    s_iso, e_iso = left_dt.isoformat(), right_dt.isoformat()
                    return s_iso, e_iso, (s_iso if s_iso == e_iso else f"{s_iso}~{e_iso}"), matched_tokens

        m_recent_en = _EN_RECENT_DAYS_RE.search(combined)
        if m_recent_en:
            n_en = _en_int(m_recent_en.group(1))
            if n_en is not None and n_en >= 1:
                s_dt = ref - timedelta(days=max(0, n_en - 1))
                matched_tokens.append(m_recent_en.group(0))
                return s_dt.isoformat(), ref.isoformat(), f"{s_dt.isoformat()}~{ref.isoformat()}", matched_tokens

    # 2. 近 N 天 / 近一周 / 近半月 / 近一个月
    m_recent = _RECENT_DAYS_RE.search(combined)
    if m_recent:
        n = _cn_num_to_int(m_recent.group(1))
        if n is not None and n >= 1:
            s_dt = ref - timedelta(days=max(0, n - 1))
            matched_tokens.append(m_recent.group(0))
            return s_dt.isoformat(), ref.isoformat(), f"{s_dt.isoformat()}~{ref.isoformat()}", matched_tokens

    for phrase, span_days in (
        ("近一周", 7),
        ("最近一周", 7),
        ("过去一周", 7),
        ("近半个月", 15),
        ("最近半个月", 15),
        ("近半月", 15),
        ("近一个月", 30),
        ("最近一个月", 30),
    ):
        if phrase in combined:
            s_dt = ref - timedelta(days=span_days - 1)
            matched_tokens.append(phrase)
            return s_dt.isoformat(), ref.isoformat(), f"{s_dt.isoformat()}~{ref.isoformat()}", matched_tokens

    # 3. 单日表达优先于整周/整月（防止“上周三”被“上周”截胡，“11月28号”被“11月”截胡）
    single_dt, single_tok = _match_single_date_in_text(combined, ref)
    if single_dt is not None:
        matched_tokens.append(single_tok)
        d_iso = single_dt.isoformat()
        return d_iso, d_iso, d_iso, matched_tokens

    # 4. 月份区间：本月 / 上个月 / 上上个月 / YYYY年MM月 / MM月
    for phrase, m_delta in (
        ("上上个月", -2),
        ("前个月", -2),
        ("上个月", -1),
        ("上月", -1),
        ("这个月", 0),
        ("本月", 0),
        ("当月", 0),
        ("下个月", 1),
        ("下月", 1),
    ):
        if phrase in combined:
            y, m = _shift_months(ref.year, ref.month, m_delta)
            s_dt, e_dt = _month_bounds(y, m)
            matched_tokens.append(phrase)
            return s_dt.isoformat(), e_dt.isoformat(), f"{y:04d}-{m:02d}", matched_tokens

    for pat_en, m_delta_en in (
        (re.compile(r"\blast\s+month\b", re.IGNORECASE), -1),
        (re.compile(r"\bthis\s+month\b", re.IGNORECASE), 0),
        (re.compile(r"\bnext\s+month\b", re.IGNORECASE), 1),
    ):
        mm_en = pat_en.search(combined)
        if mm_en:
            y, m = _shift_months(ref.year, ref.month, m_delta_en)
            s_dt, e_dt = _month_bounds(y, m)
            matched_tokens.append(mm_en.group(0))
            return s_dt.isoformat(), e_dt.isoformat(), f"{y:04d}-{m:02d}", matched_tokens

    m_ym = _MONTH_ONLY_YEAR_RE.search(combined)
    if m_ym:
        y, m = int(m_ym.group(1)), int(m_ym.group(2))
        if 1 <= m <= 12:
            s_dt, e_dt = _month_bounds(y, m)
            matched_tokens.append(m_ym.group(0))
            return s_dt.isoformat(), e_dt.isoformat(), f"{y:04d}-{m:02d}", matched_tokens

    m_m_only = _MONTH_ONLY_CN_RE.search(combined)
    if m_m_only:
        m_val = _cn_num_to_int(m_m_only.group(1))
        if m_val is not None and 1 <= m_val <= 12:
            y_val = ref.year - 1 if m_val > ref.month + 2 else ref.year
            s_dt, e_dt = _month_bounds(y_val, m_val)
            matched_tokens.append(m_m_only.group(0))
            return s_dt.isoformat(), e_dt.isoformat(), f"{y_val:04d}-{m_val:02d}", matched_tokens

    # 5. 整周区间：本周 / 上周
    monday = ref - timedelta(days=ref.weekday())
    for phrase in ("上上周",):
        if phrase in combined:
            s_dt = monday - timedelta(days=14)
            e_dt = s_dt + timedelta(days=6)
            matched_tokens.append(phrase)
            return s_dt.isoformat(), e_dt.isoformat(), f"{s_dt.isoformat()}~{e_dt.isoformat()}", matched_tokens

    for phrase in ("上周", "上星期", "上礼拜"):
        if phrase in combined:
            s_dt = monday - timedelta(days=7)
            e_dt = monday - timedelta(days=1)
            matched_tokens.append(phrase)
            return s_dt.isoformat(), e_dt.isoformat(), f"{s_dt.isoformat()}~{e_dt.isoformat()}", matched_tokens

    for phrase in ("本周", "这周", "这星期", "本星期"):
        if phrase in combined:
            s_dt = monday
            e_dt = monday + timedelta(days=6)
            matched_tokens.append(phrase)
            return s_dt.isoformat(), e_dt.isoformat(), f"{s_dt.isoformat()}~{e_dt.isoformat()}", matched_tokens

    mw_last = re.search(r"\blast\s+week\b", combined, re.IGNORECASE)
    if mw_last:
        s_dt = monday - timedelta(days=7)
        e_dt = monday - timedelta(days=1)
        matched_tokens.append(mw_last.group(0))
        return s_dt.isoformat(), e_dt.isoformat(), f"{s_dt.isoformat()}~{e_dt.isoformat()}", matched_tokens
    mw_this = re.search(r"\bthis\s+week\b", combined, re.IGNORECASE)
    if mw_this:
        s_dt = monday
        e_dt = monday + timedelta(days=6)
        matched_tokens.append(mw_this.group(0))
        return s_dt.isoformat(), e_dt.isoformat(), f"{s_dt.isoformat()}~{e_dt.isoformat()}", matched_tokens

    # 6. 年度区间：今年 / 去年
    for phrase, y_delta in (("今年", 0), ("本年", 0), ("去年", -1)):
        if phrase in combined:
            y_val = ref.year + y_delta
            s_iso, e_iso = f"{y_val:04d}-01-01", f"{y_val:04d}-12-31"
            matched_tokens.append(phrase)
            return s_iso, e_iso, f"{y_val:04d}", matched_tokens

    for pat_y, y_delta_en in (
        (re.compile(r"\bthis\s+year\b", re.IGNORECASE), 0),
        (re.compile(r"\blast\s+year\b", re.IGNORECASE), -1),
    ):
        my_en = pat_y.search(combined)
        if my_en:
            y_val = ref.year + y_delta_en
            matched_tokens.append(my_en.group(0))
            return f"{y_val:04d}-01-01", f"{y_val:04d}-12-31", f"{y_val:04d}", matched_tokens

    return None, None, "", matched_tokens


def extract_ledger_money(
    content: str,
    *,
    matched_date_token: str = "",
    default_direction: str = "expense",
) -> tuple[float | None, str, str]:
    """提取 `(金额, 收支方向, 币种)`；币种支持 CNY（¥/￥/元/块/RMB）、USD（$/dollars/bucks）、GBP（£/pounds/quid）。"""
    masked = content or ""
    if matched_date_token:
        masked = masked.replace(matched_date_token, " ")
    masked = _FULL_DATE_RE.sub(" ", masked)
    masked = _MONTH_DAY_RE.sub(" ", masked)
    masked = _DAYS_AGO_RE.sub(" ", masked)
    masked = _WEEKDAY_EXPR_RE.sub(" ", masked)
    masked = _EN_MONTH_DAY_RE.sub(" ", masked)
    masked = _EN_DAYS_AGO_RE.sub(" ", masked)

    norm_default = "income" if str(default_direction).lower() in ("income", "in", "收入", "进账") else "expense"

    en_expense_text = _EN_GOT_PAID_RE.sub(" ", masked)
    has_income_kw = bool(_INCOME_HINT_RE.search(masked)) or bool(_EN_INCOME_RE.search(masked))
    has_expense_kw = bool(_EXPENSE_HINT_RE.search(masked)) or bool(_EN_EXPENSE_RE.search(en_expense_text))
    semantic_dir = norm_default
    if has_income_kw and not has_expense_kw:
        semantic_dir = "income"
    elif has_expense_kw and not has_income_kw:
        semantic_dir = "expense"

    # 1. 显式带正负号金额（如 "+99"、"-12.5"）
    signed_hits = list(_SIGNED_AMOUNT_RE.finditer(masked))
    if signed_hits:
        last = signed_hits[-1]
        sign_ch, val_str = last.group(1), last.group(2)
        amt = round(float(val_str), 2)
        direction = "income" if sign_ch in ("+", "＋") else "expense"
        return amt, direction, _detect_currency_any(masked) or "CNY"

    # 2. 显式带货币符号或单位（如 "¥29.9"、"12.5元"、"$18.5"、"4.5 usd"、"£32"）
    money_hits: list[tuple[int, str, str]] = []
    for m in _MONEY_PREFIX_RE.finditer(masked):
        money_hits.append((m.start(), m.group(2), m.group(1)))
    for m in _MONEY_SUFFIX_RE.finditer(masked):
        money_hits.append((m.start(), m.group(1), m.group(2)))
    if money_hits:
        money_hits.sort(key=lambda x: x[0])
        _, amt_s, cur_tok = money_hits[-1]
        return round(float(amt_s), 2), semantic_dir, _currency_of_token(cur_tok)

    # 3. 裸数值（跳过“2个包子”等量词修饰，取末尾价格数字，如“早饭包子 12.5”）
    bare_hits = list(_BARE_AMOUNT_RE.finditer(masked))
    if bare_hits:
        amt = round(float(bare_hits[-1].group(1)), 2)
        return amt, semantic_dir, "CNY"

    return None, semantic_dir, "CNY"


def extract_ledger_amount_and_direction(
    content: str,
    *,
    matched_date_token: str = "",
    default_direction: str = "expense",
) -> tuple[float | None, str]:
    """从记账口语中提取金额与收支方向（自动屏蔽日期数字与数量量词，识别 `+99` / 进账语义）。"""
    amt, direction, _cur = extract_ledger_money(
        content,
        matched_date_token=matched_date_token,
        default_direction=default_direction,
    )
    return amt, direction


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


def _sum_money(items: list[dict[str, Any]], direction: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for it in items:
        amt = it.get("amount")
        if amt is None or it.get("direction") != direction:
            continue
        cur = normalize_currency(it.get("currency"))
        out[cur] = out.get(cur, 0.0) + float(amt)
    return out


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
                COALESCE(SUM(CASE WHEN direction = 'expense' AND amount IS NOT NULL AND currency = 'CNY' THEN amount ELSE 0 END), 0.0) AS exp,
                COALESCE(SUM(CASE WHEN direction = 'income' AND amount IS NOT NULL AND currency = 'CNY' THEN amount ELSE 0 END), 0.0) AS inc,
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
            lines.append(f"- 本月 {cur_cnt} 笔 | 支出 ¥{cur_exp:.2f} | 收入 ¥{cur_inc:.2f} | 净额 {net_s}")
        else:
            lines.append(f"- 本月新增 {cur_cnt} 条（明细见 `{cur_ym}.md`）")

        lines.extend(["", "## 近 5 条最新记录"])
        for rr in recent_rows:
            one_line = re.sub(r"\s+", " ", _format_entry_line(dict(rr))).strip()
            if len(one_line) > 76:
                one_line = one_line[:73] + "..."
            lines.append(f"- [{rr['event_date']}] {one_line}")

        lines.extend(["", "## 月度折叠总账"])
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
            amt_val = round(abs(float(amt_str.lstrip("+＋-－"))), 2)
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

        final_cur = final_cur or "CNY"
        clean_cat = redact_secrets((category or "").strip())
        clean_tags = redact_secrets((tags or "").strip())
        uid = uuid.uuid4().hex[:12]
        now_ts = time.time()

        with self._lock:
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
            self._conn.commit()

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
            if dname == "ledger" or exp > 0 or inc > 0:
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
