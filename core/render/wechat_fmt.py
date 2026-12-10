"""Turn assistant Markdown into WeChat text and local image attachments."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

from core.render.links import MARKDOWN_LINK, safe_https_url

if TYPE_CHECKING:
    from app.style.policy import TurnStylePolicy

_MAX_BYTES = 1800
_ANCHOR = re.compile(r'<a href="[^"]+">([^<]*)</a>')
_FENCE = re.compile(r"^\s*(?:\x60{3,}|~{3,})")
_HEADING = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_UNORDERED = re.compile(r"^([ \t]*)(?:[-+*]|[•·])\s+(.+)")
_ORDERED = re.compile(r"^\s*(\d+)[.)]\s+")
_EMPHASIS = re.compile(r"(\*\*|__|~~|\x60+)(.+?)\1")
_SINGLE_EMPHASIS = re.compile(r"(?<!\w)([*_])([^*_\n]+)\1(?!\w)")
_BROKEN_LINK = re.compile(r"!?\[([^\]\n]+)\]\([^\s)]*\)?")
_TEXT_UNIT = re.compile(r"&(?:#[0-9]+|[a-z]+);|.", re.DOTALL)
_ANCHOR_LIKE = re.compile(r"<(?=/\s*a\b|a\b)", re.IGNORECASE)


def _plain_wechat(text: str) -> str:
    return _ANCHOR_LIKE.sub("＜", text)


@dataclass(slots=True)
class WeChatDelivery:
    chunks: list[str]
    images: list[Path]
    plain_text: str


def _inline(text: str) -> str:
    text = _EMPHASIS.sub(r"\2", text)
    return _SINGLE_EMPHASIS.sub(r"\2", text).replace(chr(96), "")


def _inline_links(line: str) -> str:
    rendered = []
    start = 0
    for link in MARKDOWN_LINK.finditer(line):
        rendered.append(_plain_wechat(_inline(_BROKEN_LINK.sub(r"\1", line[start:link.start()]))))
        label, target = link.groups()
        label = escape(_inline(label), quote=True)
        url = safe_https_url(target)
        rendered.append(f'<a href="{escape(url, quote=True)}">{label}</a>' if url else label)
        start = link.end()
    rendered.append(_plain_wechat(_inline(_BROKEN_LINK.sub(r"\1", line[start:]))))
    return "".join(rendered)


def _clean_markdown(text: str, *, structured: bool) -> str:
    lines = []
    number = 0
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            lines.append(_plain_wechat(line))
            continue
        if not line.strip():
            if lines and lines[-1]:
                lines.append("")
            continue
        if heading := _HEADING.match(line):
            number = 0
            line = f"【{heading[1]}】"
        elif ordered := _ORDERED.match(line):
            number = int(ordered[1])
        elif bullet := _UNORDERED.match(line):
            if structured and not bullet[1]:
                number += 1
                line = f"{number}. {bullet[2]}"
            else:
                line = f"• {bullet[2]}"
        lines.append(_inline_links(line.rstrip()))
    return "\n".join(lines).strip()


def _byte_size(text: str) -> int:
    return len(text.encode("utf-8"))


def _split_long(text: str, limit: int) -> list[str]:
    """Prefer line and word boundaries, without breaking UTF-8 or anchor markup."""
    parts = []
    buffer = ""
    size = 0
    pieces = re.split(r'(<a href="[^"]+">[^<]*</a>|\s+)', text)
    for piece in pieces:
        if _byte_size(piece) > limit:
            match = _ANCHOR.fullmatch(piece)
            units = _TEXT_UNIT.findall(match[1] if match else piece)
        else:
            units = (piece,)
        for unit in units:
            nbytes = _byte_size(unit)
            if size + nbytes > limit:
                if buffer.strip():
                    parts.append(buffer.strip())
                buffer, size = "", 0
            if unit.isspace() and not buffer:
                continue
            buffer += unit
            size += nbytes
    if buffer.strip():
        parts.append(buffer.strip())
    return parts


def chunk_wechat_text(text: str, *, limit: int = _MAX_BYTES) -> list[str]:
    """Fit complete paragraphs into numbered chunks, retaining every content character."""
    text = text.strip()
    if not text:
        return []
    if _byte_size(text) <= limit:
        return [text]
    payload_limit = limit - 20
    chunks = []
    current = ""
    for paragraph in re.split(r"\n{2,}", text):
        parts = [paragraph] if _byte_size(paragraph) <= payload_limit else _split_long(paragraph, payload_limit)
        for part in parts:
            joined = f"{current}\n\n{part}" if current else part
            if _byte_size(joined) > payload_limit:
                chunks.append(current)
                current = part
            else:
                current = joined
    if current:
        chunks.append(current)
    return [f"({index}/{len(chunks)})\n{chunk}" for index, chunk in enumerate(chunks, 1)]


def render_wechat_delivery(
    raw_text: str, *, policy: TurnStylePolicy, provenance: str = "", disclosure: str = "",
    out_dir: Path | None = None, lang: str = "zh-CN",
) -> WeChatDelivery:
    from app.config import _unescape_prose_html_entities, format_wechat_body
    from app.tool_budget import strip_leaked_tool_markup

    images: list[Path] = []
    clean = _unescape_prose_html_entities(strip_leaked_tool_markup(raw_text))
    if re.search(r"(?im)^\s*\x60{3,}(?:circuit|flowchart|card)\b", clean):
        from core.render.diagram_png import extract_visual_blocks, render_visual_block

        clean, blocks = extract_visual_blocks(clean)
        if policy.allow_visual_aid and blocks:
            if out_dir is None:
                from app.style.delivery import visual_cache_dir
                out_dir = visual_cache_dir()
            for kind, content in blocks[:2]:
                if image := render_visual_block(kind, content, out_dir=out_dir, lang=lang):
                    images.append(image)
    structured = policy.kind != "brief_action"
    if not structured:
        clean = format_wechat_body(clean, max_lines=policy.max_lines or 4)
    clean = _clean_markdown(clean, structured=structured)
    tail = "\n".join(_plain_wechat(value.strip()) for value in (disclosure, provenance) if value.strip())
    fallback = ("See the diagram." if lang == "en" else "请看配图。") if images else (
        "Done." if lang == "en" else "已完成。"
    )
    body = (clean or fallback) + ((("\n\n" if structured else "\n") + tail) if tail else "")
    return WeChatDelivery(chunk_wechat_text(body), images, body)
