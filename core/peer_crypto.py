"""Sealed credential envelopes for the relay's dedicated X25519 key."""

from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.identity import canonical_json, private_json_lock, read_private_json, write_private_json
from core.paths import require_plain_path

_CONTEXT = b"JarvisRelayBox:v1:X25519-HKDF-SHA256-AES-256-GCM"


def normalize_relay_box_public_key(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Fa-f]{64}", value):
        raise ValueError("中继未提供有效的加密公钥。请检查中继版本。")
    return value.lower()


def load_relay_box_key(data_dir: Path) -> tuple[str, str]:
    """Return the persisted private and public key in hex, creating them once."""
    path = require_plain_path(data_dir / "memory" / "relay_box_key.json")
    with private_json_lock(path):
        record = read_private_json(path, None)
        if record is None and not path.exists():
            private = X25519PrivateKey.generate()
            private_hex = private.private_bytes_raw().hex()
            public_hex = private.public_key().public_bytes_raw().hex()
            write_private_json(path, {"private_key_hex": private_hex, "public_key_hex": public_hex})
            return private_hex, public_hex
        if os.name != "nt":
            path.chmod(0o600)
        private_hex = record.get("private_key_hex") if isinstance(record, dict) else None
        if not isinstance(private_hex, str) or not re.fullmatch(r"[0-9a-f]{64}", private_hex):
            raise ValueError("Invalid relay encryption key file")
        private = X25519PrivateKey.from_private_bytes(bytes.fromhex(private_hex))
        public_hex = private.public_key().public_bytes_raw().hex()
        if record.get("public_key_hex") != public_hex:
            raise ValueError("Invalid relay encryption keypair")
        return private_hex, public_hex


def _cipher(private: X25519PrivateKey, public: X25519PublicKey, ephemeral: bytes, relay: bytes) -> AESGCM:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_CONTEXT + ephemeral + relay).derive(
        private.exchange(public)
    )
    return AESGCM(key)


def tenant_credentials_aad(primary: str, instance_id: str, pubkey_hex: str) -> bytes:
    return canonical_json({"primary": primary, "instance_id": instance_id, "pubkey_hex": pubkey_hex})


def seal_for_relay(relay_x25519_pub_hex: str, payload: dict, *, aad: bytes) -> dict:
    relay = bytes.fromhex(normalize_relay_box_public_key(relay_x25519_pub_hex))
    private = X25519PrivateKey.generate()
    ephemeral = private.public_key().public_bytes_raw()
    nonce = os.urandom(12)
    cipher = _cipher(private, X25519PublicKey.from_public_bytes(relay), ephemeral, relay)
    ciphertext = cipher.encrypt(nonce, canonical_json(payload), aad)
    return {"ephemeral_pubkey_hex": ephemeral.hex(), "nonce_hex": nonce.hex(),
            "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii")}


def open_from_primary(relay_x25519_priv_hex: str, sealed: dict, *, aad: bytes) -> dict:
    try:
        if not isinstance(sealed, dict) or sealed.keys() != {"ephemeral_pubkey_hex", "nonce_hex", "ciphertext_b64"}:
            raise ValueError("Invalid envelope fields")
        ephemeral = bytes.fromhex(sealed["ephemeral_pubkey_hex"])
        nonce = bytes.fromhex(sealed["nonce_hex"])
        if len(nonce) != 12:
            raise ValueError("Invalid AES-GCM nonce")
        private = X25519PrivateKey.from_private_bytes(bytes.fromhex(relay_x25519_priv_hex))
        relay = private.public_key().public_bytes_raw()
        cipher = _cipher(private, X25519PublicKey.from_public_bytes(ephemeral), ephemeral, relay)
        payload = json.loads(cipher.decrypt(nonce, base64.b64decode(sealed["ciphertext_b64"], validate=True), aad))
        if not isinstance(payload, dict):
            raise ValueError("Invalid credential payload")
        return payload
    except (InvalidTag, TypeError, ValueError, RecursionError):
        raise ValueError("加密凭据校验失败，请重新准备绑定后再同步。") from None
