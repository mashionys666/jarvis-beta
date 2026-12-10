"""Filter upstream maintenance noise and retain version-independent review decisions."""
from __future__ import annotations

import hashlib
import json
import re

from core.file_store import atomic_write_text, read_json, write_json

_PREFIX = re.compile(r"^(?:#\d+\s+)?(?:test|tests|ci|chore|docs|build|style|refactor|deps|nit)(?:\([^)]*\))?!?:", re.I)
_TEST_ONLY = re.compile(
    r"\btests?(?:\s+@[\w-]+)?[.!]?$|\b(?:unit|integration|flaky|snapshot|mock|fixture)\s+tests?\b"
    r"|^(?:#\d+\s+)?(?:fix|skip|disable|stabilize|defer)\b.*\btests?\b", re.I,
)
_FLAGS = re.compile(r"(?<![\w-])--[a-z0-9][\w-]*", re.I)
_COMMANDS = re.compile(
    r"\x60(?:\s*(?:agy|codex)(?:\.exe)?\s+)?(?P<quoted>[a-z][\w-]*)(?=\s|\x60)"
    r"|\b(?:agy|codex)(?:\.exe)?\s+(?P<explicit>[a-z][\w-]*)", re.I,
)
_TEST_SUFFIX = re.compile(r"[\s\x60]+(?:tests?|spec|mock|fixture)\b", re.I)
_CHANGE = re.compile(r"\b(?:add|added|adds|support|supports|introduce|introduces|new|enable|deprecate|deprecated|breaking)\b", re.I)
_INTERNAL = re.compile(
    r"^(?:#\d+\s+)?(?:defer(?:red|s)?|fix(?:ed|es)?|skip(?:ped|s)?|workaround|revert(?:ed|s)?)\b",
    re.I,
)
_ESCALATION = re.compile(r"\b(?:breaking|security|removed)\b", re.I)
_HEADLESS_SIGNAL = re.compile(
    r"\b(?:stream-json|hooks\.json|PreToolUse|PostToolUse|overwriteResult|codex\s+exec|exec\s+--cloud|"
    r"conversations\s+clean|developer_instructions|service_tier|"
    r"model_reasoning_effort|usage\s+--json)\b|(?<![\w-])--conversation\b", re.I,
)
_ACTIVE_TRANSPORT = re.compile(
    r"\b(?:stream-json|codex\s+exec|exec\s+--cloud|usage\s+--json|conversations\s+clean)\b|(?<![\w-])--conversation\b",
    re.I,
)
_UNUSED_SURFACE = re.compile(
    r"\bagy\s+acp\b|(?<![\w-])--remote-agent\b|\bRemote\s+Agent\s+tab\b|\bRemote\s+Control\b"
    r"|\bagentCapabilities\._meta\b|\bpromptCapabilities\b",
    re.I,
)
_UI_VISUAL = re.compile(
    r"\b(?:Remote Control browser view|color scheme|Seasonal Themes|24-bit truecolor|cursor on light themes|"
    r"tui\.max_conversation_width|keyboard shortcuts|shortcut guide|copying wrapped prose|leading left margin|"
    r"syntax-highlighting and diff-computation Web Workers|composer text nodes)\b|(?<!\w)/theme\b", re.I,
)
_NON_WINDOWS_ONLY = re.compile(
    r"\bon\s+(?:Unix|macOS|Linux|Googlebooks?)\b|\b(?:Xcode|iTerm2|Googlebook|macOS\s+/dev/tty|bwrap|landlock)\b",
    re.I,
)
_WINDOWS_MENTION = re.compile(r"\b(?:Windows|Win32|PowerShell|cmd\.exe|conhost)\b", re.I)
_RELEASE_NUMBER = re.compile(r"(?<!\w)(?:v?\d+(?:[.-]\d+)+(?:[-+][\w.-]+)?|\d+)(?!\w)", re.I)


def is_non_windows_noise(text: str) -> bool:
    return bool(_NON_WINDOWS_ONLY.search(text) and not _WINDOWS_MENTION.search(text))


def is_unused_surface_noise(text: str) -> bool:
    return bool(_UNUSED_SURFACE.search(text) and not _ACTIVE_TRANSPORT.search(text))


def is_internal_bugfix_noise(text: str) -> bool:
    s = text.strip()
    if not _INTERNAL.match(s) or _ESCALATION.search(s):
        return False
    return not (_CHANGE.search(s) and _FLAGS.search(s))


def is_internal_defer_fix(text: str) -> bool:
    return bool(is_internal_bugfix_noise(text) or (_INTERNAL.match(text.strip()) and not _FLAGS.search(text) and not _HEADLESS_SIGNAL.search(text)))


def is_pure_ui_noise(text: str) -> bool:
    return bool(_UI_VISUAL.search(text) and not _HEADLESS_SIGNAL.search(text))


def is_maintenance_noise(text, *, labels=(), author="") -> bool:
    text = text.strip()
    author = str(author.get("login", "") if isinstance(author, dict) else author).casefold()
    label_names = {str(label.get("name", "") if isinstance(label, dict) else label).casefold() for label in labels}
    return bool(
        author.removesuffix("[bot]") in {"dependabot", "renovate"} or author.endswith("[bot]")
        or label_names & {"test", "testing", "ci", "dependencies"}
        or _PREFIX.match(text) or _TEST_ONLY.search(text) or is_pure_ui_noise(text)
        or is_unused_surface_noise(text) or is_internal_bugfix_noise(text) or is_non_windows_noise(text)
    )


def extract_cli_tokens(text: str) -> set[str]:
    tokens = {token.casefold() for token in _FLAGS.findall(text)}
    for match in _COMMANDS.finditer(text):
        token = (match["quoted"] or match["explicit"]).casefold()
        if token not in {"agy", "codex", "test", "tests", "spec", "mock", "fixture"} and not _TEST_SUFFIX.match(text, match.end()):
            tokens.add(token)
    return tokens


def token_in_help(token: str, help_text: str) -> bool:
    return bool(re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", help_text, re.I))


def passes_signal_gate(text, matched_keywords, help_text="", *, verified_local_token=False) -> bool:
    if not matched_keywords or is_maintenance_noise(text):
        return False
    return bool(
        _HEADLESS_SIGNAL.search(text)
        or verified_local_token
        or bool(_FLAGS.search(text))
        or any(token_in_help(token, help_text) for token in extract_cli_tokens(text))
        or bool((_CHANGE.search(text) or _ESCALATION.search(text)) and not _INTERNAL.match(text.strip()))
    )


def upstream_card_score(line: str, keywords: list[str], *, verified: bool, newer_upstream: bool) -> tuple:
    has_tok = bool(extract_cli_tokens(line))
    is_feat = bool(_CHANGE.search(line) and not _INTERNAL.match(line.strip()))
    return (verified or (newer_upstream and has_tok), is_feat, len(keywords), has_tok)


def pending_cards(cards, logs, now):
    mutes = read_json(logs / "radar_mutes.json", {})
    kept = []
    for card in cards:
        raw = card_keys(card)[2]
        is_upstream = card.get("source_kind") == "upstream_cli"
        verified_tok = bool(card.get("verified_local") and extract_cli_tokens(raw))
        drop = card["status"] in {"pending", "unread"} and (
            is_maintenance_noise(raw, labels=card.get("labels") or (), author=card.get("author") or "")
            or (is_upstream and not passes_signal_gate(raw, ["existing"], verified_local_token=verified_tok))
            or is_muted(card, mutes, now.timestamp())
        )
        if not drop:
            kept.append(card)
    return kept


def local_evidence(line: str, help_text: str, changelog_is_local: bool) -> bool:
    tokens = extract_cli_tokens(line)
    if re.search(r"\boverwriteResult\b", line, re.I):
        tokens.add("overwriteResult")
    if not tokens:
        return changelog_is_local
    return all(token_in_help(token, help_text) for token in tokens)


def mute_key(source, tool_or_repo, shim_id, raw_text) -> str:
    if pr := re.search(r"#(\d+)", raw_text):
        return f"{source}:{tool_or_repo}#{pr[1]}"
    normalized = " ".join(re.findall(r"[^\W_]+", _RELEASE_NUMBER.sub(" ", raw_text.casefold())))
    digest = hashlib.sha1(normalized.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
    return f"{source}:{shim_id}:{digest}"


def card_keys(card: dict) -> tuple[str, str, str]:
    source = card.get("source_kind", card.get("source", ""))
    shim = card.get("shim_id", "")
    tool = card.get("tool_or_repo", "")
    raw = card.get("raw_snippet") or card.get("raw_ref") or card.get("title", "")
    if " · " in raw and not card.get("raw_snippet"):
        prefix, raw = raw.split(" · ", 1)
        if not tool and source == "upstream_cli":
            tool = prefix.split()[0] if prefix.split() else ""
    return card.get("mute_key") or mute_key(source, tool, shim, raw), f"cap:{source}:{shim}", raw


def is_muted(card: dict, mutes: dict, now: float) -> bool:
    key, capability, raw = card_keys(card)
    if _ESCALATION.search(raw):
        return False
    return key in mutes or mutes.get(capability, 0) > now


def persist_mute(path, card, now: float, *, existing: bool = False) -> None:
    key, capability, _ = card_keys(card)
    mutes = read_json(path, {})
    if existing and key in mutes:
        return
    mutes.update({key: None, capability: now + 90 * 86400})
    write_json(path, mutes)


def record_low_signal(path, rows: list[dict]) -> None:
    if not rows:
        return
    try:
        previous = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        previous = []
    entries = [json.dumps(row, ensure_ascii=False) for row in rows]
    atomic_write_text(path, "\n".join((previous + entries)[-200:]) + "\n")
