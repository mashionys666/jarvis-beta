"""Local reminder time calculations. No persistence, delivery or CLI dependencies."""
from __future__ import annotations

from datetime import datetime, timedelta
import re

_WEEKDAY_MAP: dict[str, int] = {
    "mon": 0, "monday": 0, "周一": 0,
    "tue": 1, "tues": 1, "tuesday": 1, "周二": 1,
    "wed": 2, "wednesday": 2, "周三": 2,
    "thu": 3, "thur": 3, "thursday": 3, "周四": 3,
    "fri": 4, "friday": 4, "周五": 4,
    "sat": 5, "saturday": 5, "周六": 5,
    "sun": 6, "sunday": 6, "周日": 6, "周天": 6,
}

_REL_RE = re.compile(
    r"^\+?\s*(\d+(?:\.\d+)?)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|分钟|分|小时|时)$",
    re.IGNORECASE,
)
_EXACT_DT_RE = re.compile(r"^(20\d{2}-\d{2}-\d{2})[T\s]+(\d{1,2}):(\d{2})$")
_HM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_TAGGED_HM_RE = re.compile(r"^([a-z\u4e00-\u9fff]+)\s*[@\s]\s*(\d{1,2}):(\d{2})$", re.IGNORECASE)


def _validate_hm(hour: int, minute: int) -> tuple[int, int]:
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"无效时分：{hour:02d}:{minute:02d}")
    return hour, minute


def next_recurring(repeat_spec: str, after: datetime) -> datetime:
    """根据周期规则计算严格晚于 `after` 的下一次触发时间。"""
    m = _TAGGED_HM_RE.match(repeat_spec.strip())
    if not m:
        raise ValueError(f"无效周期规则：{repeat_spec}")
    tag = m.group(1).lower()
    hh, mm = _validate_hm(int(m.group(2)), int(m.group(3)))

    base = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if tag == "daily":
        return base if base > after else (base + timedelta(days=1))
    if tag == "workday":
        cand = base if base > after else (base + timedelta(days=1))
        while cand.weekday() >= 5:
            cand += timedelta(days=1)
        return cand
    if tag in _WEEKDAY_MAP:
        target_wd = _WEEKDAY_MAP[tag]
        days_ahead = (target_wd - after.weekday()) % 7
        cand = base + timedelta(days=days_ahead)
        if cand <= after:
            cand += timedelta(days=7)
        return cand
    raise ValueError(f"不支持的周期标识：{tag}")


def parse_when(spec: str, now: datetime | None = None) -> tuple[datetime, str]:
    """解析时间规格，返回 `(fire_at, repeat_rule)`；一次性提醒 `repeat_rule` 为空串。"""
    cur = (now or datetime.now()).replace(microsecond=0)
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("提醒时间不能为空")

    rm = _REL_RE.match(raw)
    if rm:
        val = float(rm.group(1))
        unit = rm.group(2).lower()
        seconds = val * 3600.0 if unit.startswith(("h", "小", "时")) else val * 60.0
        if seconds <= 0:
            raise ValueError("相对提醒时间必须大于 0")
        return (cur + timedelta(seconds=round(seconds))).replace(second=0), ""

    em = _EXACT_DT_RE.match(raw)
    if em:
        hh, mm = _validate_hm(int(em.group(2)), int(em.group(3)))
        dt = datetime.strptime(f"{em.group(1)} {hh:02d}:{mm:02d}", "%Y-%m-%d %H:%M")
        return dt, ""

    hm = _HM_RE.match(raw)
    if hm:
        hh, mm = _validate_hm(int(hm.group(1)), int(hm.group(2)))
        cand = cur.replace(hour=hh, minute=mm, second=0)
        if cand <= cur:
            cand += timedelta(days=1)
        return cand, ""

    tm = _TAGGED_HM_RE.match(raw)
    if tm:
        tag = tm.group(1).lower()
        hh, mm = _validate_hm(int(tm.group(2)), int(tm.group(3)))
        if tag in ("today", "今天"):
            return cur.replace(hour=hh, minute=mm, second=0), ""
        if tag in ("tomorrow", "明天"):
            return (cur + timedelta(days=1)).replace(hour=hh, minute=mm, second=0), ""
        if tag in ("daily", "每天", "每日"):
            canon = f"daily@{hh:02d}:{mm:02d}"
            return next_recurring(canon, cur), canon
        if tag in ("workday", "工作日"):
            canon = f"workday@{hh:02d}:{mm:02d}"
            return next_recurring(canon, cur), canon
        if tag in _WEEKDAY_MAP:
            canon = f"{tag}@{hh:02d}:{mm:02d}"
            return next_recurring(canon, cur), canon

    raise ValueError(f"无法识别的提醒时间格式：{spec}")
