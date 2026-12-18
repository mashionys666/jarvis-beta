"""Bilingual date and ledger-amount parsing for the memory tree."""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
import re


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

    # A legacy free-text record can describe just one amount. Never silently
    # round a fractional cent, or take the last number from a split bill.
    prices = re.findall(r"(?<![0-9.])[0-9]+(?:\.[0-9]+)?(?![0-9.]|\s*(?:个|只|杯|碗|份|包|瓶|本|张|件|次|趟|天|月|年|日|号|周|点|时|分|秒|楼|层|折|%))", masked)
    if len(prices) > 1 or any(len(p.partition(".")[2]) > 2 for p in prices):
        raise ValueError("请拆成单笔，并指定实际金额，最多两位小数。")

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
