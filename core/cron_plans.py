"""Local, per-instance schedules for reminders and generated plan content."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from time import time_ns
from uuid import uuid4

from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir, require_plain_path

MAX_ACTIVE_PLANS = 32
SCHEDULE_PATTERN = r"(daily|workday|mon|tue|wed|thu|fri|sat|sun|every[1-9][0-9]{0,2}d)@([01][0-9]|2[0-3]):([0-5][0-9])"
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MODES = ("agent_prompt", "static_remind", "fresh_digest")


def _validate_digest(source: str, terms: str) -> None:
    from core.schedule.fresh import FEEDS

    if source not in FEEDS or len(terms) > 256 or not terms.strip(" |") or len(terms.split("|")) > 12:
        raise ValueError("查新需要指定公开来源和筛选词，多个词用 | 分隔，全部用 *。")


def _path(data_dir: Path | None) -> Path:
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    return require_plain_path(base / "memory" / "cron_plans.json")


def _lock(path: Path):
    return file_lock(require_plain_path(path.with_suffix(".lock")))


def _find(plans: list[dict], query: str) -> dict:
    query = query.strip().casefold()
    if not query:
        raise ValueError("请填写计划 ID 或标题。")
    for plan in plans:
        if plan["id"].casefold() == query:
            return plan
    matches = [plan for plan in plans if query in plan["title"].casefold()]
    exact = [plan for plan in matches if plan["title"].casefold() == query]
    matches = exact or matches
    if len(matches) != 1:
        raise ValueError("未找到计划，或有多条匹配。请用计划 ID 指定。")
    return matches[0]


def _ensure_capacity(plans: list[dict]) -> None:
    if sum(bool(plan["enabled"]) for plan in plans) >= MAX_ACTIVE_PLANS:
        raise ValueError(f"最多可启用 {MAX_ACTIVE_PLANS} 条计划。")


def add_plan(
    title: str,
    schedule: str,
    mode: str,
    prompt: str,
    *,
    start_date: str | None = None,
    progress: str = "",
    source: str = "",
    data_dir: Path | None = None,
) -> dict:
    title, prompt = title.strip(), prompt.strip()
    if not title or not prompt or mode not in MODES:
        raise ValueError("请填写标题、有效计划模式和提示词或提醒正文。")
    if mode == "fresh_digest":
        _validate_digest(source, prompt)
    elif source:
        raise ValueError("只有查新计划能指定来源。")
    if re.fullmatch(SCHEDULE_PATTERN, schedule) is None:
        raise ValueError("计划时间应为 daily@HH:MM、workday@HH:MM、mon@HH:MM 至 sun@HH:MM 或 every14d@HH:MM 等间隔。")
    starts = date.fromisoformat(start_date) if start_date is not None else date.today()
    plan = {
        "id": uuid4().hex[:12], "title": title, "schedule": schedule, "start_date": starts.isoformat(),
        "mode": mode, "prompt": prompt, "progress": progress.strip(), "step_count": 0,
        "skip_until": "", "last_run_date": "", "enabled": True, "updated_at": time_ns(),
    }
    if source:
        # Old clients render unknown modes as fixed reminders. Keep private filters out of that body.
        plan.update(source=source, terms=prompt, prompt="")
    path = _path(data_dir)
    with _lock(path):
        plans = read_json(path, [])
        _ensure_capacity(plans)
        plans.append(plan)
        write_json(path, plans)
    return plan


def list_plans(data_dir: Path | None = None) -> list[dict]:
    return read_json(_path(data_dir), [])


def _mark_edited(plan: dict) -> None:
    plan["updated_at"] = max(time_ns(), int(plan.get("updated_at", 0)) + 1)


def _cancel_prepared(plan: dict, data_dir: Path | None) -> None:
    from core.schedule.outbox_store import cancel_plan_outbox

    cancel_plan_outbox(plan["id"], data_dir=data_dir, rev=plan["updated_at"] - 1)


def set_plan_source(query_or_id: str, source: str, terms: str, *, data_dir: Path | None = None) -> dict:
    """Convert an existing plan explicitly, keeping its ID, schedule and delivery history."""
    _validate_digest(source, terms)
    path = _path(data_dir)
    with _lock(path):
        plans = read_json(path, [])
        plan = _find(plans, query_or_id)
        plan.update(mode="fresh_digest", source=source, terms=terms.strip(), prompt="")
        plan.pop("checked_at", None)
        _mark_edited(plan)
        write_json(path, plans)
    _cancel_prepared(plan, data_dir)
    return plan


def defer_plan(
    query_or_id: str, days: int = 1, *, data_dir: Path | None = None, today: date | None = None
) -> dict:
    if type(days) is not int or days < 1:
        raise ValueError("顺延天数须为正整数。")
    path = _path(data_dir)
    with _lock(path):
        plans = read_json(path, [])
        plan = _find(plans, query_or_id)
        base = max(today or date.today(), date.fromisoformat(plan["start_date"]))
        if plan["skip_until"]:
            base = max(base, date.fromisoformat(plan["skip_until"]) + timedelta(days=1))
        plan["skip_until"] = (base + timedelta(days=days - 1)).isoformat()
        _mark_edited(plan)
        write_json(path, plans)
    _cancel_prepared(plan, data_dir)
    return plan


def update_plan_progress(
    plan_id: str, progress_summary: str, *, data_dir: Path | None = None, scheduled: bool = False,
) -> dict:
    path = _path(data_dir)
    with _lock(path):
        plans = read_json(path, [])
        plan = _find(plans, plan_id)
        plan["progress"] = progress_summary.strip() or plan["progress"]
        plan["step_count"] += 1
        if not scheduled:
            _mark_edited(plan)
        write_json(path, plans)
    if not scheduled:
        _cancel_prepared(plan, data_dir)
    return plan


def set_plan_enabled(query_or_id: str, enabled: bool, *, data_dir: Path | None = None) -> dict:
    path = _path(data_dir)
    with _lock(path):
        plans = read_json(path, [])
        plan = _find(plans, query_or_id)
        if enabled and not plan["enabled"]:
            _ensure_capacity(plans)
        plan["enabled"] = enabled
        _mark_edited(plan)
        write_json(path, plans)
    _cancel_prepared(plan, data_dir)
    return plan


def remove_plan(query_or_id: str, *, data_dir: Path | None = None) -> dict:
    path = _path(data_dir)
    with _lock(path):
        plans = read_json(path, [])
        plan = _find(plans, query_or_id)
        plans.remove(plan)
        _mark_edited(plan)
        write_json(path, plans)
    _cancel_prepared(plan, data_dir)
    return plan


def is_due(plan: dict, now: datetime) -> bool:
    today = now.date().isoformat()
    if not plan["enabled"] or today < plan["start_date"] or today <= plan["skip_until"] or today <= plan["last_run_date"]:
        return False
    cadence, hm = plan["schedule"].split("@", 1)
    if match := re.fullmatch(r"every([1-9][0-9]{0,2})d", cadence):
        elapsed = (now.date() - date.fromisoformat(plan["start_date"])).days
        return elapsed % int(match[1]) == 0 and now.strftime("%H:%M") >= hm
    weekday = now.weekday()
    return now.strftime("%H:%M") >= hm and (
        cadence == "daily" or (cadence == "workday" and weekday < 5) or cadence == WEEKDAYS[weekday]
    )


def collect_due_plans(now: datetime, data_dir: Path | None = None) -> list[dict]:
    return [plan for plan in list_plans(data_dir) if is_due(plan, now)]


def claim_due_plan(plan_id: str, now: datetime, *, data_dir: Path | None = None) -> dict | None:
    """Recheck readiness under the write lock and reserve today's run."""
    path = _path(data_dir)
    with _lock(path):
        plans = read_json(path, [])
        for plan in plans:
            if plan["id"] == plan_id and is_due(plan, now):
                plan["last_run_date"] = now.date().isoformat()
                write_json(path, plans)
                return plan
    return None

def apply_delivery_receipts(
    receipts: list[dict], *, data_dir: Path | None = None, revisions: dict[str, int] | None = None,
) -> list[dict]:
    """Apply each occurrence at most once under the same lock as local claiming."""
    valid = []
    for receipt in receipts:
        if not isinstance(receipt, dict):
            continue
        try:
            plan_id, due_key = receipt["plan_id"], receipt["due_key"]
            if not isinstance(plan_id, str) or date.fromisoformat(due_key).isoformat() != due_key:
                continue
            if not isinstance(receipt.get("item_id"), str):
                continue
            valid.append(receipt)
        except (KeyError, TypeError, ValueError):
            continue
    if not valid:
        return []
    path = _path(data_dir)
    applied = []
    with _lock(path):
        plans = read_json(path, [])
        by_id = {plan["id"]: plan for plan in plans}
        for receipt in sorted(valid, key=lambda item: item["due_key"]):
            plan = by_id.get(receipt["plan_id"])
            if plan is None or receipt["due_key"] <= plan["last_run_date"]:
                continue
            plan["last_run_date"] = receipt["due_key"]
            if (plan["mode"] == "fresh_digest" and revisions
                    and revisions.get(receipt["item_id"]) == plan.get("updated_at")
                    and type(receipt.get("checked_at")) in (int, float)):
                plan["checked_at"] = receipt["checked_at"]
                plan["step_count"] += 1
            if plan["mode"] == "agent_prompt":
                progress = receipt.get("progress")
                revision = (revisions or {}).get(receipt["item_id"])
                if isinstance(progress, str) and progress.strip() and revision in (None, plan.get("updated_at", 0)):
                    plan["progress"] = progress.strip()[:500]
                plan["step_count"] += 1
            applied.append(receipt)
        if applied:
            write_json(path, plans)
    return applied
