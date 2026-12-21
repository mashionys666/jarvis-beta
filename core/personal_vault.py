"""Server-side private storage. Only trusted bindings may select the principal."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.identity import canonical_json, private_json_lock, read_private_json, validate_instance_id, write_private_json
from core.paths import ROOT_DIR, require_plain_path

_RECORD = re.compile(r"(?:mirror\.json|turns\.json|tasks/(?:member_alarms\.json|daily_brief\.json|offline_turns\.json|(?:inbox|outbox)/[0-9a-f]{64}\.json|staging/[0-9a-f]{32}\.(?:json|bin)))")
_MAGIC = b"JVLT\x01"
RETENTION_DAYS = 30


def checked(path: Path) -> Path:
    """Reject link aliases, alternate streams and noncanonical existing names, including on Windows."""
    path = Path(path)
    if not path.is_absolute() or path.anchor.startswith("\\\\") or any(
        "~" in part or ":" in part or part.endswith((" ", ".")) for part in path.parts[1:]
    ):
        raise ValueError("Noncanonical storage path")
    plain = require_plain_path(path)
    if os.name == "nt" and path.parts[1:] != plain.parts[1:]:
        raise ValueError("Storage path case mismatch")
    if plain.exists():
        info = plain.stat()
        if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError("Unsafe storage entry")
    return plain


def external_root(path):
    path = checked(Path(path))
    if path == path.parent or path.is_relative_to(ROOT_DIR) or ROOT_DIR.is_relative_to(path):
        raise ValueError("Private storage must be outside the code directory")
    return path


def _private_dir(path):
    checked(path).mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        checked(path).chmod(0o700)


def _write(path, data):
    _private_dir(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, checked(path))
    finally:
        Path(name).unlink(missing_ok=True)


class VaultStore:
    def __init__(self, root, *, encrypted=False, keys=None, retention_days=RETENTION_DAYS):
        self.root = external_root(root)
        self.keys = external_root(keys or self.root.with_name(self.root.name + "-keys"))
        if self.keys.is_relative_to(self.root) or self.root.is_relative_to(self.keys):
            raise ValueError("Keys must be separate from vaults")
        self.encrypted = encrypted
        self.days = int(retention_days)
        if not 1 <= self.days <= 3650:
            raise ValueError("Invalid retention")

    @classmethod
    def configured(cls, relay, env=None):
        env = os.environ if env is None else env
        default = Path.home() / ".local" / "share" / "jarvis" if os.name == "nt" else Path("/var/lib/jarvis")
        base = default if Path(relay) == default / "relay" else Path(relay)
        return cls(env.get("JARVIS_VAULT_ROOT") or base / "vaults",
                   encrypted=env.get("JARVIS_VAULT_ENCRYPT") == "1",
                   keys=env.get("JARVIS_VAULT_KEYS") or None,
                   retention_days=env.get("JARVIS_VAULT_RETENTION_DAYS") or RETENTION_DAYS)

    def for_identity(self, principal):
        if not validate_instance_id(principal):
            raise ValueError("Invalid vault principal")
        return Vault(self, principal)

    def existing(self):
        if checked(self.root).is_dir():
            for path in self.root.iterdir():
                if validate_instance_id(path.name):
                    yield self.for_identity(path.name)

    def expire(self, now=None):
        now = time.time() if now is None else now
        for vault in self.existing():
            with private_json_lock(vault.meta):
                info = vault.info()
                last = info.get("synced_at") or info.get("enabled_at")
                if last is not None and last <= now - self.days * 86400:
                    vault._clear(info)
                for channel in ("inbox", "outbox"):
                    directory = checked(vault.root / "tasks" / channel)
                    for entry in directory.glob("*.json"):
                        path = vault.record(f"tasks/{channel}/{entry.name}")
                        if path.stat().st_mtime < now - 10 * 86400:
                            path.unlink(missing_ok=True)
                history = vault.record("tasks/offline_turns.json")
                if history.exists() and history.stat().st_mtime <= now - self.days * 86400:
                    history.unlink()
                brief = vault.record("tasks/daily_brief.json")
                if brief.exists() and brief.stat().st_mtime <= now - 2 * 86400:
                    brief.unlink()


class Vault:
    """A capability scoped to one canonical identity, with a closed set of record names."""

    def __init__(self, store, principal):
        if not validate_instance_id(principal):
            raise ValueError("Invalid principal")
        self.store, self.principal = store, principal
        self.root = checked(store.root / principal)
        self.meta = checked(self.root / "policy.json")
        self.key = checked(store.keys / (principal + ".key"))

    def info(self):
        data = read_private_json(checked(self.meta), None)
        if data is None:
            raise ValueError("Uninitialized vault")
        if (data.get("principal") != self.principal or data.get("status") not in ("active", "frozen")
                or type(data.get("encrypted")) is not bool):
            raise ValueError("Invalid vault policy")
        return data

    def create(self, *, encrypted=None):
        if checked(self.meta).exists():
            self.info()
            return self
        _private_dir(self.store.root)
        _private_dir(self.root)
        with private_json_lock(self.meta):
            if not self.meta.exists():
                encryption = self.store.encrypted if encrypted is None else encrypted
                if type(encryption) is not bool:
                    raise ValueError("Invalid vault encryption option")
                if encryption:
                    _private_dir(self.store.keys)
                    if checked(self.key).exists():
                        raise ValueError("Unclaimed key, check backup first")
                    if any(p.name != "policy.json.lock" for p in self.root.iterdir()):
                        raise ValueError("Migrate existing plaintext before enabling encryption")
                    _write(self.key, AESGCM.generate_key(bit_length=256))
                write_private_json(self.meta, dict(principal=self.principal, status="active",
                                                   encrypted=encryption, enabled=False))
        return self

    @staticmethod
    def message_name(channel, *identity):
        if channel not in {"inbox", "outbox"}:
            raise ValueError("Invalid message channel")
        digest = hashlib.sha256(canonical_json(identity)).hexdigest()
        return f"tasks/{channel}/{digest}.json"

    def record(self, name):
        if not isinstance(name, str) or not _RECORD.fullmatch(name):
            raise ValueError("Invalid vault record")
        return checked(self.root / name)

    def _cipher(self):
        key = checked(self.key)
        if os.name != "nt" and key.stat().st_mode & 0o077:
            raise ValueError("Unsafe vault key permissions")
        material = key.read_bytes()
        if len(material) != 32:
            raise ValueError("Invalid vault key")
        return AESGCM(material)

    def _access(self, name):
        policy = self.info()
        if policy["status"] != "active" or (not name.startswith("tasks/") and not policy["enabled"]):
            raise PermissionError("Vault access disabled")
        return policy["encrypted"]

    def _seal(self, name, data):
        nonce = secrets.token_bytes(12)
        return _MAGIC + nonce + self._cipher().encrypt(nonce, data, canonical_json([self.principal, name]))

    def encrypt_frozen(self):
        """Offline, resumable conversion. Keep the vault sealed to all readers until verified."""
        with private_json_lock(self.meta):
            info = self.info()
            if info["status"] != "frozen":
                raise ValueError("Freeze and back up this vault first")
            if info["encrypted"]:
                return
            files = []
            for entry in self.root.rglob("*"):
                if not checked(entry).is_file() or entry.name in {"policy.json", "policy.json.lock"}:
                    continue
                name = entry.relative_to(self.root).as_posix()
                files.append((name, self.record(name)))
            if not info.get("encrypting"):
                if checked(self.key).exists():
                    raise ValueError("Unclaimed key, check backup first")
                _private_dir(self.store.keys)
                _write(self.key, AESGCM.generate_key(bit_length=256))
                info["encrypting"] = True
                write_private_json(self.meta, info)
            self._cipher()
            for name, path in files:
                raw = path.read_bytes()
                if not raw.startswith(_MAGIC):
                    if not name.endswith(".bin"):
                        json.loads(raw)
                    _write(path, self._seal(name, raw))
                self._read(name, True)
            info.pop("encrypting")
            write_private_json(self.meta, {**info, "encrypted": True})

    def put(self, name, value):
        path = self.record(name)
        encrypted = self._access(name)
        data = value if name.endswith(".bin") else canonical_json(value)
        if encrypted:
            data = self._seal(name, data)
        _write(path, data)

    def get(self, name, default=None):
        self.record(name)
        return self._read(name, self._access(name), default)

    def _read(self, name, encrypted, default=None):
        path = self.record(name)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return default
        if encrypted:
            if not data.startswith(_MAGIC):
                raise ValueError("Expected authenticated vault data")
            try:
                data = self._cipher().decrypt(data[5:17], data[17:], canonical_json([self.principal, name]))
            except InvalidTag:
                raise ValueError("Vault authentication failed") from None
        return data if name.endswith(".bin") else json.loads(data)

    def _clear(self, info):
        info.update(enabled=False, synced_at=None, enabled_at=None)
        write_private_json(self.meta, info)
        for name in ("mirror.json", "turns.json", "tasks/daily_brief.json"):
            self.record(name).unlink(missing_ok=True)

    def policy(self, action):
        with private_json_lock(self.meta):
            data = self.info()
            if data.get("encrypting"):
                raise ValueError("Resume offline encryption first")
            if action == "clear":
                self._clear(data)
                return
            if action in {"freeze", "thaw"}:
                data["status"] = "frozen" if action == "freeze" else "active"
                if action == "freeze":
                    data["enabled"] = False
            elif action in {"enable", "disable"} and data["status"] == "active":
                data["enabled"] = action == "enable"
                if data["enabled"] and not data.get("enabled_at"):
                    data["enabled_at"] = time.time()
            else:
                raise ValueError("Invalid vault transition")
            if action in {"freeze", "disable"}:
                data["synced_at"] = None
                self.record("tasks/daily_brief.json").unlink(missing_ok=True)
            write_private_json(self.meta, data)

    def inventory(self):
        total, updated = 0, 0
        for path in checked(self.root).rglob("*"):
            path = checked(path)
            if not path.is_file() or path.name in {"policy.json", "policy.json.lock"}:
                continue
            meta = path.stat()
            total += meta.st_size
            updated = max(updated, meta.st_mtime)
        return {"status": self.info()["status"], "bytes": total, "updated_at": int(updated)}

    def destroy(self, *, confirmation):
        if self.info()["status"] != "frozen" or confirmation != "DESTROY " + self.principal:
            raise ValueError("Frozen vault and exact founder confirmation required")
        self.inventory()
        shutil.rmtree(checked(self.root))
        checked(self.key).unlink(missing_ok=True)
