"""A bounded view of the live registry. No user-message routing or execution."""
from __future__ import annotations

from unicodedata import normalize

from core.tool_catalog import CATALOG

PAGE_SIZE = 8
PREFETCH_LIMIT = 8
GROUP = "group."
_LABELS = {
    "desk_schedule": ("待办、日程与提醒", "Agenda, dates & reminders"),
    "memory_vault": ("记忆、便笺与账本", "Memory, notes & ledger"),
    "workspace_media": ("文件与媒体", "Files & media"),
    "channels_push": ("通信与投递", "Messages & delivery"),
    "peer_diplomat": ("管家组", "Paired butlers"),
    "system_worker": ("自身管理、电脑与工作分身", "Self management, PC & workers"),
    "evolve_scout": ("技能与工作方法", "Skills & workflows"),
    "methods": ("已批准的工作方法", "Reviewed guides"),
    "other": ("其他扩展", "Extensions"),
}


def domain_for(key):
    if key.startswith("@"):
        return "methods"
    binding = CATALOG.get(key)
    return binding.domain if binding and binding.domain in _LABELS else "other"


def _label(key, lang, methods):
    from app.tools import get_tool_display_name
    if key.startswith(GROUP):
        return _LABELS[key[len(GROUP):]][lang == "en"]
    if key.startswith("@"):
        return methods[key][:100]
    return get_tool_display_name(key, lang)[:64]


def index(names, lang, methods=(), listed=(), *, shortcuts=()):
    """Small sets fit on one page. Large sets advertise branches, never their leaves."""
    names = set(names)
    direct = names.intersection(shortcuts)
    choices = names if len(names) <= PAGE_SIZE else direct | {GROUP + domain_for(k) for k in names - direct}
    if methods:
        choices.update(methods if len(methods) <= 2 else (GROUP + "methods",))
    # Only the last requested page may add choices. Revalidate even on refresh.
    choices.update(k for k in listed if k in names or k in methods)
    return {key: _label(key, lang, methods) for key in sorted(choices)}


def _fold(value):
    return normalize("NFKC", value).casefold()


def browse(group, names, lang, *, methods=(), query="", page=1):
    """Search only registry metadata, never private storage or the user message."""
    from app.tools import TOOL_SPECS
    if (group not in {GROUP + domain for domain in _LABELS}
            or type(page) is not int or not 1 <= page <= 1_000_000
            or not isinstance(query, str) or len(query) > 96):
        raise ValueError("Invalid manual request")
    terms = _fold(query).split()
    def matches(key):
        if not terms:
            return True
        spec = TOOL_SPECS.get(key)
        labels = (*spec.label, *spec.description) if spec else (methods.get(key, ""),)
        text = _fold(" ".join((key, *labels)))
        return all(term in text for term in terms)

    keys = methods if group == GROUP + "methods" else names
    hits = sorted(k for k in keys if GROUP + domain_for(k) == group and matches(k))
    start = (page - 1) * PAGE_SIZE
    rows = {k: _label(k, lang, methods) for k in hits[start:start + PAGE_SIZE]}
    return {"items": rows, "next_page": page + 1 if len(hits) > start + PAGE_SIZE else None}
