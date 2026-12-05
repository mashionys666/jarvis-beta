"""Jarvis 轻量化情境信号与防打扰节奏控制器。

设计原则：
- 不写死“下班点外卖/周五周报/买机票”等刻板模板；
- 仅提供客观时间/临近真实事件信号，由大模型结合上下文自主判断是否需要“顺手多想半步”；
- 通过本地状态锁控制开场主动提醒频率（单事件 24h 冷却，每日主动提醒 <= 1 次），确保克制不烦人。
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.i18n import get_lang, normalize_lang  # noqa: E402
from core.identity import get_agent_display_name, get_owner_title  # noqa: E402
from core.paths import get_dashboard_dir, get_data_dir, get_vault_dir  # noqa: E402

STATE_FILE = Path(__file__).resolve().parent / ".eq_state.json"
TODAY_FILE = ROOT_DIR / "dashboard" / "TODAY.md"
LIFE_VAULT = ROOT_DIR / "memory" / "vault" / "life.md"
_INIT_STATE_FILE = STATE_FILE
_INIT_TODAY_FILE = TODAY_FILE
_INIT_LIFE_VAULT = LIFE_VAULT


def _state_file() -> Path:
    """私有仓库模式沿用 app/.eq_state.json；干净 instance/ 模式隔离到数据目录（被 patch 的常量优先）。"""
    if STATE_FILE != _INIT_STATE_FILE:
        return STATE_FILE
    dd = get_data_dir(auto_bootstrap=False)
    return STATE_FILE if dd == ROOT_DIR else dd / ".eq_state.json"


def _today_file() -> Path:
    return TODAY_FILE if TODAY_FILE != _INIT_TODAY_FILE else get_dashboard_dir(get_data_dir(auto_bootstrap=False)) / "TODAY.md"


def _life_vault() -> Path:
    return LIFE_VAULT if LIFE_VAULT != _INIT_LIFE_VAULT else get_vault_dir(get_data_dir(auto_bootstrap=False)) / "life.md"


def _lang(lang: str | None = None) -> str:
    return normalize_lang(lang) if lang else get_lang()


DATE_RE = re.compile(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)")
WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
EVENT_COOLDOWN_SEC = 24 * 3600


def _load_state() -> dict:
    today_str = date.today().isoformat()
    default = {"date": today_str, "daily_count": 0, "last_fired": {}}
    sf = _state_file()
    if not sf.exists():
        return default
    try:
        data = json.loads(sf.read_text(encoding="utf-8"))
        if data.get("date") != today_str:
            return {"date": today_str, "daily_count": 0, "last_fired": data.get("last_fired", {})}
        return data
    except Exception:
        return default


def _save_state(state: dict) -> None:
    try:
        sf = _state_file()
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _scan_upcoming_events(today: date, horizon_days: int = 10) -> list[tuple[int, str, str]]:
    """扫描 TODAY.md 与 life.md 中未来 horizon_days 天内的真实日期条目。"""
    results: list[tuple[int, str, str]] = []
    for src_name, path in (("today", _today_file()), ("life", _life_vault())):
        if not path.exists():
            continue
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line.startswith("-") or "[x]" in line.lower():
                continue
            clean = re.sub(r"\[20\d{2}-\d{2}-\d{2}\s*\|\s*ttl:[^\]]+\]", "", line)
            m = DATE_RE.search(clean)
            if not m:
                continue
            try:
                ev_date = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue
            delta = (ev_date - today).days
            if 0 <= delta <= horizon_days:
                summary = re.sub(r"[`*#]", "", clean).lstrip("- ").strip()
                summary = re.sub(r"^\[[^\]]+\]\s*", "", summary)
                summary = re.sub(r"^20\d{2}-\d{2}-\d{2}\s*[：:]\s*", "", summary)
                summary = re.split(r"\s*[—–]\s*", summary, maxsplit=1)[0].strip()
                if len(summary) > 36:
                    summary = summary[:35].rstrip("，,、：: ") + "…"
                results.append((delta, f"{src_name}:{m.group(1)}", summary))
    results.sort(key=lambda x: x[0])
    return results


def build_time_context(now: datetime | None = None, lang: str | None = None) -> str:
    """为模型提供当前客观时间信号，由模型自主把握分寸，不做死板规则。"""
    now = now or datetime.now()
    if _lang(lang) == "en":
        return f"{now.strftime('%Y-%m-%d %H:%M')} ({WEEKDAYS_EN[now.weekday()]})"
    wd = WEEKDAYS_ZH[now.weekday()]
    return f"{now.strftime('%Y-%m-%d %H:%M')}（{wd}）"


def build_eq_greeting(now: datetime | None = None, dry_run: bool = False, lang: str | None = None) -> tuple[str, str]:
    """生成清爽自然的开场气泡；仅在当天首次唤醒且存在真实临近节点时顺嘴轻提一句。"""
    now = now or datetime.now()
    hm = now.strftime("%H:%M")
    en = _lang(lang) == "en"
    owner = get_owner_title()
    state = _load_state()
    now_ts = time.time()

    # 仅在今日尚未主动提过时，才对记忆里真实存在的临近日期节点做一次轻提醒
    if state.get("daily_count", 0) < 1:
        for delta, key, summary in _scan_upcoming_events(now.date(), horizon_days=10):
            last_ts = float(state.get("last_fired", {}).get(key, 0.0))
            if (now_ts - last_ts) >= EVENT_COOLDOWN_SEC:
                if not dry_run:
                    state["daily_count"] = int(state.get("daily_count", 0)) + 1
                    state.setdefault("last_fired", {})[key] = now_ts
                    _save_state(state)
                if en:
                    when_en = "that is today" if delta == 0 else ("that is tomorrow" if delta == 1 else f"in {delta} days")
                    return (
                        f"By the way, {owner}: {summary} ({when_en}). Happy to prepare ahead if you wish.",
                        f"{hm} · Heads-up",
                    )
                when = "就是今天" if delta == 0 else ("就在明天" if delta == 1 else f"还有 {delta} 天")
                return (
                    f"顺带一提，{owner}：{summary}（{when}）。如需提前为您梳理或做些准备，随时吩咐。",
                    f"{hm} · 日程留心",
                )

    h = now.hour
    tag = f"{hm} · {get_agent_display_name()}"
    if en:
        if h < 6:
            return f"It's rather late, {owner}. Anything non-urgent can wait until morning — I'd suggest some rest.", tag
        if h < 12:
            return f"Good morning, {owner}. All systems nominal — at your disposal.", tag
        if h < 18:
            return f"Good afternoon, {owner}. All services online — how may I help?", tag
        return f"Good evening, {owner}. I'm listening — go ahead.", tag
    if h < 6:
        return f"夜深了，{owner}。不急的事务不如交给我留到明早，建议先休息。", tag
    if h < 11:
        return f"早上好，{owner}。系统运行平稳，随时听候调遣。", tag
    if h < 14:
        return f"中午好，{owner}。各项服务在线，请讲。", tag
    if h < 19:
        return f"下午好，{owner}。随时为您效劳，请示下。", tag
    return f"晚上好，{owner}。我在听，请讲。", tag
