"""Per-instance Ed25519 identity, request authentication and trusted peers."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager, suppress
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.device_anchor import load_anchored_identity, resolve_identity_anchor_path, save_anchored_identity
from core.paths import get_data_dir, require_plain_path

DEFAULT_AGENT_NAME = "J.A.R.V.I.S."
DEFAULT_OWNER_TITLE = "Sir"
_ID_PATTERN = re.compile(r"JV-([A-Z2-7]{4}-[A-Z2-7]{4}-[A-Z2-7]{4})-([A-F0-9]{2})")
_REPLAY_LOCK = threading.Lock()
_FILE_LOCK = threading.RLock()


class AmbiguousPeerError(ValueError):
    def __init__(self, peers: list[dict]):
        super().__init__("Multiple peers match this name")
        self.peers = peers


def get_identity_data_dir(data_dir: Path | str | None = None) -> Path:
    return require_plain_path(Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False))


def canonical_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def read_private_json(path: Path, default):
    try:
        return json.loads(require_plain_path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_private_json(path: Path, value) -> None:
    path = require_plain_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(canonical_json(value) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        Path(temp_name).unlink(missing_ok=True)


@contextmanager
def private_json_lock(path: Path) -> Iterator[None]:
    """Serialize read-modify-write transactions across the HUD, CLI and Cockpit."""
    lock = require_plain_path(path.with_name(path.name + ".lock"))
    lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _FILE_LOCK, os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as handle:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            yield


def _checksum(body: str) -> str:
    return hashlib.blake2s(body.encode("ascii"), digest_size=2).hexdigest().upper()[:2]


def derive_instance_id(pubkey_bytes: bytes) -> str:
    if len(pubkey_bytes) != 32:
        raise ValueError("Ed25519 public keys are 32 bytes")
    digest = hashlib.sha256(b"JarvisAgentID:v1:" + pubkey_bytes).digest()
    chars = base64.b32encode(digest).decode("ascii")[:12]
    body = "-".join(chars[i:i + 4] for i in range(0, 12, 4))
    return f"JV-{body}-{_checksum(body)}"


def validate_instance_id(instance_id: str) -> bool:
    match = _ID_PATTERN.fullmatch(instance_id) if isinstance(instance_id, str) else None
    return bool(match and secrets.compare_digest(match[2], _checksum(match[1])))


def identity_matches_key(instance_id: str, pubkey_hex: str) -> bool:
    try:
        return instance_id == derive_instance_id(bytes.fromhex(pubkey_hex))
    except (TypeError, ValueError):
        return False


def validate_display_text(value: str, limit: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("Display fields must be strings")
    value = value.strip()
    if not (int(not allow_empty) <= len(value) <= limit) or any(not ch.isprintable() for ch in value):
        raise ValueError(f"Display field must have {0 if allow_empty else 1}–{limit} printable characters")
    return value


def _dpapi(data: bytes, *, unprotect: bool = False) -> bytes:
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    source = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    src, dst = Blob(len(data), source), Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    call = crypt32.CryptUnprotectData if unprotect else crypt32.CryptProtectData
    call.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    call.restype = wintypes.BOOL
    if not call(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        if unprotect:
            ctypes.memset(dst.data, 0, dst.size)
        kernel32.LocalFree(dst.data)


def _public_hex(key: Ed25519PrivateKey) -> str:
    from cryptography.hazmat.primitives import serialization

    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


def _needs_dpapi() -> bool:
    return os.name == "nt" and os.environ.get("JARVIS_TEST_MODE") != "1"


def _seed_fields(key: Ed25519PrivateKey) -> dict:
    from cryptography.hazmat.primitives import serialization

    seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    sealed = _needs_dpapi()
    return {"key_protection": "dpapi" if sealed else "portable",
            "private_seed": base64.b64encode(_dpapi(seed) if sealed else seed).decode("ascii")}


def _load_key(record: dict) -> Ed25519PrivateKey:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    protection = record.get("key_protection")
    if protection not in {"dpapi", "portable"}:
        raise ValueError("Invalid identity key protection")
    seed = base64.b64decode(record["private_seed"], validate=True)
    key = Ed25519PrivateKey.from_private_bytes(_dpapi(seed, unprotect=True) if protection == "dpapi" else seed)
    if _public_hex(key) != record["pubkey_hex"]:
        raise ValueError("Stored identity key does not match the public card")
    return key


def _capability_binding(record: dict) -> dict:
    return {"instance_id": record["instance_id"], "capabilities": record["capabilities"]}


def _identity_path(data_dir) -> Path:
    return get_identity_data_dir(data_dir) / "memory" / ".agent_identity.json"


def _read_identity(path: Path) -> dict | None:
    record = read_private_json(path, None)
    if record is not None and (not isinstance(record, dict) or record.get("version") != 1
                               or not identity_matches_key(record.get("instance_id"), record.get("pubkey_hex"))):
        raise ValueError("Invalid stored identity")
    return record


def _validated_anchor(anchor: Path | None) -> tuple[dict, Ed25519PrivateKey] | None:
    record = load_anchored_identity(anchor)
    if record is None or not identity_matches_key(record.get("instance_id"), record.get("pubkey_hex")):
        return None
    try:
        key = _load_key(record)
        _public_identity(record)
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return record, key


def _record_and_key(path: Path) -> tuple[dict, Ed25519PrivateKey]:
    anchor = resolve_identity_anchor_path(path.parent.parent)
    record = _read_identity(path)
    if record is None:
        if restored := _validated_anchor(anchor):
            record, key = restored
            if record["key_protection"] == "portable" and _needs_dpapi():
                record.update(_seed_fields(key))
            write_private_json(path, record)
            save_anchored_identity(anchor, record)
            return record, key
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        pubkey_hex = _public_hex(key)
        record = dict(version=1, instance_id=derive_instance_id(bytes.fromhex(pubkey_hex)), pubkey_hex=pubkey_hex,
                      agent_name=DEFAULT_AGENT_NAME, owner_title=DEFAULT_OWNER_TITLE, capabilities=[], **_seed_fields(key))
        record["capabilities_sig"] = key.sign(canonical_json(_capability_binding(record))).hex()
        write_private_json(path, record)
        save_anchored_identity(anchor, record)
    else:
        key = _load_key(record)
        if record["key_protection"] == "portable" and _needs_dpapi():
            record.update(_seed_fields(key))
            write_private_json(path, record)
            save_anchored_identity(anchor, record)
        elif anchor is not None:
            with suppress(OSError, ValueError):
                if not anchor.is_file():
                    save_anchored_identity(anchor, record)
    return record, key


def _public_identity(record: dict) -> dict:
    fields = ("instance_id", "pubkey_hex", "agent_name", "owner_title", "capabilities", "capabilities_sig")
    if not verify_identity_payload(_capability_binding(record), record["capabilities_sig"], record["pubkey_hex"]):
        raise ValueError("Invalid capabilities signature")
    return {**{field: record[field] for field in fields}, "short_id": record["instance_id"][-7:]}


def ensure_agent_identity(data_dir=None) -> dict:
    path = _identity_path(data_dir)
    with private_json_lock(path):
        record, _ = _record_and_key(path)
        return _public_identity(record)


def get_agent_profile(data_dir=None) -> dict:
    record = _read_identity(_identity_path(data_dir))
    return {"agent_name": DEFAULT_AGENT_NAME, "owner_title": DEFAULT_OWNER_TITLE} if record is None else _public_identity(record)


@lru_cache(maxsize=64)
def _read_display_fields(path: Path, version: tuple[int, int, int]) -> tuple[str, str, str]:
    # The version is a cache key. Only public display fields survive the read.
    profile = get_agent_profile(path.parent.parent)
    return (validate_display_text(profile["agent_name"], 24),
            validate_display_text(profile["owner_title"], 16), profile.get("instance_id", ""))


def _display_fields(data_dir=None) -> tuple[str, str, str]:
    try:
        path = _identity_path(data_dir)
        stamp = path.stat()
        return _read_display_fields(path, (stamp.st_ino, stamp.st_mtime_ns, stamp.st_size))
    except FileNotFoundError:
        return DEFAULT_AGENT_NAME, DEFAULT_OWNER_TITLE, ""
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        return "Assistant", DEFAULT_OWNER_TITLE, ""


def get_agent_display_name(data_dir=None) -> str:
    return _display_fields(data_dir)[0]


def get_owner_title(data_dir=None) -> str:
    return _display_fields(data_dir)[1]


def update_agent_profile(*, agent_name: str | None = None, owner_title: str | None = None,
                         capabilities: list[str] | None = None, data_dir=None) -> dict:
    updates = {field: validate_display_text(value, limit) for field, value, limit in
               (("agent_name", agent_name, 24), ("owner_title", owner_title, 16)) if value is not None}
    if capabilities is not None and not isinstance(capabilities, list):
        raise ValueError("Capabilities must be a list of strings")
    path = _identity_path(data_dir)
    with private_json_lock(path):
        record, key = _record_and_key(path)
        record.update(updates)
        if capabilities is not None:
            record["capabilities"] = [validate_display_text(value, 96) for value in capabilities]
            record["capabilities_sig"] = key.sign(canonical_json(_capability_binding(record))).hex()
        write_private_json(path, record)
        save_anchored_identity(resolve_identity_anchor_path(path.parent.parent), record)
        return _public_identity(record)


def get_persona_override(data_dir=None) -> str:
    name, title, instance_id = _display_fields(data_dir)
    if not instance_id or (name, title) == (DEFAULT_AGENT_NAME, DEFAULT_OWNER_TITLE):
        return ""
    aliases = " 或 ".join(alias for alias in (DEFAULT_AGENT_NAME, "Jarvis", "贾维斯") if alias.casefold() != name.casefold())
    return (f"【本实例专属身份】你的唯一专属名字是「{name}」（身份证号 {instance_id}），主人称呼为「{title}」；"
            f"在一切回复、自称与落款中必须始终以「{name}」自称，严禁自称 {aliases}。")


def sign_identity_payload(payload, *, data_dir=None) -> str:
    path = _identity_path(data_dir)
    with private_json_lock(path):
        _, key = _record_and_key(path)
        return key.sign(canonical_json(payload)).hex()


def verify_identity_payload(payload, signature: str, pubkey_hex: str) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex)).verify(bytes.fromhex(signature), canonical_json(payload))
        return True
    except (InvalidSignature, ValueError, TypeError, RecursionError):
        return False


def _request_bytes(instance_id: str, method: str, path: str, body: bytes, ts: str, nonce: str) -> bytes:
    return "\n".join((instance_id, method.upper(), path, ts, nonce, hashlib.sha256(body).hexdigest())).encode("utf-8")


def sign_peer_http_request(method: str, path: str, body_bytes: bytes, *, data_dir=None) -> dict[str, str]:
    with private_json_lock(identity_path := _identity_path(data_dir)):
        record, key = _record_and_key(identity_path)
        instance_id, ts, nonce = record["instance_id"], str(int(time.time())), secrets.token_hex(16)
        signature = key.sign(_request_bytes(instance_id, method, path, body_bytes, ts, nonce)).hex()
    return {"X-Jarvis-Id": instance_id, "X-Jarvis-Ts": ts, "X-Jarvis-Nonce": nonce, "X-Jarvis-Sig": signature}


def verify_peer_http_request(headers: Mapping, method: str, path: str, body_bytes: bytes, pubkey_hex: str,
                             nonce_cache: MutableMapping) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    normalized = {key.lower(): value for key, value in headers.items()}
    now = time.time()
    try:
        instance_id, ts, nonce, signature = (normalized[f"x-jarvis-{part}"] for part in ("id", "ts", "nonce", "sig"))
        if (not identity_matches_key(instance_id, pubkey_hex) or not re.fullmatch(r"[0-9]{1,12}", ts)
                or abs(now - int(ts)) > 120 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", nonce)):
            return False
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex))
        key.verify(bytes.fromhex(signature), _request_bytes(instance_id, method, path, body_bytes, ts, nonce))
    except (KeyError, InvalidSignature, TypeError, ValueError):
        return False
    with _REPLAY_LOCK:
        for expired in [key for key, expiry in nonce_cache.items() if expiry <= now]:
            del nonce_cache[expired]
        replay_key = (instance_id, nonce)
        if replay_key in nonce_cache:
            return False
        nonce_cache[replay_key] = now + 300
    return True


def _peers_path(data_dir) -> Path:
    return get_identity_data_dir(data_dir) / "memory" / "peers.json"


def _peers_sync_path(data_dir) -> Path:
    return _peers_path(data_dir).with_name(".peers_sync_state.json")


def is_peers_synced(data_dir=None) -> bool:
    return read_private_json(_peers_sync_path(data_dir), {}).get("initial_sync_done") is True


def mark_peers_synced(data_dir=None) -> None:
    path = _peers_path(data_dir)
    with private_json_lock(path):
        sync_path = _peers_sync_path(data_dir)
        state = read_private_json(sync_path, {"revoked": []})
        if not state.get("initial_sync_done"):
            state["initial_sync_done"] = True
            write_private_json(sync_path, state)


class PeerRevokedError(ValueError):
    """A relay card belongs to a peer that was locally removed."""


def list_peers(data_dir=None) -> list[dict]:
    return list(read_private_json(_peers_path(data_dir), {}).values())


def list_peer_agent_names(data_dir=None) -> list[str]:
    """Expose only paired agents' display names to dictation."""
    names = []
    for peer in list_peers(data_dir):
        name = peer.get("agent_name") if isinstance(peer, dict) else None
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def upsert_peer(instance_id: str, pubkey_hex: str, agent_name: str, owner_alias: str = "", *,
                data_dir=None, preserve_empty_alias: bool = False, clear_revoked: bool = False,
                skip_revoked: bool = False) -> dict:
    if not identity_matches_key(instance_id, pubkey_hex):
        raise ValueError("Peer identity does not match its public key")
    peer = {"instance_id": instance_id, "short_id": instance_id[-7:], "pubkey_hex": bytes.fromhex(pubkey_hex).hex(),
            "agent_name": validate_display_text(agent_name, 24), "owner_alias": validate_display_text(owner_alias, 24, allow_empty=True)}
    path = _peers_path(data_dir)
    with private_json_lock(path):
        peers = read_private_json(path, {})
        sync_path = _peers_sync_path(data_dir)
        state = read_private_json(sync_path, {"revoked": []}) if skip_revoked or clear_revoked else {}
        revoked = state.get("revoked", [])
        if skip_revoked and instance_id in revoked and not clear_revoked:
            raise PeerRevokedError(instance_id)
        prior = peers.get(instance_id)
        if prior and prior["pubkey_hex"] != peer["pubkey_hex"]:
            raise ValueError("Existing peer key differs from the supplied key")
        if preserve_empty_alias and prior and not peer["owner_alias"] and prior.get("owner_alias"):
            peer["owner_alias"] = prior["owner_alias"]
        peers[instance_id] = peer
        write_private_json(path, peers)
        if clear_revoked and instance_id in revoked:
            state["revoked"] = [peer_id for peer_id in revoked if peer_id != instance_id]
            write_private_json(sync_path, state)
    return peer


def remove_peer(instance_id: str, *, data_dir=None) -> bool:
    if not validate_instance_id(instance_id):
        return False
    path = _peers_path(data_dir)
    with private_json_lock(path):
        sync_path = _peers_sync_path(data_dir)
        state = read_private_json(sync_path, {})
        revoked = set(state.get("revoked", []))
        revoked.add(instance_id)
        write_private_json(sync_path, {"initial_sync_done": True, "revoked": sorted(revoked)})
        peers = read_private_json(path, {})
        if peers.pop(instance_id, None) is None:
            return False
        write_private_json(path, peers)
        return True


def peer_name_aliases(peer: dict) -> tuple[str, ...]:
    from core.addressing import persona_aliases

    names = [peer.get(field) for field in ("agent_name", "name", "owner_alias")]
    aliases = [alias for name in names if isinstance(name, str) and name.strip() for alias in persona_aliases(name.strip())]
    return tuple(dict.fromkeys(alias for name in aliases for alias in (name, name.rstrip("."), name.replace(".", "")) if alias))


def resolve_peer_by_name(query: str, *, data_dir=None) -> dict | None:
    value = query.strip().casefold()
    if not value:
        return None
    peers = list_peers(data_dir)
    for field in ("instance_id", "short_id", None):
        if field:
            matches = [peer for peer in peers if peer[field].casefold() == value]
        else:
            dotted_value = value.replace(".", "")
            matches = [peer for peer in peers if any(
                alias.casefold().replace(".", "") == dotted_value for alias in peer_name_aliases(peer)
            )]
        if len(matches) > 1:
            raise AmbiguousPeerError(matches)
        if matches:
            return matches[0]
    return None
