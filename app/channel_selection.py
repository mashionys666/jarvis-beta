"""Channel-local selection, independent of the desktop's mode indicator."""
from __future__ import annotations

import re

from app import model_sync, router
from app.brain_config import resolve_brain_config_path
from app.model_sync import MODEL_NAMESPACES as _NAMESPACES, reference_key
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

    def __init__(self, choices=()):
        self.choices = tuple(sorted(choices))
        super().__init__("No unique catalog selection")

    def reply(self, localize):
        if self.choices:
            options = " / ".join(self.choices[:4]) + (" …" if len(self.choices) > 4 else "")
            return localize(f"匹配到多个型号，暂未切换。要用哪个？\n{options}",
                            f"Which model did you mean? No change yet.\n{options}")
        return localize("模型目录中无法唯一确定这个型号和档位，已保留原设置。请在后台查看可选型号。",
                        "No unique matching model and effort. Current selection unchanged.")


def _label(value):
    import unicodedata
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _choices():
    for provider in ("agy", "codex"):
        for name in sorted(set(model_sync.get_catalog_models(provider))):
            if not name or len(name) > 128 or not model_sync._stable(name):
                continue
            if not re.fullmatch(r"[\w .()/-]+", name):
                continue
            if provider == "codex":
                if not re.fullmatch(r"[a-zA-Z0-9][\w.-]*", name, re.ASCII):
                    continue
                yield "gpt", name, reference_key(name), None
                continue
            suffix = model_sync._EFFORT_SUFFIX_RE.search(name)
            if not suffix:
                continue
            base = reference_key(name[:suffix.start()])
            family = base.partition(" ")[0]
            effort = (suffix[1] or suffix[2]).lower()
            if family in ("gemini", "claude") and effort in {"low", "medium", "high", "xhigh"}:
                mode = "sonnet" if family == "claude" and "sonnet" in base else family
                yield mode, name, base, effort


def _references(base, mode):
    family, _, tail = base.partition(" ")
    if mode == "gpt" and family != mode:
        # A CLI can also advertise a model outside the GPT naming convention.
        # Accept the actual ID, without inventing a GPT version for it.
        yield base, True
        yield f"{_NAMESPACES[mode]} {base}", True
        return
    plain = " ".join(model_sync._RELEASE_NUMBER.sub("", base).split())
    aliases = {base, plain, tail, plain.partition(" ")[2]}
    version = model_sync._RELEASE_NUMBER.match(tail)
    if version:
        aliases.add(f"{family} {version[0]}")
    vendor = _NAMESPACES[family]
    for alias in aliases - {"", family}:
        yield alias, alias == base
        yield f"{vendor} {alias}", alias == base


def _select(matches, effort):
    """Resolve a single catalog item. Never resolve a missing effort to a different tier."""
    if not matches:
        raise UnavailableSelection()
    # An effort can select a tier, but the configured default must never
    # silently break a tie between distinct models sharing a version or alias.
    possible = {name for name, (_, level) in matches.items() if not effort or level in (None, effort)}
    if len({model_sync._EFFORT_SUFFIX_RE.sub("", name).strip() for name in possible}) > 1:
        raise UnavailableSelection(possible)
    if not effort:
        daily = router.resolve_configured_slot_route("fast")
        if daily and daily.model in matches:
            mode, level = matches[daily.model]
            if daily.provider == ("codex" if mode == "gpt" else "agy"):
                return mode, level or daily.effort or "medium", daily.model
        effort = next(iter(matches.values()))[1] if len(matches) == 1 else None
        effort = effort or "medium"
    exact = [(mode, effort, name) for name, (mode, level) in matches.items() if level in (None, effort)]
    if len(exact) != 1:
        raise UnavailableSelection()
    return exact[0]


def resolve_reference(value):
    """Resolve a complete qualified name, never a substring of a conversation."""
    text = _label(value)
    # Normalize possessive notation only at the boundary of a known namespace.
    for prefix in (*_NAMESPACES, *_NAMESPACES.values()):
        if text.startswith(prefix):
            tail = text[len(prefix):].lstrip()
            if tail.startswith(("的", "'s ")):
                text = prefix + " " + tail.lstrip("的").removeprefix("'s ").strip()
            break
    text = reference_key(text)
    hits = []
    for mode, name, base, level in _choices():
        for alias, full in _references(base, mode):
            if not text.startswith(alias):
                continue
            rest = text[len(alias):].strip()
            effort = None
            if rest:
                spec = router._SLASH_EFFORT_SWITCH_RE.fullmatch("/" + mode + " " + rest)
                if not spec:
                    continue
                effort = router._normalize_effort_word(spec[2])
            hits.append(((not rest, full, len(alias)), name, mode, level, effort))
    if not hits:
        return None
    best = max(hit[0] for hit in hits)
    matches = {name: (mode, level) for rank, name, mode, level, _ in hits if rank == best}
    return _select(matches, next(hit[-1] for hit in hits if hit[0] == best))


def parse_channel_switch(text):
    """Separate the existing command boundary from live provider/model discovery."""
    mode, effort = router.parse_standalone_switch(text)
    ordinary = mode, effort, None
    if mode not in (None, "gemini", "gpt", "claude", "sonnet") or not text or len(text) > 160:
        return ordinary
    clean = strip_address_prefix(router._strip_system_wrapper(text))
    if clean.endswith(("?", "？")):
        return None, None, None
    if not clean or "\n" in clean or router.is_routing_meta_question(clean):
        return ordinary
    reference = router.switch_reference(clean)
    legacy = router._STANDALONE_SWITCH_RE.fullmatch(clean) or router._EN_STANDALONE_SWITCH_RE.fullmatch(clean)
    if not reference and legacy:
        reference = legacy[1] + (" " + effort if effort else "")
    if reference:
        if found := resolve_reference(reference):
            return found
        # An explicit family + version is a constraint, never a family-only request.
        if model_sync.versioned_family(reference) and not router.has_attached_switch_task(clean):
            raise UnavailableSelection()
    if legacy and mode == "gemini":
        token = _label(legacy[1])
        if not re.fullmatch(r"gemini(?: \d+(?:\.\d+)*)?|双子座", token):
            found = resolve_reference(router.gemini_tier_name(token) + (" " + effort if effort else ""))
            if not found:
                raise UnavailableSelection()
            return found
    return ordinary


def probe_selection(channel, mode, decide):
    """Use one ordinary-turn forecast for prewarm, status, and switch receipts."""
    if getattr(channel, "access_route", None):
        return channel.access_route
    return decide(
        "", mode=mode, selected_model=channel.selected_model,
        force_deep=channel.sticky_high_tier,
        explicit_effort=channel.sticky_effort or ("high" if channel.sticky_high_tier else None),
        preclassified_slot="fast" if mode == "auto" else None, allow_quota_shift=False,
    )


def proposed_selection(header, proposal):
    """Resolve a quoted model from *this turn*. A match is evidence, never consent."""
    name = _label(proposal.get("pick") or "")
    if not name or len(name) > 64 or name not in _label(header):
        return None
    if router.is_routing_meta_question(header) or "\n" in header or header.rstrip().endswith(("?", "？")):
        return None
    selection = resolve_reference(name)
    if not selection:
        return None
    mode, level, chosen = selection
    return dict(action="set_mode", mode=mode, effort=level, model=chosen)
