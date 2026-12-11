#!/usr/bin/env python3
r"""
Jarvis OS — 分钟级定点与周期提醒引擎（支持本机 HUD 与云端 24h 节点准点推微信）

支持时间规格：
- 相对时间：`+15m` / `+2h` / `1.5h` / `30分钟` / `+1小时`
- 当日/次日：`21:30`（若已过则顺延明早）/ `today@21:30` / `tomorrow@09:00`
- 精确日期时间：`2026-12-12 14:30`
- 周期规则：`daily@08:30` / `workday@18:00` / `mon@09:00` .. `sun@20:00`

用法：
  py -3 scripts/remind_ctl.py --add "提交周报" --at "fri@17:30" --sync
  py -3 scripts/remind_ctl.py --add "关火" --at "+25m"
  py -3 scripts/remind_ctl.py --list
  py -3 scripts/remind_ctl.py --cancel "关火" --sync
  py -3 scripts/remind_ctl.py --tick
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import proc as jarvis_proc
from core.identity import get_agent_display_name, get_owner_title
from core.paths import get_data_dir, get_memory_dir
from scripts.memory_guard import atomic_write_text  # noqa: E402
from scripts.notify_wechat import send_wechat  # noqa: E402

REMINDERS_FILE = ROOT_DIR / "memory" / "reminders.json"
_INIT_REMINDERS_FILE = REMINDERS_FILE
_LOCK = threading.Lock()


def _reminders_file() -> Path:
    if REMINDERS_FILE != _INIT_REMINDERS_FILE:
        return REMINDERS_FILE
    return get_memory_dir(get_data_dir(auto_bootstrap=False)) / "reminders.json"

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


def _next_recurring(repeat_spec: str, after: datetime) -> datetime:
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
            return _next_recurring(canon, cur), canon
        if tag in ("workday", "工作日"):
            canon = f"workday@{hh:02d}:{mm:02d}"
            return _next_recurring(canon, cur), canon
        if tag in _WEEKDAY_MAP:
            canon = f"{tag}@{hh:02d}:{mm:02d}"
            return _next_recurring(canon, cur), canon

    raise ValueError(f"无法识别的提醒时间格式：{spec}")


def _load_items(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_items(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(items, ensure_ascii=False, indent=2) + "\n")


def add_reminder(
    text: str,
    when_spec: str,
    now: datetime | None = None,
    reminders_path: Path | None = None,
) -> dict:
    clean_text = re.sub(r"\s+", " ", (text or "").strip())
    if not clean_text:
        raise ValueError("提醒内容不能为空")
    cur = (now or datetime.now()).replace(microsecond=0)
    fire_at, repeat = parse_when(when_spec, now=cur)
    item = {
        "id": secrets.token_hex(3),
        "text": clean_text,
        "fire_at": fire_at.isoformat(timespec="minutes"),
        "repeat": repeat,
        "status": "pending",
        "created_at": cur.isoformat(timespec="seconds"),
        "fired_at": "",
    }
    target = reminders_path or _reminders_file()
    with _LOCK:
        items = _load_items(target)
        items.append(item)
        _save_items(target, items)
    return item


def list_reminders(
    include_done: bool = False,
    reminders_path: Path | None = None,
) -> list[dict]:
    target = reminders_path or _reminders_file()
    with _LOCK:
        items = _load_items(target)
    if not include_done:
        items = [it for it in items if it.get("status") == "pending"]
    items.sort(key=lambda it: str(it.get("fire_at") or ""))
    return items


def cancel_reminder(target_key: str, reminders_path: Path | None = None) -> int:
    key = (target_key or "").strip().lower()
    if not key:
        return 0
    target = reminders_path or _reminders_file()
    removed = 0
    with _LOCK:
        items = _load_items(target)
        kept: list[dict] = []
        for it in items:
            rid = str(it.get("id") or "").lower()
            txt = str(it.get("text") or "").lower()
            if it.get("status") == "pending" and (rid == key or key in txt):
                removed += 1
                continue
            kept.append(it)
        if removed:
            _save_items(target, kept)
    return removed


def tick_due_reminders(
    now: datetime | None = None,
    notify: bool = True,
    reminders_path: Path | None = None,
) -> list[dict]:
    """扫描并触发到点提醒；先原子落盘推进状态再发微信，杜绝重复推送。"""
    cur = (now or datetime.now()).replace(microsecond=0)
    target = reminders_path or _reminders_file()
    due_items: list[dict] = []
    cutoff_done = cur - timedelta(days=7)

    with _LOCK:
        items = _load_items(target)
        if not items:
            return []
        changed = False
        next_items: list[dict] = []
        for it in items:
            status = str(it.get("status") or "pending")
            if status != "pending":
                fired_raw = str(it.get("fired_at") or it.get("fire_at") or "")
                try:
                    if fired_raw and datetime.fromisoformat(fired_raw) < cutoff_done:
                        changed = True
                        continue
                except ValueError:
                    pass
                next_items.append(it)
                continue

            try:
                fire_dt = datetime.fromisoformat(str(it.get("fire_at") or ""))
            except ValueError:
                next_items.append(it)
                continue

            if fire_dt <= cur:
                changed = True
                due_items.append(dict(it))
                repeat = str(it.get("repeat") or "").strip()
                if repeat:
                    nxt_dt = _next_recurring(repeat, cur)
                    it["fire_at"] = nxt_dt.isoformat(timespec="minutes")
                    it["fired_at"] = cur.isoformat(timespec="seconds")
                else:
                    it["status"] = "done"
                    it["fired_at"] = cur.isoformat(timespec="seconds")
            next_items.append(it)

        if changed:
            _save_items(target, next_items)

    if notify and due_items:
        for it in due_items:
            repeat_note = f"\n🔁 下次周期：{it['fire_at']}（{it['repeat']}）" if it.get("repeat") else ""
            if it.get("repeat"):
                try:
                    nxt_str = _next_recurring(str(it["repeat"]), cur).strftime("%Y-%m-%d %H:%M")
                    repeat_note = f"\n🔁 周期 `{it['repeat']}` 已顺延至 {nxt_str}"
                except Exception:
                    repeat_note = ""
            try:
                send_wechat(
                    get_agent_display_name(),
                    f"⏰ **定点提醒**\n{get_owner_title()}，到点提醒您：{it['text']}{repeat_note}",
                )
            except Exception:
                pass
    return due_items


def _sync_to_cloud(action: str, detail: str) -> None:
    try:
        jarvis_proc.run(
            [
                sys.executable,
                str(ROOT_DIR / "scripts" / "heartbeat.py"),
                "--sync-change",
                "--action",
                action,
                "--detail",
                detail,
            ],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=25,
        )
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 分钟级定点与周期提醒引擎")
    parser.add_argument("--add", metavar="TEXT", help="新增提醒内容")
    parser.add_argument("--at", metavar="WHEN", help="触发时间（+25m / 21:30 / 2026-12-12 14:00 / fri@17:30）")
    parser.add_argument("--list", action="store_true", help="查看当前待触发提醒")
    parser.add_argument("--all", action="store_true", help="配合 --list 包含已完成提醒")
    parser.add_argument("--cancel", metavar="KEY", help="按 ID 或关键词取消提醒")
    parser.add_argument("--tick", action="store_true", help="检查并触发到期提醒")
    parser.add_argument("--no-notify", action="store_true", help="配合 --tick 仅推进状态不推微信")
    parser.add_argument("--sync", action="store_true", help="变更后同步到云端并推微信回执")
    args = parser.parse_args()

    if args.add:
        if not args.at:
            parser.error("--add 需要配合 --at 使用")
        item = add_reminder(args.add, args.at)
        rep = f" [{item['repeat']}]" if item["repeat"] else ""
        print(f"reminder_added id={item['id']} fire_at={item['fire_at']}{rep} text={item['text']}")
        if args.sync:
            _sync_to_cloud("新增定点提醒", f"{item['fire_at']}{rep}：{item['text']}")
        return 0

    if args.cancel:
        cnt = cancel_reminder(args.cancel)
        print(f"reminder_cancelled={cnt}")
        if cnt and args.sync:
            _sync_to_cloud("取消定点提醒", f"已取消匹配「{args.cancel}」的 {cnt} 条提醒")
        return 0

    if args.tick:
        fired = tick_due_reminders(notify=not args.no_notify)
        print(f"reminders_fired={len(fired)}")
        return 0

    if args.list:
        items = list_reminders(include_done=args.all)
        if not items:
            print("REMINDERS_EMPTY")
            return 0
        for it in items:
            rep = f" ({it['repeat']})" if it.get("repeat") else ""
            print(f"- [{it['id']}] {it['fire_at']}{rep} [{it['status']}] {it['text']}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
