"""Render the small, text-only visual block dialect into local PNG files."""

from __future__ import annotations

import hashlib
import io
import os
import re
import tempfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from core.render.markdown import CODE_FENCE, is_table_rule, table_cells

KINDS = frozenset({"circuit", "flowchart", "card"})
MAX_WIDTH = 900
MAX_PNG_BYTES = 250 * 1024
_MAX_INPUT = 12_000
_MAX_LINES = 48
_SCALE = 2
_BG = "#0f172a"
_PANEL = "#162237"
_LINE = "#334861"
_TEXT = "#f1f5f9"
_MUTED = "#b5c5d8"
_CYAN = "#67e8f9"
_AMBER = "#fcd34d"
_EMERALD = "#6ee7b7"

_ARROW = re.compile(r"\s*(?:-{1,3}>|=>|→|⇒)\s*")
_BULLET = re.compile(r"^(?:[-*+•]|\d{1,3}[.)、．])[ \t]*")
_SOURCE = re.compile(r"^(?:(?:v(?:cc|in|s|\d*)|bat(?:tery)?\d*|dc|ac)(?=$|[\s=(：:])|[+-]?\d+(?:\.\d+)?\s*[mkμµ]?v\b|电源)", re.I)
_GROUND = re.compile(r"^(?:gnd|ground|⏚|接地|地(?:线)?|0v)(?:$|[(\s])", re.I)
_COMPONENT = re.compile(r"^([A-Z]+)[ _-]?(\d+)?(?=$|[\s(（\[=:：])", re.I)

_FIELD_NAMES = {
    "title": "title", "标题": "title",
    "subtitle": "subtitle", "副标题": "subtitle",
    "notes": "notes", "note": "notes", "说明": "notes", "备注": "notes",
    "keypoints": "notes", "要点": "notes",
    "bullet": "bullet", "bullets": "bullet",
    "source": "source", "电源": "source",
    "loop": "loop", "main": "loop", "series": "loop", "主回路": "loop", "回路": "loop",
    "branch": "branch", "parallel": "branch", "支路": "branch", "并联": "branch",
    "columns": "columns", "列": "columns", "表头": "columns",
    "steps": "steps", "步骤": "steps",
    "current": "current", "电流": "current",
}
_NAMES = {
    "R": "resistor", "RES": "resistor", "RESISTOR": "resistor",
    "RV": "variable_r", "VR": "variable_r", "POT": "pot", "NTC": "thermistor", "PTC": "thermistor",
    "C": "capacitor", "CAP": "capacitor", "CAPACITOR": "capacitor", "CP": "polar_c", "EC": "polar_c",
    "L": "inductor", "IND": "inductor", "INDUCTOR": "inductor",
    "D": "diode", "DIODE": "diode", "LED": "led",
    "SBD": "schottky", "SD": "schottky", "SCHOTTKY": "schottky",
    "ZD": "zener", "ZENER": "zener", "TVS": "tvs",
    "Q": "npn", "NPN": "npn", "PNP": "pnp",
}
_CHINESE_COMPONENTS = {
    "可变电阻": "variable_r", "电位器": "pot", "热敏电阻": "thermistor", "电阻": "resistor",
    "电解电容": "polar_c", "极性电容": "polar_c", "电容": "capacitor", "电感": "inductor",
    "发光二极管": "led", "肖特基": "schottky", "稳压二极管": "zener", "稳压管": "zener",
    "瞬态抑制二极管": "tvs", "齐纳": "zener",
    "二极管": "diode", "三极管": "npn",
}


def extract_visual_blocks(raw: str) -> tuple[str, list[tuple[str, str]]]:
    """Remove complete recognized fences while preserving ordinary code fences."""
    clean: list[str] = []
    visuals: list[tuple[str, str]] = []
    pending: list[str] = []
    marker = kind = ""
    for line in raw.splitlines(keepends=True):
        if marker:
            pending.append(line)
            closing = line.strip()
            if len(closing) >= len(marker) and not closing.strip(marker[0]):
                if kind in KINDS:
                    visuals.append((kind, "".join(pending[1:-1]).strip()))
                    if clean and clean[-1].strip():
                        clean.append("\n")
                else:
                    clean.extend(pending)
                pending = []
                marker = kind = ""
            continue
        opening = CODE_FENCE.fullmatch(line.rstrip("\r\n"))
        if opening:
            marker, kind = opening.group(1), opening.group(2).lower()
            pending = [line]
        else:
            clean.append(line)
    clean.extend(pending)
    return "".join(clean).strip("\r\n"), visuals


@dataclass
class _Block:
    title: str = ""
    subtitle: str = ""
    notes: list[str] = field(default_factory=list)
    fields: dict[str, list[str]] = field(default_factory=dict)
    body: list[str] = field(default_factory=list)


def _parse_block(content: str) -> _Block:
    block = _Block()
    in_notes = False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, separator, value = line.replace("：", ":", 1).partition(":")
        name = _FIELD_NAMES.get(key.strip().lower()) if separator else None
        value = value.strip()
        if name in {"title", "subtitle"}:
            setattr(block, name, value)
        elif name == "notes":
            if value:
                block.notes.append(value)
        elif name:
            block.fields.setdefault(name, []).append(value)
        elif in_notes:
            block.notes.append(_BULLET.sub("", line))
        elif line.startswith("# ") and not block.title:
            block.title = line[2:].strip()
        else:
            block.body.append(line)
        if name:
            in_notes = name == "notes"
    return block


@lru_cache(maxsize=16)
def _font(size: int, bold: bool):
    from PIL import ImageFont

    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    windows = ("msyhbd.ttc", "msyh.ttc", "simhei.ttf") if bold else ("msyh.ttc", "simhei.ttf", "simsun.ttc")
    candidates = [win_fonts / name for name in windows]
    candidates += [
        Path("/usr/share/fonts/opentype/noto") / f"NotoSansCJK-{'Bold' if bold else 'Regular'}.ttc",
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path(f"DejaVuSans{'-Bold' if bold else ''}.ttf"),
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(str(path), size * _SCALE, layout_engine=ImageFont.Layout.BASIC)
        except OSError:
            continue
    return ImageFont.load_default()


class _Canvas:
    def __init__(self, width: int, height: int) -> None:
        from PIL import Image, ImageDraw

        self.image = Image.new("RGB", (width * _SCALE, height * _SCALE), _BG)
        self.draw = ImageDraw.Draw(self.image)
        self.width = width

    @staticmethod
    def _scale(values):
        return tuple(round(value * _SCALE) for value in values)

    def line(self, points, color: str = _CYAN, width: int = 3) -> None:
        self.draw.line([self._scale(point) for point in points], fill=color, width=width * _SCALE, joint="curve")

    def ellipse(self, box, fill=None, outline=None, width: int = 2) -> None:
        self.draw.ellipse(self._scale(box), fill=fill, outline=outline, width=width * _SCALE)

    def rect(self, box, fill: str, outline=None, radius: int = 0) -> None:
        self.draw.rounded_rectangle(self._scale(box), radius=radius * _SCALE, fill=fill,
                                    outline=outline, width=_SCALE)

    def arc(self, box, start: int, end: int, color: str = _CYAN) -> None:
        self.draw.arc(self._scale(box), start, end, fill=color, width=3 * _SCALE)

    def arrow(self, start, end, color: str = _AMBER, width: int = 3) -> None:
        x, y = end
        dx, dy = x - start[0], y - start[1]
        length = max(1, (dx * dx + dy * dy) ** 0.5)
        ux, uy = dx / length, dy / length
        tail_x, tail_y = x - ux * 9, y - uy * 9
        self.line([start, end], color, width)
        self.draw.polygon(
            [self._scale(point) for point in ((x, y), (tail_x + uy * 4.5, tail_y - ux * 4.5),
                                               (tail_x - uy * 4.5, tail_y + ux * 4.5))],
            fill=color,
        )

    @staticmethod
    @lru_cache(maxsize=2048)
    def measure(text: str, size: int, bold: bool = False) -> float:
        return _font(size, bold).getlength(text) / _SCALE

    def wrap(self, text: str, size: int, width: float, lines: int, bold: bool = False) -> list[str]:
        remaining = " ".join(text.split())
        result: list[str] = []
        for index in range(lines):
            if not remaining:
                break
            measured = self.measure(remaining, size, bold)
            if measured <= width:
                result.append(remaining)
                break
            final = index == lines - 1
            suffix = "…" if final else ""
            limit = width - self.measure(suffix, size, bold)
            low, high = 0, len(remaining) - 1
            guess = min(high, max(0, int(len(remaining) * limit / measured)))
            if self.measure(remaining[:guess], size, bold) > limit:
                high = max(0, guess - 1)
            elif self.measure(remaining[:guess + 1], size, bold) > limit:
                low = high = guess
            else:
                low = guess + 1
            while low < high:
                middle = (low + high + 1) // 2
                if self.measure(remaining[:middle], size, bold) <= limit:
                    low = middle
                else:
                    high = middle - 1
            split = max(1, low)
            if not final and (space := remaining.rfind(" ", 0, split + 1)) > 0:
                split = space
            result.append(remaining[:split].rstrip() + suffix)
            remaining = remaining[split:].lstrip()
        return result

    def text(
        self, x: float, y: float, value: str, size: int, color: str = _TEXT, *,
        bold: bool = False, width: float = 700, lines: int = 1, center: bool = False,
    ) -> None:
        for i, line in enumerate(self.wrap(value, size, width, lines, bold)):
            left = x - self.measure(line, size, bold) / 2 if center else x
            self.draw.text(self._scale((left, y + i * (size + 4))), line, fill=color,
                           font=_font(size, bold), anchor="lt")


def _header(canvas: _Canvas, block: _Block, default: str, accent: str) -> None:
    canvas.rect((32, 30, 38, 82), accent, radius=3)
    canvas.text(52, 29, block.title or default, 29, bold=True, width=canvas.width - 82)
    if block.subtitle:
        canvas.text(53, 67, block.subtitle, 16, _MUTED, width=canvas.width - 90)


def _notes(canvas: _Canvas, notes: list[str], y: int) -> None:
    for offset, note in enumerate(notes[:3]):
        top = y + offset * 37
        canvas.ellipse((38, top + 7, 44, top + 13), _AMBER)
        canvas.text(55, top + 1, note, 13, _MUTED, width=canvas.width - 94, lines=2)


@dataclass(frozen=True)
class _Component:
    kind: str
    name: str
    detail: str


def _component(token: str) -> _Component | None:
    shown = token.strip()
    match = _COMPONENT.match(shown)
    if match:
        prefix = match.group(1).upper()
        kind = _NAMES.get(prefix)
        detail = shown[match.end():].strip(" \t=:(（[)）]：")
        name = shown[:match.end()].strip()
    else:
        name = next((item for item in _CHINESE_COMPONENTS if shown.startswith(item)), "")
        kind = _CHINESE_COMPONENTS.get(name)
        detail = shown[len(name):].strip(" \t=:(（[)）]：")
    if not kind:
        return None
    lower = detail.lower()
    if kind == "diode":
        for terms, specific in (
            (("schottky", "肖特基", "sbd", "1n581", "ss14"), "schottky"),
            (("zener", "齐纳", "稳压"), "zener"),
            (("tvs", "瞬态抑制"), "tvs"),
            (("led", "发光"), "led"),
        ):
            if any(term in lower for term in terms):
                kind = specific
                break
    elif kind == "resistor":
        if any(term in lower for term in ("potentiometer", "电位器")):
            kind = "pot"
        elif any(term in lower for term in ("variable", "可调", "可变")):
            kind = "variable_r"
        elif any(term in lower for term in ("thermistor", "热敏", "ntc", "ptc")):
            kind = "thermistor"
    elif kind == "capacitor" and any(term in lower for term in ("polar", "电解", "极性")):
        kind = "polar_c"
    elif kind == "npn" and "pnp" in lower:
        kind = "pnp"
    return _Component(kind, name, detail)


def _terminal(token: str) -> bool:
    return bool(_SOURCE.match(token) or _GROUND.match(token))


def _split_circuit(line: str) -> list[str]:
    return [part for part in _ARROW.split(line) if part]


def _symbol(canvas: _Canvas, component: _Component, x: float, y: int) -> None:
    kind = component.kind

    def line(*points, color: str = _CYAN, width: int = 3) -> None:
        canvas.line([(x + dx, y + dy) for dx, dy in points], color, width)

    def arrow(start, end) -> None:
        canvas.arrow((x + start[0], y + start[1]), (x + end[0], y + end[1]), _AMBER, 2)

    if kind in {"resistor", "variable_r", "pot", "thermistor"}:
        line((-27, 0), (-21, 0), (-17, -8), (-10, 8), (-3, -8), (4, 8),
             (11, -8), (18, 8), (22, 0), (27, 0))
        if kind == "variable_r":
            arrow((-17, 16), (16, -16))
        elif kind == "pot":
            arrow((0, -22), (0, -7))
        elif kind == "thermistor":
            line((-13, 16), (-7, 16), (13, -16), color=_AMBER, width=2)
    elif kind in {"capacitor", "polar_c"}:
        line((-27, 0), (-6, 0))
        line((-6, -13), (-6, 13))
        line((6, 0), (27, 0))
        if kind == "polar_c":
            canvas.arc((x + 4, y - 14, x + 23, y + 14), 126, 234)
            line((-17, -11), (-9, -11), color=_AMBER, width=2)
            line((-13, -15), (-13, -7), color=_AMBER, width=2)
        else:
            line((6, -13), (6, 13))
    elif kind == "inductor":
        line((-27, 0), (-24, 0))
        for offset in (-24, -12, 0, 12):
            canvas.arc((x + offset, y - 10, x + offset + 12, y + 10), 180, 360)
        line((24, 0), (27, 0))
    elif kind in {"npn", "pnp"}:
        canvas.ellipse((x - 20, y - 20, x + 20, y + 20), outline=_LINE, width=1)
        line((-27, 0), (-20, 0), (-12, -6), (-5, 4))
        line((5, 4), (12, -6), (20, 0), (27, 0))
        line((-11, 4), (11, 4))
        line((0, 4), (0, 22))
        if kind == "npn":
            arrow((6, 2), (13, -8))
        else:
            arrow((13, -8), (6, 2))
    elif kind == "tvs":
        line((-27, 0), (-20, 0))
        line((-20, -9), (-20, 9), (-6, 0), (-20, -9))
        line((20, -9), (20, 9), (6, 0), (20, -9))
        line((20, 0), (27, 0))
        line((-6, 0), (6, 0))
        line((-10, -12), (-6, -8), (-6, 8), (-2, 12), color=_AMBER)
        line((10, -12), (6, -8), (6, 8), (2, 12), color=_AMBER)
    else:
        line((-27, 0), (-10, 0))
        line((-10, -11), (-10, 11), (10, 0), (-10, -11))
        line((10, 0), (27, 0))
        if kind == "zener":
            line((5, -13), (10, -10), (10, 10), (15, 13), color=_AMBER)
        elif kind == "schottky":
            line((14, -8), (14, -13), (10, -13), (10, 13), (6, 13), (6, 8), color=_AMBER)
        else:
            line((10, -13), (10, 13))
        if kind == "led":
            arrow((-3, -13), (6, -24))
            arrow((8, -13), (17, -24))


def _circuit(block: _Block, zh: bool) -> _Canvas | None:
    loop_lines = [*block.fields.get("loop", []), *block.body]
    tokens = [part for line in loop_lines for part in _split_circuit(line)]
    source_tokens = block.fields.get("source", [])
    source = next((token for token in [*source_tokens, *tokens] if token and (
        token in source_tokens or _SOURCE.match(token)
    )), "DC")
    main = [token for token in tokens if not _terminal(token)]
    branch_lines = block.fields.get("branch", [])[:3]
    branch_rows = [[token for token in _split_circuit(line) if not _terminal(token)] for line in branch_lines]
    rows = [[_component(token) for token in row[:8]] for row in [main, *branch_rows] if row]
    if not main or not rows or any(component is None for row in rows for component in row):
        return None

    first_y = 155
    bottom = first_y + (len(rows) - 1) * 115 + 135
    canvas = _Canvas(MAX_WIDTH, bottom + 72 + 37 * min(3, len(block.notes)))
    _header(canvas, block, "电路图" if zh else "Circuit", _CYAN)
    canvas.rect((30, 100, 870, bottom + 52), _PANEL, _LINE, radius=16)
    left, right = 85, 817
    source_y = bottom - 53
    canvas.line([(left, first_y), (left, source_y - 19)])
    canvas.line([(left, source_y + 19), (left, bottom), (right, bottom), (right, first_y)])
    canvas.ellipse((left - 19, source_y - 19, left + 19, source_y + 19), _PANEL, _CYAN)
    if re.match(r"ac\b|交流", source, re.I):
        canvas.text(left, source_y - 11, "~", 22, _AMBER, center=True)
    else:
        canvas.text(left, source_y - 12, "+", 12, _AMBER, center=True)
        canvas.text(left, source_y + 2, "−", 12, _AMBER, center=True)
    canvas.text(left + 29, source_y - 10, source, 15, _AMBER, bold=True, width=280)

    direction = " ".join(block.fields.get("current", [])).lower()
    backward = "逆时针" in direction or "counterclockwise" in direction or direction.strip() == "ccw"
    start, end = (first_y + 66, first_y + 31) if backward else (first_y + 31, first_y + 66)
    canvas.arrow((right, start), (right, end))
    canvas.text(right + 13, first_y + 40, "I", 15, _AMBER, bold=True)

    for index, row in enumerate(rows):
        y = first_y + index * 115
        badge = ("主回路" if zh else "Main loop") if index == 0 else (
            f"支路 {index}" if zh else f"Branch {index}"
        )
        canvas.text(left, y - 43, badge, 13, _EMERALD, bold=True)
        slot = (right - left) / len(row)
        cursor = left
        for i, component in enumerate(row):
            assert component is not None
            x = left + (i + 0.5) * slot
            canvas.line([(cursor, y), (x - 27, y)])
            _symbol(canvas, component, x, y)
            cursor = x + 27
            canvas.text(x, y + 29, component.name, 16, _TEXT, bold=True, width=slot - 12, center=True)
            canvas.text(x, y + 51, component.detail, 13, _MUTED, width=slot - 12, lines=2, center=True)
        canvas.line([(cursor, y), (right, y)])
        if index:
            for x in (left, right):
                canvas.ellipse((x - 4, y - 4, x + 4, y + 4), _CYAN)

    ground = (left + right) // 2
    canvas.line([(ground, bottom), (ground, bottom + 20)])
    for i, half in enumerate((14, 9, 4)):
        y = bottom + 20 + i * 6
        canvas.line([(ground - half, y), (ground + half, y)])
    canvas.text(ground + 24, bottom + 17, "GND", 13, _EMERALD, bold=True)
    _notes(canvas, block.notes, bottom + 62)
    return canvas


def _flowchart(block: _Block, zh: bool) -> _Canvas | None:
    steps: list[str] = []
    nodes: dict[str, str] = {}
    for line in [*block.fields.get("steps", []), *block.body]:
        chain = _ARROW.split(line)
        if len(chain) == 1:
            if line:
                steps.append(_BULLET.sub("", line))
            continue
        for item in chain:
            match = re.fullmatch(r"([\w.-]+)\s*[\[({](.+)[\])}]", item)
            if match:
                key, text = match.groups()
                if key not in nodes:
                    steps.append(text.strip('"'))
                nodes[key] = text
            elif item and item not in nodes:
                steps.append(item)
                nodes[item] = item
    steps = steps[:10]
    if not steps:
        return None
    notes = block.notes[:3]
    step_pitch = 56 if len(steps) > 6 else 60
    canvas = _Canvas(MAX_WIDTH, 110 + step_pitch * len(steps) + 37 * len(notes))
    _header(canvas, block, "流程图" if zh else "Flowchart", _EMERALD)
    for i, text in enumerate(steps):
        y = 99 + i * step_pitch
        if i:
            canvas.arrow((66, y - step_pitch + 46), (66, y + 10), _CYAN, width=2)
        canvas.rect((98, y, MAX_WIDTH - 35, y + step_pitch - 7), _PANEL, _LINE, radius=9)
        canvas.ellipse((49, y + 11, 83, y + 45), _CYAN)
        canvas.text(66, y + 19, str(i + 1), 16, _BG, bold=True, center=True)
        canvas.text(117, y + 7, text, 17, width=MAX_WIDTH - 173, lines=2)
    _notes(canvas, notes, 104 + step_pitch * len(steps))
    return canvas


def _card(block: _Block, zh: bool) -> _Canvas | None:
    columns = block.fields.get("columns")
    headings = table_cells(columns[0]) if columns else []
    rows: list[list[str]] = []
    bullets: list[str] = []
    for line in [*block.body, *block.fields.get("bullet", [])]:
        if "|" in line and (headings or line.startswith("|") or line.endswith("|")):
            cells = table_cells(line)
            if is_table_rule(cells):
                continue
            if not headings:
                headings = cells
            elif cells:
                rows.append(cells)
        else:
            bullets.append(_BULLET.sub("", line))
    headings = headings[:5]
    rows = rows[:9] if headings else []
    bullets = bullets[:max(0, 10 - len(rows))]
    if not rows and not bullets:
        return None
    notes = block.notes[:3]
    table_height = (40 + 52 * len(rows)) if rows else 0
    width = MAX_WIDTH
    canvas = _Canvas(width, 124 + table_height + 52 * len(bullets) + 37 * len(notes))
    _header(canvas, block, "速查卡" if zh else "Reference card", _AMBER)
    y = 99
    if rows:
        column_width = 836 / len(headings)
        canvas.rect((32, y, 868, y + table_height), _PANEL, _LINE, radius=12)
        for i, heading in enumerate(headings):
            x = 32 + i * column_width
            if i:
                canvas.line([(x, y + 10), (x, y + table_height - 10)], _LINE, 1)
            canvas.text(x + 13, y + 11, heading, 17, _AMBER, bold=True, width=column_width - 25)
        for i, row in enumerate(rows):
            top = y + 40 + 52 * i
            canvas.line([(32, top), (868, top)], _LINE, 1)
            for j, cell in enumerate(row[:len(headings)]):
                canvas.text(45 + j * column_width, top + 8, cell, 15, width=column_width - 24, lines=2)
        y += table_height + 8
    if bullets:
        canvas.rect((32, y, width - 32, y + 52 * len(bullets)), _PANEL, _LINE, radius=12)
    for i, item in enumerate(bullets):
        top = y + 52 * i
        canvas.ellipse((49, top + 17, 56, top + 24), _EMERALD)
        canvas.text(68, top + 10, item, 17, width=width - 114, lines=2)
    _notes(canvas, notes, y + 52 * len(bullets) + 12)
    return canvas


_RENDERERS = {"circuit": _circuit, "flowchart": _flowchart, "card": _card}


def _encode_png(canvas: _Canvas) -> bytes | None:
    from PIL import Image

    width, height = canvas.image.size
    image = canvas.image.resize((width // _SCALE, height // _SCALE), Image.Resampling.LANCZOS)
    palettes = (128, 64) if image.height >= 600 else (None, 128, 64)
    for colors in palettes:
        candidate = image if colors is None else image.quantize(colors=colors, method=Image.Quantize.FASTOCTREE)
        buffer = io.BytesIO()
        candidate.save(buffer, format="PNG", compress_level=3)
        if buffer.tell() <= MAX_PNG_BYTES:
            return buffer.getvalue()
    return None


def _visual_filename(kind: str, content: str, lang: str) -> str:
    zh = lang.lower().startswith("zh")
    digest = hashlib.sha256(f"6\n{zh}\n{kind}\n{content}".encode("utf-8")).hexdigest()[:24]
    return f"{kind}-{digest}.png"


def render_visual_block(kind: str, content: str, *, out_dir: Path, lang: str = "zh-CN") -> Path | None:
    """Return the cached or newly rendered PNG path for one valid visual block."""
    kind = kind.lower()
    renderer = _RENDERERS.get(kind)
    content = content.strip()
    if not renderer or not content or len(content) > _MAX_INPUT or len(content.splitlines()) > _MAX_LINES:
        return None
    zh = lang.lower().startswith("zh")
    temporary = None
    try:
        out_dir = Path(out_dir)
        path = out_dir / _visual_filename(kind, content, lang)
        if path.is_file() and 0 < path.stat().st_size <= MAX_PNG_BYTES:
            return path
        canvas = renderer(_parse_block(content), zh)
        payload = _encode_png(canvas) if canvas else None
        if payload is None:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=out_dir, suffix=".tmp", delete=False) as temp:
            temporary = Path(temp.name)
            temp.write(payload)
        temporary.replace(path)
        return path
    except (ImportError, OSError, ValueError):
        return None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
