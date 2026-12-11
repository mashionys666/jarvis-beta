"""Finalize a reply for its channel while preserving string callbacks."""

from __future__ import annotations

import re
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from app.config import clamp_boss_view
from app.style.clarity_check import asks_for_identifiers, check_clarity, prose_only
from app.style.clarity_rewrite import maybe_rewrite
from app.style.policy import TurnStylePolicy, _preferred_style, maybe_consume_hint, resolve_turn_style_policy
from app.tool_budget import strip_leaked_tool_markup
from core.i18n import get_lang
from core.paths import get_data_dir, require_plain_path
from core.reply_details import CHANNELS, remember_reply

if TYPE_CHECKING:
    from core.render.wechat_fmt import WeChatDelivery

_VISUAL = re.compile(r"(?im)^\s*\x60{3,}(?:circuit|flowchart|card)\b")

_PLAN_PROGRESS = re.compile(r"(?m)^\[PLAN_PROGRESS:[^\n\]]+\][ \t]*(?=\s*\Z)")
_COMPLETION = re.compile(
    r"(?:已|已经|刚)(?:[^。！？\n]{0,35})(?:完成|发布|发版|上线|部署|修复|交付|通过)"
    r"|\b(?:is now live|has (?:been )?(?:shipped|released|deployed|completed|fixed)|all checks passed)\b", re.I,
)


def _prepare_answer(
    raw: str, policy: TurnStylePolicy, channel: str, data_dir: Path | None, *, already_streamed: bool,
) -> str:
    if channel not in CHANNELS or not raw.strip():
        return raw
    started_at = time.monotonic()
    user_text = policy.user_text
    report = check_clarity(raw, user_text=user_text)
    archived = bool(report.flags and policy.reply_scope and remember_reply(
        channel, policy.reply_scope, policy.reply_turn, raw, data_dir=data_dir,
    ))
    shape = policy.shape
    if shape == "question" and _COMPLETION.search(prose_only(raw)[:160]):
        shape = "status"
    return maybe_rewrite(
        raw, shape=shape, flags=report.flags, user_text=user_text,
        identifiers_requested=asks_for_identifiers(user_text), may_wait=policy.may_rewrite and archived,
        already_streamed=channel == "desktop" and already_streamed, data_dir=data_dir, started_at=started_at,
    )


def _prepare_scheduled(full_reply: str, prompt: str, data_dir: Path | None) -> str:
    # Progress is consumed by the scheduler and must never reach the editor.
    marker = _PLAN_PROGRESS.search(full_reply)
    raw = full_reply[:marker.start()].rstrip() if marker else full_reply
    raw = strip_leaked_tool_markup(raw)
    policy = resolve_turn_style_policy(prompt, channel="scheduled", background_plan=True, data_dir=data_dir)
    policy = replace(policy, reply_scope=uuid4().hex, reply_turn=1)
    body = _prepare_answer(raw, policy, "scheduled", data_dir, already_streamed=False)
    return f"{body}\n{full_reply[marker.start():]}" if marker else body


class ChannelReply(str):
    """A string with turn-scoped metadata for channel adapters that consume it."""

    def __new__(
        cls, text: str, *, raw_markdown: str = "", images: list[Path] | None = None,
        wechat: WeChatDelivery | None = None,
    ):
        reply = super().__new__(cls, text)
        reply.raw_markdown = raw_markdown or text
        reply.images = images or []
        reply.wechat = wechat
        return reply


def visual_cache_dir(data_dir: Path | None = None) -> Path:
    root = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    return require_plain_path(root / "bg" / "visuals")


def finalize_channel_delivery(
    full_reply: str, *, style_policy: TurnStylePolicy | None = None, channel: str = "desktop",
    data_dir: Path | None = None, disclosure: str = "", provenance: str = "",
    scheduled_prompt: str | None = None, already_streamed: bool = False,
) -> str:
    if scheduled_prompt is not None:
        return _prepare_scheduled(full_reply, scheduled_prompt, data_dir)
    if style_policy is None:
        raise TypeError("A turn style policy is required for interactive delivery")
    if style_policy.max_lines is not None and _preferred_style(data_dir, None) != "concise":
        style_policy = replace(style_policy, max_lines=None)
    lang = get_lang(data_dir) if style_policy.allow_visual_aid else "zh-CN"
    raw = strip_leaked_tool_markup(full_reply)
    raw = _prepare_answer(raw, style_policy, channel, data_dir, already_streamed=already_streamed)
    visual = bool(_VISUAL.search(raw))
    hint = maybe_consume_hint(style_policy, data_dir=data_dir, has_visual=visual)
    if hint:
        raw = f"{raw.rstrip()}\n\n{hint}"
    out_dir = visual_cache_dir(data_dir) if visual and style_policy.allow_visual_aid else None
    if channel == "mobile":
        from core.render.wechat_fmt import render_wechat_delivery

        delivery = render_wechat_delivery(
            raw or full_reply, policy=style_policy, disclosure=disclosure,
            provenance="" if disclosure and style_policy.kind == "brief_action" else provenance,
            out_dir=out_dir, lang=lang,
        )
        return ChannelReply(delivery.plain_text, raw_markdown=raw, images=delivery.images, wechat=delivery)

    body, images = raw, []
    if visual:
        from core.render.diagram_png import extract_visual_blocks, render_visual_block

        body, blocks = extract_visual_blocks(raw)
        if out_dir is not None:
            for kind, content in blocks[:2]:
                if image := render_visual_block(kind, content, out_dir=out_dir, lang=lang):
                    images.append(image)
    if style_policy.max_lines is not None:
        body = clamp_boss_view(body or ("" if visual else full_reply),
                              style_policy.max_lines - bool(disclosure))
    if disclosure:
        body = f"{body.rstrip()}\n{disclosure}".lstrip()
        raw = f"{raw.rstrip()}\n\n{disclosure}".lstrip()
    if images or style_policy.max_lines is None:
        return ChannelReply(body, raw_markdown=raw, images=images)
    return body
