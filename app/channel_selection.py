"""Channel-local selection, independent of the desktop's mode indicator."""
from __future__ import annotations

import re

from app import model_sync, router
from app.brain_config import resolve_brain_config_path
from core.addressing import strip_address_prefix


def config_revision():
    """Do not reuse a previous route across a cockpit save, even mid-topic."""
    try:
        stat = resolve_brain_config_path().stat()
        return stat.st_mtime_ns, stat.st_size, stat.st_ino
    except OSError:
        return None


def channel_mode(channel, desktop_mode):
    return channel.sticky_mode or ("auto" if channel.name == "mobile" else desktop_mode)


class UnavailableSelection(ValueError):
    """A named switch must not silently select a different model."""


def _label(value):
    return " ".join(value.casefold().split())


def _choices():
    models = model_sync.get_catalog_models("agy")
    for name in set(models):
        if not name or not name.lower().startswith("gemini ") or not model_sync._stable(name):
            continue
        suffix = model_sync._EFFORT_SUFFIX_RE.search(name)
        if not suffix:
            continue
        base = name[:suffix.start()].strip()
        effort = (suffix[1] or suffix[2]).lower()
        if effort in {"low", "medium", "high", "xhigh"}:
            yield name, base, effort


def parse_channel_switch(text):
    """Retain the concrete catalog label lost by the family-only switch protocol."""
    mode, effort = router.parse_standalone_switch(text)
    ordinary = mode, effort, None
    if mode not in (None, "gemini") or not text or len(text) > 160:
        return ordinary
    clean = strip_address_prefix(router._strip_system_wrapper(text))
    if not clean or "\n" in clean or router.is_routing_meta_question(clean):
        return ordinary
    switch = router._STANDALONE_SWITCH_RE.match(clean) or router._EN_STANDALONE_SWITCH_RE.match(clean)
    if switch:
        token = _label(switch[1])
        if mode != "gemini" or re.fullmatch(r"gemini(?: \d+(?:\.\d+)*)?|双子座", token):
            return ordinary
        token = router.gemini_tier_name(token)
    else:
        # Only open the catalog for a potential standalone control, never arbitrary prose.
        if not (router._CUSTOM_STANDALONE_SWITCH_RE.match(clean) or router._EN_CUSTOM_SWITCH_RE.match(clean)):
            return ordinary
        token = None
    matches = {}
    for name, base, level in _choices():
        plain = " ".join(model_sync._RELEASE_NUMBER.sub("", base).split())
        aliases = {base, plain, plain.split(" ", 1)[-1]}
        if token is not None:
            if token not in {_label(a) for a in aliases}:
                continue
        else:
            # Reuse the same anchored command grammar for new provider labels.
            for alias in sorted(aliases, key=len, reverse=True):
                replaced, count = re.subn(re.escape(alias), "Gemini", clean, count=1, flags=re.I)
                if count and (router._STANDALONE_SWITCH_RE.match(replaced) or
                              router._EN_STANDALONE_SWITCH_RE.match(replaced)):
                    effort = router.extract_explicit_effort(replaced)
                    break
            else:
                continue
        matches[name] = level
    if not matches and token is None:
        return ordinary
    if not effort:
        daily = router.resolve_configured_slot_route("fast")
        if daily and daily.provider == "agy" and daily.model in matches:
            return "gemini", matches[daily.model], daily.model
        effort = next(iter(matches.values())) if len(matches) == 1 else "medium"
    exact = [name for name, level in matches.items() if effort == level]
    if len(exact) != 1:
        raise UnavailableSelection()
    return "gemini", effort, exact[0]


def probe_selection(channel, mode, decide):
    """Use one ordinary-turn forecast for prewarm, status, and switch receipts."""
    return decide(
        "", mode=mode, selected_model=channel.selected_model,
        force_deep=channel.sticky_high_tier,
        explicit_effort=channel.sticky_effort or ("high" if channel.sticky_high_tier else None),
        preclassified_slot="fast" if mode == "auto" else None, allow_quota_shift=False,
    )
