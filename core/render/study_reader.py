"""Build and open a self-contained HTML study reader for a desktop reply."""

from __future__ import annotations

import base64
import hashlib
import re
import tempfile
from collections.abc import Iterable
from html import escape
from pathlib import Path

from core.render.diagram_png import KINDS, _visual_filename
from core.render.links import safe_https_url
from core.render.markdown import (
    CODE_FENCE, HEADING, ORDERED_ITEM, UNORDERED_ITEM, inline_tokens, is_table_rule, starts_table, table_cells,
)

_MAX_IMAGES = 12
_MAX_IMAGE_BYTES = 1_000_000
_INLINE_TAGS = {"bold": "strong", "emphasis": "em", "code": "code"}
_HORIZONTAL_RULE = re.compile(r"^[ \t]{0,3}(?:-{3,}|\*{3,}|_{3,})[ \t]*$")

_STYLE = """
:root{color-scheme:dark;font-family:"Microsoft YaHei UI","PingFang SC",system-ui,sans-serif;
  background:#0b1120;color:#e2e8f0;font-synthesis:none}
*{box-sizing:border-box}
body{margin:0;line-height:1.7}
button{border:1px solid #384b64;border-radius:8px;padding:6px 12px;background:#162235;
  color:#e2e8f0;font:inherit;cursor:pointer}
button:hover,button:focus-visible{border-color:#67e8f9;color:#67e8f9}
button:focus-visible,a:focus-visible{outline:2px solid #67e8f9;outline-offset:3px}
.toolbar{position:sticky;top:0;z-index:1;background:#0f172a;border-bottom:1px solid #26364d}
.tools{max-width:1020px;min-height:60px;margin:auto;padding:9px 24px;display:flex;align-items:center;
  gap:8px;flex-wrap:wrap}
.tools span:first-child{font-weight:650;color:#a5f3fc;margin-right:auto}
#zoom-level{min-width:4.5ch;text-align:center;font-variant-numeric:tabular-nums}
main{max-width:920px;padding:34px 24px 60px;margin:auto;overflow-wrap:anywhere}
.page-title{margin:0 0 24px;padding-left:14px;border-left:4px solid #67e8f9;color:#f8fafc}
h1,h2,h3,h4,h5,h6{line-height:1.28;margin:1.4em 0 .5em;color:#e0f2fe}
h1{font-size:2.05rem}h2{font-size:1.55rem}h3{font-size:1.25rem}
p,ul,ol,pre,blockquote,figure{margin:0 0 1em}
li+li{margin-top:.35em}
a{color:#67e8f9;text-underline-offset:3px}a:visited{color:#c4b5fd}
strong{color:#f1f5f9}
code,pre{font-family:Consolas,"Cascadia Mono",monospace}
code{background:#17253a;padding:2px 4px;border-radius:4px;color:#a7f3d0}
pre{overflow:auto;max-width:100%;padding:14px;border:1px solid #294058;border-radius:10px;background:#142033}
pre code{padding:0;background:transparent;color:inherit}
hr{border:0;border-top:1px solid #2c415a;margin:1.5em 0}
blockquote{border-left:3px solid #475569;padding:.3em .85em;color:#cbd5e1}
.table-scroll{max-width:100%;overflow:auto;margin:.9em 0 1.25em}
table{border-collapse:collapse;width:100%;min-width:320px}
td,th{padding:.6em .7em;border:1px solid #34485e;text-align:left;vertical-align:top}
th{background:#17283e;color:#fcd34d}tbody tr:nth-child(even){background:#111c2e}
figure{position:relative;margin:1em 0 1.25em}
.image-button{display:block;position:relative;padding:0;border:0;background:transparent;max-width:100%;
  border-radius:12px;overflow:hidden}
.image-button img{display:block;max-width:100%;height:auto}
.image-button svg{position:absolute;right:10px;bottom:10px;width:34px;height:34px;padding:7px;border-radius:7px;
  color:#e0f2fe;background:#0b1120}
dialog{border:1px solid #415a76;border-radius:12px;background:#101b2d;color:inherit;width:min(96vw,1100px);
  max-width:96vw;max-height:94vh;padding:0}
dialog::backdrop{background:#060a14e6}
.dialog-tools{display:flex;align-items:center;gap:8px;padding:10px;border-bottom:1px solid #2c415a}
.dialog-tools #close-preview{margin-left:auto}
.preview-frame{overflow:auto;padding:12px;max-height:79vh}
.preview-frame img{display:block;max-width:100%;margin:auto}
.hidden-source{position:fixed;left:-10000px;bottom:0;width:1px;height:1px;opacity:0}
@media(max-width:600px){main,.tools{padding-left:14px;padding-right:14px}.tools span:first-child{width:100%}}
"""

_SCRIPT = """
const main = document.querySelector('main');
const level = document.querySelector('#zoom-level');
let zoom = 100;
document.querySelectorAll('[data-zoom]').forEach(button => {
  button.addEventListener('click', () => {
    zoom = Math.max(70, Math.min(220, zoom + Number(button.dataset.zoom)));
    main.style.zoom = zoom / 100;
    level.textContent = zoom + '%';
  });
});
level.addEventListener('click', () => {
  zoom = 100;
  main.style.zoom = 1;
  level.textContent = '100%';
});
const copyButton = document.querySelector('#copy');
copyButton.addEventListener('click', async () => {
  const source = document.querySelector('#markdown-source');
  let copied = false;
  try {
    await navigator.clipboard.writeText(source.value);
    copied = true;
  } catch {
    source.focus();
    source.select();
    copied = document.execCommand('copy');
    copyButton.focus();
  }
  if (copied) {
    copyButton.textContent = copyButton.dataset.copied;
    setTimeout(() => { copyButton.textContent = copyButton.dataset.label; }, 1400);
  }
});
const preview = document.querySelector('#visual-preview');
const previewImg = preview.querySelector('img');
const previewFrame = preview.querySelector('.preview-frame');
let imageScale = 1;
document.querySelectorAll('.image-button').forEach(button => {
  button.addEventListener('click', () => {
    const image = button.querySelector('img');
    imageScale = 1;
    previewImg.src = image.src;
    previewImg.alt = image.alt;
    previewImg.style.width = '';
    previewImg.style.maxWidth = '100%';
    preview.showModal();
    previewFrame.scrollTop = 0;
    previewFrame.scrollLeft = 0;
  });
});
document.querySelectorAll('[data-image-zoom]').forEach(button => {
  button.addEventListener('click', () => {
    imageScale = Math.max(0.5, Math.min(3, imageScale + Number(button.dataset.imageZoom)));
    previewImg.style.maxWidth = 'none';
    previewImg.style.width = Math.round(previewImg.naturalWidth * imageScale) + 'px';
  });
});
document.querySelector('#close-preview').addEventListener('click', () => preview.close());
preview.addEventListener('close', () => { previewImg.removeAttribute('src'); });
"""

_ZOOM_ICON = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">'
    '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4.5 4.5M7.5 10.5h6m-3-3v6"/></svg>'
)


def _inline_html(line: str) -> str:
    parts: list[str] = []
    for kind, value, target in inline_tokens(line):
        safe = escape(value)
        if kind == "link" and (url := safe_https_url(target)):
            safe = f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{safe}</a>'
        elif kind in _INLINE_TAGS:
            tag = _INLINE_TAGS[kind]
            safe = f"<{tag}>{safe}</{tag}>"
        parts.append(safe)
    return "".join(parts)


def _take_table(lines: list[str], start: int) -> tuple[str, int]:
    headers = table_cells(lines[start])
    index = start + 1
    if "|" in lines[index] and is_table_rule(table_cells(lines[index])):
        index += 1
    head = "".join(f'<th scope="col">{_inline_html(cell)}</th>' for cell in headers)
    rows: list[str] = []
    while index < len(lines) and "|" in lines[index] and lines[index].strip():
        cells = table_cells(lines[index])
        cells = (cells + [""] * len(headers))[:len(headers)]
        rows.append("<tr>" + "".join(f"<td>{_inline_html(cell)}</td>" for cell in cells) + "</tr>")
        index += 1
    return (
        f'<div class="table-scroll"><table><thead><tr>{head}</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>', index,
    )


def needs_study_reader(markdown: str) -> bool:
    """Detect a reply whose rendered sections or table justify the reader shortcut."""
    lines = markdown.splitlines()
    marker = ""
    for index, line in enumerate(lines):
        if marker:
            stripped = line.strip()
            if len(stripped) >= len(marker) and not stripped.strip(marker[0]):
                marker = ""
            continue
        fence = CODE_FENCE.fullmatch(line)
        if fence:
            marker = fence[1]
            continue
        if HEADING.fullmatch(line) or starts_table(lines, index):
            return True
    return False


def study_reader_title(markdown: str, fallback: str) -> str:
    """Use the first visible heading as the reader window title."""
    marker = ""
    for line in markdown.splitlines():
        if marker:
            closing = line.strip()
            if len(closing) >= len(marker) and not closing.strip(marker[0]):
                marker = ""
        elif fence := CODE_FENCE.fullmatch(line):
            marker = fence[1]
        elif heading := HEADING.fullmatch(line):
            title = "".join(value for _, value, _ in inline_tokens(heading[2])).strip()
            if title:
                return title[:120]
    return fallback


def _markdown_html(markdown: str, title: str, images: dict[str, str], lang: str) -> str:
    lines = markdown.splitlines()
    parts: list[str] = []
    paragraph: list[str] = []
    index = 0

    def flush_paragraph() -> None:
        if paragraph:
            parts.append("<p>" + "<br>\n".join(paragraph) + "</p>")
            paragraph.clear()

    while index < len(lines):
        line = lines[index]
        if not line.strip():
            flush_paragraph()
            index += 1
            continue
        if fence := CODE_FENCE.fullmatch(line):
            flush_paragraph()
            index += 1
            code: list[str] = []
            marker, kind = fence[1], fence[2].lower()
            while index < len(lines):
                closing = lines[index].strip()
                if len(closing) >= len(marker) and not closing.strip(marker[0]):
                    break
                code.append(lines[index])
                index += 1
            content = "\n".join(code)
            image_key = _visual_filename(kind, content.strip(), lang) if kind in KINDS else ""
            if image := images.pop(image_key, ""):
                parts.append(image)
            else:
                parts.append(f"<pre><code>{escape(content)}</code></pre>")
        elif heading := HEADING.fullmatch(line):
            flush_paragraph()
            if parts or heading[2] != title:
                level = len(heading[1])
                parts.append(f"<h{level}>{_inline_html(heading[2])}</h{level}>")
        elif starts_table(lines, index):
            flush_paragraph()
            table, index = _take_table(lines, index)
            parts.append(table)
            continue
        elif (ordered := ORDERED_ITEM.match(line)) or UNORDERED_ITEM.match(line):
            flush_paragraph()
            matcher = ORDERED_ITEM if ordered else UNORDERED_ITEM
            tag = "ol" if ordered else "ul"
            start = f' start="{ordered[1]}"' if ordered and ordered[1].isascii() and int(ordered[1]) != 1 else ""
            items: list[str] = []
            while index < len(lines) and (item := matcher.match(lines[index])):
                items.append(f"<li>{_inline_html(lines[index][item.end():])}</li>")
                index += 1
            parts.append(f"<{tag}{start}>{''.join(items)}</{tag}>")
            continue
        elif _HORIZONTAL_RULE.fullmatch(line):
            flush_paragraph()
            parts.append("<hr>")
        elif line.lstrip().startswith("> "):
            flush_paragraph()
            parts.append("<blockquote>" + _inline_html(line.lstrip()[2:]) + "</blockquote>")
        else:
            paragraph.append(_inline_html(line))
        index += 1
    flush_paragraph()
    parts.extend(images.values())
    return "\n".join(parts)


def _image_mime(payload: bytes) -> str | None:
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    return None


def _embedded_images(images: Iterable[Path | str], label: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for index, image in enumerate(images):
        if index >= _MAX_IMAGES:
            break
        try:
            path = Path(image)
            if not path.is_file():
                continue
            with path.open("rb") as handle:
                payload = handle.read(_MAX_IMAGE_BYTES + 1)
        except (OSError, TypeError, ValueError):
            continue
        if len(payload) > _MAX_IMAGE_BYTES or not (mime := _image_mime(payload)):
            continue
        data = base64.b64encode(payload).decode("ascii")
        alt = escape(f"{label} {index + 1}", quote=True)
        result[path.name] = (
            f'<figure><button class="image-button" type="button" aria-label="{alt}">'
            f'<img src="data:{mime};base64,{data}" alt="{alt}">{_ZOOM_ICON}</button></figure>'
        )
    return result


def build_study_reader_html(
    title: str, raw_markdown: str, images: Iterable[Path | str] = (), *, lang: str = "zh-CN"
) -> str:
    """Build an offline study reader, with only safe HTTPS links and embedded local images."""
    zh = lang.lower().startswith("zh")
    language = "zh-CN" if zh else "en"
    reader, copy, copied, graphic, close = (
        ("研读页", "复制原文", "已复制", "查看图示", "关闭") if zh else
        ("Study reader", "Copy source", "Copied", "View diagram", "Close")
    )
    zoom_in, zoom_out, reset = (
        ("放大", "缩小", "恢复默认大小") if zh else ("Zoom in", "Zoom out", "Reset zoom")
    )
    title = title.strip() or reader
    safe_title = escape(title)
    body = _markdown_html(raw_markdown, title, _embedded_images(images, graphic), lang)
    return f"""<!doctype html>
<html lang="{language}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{safe_title}</title>
<style>{_STYLE}</style>
</head>
<body>
<header class="toolbar"><div class="tools">
<span>{reader}</span>
<button type="button" data-zoom="-10" aria-label="{zoom_out}">−</button>
<button id="zoom-level" type="button" aria-label="{reset}">100%</button>
<button type="button" data-zoom="10" aria-label="{zoom_in}">+</button>
<button id="copy" type="button" data-label="{copy}" data-copied="{copied}">{copy}</button>
</div></header>
<main><h1 class="page-title">{safe_title}</h1>
{body}</main>
<dialog id="visual-preview"><div class="dialog-tools">
<button type="button" data-image-zoom="-0.25" aria-label="{zoom_out}">−</button>
<button type="button" data-image-zoom="0.25" aria-label="{zoom_in}">+</button>
<button id="close-preview" type="button">{close}</button>
</div><div class="preview-frame"><img alt=""></div></dialog>
<textarea id="markdown-source" class="hidden-source" tabindex="-1" readonly aria-hidden="true">
{escape(raw_markdown)}</textarea>
<script>{_SCRIPT}</script>
</body>
</html>
"""


def write_study_reader(
    title: str,
    raw_markdown: str,
    images: Iterable[Path | str] = (),
    *,
    out_dir: Path,
    lang: str = "zh-CN",
) -> Path:
    """Write a reader to disk without starting a GUI."""
    html = build_study_reader_html(title, raw_markdown, images, lang=lang)
    digest = hashlib.sha256(html.encode("utf-8")).hexdigest()[:24]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"study-{digest}.html"
    if target.is_file():
        return target
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=out_dir, suffix=".tmp", delete=False, mode="w", encoding="utf-8") as temp:
            temporary = Path(temp.name)
            temp.write(html)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def open_study_reader(title: str, raw_markdown: str, images: Iterable[Path | str]) -> dict:
    """Open the local reader through the same window shell as the cockpit."""
    from app.cockpit_window import open_cockpit
    from core.i18n import get_lang
    from core.paths import get_data_dir

    out_dir = get_data_dir(auto_bootstrap=False) / "workspace" / "study-reader"
    target = write_study_reader(title, raw_markdown, images, out_dir=out_dir, lang=get_lang())
    return open_cockpit(url=target.resolve().as_uri(), title=title, width=1020, height=820, ensure_server=False)
