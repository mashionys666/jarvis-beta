"""Instance-specific names in spoken addresses and natural-language commands."""

from __future__ import annotations

from functools import lru_cache
import re

from core.identity import (
    get_agent_display_name, get_owner_title, list_peer_target_aliases, name_key, persona_aliases, self_names,
)


@lru_cache(maxsize=128)
def _compile(template: str, name: str, flags: int) -> re.Pattern[str]:
    aliases = "|".join(re.escape(alias) for alias in persona_aliases(name))
    return re.compile(template.replace("{agent}", f"(?:{aliases})"), re.IGNORECASE | flags)


def persona_pattern(template: str, flags: int = 0, *, data_dir=None, agent_name: str | None = None) -> re.Pattern[str]:
    """Compile a command grammar containing the literal placeholder {agent}."""
    return _compile(template, agent_name or get_agent_display_name(data_dir), flags)


@lru_cache(maxsize=128)
def _address_prefix(name: str, title: str) -> re.Pattern[str]:
    aliases = sorted({*persona_aliases(name), title, "sir", "boss"} - {""}, key=len, reverse=True)
    tokens = "|".join(
        re.escape(alias) + (r"(?![a-z0-9_])" if alias[-1].isascii() else "") for alias in aliases
    )
    return re.compile(rf"^(?:(?:{tokens})[,，:：!！ \t]*)+", re.IGNORECASE)


@lru_cache(maxsize=128)
def _former_prefix(history: tuple[str, ...]) -> re.Pattern[str]:
    aliases = sorted({a for name in history for a in persona_aliases(name)}, key=len, reverse=True)
    return re.compile(r"^(" + "|".join(map(re.escape, aliases)) + r")[,，!！][,，!！ \t]*", re.IGNORECASE)


def addressed_request(text: str, *, data_dir=None, agent_name: str | None = None) -> tuple[str, bool]:
    """Return the request and whether an unambiguous former name addressed this butler."""
    # A relay only knows the currently bound name. Former names stay local
    # and may be vocatives, never aliases in privileged command grammars.
    names = (agent_name,) if agent_name else self_names(data_dir)
    former = False
    if len(names) > 1 and (match := _former_prefix(names[1:]).match(text)):
        try:
            target = name_key(match[1])
            if any(name_key(alias) == target for alias in list_peer_target_aliases(data_dir)):
                return text, False
        except (OSError, ValueError, TypeError, AttributeError):
            return text, False
        former = True
        text = text[match.end():]
    prefix = _address_prefix(names[0], get_owner_title(data_dir))
    return prefix.sub("", text, count=1), former


def strip_address_prefix(text: str, *, data_dir=None, agent_name: str | None = None) -> str:
    return addressed_request(text, data_dir=data_dir, agent_name=agent_name)[0]
