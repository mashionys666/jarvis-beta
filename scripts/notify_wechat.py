#!/usr/bin/env python3
r"""
Jarvis OS — 个人微信推送器（企业微信、租户中继与 PushPlus）

消息发送到个人微信聊天列表：
1. 企业微信自建应用 + 个人微信插件（WECOM_CORP_ID / WECOM_AGENT_ID / WECOM_SECRET / WECOM_TO_USER，支持可选 WECOM_PROXY_URL）
   - 适合固定 IP 云服务器；若在 GitHub Actions 动态 IP 下触发 errcode 60020，自动无缝降级到 PushPlus。
2. PushPlus 推送加（PUSHPLUS_TOKEN）
   - 微信扫码关注公众号获取 Token，可用于动态 IP 环境。
3. 已开启租户桥接的家庭管家可使用签名云中继发送文字和图片。

用法：
  py -3 scripts/notify_wechat.py --title "测试标题" --body "测试内容"
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.addressing import persona_aliases
from core.identity import canonical_json, get_agent_display_name
from core.peer_settings import get_relay_settings
from core.render.wechat_fmt import chunk_wechat_text
from core.tenant_media import MAX_BODY_BYTES, MAX_CHUNKS, decode_images, encode_file, encode_image, validate_chunks
from core.wecom_recipient import recipient_error

WECOM_ORIGIN = "https://qyapi.weixin.qq.com"
_RECIPIENT_ERROR = "WECOM_CONFIG_ERR: Set one WeCom recipient (WECOM_TO_USER)"
_cloud_owner = None


def bind_cloud_owner(owner):
    """Pin delivery to the identity verified at service startup, including after dotenv reloads."""
    global _cloud_owner
    _cloud_owner = owner

def _strip_rich_tags(body: str) -> str:
    """企业微信纯文本通道：剥离 ==/!!/** 轻量高亮标记，保持纯文本整洁。"""
    txt = re.sub(r"==(.+?)==", r"\1", body)
    txt = re.sub(r"!!(.+?)!!", r"\1", txt)
    txt = re.sub(r"\*\*(.+?)\*\*", r"\1", txt)
    return txt


def _render_wechat_html(body: str, image_url: str = "", file_url: str = "", file_name: str = "") -> str:
    """将轻量标记（**加粗** / ==琥珀金高亮== / !!紧急红高亮!!）及可选图片/文件链接渲染为微信易读卡片 HTML。"""
    lines_html: list[str] = []
    for raw_line in body.splitlines():
        s = html.escape(raw_line)
        s = re.sub(r"!!(.+?)!!", r'<span style="color:#dc2626;font-weight:700;">\1</span>', s)
        s = re.sub(r"==(.+?)==", r'<span style="color:#b45309;background:#fef3c7;padding:1px 5px;border-radius:4px;font-weight:700;">\1</span>', s)
        s = re.sub(r"\*\*(.+?)\*\*", r'<b style="color:#111827;">\1</b>', s)
        stripped = raw_line.strip()
        if not stripped:
            lines_html.append('<div style="height:8px;"></div>')
        elif stripped.startswith(("📝", "⏰", "📌", "🔔", "📧")):
            lines_html.append(
                f'<div style="margin:10px 0 4px 0;padding-left:8px;border-left:3px solid #0284c7;font-weight:700;color:#0f172a;font-size:15px;">{s}</div>'
            )
        elif stripped.startswith(("↳", "（")):
            lines_html.append(f'<div style="color:#64748b;font-size:13px;margin:2px 0 4px 6px;">{s}</div>')
        else:
            lines_html.append(f'<div style="margin:3px 0;">{s}</div>')

    if image_url:
        esc_u = html.escape(image_url)
        lines_html.append(
            f'<div style="margin:12px 0;"><img src="{esc_u}" style="max-width:100%;border-radius:10px;box-shadow:0 2px 8px rgba(0,0,0,0.12);" />'
            f'<div style="margin-top:6px;font-size:13px;"><a href="{esc_u}" style="color:#0284c7;text-decoration:none;">🔍 点击查看 / 长按保存高清原图（24h 有效）</a></div></div>'
        )
    if file_url:
        esc_f = html.escape(file_url)
        esc_n = html.escape(file_name or "点击下载文件")
        lines_html.append(
            f'<div style="margin:14px 0;padding:10px 14px;background:#f0f9ff;border:1px solid #bae6fd;border-radius:8px;">'
            f'📎 <b>附件就绪</b>：<a href="{esc_f}" style="color:#0369a1;font-weight:700;text-decoration:underline;">{esc_n}（点击下载，24h 加密有效）</a></div>'
        )

    inner = "\n".join(lines_html)
    return (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\',\'Microsoft YaHei\',sans-serif;'
        'font-size:15px;line-height:1.7;color:#1f2937;padding:4px 2px;">'
        f"{inner}"
        "</div>"
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_HTTPS = urllib.request.build_opener(_NoRedirect())


def _http_json(url: str, payload: dict | None = None, timeout: int = 15, extra_headers: dict[str, str] | None = None) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with _HTTPS.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _wecom_proxy_headers(api_base: str) -> dict[str, str]:
    """当通过自建云端固定 IP 网关转发企业微信请求时，自动附带鉴权头防公网盗刷。"""
    if urllib.parse.urlsplit(api_base).scheme != "https":
        raise ValueError("WECOM_PROXY_URL requires HTTPS")
    if urllib.parse.urlsplit(api_base).hostname == urllib.parse.urlsplit(WECOM_ORIGIN).hostname:
        return {}
    tok = os.environ.get("JARVIS_MOBILE_TOKEN", "").strip()
    return {"X-Jarvis-Token": tok} if tok else {}


def _wecom_upload_media(api_base: str, token: str, media_type: str, file_path: Path) -> str:
    import uuid

    boundary = f"----JarvisWeCom{uuid.uuid4().hex}"
    data = bytearray()
    data.extend(f"--{boundary}\r\n".encode("utf-8"))
    safe_name = re.sub(r'[\x00-\x1f"]', "_", file_path.name)
    data.extend(f'Content-Disposition: form-data; name="media"; filename="{safe_name}"\r\n'.encode("utf-8"))
    data.extend(b"Content-Type: application/octet-stream\r\n\r\n")
    data.extend(file_path.read_bytes())
    data.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    p_hdrs = _wecom_proxy_headers(api_base)
    req = urllib.request.Request(
        f"{api_base}/cgi-bin/media/upload?access_token={token}&type={media_type}",
        data=bytes(data),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", **p_hdrs},
        method="POST",
    )
    with _HTTPS.open(req, timeout=45) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="replace"))
    if res.get("errcode", 0) != 0:
        raise RuntimeError(f"WECOM_UPLOAD_ERR({res.get('errcode')}): {res.get('errmsg', '')}")
    return str(res["media_id"])


def _prepare_wecom_upload_file(path: Path, temp_dir: Path) -> Path:
    size = path.stat().st_size
    if size > 20 * 1024 * 1024:
        raise ValueError("WECOM_MEDIA_TOO_LARGE(>20MB)")
    if size < 5:
        if path.suffix.lower() not in {".txt", ".md", ".csv", ".json", ".log"}:
            raise ValueError("WECOM_MEDIA_TOO_SMALL(<5B)")
        padded = temp_dir / path.name
        padded.write_bytes(path.read_bytes().ljust(5, b"\n"))
        return padded
    return path


def _deliver_wecom_media(path: Path, title: str, upload, send) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="jarvis-wecom-") as temp:
        upload_path = _prepare_wecom_upload_file(path, Path(temp))
        suffix, size = path.suffix.lower(), upload_path.stat().st_size
        preferred = "file"
        if suffix in {".png", ".jpg", ".jpeg"} and size <= 10 * 1024 * 1024:
            preferred = "image"
        elif suffix == ".mp4" and size <= 10 * 1024 * 1024:
            preferred = "video"
        elif suffix == ".amr" and size <= 2 * 1024 * 1024:
            preferred = "voice"
        for kind in dict.fromkeys((preferred, "file")):
            try:
                content = {"media_id": upload(kind, upload_path)}
                if kind == "video":
                    content["title"] = (title or path.stem)[:64]
                ok, detail = send(kind, content)
                if ok:
                    return True, detail
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                detail = f"WECOM_MEDIA_ERR: {exc}"
        return False, detail


def _send_wecom_media_item(
    api_base: str, token: str, agent_id: int, to_user: str, path: Path, *,
    title: str = "", p_hdrs: dict[str, str] | None = None,
) -> tuple[bool, str]:
    def send(kind: str, content: dict) -> tuple[bool, str]:
        response = _http_json(
            f"{api_base}/cgi-bin/message/send?access_token={token}",
            payload={"touser": to_user, "msgtype": kind, "agentid": agent_id, kind: content},
            extra_headers=p_hdrs,
        )
        code = response.get("errcode", 0)
        return (False, f"WECOM_SEND_ERR({code}): {response.get('errmsg', '')}") if code != 0 else (True, "WECOM_OK")

    return _deliver_wecom_media(path, title, lambda kind, p: _wecom_upload_media(api_base, token, kind, p), send)


def send_wecom_app(
    title: str,
    body: str,
    image_path: Path | None = None,
    file_path: Path | None = None,
    *,
    chunks: list[str] | None = None,
    images: list[Path] | None = None,
) -> tuple[bool, str]:
    """企业微信自建应用消息推送（配合企业微信后台开启「微信插件」，直达个人微信独立栏，支持原生图片与文件）。"""
    attachments = [*([image_path] if images is None and image_path is not None else images or []),
                   *([file_path] if file_path is not None else [])]
    for path in (image_path, *attachments):
        if path is not None and not Path(path).is_file():
            return False, f"FILE_NOT_FOUND: {path}"
    corp_id = os.environ.get("WECOM_CORP_ID", "").strip()
    agent_id = os.environ.get("WECOM_AGENT_ID", "").strip()
    secret = os.environ.get("WECOM_SECRET", "").strip()
    to_user = os.environ.get("WECOM_TO_USER", "").strip()
    if _cloud_owner is not None:
        from scripts.cloud_vault_runtime import primary_owner
        try:
            matched = _cloud_owner and primary_owner(os.environ) == _cloud_owner
        except ValueError:
            matched = False
        if not matched:
            return False, "Cloud owner changed, restart with verified settings"
        to_user = _cloud_owner
    api_base = (os.environ.get("WECOM_PROXY_URL", "").strip() or WECOM_ORIGIN).rstrip("/")

    if not (corp_id and agent_id and secret):
        return False, "SKIP_NO_WECOM_CONFIG"
    if recipient_error(to_user, os.environ.get("WECOM_ALLOW_USER", "")):
        return False, _RECIPIENT_ERROR

    try:
        if urllib.parse.urlsplit(api_base).scheme != "https":
            return False, "WECOM_CONFIG_ERR: WECOM_PROXY_URL requires HTTPS"
        p_hdrs = _wecom_proxy_headers(api_base)
        q = urllib.parse.urlencode({"corpid": corp_id, "corpsecret": secret})
        # This GET cannot have delivered the message. Once a message POST may
        # have started, a timeout must instead be treated as a lost receipt.
        try:
            tok_resp = _http_json(f"{api_base}/cgi-bin/gettoken?{q}", extra_headers=p_hdrs)
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                return False, "WECOM_TOKEN_ERR: request rejected"
            return False, "WECOM_PRE_SEND_UNAVAILABLE"
        except (OSError, http.client.HTTPException, ValueError):
            return False, "WECOM_PRE_SEND_UNAVAILABLE"
        if not isinstance(tok_resp, dict):
            return False, "WECOM_PRE_SEND_UNAVAILABLE"
        if tok_resp.get("errcode") != 0:
            return False, f"WECOM_TOKEN_ERR({tok_resp.get('errcode')})"
        token = tok_resp.get("access_token")
        if not isinstance(token, str) or not token.strip():
            return False, "WECOM_PRE_SEND_UNAVAILABLE"

        clean_body = _strip_rich_tags(body).strip()
        # 独立对话中的助手回复直接发送正文。
        if not title or any(title.strip().casefold() == alias.casefold() for alias in persona_aliases(get_agent_display_name())):
            content = clean_body
        else:
            content = f"【{title.strip()}】\n{clean_body}".strip()
        msg_payload = {
            "touser": to_user,
            "msgtype": "text",
            "agentid": int(agent_id),
            "safe": 0,
        }
        all_chunks = chunks if chunks is not None else chunk_wechat_text(content)
        if not all_chunks and not attachments:
            return False, "WECOM_CONFIG_ERR: empty message"
        for chunk in all_chunks:
            msg_payload["text"] = {"content": chunk}
            send_resp = _http_json(f"{api_base}/cgi-bin/message/send?access_token={token}", payload=msg_payload, extra_headers=p_hdrs)
            if type(send_resp.get("errcode")) is not int:
                return False, "UNCERTAIN: malformed WeCom acknowledgment"
            if send_resp.get("invaliduser") or send_resp.get("unlicenseduser"):
                return False, "WECOM_SEND_ERR: recipient rejected"
            if send_resp["errcode"] != 0:
                return False, f"WECOM_SEND_ERR({send_resp.get('errcode')}): {send_resp.get('errmsg', '')}"

        for path in attachments:
            ok, detail = _send_wecom_media_item(
                api_base, token, int(agent_id), to_user, Path(path), title=title, p_hdrs=p_hdrs,
            )
            if not ok:
                return False, detail
        return True, "WECOM_OK"
    except Exception as exc:
        return False, f"WECOM_EXC: {type(exc).__name__}"


def send_pushplus(
    title: str,
    body: str,
    image_path: Path | None = None,
    file_path: Path | None = None,
) -> tuple[bool, str]:
    """PushPlus 个人微信推送（带可选 24h 加密本机直传原图/文件下载链）。"""
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if not token:
        return False, "SKIP_NO_PUSHPLUS_CONFIG"

    img_url = ""
    f_url = ""
    f_name = ""
    try:
        if image_path or file_path:
            from app.mobile_gateway import stage_outbox_file

            if image_path and image_path.is_file():
                img_url = stage_outbox_file(image_path)
            if file_path and file_path.is_file():
                f_url = stage_outbox_file(file_path)
                f_name = file_path.name

        resp = _http_json(
            "https://www.pushplus.plus/send",
            payload={
                "token": token,
                "title": (title or "Jarvis")[:80],
                "content": _render_wechat_html(body, image_url=img_url, file_url=f_url, file_name=f_name),
                "template": "html",
            },
        )
        if not isinstance(resp, dict) or type(resp.get("code")) is not int:
            return False, "UNCERTAIN: malformed PushPlus acknowledgment"
        if resp["code"] == 200:
            return True, "PUSHPLUS_OK"
        return False, f"PUSHPLUS_ERR({resp.get('code')}): {resp.get('msg', '')}"
    except Exception as exc:
        return False, f"PUSHPLUS_EXC: {exc}"


def _send_tenant_push(
    title: str, body: str, *, image_path: Path | None = None, file_path: Path | None = None,
    chunks: list[str] | None = None,
) -> tuple[bool, str]:
    from app.peer_bridge import PeerRelayClient, PeerRelayError

    client = None
    try:
        relay_url, tenant_bridge_enabled = get_relay_settings()
        if not (relay_url and tenant_bridge_enabled):
            return False, ""
        payload = {"title": title, "body": body}
        timeout = 12
        extra = None
        client = PeerRelayClient(relay_url)
        if chunks is None and body.strip():
            formatted = f"【{title.strip()}】\n{body.strip()}" if title.strip() else body.strip()
            parts = chunk_wechat_text(formatted)
            if len(parts) > 1:
                payload = {"title": "", "body": ""}
                chunks = parts
        if chunks is not None:
            payload["chunks"] = chunks[:MAX_CHUNKS]
        if image_path is not None:
            image_path = Path(image_path)
            if image_path.suffix.lower() in {".png", ".jpg", ".jpeg"}:
                payload["image"] = encode_image(image_path)
                timeout = 35
            else:
                payload["file"] = encode_file(image_path)
                timeout = 45
        if file_path is not None:
            attachment = encode_file(Path(file_path))
            combined = {**payload, "file": attachment}
            if "file" in payload or ("image" in payload and len(canonical_json(combined)) > MAX_BODY_BYTES):
                extra = {"title": "", "body": "", "file": attachment}
            else:
                payload = combined
            timeout = 45
        parts = chunks or []
        for offset in range(0, max(1, len(parts)), MAX_CHUNKS):
            batch = parts[offset:offset + MAX_CHUNKS]
            last = offset + MAX_CHUNKS >= len(parts)
            message = payload if chunks is None else ({**payload, "chunks": batch} if last else {"chunks": batch})
            result = client.post("/api/tenant/push", message, timeout=timeout)
            if result.get("pushed") is not True:
                if offset == 0 and result.get("pushed") is False and result.get("not_submitted") is True:
                    return False, "WECOM_PRE_SEND_UNAVAILABLE"
                return False, "UNCERTAIN: 未取得全部分段的投递回执"
        if result.get("pushed") is True and extra is not None:
            result = client.post("/api/tenant/push", extra, timeout=45)
        if result.get("pushed") is True:
            return True, "WECOM_RELAY_OK"
        return False, "租户中继未能投递微信通知"
    except PeerRelayError as exc:
        # Once the sealed request may have been submitted, never infer non-delivery from a timeout.
        if client is not None and getattr(client, "_transport_key", False) is None:
            if exc.status == 426:
                return False, "WECOM_CONFIG_ERR: 请在身份与互联核对中继公钥和版本"
            return False, "WECOM_PRE_SEND_UNAVAILABLE"
        return False, "UNCERTAIN: 微信中继未返回完整投递回执"
    except (AttributeError, OSError, ValueError) as exc:
        return False, f"租户中继微信推送失败：{exc}"


class RelayedWeChatReply(str):
    """A desktop-rendered reply received by the primary WeChat tunnel."""

    def __new__(cls, text: str, chunks: list[str], images: list[tuple[str, bytes]]):
        reply = super().__new__(cls, text)
        reply.chunks = chunks
        reply.images = images
        return reply


def read_desktop_wechat_reply(payload: dict) -> str:
    text = str(payload.get("reply") or "")
    rich = payload.get("wechat")
    if not isinstance(rich, dict):
        return text
    try:
        chunks = rich["chunks"]
        if not isinstance(chunks, list) or not 1 <= len(chunks) <= 16:
            return text
        for index in range(0, len(chunks), MAX_CHUNKS):
            validate_chunks(chunks[index:index + MAX_CHUNKS])
        images = decode_images(rich.get("images", []))
    except (KeyError, ValueError):
        return text
    return RelayedWeChatReply(text, chunks, images)


def scheduled_destination() -> str:
    """Bind cached text retries to the original routing configuration, without storing credentials."""
    import hashlib
    from app.config import load_dotenv

    load_dotenv()
    fields = ("WECOM_CORP_ID", "WECOM_AGENT_ID", "WECOM_TO_USER", "WECOM_ALLOW_USER",
              "WECOM_PROXY_URL", "PUSHPLUS_TOKEN")
    route = [*get_relay_settings(), *[os.environ.get(name, "").strip() for name in fields]]
    return hashlib.sha256(json.dumps(route).encode("utf-8")).hexdigest()


def send_wechat(
    title: str,
    body: str,
    image_path: Path | None = None,
    file_path: Path | None = None,
    *,
    single_recipient: bool = False,
) -> tuple[bool, str]:
    """通过企业微信、家庭租户中继或 PushPlus 发送微信通知。"""
    for path in (image_path, file_path):
        if path is not None and not Path(path).is_file():
            return False, f"FILE_NOT_FOUND: {path}"
    delivery = getattr(body, "wechat", None)
    if delivery and isinstance(getattr(delivery, "frozen_images", None), list):
        body = RelayedWeChatReply(str(body), delivery.chunks, decode_images(delivery.frozen_images))
    elif delivery and (delivery.images or len(delivery.chunks) > 1):
        return send_wechat_delivery(title, delivery.chunks, delivery.images)
    if isinstance(body, RelayedWeChatReply):
        with tempfile.TemporaryDirectory(prefix="jarvis-wechat-") as directory:
            paths = []
            for index, (name, blob) in enumerate(body.images):
                path = Path(directory) / f"{index}-{name}"
                path.write_bytes(blob)
                paths.append(path)
            return send_wechat_delivery(title, body.chunks, paths)

    from app.config import load_dotenv

    load_dotenv()
    errors: list[str] = []

    recipient = os.environ.get("WECOM_TO_USER", "").strip()
    direct_recipient = _cloud_owner is not None or not recipient_error(recipient, os.environ.get("WECOM_ALLOW_USER", ""))
    if direct_recipient:
        ok, msg = send_wecom_app(title, body, image_path=image_path, file_path=file_path)
        if ok:
            return True, msg
        if single_recipient and msg != "SKIP_NO_WECOM_CONFIG":
            return False, msg
        if msg != "SKIP_NO_WECOM_CONFIG":
            errors.append(msg)

    primary_configured = all(os.environ.get(key, "").strip() for key in ("WECOM_CORP_ID", "WECOM_AGENT_ID", "WECOM_SECRET"))
    if primary_configured and not direct_recipient:
        errors.append(_RECIPIENT_ERROR)
    proxy = os.environ.get("WECOM_PROXY_URL", WECOM_ORIGIN).strip() or WECOM_ORIGIN
    try:
        proxy_requires_token = urllib.parse.urlsplit(proxy).hostname != urllib.parse.urlsplit(WECOM_ORIGIN).hostname
    except ValueError:
        proxy_requires_token = True
    if not (primary_configured and direct_recipient) or (proxy_requires_token and not os.environ.get("JARVIS_MOBILE_TOKEN", "").strip()):
        ok, detail = _send_tenant_push(title, body, image_path=image_path, file_path=file_path)
        if ok:
            return True, detail
        if detail and single_recipient:
            return False, detail
        if detail:
            errors.append(detail)

    ok2, msg2 = send_pushplus(title, body, image_path=image_path, file_path=file_path)
    if ok2:
        suffix = f" (降级自: {errors[0]})" if errors else ""
        return True, msg2 + suffix
    if msg2 != "SKIP_NO_PUSHPLUS_CONFIG":
        if single_recipient:
            # A configuration warning for an unused channel cannot tell us
            # whether PushPlus accepted this request.
            return False, msg2
        errors.append(msg2)

    if not errors:
        return False, "未配置微信推送凭据（请在 .env 或 GitHub Secrets 填写 WECOM_* 或 PUSHPLUS_TOKEN）"
    return False, " | ".join(errors)


def send_chat_reply(title: str, body: str, *, sender=None) -> tuple[bool, str]:
    """Return to the owner's conversation. Never replay a possibly accepted POST."""
    import time
    from scripts.blackbox_trim import append_blackbox

    delivery = getattr(body, "wechat", None)
    multi = (isinstance(body, RelayedWeChatReply) or
             (delivery and (delivery.images or len(delivery.chunks) > 1)))
    status = "unconfirmed"
    for attempt in (1, 2):
        try:
            # The chat already identifies its sender. Desktop and relay aliases can
            # differ during a rename. Never turn either name into a message title.
            ok, detail = (sender or send_wechat)("", body, single_recipient=True)
        except Exception:
            ok, detail = False, "unconfirmed"
        if ok:
            status = "accepted"
        elif detail.startswith("WECOM_CONFIG_ERR"):
            status = "not_sent"
        elif detail == "WECOM_PRE_SEND_UNAVAILABLE" and not multi:
            if attempt == 1:
                time.sleep(0.5)
                continue
            status = "not_sent"
        break
    # Errors from providers can contain credentials, identifiers or message content.
    code = re.match(r"^(WECOM_[A-Z_]+|PUSHPLUS_OK)(?:\((-?\d{1,8})\))?(?=[: ]|$)", str(detail))
    result = code[0] if code else "other"
    try:
        append_blackbox("微信会话回复", f"- status={status} code={result} attempts={attempt}")
    except Exception:
        pass  # Failure to write the receipt must never cause another send.
    return ok, result


def send_wechat_delivery(title: str, chunks: list[str], images: list[Path]) -> tuple[bool, str]:
    """Send ordered, preformatted chunks and native images through one configured channel."""
    from app.config import load_dotenv

    load_dotenv()
    primary = all(os.environ.get(key, "").strip() for key in ("WECOM_CORP_ID", "WECOM_AGENT_ID", "WECOM_SECRET"))
    owner = _cloud_owner is not None or not recipient_error(
        os.environ.get("WECOM_TO_USER", ""), os.environ.get("WECOM_ALLOW_USER", ""))
    proxy = os.environ.get("WECOM_PROXY_URL", WECOM_ORIGIN).strip() or WECOM_ORIGIN
    try:
        direct = urllib.parse.urlsplit(proxy).hostname == urllib.parse.urlsplit(WECOM_ORIGIN).hostname
    except ValueError:
        direct = False
    if primary and owner and (direct or os.environ.get("JARVIS_MOBILE_TOKEN", "").strip()):
        return send_wecom_app("", "", chunks=chunks, images=images)
    relay_url, tenant_enabled = get_relay_settings()
    if relay_url and tenant_enabled:
        result = _send_tenant_push("", "", chunks=chunks, image_path=images[0] if images else None)
        if not result[0]:
            return result
        for image in images[1:]:
            result = _send_tenant_push("", "", chunks=[], image_path=image)
            if not result[0]:
                return False, "UNCERTAIN: 部分内容已投递"
        return result
    for chunk in chunks:
        result = send_pushplus("", chunk)
        if not result[0]:
            return result
    for image in images:
        result = send_pushplus(title, "", image_path=image)
        if not result[0]:
            return result
    return result if chunks or images else (False, "没有可发送内容")


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 个人微信双通道推送器（支持文本/高清图/任意文件）")
    parser.add_argument("--title", required=True, help="消息标题")
    parser.add_argument("--body", required=True, help="消息正文")
    parser.add_argument("--image", default="", help="可选本地图片路径（原图发送/内嵌）")
    parser.add_argument("--file", default="", help="可选本地任意文件路径（附件发送/24h加密下载链）")
    parser.add_argument("--single-recipient", action="store_true", help="仅投递给单个已配置收件人")
    args = parser.parse_args()

    img = Path(args.image) if args.image else None
    fl = Path(args.file) if args.file else None
    recipient_options = {"single_recipient": True} if args.single_recipient else {}
    ok, detail = send_wechat(args.title, args.body, image_path=img, file_path=fl, **recipient_options)
    print(f"notify_wechat: ok={ok} detail={detail}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
