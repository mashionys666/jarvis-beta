"""Durable single-channel delivery attempts. A lost reply must never cause an automatic resend."""
from __future__ import annotations

from datetime import datetime, timedelta
import secrets

DELAYS = (60, 300)
# A transient failure before submission is safe to recover from even after
# a long outage. Back off to at most one token request per hour per item.
PRE_SEND_DELAYS = (*DELAYS, 1800, 3600)


def reserve(row: dict, now: datetime) -> str | None:
    previous = row.get("delivery", {})
    if previous:
        if previous["state"] != "retry" or now < datetime.fromisoformat(previous["after"]):
            return None
    token = secrets.token_hex(12)
    row["delivery"] = {"state": "sending", "token": token, "at": now.isoformat(),
                       "attempt": previous.get("attempt", 0) + 1}
    return token


def send_once(send, title, body):
    """Retry only known non-deliveries. Never persist private transport errors."""
    try:
        ok, detail = send(title, body, single_recipient=True)
    except Exception:
        return "unknown"
    if ok is True:
        return "accepted"
    if ok is not False or not isinstance(detail, str):
        return "unknown"
    if detail == "WECOM_PRE_SEND_UNAVAILABLE":
        return "not_sent"
    explicit = ("WECOM_CONFIG_ERR", "WECOM_TOKEN_ERR", "WECOM_SEND_ERR",
                "PUSHPLUS_ERR(", "未配置微信推送凭据", "Cloud owner changed")
    if detail.startswith(explicit) or detail == "rejected":
        return "rejected"
    return "unknown"


def settle(row: dict, result: str, now: datetime) -> None:
    attempt = row["delivery"]
    attempt.pop("token", None)
    attempt["state"] = result
    count = attempt["attempt"]
    if result == "not_sent":
        delay = PRE_SEND_DELAYS[min(count, len(PRE_SEND_DELAYS)) - 1]
    elif result == "source_unavailable" and count <= 2:
        delay = (300, 1800)[count - 1]
    elif result == "rejected" and count <= len(DELAYS):
        delay = DELAYS[count - 1]
    else:
        return
    attempt.update(state="retry", reason=result, after=(now + timedelta(seconds=delay)).isoformat())
