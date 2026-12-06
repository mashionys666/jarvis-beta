"""Desktop-only reminder and plan scheduler."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from threading import Event
from time import sleep

from core.bg_tasks import enqueue_bg_notification
from core.cron_plans import claim_due_plan, collect_due_plans, update_plan_progress
from core.skill_registry import is_skill_lit
from app.game_guard import is_fullscreen_or_game_active

_LOG = logging.getLogger(__name__)
_PROGRESS = re.compile(r"(?:^|\n)\[PLAN_PROGRESS:[ \t]*([^\n\]]+)\][ \t]*$")


def _generate(plan: dict, orchestrator, should_stop) -> tuple[str, str]:
    done = Event()
    result = []
    prompt = (
        f"请直接生成本期内容，供本人在微信阅读。仅输出内容，不调用工具或发送消息。\n"
        f"计划：{plan['title']}\n第 {plan['step_count'] + 1} 期\n"
        f"要求：{plan['prompt']}\n前期进度：{plan['progress'] or '尚未开始'}\n"
        "正文完成后单独在最后一行写 [PLAN_PROGRESS: 本期主题与下一步衔接要点]。"
    )

    def finish(ok: bool, text: str) -> None:
        result.append((ok, text))
        done.set()

    orchestrator.submit(
        prompt, lambda text: finish(True, text), lambda text: finish(False, text),
        channel="mobile", background_plan=True,
    )
    while not done.wait(1):
        if should_stop():
            return "", ""
    ok, text = result[0]
    if not ok:
        raise RuntimeError(text)
    text = text.strip()
    marker = _PROGRESS.search(text)
    if marker:
        return text[:marker.start()].strip(), marker[1].strip()[:500]
    return text, text[:500]


def tick_local_plans(orchestrator, should_stop, *, now: datetime | None = None) -> None:
    from scripts.notify_wechat import send_wechat
    from scripts.remind_ctl import tick_due_reminders

    def idle() -> bool:
        return not should_stop() and not orchestrator._any_busy() and not is_fullscreen_or_game_active()[0]

    if not idle():
        return
    tick_due_reminders(notify=True)
    now = now or datetime.now()
    for due in collect_due_plans(now):
        if not idle():
            return
        if due["mode"] == "agent_prompt" and not is_skill_lit("core.brain"):
            continue
        plan = claim_due_plan(due["id"], now)
        if plan is None:
            continue
        try:
            if plan["mode"] == "static_remind":
                send_wechat(plan["title"], plan["prompt"])
                continue
            body, progress = _generate(plan, orchestrator, should_stop)
            if body:
                update_plan_progress(plan["id"], progress)
                enqueue_bg_notification(f"{plan['title']}\n\n{body}")
                send_wechat(plan["title"], body)
        except (OSError, RuntimeError, ValueError):
            _LOG.warning("Local plan %s failed", plan["id"], exc_info=True)


def run_local_scheduler(orchestrator, should_stop) -> None:
    while not should_stop():
        try:
            tick_local_plans(orchestrator, should_stop)
        except (OSError, RuntimeError, ValueError):
            _LOG.warning("Local schedule tick failed", exc_info=True)
        for _ in range(45):
            if should_stop():
                return
            sleep(1)
