"""Local, deterministic signals for hard-to-read conversational replies."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

IDENTIFIER_WINDOW = 100
IDENTIFIERS_PER_WINDOW = 3
MAX_SENTENCE_CHARS = 65
TERM_RUN_LENGTH = 4
BOLD_LABEL_RUN_LENGTH = 3

with Path(__file__).with_name("clarity_terms.toml").open("rb") as _handle:
    TERMS = tomllib.load(_handle)

_FENCE = re.compile(r"(?m)^[ \t]{0,3}(?P<fence>\x60{3,}|~{3,})[^\n]*(?:\n|$)")
_INDENTED_CODE = re.compile(r"(?m)(?:\A|(?<=\n\n))(?:(?: {4}|\t)[^\n]*(?:\n|$))+")
_MARKDOWN_QUOTE = re.compile(r"(?m)^(?:[ \t]{0,3}>[^\n]*(?:\n|$))+")
_QUOTED = re.compile(r"""「[^」\n]+」|『[^』\n]+』|“[^”\n]+”|‘[^’\n]+’|"[^"\n]+"|(?<!\w)'[^'\n]+'(?!\w)""")
_TABLE_ROW = re.compile(r"(?m)^[ \t]*(?:\|[^\n]*\|[^\n]*|[^|\n]+\|[^|\n]+(?:\|[^|\n]*)*)$")
_TABLE_RULE = re.compile(r"[ \t]*:?-{3,}:?[ \t]*")
_IDENTIFIERS = re.compile(
    r"\x60+[^\x60\n]+\x60+"
    r"|(?<![\w.])[\w-]+(?:\.[\w-]+)*\.(?:py|toml|jsonl?|md|ya?ml|txt|log|ini|env|sql|csv|tsv|"
    r"exe|dll|sh|ps1|bat|cmd|tsx?|jsx?|mjs|css|html|go|rs|java|kt|cpp|c|h|zip|pdf|svg|png)(?![a-zA-Z0-9_])"
    r"|(?<![a-zA-Z0-9_])(?=[a-f0-9]{7,64}(?![a-zA-Z0-9_]))(?=[a-f0-9]*[a-f])[a-f0-9]{7,64}"
    r"|[:：]\d{2,5}(?!\d)|(?:\bport[ \t]+|端口\s*)\d{2,5}(?!\d)",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[。！？!?]+|\.(?=\s|$)|\r?\n")
_LABEL = re.compile(r"^\s*(?:[-*]|\d+[.)])?\s*\*\*[^*\n]{1,24}\*\*")
_ABBREVIATION = re.compile(r"(?<![a-zA-Z0-9])[A-Z][A-Z0-9]{1,9}(?![a-zA-Z0-9])")
_REQUEST = re.compile(
    r"(?:给|发|贴|列|展示|查看|提供|需要|想看|告诉|具体|哪些?|什么(?!时候|时间|原因)|多少|是啥|在哪里)"
    r"|\b(?:show|give|list|provide|paste|include|need|want|what|which|where|specific|exact)\b", re.I,
)
_IDENTIFIER_TOPIC = re.compile(
    r"(?:文件(?:名|路径)?|脚本(?:名|路径)?|路径|目录|哈希|提交(?:号|哈希|标识)|端口|测试(?:清单|明细|结果)|标识符|行号)"
    r"|\b(?:files?(?:names?)?|paths?|hash(?:es)?|sha(?:\d+)?|commits?|ports?|identifiers?|"
    r"test (?:details|results)|line numbers?)\b", re.I,
)
_NOT_REQUESTED = re.compile(
    r"(?:不(?:要|用|必|需要)|别|无需|避免)\s*(?:再|给我|发我|列出|贴出|显示|展示|提供)?\s*$"
    r"|\b(?:do not|don't|no need to|without|avoid|omit|no)\s+(?:(?:show|list|include|give|paste)\s+)?"
    r"(?:(?:the|me|any)\s+)?$", re.I,
)
_VERBS = re.compile("|".join(map(re.escape, TERMS["zh"]["verbs"])) + "|" + "|".join(TERMS["en"]["verbs"]), re.I)
_TERM = re.compile(
    "|".join(map(re.escape, sorted(TERMS["zh"]["terms"], key=len, reverse=True))) + r"|(?<![a-z])(?:"
    + "|".join(map(re.escape, sorted(TERMS["en"]["terms"], key=len, reverse=True))) + r")(?![a-z])", re.I,
)
_ABBREVIATION_ALLOW = frozenset(word.upper() for word in TERMS["abbreviations"]["allow"])


@dataclass(frozen=True, slots=True)
class ClarityReport:
    flags: list[str]
    score: int


def _mask(text: str, spans) -> str:
    chars = list(text)
    for start, end in spans:
        chars[start:end] = ["\n" if ch == "\n" else " " for ch in text[start:end]]
    return "".join(chars)


def protected_spans(text: str) -> list[tuple[int, int]]:
    """Find text that must survive editing byte for byte, including unfinished fences."""
    spans = []
    offset = 0
    while opening := _FENCE.search(text, offset):
        fence = opening["fence"]
        closer = re.compile(rf"(?m)^[ \t]{{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*(?:\r?\n|$)")
        closing = closer.search(text, opening.end())
        offset = closing.end() if closing else len(text)
        spans.append((opening.start(), offset))
    prose = _mask(text, spans)
    spans.extend(match.span() for match in _MARKDOWN_QUOTE.finditer(prose))
    prose = _mask(text, spans)
    spans.extend(match.span() for match in _INDENTED_CODE.finditer(prose) if match[0].strip())
    prose = _mask(text, spans)
    rows = list(_TABLE_ROW.finditer(prose))
    table_end = -1
    for index, row in enumerate(rows):
        cells = row[0].strip().strip("|").split("|")
        if index == 0 or row.start() <= table_end or not all(_TABLE_RULE.fullmatch(cell) for cell in cells):
            continue
        if row.start() != rows[index - 1].end() + 1:
            continue
        end = row.end()
        for following in rows[index + 1:]:
            if following.start() != end + 1:
                break
            end = following.end()
        spans.append((rows[index - 1].start(), end))
        table_end = end
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            prior, stop = merged[-1]
            merged[-1] = (prior, max(stop, end))
        else:
            merged.append((start, end))
    return merged


def prose_only(text: str) -> str:
    prose = _mask(text, protected_spans(text))
    return _mask(prose, (match.span() for match in _QUOTED.finditer(prose)))


def asks_for_identifiers(text: str) -> bool:
    prose = prose_only(text)
    for sentence in _SENTENCE_END.split(prose):
        interrogative = sentence.strip() and (text.rstrip().endswith(("?", "？")) or _REQUEST.search(sentence))
        if interrogative and any(
            not _NOT_REQUESTED.search(sentence[:match.start()])
            for match in _IDENTIFIER_TOPIC.finditer(sentence)
        ):
            return True
    return False


def _dense_identifiers(matches: list[re.Match]) -> bool:
    return any(
        matches[index + IDENTIFIERS_PER_WINDOW - 1].end() - match.start() <= IDENTIFIER_WINDOW
        for index, match in enumerate(matches[:1 - IDENTIFIERS_PER_WINDOW])
    )


def _term_run(sentence: str) -> bool:
    run, end = 0, 0
    for match in _TERM.finditer(sentence):
        gap = sentence[end:match.start()]
        run = run + 1 if len(gap) <= 8 and not _VERBS.search(gap) else 1
        if run >= TERM_RUN_LENGTH:
            return True
        end = match.end()
    return False


def _unexplained_abbreviation(sentences: list[str]) -> bool:
    seen = set(_ABBREVIATION_ALLOW)
    for sentence in sentences:
        for match in _ABBREVIATION.finditer(sentence):
            abbreviation = match[0]
            if abbreviation in seen:
                continue
            seen.add(abbreviation)
            after = sentence[match.end():]
            before = sentence[:match.start()]
            expansion = re.match(r"\s*[(（]\s*([^()（）]{2,80})[)）]", after)
            if expansion and expansion[1].strip() != abbreviation and re.search(r"[a-z\u3400-\u9fff]", expansion[1]):
                continue
            if re.match(r"\s*(?:即|也就是|指的是|\b(?:stands for|short for|which means|means)\b)\s*\w", after, re.I):
                continue
            initial_words = re.findall(r"\b[A-Za-z]+\b", before.rstrip(" (（"))[-len(abbreviation):]
            if before.rstrip().endswith(("(", "（")) and after.startswith((")", "）")) and initial_words:
                initials = "".join(word[0].upper() for word in initial_words)
                word = initial_words[-1].upper()
                letters = iter(word)
                short_form = word.startswith(abbreviation[0]) and all(letter in letters for letter in abbreviation)
                if initials == abbreviation or short_form:
                    continue
            return True
    return False


def _bold_labels(prose: str) -> bool:
    run = 0
    for paragraph in re.split(r"\n[ \t]*\n", prose):
        # A list formatted as adjacent labelled lines is the same visual pattern.
        lines = re.split(r"\n(?=\s*(?:[-*]\s+|\d+[.)]\s+)?\*\*)", paragraph)
        for line in filter(str.strip, lines):
            run = run + 1 if _LABEL.match(line) else 0
            if run >= BOLD_LABEL_RUN_LENGTH:
                return True
    return False


def check_clarity(text: str, *, user_text: str = "") -> ClarityReport:
    prose = prose_only(text)
    identifiers = list(_IDENTIFIERS.finditer(prose))
    plain = _mask(prose, (match.span() for match in identifiers))
    sentences = _SENTENCE_END.split(plain)
    flags = []
    if not asks_for_identifiers(user_text) and _dense_identifiers(identifiers):
        flags.append("identifier_density")
    if any(len(re.sub(r"[ \t]+", " ", sentence).strip()) > MAX_SENTENCE_CHARS for sentence in sentences):
        flags.append("long_sentence")
    if any(_term_run(sentence) for sentence in sentences):
        flags.append("term_run")
    if _bold_labels(prose):
        flags.append("bold_labels")
    if _unexplained_abbreviation(sentences):
        flags.append("unexplained_abbreviation")
    start = re.sub(r"^[\s*_#]+", "", plain)[:100]
    end = plain.rstrip()[-100:]
    if any(
        any(re.match(pattern, start, re.I) for pattern in TERMS[lang]["openers"])
        or any(re.search(pattern, end, re.I) for pattern in TERMS[lang]["closers"])
        for lang in ("zh", "en")
    ):
        flags.append("stock_phrasing")
    return ClarityReport(flags, 100 - 15 * len(flags))
