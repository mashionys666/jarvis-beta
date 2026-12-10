"""Instance-specific names in spoken addresses and natural-language commands."""

from __future__ import annotations

from functools import lru_cache
import re

from core.identity import DEFAULT_AGENT_NAME, get_agent_display_name


def persona_aliases(name: str) -> tuple[str, ...]:
    norm = (name or "").strip()
    if norm == DEFAULT_AGENT_NAME or norm.strip(".").casefold() in {"jarvis", "j.a.r.v.i.s"} or norm == "贾维斯":
        return tuple(dict.fromkeys((norm, norm.rstrip("."), DEFAULT_AGENT_NAME, "J.A.R.V.I.S", "Jarvis", "贾维斯")))
    return (norm,) if norm else ()


@lru_cache(maxsize=128)
def _compile(template: str, name: str, flags: int) -> re.Pattern[str]:
    aliases = "|".join(re.escape(alias) for alias in persona_aliases(name))
    return re.compile(template.replace("{agent}", f"(?:{aliases})"), re.IGNORECASE | flags)


def persona_pattern(template: str, flags: int = 0, *, data_dir=None) -> re.Pattern[str]:
    """Compile a command grammar containing the literal placeholder {agent}."""
    return _compile(template, get_agent_display_name(data_dir), flags)


def strip_address_prefix(text: str, *, data_dir=None) -> str:
    """Remove leading vocatives without matching part of a longer Latin word."""
    prefix = persona_pattern(r"^(?:(?:{agent}|sir|boss)(?![a-z0-9_])[,，:：!！ \t]*)+", data_dir=data_dir)
    return prefix.sub("", text, count=1)
