"""Shared Markdown tokens for the local reader and Tk chat bubbles."""

from __future__ import annotations

import re
from collections.abc import Iterator

HEADING = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
ORDERED_ITEM = re.compile(r"^[ \t]*(\d{1,9}|[一二三四五六七八九十]+)([.)](?=[ \t])|[、．）])[ \t]*(?=\S)")
UNORDERED_ITEM = re.compile(r"^[ \t]*[-+*•][ \t]+(?=\S)")
CODE_FENCE = re.compile(r"^[ \t]*(\x60{3,}|~{3,})[ \t]*([^ \t\r\n]*)[^\r\n]*$")
INLINE_PATTERN = re.compile(
    r"(?P<code>\x60[^\x60\n]+\x60)|(?P<bold>\*\*[^*\n]+\*\*)"
    r"|(?P<link>(?P<image>!)?\[(?P<label>[^\]\n]*)\]\((?P<target>(?:[^()\n]|\([^()\n]*\))*)\))"
    r"|<(?P<angle>https?://[^<>\s]+)>|(?P<bare>https?://[^\s<>]+)"
    r"|(?P<emphasis>(?<!\*)\*[^*\n]+\*(?!\*))",
    re.I,
)

_CELL_SEPARATOR = re.compile(r"(?<!\\)\|")


def table_cells(line: str) -> list[str]:
    """Split a Markdown table row and retain escaped pipes within cells."""
    cells = _CELL_SEPARATOR.split(line.strip())
    if cells and not cells[0]:
        cells.pop(0)
    if cells and not cells[-1]:
        cells.pop()
    return [cell.strip().replace(r"\|", "|") for cell in cells]


def is_table_rule(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells)


def starts_table(lines: list[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    first, following = lines[index:index + 2]
    return "|" in first and "|" in following and bool(table_cells(first)) and (
        is_table_rule(table_cells(following)) or (first.lstrip().startswith("|") and following.lstrip().startswith("|"))
    )


def inline_tokens(line: str) -> Iterator[tuple[str, str, str]]:
    """Yield text, emphasis, code, and links with ordinary text kept intact."""
    offset = 0
    for match in INLINE_PATTERN.finditer(line):
        if match.start() > offset:
            yield "text", line[offset:match.start()], ""
        offset = match.end()
        if match["link"]:
            target = match["target"].strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            yield ("image" if match["image"] else "link"), match["label"], target
        elif match["angle"]:
            yield "link", match["angle"], match["angle"]
        elif match["bare"]:
            bare = match["bare"]
            url = bare.rstrip(".,;:!?。，；：！？")
            if url.endswith(")") and url.count(")") > url.count("("):
                url = url[:-1]
            yield "link", url, url
            if len(bare) > len(url):
                yield "text", bare[len(url):], ""
        elif match["bold"]:
            yield "bold", match["bold"][2:-2], ""
        else:
            kind = "emphasis" if match["emphasis"] else "code"
            yield kind, match[kind][1:-1], ""
    if offset < len(line):
        yield "text", line[offset:], ""
