"""Sealed credential envelopes for the relay's dedicated X25519 key."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.identity import (
    _identity_path, _record_and_key, canonical_json, private_json_lock, read_private_json, write_private_json,
)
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


def _cipher(private: X25519PrivateKey, public: X25519PublicKey, ephemeral: bytes, relay: bytes, *, context: bytes = _CONTEXT) -> AESGCM:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=context + ephemeral + relay).derive(
        private.exchange(public)
    )
    return AESGCM(key)


def tenant_credentials_aad(primary: str, instance_id: str, pubkey_hex: str) -> bytes:
    return canonical_json({"primary": primary, "instance_id": instance_id, "pubkey_hex": pubkey_hex})


def tenant_self_offline_aad(instance_id: str, pubkey_hex: str) -> bytes:
    return canonical_json({"purpose": "tenant_self_offline_v1", "instance_id": instance_id, "pubkey_hex": pubkey_hex})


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


_PEER_CONTEXT = b"JarvisPeerBox:v1:X25519-HKDF-SHA256-AES-256-GCM"
_FIELD = 2**255 - 19
_EDWARDS_D = -121665 * pow(121666, -1, _FIELD) % _FIELD
_BOX_FIELDS = {"ephemeral_pubkey_hex", "nonce_hex", "ciphertext_b64"}


def ed25519_private_seed_to_x25519(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("Invalid Ed25519 seed length")
    scalar = bytearray(hashlib.sha512(seed).digest()[:32])
    scalar[0] &= 248
    scalar[31] = (scalar[31] & 127) | 64
    return bytes(scalar)


def ed25519_pubkey_to_x25519(pubkey: bytes) -> bytes:
    if len(pubkey) != 32:
        raise ValueError("Invalid Ed25519 public key length")
    encoded = int.from_bytes(pubkey, "little")
    y = encoded & ((1 << 255) - 1)
    if y >= _FIELD or y == 1:
        raise ValueError("Invalid Ed25519 point")
    yy = y * y % _FIELD
    denominator = (_EDWARDS_D * yy + 1) % _FIELD
    x2 = (yy - 1) * pow(denominator, _FIELD - 2, _FIELD) % _FIELD
    if not denominator or not x2 or pow(x2, (_FIELD - 1) // 2, _FIELD) != 1:
        raise ValueError("Invalid Ed25519 point")
    u = ((1 + y) * pow(1 - y, _FIELD - 2, _FIELD) % _FIELD).to_bytes(32, "little")
    # OpenSSL rejects the null shared secret for low-order Montgomery points.
    X25519PrivateKey.from_private_bytes(bytes(32)).exchange(X25519PublicKey.from_public_bytes(u))
    return u


def validate_peer_box(box: Mapping, *, max_encoded_size: int | None = None) -> None:
    if not isinstance(box, Mapping) or box.keys() != _BOX_FIELDS:
        raise ValueError("Invalid peer box fields")
    if not re.fullmatch(r"[0-9a-f]{64}", box["ephemeral_pubkey_hex"]) or not re.fullmatch(r"[0-9a-f]{24}", box["nonce_hex"]):
        raise ValueError("Invalid peer box key or nonce")
    encoded = box["ciphertext_b64"]
    if not isinstance(encoded, str) or len(encoded) < 24 or (max_encoded_size and len(encoded) > max_encoded_size):
        raise ValueError("Invalid peer ciphertext size")
    base64.b64decode(encoded, validate=True)


def seal_for_peer(recipient_ed25519_pub_hex: str, plaintext: bytes, *, aad: bytes) -> dict[str, str]:
    recipient = ed25519_pubkey_to_x25519(bytes.fromhex(recipient_ed25519_pub_hex))
    private = X25519PrivateKey.generate()
    ephemeral = private.public_key().public_bytes_raw()
    nonce = os.urandom(12)
    cipher = _cipher(private, X25519PublicKey.from_public_bytes(recipient), ephemeral, recipient, context=_PEER_CONTEXT)
    return {"ephemeral_pubkey_hex": ephemeral.hex(), "nonce_hex": nonce.hex(),
            "ciphertext_b64": base64.b64encode(cipher.encrypt(nonce, plaintext, aad)).decode("ascii")}


def open_from_peer(recipient_ed25519_seed: bytes, box: Mapping, *, aad: bytes) -> bytes:
    try:
        validate_peer_box(box)
        private = X25519PrivateKey.from_private_bytes(ed25519_private_seed_to_x25519(recipient_ed25519_seed))
        recipient = private.public_key().public_bytes_raw()
        ephemeral = bytes.fromhex(box["ephemeral_pubkey_hex"])
        cipher = _cipher(private, X25519PublicKey.from_public_bytes(ephemeral), ephemeral, recipient, context=_PEER_CONTEXT)
        return cipher.decrypt(bytes.fromhex(box["nonce_hex"]), base64.b64decode(box["ciphertext_b64"], validate=True), aad)
    except (InvalidTag, TypeError, ValueError):
        raise ValueError("Peer box authentication failed") from None


def open_peer_identity_box(box: Mapping, *, aad: bytes, data_dir=None) -> bytes:
    path = _identity_path(data_dir)
    with private_json_lock(path):
        _, private = _record_and_key(path)
        return open_from_peer(private.private_bytes_raw(), box, aad=aad)
