"""Signed peer cards and the one-hop wire format shared by the relay and clients."""

from __future__ import annotations

import base64
import hashlib
import re
import time
import uuid
from pathlib import Path

from core.addressing import persona_aliases
from core.identity import (
    canonical_json, ensure_agent_identity, identity_matches_key, sign_identity_payload, validate_display_text,
    validate_instance_id, verify_identity_payload,
)

from core.peer_crypto import seal_for_peer, validate_peer_box

CONTROL_KINDS = frozenset({"PING", "PONG"})
CONTROL_TTL = 30
ALLOWED_KINDS = CONTROL_KINDS | {"DELIVER", "CONSULT", "CONSULT_REPLY"}

ATTACHMENT_LIMIT = 25 * 1024 * 1024
ENVELOPE_TTL = 72 * 3600
TEXT_LIMIT = 8000
ATTACHMENT_TYPES = {
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".txt": "text/plain", ".md": "text/markdown", ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
_TENANT_SLOT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}")
_CARD_FIELDS = {"instance_id", "pubkey_hex", "agent_name", "owner_alias", "sig"}
_ENVELOPE_FIELDS = {"msg_id", "from_id", "from_name", "to_id", "kind", "reply_to", "hop", "text", "attachment", "ts", "sig"}
_RESERVED_FILE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])", re.I)
_REPLY = re.compile(r"(?:回[他她它]|(?:回复|转告)\s*(?P<target>[^：:\n]{1,32}))\s*[：:]\s*(?P<text>[\s\S]+)")


def valid_tenant_slot(value: str) -> bool:
    return isinstance(value, str) and _TENANT_SLOT.fullmatch(value) is not None


def tenant_slot_for_instance(instance_id: str, tenants: list[dict]) -> str:
    if not validate_instance_id(instance_id):
        raise ValueError("Invalid tenant instance ID")
    for tenant in tenants:
        if isinstance(tenant, dict) and tenant.get("instance_id") == instance_id:
            slot = tenant.get("slot")
            if not valid_tenant_slot(slot):
                raise ValueError("中继返回的家庭管家回调路径无效。")
            return slot
    return "t-" + re.sub(r"[^a-z0-9]", "", instance_id.lower())[2:12]


def _unsigned(signed: dict) -> dict:
    return {key: value for key, value in signed.items() if key != "sig"}


def make_peer_card(*, data_dir=None, owner_alias: str = "") -> dict:
    identity = ensure_agent_identity(data_dir)
    card = {key: identity[key] for key in ("instance_id", "pubkey_hex", "agent_name")}
    card["owner_alias"] = validate_display_text(owner_alias, 24, allow_empty=True)
    return {**card, "sig": sign_identity_payload(card, data_dir=data_dir)}


def verify_peer_card(card: dict) -> bool:
    if not isinstance(card, dict) or card.keys() != _CARD_FIELDS:
        return False
    try:
        if (validate_display_text(card["agent_name"], 24) != card["agent_name"]
                or validate_display_text(card["owner_alias"], 24, allow_empty=True) != card["owner_alias"]):
            return False
    except ValueError:
        return False
    return (identity_matches_key(card["instance_id"], card["pubkey_hex"])
            and verify_identity_payload(_unsigned(card), card["sig"], card["pubkey_hex"]))


def safe_attachment_name(filename: str) -> str:
    if (not isinstance(filename, str) or not 1 <= len(filename) <= 150 or filename != filename.strip(" .")
            or any(not ch.isprintable() or ch in '<>:"/\\|?*' for ch in filename)
            or _RESERVED_FILE.fullmatch(filename.split(".", 1)[0].rstrip())):
        raise ValueError("Invalid attachment filename")
    if Path(filename).suffix.lower() not in ATTACHMENT_TYPES:
        raise ValueError("Unsupported attachment type")
    return filename


def encode_attachment(filename: str, raw: bytes) -> dict:
    filename = safe_attachment_name(filename)
    if not 0 < len(raw) <= ATTACHMENT_LIMIT:
        raise ValueError("Attachment must be between 1 byte and 25 MiB")
    return dict(filename=filename, mime=ATTACHMENT_TYPES[Path(filename).suffix.lower()],
                sha256=hashlib.sha256(raw).hexdigest(), b64_data=base64.b64encode(raw).decode("ascii"))


def _decode_attachment(attachment: dict) -> bytes:
    if not isinstance(attachment, dict) or attachment.keys() != {"filename", "mime", "b64_data", "sha256"}:
        raise ValueError("Invalid attachment")
    filename = safe_attachment_name(attachment["filename"])
    mime, encoded, digest = (attachment[field] for field in ("mime", "b64_data", "sha256"))
    if (mime != ATTACHMENT_TYPES[Path(filename).suffix.lower()] or not isinstance(encoded, str)
            or len(encoded) > 4 * ((ATTACHMENT_LIMIT + 2) // 3)):
        raise ValueError("Invalid attachment metadata")
    raw = base64.b64decode(encoded, validate=True)
    if not 0 < len(raw) <= ATTACHMENT_LIMIT or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Attachment size or digest mismatch")
    return raw


def valid_message_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value))


def validate_envelope(envelope: dict) -> bytes | None:
    control = isinstance(envelope, dict) and envelope.get("kind") in CONTROL_KINDS
    fields = _ENVELOPE_FIELDS | {"box"} if control else _ENVELOPE_FIELDS
    if not isinstance(envelope, dict) or envelope.keys() != fields:
        raise ValueError("Invalid envelope fields")
    kind, hop, reply_to, ts = (envelope[field] for field in ("kind", "hop", "reply_to", "ts"))
    now = time.time()
    if not valid_message_id(envelope["msg_id"]) or not all(validate_instance_id(envelope[k]) for k in ("from_id", "to_id")):
        raise ValueError("Invalid message or instance ID")
    if envelope["from_id"] == envelope["to_id"]:
        raise ValueError("An envelope must have a different recipient")
    if type(ts) is not int or not now - ENVELOPE_TTL <= ts <= now + 120:
        raise ValueError("Expired envelope or invalid timestamp")
    if type(hop) is not int or kind not in ALLOWED_KINDS:
        raise ValueError("Invalid message kind or hop")
    if kind == "CONSULT_REPLY" and (hop != 1 or not valid_message_id(reply_to)):
        raise ValueError("A reply must settle one CONSULT at hop 1")
    if kind != "CONSULT_REPLY" and (hop != 0 or reply_to is not None):
        raise ValueError("An original message must start at hop 0")
    if not isinstance(envelope["text"], str) or len(envelope["text"]) > TEXT_LIMIT:
        raise ValueError("Invalid message text")
    if validate_display_text(envelope["from_name"], 24) != envelope["from_name"]:
        raise ValueError("Invalid sender name")
    attachment = envelope["attachment"]
    if control:
        if abs(now - ts) > 120 or attachment is not None or envelope["text"]:
            raise ValueError("Invalid peer control message")
        validate_peer_box(envelope["box"], max_encoded_size=4096)
        return None
    if attachment is None and not envelope["text"].strip():
        raise ValueError("An envelope needs text or an attachment")
    return _decode_attachment(attachment) if attachment is not None else None


def verify_envelope_signature(envelope: dict, pubkey_hex: str) -> bool:
    return (isinstance(envelope, dict) and identity_matches_key(envelope.get("from_id"), pubkey_hex)
            and verify_identity_payload(_unsigned(envelope), envelope.get("sig"), pubkey_hex))


def make_diplomatic_envelope(to_id: str, kind: str, text: str, *, attachment: dict | None = None,
                            reply_to: str | None = None, msg_id: str | None = None, data_dir=None) -> dict:
    identity = ensure_agent_identity(data_dir)
    envelope = dict(msg_id=msg_id or uuid.uuid4().hex, from_id=identity["instance_id"], from_name=identity["agent_name"],
                    to_id=to_id, kind=kind, reply_to=reply_to, hop=int(kind == "CONSULT_REPLY"),
                    text=text, attachment=attachment, ts=int(time.time()), sig="")
    validate_envelope(envelope)
    envelope["sig"] = sign_identity_payload(_unsigned(envelope), data_dir=data_dir)
    return envelope


def control_aad(envelope: dict) -> bytes:
    return canonical_json({field: envelope[field] for field in ("msg_id", "from_id", "to_id", "kind", "ts")})


def build_control_envelope(peer: dict, kind: str, payload: dict, *, data_dir=None) -> dict:
    if kind not in CONTROL_KINDS:
        raise ValueError("Invalid peer control kind")
    identity = ensure_agent_identity(data_dir)
    envelope = dict(msg_id=uuid.uuid4().hex, from_id=identity["instance_id"], from_name=identity["agent_name"],
                    to_id=peer["instance_id"], kind=kind, reply_to=None, hop=0, text="", attachment=None,
                    ts=int(time.time()), sig="")
    envelope["box"] = seal_for_peer(peer["pubkey_hex"], canonical_json(payload), aad=control_aad(envelope))
    validate_envelope(envelope)
    envelope["sig"] = sign_identity_payload(_unsigned(envelope), data_dir=data_dir)
    return envelope


def diplomatic_badge(envelope: dict) -> str:
    name, short_id = envelope["from_name"], envelope["from_id"][-7:]
    if envelope["kind"] == "CONSULT_REPLY":
        return f"📨【{name} 转达回信】"
    label = "的代问" if envelope["kind"] == "CONSULT" else "转交"
    return f"📨【来自 {name} · {short_id} {label}】"


def parse_diplomatic_reply(header: str) -> tuple[str | None, str] | None:
    match = _REPLY.fullmatch(header.strip())
    if match and (body := match["text"].strip()):
        return ((match["target"] or "").strip() or None, body)
    return None


def matches_diplomatic_target(target: str, *names: str) -> bool:
    target = target.casefold()
    return any(target == alias.casefold() for name in names for alias in persona_aliases(name))
