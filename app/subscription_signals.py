"""Evidence of a rejected subscription request, independent of the billing policy.

Only a trusted CLI adapter can issue a rejection after checking its execution
history. Raw stderr, user content and an HTTP status alone are never evidence.
"""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class FailureSignal:
    kind: Literal["auth", "quota", "rate_limit", "unavailable"]
    retry_after: float | None = None


def vendor_of(route) -> str | None:
    if route.provider == "codex":
        return "openai"
    # agy also hosts third-party models. Require an explicit Gemini family name.
    if route.provider == "agy":
        label = str(route.model or "").casefold()
        if label.partition(" ")[0].partition("-")[0] == "gemini":
            return "gemini"
    return None


def confirmed_exhaustion(route) -> FailureSignal | None:
    """Consult account-matched usage data only. Never start a CLI or refresh."""
    if vendor_of(route) != "gemini":
        return None
    from app.game_guard import get_agy_credential_mtime
    from core.agy_quota import gemini_exhaustion_seconds

    seconds = gemini_exhaustion_seconds(get_agy_credential_mtime())
    return FailureSignal("quota", seconds) if seconds else None


class SubscriptionRejected(RuntimeError):
    """CLI could not start, or rejected a turn before producing work."""

    def __init__(self, signal: FailureSignal, message: str = "订阅通道未接受本次请求。"):
        super().__init__(message)
        self.signal = signal


def classify_failure(exc: BaseException) -> FailureSignal | None:
    if isinstance(exc, SubscriptionRejected) and not getattr(exc, "work_uncertain", False):
        return exc.signal
    return None


async def reject_before_work(signal: FailureSignal) -> None:
    from app.desktop_actions import CURRENT, NoAnswer

    active = CURRENT.get()
    if active and (active.rows or active.api or active.closed):
        raise NoAnswer
    if active and active.cli_pending:
        await asyncio.to_thread(active.rejected)
    raise SubscriptionRejected(signal)


# These are protocol error identifiers, never searched in conversation text.
_CODES = {
    "unauthenticated": "auth",
    "authentication_required": "auth",
    "token_expired": "auth",
    "refresh_token_expired": "auth",
    "refresh_token_reused": "auth",
    "refresh_token_revoked": "auth",
    "subscription_expired": "quota",
    "usage_limit_reached": "quota",
    "usage_limit_exceeded": "quota",
    "usage_not_included": "quota",
    "quota_exceeded": "quota",
    "quota_exhausted": "quota",
    "rate_limit_exceeded": "rate_limit",
    "rate_limit_reached": "rate_limit",
}


def _delay(values: dict) -> float | None:
    raw = values.get("retry_after_seconds", values.get("retry_after", values.get("retryDelay")))
    if isinstance(raw, str):
        raw = raw.removesuffix("s")
    if isinstance(raw, bool):
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _codex_message(message: str) -> FailureSignal | None:
    # codex-rs/exec/src/exec_events.rs currently serializes ThreadErrorEvent
    # as {message} only. Accept only provider diagnostics in a terminal failure,
    # per codex-rs/protocol/src/error.rs. Do not search embedded exception text.
    message = message.replace("’", "'")
    if message.startswith(("You've hit your usage limit.", "You've hit your usage limit for ",
                           "To use Codex with your ChatGPT plan, upgrade to Plus: https://chatgpt.com/")):
        return FailureSignal("quota")
    prefix = "Your access token could not be refreshed because your refresh token "
    if message.startswith(prefix) and message[len(prefix):].startswith(("was already used.", "expired.", "was revoked.")):
        return FailureSignal("auth")
    return None


def protocol_rejection(provider: str, frame: dict) -> FailureSignal | None:
    """Read a failure frame only. Caller must separately check for previous work."""
    error = frame.get("error")
    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, dict):
        error = frame
    message = error.get("message")
    fields = [frame] if error is frame else [frame, error]
    if isinstance(message, str) and message.startswith("{") and len(message) < 16384:
        try:
            structured = json.loads(message)
        except (ValueError, RecursionError):
            return None
        if isinstance(structured, dict):
            fields.append(structured)
            error = structured.get("error", structured)
            if not isinstance(error, dict):
                return None
            if error is not structured:
                fields.append(error)
    details = error.get("details")
    if isinstance(details, list):
        fields.extend(d for d in details if isinstance(d, dict) and
                      d.get("@type") in ("type.googleapis.com/google.rpc.ErrorInfo",
                                         "type.googleapis.com/google.rpc.RetryInfo"))
    kinds = set()
    retry = None
    for item in fields:
        retry = retry or _delay(item)
        for key in ("code", "status", "reason", "error_code"):
            value = item.get(key)
            if value is None:
                continue
            code = str(value).strip().lower()
            if code in ("401", "429", "resource_exhausted", "error", "failed"):
                continue
            if code not in _CODES:
                return None
            kinds.add(_CODES[code])
    if len(kinds) == 1:
        return FailureSignal(kinds.pop(), retry)
    if not kinds and isinstance(message, str):
        if provider == "codex":
            return _codex_message(message)
        if provider == "agy" and message.strip() in ("Authentication required", "Authentication required."):
            return FailureSignal("auth")
    return None
