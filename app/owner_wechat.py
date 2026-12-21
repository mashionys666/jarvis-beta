"""Owner notification adapter. Accept only validated tool arguments, never chat text."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import threading
import time
from typing import NamedTuple
import unicodedata
from urllib.parse import urlsplit

from core.paths import get_data_dir


def confirm_on_desktop(hud, preview, *, title="发送到本人的微信"):
    """Called off Tk's thread. Approval lives only until this invocation returns."""
    from tkinter import messagebox

    epoch = hud._topic_epoch
    answered = threading.Event()
    approved = False

    def ask():
        nonlocal approved
        try:
            if answered.is_set() or hud._topic_epoch != epoch or not hud._visible:
                return
            approved = messagebox.askokcancel(
                title, preview, parent=hud.root, default=messagebox.CANCEL,
            )
        finally:
            answered.set()

    hud._post_ui(ask)
    if not answered.wait(60):
        answered.set()
        return False
    return approved and hud._topic_epoch == epoch and hud._visible


class _Destination(NamedTuple):
    config: str
    identity: str
    pin: str | None
    primary_relay: str


def _destination():
    from scripts import notify_wechat
    from core.identity import ensure_agent_identity
    from core.secure_relay import pinned_key
    from core.settings import get_cloud_host

    config = notify_wechat.scheduled_destination()
    url, member = notify_wechat.get_relay_settings()
    host = urlsplit(url).hostname
    proxy = urlsplit(os.environ.get("WECOM_PROXY_URL", "").strip())
    legacy = (not member and host and proxy.scheme == "http" and proxy.hostname == host == get_cloud_host()
              and os.environ.get("WECOM_TO_USER", "").strip() in ("", "@all")
              and not os.environ.get("PUSHPLUS_TOKEN", "").strip())
    relay = url if url and (member or legacy) else ""
    identity = ensure_agent_identity()["instance_id"] if relay else ""
    pin = pinned_key(relay, get_data_dir(auto_bootstrap=False)) if relay else None
    return _Destination(config, identity, pin, relay if legacy else "")


def send_mobile_reply(title: str, body: str) -> tuple[bool, str]:
    """Return a progress notice or a late answer to the authenticated owner's chat.

    Only the old primary configuration needs a different transport. Do not enqueue
    transient notices, change user settings or guess a recipient from the network.
    """
    from scripts.notify_wechat import send_chat_reply

    try:
        target = _destination()
    except (ValueError, OSError):
        return False, "WECOM_CONFIG_ERR"
    if not target.primary_relay:
        return send_chat_reply(title, body)

    def push(_title, reply, *, single_recipient):
        from app.peer_bridge import PeerRelayClient, PeerRelayError
        from core.render.wechat_fmt import chunk_wechat_text
        from core.tenant_media import encode_images

        if not single_recipient or not target.pin or target != _destination():
            return False, "WECOM_CONFIG_ERR"
        delivery = getattr(reply, "wechat", None)
        chunks = delivery.chunks if delivery else chunk_wechat_text(reply)
        images = encode_images(delivery.images) if delivery and delivery.images else []
        if not chunks:
            return False, "WECOM_CONFIG_ERR"
        client = PeerRelayClient(target.primary_relay, data_dir=get_data_dir(auto_bootstrap=False))
        for offset in range(0, len(chunks), 16):
            batch = {"chunks": chunks[offset:offset + 16]}
            if images and offset + 16 >= len(chunks):
                batch["images"] = images
            try:
                if target != _destination():
                    return False, "UNCERTAIN" if offset else "WECOM_CONFIG_ERR"
                result = client.post("/api/diplomat/primary/notify", batch, timeout=25 if images else 6)
            except PeerRelayError as exc:
                if not offset and exc.status in (403, 404, 405):
                    return False, "WECOM_CONFIG_ERR"
                return False, "UNCERTAIN"
            if result.get("pushed") is not True:
                if not offset and result.get("not_submitted") is True:
                    return False, "WECOM_PRE_SEND_UNAVAILABLE"
                return False, "UNCERTAIN"
        return True, "WECOM_RELAY_OK"

    return send_chat_reply(title, body, sender=push)


def _primary_text(turn, target, content, live):
    """Use the 1.2 host's existing signed delivery service. No schedule or local draft."""
    from app.peer_bridge import PeerRelayClient, PeerRelayError

    client = PeerRelayClient(target.primary_relay, data_dir=turn.base)
    try:
        status = client.post("/api/diplomat/primary/cloud-brain", {"action": "status"}, timeout=5)
        if status.get("ok") is not True or "standby_enabled" not in status:
            return False, "WECOM_CONFIG_ERR"
    except PeerRelayError:
        return False, "WECOM_CONFIG_ERR"
    if not live() or _destination() != target:
        return False, "WECOM_CONFIG_ERR"
    token = turn.key
    item = dict(item_id=token, plan_id=token, due_key=token, rev=1, due_ts=time.time(), chunks=[content])
    try:
        ack = client.post("/api/tenant/outbox/upsert", item, timeout=8)
        if ack.get("item_id") != token or ack.get("status") != "pending":
            return False, "UNCERTAIN"
        for delay in (.4, 1, 2):
            time.sleep(delay)
            report = client.post("/api/tenant/outbox/receipts", {}, timeout=4)
            if any(all(r.get(k) == token for k in ("item_id", "plan_id", "due_key"))
                   for r in report.get("receipts", ())):
                return True, "WECOM_RELAY_OK"
            if any(r.get("item_id") == token for r in report.get("issues", ())):
                return False, "UNCERTAIN"
    except PeerRelayError:
        return False, "UNCERTAIN"
    return False, "UNCERTAIN"


def _attachments(fields, base):
    from app.tools import _attachment_path

    found = {}
    for key in ("image", "file"):
        if key in fields:
            path = _attachment_path(fields[key], Path(base))
            with path.open("rb") as stream:
                found[key] = path, hashlib.file_digest(stream, "sha256").digest()
    return found


def execute(turn, fields, live):
    """One authorized call, one channel. A timeout after submission is never retried."""
    from app.tools import _api_tool_names
    from scripts import notify_wechat

    def blocked(message):
        return dict(ok=False, status="blocked", message=message)

    def allowed():
        return (live() and not turn.closed and turn.approve is not None
                and Path(turn.base).resolve() == get_data_dir(auto_bootstrap=False).resolve()
                and "notify_wechat" in _api_tool_names(turn.base))

    if not allowed():
        return blocked("微信推送不可用，请检查本机工具权限和微信桥接。")
    title, body = fields["title"].strip(), fields["body"].strip()
    preview = f"【{title}】\n{body}" if title else body
    try:
        attachments = _attachments(fields, turn.base)
    except (OSError, ValueError):
        return blocked("无法安全读取微信附件，未发送。")
    if attachments:
        preview += "\n\n" + "\n".join(f"{key} · {path}" for key, (path, _) in attachments.items())
    if (not (body or attachments) or len(preview.encode("utf-8")) > 1800 or preview.count("\n") > 15
            or any(unicodedata.bidirectional(c) in {"RLE", "LRE", "RLO", "LRO", "PDF", "LRI", "RLI", "FSI", "PDI"}
                   for c in preview)):
        return blocked("请缩短正文或移除不可见方向符后再发送。")
    target = _destination()
    if target.primary_relay and (not target.pin or attachments):
        return blocked("旧版主管通道仅支持已验证中继的文字推送。请检查中继公钥和微信配置。")
    note = "\n\n将经已绑定的主管中继投递。连接中断时可能延迟送达。" if target.primary_relay else ""
    if not turn.approve(preview + note):
        return blocked("未确认，微信未发送。")
    if not allowed() or target != _destination() or attachments != _attachments(fields, turn.base):
        return blocked("账号、权限或附件已改变，微信未发送。")
    paths = {key + "_path": path for key, (path, _) in attachments.items()}
    if target.primary_relay:
        ok, detail = _primary_text(turn, target, preview, lambda: allowed() and live())
    else:
        ok, detail = notify_wechat.send_wechat(title, body, single_recipient=True, **paths)
    if ok is True:
        return dict(ok=True, status="success", message="微信推送已受理。")
    if detail == "WECOM_PRE_SEND_UNAVAILABLE":
        return blocked("连接失败，正文尚未提交。请检查网络和中继连接。")
    if isinstance(detail, str) and detail.startswith(("WECOM_CONFIG_ERR", "WECOM_TOKEN_ERR", "WECOM_SEND_ERR", "未配置微信推送")):
        return blocked("微信未受理。请在「身份与互联」检查微信桥接、账号绑定和推送配置。")
    return dict(ok=False, status="unknown", message="未取得微信回执，请先查看微信，避免重复发送。")
