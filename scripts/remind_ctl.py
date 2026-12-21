#!/usr/bin/env python3
r"""
Jarvis OS — 分钟级定点与周期提醒引擎（支持本机 HUD 与云端 24h 节点准点推微信）

支持时间规格：
- 相对时间：`+15m` / `+2h` / `1.5h` / `30分钟` / `+1小时`
- 当日/次日：`21:30`（若已过则顺延明早）/ `today@21:30` / `tomorrow@09:00`
- 精确日期时间：`2026-12-12 14:30`
- 周期规则：`daily@08:30` / `workday@18:00` / `mon@09:00` .. `sun@20:00`

用法：
  py -3 scripts/remind_ctl.py --add "提交周报" --at "fri@17:30" --cloud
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
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.identity import get_agent_display_name, get_owner_title, private_json_lock, write_private_json
from core.schedule import delivery
from core.paths import get_data_dir, get_memory_dir
from scripts.notify_wechat import send_wechat  # noqa: E402

REMINDERS_FILE = ROOT_DIR / "memory" / "reminders.json"
_INIT_REMINDERS_FILE = REMINDERS_FILE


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
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Invalid reminder store")
    return rows


def _save_items(path: Path, items: list[dict]) -> None:
    write_private_json(path, items)


def add_reminder(
    text: str,
    when_spec: str,
    now: datetime | None = None,
    reminders_path: Path | None = None,
    *,
    cloud: bool = False,
    local_only: bool = False,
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
    if not local_only and reminders_path is None:
        from core.schedule.member_timers import scope
        from core.peer_settings import get_relay_settings
        base = get_data_dir(auto_bootstrap=False)
        if get_relay_settings(base)[1]:
            route = scope(base, explicit=cloud)
            cloud = bool(route)
            if route:
                item["member_route"] = route
    if cloud is True and not local_only:
        item["cloud"] = True
    target = reminders_path or _reminders_file()
    with private_json_lock(target):
        items = _load_items(target)
        while any(r.get("id") == item["id"] for r in items):
            item["id"] = secrets.token_hex(8)
        items.append(item)
        _save_items(target, items)
    return item


def list_reminders(
    include_done: bool = False,
    reminders_path: Path | None = None,
) -> list[dict]:
    target = reminders_path or _reminders_file()
    with private_json_lock(target):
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
    with private_json_lock(target):
        items = _load_items(target)
        kept: list[dict] = []
        for it in items:
            rid = str(it.get("id") or "").lower()
            txt = str(it.get("text") or "").lower()
            if it.get("status") == "pending" and (rid == key or key in txt):
                removed += 1
                if it.get("handoff"):
                    # Keep a tombstone until the cloud confirms removal.
                    it.update(status="cancelled", cloud=False)
                    kept.append(it)
                continue
            kept.append(it)
        if removed:
            _save_items(target, kept)
    return removed


def return_to_desktop(reminder_id: str, reminders_path: Path | None = None) -> bool:
    """Request release. Only a matching authenticated receipt clears the desktop fence."""
    path = reminders_path or _reminders_file()
    with private_json_lock(path):
        rows = _load_items(path)
        for row in rows:
            if row.get("id") == reminder_id and row.get("status") == "pending":
                row["cloud"] = False
                _save_items(path, rows)
                return True
    return False


def _notice_slot(row, now):
    # Repeated desktop fallback stays useful throughout an outage. It never
    # advances the phone cursor, even if the notification receipt was lost.
    if row.get("repeat"):
        due = datetime.fromisoformat(row["fire_at"])
        candidate = _next_recurring(row["repeat"], max(due, now - timedelta(days=7)))
        while candidate <= now:
            due, candidate = candidate, _next_recurring(row["repeat"], candidate)
        return due.isoformat(timespec="minutes")
    return row["fire_at"]


def _desktop_fallback(row, now):
    """Give the cloud and the reconnecting desktop a chance to exchange receipts."""
    from core.bg_tasks import enqueue_bg_notification

    slot = _notice_slot(row, now)
    if row.get("local_notice") == slot:
        return False
    state = row["handoff"]["state"]
    if state in {"held", "pending", "sending"}:
        wait = row.get("local_wait", {})
        if wait.get("slot") != slot or wait["since"] > now.isoformat():
            # Start at first observation, even after resuming hours past the due time.
            row["local_wait"] = {"slot": slot, "since": now.isoformat()}
            return True
        if now - datetime.fromisoformat(wait["since"]) < timedelta(seconds=90):
            return False
    note = {"retry": "云端将重试", "rejected": "云端投递失败"}.get(state, "尚未收到云端投递回执")
    enqueue_bg_notification(f"⏰ {row['text']}（{note}）",
                            notification_id=f"alarm:{row['id']}:{slot}")
    row["local_notice"] = slot
    row.pop("local_wait", None)
    return True


def tick_due_reminders(
    now: datetime | None = None,
    notify: bool = True,
    reminders_path: Path | None = None,
) -> list[dict]:
    """Reserve one occurrence before I/O. Re-read on completion so a cancellation wins."""
    cur = (now or datetime.now()).replace(microsecond=0)
    target = reminders_path or _reminders_file()
    if not target.exists():
        return []
    fired = []
    with private_json_lock(target):
        items = _load_items(target)
        if not notify:
            due, updated, changed = advance_reminders(items, cur)
            if changed:
                _save_items(target, updated)
            return due
        # The desktop may show a fallback, but it cannot take the phone channel
        # back on a timeout, clock change, restart or missing acknowledgement.
        delegated = reminders_path is None and any(row.get("handoff") and is_due(row, cur) for row in items)
        eligible = [row.copy() for row in items if is_due(row, cur) and not row.get("handoff")]
        _, kept, changed = advance_reminders(items, cur, prune_only=True)
        if changed:
            _save_items(target, kept)
    if delegated:
        # Serialize the final check and the local queue write with receipt reconciliation.
        with private_json_lock(target):
            items = _load_items(target)
            changed = False
            for row in items:
                if row.get("handoff") and is_due(row, cur):
                    changed |= _desktop_fallback(row, cur)
            if changed:
                _save_items(target, items)
    for expected in eligible:
        with private_json_lock(target):
            items = _load_items(target)
            row = next((r for r in items if r == expected), None)
            if row is None or not (token := reserve_reminder(row, cur)):
                continue
            first_attempt = row["delivery"]["attempt"] == 1
            expected = {key: value for key, value in row.items() if key != "delivery"}
            _save_items(target, items)
        fired.append(expected)
        result = send_reminder(expected, cur)
        with private_json_lock(target):
            items = _load_items(target)
            live = next((r for r in items if r.get("delivery", {}).get("token") == token), None)
            if live is None:
                continue
            finish_delivery(live, result, cur)
            _save_items(target, items)
        if result != "accepted" and reminders_path is None and first_attempt:
            from core.bg_tasks import enqueue_bg_notification

            note = "微信回执未知，已暂停重发" if result == "unknown" else "微信未送达"
            enqueue_bg_notification(f"⏰ {expected['text']}（{note}）",
                                    notification_id=f"alarm:{expected.get('id')}:{expected['fire_at']}")
    return fired


def is_due(row, now):
    try:
        return row.get("status", "pending") == "pending" and datetime.fromisoformat(row["fire_at"]) <= now
    except (KeyError, TypeError, ValueError):
        return False


def _close_failed_occurrence(row, next_due):
    """Keep the last failed occurrence for inspection without claiming success."""
    attempt = row.pop("delivery")
    state = attempt.get("reason", attempt["state"])
    if state == "sending":
        state = "unknown"
    row["last_delivery"] = {"fire_at": row["fire_at"], "state": state,
                            "at": attempt.get("at"), "attempt": attempt.get("attempt")}
    row["fire_at"] = next_due.isoformat(timespec="minutes")


def reserve_reminder(row, now):
    """An outstanding attempt only owns the occurrence for which it was made."""
    repeat, previous = row.get("repeat"), row.get("delivery")
    if repeat and previous:
        # Also handles old stuck cursors and a crash between sending and saving.
        # A late catch-up may have consumed several missed intervals in one send.
        try:
            due = datetime.fromisoformat(row["fire_at"])
            attempted = datetime.fromisoformat(previous.get("at") or row["fire_at"])
            # All supported rules recur at least weekly. Coalesce downtime
            # to the latest due occurrence and give it its own retry budget.
            following = _next_recurring(repeat, max(due, attempted, now - timedelta(days=7)))
            if following <= now:
                while (later := _next_recurring(repeat, following)) <= now:
                    following = later
                _close_failed_occurrence(row, following)
        except (ValueError, TypeError, OverflowError):
            return None
    return delivery.reserve(row, now)


def finish_delivery(row, result, now):
    delivery.settle(row, result, now)
    if result == "accepted":
        row.pop("delivery")
        advance_reminders([row], now)
    elif row.get("repeat") and row["delivery"]["state"] != "retry":
        try:
            following = _next_recurring(row["repeat"], now)
        except (ValueError, TypeError, OverflowError):
            return
        _close_failed_occurrence(row, following)


def advance_reminders(items, cur, *, prune_only=False):
    due_items = []
    cutoff_done = cur - timedelta(days=7)
    changed = False
    next_items: list[dict] = []
    for it in items:
        status = str(it.get("status") or "pending")
        if status != "pending":
            fired_raw = str(it.get("fired_at") or it.get("fire_at") or "")
            try:
                if fired_raw and not it.get("handoff") and datetime.fromisoformat(fired_raw) < cutoff_done:
                    changed = True
                    continue
            except ValueError:
                pass
            next_items.append(it)
            continue

        if not prune_only and not it.get("handoff") and not it.get("delivery") and is_due(it, cur):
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

    return due_items, next_items, changed


def send_reminder(it, cur):
    repeat = it.get("repeat")
    try:
        suffix = ""
        if repeat:
            nxt = _next_recurring(repeat, cur).strftime("%Y-%m-%d %H:%M")
            suffix = f"\n🔁 周期 {repeat} 的下一次提醒时间为 {nxt}"
        return delivery.send_once(send_wechat, get_agent_display_name(),
                                  f"⏰ **定点提醒**\n{get_owner_title()}，{it['text']}{suffix}")
    except (KeyError, ValueError, TypeError):
        return "rejected"


def _sync_to_cloud():
    """Only the signed state route can acknowledge delegation. Never send a separate receipt."""
    from core.state_sync import tick_primary_state_sync
    from core.peer_settings import get_relay_settings
    from core.schedule import member_timers

    try:
        base = get_data_dir(auto_bootstrap=False)
        if get_relay_settings(base)[1]:
            member_timers.tick(base, force=True)
        else:
            tick_primary_state_sync(min_interval_sec=0)
    except (OSError, ValueError, RuntimeError):
        pass


def _location(row):
    marker = row.get("handoff")
    if row.get("status") == "cancelled" and marker:
        return "cancel_pending"
    if marker:
        if row.get("cloud") is not True:
            return "release_pending"
        return "cloud_" + marker["state"]
    if row.get("cloud") is True and row.get("status") == "pending":
        return "local_not_delegated"
    return row.get("delivery", {}).get("state", row.get("status", "pending"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 分钟级定点与周期提醒引擎")
    parser.add_argument("--add", metavar="TEXT", help="新增提醒内容")
    parser.add_argument("--at", metavar="WHEN", help="触发时间（+25m / 21:30 / 2026-12-12 14:00 / fri@17:30）")
    parser.add_argument("--list", action="store_true", help="查看当前待触发提醒")
    parser.add_argument("--all", action="store_true", help="配合 --list 包含已完成提醒")
    parser.add_argument("--cancel", metavar="KEY", help="按 ID 或关键词取消提醒")
    parser.add_argument("--tick", action="store_true", help="检查并触发到期提醒")
    parser.add_argument("--no-notify", action="store_true", help="配合 --tick 仅推进状态不推微信")
    parser.add_argument("--sync", action="store_true", help="刷新已授权的云端状态")
    parser.add_argument("--local", metavar="ID", help="请求收回云端代发，确认交还前保持本机外发暂停")
    parser.add_argument("--cloud", action="store_true", help="明确授权本条提醒内容和时间由云端代发")
    parser.add_argument("--local-only", action="store_true", help="仅在本机安排，不交给服务器")
    args = parser.parse_args()

    if args.cloud and not args.add:
        parser.error("--cloud 只适用于明确授权的新提醒")
    if args.add:
        if not args.at:
            parser.error("--add 需要配合 --at 使用")
        if args.local_only and args.cloud:
            parser.error("请选择一种提醒方式")
        item = add_reminder(args.add, args.at, cloud=args.cloud, local_only=args.local_only)
        if args.sync or item.get("cloud"):
            _sync_to_cloud()
            item = next((r for r in list_reminders(True) if r["id"] == item["id"]), item)
        rep = f" [{item['repeat']}]" if item["repeat"] else ""
        location = _location(item)
        if args.cloud and not item.get("cloud"):
            location = "local_not_delegated"
        print(f"reminder_added id={item['id']} fire_at={item['fire_at']}{rep} text={item['text']} delivery={location}")
        return 0

    if args.cancel:
        cnt = cancel_reminder(args.cancel)
        def pending():
            return any(_location(row) == "cancel_pending" for row in list_reminders(True))
        if args.sync or pending():
            _sync_to_cloud()
        print(f"reminder_cancelled={cnt} cloud_cancel_pending={int(pending())}")
        return 0

    if args.local:
        if not return_to_desktop(args.local):
            print("reminder_not_found")
            return 1
        _sync_to_cloud()
        item = next((r for r in list_reminders(True) if r["id"] == args.local), None)
        print("delivery=" + (_location(item) if item else "not_found"))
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
            print(f"- [{it['id']}] {it['fire_at']}{rep} [{_location(it)}] {it['text']}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
