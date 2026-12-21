"""Prepare the minimum user content needed for turn classification."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TriageEnvelope:
    trusted_header: str
    sanitized_text: str
    secret_hits: int
    has_sensitive_path: bool
    force_local_only: bool


_FENCE = re.compile(r"`{3,}|~{3,}")
_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_PASTE = re.compile(
    r"^[ \t]*(?:>+|\[(?:user|human|assistant|system|tool|用户|助手|系统)\]|"
    r"(?:\*{1,2})?(?:u|a|user|human|assistant|system|tool|用户|助手|系统)(?:\*{1,2})?\s*:|"
    r"(?:log|logs|output|quote|transcript|日志|日志如下|报错信息|堆栈|输出|引用|原文|聊天记录)\s*:|"
    r"\[?(?:\d{4}[-/]\d{2}[-/]\d{2}[ T]|\d{2}-\d{2}\s+)?\d{2}:\d{2}:\d{2}\b|"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) +\d{1,2} +\d{2}:\d{2}:\d{2}\b|"
    r"[VDIWEF]/[\w.$-]+\( *\d+\):|"
    r"\[?(?:trace|debug|info|warn(?:ing)?|error|fatal|critical)(?:\]|\s*[:|]|\s+)|"
    r"traceback\b|stack\s*trace\b|exception in thread\b|caused by:|suppressed:|"
    r"file\s+[\"'].+?,\s*line\s+\d+|at\s+[\w.$]+\([^\n]*\)|"
    r"[\w.]+(?:Error|Exception)\s*:)|"
    r"(?:以下|下面)(?:这段)?(?:是)?(?:日志|报错|堆栈|原文|引用)\s*:",
    re.IGNORECASE | re.MULTILINE,
)
_QUOTE = re.compile(
    r'"[^"\n]*(?:"|$)|(?<!\w)\'[^\'\n]*(?:\'|$)|`[^`\n]*(?:`|$)|'
    r"“[^”]*(?:”|$)|‘[^’]*(?:’|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|«[^»]*(?:»|$)",
    re.MULTILINE,
)
_QUOTE_CLOSE = dict(zip('"\'`“‘「『«', '"\'`”’」』»', strict=True))
_LOCAL_PATH_ROOT = r"(?:[A-Za-z]:[\\/]|/(?!/))"
_QUOTED_LOCAL_PATH = re.compile(rf"{_LOCAL_PATH_ROOT}[^\x00-\x1f<>|:\"?*]+")
_BARE_LOCAL_PATH = re.compile(
    rf'''(?<![A-Za-z0-9_./\\:~%-]){_LOCAL_PATH_ROOT}[^\s`'"<>|,;!?，；。！？、()（）\[\]【】]+'''
)
_TRUSTED_HEADER_LIMIT = 140
_SECRET = re.compile(
    r"-----BEGIN (?P<pem>[A-Z0-9][A-Z0-9 -]*)-----[\s\S]*?(?:-----END (?P=pem)-----|\Z)|"
    r"(?:sk-[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{6,}|"
    r"AKIA[A-Z0-9]{16}|eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?)(?![A-Za-z0-9_-])"
)
_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_-])[\"']?(?:(?:[A-Za-z0-9]+[_-])*|(?:api|access|client|private|refresh|auth))"
    r"(?:key|pass(?:word|phrase)?|token|secret)[\"']?[ \t]*[=:][ \t]*"
    r'''(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[^\s,;\]}]+)''',
    re.IGNORECASE,
)
_PHONE = re.compile(r"(?<![0-9])(?:\+?86[ -]?)?1[3-9][0-9]{9}(?![0-9])")
_DISK_PATH = re.compile(
    r'''(?<![\w:/\\])(?:[A-Za-z]:[\\/]|\\\\|/(?:[^/\s"'`<>]+/)+)[^\s"'`()<>|,;?!，。？！]+'''
)
_EXTENSION = re.compile(r"\.[a-z0-9]{1,10}\Z")
_REDACTED = "<REDACTED>"


def _normalize(text: str) -> str:
    normalized = _ANSI_CSI.sub("", unicodedata.normalize("NFKC", text or ""))
    visible = "".join(
        char for char in normalized
        if unicodedata.category(char) != "Cf" and char != "\u034f"
    )
    return "\n".join(visible.splitlines())


def _quoted_local_path(quote: str) -> str | None:
    candidate = quote[1:-1]
    if quote[-1] == _QUOTE_CLOSE[quote[0]] and _QUOTED_LOCAL_PATH.fullmatch(candidate):
        return candidate
    return None


def _trusted_header(
    text: str, *, allow_path_quotes: bool = False, allowed_quoted_literals: frozenset[str] = frozenset(),
) -> str:
    quote = next(
        (match for match in _QUOTE.finditer(text)
         if not (allow_path_quotes and _quoted_local_path(match[0]))
         and not (match[0][-1] == _QUOTE_CLOSE[match[0][0]]
                  and match[0][1:-1].replace("\\", "/").casefold() in allowed_quoted_literals)),
        None,
    )
    end = min((match.start() for match in (_FENCE.search(text), _PASTE.search(text), quote) if match), default=len(text))
    header = text[:end].strip()
    return header if allow_path_quotes else header[:_TRUSTED_HEADER_LIMIT]


def extract_trusted_header(text: str, *, allowed_quoted_literals: frozenset[str] = frozenset()) -> str:
    """Return the leading user prose eligible for session controls."""
    return _trusted_header(_normalize(text), allowed_quoted_literals=allowed_quoted_literals)


def extract_trusted_project_paths(text: str) -> list[str]:
    """Find absolute path tokens starting in the trusted user header."""
    literal = "\n".join((text or "").splitlines())
    header = _trusted_header(literal, allow_path_quotes=True)
    normalized_header = _trusted_header(_normalize(literal), allow_path_quotes=True)
    paths: list[str] = []

    def add_path(end: int, candidate: str) -> None:
        # Apply the normalized trust boundary without changing the actual filename.
        if normalized_header.startswith(_normalize(header[:end])):
            paths.append(candidate)

    def add_bare(start: int, end: int) -> None:
        for match in _BARE_LOCAL_PATH.finditer(header, start, end):
            if match.start() >= _TRUSTED_HEADER_LIMIT:
                break
            add_path(match.end(), match[0])

    cursor = 0
    for match in _QUOTE.finditer(header):
        add_bare(cursor, match.start())
        if match.start() >= _TRUSTED_HEADER_LIMIT:
            return paths
        if path := _quoted_local_path(match[0]):
            add_path(match.end(), path)
        cursor = match.end()
    add_bare(cursor, len(header))
    return paths


def _non_fenced_ranges(text: str) -> Iterator[tuple[int, int]]:
    cursor = 0
    while opening := _FENCE.search(text, cursor):
        yield cursor, opening.start()
        marker = re.escape(opening[0][0])
        repeated = marker + "{" + str(len(opening[0])) + ",}"
        line_start = text.rfind("\n", cursor, opening.start()) + 1
        if text[line_start:opening.start()].strip():
            line_end = text.find("\n", opening.end())
            inline_tail = text[opening.end():line_end if line_end != -1 else len(text)]
            if inline_close := re.search(repeated, inline_tail):
                cursor = opening.end() + inline_close.end()
                continue
        close = re.compile(r"^[ \t]*" + repeated + r"[ \t]*$", re.MULTILINE).search(text, opening.end())
        if close is None:
            return
        cursor = close.end()
    yield cursor, len(text)


def _unpasted_ranges(text: str, ranges: Iterable[tuple[int, int]]) -> Iterator[tuple[int, int]]:
    for start, end in ranges:
        pasted = _PASTE.search(text, start, end)
        if pasted:
            yield start, pasted.start()
            return
        yield start, end


def extract_unpasted_text(text: str) -> str:
    """Keep turn prose and inline paths while excluding fenced blocks and pasted output."""
    normalized = _normalize(text)
    ranges = _unpasted_ranges(normalized, _non_fenced_ranges(normalized))
    return "\n".join(normalized[start:end] for start, end in ranges)


def _merge_ranges(ranges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start < merged[-1][1]:
            merged[-1] = merged[-1][0], max(merged[-1][1], end)
        else:
            merged.append((start, end))
    return merged


def _render_cut(text: str, start: int, end: int, redactions: list[tuple[int, int]]) -> str:
    if start >= end:
        return ""
    parts = []
    cursor = start
    first = max(0, bisect_left(redactions, (start,)) - 1)
    for index in range(first, len(redactions)):
        lower, upper = redactions[index]
        if lower >= end:
            break
        if upper > cursor:
            parts.extend((text[cursor:max(cursor, lower)], _REDACTED))
            cursor = upper
    parts.append(text[cursor:end])
    return "".join(parts)


def contains_private_data(text: str) -> bool:
    """Check the same sensitive patterns without treating Unicode normalization as a leak."""
    normalized = _normalize(text)
    return any(pattern.search(normalized) for pattern in (_SECRET, _ASSIGNMENT, _PHONE, _DISK_PATH))


def redact_secrets(text: str, *, max_chars: int | None = None) -> str:
    """Redact entire credentials before slicing any outbound text."""
    normalized = _normalize(text)
    spans = [match.span() for pattern in (_SECRET, _ASSIGNMENT, _PHONE, _DISK_PATH)
             for match in pattern.finditer(normalized)]
    end = len(normalized) if max_chars is None else min(len(normalized), max_chars)
    return _render_cut(normalized, 0, end, _merge_ranges(spans))[:max_chars]


def has_sensitive_path(path: Path, thesis_dir: Path | None = None) -> bool:
    """Classify attachment paths without opening the attachment."""
    thesis_dir = Path(thesis_dir) if thesis_dir is not None else Path(
        os.getenv("JARVIS_THESIS_DIR") or os.getenv("JARVIS_EXTRA_WORKSPACE")
        or Path(__file__).resolve().parents[1] / "workspace"
    )
    path = Path(path)
    try:
        resolved = path.expanduser().resolve()
        if resolved.is_relative_to(thesis_dir.expanduser().resolve()):
            return True
    except (OSError, RuntimeError, ValueError):
        return True
    for name in (path.name.casefold(), resolved.name.casefold()):
        if name.startswith(".env") or name.endswith((".pem", ".key")) or "ed25519" in name or "id_rsa" in name:
            return True
    return False


def _attachment_metadata(path: Path) -> dict[str, str | float | None]:
    ext = path.suffix.lower()
    try:
        size_kb = round(path.stat().st_size / 1024, 2)
    except (OSError, ValueError):
        size_kb = None
    return {"ext": ext if _EXTENSION.fullmatch(ext) else "", "size_kb": size_kb}


def prepare_triage_envelope(
    text: str, attachments: Sequence[Path] = (), *, thesis_dir: Path | None = None,
) -> TriageEnvelope:
    normalized = _normalize(text)
    header = _trusted_header(normalized)
    non_fenced = list(_non_fenced_ranges(normalized))
    secrets = [match.span() for pattern in (_SECRET, _ASSIGNMENT) for match in pattern.finditer(normalized)]
    secrets.extend(match.span() for start, end in non_fenced for match in _PHONE.finditer(normalized, start, end))
    secrets = _merge_ranges(secrets)
    redactions = _merge_ranges([*secrets, *(match.span() for match in _DISK_PATH.finditer(normalized))])
    parts = []
    for start, end in _unpasted_ranges(normalized, non_fenced):
        for quote in _QUOTE.finditer(normalized, start, end):
            parts.append(_render_cut(normalized, start, quote.start(), redactions))
            start = quote.end()
        parts.append(_render_cut(normalized, start, end, redactions))
    sanitized = " ".join(filter(None, parts)).strip()[:320]
    paths = [Path(path) for path in attachments]
    sensitive = any(has_sensitive_path(path, thesis_dir) for path in paths)
    if paths:
        metadata = json.dumps([_attachment_metadata(path) for path in paths])
        sanitized = f"{sanitized}\n{metadata}" if sanitized else metadata
    return TriageEnvelope(header, sanitized, len(secrets), sensitive, len(secrets) >= 2 or sensitive)
