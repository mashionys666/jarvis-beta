"""Local CLI model metadata. Routing never waits for a catalog subprocess."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import unicodedata
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

from core.file_store import write_json
from core.paths import installed_state_dir

CACHE_FILE = installed_state_dir(Path(__file__).resolve().parent) / ".model_catalog.json"
TTL_SEC = 6 * 3600
_RETRY_SEC = 900
_refresh_lock = threading.Lock()
_last_attempt = 0.0
_last_good_codex = None
_pending_write = None

DEFAULT_TIERS = {
    "fast": "Gemini 4 Hydrogen (Low)",
    "hydrogen_low": "Gemini 4 Hydrogen (Low)",
    "hydrogen_med": "Gemini 4 Hydrogen (Medium)",
    "hydrogen_high": "Gemini 4 Hydrogen (High)",
    "hydrogen_xhigh": "Gemini 4 Hydrogen (XHigh)",
    "carbon_low": "Gemini 4 Carbon (Low)",
    "carbon_med": "Gemini 4 Carbon (Medium)",
    "carbon_high": "Gemini 4 Carbon (High)",
    "neon_low": "Gemini 4 Neon (Low)",
    "neon_med": "Gemini 4 Neon (Medium)",
    "neon_high": "Gemini 4 Neon (High)",
    "neon_xhigh": "Gemini 4 Neon (XHigh)",
    "sonnet_low": "Claude Sonnet 5.5 (Low)",
    "sonnet_med": "Claude Sonnet 5.5 (Medium)",
    "sonnet_high": "Claude Sonnet 5.5 (High)",
    "opus_low": "Claude Opus 5.5 (Low)",
    "opus_med": "Claude Opus 5.5 (Medium)",
    "opus_high": "Claude Opus 5.5 (High)",
    "claude_low": "Claude Sonnet 5.5 (Low)",
    "claude_med": "Claude Opus 5.5 (Medium)",
    "claude_high": "Claude Opus 5.5 (High)",
    "gpt_go": "gpt-6.2-sol",
    "gpt_deep": "gpt-6.2-astra",
    # 兼容别名
    "balanced": "Gemini 4 Carbon (Medium)",
    "deep_gemini": "Gemini 4 Neon (High)",
    "write_low": "Claude Sonnet 5.5 (Low)",
    "write_med": "Claude Opus 5.5 (Medium)",
    "write_high": "Claude Opus 5.5 (High)",
}


def _find_agy_exe() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path(os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"))
    return str(candidate) if candidate.exists() else None


def _version_key(name: str) -> tuple[int, ...]:
    # A minor version can have more than one digit (6.10 follows 6.9).
    return tuple(int(x) for x in re.findall(r"\d+", name[:160])) or (0,)


def _pick_best(models: list[str], patterns: tuple[str, ...], effort_tag: str) -> str | None:
    suffix = f"({effort_tag})"
    for pat in patterns:
        cands = [m for m in models if pat in m.lower() and m.endswith(suffix) and _stable(m)]
        if cands:
            cands.sort(key=_version_key, reverse=True)
            return cands[0]
    return None


def _stable(name: str) -> bool:
    return not re.search(r"(?i)(?:^|[._ -])(?:preview|beta|alpha|experimental|exp|rc\d*|deprecated|legacy)(?:[._ -]|$)", name)


def _stamp(path: Path):
    try:
        st = path.stat()
        if 0 < st.st_size <= 16 * 1024 * 1024:
            return st.st_mtime_ns, st.st_size, st.st_ino
    except OSError:
        pass
    return None


def _read(path: Path) -> dict:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _labels(rows, provider):
    if not isinstance(rows, list) or len(rows) > 1024:
        return []
    pattern = (r"[a-zA-Z0-9][\w.-]{0,127}" if provider == "codex"
               else r"(?:Gemini|Claude|GPT|Grok|Qwen|DeepSeek)[ ._-][\w. :()/-]{1,119}")
    return list(dict.fromkeys(name for name in rows if isinstance(name, str)
                              and re.fullmatch(pattern, name, re.ASCII | re.I)))


def codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME", "")
    return Path(configured) if configured and Path(configured).is_absolute() else Path.home() / ".codex"


@lru_cache(maxsize=3)
def _read_codex(path: Path, stamp) -> list[str] | None:
    # Store only names, never Codex's instructions or auth data.
    rows = _read(path).get("models")
    if not isinstance(rows, list) or len(rows) > 1024:
        return None
    return _labels([m.get("slug") for m in rows if isinstance(m, dict)
                    and m.get("visibility", "list") not in ("hide", "hidden", "none")
                    and not m.get("disabled") and not m.get("deprecated")], "codex")


def _probe_codex_models(saved: list[str]) -> list[str]:
    global _last_good_codex
    path = codex_home() / "models_cache.json"
    stamp = _stamp(path)
    rows = _read_codex(path, stamp) if stamp else None
    # A valid empty list (including all entries disabled) revokes old choices.
    if rows is not None:
        _last_good_codex = (path, rows)
        return list(rows)
    # The CLI can be rewriting its file while a slower AGY refresh is in flight.
    last = _last_good_codex
    return list(last[1]) if last and last[0] == path else saved


def _codex_series(slug: str) -> str:
    """Keep the entire variant, including identifiers with their own digits."""
    return re.sub(r"^gpt-\d+(?:\.\d+)*(?:-|$)", "", slug, flags=re.I)


def codex_display_label(slug: str) -> str:
    variant = _codex_series(slug)
    if not variant:
        return slug.upper().replace("-", " ") or "Codex"
    return variant.title() if variant.islower() else variant


def _derive_tiers(models: list[str], codex_slugs: list[str] | None = None) -> dict[str, str]:
    tiers = dict(DEFAULT_TIERS)
    if models:
        fast = _pick_best(models, ("hydrogen", "argon", "neon", "gemini"), "Low")
        h_med = _pick_best(models, ("hydrogen", "carbon", "neon", "gemini"), "Medium")
        h_high = _pick_best(models, ("hydrogen", "carbon", "neon", "gemini"), "High")
        h_xhigh = _pick_best(models, ("hydrogen", "neon", "gemini"), "XHigh")
        c_low = _pick_best(models, ("carbon", "hydrogen", "neon", "gemini"), "Low")
        c_med = _pick_best(models, ("carbon", "neon", "hydrogen", "gemini"), "Medium")
        c_high = _pick_best(models, ("carbon", "neon", "gemini"), "High")
        n_low = _pick_best(models, ("neon", "carbon", "hydrogen", "gemini"), "Low")
        n_med = _pick_best(models, ("neon", "carbon", "hydrogen", "gemini"), "Medium")
        n_high = _pick_best(models, ("neon", "carbon", "hydrogen", "gemini"), "High")
        n_xhigh = _pick_best(models, ("neon", "hydrogen", "gemini"), "XHigh")
        s_low = _pick_best(models, ("claude sonnet", "sonnet", "claude"), "Low")
        s_med = _pick_best(models, ("claude sonnet", "sonnet", "claude"), "Medium")
        s_high = _pick_best(models, ("claude sonnet", "sonnet", "claude"), "High")
        o_low = _pick_best(models, ("claude opus", "opus", "claude"), "Low")
        cl_low = _pick_best(models, ("claude sonnet", "claude opus", "claude"), "Low")
        cl_med = _pick_best(models, ("claude opus", "claude sonnet", "claude"), "Medium")
        cl_high = _pick_best(models, ("claude opus", "claude sonnet", "claude"), "High")

        if fast:
            tiers["fast"] = fast
            tiers["hydrogen_low"] = fast
        if h_med:
            tiers["hydrogen_med"] = h_med
        if h_high:
            tiers["hydrogen_high"] = h_high
        if h_xhigh:
            tiers["hydrogen_xhigh"] = h_xhigh
        if c_low:
            tiers["carbon_low"] = c_low
        if c_med:
            tiers["carbon_med"] = c_med
            tiers["balanced"] = c_med
        if c_high:
            tiers["carbon_high"] = c_high
        if n_low:
            tiers["neon_low"] = n_low
        if n_med:
            tiers["neon_med"] = n_med
        if n_high:
            tiers["neon_high"] = n_high
            tiers["deep_gemini"] = n_high
        if n_xhigh:
            tiers["neon_xhigh"] = n_xhigh
        if s_low:
            tiers["sonnet_low"] = s_low
        if s_med:
            tiers["sonnet_med"] = s_med
        if s_high:
            tiers["sonnet_high"] = s_high
        if o_low:
            tiers["opus_low"] = o_low
        if cl_low:
            tiers["claude_low"] = cl_low
            tiers["write_low"] = cl_low
        if cl_med:
            tiers["claude_med"] = cl_med
            tiers["opus_med"] = cl_med
            tiers["write_med"] = cl_med
        if cl_high:
            tiers["claude_high"] = cl_high
            tiers["opus_high"] = cl_high
            tiers["write_high"] = cl_high

    stable = [s for s in codex_slugs or () if _stable(s)]
    if stable:
        # Built-in defaults only. Prefer a matching series, then a generic
        # release, then CLI order. A new name carries no capability ranking.
        generic = max((s for s in stable if not _codex_series(s)), key=_version_key, default=stable[0])
        for slot in ("gpt_go", "gpt_deep"):
            series = _codex_series(tiers[slot])
            compatible = (s for s in stable if _codex_series(s) == series)
            tiers[slot] = max(compatible, key=_version_key, default=generic)
    return tiers


def probe_agy_models() -> list[str]:
    from app.game_guard import is_agy_auth_tripped, is_fullscreen_or_game_active, run_agy_sync

    if is_fullscreen_or_game_active()[0] or is_agy_auth_tripped()[0]:
        return []
    exe = _find_agy_exe()
    if not exe:
        return []
    try:
        rc, out, _ = run_agy_sync([exe, "models"], timeout=25.0)
    except Exception:
        return []
    if rc != 0 or not out or len(out) > 256 * 1024:
        return []
    # AGY emits either one display label per line or tab-separated ID and label.
    out = re.sub(r"\x1b\[[0-9;]*m", "", out)
    return _labels([line.split("\t")[-1].strip().lstrip("•* ") for line in out.splitlines()], "agy")


@lru_cache(maxsize=3)
def _read_catalog(path: Path, stamp):
    entry = _read(path) if stamp else {}
    age = entry.get("agy_updated_at", entry.get("updated_at", 0))
    return (_labels(entry.get("models"), "agy"), _labels(entry.get("codex_models"), "codex"),
            age if type(age) in (float, int) else 0)


def _save_catalog(path, models, codex, last):
    """Keep only the current directory and a short-lived diff. Partial probes never erase it."""
    now = time.time()
    old, previous, _ = _read_catalog(path, _stamp(path))
    prior = _read(path) if _stamp(path) else {}
    changes = {}
    for provider, before, after in (("agy", old, models), ("codex", previous, codex)):
        seen = prior.get("discovered", {})
        dates = seen.get(provider) if isinstance(seen, dict) else None
        prior_dates = dates if isinstance(dates, dict) else {}
        added = set(after) - set(before) if before else set()
        changes[provider] = {}
        for name in after:
            stamp = now if name in added else prior_dates.get(name)
            if isinstance(stamp, (int, float)) and 0 <= now - stamp <= 7 * 86400 and _stable(name):
                changes[provider][name] = stamp
    write_json(path, {"updated_at": now, "agy_updated_at": last, "models": models,
                      "codex_models": codex, "tiers": _derive_tiers(models, codex), "discovered": changes})


def model_options(provider, model, effort, path=None):
    """Offer compatible alternatives from the local CLI directory. No prompt or paid probe."""
    path = path or CACHE_FILE
    rows = _read(path) if _stamp(path) else {}
    agy, codex, _ = _read_catalog(path, _stamp(path))
    catalog = agy if provider == "agy" else codex if provider == "codex" else []
    if not catalog or not model or not model.strip():
        return {}
    recent = rows.get("discovered")
    dates = recent.get(provider) if isinstance(recent, dict) else {}
    dates = dates if isinstance(dates, dict) else {}
    now = time.time()
    matches = []
    for name in catalog:
        if name == model or not _stable(name):
            continue
        if provider == "agy":
            match = _EFFORT_SUFFIX_RE.search(name)
            if not match or (match.group(1) or match.group(2)).lower() != effort:
                continue
            if model.split()[0].lower() != name.split()[0].lower():
                continue
        stamp = dates.get(name)
        new = isinstance(stamp, (int, float)) and 0 <= now - stamp <= 7 * 86400
        if new or provider == "agy":
            matches.append({"model": name, "new": new})
    return {"listed": model in catalog, "options": sorted(matches, key=lambda x: not x["new"])}


def _refresh(path: Path, discover_agy: bool):
    try:
        fresh = probe_agy_models() if discover_agy else []
        old, previous_codex, last = _read_catalog(path, _stamp(path))
        codex = _probe_codex_models(previous_codex)
        if not fresh and codex == previous_codex:
            return False
        models = fresh or old
        now = time.time()
        _save_catalog(path, models, codex, now if fresh else last)
        return bool(fresh)
    except (OSError, RuntimeError, ValueError):
        # Discovery is best-effort. Never replace a good directory with a failed probe.
        pass
    finally:
        _refresh_lock.release()


def refresh_cli_directory(provider, path):
    """Refresh metadata only. Never issue a paid CLI turn or reset authentication."""
    if provider == "codex":
        cache = codex_home() / "models_cache.json"
        stamp = _stamp(cache)
        return bool(stamp and _read_codex(cache, stamp))
    if not _refresh_lock.acquire(blocking=False):
        # A background probe may have just started during the initial status check.
        before = time.time()
        with _refresh_lock:
            return _read_catalog(path, _stamp(path))[2] >= before
    return bool(_refresh(path, True))


def _catalog(force=False, path=None):
    global _last_attempt, _pending_write
    path = path if path is not None else CACHE_FILE
    agy, saved, last = _read_catalog(path, _stamp(path))
    codex = _probe_codex_models(saved)
    now = time.time()
    stale = not agy or not 0 <= now - last < TTL_SEC
    discover_agy = force or (stale and not 0 <= now - _last_attempt < _RETRY_SEC)
    pending = _pending_write
    write = codex != saved and not (pending and pending[:2] == (path, codex)
                                   and 0 <= now - pending[2] < _RETRY_SEC)
    if (os.environ.get("JARVIS_TEST_MODE") != "1" and (discover_agy or write)
            and _refresh_lock.acquire(blocking=False)):
        if discover_agy:
            _last_attempt = now
        if write:
            _pending_write = (path, codex, now)
        try:
            threading.Thread(target=_refresh, args=(path, discover_agy),
                             name="JarvisModelCatalog", daemon=True).start()
        except RuntimeError:
            _refresh_lock.release()
    return agy, codex


def cli_models(provider: str, path=None) -> list[str]:
    agy, codex = _catalog(path=path)
    return list(codex if provider == "codex" else agy)


def get_catalog_models(provider: str, path=None) -> list[str]:
    """Return cached/live CLI models for `provider` without blocking on subprocesses."""
    return cli_models(provider, path=path)


def refresh_agy_models_sync(path=None) -> list[str]:
    """Synchronously probe live `agy models` and persist `.model_catalog.json` atomically."""
    target = path if path is not None else CACHE_FILE
    fresh = probe_agy_models()
    if not fresh:
        return []
    with _refresh_lock:
        try:
            _old, previous_codex, _last = _read_catalog(target, _stamp(target))
            codex = _probe_codex_models(previous_codex)
            now = time.time()
            _save_catalog(target, fresh, codex, now)
        except (OSError, RuntimeError, ValueError):
            pass
    return list(fresh)


_EFFORT_SUFFIX_RE = re.compile(
    r"(?:\(\s*(none|minimal|low|medium|high|xhigh|max)\s*\)|-(none|minimal|low|medium|high|xhigh|max))\s*$",
    re.IGNORECASE,
)


_GENERIC_MODEL_TOKENS = frozenset({
    "gemini", "claude", "gpt", "google", "anthropic", "openai", "model", "preview", "experimental",
})


def agy_display_label(model: str) -> str:
    """Extract a compact display name for any Antigravity model without a static alias table."""
    m = (model or "").strip()
    # Preserve the familiar short badge; other labels come directly from the catalog.
    if "hydrogen" in m.lower():
        return "Hydro"
    base = _EFFORT_SUFFIX_RE.sub("", m).strip()
    for tok in re.split(r"[\s_\-()/:.]+", base):
        if tok and not tok.isdigit() and re.search(r"[A-Za-z]", tok) and tok.lower() not in _GENERIC_MODEL_TOKENS:
            label = tok[:10]
            return label.capitalize() if label.islower() else label
    return "AGY"


_RELEASE_NUMBER = re.compile(r"(?<!\S)\d+(?:\.\d+)*(?=\s|$)")
MODEL_NAMESPACES = {"gemini": "google", "claude": "anthropic", "gpt": "openai"}


def reference_key(value: str) -> str:
    """Normalize identifier separators, preserving exact dotted version components."""
    text = unicodedata.normalize("NFKC", value).casefold().replace("-", " ").replace("_", " ")
    return " ".join(re.sub(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])", " ", text).split())


def versioned_family(value: str) -> str | None:
    """Identify a qualified version even on relays without the user's CLI catalog."""
    key = reference_key(value)
    for vendor in MODEL_NAMESPACES.values():
        if key.startswith(vendor):
            key = key[len(vendor):].strip().removeprefix("的").removeprefix("'s ").strip()
            break
    family, _, rest = key.partition(" ")
    if family in MODEL_NAMESPACES and _RELEASE_NUMBER.match(rest):
        return family
    return None


def _display_alias(requested, models):
    """A single version disappeared from a display label. No ID, effort or family substitution."""
    versions = list(_RELEASE_NUMBER.finditer(requested))
    if len(versions) != 1 or len(re.findall(r"\d+(?:\.\d+)*", requested)) != 1:
        return None
    plain = _RELEASE_NUMBER.sub("", requested)
    words = plain.casefold().split()
    # A provider name and a reasoning suffix alone are ambiguous.
    if len(_EFFORT_SUFFIX_RE.sub("", plain).split()) < 2:
        return None
    hits = {m for m in models if m.casefold().split() == words}
    return hits.pop() if len(hits) == 1 else None


def resolve_cli_model(provider: str, model: str, policy=None, *, available=None) -> str:
    """One policy for the dashboard, live routing, prewarm, and post-rejection refresh."""
    if not model or len(model) > 128 or provider not in ("codex", "agy") or not _stable(model):
        return model
    if available is None:
        available = cli_models(provider)
    models = [m for m in available or () if isinstance(m, str) and 0 < len(m) <= 128 and _stable(m)]
    if not models or (model in models and policy != "auto"):
        return model
    if provider == "codex":
        from core.api_catalog import resolve_model
        return resolve_model("", model, policy=policy, ids=models)
    exact = next((m for m in models if m.casefold() == model.casefold()), None)
    if not exact:
        alias = _display_alias(model, models)
        if alias:
            return alias
    if policy == "pinned" or (exact and policy != "auto"):
        return exact or model
    versions = list(_RELEASE_NUMBER.finditer(model))
    if len(versions) != 1 or len(re.findall(r"\d+(?:\.\d+)*", model)) != 1:
        return exact or model
    version = versions[0]
    template = re.compile(re.escape(model[:version.start()]) + r"\d{1,2}(?:\.\d{1,3})*"
                          + re.escape(model[version.end():]), re.I)
    newer = (m for m in models if template.fullmatch(m) and _version_key(m) > _version_key(model))
    return max(newer, key=_version_key, default=exact or model)


def reconcile_model_name(requested: str, available: Sequence[str]) -> str | None:
    """Compatibility for callers without a route. Never select an older, unrelated or missing ID."""
    if not requested or not available:
        return None
    provider = "agy" if " " in requested else "codex"
    resolved = resolve_cli_model(provider, requested, available=available)
    return resolved if resolved in available else None


def get_model_tiers(force_refresh: bool = False) -> dict[str, str]:
    return _derive_tiers(*_catalog(force_refresh))
