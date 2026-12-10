"""Instance-specific names in spoken addresses and natural-language commands."""

from __future__ import annotations

from functools import lru_cache
import re

from core.identity import DEFAULT_AGENT_NAME, get_agent_display_name, get_owner_title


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


@lru_cache(maxsize=128)
def _address_prefix(name: str, title: str) -> re.Pattern[str]:
    aliases = sorted({*persona_aliases(name), title, "sir", "boss"} - {""}, key=len, reverse=True)
    tokens = "|".join(
        re.escape(alias) + (r"(?![a-z0-9_])" if alias[-1].isascii() else "") for alias in aliases
    )
    return re.compile(rf"^(?:(?:{tokens})[,，:：!！ \t]*)+", re.IGNORECASE)


def strip_address_prefix(text: str, *, data_dir=None) -> str:
    """Remove leading vocatives without matching part of a longer Latin word."""
    prefix = _address_prefix(get_agent_display_name(data_dir), get_owner_title(data_dir))
    return prefix.sub("", text, count=1)
