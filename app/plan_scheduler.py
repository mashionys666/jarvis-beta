"""Desktop-only reminder and plan scheduler."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event, Thread
from time import sleep

from core.bg_tasks import enqueue_bg_notification
from core.cron_plans import collect_due_plans
from core.i18n import get_lang, t
from core.paths import get_data_dir
from core.schedule import delivery as attempts, fresh, outbox_sync
from core.schedule.special_dates_delivery import format_special_dates_alerts
from core.special_dates import collect_due_alerts
from core.tenant_media import trim_message
from app.style.delivery import visual_cache_dir
from app.style.policy import resolve_turn_style_policy
from core.skill_registry import is_skill_lit
from app.game_guard import is_fullscreen_or_game_active

_LOG = logging.getLogger(__name__)
_PROGRESS = re.compile(r"(?:^|\n)\[PLAN_PROGRESS:[ \t]*([^\n\]]+)\][ \t]*$")


@dataclass(slots=True)
class ScheduledDelivery:
    title: str
    body: str
    raw_markdown: str
    chunks: list[str]
    images: list[Path]
    progress: str

    def chunks_with_title(self) -> list[str]:
        title = trim_message(self.title.strip(), 160)
        return [f"【{title}】\n{self.chunks[0]}", *self.chunks[1:]] if title and self.chunks else self.chunks

    def hud_notice(self) -> dict:
        return {"text": self.body, "raw_markdown": self.raw_markdown,
                "images": [str(image) for image in self.images]}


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


def prepare_plan_delivery(
    plan: dict, orchestrator, should_stop, *, data_dir: Path | None = None,
) -> ScheduledDelivery | None:
    from core.render.diagram_png import extract_visual_blocks
    from core.render.wechat_fmt import render_wechat_delivery

    if plan["mode"] == "fresh_digest":
        # Never prepare tomorrow's news or treat a filter as a reminder body.
        return None
    if plan["mode"] == "agent_prompt":
        if not is_skill_lit("core.brain"):
            return None
        raw, progress = _generate(plan, orchestrator, should_stop)
    else:
        raw, progress = plan["prompt"], ""
    if not raw.strip():
        return None
    title = plan["title"]
    policy = resolve_turn_style_policy(raw, channel="mobile", background_plan=True, data_dir=data_dir)
    delivery = render_wechat_delivery(raw, policy=policy, out_dir=visual_cache_dir(data_dir), lang=get_lang(data_dir))
    prose, _ = extract_visual_blocks(raw)
    return ScheduledDelivery(
        title, f"{title}\n\n{prose}".rstrip(), f"# {title}\n\n{raw}", delivery.chunks, delivery.images, progress,
    )


def prebake_upcoming_plans(
    orchestrator, should_stop, *, data_dir: Path | None = None, now: datetime | None = None,
    client=None, idle=None,
) -> int:
    """The scheduler owns generation. The outbox only stages eligible occurrences."""
    def prepare(plan, base):
        return prepare_plan_delivery(plan, orchestrator, should_stop, data_dir=base)

    return outbox_sync.stage_upcoming(prepare, should_stop, data_dir=data_dir, now=now, client=client, idle=idle)


def tick_special_dates_local(now: datetime, *, data_dir: Path | None = None) -> None:
    if (now.hour, now.minute) < (8, 35):
        return
    from scripts.notify_wechat import send_wechat

    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    alerts = outbox_sync.claim_special_dates_alerts(collect_due_alerts(now.date(), data_dir=base), now, data_dir=base)
    if not alerts:
        return
    body = format_special_dates_alerts(alerts, data_dir=base)
    enqueue_bg_notification(body, data_dir=base)
    if not is_skill_lit("cloud.standby"):
        send_wechat(t("special_dates.heading", data_dir=base), body)


def _deliver_plan(plan, orchestrator, should_stop, base, now):
    from scripts.notify_wechat import scheduled_destination, send_wechat, send_wechat_delivery

    result, progress, cached = "generation_failed", "", plan["_cached"]
    try:
        if cached:
            if cached.get("destination") != scheduled_destination():
                result = "destination_changed"
                return
            chunk, progress = cached["chunk"], cached["progress"]
        elif plan["mode"] == "fresh_digest":
            try:
                chunk = fresh.collect(plan, now)
            except fresh.SourceUnavailable:
                result = "source_unavailable"
                return
            cached = {"chunk": chunk, "progress": "", "checked_at": now.timestamp(),
                      "destination": scheduled_destination()}
        else:
            prepared = prepare_plan_delivery(plan, orchestrator, should_stop, data_dir=base)
            if not prepared or should_stop():
                return
            progress = prepared.progress
            if len(prepared.chunks) == 1 and not prepared.images:
                chunk = prepared.chunks[0]
                cached = {"chunk": chunk, "progress": progress, "destination": scheduled_destination()}
        # Do not deliver an old draft after the user has deferred or edited a plan.
        current = next((p for p in collect_due_plans(now, base) if p["id"] == plan["id"]), None)
        if should_stop() or not current or current.get("updated_at") != plan.get("updated_at"):
            result = "superseded"
            return
        if plan["mode"] == "agent_prompt" and not plan["_cached"]:
            enqueue_bg_notification(prepared.body, data_dir=base, raw_markdown=prepared.raw_markdown,
                                    images=prepared.images)
        if plan["mode"] == "fresh_digest" and not plan["_cached"]:
            enqueue_bg_notification(f"{plan['title']}\n\n{chunk}", data_dir=base)
        result = "unknown"
        if cached:
            result = attempts.send_once(send_wechat, plan["title"], chunk)
        else:
            # An incomplete multipart delivery may have sent earlier parts already.
            ok, _ = send_wechat_delivery(prepared.title, prepared.chunks_with_title(), prepared.images)
            if ok is True:
                result = "accepted"
    finally:
        outcome = outbox_sync.finish_local_occurrence(plan, result, now, base, progress=progress, cached=cached)
        if outcome:
            status, count = outcome
            hint = {
                "unknown": "微信回执不完整，可能已收到部分内容。为避免重复，本次不自动重发。",
                "rejected": "微信未接收。请在总览检查个人微信通道或「身份与互联」中的微信桥接。",
                "generation_failed": "本期内容未生成，未向微信发送。请检查模型登录状态。",
                "source_unavailable": "无法核实来源或发布时间，本期未推送旧资料。下期会重新查阅。",
                "destination_changed": "微信通道已变更，已停止补发旧内容。",
            }.get(status)
            if status == "retry" and count == 1:
                hint = ("暂时无法查新，本机稍后重试。" if result == "source_unavailable"
                        else "微信暂未接收，本机会在今天自动重试。")
            if hint:
                enqueue_bg_notification(f"{plan['title']} · {hint}", data_dir=base)


def _ledger_tick(base, now):
    # At most one indexed check per hour. No thread or new polling interval.
    import sqlite3
    from app.personal_ledger import notify_due
    key = (base, now.date(), now.hour)
    if getattr(_ledger_tick, "checked", None) != key:
        try:
            notify_due(base, now)
            _ledger_tick.checked = key
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            _LOG.warning("Ledger report check deferred")


def tick_local_plans(
    orchestrator, should_stop, *, now: datetime | None = None, data_dir: Path | None = None, outbox_client=None,
    lane: str = "both",
) -> None:
    from core.state_sync import tick_primary_state_sync
    from scripts.remind_ctl import tick_due_reminders

    def idle() -> bool:
        return not should_stop() and not orchestrator._any_busy() and not is_fullscreen_or_game_active()[0]

    if should_stop():
        return
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    now = now or datetime.now()
    if lane != "model":
        # A busy CLI, paused generation or a slow relay cannot stop the minute clock.
        try:
            tick_due_reminders(now=now, notify=True)
        except (OSError, RuntimeError, ValueError):
            _LOG.warning("Local reminder tick failed", exc_info=True)
        _ledger_tick(base, now)
        try:
            tick_special_dates_local(now, data_dir=base)
        except (OSError, RuntimeError, ValueError):
            _LOG.warning("Special dates scheduler tick failed", exc_info=True)
    if lane != "clock":
        outbox_sync.sync_outbox_receipts(data_dir=base, now=now, client=outbox_client)
        outbox_sync.flush_plan_cancellations(data_dir=base, client=outbox_client)
        # This lane can do network I/O even when the model is busy or the user is gaming.
        try:
            from core.peer_settings import get_relay_settings
            if get_relay_settings(base)[1]:
                from core.schedule import member_timers
                member_timers.tick(base, client=outbox_client)
            else:
                tick_primary_state_sync(data_dir=base, client=outbox_client)
        except Exception:
            _LOG.warning("Scheduled handoff unavailable")
        try:
            from core import brief_sync
            brief_sync.tick(base, client=outbox_client)
        except Exception:
            _LOG.warning("Brief sync unavailable")

    for due in collect_due_plans(now, base):
        if should_stop():
            return
        needs_model = due["mode"] == "agent_prompt"
        if due["mode"] == "fresh_digest":
            if lane == "clock":
                continue
        elif needs_model:
            if lane == "clock" or not idle() or not is_skill_lit("core.brain"):
                continue
        elif lane == "model":
            continue
        plan = outbox_sync.claim_local_occurrence(due["id"], now, data_dir=base)
        if plan is None:
            continue
        try:
            _deliver_plan(plan, orchestrator, should_stop, base, now)
        except (OSError, RuntimeError, ValueError):
            _LOG.warning("Local plan %s failed", plan["id"], exc_info=True)
    if lane != "clock" and not should_stop():
        prebake_upcoming_plans(orchestrator, should_stop, data_dir=base, now=now, client=outbox_client, idle=idle)


def run_local_scheduler(orchestrator, should_stop) -> None:
    def loop(lane):
        while not should_stop():
            try:
                tick_local_plans(orchestrator, should_stop, lane=lane)
            except (OSError, RuntimeError, ValueError):
                _LOG.warning("Local schedule %s tick failed", lane, exc_info=True)
            for _ in range(20 if lane == "clock" else 45):
                if should_stop():
                    return
                sleep(1)

    Thread(target=loop, args=("model",), name="JarvisScheduledContent", daemon=True).start()
    loop("clock")
