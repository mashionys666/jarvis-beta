"""Single-person WeCom setup shared by the cockpit, probes and sender."""

import re
from urllib.parse import urlsplit


def recipient_error(recipient: str, allowed: str = "") -> str:
    recipient = recipient.strip()
    allowed = allowed.strip()
    if not recipient or recipient.casefold() == "@all":
        return "missing"
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", recipient):
        return "invalid"
    if allowed and recipient != allowed:
        return "owner"
    return ""


_HINTS = {
    "missing": ("请填写企微个人收件人 UserID，空值或旧版 @all 无法接收私人提醒。",
                "Enter one WeCom recipient UserID. Blank and legacy @all settings cannot receive private reminders."),
    "invalid": ("请只填写一个企业微信成员 UserID。", "Enter exactly one WeCom member UserID."),
    "owner": ("收件人须与已授权的企业微信成员一致。", "The recipient must match the authorized WeCom member."),
    "credentials": ("请补齐企业 ID、应用 ID 和应用密钥。", "Enter the WeCom CorpID, AgentID and app secret."),
    "agent": ("请填写数字应用 ID。", "Enter a numeric WeCom AgentID."),
    "proxy": ("企微代理需要可信的 HTTPS 地址，请核对旧版配置。",
              "Check your old WeCom proxy settings. A trusted HTTPS address is required."),
}


def valid_proxy(proxy: str) -> bool:
    if not proxy:
        return True
    try:
        parts = urlsplit(proxy)
        return bool(parts.scheme == "https" and parts.hostname and parts.username is None
                    and not parts.query and not parts.fragment and parts.port != 0)
    except ValueError:
        return False


def push_hint(get, lang: str) -> str:
    """Return a safe explanation without exposing the owner, host or credentials."""
    def value(key):
        return (get(key) or "").strip()

    credentials = [value(key) for key in ("WECOM_CORP_ID", "WECOM_AGENT_ID", "WECOM_SECRET")]
    recipient = value("WECOM_TO_USER")
    if not any(credentials):
        return ""
    reason = recipient_error(recipient, value("WECOM_ALLOW_USER"))
    if not reason and not all(credentials):
        reason = "credentials"
    if not reason and not re.fullmatch(r"[1-9][0-9]{0,10}", credentials[1]):
        reason = "agent"
    if not reason and not valid_proxy(value("WECOM_PROXY_URL")):
        reason = "proxy"
    return _HINTS[reason][lang == "en"] if reason else ""


def validate_update(get, updates, lang: str) -> str:
    # Unrelated changes, including a switch to PushPlus, may leave old fields untouched.
    if not valid_proxy(updates.get("WECOM_PROXY_URL", "")):
        return _HINTS["proxy"][lang == "en"]
    if "WECOM_TO_USER" not in updates:
        return ""
    recipient = updates["WECOM_TO_USER"]
    if not recipient and not any(updates.get(k, get(k)) for k in ("WECOM_CORP_ID", "WECOM_SECRET")):
        return ""
    reason = recipient_error(recipient, get("WECOM_ALLOW_USER") or "")
    return _HINTS[reason][lang == "en"] if reason else ""
