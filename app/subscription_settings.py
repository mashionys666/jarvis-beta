"""Explicit, connection-bound consent for automatic local subscription handover."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
from collections.abc import Mapping

_BASES = {
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}
_LIMITS = ("task_usd", "monthly_usd", "input_per_million", "output_per_million")
_REVISION_KEY = secrets.token_bytes(32)


def auto_catalog(cfg, builtin, customs):
    """Keep the subscription target on logout. Only the executor can grant paid handover."""
    from app import brain_config as bc

    rules = cfg.get("subscription_fallback") or {}
    providers = []
    for item in builtin:
        pid = item["id"]
        vendor = {"agy": "gemini", "codex": "openai"}.get(pid)
        if vendor and rules.get(vendor, {}).get("enabled") and not item["connected"]:
            tiers = bc.get_model_tiers(force_refresh=False)
            roles = ("fast", "carbon_med", "neon_high", "claude_high") if pid == "agy" else ("gpt_go", "gpt_deep")
            item = dict(item, connected=True, models=[tiers.get(role) or bc.DEFAULT_TIERS[role] for role in roles])
        providers.append(item)
    eligible = bc._connected_catalog(providers, customs)
    # Preserve API-only installations. After explicit opt-in or revocation, no
    # other saved key may become a paid AUTO primary just because a CLI vanished.
    if rules or "agy" in eligible or "codex" in eligible:
        for vendor in _BASES:
            eligible.pop("watergate_" + vendor, None)
    return eligible


def _binding(vendor, spec):
    """Only the exact built-in official account, never an API-compatible relay."""
    if vendor not in _BASES or not isinstance(spec, Mapping) or spec.get("protocol") != vendor:
        return ""
    base = str(spec.get("base_url") or "").strip().rstrip("/")
    key = str(spec.get("api_key") or "").strip()
    if base != _BASES[vendor] or not key or "****" in key or key == "__KEEP__":
        return ""
    return hashlib.sha256((base + "\0" + key).encode()).hexdigest()


def _amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1e9:
        return 0.0
    return float(value) if math.isfinite(value) else 0.0


def _policy(raw):
    model = raw.get("accepted_model")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", model):
        return {}
    limits = {name: _amount(raw.get(name)) for name in _LIMITS}
    if not all(limits.values()) or limits["task_usd"] > limits["monthly_usd"]:
        return {}
    return dict(limits, accepted_model=model, allow_default_effort=raw.get("allow_default_effort") is True)


def normalize(raw):
    """Missing or malformed settings never opt a saved key into automatic spending."""
    result = {}
    for vendor in _BASES:
        entry = raw.get(vendor) if isinstance(raw, Mapping) else None
        if not isinstance(entry, Mapping):
            continue
        policy = _policy(entry)
        binding = entry.get("binding")
        if not isinstance(binding, str) or not re.fullmatch(r"[a-f0-9]{64}", binding):
            binding = ""
        enabled = bool(binding and policy and entry.get("enabled") is True)
        result[vendor] = dict(policy, enabled=enabled, binding=binding if enabled else "")
        if not enabled and policy and entry.get("reconnect") is True:
            result[vendor]["reconnect"] = True
    return result


def authorized(settings, vendor, spec):
    if not isinstance(settings, Mapping) or settings.get("enabled") is not True or not _policy(settings):
        return False
    binding = _binding(vendor, spec)
    return bool(binding and settings.get("binding") == binding)


def _connection(cfg, env, vendor):
    overrides = cfg.get("builtin_overrides", {}).get("watergate_" + vendor, {})
    base = overrides.get("base_url") or (env.get("OPENAI_BASE_URL") if vendor == "openai" else None)
    return dict(protocol=vendor, base_url=base or _BASES[vendor], api_key=env.get(vendor.upper() + "_API_KEY"))


def _cap(env, vendor):
    value = env.get(vendor.upper() + "_MONTHLY_BUDGET_USD") or (12 if vendor == "openai" else 28)
    try:
        return _amount(float(value))
    except (ValueError, OverflowError):
        return 0.0


def _active(cfg, env, vendor, entry):
    return (authorized(entry, vendor, _connection(cfg, env, vendor))
            and entry["monthly_usd"] <= _cap(env, vendor))


def authorized_saved(settings, vendor, spec):
    """Re-check the persisted credential too. CLI process env can survive a key deletion."""
    from app import brain_config as bc

    if not authorized(settings, vendor, spec):
        return False
    cfg = bc.get_brain_config()
    return (cfg.get("subscription_fallback", {}).get(vendor) == settings
            and _active(cfg, bc.read_dotenv_map(), vendor, settings))


def save_builtin(cfg, vendor, config_path, env_path):
    """Account changes revoke grants, even if a previously used key is later restored."""
    from app import brain_config as bc

    with bc._CONFIG_LOCK:
        rules = bc.get_brain_config(config_path)["subscription_fallback"]
        entry = rules.get(vendor, {})
        if entry.get("enabled") and not _active(cfg, bc.read_dotenv_map(env_path), vendor, entry):
            rules[vendor] = dict(_policy(entry), enabled=False, reconnect=True)
        bc.save_brain_config(dict(cfg, subscription_fallback=rules), config_path=config_path)


def _view(cfg, env, vendor):
    entry = cfg.get("subscription_fallback", {}).get(vendor, {})
    spec = _connection(cfg, env, vendor)
    binding = _binding(vendor, spec)
    # A stale cockpit tab must not authorize a different key, model or budget.
    revision = json.dumps([vendor, binding, entry], sort_keys=True).encode()
    active = _active(cfg, env, vendor, entry)
    return dict(
        _policy(entry),
        ready=bool(binding),
        enabled=active,
        reconnect=bool(entry.get("reconnect") or entry.get("enabled") and not active),
        revision=hmac.digest(_REVISION_KEY, revision, "sha256").hex(),
    )


def masked(cfg, env):
    return {vendor: _view(cfg, env, vendor) for vendor in _BASES}


def cockpit(config_path, env_path, body):
    from app import brain_config as bc

    vendor = body.get("vendor")
    if not isinstance(vendor, str) or vendor not in _BASES or not isinstance(body.get("enabled"), bool):
        return 400, {"ok": False, "reason": "invalid"}
    with bc._CONFIG_LOCK:
        cfg = bc.get_brain_config(config_path)
        env = bc.read_dotenv_map(env_path)
        current = _view(cfg, env, vendor)
        if body["enabled"]:
            if body.get("confirm_charge") is not True or not current["ready"] or current["revision"] != body.get("revision"):
                return 409, {"ok": False, "reason": "changed"}
            rule = _policy(body)
            if not rule:
                return 400, {"ok": False, "reason": "invalid"}
            if rule["monthly_usd"] > _cap(env, vendor):
                return 400, {"ok": False, "reason": "over_cap"}
            spec = _connection(cfg, env, vendor)
            if rule["accepted_model"] == spec["api_key"]:
                return 400, {"ok": False, "reason": "invalid"}
            rule.update(enabled=True, binding=_binding(vendor, spec))
        else:
            # Revocation is possible even when the key was deleted or the old limits are invalid.
            rule = dict(_policy(current), enabled=False, binding="")
        cfg.setdefault("subscription_fallback", {})[vendor] = rule
        saved = bc.save_brain_config(cfg, config_path=config_path)
        return 200, {"ok": True, "settings": _view(saved, env, vendor)}
