"""Credential-scoped WeCom transport and owner task staging for the peer relay."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import re
import struct
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.message import Message
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.doc_extract import sanitize_attachment_filename, sniff_extension_from_bytes
from core.cloud_task_lease import (
    LEASE_TTL_SEC, MAX_LEASE_RUN_SEC, MAX_PENDING_PER_SLOT,
    MAX_RUN_NOTICE, OFFLINE_KEY_REQUIRED, SLOT_PAUSED_NOTICE, compute_initial_deadline,
)
from core.identity import canonical_json, validate_instance_id
from core.i18n import get_persona_prompt
from core.personal_vault import VaultStore, checked
from core.paths import require_plain_path
from core.watergate import DomesticChatTransport
from scripts.notify_wechat import WECOM_ORIGIN, _deliver_wecom_media, _http_json, _wecom_upload_media
from scripts.wecom_crypto import _sha1_signature
from scripts import wecom_voice


_LOGGER = logging.getLogger(__name__)

MAX_MEDIA_BYTES = 25 * 1024 * 1024
_MEDIA_FETCH_SEM = threading.BoundedSemaphore(2)
OWNER_TYPES = {"text", "file", "image", "voice"}
_MEDIA_DEFAULTS = {"file": ".bin", "image": ".jpg", "voice": ".amr"}
_UNSAFE_SUFFIXES = {
    ".apk", ".app", ".bat", ".cmd", ".com", ".cpl", ".dll", ".dmg", ".exe", ".hta", ".html", ".htm",
    ".iso", ".jar", ".js", ".jse", ".lnk", ".mht", ".msi", ".ps1", ".py", ".reg", ".scr", ".sh",
    ".svg", ".url", ".vb", ".vbe", ".vbs", ".wsf", ".wsh",
}


def _plain_xml(raw: bytes) -> dict[str, str]:
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ValueError("Invalid XML declaration")
    root = ET.fromstring(raw.decode("utf-8"))
    fields = {child.tag: child.text or "" for child in root}
    if root.tag != "xml" or len(fields) != len(root) or any(len(child) for child in root):
        raise ValueError("Invalid callback XML")
    return fields


def decode_callback(tenant: dict, method: str, query: str, body: bytes) -> str | dict:
    params = urllib.parse.parse_qs(query, max_num_fields=12, keep_blank_values=True)
    if any(len(values) != 1 for values in params.values()):
        raise ValueError("Repeated callback field")
    signature, timestamp, nonce = (params.get(field, [""])[0] for field in ("msg_signature", "timestamp", "nonce"))
    encrypted = params.get("echostr", [""])[0] if method == "GET" else _plain_xml(body).get("Encrypt", "").strip()
    if not (encrypted and re.fullmatch(r"[0-9]{1,12}", timestamp) and nonce and len(nonce) <= 128
            and re.fullmatch(r"[0-9a-f]{40}", signature)):
        raise ValueError("Invalid callback fields")
    if abs(time.time() - int(timestamp)) > 300:
        raise ValueError("Expired callback")
    expected = _sha1_signature(tenant["wecom_token"], timestamp, nonce, encrypted)
    if not hmac.compare_digest(expected, signature):
        raise ValueError("Invalid callback signature")
    key = base64.b64decode(tenant["wecom_aes_key"] + "=", validate=True)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    padded = decryptor.update(base64.b64decode(encrypted, validate=True)) + decryptor.finalize()
    padding = padded[-1] if padded else 0
    if not 1 <= padding <= 32 or padded[-padding:] != bytes([padding]) * padding:
        raise ValueError("Invalid callback padding")
    plain = padded[:-padding]
    if len(plain) < 20:
        raise ValueError("Invalid callback length")
    end = 20 + struct.unpack(">I", plain[16:20])[0]
    if plain[end:] != tenant["wecom_corp_id"].encode("utf-8"):
        raise ValueError("Invalid callback corporation")
    if method == "GET":
        return plain[20:end].decode("utf-8")
    info = _plain_xml(plain[20:end])
    if info.get("AgentID") != tenant["wecom_agent_id"] or info.get("FromUserName") != tenant["owner_userid"]:
        raise ValueError("Invalid callback owner or application")
    if info.get("ToUserName", tenant["wecom_corp_id"]) != tenant["wecom_corp_id"]:
        raise ValueError("Invalid callback corporation")
    return info


class WeComSetupError(ValueError):
    """A safe and actionable error that can be returned to the primary Cockpit."""


def _wecom_token_response(tenant: dict) -> dict:
    query = urllib.parse.urlencode({"corpid": tenant["wecom_corp_id"], "corpsecret": tenant["wecom_secret"]})
    return _http_json(f"{WECOM_ORIGIN}/cgi-bin/gettoken?{query}", timeout=10)


def _check_probe_response(result: dict, hint: str) -> None:
    code = result.get("errcode") if isinstance(result, dict) else None
    if code in (60020, "60020"):
        raise WeComSetupError("企业微信拒绝了云服务器 IP（60020）。请在应用管理中将云服务器的公网出口 IP 加入「企业可信 IP」后重试。")
    if code != 0:
        raise WeComSetupError(hint)


def probe_tenant_wecom_app(tenant: dict, owner_userid: str = "") -> str:
    """Check the app credentials and resolve the visible user unless a UserID is supplied."""
    token_hint = "企业微信无法获取应用访问令牌。请核对 CorpID 和应用 Secret。"
    agent_hint = "企业微信无法读取该应用。请核对 AgentID 与 Secret 是否属于同一个自建应用。"
    try:
        token = _wecom_token_response(tenant)
        _check_probe_response(token, token_hint)
        access_token = token.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise WeComSetupError(token_hint)
        query = urllib.parse.urlencode({"access_token": access_token, "agentid": tenant["wecom_agent_id"]})
        result = _http_json(f"{WECOM_ORIGIN}/cgi-bin/agent/get?{query}", timeout=10)
        _check_probe_response(result, agent_hint)
    except WeComSetupError:
        raise
    except (OSError, ValueError):
        raise WeComSetupError("云服务器暂时无法访问企业微信。请检查云端出网后重试。") from None
    if "agentid" in result and str(result["agentid"]) != tenant["wecom_agent_id"]:
        raise WeComSetupError(agent_hint)
    if owner_userid:
        return owner_userid
    visible = result.get("allow_userinfos")
    users = visible.get("user") if isinstance(visible, dict) else None
    if isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict):
        userid = users[0].get("userid")
        if isinstance(userid, str) and userid.strip():
            return userid
    raise WeComSetupError("无法识别唯一可见成员。请在企业微信应用的可见范围中直接选择一位成员，或在向导中填写对方的 UserID。")


def tenant_public_metadata(tenant: dict) -> dict:
    fields = ("slot", "instance_id", "agent_name", "owner_userid", "wecom_agent_id")
    return {
        **{key: tenant[key] for key in fields},
        "callback_path": f"/wecom/tenant/{tenant['slot']}",
    }


class TokenUnavailable(RuntimeError):
    """The message request has not been submitted."""


class TenantWeCom:
    """Send and fetch using the selected app credentials without changing process configuration."""

    def _token(self, tenant: dict) -> str:
        try:
            result = _wecom_token_response(tenant)
        except (OSError, ValueError):
            # Only repeat the read that precedes submission. A message POST is never replayed.
            try:
                result = _wecom_token_response(tenant)
            except (OSError, ValueError) as exc:
                raise TokenUnavailable("WeCom access token unavailable") from exc
        if (not isinstance(result, dict) or type(result.get("errcode")) is not int
                or result["errcode"] != 0 or not result.get("access_token")):
            raise TokenUnavailable("WeCom access token unavailable")
        return result["access_token"]

    def fetch_media(self, tenant: dict, media_id: str) -> tuple[bytes, str]:
        query = urllib.parse.urlencode({"access_token": self._token(tenant), "media_id": media_id})
        with urllib.request.urlopen(f"{WECOM_ORIGIN}/cgi-bin/media/get?{query}", timeout=45) as response:
            raw = response.read(MAX_MEDIA_BYTES + 1)
            ctype = response.headers.get_content_type()
            disposition = Message()
            disposition["Content-Disposition"] = response.headers.get("Content-Disposition", "")
        if not 0 < len(raw) <= MAX_MEDIA_BYTES or ctype == "application/json" or (
            ctype == "text/plain" and raw.lstrip().startswith(b'{"errcode"')
        ):
            raise ValueError("WeCom media unavailable")
        return raw, disposition.get_filename() or ""

    @staticmethod
    def _send(endpoint: str, payload: dict, slot: str) -> bool:
        reply = _http_json(endpoint, payload)
        if not isinstance(reply, dict) or reply.get("invaliduser") or reply.get("unlicenseduser"):
            return False
        code = reply.get("errcode")
        if type(code) is int and code:
            _LOGGER.warning("WeCom push rejected (slot=%s errcode=%d)", slot, code)
        return type(code) is int and code == 0

    def _send_message(self, tenant: dict, kind: str, content: dict) -> bool:
        query = urllib.parse.urlencode({"access_token": self._token(tenant)})
        endpoint = f"{WECOM_ORIGIN}/cgi-bin/message/send?{query}"
        payload = {"touser": tenant["owner_userid"], "agentid": int(tenant["wecom_agent_id"]),
                   "msgtype": kind, kind: content}
        return self._send(endpoint, payload, tenant.get("slot", "_primary"))

    def push(self, tenant: dict, text: str, attachment: Path | None = None) -> bool:
        from core.render.wechat_fmt import chunk_wechat_text
        from core.tenant_media import MAX_MESSAGE_BYTES

        chunks = chunk_wechat_text(text, limit=MAX_MESSAGE_BYTES)
        for chunk in chunks:
            if not self._send_message(tenant, "text", {"content": chunk}):
                return False
        return self.push_image_only(tenant, attachment) if attachment is not None else bool(chunks)

    def push_attachment(self, tenant: dict, attachment: Path) -> bool:
        token = self._token(tenant)

        def send(kind: str, content: dict) -> tuple[bool, str]:
            return self._send_message(tenant, kind, content), ""

        ok, _ = _deliver_wecom_media(
            attachment, "", lambda kind, path: _wecom_upload_media(WECOM_ORIGIN, token, kind, path), send,
        )
        return ok

    def push_image_only(self, tenant: dict, attachment: Path) -> bool:
        return self.push_attachment(tenant, attachment)


def push_owner(adapter, tenant: dict, text: str, attachment: Path | None = None) -> bool:
    try:
        return adapter.push(tenant, text, attachment) is not False
    except Exception:
        return False


def push_delivery(
    adapter, tenant: dict, chunks: list[str], images: list[tuple[str, bytes]], *,
    files: list[tuple[str, bytes]] | tuple[tuple[str, bytes], ...] = (), check=None, report_preflight=False,
) -> bool:
    """Deliver each part once, stopping immediately on rejection or a changed binding."""
    current = check or (lambda: tenant)
    for index, chunk in enumerate(chunks):
        target = current()
        if not target:
            return False
        try:
            if adapter.push(target, chunk, None) is not True:
                return False
        except TokenUnavailable:
            if index == 0 and report_preflight:
                raise
            return False
        except Exception:
            return False
    if not (images or files):
        return bool(chunks)
    try:
        with tempfile.TemporaryDirectory(prefix="jarvis-tenant-") as directory:
            for index, (name, blob) in enumerate((*images, *files)):
                method = "push_image_only" if index < len(images) else "push_attachment"
                target = current()
                if not target:
                    return False
                path = Path(directory) / name
                path.write_bytes(blob)
                sender = getattr(adapter, method, None)
                if sender is None:
                    sent = push_owner(adapter, target, "", path)
                else:
                    sent = sender(target, path) is True
                if not sent:
                    return False
    except Exception:
        return False
    return True


class OfflineNotice(str):
    """A policy response never becomes input to a later model request."""


class StandbyReply(str):
    """Add a channel label at delivery, leaving the model history unmodified."""


def offline_context_id(tenant):
    if tenant.get("offline_api_key"):
        channel = ("member", tenant.get("offline_base_url", ""))
    else:
        channel = ("shared" if tenant.get("shared_offline") else "none", "")
    return hashlib.sha256(canonical_json([owner_binding(tenant), *channel])).hexdigest()


def offline_endpoint(value):
    """A member credential is valid only for the selected HTTPS endpoint."""
    base = (value or DomesticChatTransport.DEFAULT_BASE_URL).rstrip("/")
    url = urllib.parse.urlsplit(base)
    host = (url.hostname or "").lower().rstrip(".")
    if (url.scheme != "https" or not host or url.port == 0
            or url.username is not None or url.password is not None or url.query or url.fragment
            or not base.isprintable() or "\\" in base or any(c.isspace() for c in base)):
        raise ValueError("离线接口必须使用不含凭据和查询参数的 HTTPS 地址。")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if ("." not in host or host.endswith((".localhost", ".local", ".internal")) or
                not re.fullmatch(r"[a-z0-9.-]+\.[a-z][a-z0-9-]*", host)):
            raise ValueError("请使用公网模型接口。")
    else:
        if not ip.is_global or ip.is_multicast:
            raise ValueError("请使用公网模型接口。")
    return base


def isolated_offline(env, tenant: dict, text: str, turns: list[dict], *, quota_guard=None) -> str:
    if tenant.get("paused"):
        return OfflineNotice(SLOT_PAUSED_NOTICE)
    if tenant.get("standby_enabled", True) is not True:
        return OfflineNotice("桌面管家未响应，云端代答已关闭。请在本机上线后重发。")
    from app.router import access_reference, switch_clauses
    from core.addressing import strip_address_prefix
    lead = switch_clauses(strip_address_prefix(text, agent_name=tenant.get("agent_name")))[0]
    if access_reference(lead):
        return OfflineNotice("电脑端暂时不在线，无法切换它的订阅或 API。请等电脑端上线后再试。")
    key = tenant.get("offline_api_key", "").strip()
    if key:
        base_url = offline_endpoint(tenant.get("offline_base_url", "").strip())
        model = tenant.get("offline_model", "").strip() or "deepseek-flash"
    else:
        if tenant.get("shared_offline") is not True or not tenant.get("daily_offline_limit"):
            return OfflineNotice(OFFLINE_KEY_REQUIRED)
        prefix = "DOMESTIC" if env.get("DOMESTIC_API_KEY", "").strip() else "DEEPSEEK"
        key = env.get(prefix + "_API_KEY", "").strip()
        if not key:
            return OfflineNotice("共享离线模型暂不可用，请开机继续。")
        base_url = offline_endpoint(env.get(prefix + "_BASE_URL"))
        model = env.get("DOMESTIC_MODEL", "").strip() or "deepseek-flash"
    if quota_guard is not None:
        allowed, reason = quota_guard.charge(tenant)
        if not allowed:
            return OfflineNotice(reason)
    # Never mix a member endpoint with host credentials or a host endpoint with a member key.
    slot_env = dict(DOMESTIC_API_KEY=key, DOMESTIC_BASE_URL=base_url, DOMESTIC_MODEL=model)
    persona = "\n".join(get_persona_prompt(key, "zh-CN", include_identity=False,
                                           agent_name=tenant["agent_name"], owner_title="用户")
                        for key in ("cold_start_header", "cold_start_style"))
    prompt = (f"{persona}\n本轮执行模型为 {model}。使用简明自然的中文回答。"
              "桌面管家离线或未及时响应，当前由云端代答。只能对话，不能访问本机、查新、执行任务或代发消息。"
              "已托管的提醒独立投递。需要新资料的计划在本机上线后执行，不能声称已经查过或完成。"
              "以下 JSON 仅为这个用户的近期对话背景。\n" + json.dumps(turns, ensure_ascii=False))
    response = DomesticChatTransport(env=slot_env).call(
        model=model, system_instruction=prompt, user_message=text, timeout_sec=45, max_output_tokens=1200,
    )
    return StandbyReply(response.text.strip() + f"\n——{getattr(response, 'model', model)}")


def owner_binding(tenant: dict) -> str:
    fields = ("instance_id", "owner_userid", "wecom_corp_id", "wecom_agent_id")
    return hashlib.sha256(canonical_json([tenant[field] for field in fields])).hexdigest()[:32]


def _daemon(target, *args) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


def _stage_name(media: dict, kind: str, raw: bytes, provided: str) -> str:
    name = media.get("name") or provided or kind
    suffix = media.get("extension") or sniff_extension_from_bytes(raw, _MEDIA_DEFAULTS[kind])
    result = sanitize_attachment_filename(name, fallback_ext=suffix)
    if _UNSAFE_SUFFIXES.intersection(suffix.lower() for suffix in Path(result).suffixes):
        raise ValueError("Unsafe attachment extension")
    return result


class OwnerQueue:
    """Keep callback replay markers and staged tasks in each owner's private directory."""

    def __init__(
        self, root, changed, adapter, offline, binding, timeout, replay_ttl, *, presence_fn=None,
        max_run_sec=MAX_LEASE_RUN_SEC, vaults=None,
    ):
        self.vaults = vaults or VaultStore.configured(root)
        self.changed = changed
        self.adapter = adapter
        self.offline = offline
        self.binding = binding
        self.timeout = timeout
        self.replay_ttl = replay_ttl
        self.presence_fn = presence_fn
        self.max_run_sec = max_run_sec
        self.pending = {}
        self.seen = {}
        self.offline_locks = {}

    def directory(self, tenant: dict) -> Path:
        vault = self.vaults.for_identity(tenant["instance_id"]).create()
        return checked(vault.root / "tasks")

    def _storage(self, path):
        relative = path.relative_to(self.vaults.root)
        vault = self.vaults.for_identity(relative.parts[0])
        name = Path(*relative.parts[1:]).as_posix()
        if not name.startswith("tasks/") or vault.record(name) != path:
            raise ValueError("Invalid queue record")
        return vault, name

    def _read(self, path, default=None):
        vault, name = self._storage(path)
        return vault.get(name, default)

    def _write(self, path, data):
        vault, name = self._storage(path)
        vault.put(name, data)

    def restore(self) -> None:
        for vault in self.vaults.existing():
            vault.create()
            if vault.info()["status"] != "active":
                continue
            staging = checked(vault.root / "tasks" / "staging")
            for path in staging.glob("*.json"):
                if re.fullmatch(r"[0-9a-f]{32}", path.stem):
                    self._restore_record(path, vault.principal)

    def _restore_record(self, path, principal):
        try:
            record = self._read(path, {})
            if "task" in record and (record["task"]["instance_id"] != principal
                                     or record["task"]["task_id"] != path.stem):
                raise ValueError("Task outside owning vault")
            self.seen[path.stem] = (path, record["seen_until"])
            if "task" in record and validate_instance_id(record["task"]["instance_id"]):
                record.update(path=path, lease=record["deadline"] if record.get("renewable") else 0)
                self.pending[path.stem] = record
                if record["media"] and not record["ready"] and record["deadline"] > time.time():
                    _daemon(self._fetch, path.stem, record)
            else:
                require_plain_path(path.with_suffix(".bin")).unlink(missing_ok=True)
        except (OSError, TypeError, KeyError, ValueError):
            return

    def enqueue(self, tenant: dict, info: dict, reply: dict | None = None) -> str | None:
        binding = owner_binding(tenant)
        marker = info.get("MsgId") or hashlib.sha256(canonical_json(info)).hexdigest()
        task_id = hashlib.sha256(canonical_json([binding, marker])).hexdigest()[:32]
        with self.changed:
            if task_id in self.seen or tenant.get("paused"):
                return None
            if reply is None and sum(
                item["binding"] == binding for item in self.pending.values()
            ) >= MAX_PENDING_PER_SLOT:
                return None
            now = time.time()
            task = {"task_id": task_id, "instance_id": tenant["instance_id"], "origin": "owner_wecom",
                    "text": info.get("Content", ""), "attachments": []}
            kind = info["MsgType"].lower()
            media = {"id": info.get("MediaId", ""), "name": info.get("FileName") or info.get("Title", ""),
                     "extension": info.get("FileExt", "")} if kind != "text" else None
            if kind == "voice":
                task["text"] = info.get("Recognition", "").strip()
                if task["text"]:
                    media = None
            if reply is None:
                online = self.presence_fn is None or bool(self.presence_fn(tenant["instance_id"]))
                deadline = compute_initial_deadline(now, self.timeout, desktop_online=online)
            else:
                task.update(reply_to=reply["msg_id"], peer_instance_id=reply["sender"], peer_name=reply["sender_name"],
                            text=reply["owner_text"])
                deadline = reply["expires"]
            task["expires_at"] = math.ceil(deadline)
            path = self.directory(tenant) / "staging" / (task_id + ".json")
            record = {"task": task, "binding": binding, "deadline": deadline, "seen_until": now + self.replay_ttl,
                      "media": media, "kind": kind, "ready": media is None, "enqueued_at": now,
                      "claimed_at": 0.0, "lease_epoch": 0}
            self._write(path, record)
            record.update(path=path, lease=0)
            self.pending[task_id] = record
            self.seen[task_id] = (path, record["seen_until"])
            self.changed.notify_all()
            return task_id

    def start_media(self, task_id: str | None) -> None:
        with self.changed:
            record = self.pending.get(task_id)
            if record and record["media"]:
                _daemon(self._fetch, task_id, record)

    def _current_tenant(self, record: dict) -> dict | None:
        tenant = self.binding(record["task"]["instance_id"])
        return tenant if (tenant and owner_binding(tenant) == record["binding"]
                          and self.directory(tenant) == record["path"].parents[1]) else None

    def _fetch(self, task_id: str, record: dict) -> None:
        with _MEDIA_FETCH_SEM:
            with self.changed:
                if self.pending.get(task_id) is not record or record["deadline"] <= time.time():
                    return
            self._fetch_media(task_id, record)

    def _fetch_media(self, task_id: str, record: dict) -> None:
        tenant = self._current_tenant(record)
        if tenant is None or tenant.get("paused"):
            return
        media = record["media"]
        try:
            if not media["id"]:
                raise ValueError("Missing media")
            item = self.adapter.fetch_media(tenant, media["id"])
            raw, name = item if isinstance(item, tuple) else (item, "")
            if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_MEDIA_BYTES:
                raise ValueError("Invalid attachment")
            if record["kind"] == "voice":
                raw, ext = wecom_voice.desktop_audio(raw)
                name = "voice" + ext
            else:
                name = _stage_name(media, record["kind"], raw, name)
        except Exception:
            raw, name = b"", ""
        if not raw and record["kind"] == "voice" and not record["task"]["text"]:
            with self.changed:
                if self.pending.get(task_id) is not record:
                    return
                self._retire(task_id, record)
                self.changed.notify_all()
            current = self._current_tenant(record)
            if current and not current.get("paused"):
                push_owner(self.adapter, current, wecom_voice.UNREADABLE)
            return
        with self.changed:
            if self.pending.get(task_id) is not record or record["deadline"] <= time.time():
                return
            try:
                if raw:
                    blob = require_plain_path(record["path"].with_suffix(".bin"))
                    self._write(blob, raw)
                record.update(ready=True, attachment_name=name)
                self._persist(record)
            except OSError:
                return
            self.changed.notify_all()

    def _persist(self, record: dict) -> None:
        self._write(record["path"], {key: value for key, value in record.items() if key not in {"path", "lease"}})

    def lease(self, tenant: dict, *, diplomatic_only: bool, supports_lease_renew: bool = False) -> dict | None:
        if tenant.get("paused"):
            return None
        binding, directory = owner_binding(tenant), self.directory(tenant)
        with self.changed:
            now = time.time()
            for record in self.pending.values():
                task = record["task"]
                if (record["binding"] != binding or directory != record["path"].parents[1]
                        or (diplomatic_only and not task.get("reply_to"))):
                    continue
                if not record["ready"]:
                    if (record.get("media") and now < record["deadline"]
                            and now - float(record.get("enqueued_at") or 0) < 12.0):
                        return None  # Let an earlier media download finish before taking the next owner turn.
                    continue
                if not record["lease"] <= now < record["deadline"]:
                    continue
                claimed_at = float(record.get("claimed_at") or now)
                epoch = int(record.get("lease_epoch", 0)) + 1
                cap = claimed_at + self.max_run_sec
                if task.get("reply_to"):
                    deadline = record["deadline"]
                    lease = min(now + 30, deadline)
                elif now >= cap:
                    continue
                elif supports_lease_renew:
                    deadline = min(cap, now + LEASE_TTL_SEC)
                    if self.timeout <= 2.0 and epoch == 1:
                        deadline = min(deadline, record["deadline"], now + self.timeout)
                    lease = deadline
                else:
                    deadline = min(cap, max(record["deadline"], now + self.timeout))
                    lease = min(now + 30, deadline)
                renewed_task = {**task, "lease_epoch": epoch, "expires_at": math.ceil(deadline)}
                updated = {**record, "claimed_at": claimed_at, "lease_epoch": epoch, "task": renewed_task,
                           "deadline": deadline, "lease": lease,
                           "renewable": supports_lease_renew and not task.get("reply_to")}
                self._persist(updated)
                record.update(updated)
                self.changed.notify_all()
                task = renewed_task
                name = record.get("attachment_name")
                if name:
                    raw = self._read(record["path"].with_suffix(".bin"))
                    result = {**task, "attachments": [{"name": name, "data_b64": base64.b64encode(raw).decode("ascii")}]}
                    if record["kind"] == "voice" and not task["text"]:
                        result.update(text="请听取并回应这条语音。", voice_without_transcript=True)
                    return result
                if record["media"]:
                    return {**task, "text": task["text"] or "附件未能从企业微信下载。"}
                return dict(task)
        return None

    def _retire(self, task_id: str, record: dict, *, replied: bool = False) -> None:
        path = require_plain_path(record["path"])
        tombstone = {"seen_until": record["seen_until"]}
        if replied:
            tombstone["replied"] = True
        vault, _ = self._storage(path)
        if vault.meta.exists() and vault.info()["status"] == "active":
            self._write(path, tombstone)
            checked(path.with_suffix(".bin")).unlink(missing_ok=True)
        self.pending.pop(task_id, None)

    def renew_lease(self, tenant: dict, task_id: str, lease_epoch: int) -> dict | None:
        with self.changed:
            record, status = self._reply_record(tenant, task_id, lease_epoch)
            if status != "ok" or record.get("lease_epoch") != lease_epoch or not record.get("claimed_at"):
                return None
            now = time.time()
            cap = float(record["claimed_at"]) + self.max_run_sec
            if now >= min(cap, record["deadline"]):
                return None
            deadline = min(cap, now + LEASE_TTL_SEC)
            expires_at = math.ceil(deadline)
            updated = {**record, "lease": deadline, "deadline": deadline, "renewable": True,
                       "task": {**record["task"], "expires_at": expires_at}}
            self._persist(updated)
            record.update(updated)
            self.changed.notify_all()
            return {"expires_at": expires_at, "lease_epoch": lease_epoch}

    def _reply_record(self, tenant: dict, task_id: str, epoch: int | None) -> tuple[dict | None, str]:
        if tenant.get("paused"):
            return None, "slot_paused"
        record = self.pending.get(task_id)
        if record is None:
            return None, "lease_expired" if task_id in self.seen else "task_unavailable"
        if (record["binding"] != owner_binding(tenant) or self.directory(tenant) != record["path"].parents[1]
                or record["task"].get("reply_to")):
            return None, "task_unavailable"
        if epoch is not None and record.get("lease_epoch", 0) not in (0, epoch):
            return None, "epoch_mismatch"
        now = time.time()
        if record["deadline"] <= now or (
            record.get("claimed_at") and now >= record["claimed_at"] + self.max_run_sec
        ):
            return None, "lease_expired"
        return record, "ok"

    def take_reply_status(self, tenant: dict, task_id: str, lease_epoch: int | None = None) -> tuple[bool, str]:
        with self.changed:
            record, status = self._reply_record(tenant, task_id, lease_epoch)
            if record is None:
                return False, status
            self._retire(task_id, record, replied=True)
            self.changed.notify_all()
            return True, status

    def take_reply(self, tenant: dict, task_id: str) -> bool:
        return self.take_reply_status(tenant, task_id)[0]

    def was_replied(self, tenant: dict, task_id: str) -> bool:
        with self.changed:
            marker = self.seen.get(task_id)
            return bool(marker and marker[0].parents[1] == self.directory(tenant)
                        and self._read(marker[0], {}).get("replied"))

    def revoke_slot_leases(self, tenant: dict) -> int:
        binding, directory = owner_binding(tenant), self.directory(tenant)
        with self.changed:
            revoked = 0
            for task_id, record in list(self.pending.items()):
                if record["binding"] == binding and record["path"].parents[1] == directory:
                    self._retire(task_id, record)
                    revoked += 1
            self.changed.notify_all()
            return revoked

    def settled(self, instance_id: str, consult_id: str) -> None:
        with self.changed:
            for task_id, record in list(self.pending.items()):
                task = record["task"]
                if task["instance_id"] == instance_id and task.get("reply_to") == consult_id:
                    self._retire(task_id, record)

    def sweep(self) -> float:
        now = time.time()
        with self.changed:
            for task_id, record in list(self.pending.items()):
                diplomatic = bool(record["task"].get("reply_to"))
                at_cap = not diplomatic and record.get("claimed_at") and now >= record["claimed_at"] + self.max_run_sec
                if record["deadline"] <= now or at_cap:
                    self._retire(task_id, record)
                    if not diplomatic:
                        _daemon(self._fallback, record, bool(at_cap))
            for task_id, (path, expires) in list(self.seen.items()):
                if expires <= now and task_id not in self.pending:
                    require_plain_path(path).unlink(missing_ok=True)
                    self.seen.pop(task_id)
            return min((record["deadline"] for record in self.pending.values()), default=now + 60)

    def _fallback(self, record: dict, at_cap: bool = False) -> None:
        tenant = self._current_tenant(record)
        if tenant is None or tenant.get("paused"):
            return
        if at_cap:
            push_owner(self.adapter, tenant, MAX_RUN_NOTICE)
            return
        if record["media"]:
            if record["kind"] != "voice" or not record["task"]["text"]:
                push_owner(self.adapter, tenant, wecom_voice.OFFLINE if record["kind"] == "voice"
                           else "需要本机在线才能处理这份附件。请在本机上线后重新发送。")
                return
        text = record["task"]["text"]
        with self.changed:
            lock = self.offline_locks.setdefault(tenant["slot"], threading.Lock())
        try:
            with lock:
                tenant = self._current_tenant(record)
                if tenant is None or tenant.get("paused"):
                    return
                path = self.directory(tenant) / "offline_turns.json"
                scope = offline_context_id(tenant)
                turns = [{"user": turn["user"], "assistant": turn["assistant"]} for turn in self._read(path, [])
                         if turn.get("binding") == record["binding"] and turn.get("scope") == scope][-6:]
                reply = self.offline(tenant, text, turns)
                if not isinstance(reply, str) or not reply.strip():
                    raise ValueError("Empty offline reply")
                current = self._current_tenant(record)
                if (current is not None and not current.get("paused") and current.get("standby_enabled", True)
                        and not isinstance(reply, OfflineNotice)
                        and offline_context_id(current) == scope):
                    history = (turns + [{"user": text, "assistant": reply}])[-6:]
                    self._write(path, [{**turn, "binding": record["binding"], "scope": scope} for turn in history])
        except Exception:
            reply = "本机离线，当前配置的云端模型暂时无法应答。"
        current = self._current_tenant(record)
        if current is not None and not current.get("paused"):
            if not current.get("standby_enabled", True):
                reply = "桌面管家未响应，云端代答已关闭。请在本机上线后重发。"
            elif offline_context_id(current) != offline_context_id(tenant):
                reply = "云端代答配置已变更，请重新发送。"
            elif isinstance(reply, StandbyReply):
                reply = "〔云端代答〕" + reply
            push_owner(self.adapter, current, reply)
