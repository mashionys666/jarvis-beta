"""Same-vendor handoff for interactive turns. Never modify the user's CLI login."""
from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, replace

from app import brain_config, model_sync
from app.game_guard import get_agy_credential_mtime
from app.subscription_signals import classify_failure, confirmed_exhaustion, vendor_of
from core import api_catalog


class HandoffBlocked(RuntimeError):
    """Safe message to surface without leaking an upstream diagnostic."""


def check_handoff_scope(prompt, context):
    from core.triage_guard import prepare_triage_envelope
    if prepare_triage_envelope(f"{prompt}\n{context}").force_local_only:
        raise HandoffBlocked("这段对话包含需留在本机的内容，已暂停自动接管。")


def preference(vendor):
    return (brain_config.get_brain_config().get("subscription_fallback") or {}).get(vendor) or {}


def enabled(vendor):
    return bool(vendor and preference(vendor).get("enabled"))


def _identity(vendor):
    """A local change token, never the credential value."""
    if vendor == "gemini":
        return get_agy_credential_mtime()
    try:
        return (model_sync.codex_home() / "auth.json").stat().st_mtime_ns
    except OSError:
        return 0


@dataclass
class _Cooldown:
    reason: str
    until: float
    failures: int
    probing: bool = False


class SubscriptionHealth:
    """One owner, shared by desktop and mobile. Never share a CLI session."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._states = {}

    def begin(self, key, *, peek=False):
        with self._lock:
            for candidate in (key[:2], key):
                state = self._states.get(candidate)
                if state is None:
                    continue
                if state.probing or state.until > self._clock():
                    return state.reason, None
                if peek:
                    return "", None
                state.probing = True
                return "", (candidate, state)
            return "", None

    def finish(self, lease, success=False):
        if lease:
            key, state = lease
            with self._lock:
                if self._states.get(key) is state:
                    if success:
                        del self._states[key]
                    else:
                        state.probing = False

    def fail(self, key, signal):
        with self._lock:
            if signal.kind in ("auth", "unavailable"):
                key = key[:2]
            last = self._states.get(key)
            failures = min(6, last.failures + 1 if last else 1)
            base = {"rate_limit": 5, "unavailable": 15, "quota": 60, "auth": 60}[signal.kind]
            delay = signal.retry_after or min(900, base * 2 ** (failures - 1))
            self._states[key] = _Cooldown(signal.kind, self._clock() + max(1, delay), failures)
            while len(self._states) > 64:
                self._states.pop(next(iter(self._states)))

    def cooling(self, route):
        vendor = vendor_of(route)
        return enabled(vendor) and bool(
            confirmed_exhaustion(route) or self.begin((vendor, _identity(vendor), route.model), peek=True)[0]
        )


_REASONS = {
    "auth": "订阅需要重新登录",
    "quota": "订阅额度已用完",
    "rate_limit": "订阅暂时限流",
    "unavailable": "订阅客户端暂不可用",
}


def forecast(owner, route, default, english):
    """Only on an explicit status query. Never claim a paid request is guaranteed."""
    vendor = vendor_of(route)
    settings = preference(vendor) if vendor else {}
    if not settings.get("enabled"):
        return default
    if vendor == "openai" and brain_config.inspect_codex_auth_status().get("auth_mode") != "chatgpt":
        return default
    signal = confirmed_exhaustion(route)
    health = getattr(owner, "_subscription_health", None)
    reason = signal.kind if signal else (health.begin((vendor, _identity(vendor), route.model), peek=True)[0]
                                         if health else "")
    if not reason:
        return default
    model = settings["accepted_model"]
    hint = (f"{model} · API subject to authorization ({reason})" if english else
            f"{_REASONS[reason]}，拟用 {model} API，发送前复核授权与费用")
    try:
        used = owner.policy.ledger.get_month_spend_usd(vendor)
        cap = min(settings["monthly_usd"], owner.policy.watergate.get_monthly_cap_usd(vendor))
    except Exception:
        return hint
    remaining = max(0, cap - used)
    return hint + (f" · est. monthly headroom ${remaining:.3f}" if english else f" · 本月预计剩余 ${remaining:.3f}")


class SubscriptionAttempt:
    """One logical step has at most one pre-authorized fallback, never a retry chain."""

    def __init__(self, health, route, vendor, task_id, settings):
        self.health = health
        self.original = route
        self.vendor = vendor
        self.task_id = task_id
        self.key = (vendor, _identity(vendor), route.model)
        self.settings = settings
        self.reason = ""
        self.lease = None
        self.subscription_login = True

    @classmethod
    def create(cls, owner, route, task_id):
        vendor = vendor_of(route)
        if not vendor or not task_id:
            return None
        settings = preference(vendor)
        if not settings.get("enabled"):
            return None
        if not hasattr(owner, "_subscription_health"):
            owner._subscription_health = SubscriptionHealth()
        return cls(owner._subscription_health, route, vendor, task_id, settings)

    def plan(self):
        # An absent credential file is not proof of failed login. A system keychain
        # may still work. Don't use an OAuth cooldown for a CLI in API key mode.
        if self.vendor == "openai":
            state = brain_config.inspect_codex_auth_status()
            self.subscription_login = state.get("auth_mode") == "chatgpt"
            if not self.subscription_login:
                return self.original
        if quota := confirmed_exhaustion(self.original):
            self.reason = quota.kind
        else:
            self.reason, self.lease = self.health.begin(self.key)
        return self.api_route() if self.reason else self.original

    def rejected(self, exc):
        signal = classify_failure(exc)
        if signal is None or self.reason or not self.subscription_login:
            return False
        if self.vendor == "openai" and brain_config.inspect_codex_auth_status().get("auth_mode") != "chatgpt":
            return False
        self.health.fail(self.key, signal)
        self.reason = signal.kind
        return True

    def api_route(self):
        model = self.settings["accepted_model"]
        effort = "" if self.settings.get("allow_default_effort") else self.original.effort
        return replace(
            self.original, model=model, provider="watergate_" + self.vendor, effort=effort,
            tag=f"{model} · API · {effort or '默认'}", reason=_REASONS[self.reason],
            subscription_origin=self.original, fallbacks=(), model_policy="pinned",
        )

    def meter(self, policy, runner):
        return account_meter(policy, runner, self.vendor, self.task_id, self.settings, self.api_route().effort)[0]


def account_meter(policy, runner, vendor, task_id, grant, effort, *, live=lambda: True):
    """One task and monthly ledger across parent, children and synthesis."""
    from app.subscription_settings import authorized_saved as authorized
    from core.failover_budget import metered_failover

    settings = dict(preference(vendor))
    model = grant["accepted_model"]
    spec = runner._resolve_runtime_spec(model)
    if grant != settings or not authorized(settings, vendor, spec):
        raise HandoffBlocked("备用 API 连接或授权已变化，请在「我的模型」重新确认。")
    visible = api_catalog.available(spec["base_url"], spec["api_key"], spec["protocol"])
    if visible and model not in visible:
        raise HandoffBlocked("备用型号已不在该账号的可用列表，请在「我的模型」重新选择。")
    cap = min(settings["monthly_usd"], policy.watergate.get_monthly_cap_usd(vendor))

    def current():
        return (live() and preference(vendor) == settings and policy.watergate.get_monthly_cap_usd(vendor) >= cap
                and authorized(settings, vendor, runner._resolve_runtime_spec(model)))

    return metered_failover(
        ledger=policy.ledger, provider=vendor, model=model, task_id=task_id, effort=effort,
        monthly_usd=cap, task_usd=settings["task_usd"], input_per_million=settings["input_per_million"],
        output_per_million=settings["output_per_million"],
        credential_tag=hashlib.sha256(spec["api_key"].encode()).hexdigest()[:12],
        revalidate=current,
    ), spec
