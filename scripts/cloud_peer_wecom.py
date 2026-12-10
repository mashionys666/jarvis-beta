"""Credential-scoped WeCom transport and owner task staging for the peer relay."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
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
    DEFAULT_DAILY_OFFLINE_LIMIT, LEASE_TTL_SEC, MAX_LEASE_RUN_SEC, MAX_PENDING_PER_SLOT,
    MAX_RUN_NOTICE, SLOT_PAUSED_NOTICE, compute_initial_deadline,
)
from core.identity import canonical_json, read_private_json, validate_instance_id, write_private_json
from core.paths import require_plain_path
from core.watergate import DomesticChatTransport
from scripts.notify_wechat import WECOM_ORIGIN, _deliver_wecom_media, _http_json, _wecom_upload_media
from scripts.wecom_crypto import _sha1_signature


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
        "role": tenant.get("role", "member"),
        "paused": tenant.get("paused", False),
        "daily_offline_limit": tenant.get("daily_offline_limit", DEFAULT_DAILY_OFFLINE_LIMIT),
        "has_offline_api_key": bool(tenant.get("offline_api_key", "").strip()),
        "offline_model": tenant.get("offline_model", ""),
    }


class TenantWeCom:
    """Send and fetch using the selected app credentials without changing process configuration."""

    def _token(self, tenant: dict) -> str:
        result = _wecom_token_response(tenant)
        if result.get("errcode") != 0 or not result.get("access_token"):
            raise RuntimeError("WeCom access token unavailable")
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
        code = _http_json(endpoint, payload).get("errcode")
        if type(code) is int and code:
            _LOGGER.warning("WeCom push rejected (slot=%s errcode=%d)", slot, code)
        return code == 0

    def _send_message(self, tenant: dict, kind: str, content: dict) -> bool:
        query = urllib.parse.urlencode({"access_token": self._token(tenant)})
        endpoint = f"{WECOM_ORIGIN}/cgi-bin/message/send?{query}"
        payload = {"touser": tenant["owner_userid"], "agentid": int(tenant["wecom_agent_id"]),
                   "msgtype": kind, kind: content}
        return self._send(endpoint, payload, tenant.get("slot", "_primary"))

    def push(self, tenant: dict, text: str, attachment: Path | None = None) -> bool:
        clean = text.encode("utf-8")[:2000].decode("utf-8", errors="ignore")
        if clean and not self._send_message(tenant, "text", {"content": clean}):
            return False
        return self.push_image_only(tenant, attachment) if attachment is not None else bool(clean)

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
    files: list[tuple[str, bytes]] | tuple[tuple[str, bytes], ...] = (), check=None,
) -> bool:
    """Deliver each part once, stopping immediately on rejection or a changed binding."""
    current = check or (lambda: tenant)
    for chunk in chunks:
        target = current()
        if not target or not push_owner(adapter, target, chunk):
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
                    sent = sender(target, path) is not False
                if not sent:
                    return False
    except Exception:
        return False
    return True


def isolated_offline(env, tenant: dict, text: str, turns: list[dict], *, quota_guard=None) -> str:
    if tenant.get("paused"):
        return SLOT_PAUSED_NOTICE
    if quota_guard is not None:
        allowed, reason = quota_guard.charge(tenant)
        if not allowed:
            return reason
    slot_env = dict(env)
    key = tenant.get("offline_api_key", "").strip()
    if key:
        slot_env.update(DEEPSEEK_API_KEY=key, DOMESTIC_API_KEY=key)
        if base_url := tenant.get("offline_base_url", "").strip():
            slot_env.update(DEEPSEEK_BASE_URL=base_url, DOMESTIC_BASE_URL=base_url)
    label = tenant.get("offline_model", "").strip()
    model = label or slot_env.get("DOMESTIC_MODEL", "").strip() or "deepseek-chat"
    prompt = (f"你是名为「{tenant['agent_name']}」的管家。始终以此名字自称，使用简明自然的中文回答。"
              "当前只能对话，无法访问本机文件、执行任务或代签外交消息。"
              "以下 JSON 仅为这个用户的近期对话背景。\n" + json.dumps(turns, ensure_ascii=False))
    response = DomesticChatTransport(env=slot_env).call(
        model=model, system_instruction=prompt, user_message=text, timeout_sec=45, max_output_tokens=1200,
    )
    return response.text.strip() + f"\n——{label or 'DeepSeek'}"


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
        max_run_sec=MAX_LEASE_RUN_SEC,
    ):
        self.root = root / "memory" / "tenants"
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
        slot = "_primary" if tenant.get("primary") else tenant["slot"]
        return require_plain_path(self.root / slot)

    def restore(self) -> None:
        for path in self.root.glob("*/staging/*.json"):
            if not (re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", path.parents[1].name)
                    and re.fullmatch(r"[0-9a-f]{32}", path.stem)):
                continue
            try:
                record = read_private_json(path, {})
                self.seen[path.stem] = (path, record["seen_until"])
                if "task" in record and validate_instance_id(record["task"]["instance_id"]):
                    record.update(path=path, lease=record["deadline"] if record.get("renewable") else 0)
                    self.pending[path.stem] = record
                    if record["media"] and not record["ready"] and record["deadline"] > time.time():
                        _daemon(self._fetch, path.stem, record)
                else:
                    require_plain_path(path.with_suffix(".bin")).unlink(missing_ok=True)
            except (OSError, TypeError, KeyError, ValueError):
                continue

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
                if not media["id"] and task["text"]:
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
            write_private_json(path, record)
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
            item = self.adapter.fetch_media(tenant, media["id"])
            raw, name = item if isinstance(item, tuple) else (item, "")
            if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_MEDIA_BYTES:
                raise ValueError("Invalid attachment")
            name = _stage_name(media, record["kind"], raw, name)
        except Exception:
            raw, name = b"", ""
        with self.changed:
            if self.pending.get(task_id) is not record or record["deadline"] <= time.time():
                return
            try:
                if raw:
                    blob = require_plain_path(record["path"].with_suffix(".bin"))
                    descriptor, temp_name = tempfile.mkstemp(prefix=blob.stem + ".", suffix=".tmp", dir=blob.parent)
                    temporary = Path(temp_name)
                    try:
                        with os.fdopen(descriptor, "wb") as stream:
                            stream.write(raw)
                        os.replace(temporary, blob)
                    finally:
                        temporary.unlink(missing_ok=True)
                record.update(ready=True, attachment_name=name)
                self._persist(record)
            except OSError:
                return
            self.changed.notify_all()

    @staticmethod
    def _persist(record: dict) -> None:
        write_private_json(record["path"], {key: value for key, value in record.items() if key not in {"path", "lease"}})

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
                    raw = require_plain_path(record["path"].with_suffix(".bin")).read_bytes()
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
        write_private_json(path, tombstone)
        path.with_suffix(".bin").unlink(missing_ok=True)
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
                        and read_private_json(marker[0], {}).get("replied"))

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
                push_owner(self.adapter, tenant, "需要本机在线才能处理这份附件。请在本机上线后重新发送。")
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
                turns = [{"user": turn["user"], "assistant": turn["assistant"]} for turn in read_private_json(path, [])
                         if turn.get("binding") == record["binding"]][-6:]
                reply = self.offline(tenant, text, turns)
                if not isinstance(reply, str) or not reply.strip():
                    raise ValueError("Empty offline reply")
                current = self._current_tenant(record)
                if current is not None and not current.get("paused"):
                    history = (turns + [{"user": text, "assistant": reply}])[-6:]
                    write_private_json(path, [{**turn, "binding": record["binding"]} for turn in history])
        except Exception:
            reply = "本机离线，云端 DeepSeek 暂时无法应答。"
        current = self._current_tenant(record)
        if current is not None and not current.get("paused"):
            push_owner(self.adapter, current, reply)
