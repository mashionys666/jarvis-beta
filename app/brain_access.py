"""Owner-selected account for this conversation. Discovery is local and never probes a paid model."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from app import brain_config as bc, model_sync, router
from app.channel_selection import UnavailableSelection, channel_mode, probe_selection, resolve_reference
from core import api_catalog


class AccessError(UnavailableSelection):
    def __init__(self, zh, en, choices=()):
        super().__init__(choices)
        self.message = zh, en

    def reply(self, localize):
        return localize(*self.message) + "".join("\n" + label for label in self.choices[:5])


@dataclass(frozen=True)
class AccessRequest:
    mode: str
    route: router.RouteDecision
    persistent: bool
    body: str

    def receipt(self, localize):
        target = f"{self.route.tag} · {self.route.model}"
        note = localize("按该 API 账户计费。", "API usage may be billed.") if is_api(self.route) else ""
        return localize(f"当前对话已切到 {target}。{note}", f"This chat now uses {target}. {note}").strip()


def is_api(route):
    return bool(route and route.access_binding and route.provider not in ("codex", "agy"))


def describe_access(route, en):
    """Describe the configured path on demand. A CLI may itself be using an API key."""
    if route.provider == "codex":
        state = bc.inspect_codex_auth_status()
        if state.get("auth_mode") in {"apikey", "api_key"}:
            return "API"
        logged_in = state.get("logged_in") and state.get("auth_mode") == "chatgpt"
    elif route.provider == "agy":
        logged_in = bc.inspect_agy_status().get("logged_in")
    elif route.provider.startswith(("custom:", "watergate_")) or route.provider == "domestic":
        return "API"
    else:
        return route.provider
    if logged_in:
        return "subscription" if en else "订阅"
    return "CLI login unverified" if en else "CLI 登录未确认"


def relative_access(header, proposal, current):
    """Let the model interpret a trade-off. Only the host chooses a real same-account target."""
    from app.channel_selection import _choices
    from app.semantic_router import _NEGATED_SWITCH_RE
    if (not current or current.provider not in ("codex", "agy") or not current.model
            or current.subscription_origin or not header
            or router.is_routing_meta_question(header) or _NEGATED_SWITCH_RE.search(header)):
        return None
    lead = router.strip_address_prefix(router.switch_clauses(header)[0]).strip()
    if lead.endswith(("?", "？")) or router.access_reference(lead):
        return None
    command = re.sub(router._SWITCH_LEAD, "", re.sub(router._EN_LEAD, "", lead, flags=re.I))
    directed = bool(re.match(router._PERSISTENT_SWITCH_VERB_PREFIX, command, re.I))
    # A quote can be a phrase or an entire turn. Never require a guessed clause boundary.
    quote = proposal.get("request")
    if quote:
        from core.triage_guard import _normalize
        def evidence(text):
            return "".join(c for c in _normalize(text).casefold() if c.isalnum())
        span = evidence(quote)
        if len(span) < 2 or span not in evidence(header):
            return None
    elif not directed:
        return None
    level = proposal.get("effort")
    if proposal.get("action") == "set_mode" and proposal.get("mode") == "auto":
        # Legacy AUTO requests may use the daily slot but cannot change accounts.
        if not router.switch_reference(lead):
            return None
        level = "low"
    elif proposal.get("action") != "effort":
        return None
    if level not in {"low", "medium", "high", "xhigh"}:
        return None
    provider = current.provider
    inventory = list(_choices())
    family = next((mode for mode, model, _, _ in inventory
                   if model == current.model and (mode == "gpt") == (provider == "codex")), None)
    if not family:
        return None
    candidates = [model for mode, model, _, effort in inventory
                  if mode == family and effort in (None, level)]
    root = model_sync._EFFORT_SUFFIX_RE.sub("", current.model).strip()
    sibling = next((m for m in candidates if model_sync._EFFORT_SUFFIX_RE.sub("", m).strip() == root), None)
    tiers = router.get_model_tiers(force_refresh=False)
    preferred = tiers.get("gpt_go" if provider == "codex" else "fast") if level == "low" else None
    name = preferred if preferred in candidates else sibling
    if not name:
        return None
    check_login(provider)
    tag = bc.get_provider_display_tag(provider, name, level)
    return AccessRequest(family, router.RouteDecision(provider, name, level, f"{tag} · 订阅",
                         "会话偏好", model_policy="pinned", access_binding="subscription"), True, "")


def check_login(provider):
    if provider == "codex":
        state = bc.inspect_codex_auth_status()
        ok = state.get("logged_in") and state.get("auth_mode") == "chatgpt"
    else:
        ok = bc.inspect_agy_status().get("logged_in")
    if not ok:
        raise AccessError("未检测到该订阅的有效登录，请在「我的模型」检查账号。未改用 API。",
                          "Check the subscription login in My Models. No API was used.")


def _subscription(ref, effort):
    picked = resolve_reference(ref)
    if not picked:
        mode = {"openai": "gpt", "codex": "gpt", "google": "gemini"}.get(ref, ref)
        if mode not in model_sync.MODEL_NAMESPACES:
            raise UnavailableSelection()
        provider = "codex" if mode == "gpt" else "agy"
        tier = {"gpt": "gpt_go", "gemini": "fast", "claude": "claude_med"}[mode]
        name = router.get_model_tiers(force_refresh=False).get(tier)
        if not name or name not in model_sync.get_catalog_models(provider):
            raise UnavailableSelection()
        picked = resolve_reference(model_sync._EFFORT_SUFFIX_RE.sub("", name).strip() + " " + (effort or ""))
    if not picked:
        raise UnavailableSelection()
    mode, level, model = picked
    provider = "codex" if mode == "gpt" else "agy"
    check_login(provider)
    tag = bc.get_provider_display_tag(provider, model, level)
    return mode, router.RouteDecision(provider, model, level, f"{tag} · 订阅", "指定订阅",
                                      model_policy="pinned", access_binding="subscription")


def _sources():
    cfg = bc.get_brain_config()
    overrides = cfg.get("builtin_overrides", {})
    env = bc.read_dotenv_map()
    for vendor, label in (("openai", "OpenAI"), ("gemini", "Gemini")):
        pid = "watergate_" + vendor
        data = overrides.get(pid) or {}
        if not isinstance(data, dict):
            continue
        configured = list(data["models"]) if isinstance(data.get("models"), list) else []
        configured.append(data.get("default_model"))
        configured.extend(env.get(vendor.upper() + "_API_" + slot + "_MODEL") for slot in ("GO", "DEEP"))
        rule = cfg.get("subscription_fallback", {}).get(vendor, {})
        if rule.get("enabled"):
            configured.append(rule.get("accepted_model"))
        yield pid, label, (), configured
    for custom in cfg.get("custom_providers", ()):
        if custom["enabled"]:
            yield "custom:" + custom["id"], custom["name"], custom["aliases"] + [custom["id"]], custom["models"]


def connection(spec):
    return api_catalog._coordinate(spec["base_url"], spec["protocol"], spec["api_key"])


def _catalog(pid, configured):
    spec = bc._resolve_api_credentials_for_spec(pid)
    key = spec.get("api_key", "")
    if not key or bc.is_masked_or_keep(key) or not spec.get("base_url"):
        return "", []
    # A discovered account inventory supersedes older saved names. Never use UI example IDs.
    names = api_catalog.available(spec["base_url"], key, spec["protocol"])
    return connection(spec), names or api_catalog._safe_ids(configured)


def check_api(route, spec):
    """Recheck the exact account at dispatch, including after dashboard edits."""
    if spec["model"] == route.model and connection(spec) == route.access_binding:
        for pid, _, _, names in _sources():
            if pid == route.provider:
                binding, visible = _catalog(pid, names)
                if binding == route.access_binding and route.model in visible:
                    return
    raise AccessError("所选 API 的连接或型号已变更，请重新选择。未转交其他渠道。",
                      "API account or model changed. Select it again. No other provider was used.")


def manual_send(route, spec, policy, payload, limit, dispatch):
    """Manual billing isn't fallback consent. Retain the soft monthly cap on built-in accounts."""
    from core.failover_budget import _usage
    from core.watergate import estimate_preflight_usd

    check_api(route, spec)
    if payload.get("model", route.model) != route.model:
        raise AccessError("API 请求的型号已变化，未发送。", "The requested model changed. Request stopped.")
    if not route.provider.startswith("watergate_"):
        return dispatch()
    vendor = route.provider.removeprefix("watergate_")
    reserve = estimate_preflight_usd(vendor, route.model, json.dumps(payload, ensure_ascii=False), limit)
    cap = policy.watergate.get_monthly_cap_usd(vendor)
    if not policy.ledger.can_spend(vendor, reserve, cap)[0]:
        raise AccessError("预计超过该 API 本月的预算，已暂停请求。", "Monthly API budget reached.")
    data = dispatch()
    usage = _usage(vendor, data)
    inputs, outputs = usage or (0, 0)
    policy.ledger.record_spend(provider=vendor, model=route.model, input_tokens=inputs,
                               output_tokens=outputs, est_usd=None if usage else reserve)
    return data


def _matches(ref, model):
    """Match the wire ID or a complete family/version, including namespaced relay IDs."""
    key = model_sync.reference_key(model)
    plain = key.rsplit("/", 1)[-1]
    if ref in (key, plain):
        return 2
    family, _, tail = plain.partition(" ")
    if family in model_sync.MODEL_NAMESPACES:
        version = model_sync._RELEASE_NUMBER.match(tail)
        if ref == family or (version and ref == family + " " + version[0]):
            return 1
    return 0


def _api(ref, effort):
    ref = model_sync.reference_key(ref)
    sources = list(_sources())
    qualified = []
    for source in sources:
        pid, name, aliases, _ = source
        for alias in (name, *aliases):
            prefix = model_sync.reference_key(alias)
            if prefix and ref.startswith(prefix + " ") and (
                prefix not in model_sync.MODEL_NAMESPACES or ref.startswith(prefix + " " + prefix)
            ):
                qualified.append((source, ref[len(prefix):].strip()))
    matches = {}
    for (pid, name, _, configured), query in qualified or [(s, ref) for s in sources]:
        binding, names = _catalog(pid, configured)
        for model in names:
            score = _matches(query, model)
            if score:
                matches[pid, model] = score, name, binding
    if not matches:
        raise AccessError("已接入的 API 中没找到对应型号。请在「我的模型」检查连接并刷新型号，已保留原设置。",
                          "No matching API model. Check the connection and refresh My Models. Selection unchanged.")
    if len({pid for pid, _ in matches}) == 1:
        best = max(item[0] for item in matches.values())
        matches = {k: item for k, item in matches.items() if item[0] == best}
    if len(matches) != 1:
        raise AccessError("有多个匹配项，暂未切换。请指定渠道和型号，例如",
                          "Multiple matches. No change. Specify the connection and model.",
                          [f"切 {name} {model} API" for (_, model), (_, name, _) in matches.items()])
    (pid, model), (_, name, binding) = next(iter(matches.items()))
    family = model_sync.reference_key(model.rsplit("/", 1)[-1]).partition(" ")[0]
    mode = family if family in model_sync.MODEL_NAMESPACES else pid
    return mode, router.RouteDecision(pid, model, effort or "medium", f"{name} · API", "指定 API",
                                      model_policy="pinned", access_binding=binding)


def requested_access(header, utterance, channel, desktop_mode, decide):
    lead = router.switch_clauses(header)[0]
    request = router.access_reference(lead)
    if not request:
        return None
    kind, ref, once = request
    body = router.switch_task_body(utterance)
    if once and not body:
        raise AccessError("请把这次要做的事一起告诉我，当前设置未变。",
                          "Include the task for this turn. The current selection is unchanged.")
    if not ref:
        current = channel.access_route or channel.last_route or probe_selection(
            channel, channel_mode(channel, desktop_mode), decide)
        ref = model_sync._EFFORT_SUFFIX_RE.sub("", current.model or "").rsplit("/", 1)[-1].strip()
        if not ref:
            raise UnavailableSelection()
    mode, route = (_api if kind == "api" else _subscription)(ref, None)
    command = re.sub(router._SWITCH_LEAD, "", router.strip_address_prefix(lead).casefold())
    command = re.sub(router._EN_LEAD, "", command)
    persistent = not once and (not body or bool(re.match(router._PERSISTENT_SWITCH_VERB_PREFIX, command, re.I)))
    return AccessRequest(mode, route, persistent, body)
