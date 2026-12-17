"""Versioned, authenticated relay transport over a pinned X25519 key."""

from __future__ import annotations

import base64
import json
import os
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.identity import canonical_json, ensure_agent_identity, read_private_json
from core.peer_crypto import normalize_relay_box_public_key, open_from_primary, seal_for_relay
from core.peer_settings import _BOX_PINS, _settings_path

HELLO = "/api/diplomat/transport"
VERSION = 2
UPGRADE = "Encrypted relay v2 required. 请升级客户端和服务器并核对中继公钥。"


def pinned_key(url, data_dir):
    pins = read_private_json(_settings_path(data_dir), {}).get(_BOX_PINS, {})
    key = pins.get(url)
    return normalize_relay_box_public_key(key) if key else None


def trusted_bootstrap(url):
    parts = urlsplit(url)
    return parts.scheme == "https" or parts.hostname in {"127.0.0.1", "::1"}


def _aad(path, principal):
    return canonical_json(["relay-request", VERSION, "POST", path, principal])


def seal_request(public, path, payload, data_dir):
    principal = ensure_agent_identity(data_dir)["instance_id"]
    key = os.urandom(32)
    content = {"data": payload, "reply_key": key.hex()}
    sealed = seal_for_relay(public, content, aad=_aad(path, principal))
    return canonical_json({"v": VERSION, "box": sealed}), key


def open_request(private, path, principal, request):
    if request.keys() != {"v", "box"} or request["v"] != VERSION:
        raise ValueError(UPGRADE)
    content = open_from_primary(private, request["box"], aad=_aad(path, principal))
    if not isinstance(content.get("data"), dict) or not isinstance(content.get("reply_key"), str):
        raise ValueError("Invalid transport payload")
    key = bytes.fromhex(content["reply_key"])
    if len(key) != 32:
        raise ValueError("Invalid reply key")
    return content["data"], key


def seal_reply(key, raw, result):
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, canonical_json(result), raw)
    return {"v": VERSION, "reply": base64.b64encode(nonce + ciphertext).decode("ascii")}


def open_reply(key, raw, response):
    if not isinstance(response, dict) or response.keys() != {"v", "reply"} or response["v"] != VERSION:
        raise ValueError(UPGRADE)
    try:
        blob = base64.b64decode(response["reply"], validate=True)
        return json.loads(AESGCM(key).decrypt(blob[:12], blob[12:], raw))
    except (TypeError, InvalidTag, ValueError, RecursionError):
        raise ValueError("Invalid encrypted response") from None
