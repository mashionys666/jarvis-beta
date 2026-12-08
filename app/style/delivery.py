"""Finalize a reply for its channel while preserving string callbacks."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from app.config import clamp_boss_view
from app.style.policy import TurnStylePolicy, _preferred_style, maybe_consume_hint
from app.tool_budget import strip_leaked_tool_markup
from core.i18n import get_lang
from core.paths import get_data_dir, require_plain_path

if TYPE_CHECKING:
    from core.render.wechat_fmt import WeChatDelivery

_VISUAL = re.compile(r"(?im)^\s*\x60{3,}(?:circuit|flowchart|card)\b")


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
    full_reply: str, *, style_policy: TurnStylePolicy, channel: str = "desktop",
    data_dir: Path | None = None, disclosure: str = "", provenance: str = "",
) -> str:
    if style_policy.max_lines is not None and _preferred_style(data_dir, None) != "concise":
        style_policy = replace(style_policy, max_lines=None)
    lang = get_lang(data_dir) if style_policy.allow_visual_aid else "zh-CN"
    raw = strip_leaked_tool_markup(full_reply)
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
