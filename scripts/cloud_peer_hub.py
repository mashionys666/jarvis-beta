"""Signed ECS peer relay, WeCom tenancy and durable one-hop correspondence."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import ssl
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

from core.cloud_standby_brain import get_cloud_brain_status, set_cloud_brain_preference, set_standby_enabled
from core.cloud_task_lease import (
    DEFAULT_DAILY_OFFLINE_LIMIT, VALID_TENANT_ROLES, LatePushDeduplicator, OfflineQuotaGuard,
    OFFLINE_KEY_REQUIRED, SLOT_PAUSED_NOTICE, is_presence_online, last_presence_timestamp,
)
from core.device_anchor import VALID_DEVICE_FP_RE
from core.identity import (
    canonical_json, ensure_agent_identity, get_identity_data_dir, identity_matches_key, private_json_lock,
    read_private_json, sign_identity_payload, validate_display_text, validate_instance_id,
    verify_peer_http_request, write_private_json,
)
from core.paths import get_data_dir, require_plain_path
from core import secure_relay, vault_control
from core.personal_vault import VaultStore, external_root
from core.state_sync import apply_primary_state_bundle
from core.peer_crypto import (
    load_relay_box_key, open_from_primary, tenant_credentials_aad, tenant_self_offline_aad,
)
from core.peer_protocol import (
    ATTACHMENT_LIMIT, CONTROL_KINDS, CONTROL_TTL, ENVELOPE_TTL, TEXT_LIMIT, diplomatic_badge, matches_diplomatic_target, parse_diplomatic_reply,
    tenant_slot_for_instance, valid_message_id, valid_tenant_slot, validate_envelope, verify_envelope_signature, verify_peer_card,
)
from core.triage_guard import extract_trusted_header
from core.tenant_media import MAX_BODY_BYTES, MAX_CHUNKS, decode_file, decode_images, trim_message, validate_chunks
from scripts.cloud_peer_outbox import OutboxDispatcher, OutboxRejected
from scripts.cloud_peer_wecom import (
    OWNER_TYPES, OwnerQueue, TenantWeCom, TokenUnavailable, WeComSetupError, decode_callback, isolated_offline, owner_binding,
    OfflineNotice, offline_context_id, offline_endpoint, probe_tenant_wecom_app, push_delivery, push_owner,
    tenant_public_metadata,
)

_OWNER = re.compile(r"[^\s|,;\x00-\x1f\x7f]{1,128}")
_AGENT = re.compile(r"[1-9][0-9]{0,10}")
_PAIR_TTL = 300
_PAIR_ATTEMPTS = 5
MAX_DEVICE_IDENTITIES_24H = 2
_DEVICE_ROUTES = {"register-self", "pair/create", "pair/claim"}
_CALLBACK_LIMIT = 2 * 1024 * 1024
_SEND_LIMIT = 4 * ((ATTACHMENT_LIMIT + 2) // 3) + 128 * 1024
_CLOUD_BRAIN_FORBIDDEN = "仅主节点管家有权限查看或切换云端顶班模型。"
_DIPLOMAT = "/api/diplomat/"
_TENANT = "/api/tenant/"
_WECOM = "/wecom/tenant/"
_TENANT_MANAGEMENT = {"tenant/info", "tenant/upsert", "tenant/test-push"}
_TENANT_POLICY = {
    "role": "member", "paused": False, "daily_offline_limit": DEFAULT_DAILY_OFFLINE_LIMIT,
    "shared_offline": False, "standby_enabled": True,
    "offline_api_key": "", "offline_base_url": "", "offline_model": "",
}
_SELF_OFFLINE_FIELDS = ("offline_api_key", "offline_base_url", "offline_model")
_LATE_PUSH_PREFIX = "【桌面端完整结果补充】\n"
_OUTBOX = {"outbox/upsert", "outbox/cancel", "outbox/receipts"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (id TEXT PRIMARY KEY, card TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS primary_binding (singleton INTEGER PRIMARY KEY CHECK (singleton=1), id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS invites (issuer TEXT PRIMARY KEY, code TEXT UNIQUE NOT NULL, expires REAL NOT NULL, card TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pair_failures (actor TEXT PRIMARY KEY, attempts INTEGER NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pairs (
    owner TEXT NOT NULL, peer TEXT NOT NULL, seen INTEGER NOT NULL, card TEXT NOT NULL, PRIMARY KEY (owner, peer)
);
CREATE TABLE IF NOT EXISTS messages (
    msg_id TEXT PRIMARY KEY, sender TEXT NOT NULL, sender_name TEXT NOT NULL, receiver TEXT NOT NULL,
    kind TEXT NOT NULL, expires REAL NOT NULL, digest TEXT NOT NULL, envelope TEXT, settled_by TEXT,
    wecom_binding TEXT, wecom_delivered INTEGER
);
CREATE INDEX IF NOT EXISTS message_receiver_idx ON messages(receiver, expires);
CREATE TABLE IF NOT EXISTS device_identities (
    device_fp TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    PRIMARY KEY (device_fp, instance_id)
);
CREATE INDEX IF NOT EXISTS device_fp_seen_idx ON device_identities(device_fp, first_seen);
"""


def _storage(data_dir=None, env=None) -> Path:
    env = os.environ if env is None else env
    explicit = data_dir if data_dir is not None else env.get("JARVIS_CLOUD_DATA_DIR", "").strip()
    default = Path.home() / ".local" / "share" / "jarvis" if os.name == "nt" else Path("/var/lib/jarvis")
    return external_root(explicit or default / "relay")


def _single_owner(value: str) -> bool:
    return bool(_OWNER.fullmatch(value) and value.casefold() != "@all" and value.isprintable())


def _normalize_tenant(tenant: dict, *, default_corp: str = "") -> dict:
    fields = ("slot", "instance_id", "pubkey_hex", "agent_name", "owner_userid", "wecom_corp_id", "wecom_agent_id",
              "wecom_secret", "wecom_token", "wecom_aes_key", "created_at")
    if not isinstance(tenant, dict):
        raise ValueError("Invalid tenant record")
    record = {field: tenant.get(field) for field in fields}
    record["wecom_corp_id"] = record["wecom_corp_id"] or default_corp
    if type(record["wecom_agent_id"]) is int:
        record["wecom_agent_id"] = str(record["wecom_agent_id"])
    if record["created_at"] is None:
        record["created_at"] = int(time.time())
    text_fields = fields[:-1]
    if any(not isinstance(record[key], str) or not record[key] or record[key] != record[key].strip()
           or len(record[key]) > 512 or not record[key].isprintable() for key in text_fields):
        raise ValueError("Incomplete or invalid tenant credentials")
    if (not valid_tenant_slot(record["slot"]) or not _single_owner(record["owner_userid"])
            or not _AGENT.fullmatch(record["wecom_agent_id"])
            or not identity_matches_key(record["instance_id"], record["pubkey_hex"]) or not re.fullmatch(
                r"[a-zA-Z0-9+/]{43}", record["wecom_aes_key"]
            ) or len(base64.b64decode(record["wecom_aes_key"] + "=", validate=True)) != 32):
        raise ValueError("Invalid tenant binding, agent ID or AES key")
    record["pubkey_hex"] = bytes.fromhex(record["pubkey_hex"]).hex()
    record["agent_name"] = validate_display_text(record["agent_name"], 24)
    if not isinstance(record["created_at"], (str, int, float)):
        raise ValueError("Invalid tenant timestamp")
    record.update(_normalize_policy(tenant))
    device_fp = tenant.get("device_fp", "")
    if not isinstance(device_fp, str) or (device_fp and not VALID_DEVICE_FP_RE.fullmatch(device_fp)):
        raise ValueError("Invalid device fingerprint")
    record["device_fp"] = device_fp
    return record


def _normalize_policy(tenant: dict) -> dict:
    policy = {key: tenant.get(key, default) for key, default in _TENANT_POLICY.items()}
    if (not isinstance(policy["role"], str) or policy["role"] not in VALID_TENANT_ROLES
            or type(policy["paused"]) is not bool or type(policy["daily_offline_limit"]) is not int
            or type(policy["shared_offline"]) is not bool
            or type(policy["standby_enabled"]) is not bool
            or not 0 <= policy["daily_offline_limit"] <= 500):
        raise ValueError("Invalid slot policy")
    for key, limit in (("offline_api_key", 256), ("offline_base_url", 256), ("offline_model", 128)):
        value = policy[key]
        if not isinstance(value, str) or len(value) > limit or (value and not value.isprintable()):
            raise ValueError("Invalid offline settings")
        policy[key] = value.strip()
    # Old releases assigned positive limits automatically. Only explicit grants survive.
    if not policy["shared_offline"] or policy["offline_api_key"] or not policy["daily_offline_limit"]:
        policy.update(shared_offline=False, daily_offline_limit=0)
    return policy


def list_tenants(data_dir=None) -> list[dict]:
    records = read_private_json(_storage(data_dir) / "memory" / "cloud_tenants.json", [])
    if not isinstance(records, list):
        raise ValueError("Invalid tenant registry")
    tenants = [_normalize_tenant(record) for record in records]
    if len({tenant["slot"].casefold() for tenant in tenants}) != len(tenants):
        raise ValueError("Duplicate tenant slot")
    for fields in (("instance_id",), ("wecom_corp_id", "wecom_agent_id")):
        if len({tuple(tenant[field] for field in fields) for tenant in tenants}) != len(tenants):
            raise ValueError("Duplicate tenant binding")
    return tenants


def upsert_tenant(tenant, *, data_dir=None, preserve_slot_owner=False, vaults=None) -> dict:
    root = _storage(data_dir)
    path = root / "memory" / "cloud_tenants.json"
    record = _normalize_tenant(tenant, default_corp=os.environ.get("WECOM_CORP_ID", "").strip())
    with private_json_lock(path):
        existing = list_tenants(root)
        previous = next((item for item in existing if item["slot"].casefold() == record["slot"].casefold()), None)
        if previous and previous["slot"] != record["slot"]:
            raise ValueError("Slot already registered with another spelling")
        if previous and preserve_slot_owner and previous["instance_id"] != record["instance_id"]:
            raise WeComSetupError("回调路径已被另一位管家使用，无法绑定这个实例。")
        if previous and tenant.get("created_at") is None:
            record["created_at"] = previous["created_at"]
        if previous and owner_binding(previous) == owner_binding(record):
            for field in _TENANT_POLICY:
                record[field] = previous[field]
            if "device_fp" not in tenant:
                record["device_fp"] = previous["device_fp"]
        else:
            # A slot can be reused. A new principal or WeCom owner never inherits a key or grant.
            record.update(_TENANT_POLICY)
            if previous and previous["paused"]:
                record["paused"] = True
        remaining = [item for item in existing if item["slot"] != record["slot"]]
        app_fields = ("wecom_corp_id", "wecom_agent_id")
        if any(item["instance_id"] == record["instance_id"] or all(item[key] == record[key] for key in app_fields)
               for item in remaining):
            raise ValueError("Instance or WeCom app belongs to another tenant")
        store = vaults or VaultStore.configured(root)
        vault = store.for_identity(record["instance_id"]).create()
        if previous and previous["instance_id"] != record["instance_id"]:
            store.for_identity(previous["instance_id"]).create().policy("freeze")
        if record["paused"] or vault.info()["status"] == "frozen":
            vault.policy("freeze" if record["paused"] else "thaw")
        write_private_json(path, sorted([*remaining, record], key=lambda item: item["slot"]))
    return record


def remove_tenant(slot, *, data_dir=None) -> bool:
    if not valid_tenant_slot(slot):
        raise ValueError("Invalid tenant slot")
    root = _storage(data_dir)
    path = root / "memory" / "cloud_tenants.json"
    with private_json_lock(path):
        existing = list_tenants(root)
        remaining = [item for item in existing if item["slot"] != slot]
        if len(remaining) == len(existing):
            return False
        departing = next(item for item in existing if item["slot"] == slot)
        VaultStore.configured(root).for_identity(departing["instance_id"]).create().policy("freeze")
        write_private_json(path, remaining)
    return True


class _Rejected(Exception):
    def __init__(self, status: int, error: str):
        self.status = status
        self.error = error


def _object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("Repeated JSON field")
    return obj


def _body(handler, limit: int) -> bytes:
    if handler.headers.get("Transfer-Encoding") or sum(key.lower() == "content-length" for key in handler.headers) > 1:
        raise _Rejected(400, "invalid_content_length")
    try:
        size = int(handler.headers.get("Content-Length") or "0")
    except (TypeError, ValueError) as exc:
        raise _Rejected(400, "invalid_content_length") from exc
    if not 0 <= size <= limit:
        raise _Rejected(413, "body_too_large")
    raw = handler.rfile.read(size)
    if len(raw) != size:
        raise _Rejected(400, "incomplete_body")
    return raw


class PeerHub:
    def __init__(
        self, data_dir=None, *, env=None, wecom=None, offline=None, poll_timeout=20, task_timeout=120,
        host_data_dir=None,
    ):
        self.env = os.environ if env is None else env
        self.data_dir = _storage(data_dir, self.env)
        self.vaults = VaultStore.configured(self.data_dir, self.env)
        host = host_data_dir if host_data_dir is not None else data_dir
        self.host_data_dir = require_plain_path(Path(host)) if host is not None else get_data_dir(auto_bootstrap=False)
        self.wecom = TenantWeCom() if wecom is None else wecom
        quota = OfflineQuotaGuard(self.data_dir)

        def standby(tenant, text, turns):
            from app.router import is_model_status_query

            # Check the current binding and reserve a request before releasing the policy lock.
            with private_json_lock(self.data_dir / "memory" / "cloud_tenants.json"):
                current = self._tenant(tenant["instance_id"])
                if current is None or offline_context_id(current) != offline_context_id(tenant):
                    return OfflineNotice(OFFLINE_KEY_REQUIRED)
                if current.get("standby_enabled") is False:
                    return OfflineNotice("桌面管家未响应，云端代答已关闭。请在本机上线后重发。")
                if is_model_status_query(text) and not current.get("paused"):
                    source = ("已配置个人 API" if current.get("offline_api_key") else
                              "主管已授权共享额度" if current["shared_offline"] and self._sharing_ready()
                              else "没有可用的云端 API")
                    return OfflineNotice(f"桌面管家未响应，原因可能是关机、断网或忙碌。{source}。"
                                         "已托管的提醒照常投递，查新等本机上线。本次查询未调用模型。")
                if current.get("shared_offline") and not self._sharing_ready():
                    return OfflineNotice("主管的共享 API 尚未配置，本次未使用额度。请在本机上线后重发。")
                allowed, reason = quota.charge(current)
            if not allowed:
                return OfflineNotice(reason)
            return isolated_offline(self.env, current, text, turns)

        self.offline = offline or standby
        self.poll_timeout = max(0, min(poll_timeout, 22))
        self._changed = threading.Condition()
        self._presence: dict[str, dict[str, float]] = {}
        self._wechat_presence: dict[str, dict[str, float]] = {}
        self._poll_sem = threading.BoundedSemaphore(24)
        self._late_push_dedup = LatePushDeduplicator()
        self._init_lock = threading.RLock()
        self._closed = False
        self._thread = None
        self._ledger = require_plain_path(self.data_dir / "memory" / "cloud_peer.sqlite3")
        self._relay_dir = self.data_dir / "memory" / "peer_relay"
        self._nonces = {}
        self._push_lock, self._push_times = threading.Lock(), {}
        self._primary_owner_cache: tuple[str, str, str, float] | None = None
        self._bound_primary = self._primary() if not self._configured_primary() and self._ledger.is_file() else None
        self._owners = OwnerQueue(self.data_dir, self._changed, self.wecom, self.offline, self._binding,
                                  max(0, min(task_timeout, 120)), ENVELOPE_TTL,
                                  presence_fn=self._is_instance_online, vaults=self.vaults)
        self._outbox = OutboxDispatcher(self._db, self._binding, self.wecom, self.vaults)

    def resume_outbox(self) -> None:
        """Restore existing due work at service startup, even before a desktop reconnects."""
        if self._ledger.is_file():
            self._ensure()
            self._outbox.start()

    @contextmanager
    def _db(self, *, write=False):
        conn = sqlite3.connect(self._ledger, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 3000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            if write:
                conn.execute("PRAGMA secure_delete = ON")
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def _ensure(self) -> None:
        with self._init_lock:
            if self._thread is not None:
                return
            path = require_plain_path(self._ledger)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
            if os.name != "nt":
                path.chmod(0o600)
            self._box_private, self._box_public = load_relay_box_key(self.data_dir)
            with self._db() as conn:
                conn.executescript(_SCHEMA)
            with self._db(write=True) as conn:
                for row in conn.execute("SELECT msg_id, receiver, envelope FROM messages "
                                        "WHERE envelope IS NOT NULL AND envelope <> '@vault'"):
                    message = json.loads(row["envelope"])
                    if message["kind"] not in CONTROL_KINDS and message["to_id"] == row["receiver"]:
                        vault = self.vaults.for_identity(row["receiver"]).create()
                        if vault.info()["status"] == "active":
                            vault.put(vault.message_name("inbox", row["msg_id"]), message)
                            conn.execute("UPDATE messages SET envelope='@vault' WHERE msg_id=?", (row["msg_id"],))
            with self._changed:
                for tenant in self._secondaries():
                    member = self.vaults.for_identity(tenant["instance_id"]).create()
                    if tenant["paused"] and member.info()["status"] != "frozen":
                        member.policy("freeze")
                self._owners.restore()
                self.vaults.expire()
            self._thread = threading.Thread(target=self._maintain, name="JarvisPeerRelay", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._outbox.close()
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _maintain(self) -> None:
        next_purge = 0
        while not self._closed:
            now = time.time()
            try:
                if now >= next_purge:
                    with self._db(write=True) as conn:
                        for table in ("invites", "pair_failures", "messages"):
                            conn.execute(f"DELETE FROM {table} WHERE expires <= ?", (now,))
                        conn.execute("DELETE FROM device_identities WHERE last_seen <= ?", (now - 30 * 86400,))
                        conn.execute("""DELETE FROM cards WHERE id NOT IN (SELECT id FROM primary_binding)
                                        AND id NOT IN (SELECT issuer FROM invites) AND id NOT IN (SELECT owner FROM pairs)""")
                    self.vaults.expire(now)
                    next_purge = now + 60
                with self._changed:
                    wake = min(self._owners.sweep(), next_purge)
                    if not self._closed:
                        self._changed.wait(max(0.01, wake - time.time()))
            except (OSError, sqlite3.Error, ValueError):
                with self._changed:
                    self._changed.wait(1)

    def _tenant(self, instance_id: str) -> dict | None:
        return next((record for record in self._secondaries() if record["instance_id"] == instance_id), None)

    def _secondaries(self) -> list[dict]:
        primary = self._configured_primary() or self._bound_primary
        app = (self.env.get("WECOM_CORP_ID", "").strip(), self.env.get("WECOM_AGENT_ID", "").strip())
        return [record for record in list_tenants(self.data_dir) if record["instance_id"] != primary
                and (record["wecom_corp_id"], record["wecom_agent_id"]) != app]

    def _configured_primary(self) -> str:
        return self.env.get("JARVIS_PRIMARY_INSTANCE_ID", "").strip()

    def _primary(self) -> str | None:
        with self._db() as conn:
            row = conn.execute("SELECT id FROM primary_binding").fetchone()
        return row["id"] if row and self._configured_primary() in ("", row["id"]) else None

    def _binding(self, instance_id: str) -> dict | None:
        if self._primary() != instance_id:
            return self._tenant(instance_id)
        owner = (self.env.get("WECOM_ALLOW_USER") or self.env.get("WECOM_TO_USER") or "").strip()
        agent = self.env.get("WECOM_AGENT_ID", "").strip()
        corp = self.env.get("WECOM_CORP_ID", "").strip()
        secret = self.env.get("WECOM_SECRET", "").strip()
        if not (_AGENT.fullmatch(agent) and corp):
            return None
        if not _single_owner(owner):
            owner = self._resolve_primary_owner(corp, agent, secret)
        if not _single_owner(owner):
            return None
        return {"slot": "primary", "primary": True, "instance_id": instance_id, "owner_userid": owner,
                "wecom_agent_id": agent, "wecom_corp_id": corp, "wecom_secret": secret}

    def _resolve_primary_owner(self, corp: str, agent: str, secret: str) -> str:
        cache = self._primary_owner_cache
        if cache and (corp, agent) == cache[:2] and time.monotonic() < cache[3]:
            return cache[2]
        if secret and (isinstance(self.wecom, TenantWeCom) or hasattr(self.wecom, "resolve_primary_owner")):
            try:
                resolved = probe_tenant_wecom_app(
                    {"wecom_corp_id": corp, "wecom_agent_id": agent, "wecom_secret": secret}, "",
                )
            except Exception:
                resolved = ""
            if isinstance(resolved, str) and _single_owner(resolved):
                self._primary_owner_cache = (corp, agent, resolved, time.monotonic() + 3600.0)
                return resolved
        self._primary_owner_cache = (corp, agent, "", time.monotonic() + 60.0)
        return ""

    def _card(self, instance_id: str) -> dict | None:
        with self._db() as conn:
            row = conn.execute("SELECT card FROM cards WHERE id=?", (instance_id,)).fetchone()
        return json.loads(row["card"]) if row else None

    @staticmethod
    def _save_card(conn, card: dict) -> bool:
        raw_card = canonical_json(card).decode("utf-8")
        # An unclaimed invitation embeds the signed name and optional alias.
        # A later registration cannot silently re-sign that alias on the user's behalf.
        invite = conn.execute("SELECT card FROM invites WHERE issuer=?", (card["instance_id"],)).fetchone()
        if invite and json.loads(invite["card"]).get("agent_name") != card["agent_name"]:
            conn.execute("DELETE FROM invites WHERE issuer=?", (card["instance_id"],))
        conn.execute("INSERT OR REPLACE INTO cards(id, card) VALUES (?, ?)", (card["instance_id"], raw_card))
        changed = False
        for row in conn.execute("SELECT owner, card FROM pairs WHERE peer=?", (card["instance_id"],)).fetchall():
            try:
                old = json.loads(row["card"])
            except ValueError:
                old = {}
            alias_changed = bool(card.get("owner_alias")) and card.get("owner_alias") != old.get("owner_alias")
            if old.get("agent_name") != card.get("agent_name") or alias_changed:
                conn.execute("UPDATE pairs SET card=?, seen=0 WHERE owner=? AND peer=?",
                             (raw_card, row["owner"], card["instance_id"]))
                changed = True
        return changed

    def _authenticate(self, handler, method, route, data, raw, *, legacy=False) -> tuple[str, str, dict | None]:
        instance_id = handler.headers.get("X-Jarvis-Id", "")
        if not validate_instance_id(instance_id) or (
            route not in _TENANT_MANAGEMENT and data.get("instance_id", instance_id) != instance_id
        ):
            raise _Rejected(403, "forbidden")
        card = data.get("card") if route in {"register-self", "pair/create", "pair/claim", "pair/status"} else None
        if card is not None and (not verify_peer_card(card) or card["instance_id"] != instance_id):
            raise _Rejected(403, "invalid_card")
        if route in _DEVICE_ROUTES:
            if card is None:
                raise _Rejected(403, "invalid_card")
            device_fp = data.get("device_fp")
            if device_fp is not None and (not isinstance(device_fp, str) or not VALID_DEVICE_FP_RE.fullmatch(device_fp)):
                raise _Rejected(400, "invalid_device_fp")
        identity = self._tenant(instance_id) or (None if route == "push" else self._card(instance_id))
        # A signed self-description can only bootstrap V2, never a legacy identity.
        if legacy and not identity:
            raise _Rejected(426, secure_relay.UPGRADE)
        identity = identity or card
        if not identity or not verify_peer_http_request(
            handler.headers, method, handler.path, raw, identity["pubkey_hex"], self._nonces
        ):
            raise _Rejected(403, "forbidden")
        return instance_id, identity["pubkey_hex"], card

    def _check_and_record_device(
        self, conn, instance_id: str, device_fp: str | None, *, is_primary_bind: bool = False,
    ) -> None:
        if not device_fp:
            return
        now = time.time()
        seen = conn.execute("UPDATE device_identities SET last_seen=? WHERE device_fp=? AND instance_id=?",
                            (now, device_fp, instance_id))
        if seen.rowcount:
            return
        if not (is_primary_bind or instance_id == self._configured_primary() or self._tenant(instance_id) is not None):
            count = conn.execute("SELECT COUNT(*) FROM device_identities WHERE device_fp=? AND first_seen>?",
                                 (device_fp, now - 86400.0)).fetchone()[0]
            if count >= MAX_DEVICE_IDENTITIES_24H:
                raise _Rejected(429, "该设备 24 小时内新建身份次数已达上限，请恢复原实例身份或明日再试。")
        conn.execute("INSERT INTO device_identities VALUES (?, ?, ?, ?)", (device_fp, instance_id, now, now))

    def _remember_tenant_device(self, instance_id: str, device_fp: str | None, *, agent_name: str | None = None) -> None:
        tenant = self._tenant(instance_id)
        if tenant is None:
            return
        clean_name = str(agent_name or "").strip()
        need_fp = bool(device_fp and tenant["device_fp"] != device_fp)
        need_name = bool(clean_name and tenant["agent_name"] != clean_name)
        if not (need_fp or need_name):
            return
        path = self.data_dir / "memory" / "cloud_tenants.json"
        with private_json_lock(path):
            records = read_private_json(path, [])
            for record in records:
                if record["instance_id"] == instance_id and record["slot"] == tenant["slot"]:
                    dirty = False
                    if device_fp and record.get("device_fp") != device_fp:
                        record["device_fp"] = device_fp
                        dirty = True
                    if clean_name and record.get("agent_name") != clean_name:
                        record["agent_name"] = clean_name
                        dirty = True
                    if dirty:
                        write_private_json(path, records)
                    break

    def _register(self, handler, instance_id: str, card: dict, device_fp: str | None = None) -> dict:
        configured = self._configured_primary()
        tenant = self._tenant(instance_id)
        with self._db(write=True) as conn:
            row = conn.execute("SELECT id FROM primary_binding").fetchone()
            current = row["id"] if row else None
            paired = conn.execute("SELECT 1 FROM pairs WHERE owner=? LIMIT 1", (instance_id,)).fetchone()
            bind = configured == instance_id or (not configured and current in (None, instance_id) and (
                current == instance_id or (not tenant and handler._verify_token())
            ))
            if bind:
                if tenant:
                    raise _Rejected(403, "tenant_cannot_bind_primary")
                conn.execute("INSERT OR REPLACE INTO primary_binding(singleton, id) VALUES (1, ?)", (instance_id,))
            elif not tenant and not paired:
                raise _Rejected(403, "primary_registration_denied")
            self._check_and_record_device(conn, instance_id, device_fp, is_primary_bind=bind)
            card_changed = self._save_card(conn, card)
            self._remember_tenant_device(instance_id, device_fp, agent_name=card.get("agent_name"))
        if card_changed:
            with self._changed:
                self._changed.notify_all()
        result = {"role": "primary" if bind else "tenant" if tenant else "peer", "card": card}
        if bind:
            self.vaults.for_identity(instance_id).create()
            self._bound_primary = instance_id
            result["relay_box_pubkey_hex"] = self._box_public
        return result

    def _manage_tenant(self, operation: str, primary: str, data: dict) -> dict:
        if primary != self._primary():
            raise _Rejected(403, "只有已绑定的主实例可以管理成员的企业微信通道。")
        tenants = self._secondaries()
        default_corp = self.env.get("WECOM_CORP_ID", "").strip()
        if operation == "tenant/info":
            return {"relay_box_pubkey_hex": self._box_public, "default_corp_id": bool(default_corp),
                    "tenants": list(map(tenant_public_metadata, tenants))}
        instance_id, slot = data.get("instance_id"), data.get("slot")
        if operation == "tenant/test-push":
            tenant = next((item for item in tenants if (instance_id or slot)
                           and (not instance_id or item["instance_id"] == instance_id)
                           and (not slot or item["slot"] == slot)), None)
            if tenant is None:
                raise _Rejected(404, "请先将这个管家的配置同步到云端。")
            pushed = push_owner(self.wecom, tenant, f"你好，我是{tenant['agent_name']}，独立企业微信通道已连接就绪！")
            return {"pushed": pushed, **({} if pushed else {
                "hint": "企业微信发送失败。请核对应用可见范围、接收人的 UserID 和云服务器的企业可信 IP。"
            })}
        key = data.get("pubkey_hex")
        if instance_id == primary or not identity_matches_key(instance_id, key):
            raise _Rejected(400, "请为已配对的成员选择有效的实例身份。")
        expected_slot = tenant_slot_for_instance(instance_id, tenants)
        if slot is not None and slot != expected_slot:
            raise _Rejected(409, "回调路径已变更，请重新选择管家并复制更新后的 URL。")
        try:
            credentials = open_from_primary(self._box_private, data.get("sealed_credentials"),
                                            aad=tenant_credentials_aad(primary, instance_id, key))
        except ValueError as exc:
            raise _Rejected(400, str(exc)) from None
        if _TENANT_POLICY.keys() & (credentials.keys() | data.keys()):
            raise _Rejected(400, "invalid_binding_policy")
        owner = credentials.get("owner_userid", "")
        if not isinstance(owner, str):
            raise _Rejected(400, "请填写有效的 UserID。")
        try:
            tenant = _normalize_tenant({**credentials, "device_fp": "", "slot": expected_slot, "instance_id": instance_id,
                                        "pubkey_hex": key, "agent_name": data.get("agent_name"),
                                        "created_at": None, "owner_userid": owner or "pending"}, default_corp=default_corp)
        except ValueError:
            raise _Rejected(400, "请核对 CorpID、AgentID、Secret、Token、EncodingAESKey 和 UserID。") from None
        if (tenant["wecom_corp_id"], tenant["wecom_agent_id"]) == (default_corp, self.env.get("WECOM_AGENT_ID", "").strip()):
            raise _Rejected(409, "这个 AgentID 已用于主实例，请为成员创建独立的企业微信应用。")
        tenant["owner_userid"] = probe_tenant_wecom_app(tenant, owner)
        if not _single_owner(tenant["owner_userid"]):
            raise _Rejected(400, "企业微信返回的成员 UserID 无效。请在向导中手动填写接收人的 UserID。")
        updates = {key: value for key, value in tenant.items() if key not in _TENANT_POLICY and key != "device_fp"}
        try:
            with self._changed:
                saved = upsert_tenant({**updates, "created_at": None},
                                      data_dir=self.data_dir, preserve_slot_owner=True, vaults=self.vaults)
                if saved["paused"]:
                    self._owners.revoke_slot_leases(saved)
        except WeComSetupError:
            raise
        except ValueError:
            raise _Rejected(409, "该应用或实例已经绑定，请核对 AgentID 和已有回调路径。") from None
        public = tenant_public_metadata(saved)
        return {key: public[key] for key in ("slot", "callback_path", "owner_userid", "agent_name")}

    def _sharing_ready(self):
        return any(self.env.get(key, "").strip() for key in ("DOMESTIC_API_KEY", "DEEPSEEK_API_KEY"))

    def _group_kind(self):
        # Deployment label only. All authorization remains bound to the signed identity.
        return "development" if self.env.get("JARVIS_GROUP_KIND") == "development" else "standard"

    def _public_self_status(self, record: dict) -> dict:
        ready = bool(record.get("offline_api_key") or record.get("shared_offline") and self._sharing_ready())
        return {
            "slot": record["slot"],
            "group_kind": self._group_kind(), "role": record["role"],
            "standby_enabled": ready and record["standby_enabled"],
            "standby_ready": ready,
            "desktop_online": self._is_instance_online(record["instance_id"]),
            "paused": bool(record.get("paused", False)),
            "daily_offline_limit": int(record.get("daily_offline_limit", DEFAULT_DAILY_OFFLINE_LIMIT)),
            "shared_offline": record.get("shared_offline") is True,
            "has_offline_api_key": bool(record.get("offline_api_key")),
            "offline_base_url": record.get("offline_base_url", ""),
            "offline_model": record.get("offline_model", ""),
            "relay_box_pubkey_hex": self._box_public,
        }

    def _self_offline(self, tenant: dict, data: dict) -> dict:
        action = data.get("action", "status")
        fields = {"action", "instance_id"}
        if action == "set":
            fields.add("sealed_offline")
        if action == "toggle":
            fields.add("enabled")
        if action not in ("status", "set", "clear", "toggle") or data.keys() - fields:
            raise _Rejected(400, "invalid_self_offline_action")

        path = self.data_dir / "memory" / "cloud_tenants.json"
        with self._changed, private_json_lock(path):
            current = self._tenant(tenant["instance_id"])
            if current is None or current["pubkey_hex"] != tenant["pubkey_hex"]:
                raise _Rejected(403, "tenant_required")
            if action == "status":
                return self._public_self_status(current)
            updates = dict.fromkeys(_SELF_OFFLINE_FIELDS, "")
            if action == "toggle":
                enabled = data.get("enabled")
                if type(enabled) is not bool:
                    raise _Rejected(400, "invalid_standby_switch")
                if enabled and (current["paused"] or not self._public_self_status(current)["standby_ready"]):
                    raise _Rejected(409, "请先配置自己的 API 或取得主管授权。")
                updates = {"standby_enabled": enabled}
            elif action == "set":
                aad = tenant_self_offline_aad(current["instance_id"], current["pubkey_hex"])
                payload = open_from_primary(self._box_private, data.get("sealed_offline"), aad=aad)
                if payload.keys() - updates.keys():
                    raise _Rejected(400, "invalid_self_offline_fields")
                if not all(isinstance(value, str) for value in payload.values()):
                    raise _Rejected(400, "invalid_self_offline_fields")
                updates = {field: payload.get(field, "").strip() for field in updates}
                base_url = offline_endpoint(updates["offline_base_url"])
                if not updates["offline_api_key"] and base_url != offline_endpoint(current["offline_base_url"]):
                    raise _Rejected(400, "更换离线接口地址时，请重新填写 API Key。")
                updates["offline_api_key"] = updates["offline_api_key"] or current["offline_api_key"]
                if not updates["offline_api_key"]:
                    raise _Rejected(400, "请填写有效的离线 API Key。")
                updates.update(shared_offline=False, daily_offline_limit=0)
                _normalize_policy({**current, **updates})

            records = read_private_json(path, [])
            target = next(record for record in records if record["instance_id"] == current["instance_id"])
            target.update(updates)
            write_private_json(path, records)
            return self._public_self_status({**current, **updates})

    def _admin_slots(self, instance_id: str, data: dict) -> dict:
        with self._changed:
            primary = self._primary()
            tenants = self._secondaries()
            caller = next((tenant for tenant in tenants if tenant["instance_id"] == instance_id), None)
            if instance_id == primary:
                role = "founder"
            elif caller and caller["role"] == "codev" and not caller["paused"]:
                role = "codev"
            else:
                raise _Rejected(403, "founder_or_codev_required")
            action = data.get("action")
            if action == "list":
                if set(data) - {"action", "instance_id"}:
                    raise _Rejected(400, "invalid_slot_action")
                extra = {}
                if self._group_kind() == "development":
                    extra["health"] = self._outbox.health()
                if role == "founder":
                    status = get_cloud_brain_status(data_dir=self.host_data_dir, env=self.env)
                    extra = {**extra, "standby_enabled": status["standby_enabled"],
                             "standby_ready": bool(status["fallback_order"]), "sharing_ready": self._sharing_ready()}
                return {"caller_role": role, "primary_id": primary, "group_kind": self._group_kind(), **extra,
                        "slots": [self._admin_slot(tenant) for tenant in tenants] if role == "founder" else []}
            if action != "set_policy":
                raise _Rejected(400, "invalid_slot_action")
            if role != "founder":
                raise _Rejected(403, "founder_required")
            if set(data) - {"action", "slot", "instance_id", "role", "paused", "binding_id",
                            "daily_offline_limit", "shared_offline"}:
                raise _Rejected(400, "invalid_slot_policy")
            slot = data.get("slot")
            if not valid_tenant_slot(slot):
                raise _Rejected(400, "invalid_slot")
            path = self.data_dir / "memory" / "cloud_tenants.json"
            eligible = next((item for item in tenants if item["slot"] == slot), None)
            with private_json_lock(path):
                existing = list_tenants(self.data_dir)
                target = next((item for item in existing if item["slot"] == slot and eligible
                               and item["instance_id"] == eligible["instance_id"]), None)
                if target is None:
                    raise _Rejected(404, "slot_unavailable")
                if "binding_id" in data and data["binding_id"] != owner_binding(target):
                    raise _Rejected(409, "成员绑定已改变，请刷新后再操作。")
                if data.get("shared_offline") is True:
                    if ("binding_id" not in data or type(data.get("daily_offline_limit")) is not int
                            or not 1 <= data["daily_offline_limit"] <= 500):
                        raise _Rejected(400, "invalid_offline_grant")
                    if not self._sharing_ready():
                        raise _Rejected(409, "请先在服务器配置可共享的模型 API。")
                    if target["paused"] or target["offline_api_key"] or data.get("paused"):
                        raise _Rejected(409, "暂停中或已自备 Key 的成员不能使用共享额度。")
                elif data.get("daily_offline_limit", 0) != 0:
                    raise _Rejected(400, "请为指定成员明确授权后再设置共享额度。")
                target.update(_normalize_policy({**target, **data}))
                write_private_json(path, existing)
            if target["paused"]:
                self._owners.revoke_slot_leases(target)
            vault = self.vaults.for_identity(target["instance_id"]).create()
            vault.policy("freeze" if target["paused"] else "thaw")
            return {"slot": self._admin_slot(target)}

    def _admin_slot(self, tenant: dict) -> dict:
        fields = ("slot", "instance_id", "agent_name", "role", "paused", "daily_offline_limit",
                  "offline_model", "shared_offline")
        presence = self._presence.get(tenant["instance_id"], {})
        now = time.time()
        last = last_presence_timestamp(presence)
        return {**{key: tenant[key] for key in fields},
                "has_offline_api_key": bool(tenant["offline_api_key"]),
                "binding_id": owner_binding(tenant),
                "online": is_presence_online(presence, now),
                "desktop_online": self._is_instance_online(tenant["instance_id"]),
                "age_sec": round(max(0.0, now - last), 1) if last else None,
                "inflight": int(presence.get("inflight", 0))}

    def _cloud_brain(self, instance_id: str, data: dict) -> dict:
        primary = self._primary()
        if (primary is None or instance_id != primary or self._tenant(instance_id) is not None
                or any(tenant["instance_id"] == instance_id for tenant in list_tenants(self.data_dir))):
            raise _Rejected(403, _CLOUD_BRAIN_FORBIDDEN)
        if data.get("action") == "status":
            return get_cloud_brain_status(data_dir=self.host_data_dir, env=self.env)
        if data.get("action") == "toggle":
            try:
                return set_standby_enabled(data.get("enabled"), data_dir=self.host_data_dir, env=self.env)
            except ValueError as exc:
                raise _Rejected(400, str(exc)) from None
        if data.get("action") == "switch" and isinstance(data.get("target"), str):
            try:
                return set_cloud_brain_preference(data["target"], data_dir=self.host_data_dir, env=self.env)
            except ValueError as exc:
                raise _Rejected(400, str(exc)) from None
        raise _Rejected(400, "invalid_request")

    def primary_agent_name(self) -> str:
        """Resolve the signed primary name without reading a member's profile or vault."""
        primary = self._primary()
        if not primary or any(t["instance_id"] == primary for t in list_tenants(self.data_dir)):
            return ""
        card = self._card(primary)
        return card["agent_name"] if verify_peer_card(card) and card["instance_id"] == primary else ""

    def primary_vault(self, instance_id=None):
        primary = self._primary()
        if (not primary or (instance_id is not None and instance_id != primary)
                or any(t["instance_id"] == primary for t in list_tenants(self.data_dir))):
            return None
        return self.vaults.for_identity(primary).create()

    def _private_state(self, operation, instance_id, data):
        vault = self.primary_vault(instance_id)
        if vault is None:
            raise _Rejected(403, "primary_only")
        if operation == "primary/vault":
            with self._changed:
                return vault_control.control(vault, data, list_tenants(self.data_dir))
        if operation == "primary/context":
            if set(data) != {"since"} or type(data["since"]) not in (float, int) or data["since"] < 0:
                raise _Rejected(400, "invalid_request")
            return {"ecs_turns": vault_control.turns(vault, since=data["since"])}
        if set(data) == {"check"} and data["check"] is True:
            from core.state_sync import primary_sync_status
            return primary_sync_status(vault)
        if operation == "primary/state-sync" and set(data) == {"daily_brief"}:
            from core.brief_sync import receive
            return receive(vault, data["daily_brief"])
        if not vault.info()["enabled"]:
            raise _Rejected(409, "standby_disabled")
        return apply_primary_state_bundle(vault, data, network=True)

    def _pair(self, handler, route: str, instance_id: str, card: dict | None, data: dict) -> dict:
        if route == "pair/remove":
            peer_id = data.get("peer_id")
            if not validate_instance_id(peer_id) or set(data) - {"peer_id", "instance_id"}:
                raise _Rejected(400, "invalid_peer_removal")
            parties = (instance_id, peer_id, peer_id, instance_id)
            with self._db(write=True) as conn:
                deleted = conn.execute("DELETE FROM pairs WHERE (owner=? AND peer=?) OR (owner=? AND peer=?)", parties)
                conn.execute("UPDATE messages SET envelope=NULL WHERE (sender=? AND receiver=?) OR (sender=? AND receiver=?)",
                             parties)
                return {"removed": bool(deleted.rowcount)}
        now = time.time()
        if route == "pair/status":
            received = data.get("received", [])
            include_seen = data.get("include_seen", False)
            signatures = data.get("received_sigs")
            if (not isinstance(received, list) or len(received) > 256
                    or not all(map(validate_instance_id, received)) or type(include_seen) is not bool):
                raise _Rejected(400, "invalid_received_cards")
            if "received_sigs" in data and (not isinstance(signatures, dict)
                    or signatures.keys() != set(received)
                    or not all(isinstance(sig, str) and len(sig) == 128 for sig in signatures.values())):
                raise _Rejected(400, "invalid_received_cards")
            with self._db(write=True) as conn:
                if signatures is None:
                    conn.executemany("UPDATE pairs SET seen=1 WHERE owner=? AND peer=?", [(instance_id, peer) for peer in received])
                else:
                    # Mark only the version seen by this owner. A newer card
                    # remains outstanding for the next normal poll.
                    for peer, signature in signatures.items():
                        key = (instance_id, peer)
                        row = conn.execute("SELECT card FROM pairs WHERE owner=? AND peer=?", key).fetchone()
                        if row and json.loads(row["card"]).get("sig") == signature:
                            conn.execute("UPDATE pairs SET seen=1 WHERE owner=? AND peer=?", key)
                query = "SELECT card FROM pairs WHERE owner=?" + ("" if include_seen else " AND seen=0")
                rows = conn.execute(query, (instance_id,))
                return {"cards": [json.loads(row["card"]) for row in rows], "ack_by_card": True}
        device_fp = data.get("device_fp")
        if route == "pair/create":
            with self._db(write=True) as conn:
                self._check_and_record_device(conn, instance_id, device_fp)
                self._save_card(conn, card)
                conn.execute("DELETE FROM invites WHERE expires <= ? OR issuer=?", (now, instance_id))
                for _ in range(32):
                    code = f"{secrets.randbelow(1000000):06}"
                    if not conn.execute("SELECT 1 FROM invites WHERE code=?", (code,)).fetchone():
                        break
                else:
                    raise _Rejected(503, "pair_code_unavailable")
                expires = int(now + _PAIR_TTL)
                conn.execute("INSERT INTO invites VALUES (?, ?, ?, ?)", (instance_id, code, expires, canonical_json(card).decode("utf-8")))
                self._remember_tenant_device(instance_id, device_fp)
            return {"code": code, "expires_at": expires}
        code = data.get("code")
        address = getattr(handler, "client_address", ("",))[0]
        actors = (instance_id, hashlib.sha256(str(address).encode("utf-8")).hexdigest())
        with self._db(write=True) as conn:
            if conn.execute("SELECT 1 FROM pair_failures WHERE actor IN (?, ?) AND expires>? AND attempts>=?",
                            (*actors, now, _PAIR_ATTEMPTS)).fetchone():
                raise _Rejected(429, "pair_attempt_limit")
            invite = conn.execute(
                "SELECT issuer, card FROM invites WHERE code=? AND issuer!=? AND expires>?",
                (code if isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code) else "", instance_id, now),
            ).fetchone()
            if invite:
                issuer = invite["issuer"]
                self._check_and_record_device(conn, instance_id, device_fp)
                self._save_card(conn, card)
                conn.executemany("INSERT OR REPLACE INTO pairs VALUES (?, ?, 0, ?)", [
                    (issuer, instance_id, canonical_json(card).decode("utf-8")), (instance_id, issuer, invite["card"]),
                ])
                conn.execute("DELETE FROM invites WHERE issuer=?", (issuer,))
                self._remember_tenant_device(instance_id, device_fp)
                return {"card": json.loads(invite["card"])}
            conn.executemany("""INSERT INTO pair_failures VALUES (?, 1, ?) ON CONFLICT(actor) DO UPDATE SET
                                attempts=CASE WHEN expires>? THEN attempts+1 ELSE 1 END,
                                expires=CASE WHEN expires>? THEN expires ELSE excluded.expires END""",
                             [(actor, now + _PAIR_TTL, now, now) for actor in actors])
        raise _Rejected(403, "invalid_pair_code")

    def _peer_presence(self, instance_id: str, data: dict) -> dict:
        if set(data) - {"instance_id", "peer_id"}:
            raise _Rejected(400, "invalid_presence")
        target = data.get("peer_id")
        with self._db() as conn:
            paired = [row["peer"] for row in conn.execute("SELECT peer FROM pairs WHERE owner=?", (instance_id,))]
        if target is not None:
            if target not in paired:
                raise _Rejected(403, "recipient_not_paired")
            paired = [target]
        with self._changed:
            now = time.time()
            peers = {}
            for peer in paired:
                record = self._presence.get(peer, {})
                last = last_presence_timestamp(record)
                age = round(max(0.0, now - last), 1) if last else None
                inflight = int(record.get("inflight", 0))
                online = inflight > 0 or (age is not None and age <= 45.0)
                status = "online" if online else ("stale" if age is not None and age <= 120.0 else "offline")
                peers[peer] = dict(online=online, status=status, age_sec=age, inflight=inflight)
        return {"peers": peers}

    def _is_instance_online(self, instance_id: str) -> bool:
        with self._changed:
            return is_presence_online(self._wechat_presence.get(instance_id), time.time())

    def _poll(self, instance_id: str, data: dict, *, wechat=False) -> dict:
        control_only = data.get("control_only", False)
        supports_renew = data.get("supports_lease_renew", False)
        if (set(data) - {"instance_id", "control_only", "supports_lease_renew"}
                or type(control_only) is not bool or type(supports_renew) is not bool):
            raise _Rejected(400, "invalid_poll")
        if not self._poll_sem.acquire(blocking=False):
            raise _Rejected(503, "server_busy")
        try:
            with self._changed:
                records = [self._presence.setdefault(instance_id, {})]
                if wechat and not control_only:
                    records.append(self._wechat_presence.setdefault(instance_id, {}))
                for record in records:
                    record["inflight"] = record.get("inflight", 0) + 1
                    record["poll_started_ts"] = time.time()
                try:
                    return self._poll_wait(instance_id, control_only=control_only,
                                           supports_lease_renew=supports_renew, wechat=wechat)
                finally:
                    for record in records:
                        record["inflight"] -= 1
                        record["poll_ended_ts"] = time.time()
        finally:
            self._poll_sem.release()

    def _poll_wait(self, instance_id: str, *, control_only: bool, supports_lease_renew: bool = False,
                   wechat=False) -> dict:
        deadline = time.monotonic() + (0 if control_only else self.poll_timeout)
        while True:
            tenant = self._binding(instance_id) if not control_only else None
            task = self._owners.lease(
                tenant, diplomatic_only=not wechat or self._primary() == instance_id,
                supports_lease_renew=supports_lease_renew,
            ) if tenant else None
            with self._db() as conn:
                now = time.time()
                if task and task.get("reply_to") and not conn.execute(
                    "SELECT 1 FROM messages WHERE msg_id=? AND receiver=? AND settled_by IS NULL AND expires>?",
                    (task["reply_to"], instance_id, now),
                ).fetchone():
                    self._owners.settled(instance_id, task["reply_to"])
                    continue
                query = "SELECT msg_id, envelope FROM messages WHERE receiver=? AND expires>? AND envelope IS NOT NULL"
                if control_only:
                    query += " AND kind='PONG'"
                row = conn.execute(query + " ORDER BY kind IN ('PING', 'PONG') DESC LIMIT 1", (instance_id, now)).fetchone()
                ready = bool(task or row or time.monotonic() >= deadline or self._closed)
                if ready and not control_only:
                    pending = conn.execute("SELECT 1 FROM pairs WHERE owner=? AND seen=0 LIMIT 1",
                                           (instance_id,)).fetchone()
            remaining = deadline - time.monotonic()
            if ready:
                messages = []
                if row:
                    if row["envelope"] == "@vault":
                        vault = self.vaults.for_identity(instance_id)
                        if vault.info()["status"] == "active":
                            message = vault.get(vault.message_name("inbox", row["msg_id"]))
                            if message and message.get("to_id") == instance_id and message.get("msg_id") == row["msg_id"]:
                                messages.append(message)
                    else:
                        message = json.loads(row["envelope"])
                        if message.get("kind") in CONTROL_KINDS and message.get("to_id") == instance_id:
                            messages.append(message)
                result = {"tasks": [], "envelopes": messages}
                if not control_only:
                    result["cards_pending"] = pending is not None
                if task:
                    relay = ensure_agent_identity(self._relay_dir)
                    result.update(relay_id=relay["instance_id"], relay_pubkey_hex=relay["pubkey_hex"])
                    result["tasks"] = [{**task, "sig": sign_identity_payload(task, data_dir=self._relay_dir)}]
                return result
            self._changed.wait(max(0, remaining))

    def _lease_renew(self, instance_id: str, data: dict) -> dict:
        task_id, epoch = data.get("task_id"), data.get("lease_epoch")
        if (set(data) - {"task_id", "lease_epoch", "instance_id"} or not valid_message_id(task_id)
                or type(epoch) is not int or epoch <= 0):
            raise _Rejected(400, "invalid_lease")
        with self._changed:
            tenant = self._tenant(instance_id)
            renewed = self._owners.renew_lease(tenant, task_id, epoch) if tenant else None
            if renewed is not None:
                self._presence.setdefault(instance_id, {})["renew_ts"] = time.time()
                self._wechat_presence.setdefault(instance_id, {})["renew_ts"] = time.time()
        if renewed is None:
            raise _Rejected(409, "lease_expired")
        return renewed

    def _reply(self, instance_id: str, data: dict) -> dict:
        task_id, text = data.get("task_id"), data.get("text")
        epoch = data.get("lease_epoch")
        if (set(data) - {"task_id", "text", "chunks", "images", "instance_id", "lease_epoch"}
                or not valid_message_id(task_id)
                or ("lease_epoch" in data and (type(epoch) is not int or epoch <= 0))):
            raise _Rejected(400, "invalid_reply")
        if "chunks" in data:
            chunks = validate_chunks(data["chunks"])
        elif isinstance(text, str) and text.strip() and len(text) <= TEXT_LIMIT:
            from core.render.wechat_fmt import chunk_wechat_text
            chunks = chunk_wechat_text(text)
        else:
            raise _Rejected(400, "invalid_reply")
        images = decode_images(data.get("images", []))
        with self._changed:
            tenant = self._tenant(instance_id)
            if not tenant:
                raise _Rejected(404, "task_unavailable")
            accepted, status = self._owners.take_reply_status(tenant, task_id, epoch)
            if not accepted:
                if status == "lease_expired" and self._owners.was_replied(tenant, task_id):
                    if epoch is not None:
                        return {"wecom_delivered": False, "deduplicated": True}
                    status = "task_unavailable"
                code = {"task_unavailable": 404, "slot_paused": 403}.get(status, 409)
                raise _Rejected(code, status)
        return {"wecom_delivered": self._deliver_to_tenant(tenant, chunks, images)}

    def _deliver_to_tenant(self, tenant: dict, chunks: list, images: list, files=(), *, report_preflight=False) -> bool:
        def current():
            target = self._tenant(tenant["instance_id"])
            if target and not target["paused"] and owner_binding(target) == owner_binding(tenant):
                return target
            return None

        return push_delivery(self.wecom, tenant, chunks, images, files=files, check=current,
                             report_preflight=report_preflight)

    def _push(self, tenant: dict, data: dict) -> dict:
        title, body = data.get("title", ""), data.get("body", "")
        late_id = data.get("late_task_id")
        if (set(data) - {"title", "body", "chunks", "image", "file", "instance_id", "late_task_id", "images"}
                or not isinstance(title, str) or not isinstance(body, str)
                or ("late_task_id" in data and not valid_message_id(late_id))
                or ("images" in data and (not late_id or "image" in data))):
            raise _Rejected(400, "invalid_tenant_push")
        if tenant["paused"]:
            raise _Rejected(403, "slot_paused")
        images = (decode_images(data["images"]) if "images" in data
                  else decode_images([data["image"]] if "image" in data else [], maximum=1))
        files = [decode_file(data["file"])] if "file" in data else []
        if "chunks" in data:
            chunks = validate_chunks(data["chunks"], maximum=16 if late_id else MAX_CHUNKS,
                                     allow_empty=bool(images or files))
        elif body.strip():
            from core.render.wechat_fmt import chunk_wechat_text
            chunks = chunk_wechat_text(f"【{title.strip()}】\n{body.strip()}" if title.strip() else body.strip())
            if len(chunks) > (16 if late_id else MAX_CHUNKS):
                raise _Rejected(413, "body_too_large")
        elif images or files:
            chunks = []
        else:
            raise _Rejected(400, "invalid_tenant_push")
        if late_id:
            # Older clients also post a supplement for a stale or already completed lease.
            with self._changed:
                active = self._owners.pending.get(late_id)
                if (active and active["deadline"] > time.time()) or self._owners.was_replied(tenant, late_id):
                    return {"pushed": False, "deduplicated": True}
            if not chunks:
                chunks = [_LATE_PUSH_PREFIX.rstrip()]
            elif not chunks[0].startswith(_LATE_PUSH_PREFIX):
                prefixed = _LATE_PUSH_PREFIX + chunks[0]
                first = trim_message(prefixed)
                remainder = prefixed[len(first):]
                chunks = [first, *([remainder] if remainder.strip() else []), *chunks[1:]]
        instance_id = tenant["instance_id"]
        with self._push_lock:
            if late_id and not self._late_push_dedup.claim(instance_id, late_id):
                return {"pushed": False, "deduplicated": True}
            now = time.monotonic()
            times = [ts for ts in self._push_times.get(instance_id, ()) if now - ts < 86400]
            if len(times) >= 48 or (len(times) >= 12 and now - times[-12] < 3600):
                if late_id:
                    self._late_push_dedup.discard(instance_id, late_id)
                raise _Rejected(429, "tenant_push_rate_limited")
            self._push_times[instance_id] = [*times, now]
        try:
            return {"pushed": self._deliver_to_tenant(tenant, chunks, images, files, report_preflight=not late_id)}
        except TokenUnavailable:
            return {"pushed": False, "not_submitted": True}

    def _ack(self, instance_id: str, data: dict) -> dict:
        msg_id = data.get("msg_id")
        if set(data) - {"msg_id", "instance_id"} or not valid_message_id(msg_id):
            raise _Rejected(400, "invalid_ack")
        with self._db(write=True) as conn:
            updated = conn.execute("UPDATE messages SET envelope=NULL WHERE msg_id=? AND receiver=? AND expires>?",
                                   (msg_id, instance_id, time.time())).rowcount
            if not updated:
                raise _Rejected(404, "message_unavailable")
        vault = self.vaults.for_identity(instance_id)
        vault.record(vault.message_name("inbox", msg_id)).unlink(missing_ok=True)
        return {}

    def _send(self, instance_id: str, pubkey: str, envelope: dict) -> dict:
        attachment = validate_envelope(envelope)
        if envelope["from_id"] != instance_id or not verify_envelope_signature(envelope, pubkey):
            raise _Rejected(403, "invalid_envelope_signature")
        msg_id, recipient, kind, reply_to = (envelope[key] for key in ("msg_id", "to_id", "kind", "reply_to"))
        control = kind in CONTROL_KINDS
        wire = canonical_json(envelope)
        digest = hashlib.sha256(wire).hexdigest()
        tenant = self._binding(recipient)
        registered = {record["instance_id"] for record in self._secondaries()} | {self._primary()}
        with self._db(write=True) as conn:
            existing = conn.execute("SELECT digest, wecom_delivered FROM messages WHERE msg_id=?", (msg_id,)).fetchone()
            if existing and existing["digest"] != digest:
                raise _Rejected(409, "message_id_conflict")
            if not existing:
                if not ((not control and {instance_id, recipient} <= registered) or conn.execute(
                    "SELECT 1 FROM pairs WHERE owner=? AND peer=?", (instance_id, recipient),
                ).fetchone()):
                    raise _Rejected(403, "recipient_not_paired")
                now = time.time()
                if reply_to and not conn.execute(
                    """UPDATE messages SET settled_by=? WHERE msg_id=? AND sender=? AND receiver=?
                       AND kind='CONSULT' AND settled_by IS NULL AND expires>?""",
                    (msg_id, reply_to, recipient, instance_id, now),
                ).rowcount:
                    raise _Rejected(409, "consult_unavailable")
                if not control:
                    vault = self.vaults.for_identity(recipient).create()
                    if vault.info()["status"] != "active":
                        raise _Rejected(403, "slot_paused")
                    vault.put(vault.message_name("inbox", msg_id), envelope)
                conn.execute("""INSERT INTO messages(msg_id,sender,sender_name,receiver,kind,expires,digest,envelope,wecom_binding)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                             (msg_id, instance_id, envelope["from_name"], recipient, kind,
                              now + CONTROL_TTL if control else min(now, envelope["ts"]) + ENVELOPE_TTL,
                              digest, wire.decode("utf-8") if control else "@vault",
                              owner_binding(tenant) if tenant and not control else None))
        if reply_to:
            try:
                self._owners.settled(instance_id, reply_to)
            except OSError:
                pass  # Poll checks the committed CONSULT settlement before leasing an owner task.
        if existing:
            delivered = existing["wecom_delivered"]
        else:
            with self._changed:
                self._changed.notify_all()
            if control:
                return {"msg_id": msg_id, "wecom_delivered": None}
            try:
                delivered = self._push_envelope(tenant, envelope, attachment) if tenant else None
            except (OSError, ValueError):
                delivered = False
            if delivered is not None:
                with self._db(write=True) as conn:
                    conn.execute("UPDATE messages SET wecom_delivered=? WHERE msg_id=?", (delivered, msg_id))
        return {"msg_id": msg_id, "wecom_delivered": bool(delivered) if delivered is not None else None}

    def _push_envelope(self, tenant: dict, envelope: dict, attachment: bytes | None) -> bool:
        current = self._binding(tenant["instance_id"])
        if not current or current.get("paused") or owner_binding(current) != owner_binding(tenant):
            return False
        text = diplomatic_badge(envelope)
        if envelope["kind"] == "CONSULT":
            text += "\n直接回复『回他：…』即可转达"
        text += f"\n{envelope['text']}"
        if attachment is None:
            return push_owner(self.wecom, current, text)
        outbox = self._owners.directory(current)
        outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=outbox) as directory:
            path = require_plain_path(Path(directory) / envelope["attachment"]["filename"])
            path.write_bytes(attachment)
            return push_owner(self.wecom, current, text, path)

    def _owner_intent(self, tenant: dict, info: dict) -> str:
        content = info.get("Content", "") if info.get("MsgType", "").lower() == "text" else ""
        intent = parse_diplomatic_reply(extract_trusted_header(content))
        if not intent:
            return ""
        target, text = intent
        with self._db() as conn:
            candidates = conn.execute("""SELECT m.msg_id, m.sender, m.sender_name, m.expires, p.card
                FROM messages m LEFT JOIN pairs p ON p.owner=m.receiver AND p.peer=m.sender
                WHERE receiver=? AND kind='CONSULT' AND settled_by IS NULL AND expires>? AND wecom_binding=?
                ORDER BY m.rowid DESC""", (tenant["instance_id"], time.time(), owner_binding(tenant))).fetchall()
        if target:
            candidates = [row for row in candidates if matches_diplomatic_target(
                target, row["sender"], row["sender"][-7:], row["sender_name"], json.loads(row["card"] or "{}").get("owner_alias", "")
            )]
            if len({row["sender"] for row in candidates}) > 1:
                candidates = []
        if candidates and len(text) <= TEXT_LIMIT:
            self._owners.enqueue(tenant, info, {**dict(candidates[0]), "owner_text": text})
            return "queued"
        return "unavailable"

    def intercept_primary(self, info: dict) -> bool:
        if info.get("MsgType", "").lower() != "text" or not parse_diplomatic_reply(extract_trusted_header(info.get("Content", ""))):
            return False
        try:
            self._ensure()
            instance_id = self._primary()
            tenant = self._binding(instance_id) if instance_id else None
            return bool(tenant and info.get("FromUserName") == tenant["owner_userid"]
                        and info.get("AgentID") == tenant["wecom_agent_id"]
                        and info.get("ToUserName", tenant["wecom_corp_id"]) == tenant["wecom_corp_id"]
                        and self._owner_intent(tenant, info) == "queued")
        except (OSError, sqlite3.Error, ValueError):
            return False

    def _callback(self, handler, method: str, path: str) -> None:
        slot = path.removeprefix(_WECOM)
        try:
            tenant = next((record for record in self._secondaries() if valid_tenant_slot(slot)
                           and record["slot"] == slot), None)
            if not tenant or method not in {"GET", "POST"}:
                raise ValueError("Unknown tenant slot")
            query = urllib.parse.urlsplit(handler.path).query
            info = decode_callback(tenant, method, query, _body(handler, _CALLBACK_LIMIT) if method == "POST" else b"")
        except (_Rejected, ET.ParseError, TypeError, ValueError):
            handler._send_text(403, "forbidden")
            return
        if method == "GET":
            handler._send_text(200, info)
            return
        task_id = None
        intent = ""
        if info.get("MsgType", "").lower() in OWNER_TYPES:
            self._ensure()
            with self._changed:
                current = self._tenant(tenant["instance_id"])
                if current and owner_binding(current) == owner_binding(tenant):
                    tenant = current
                    if tenant["paused"]:
                        intent = "paused"
                    else:
                        intent = self._owner_intent(tenant, info)
                        if not intent:
                            task_id = self._owners.enqueue(tenant, info)
        try:
            handler._send_text(200, "success")
        finally:
            self._owners.start_media(task_id)
        if intent == "paused":
            push_owner(self.wecom, tenant, SLOT_PAUSED_NOTICE)
        if intent == "unavailable":
            threading.Thread(target=push_owner, args=(self.wecom, tenant, "没有唯一可回复的协商，请核对对方名称。"),
                             daemon=True).start()

    def _legacy_tls(self, handler, operation, data):
        """Temporary overlap for signed V1 clients. Never create a binding or accept a state upload."""
        if operation not in {"inbox", "ack", "send", "presence", "poll", "reply", "lease_renew",
                             "register-self", "pair/status"}:
            return False
        if not isinstance(getattr(handler, "connection", None), ssl.SSLSocket) or "v" in data:
            return False
        # In V1 only a peer-signed PING/PONG has an inner box. _send validates its
        # exact schema, signature and active pairing. Never reinterpret a V2 wrapper.
        if "box" in data and not (operation == "send" and data.get("kind") in CONTROL_KINDS):
            return False
        # 1.0.1 posts its signed card before every poll and may acknowledge received cards.
        if operation == "pair/status" and (not isinstance(data.get("card"), dict)
                                           or data.keys() - {"card", "include_seen", "received"}):
            return False
        until = self.env.get("JARVIS_V1_TLS_UNTIL", "")
        return bool(isinstance(until, str) and re.fullmatch("[0-9]{10}", until) and time.time() < int(until))

    def dispatch(self, handler, method: str, path: str) -> bool:
        route = path.split("?", 1)[0].rstrip("/")
        if route.startswith(_WECOM):
            try:
                self._callback(handler, method, route)
            except (OSError, sqlite3.Error):
                handler._send_text(503, "temporarily_unavailable")
            return True
        if route == secure_relay.HELLO:
            if method != "POST":
                handler._send_json(405, {"ok": False, "error": "method_not_allowed"})
                return True
            try:
                if _body(handler, 32) != b"{}":
                    raise _Rejected(400, "invalid_handshake")
                self._ensure()
                handler._send_json(200, {"ok": True, "v": secure_relay.VERSION, "public": self._box_public})
            except _Rejected as exc:
                handler._send_json(exc.status, {"ok": False, "error": exc.error})
            except (ValueError, OSError, sqlite3.Error):
                handler._send_json(503, {"ok": False, "error": "unavailable"})
            return True
        tenant_routes = {"poll", "reply", "push", "presence", "lease_renew", "self-offline", "reminders"} | _OUTBOX
        diplomat_routes = {"inbox", "ack", "send", "register-self", "presence", "admin/slots", "primary/state-sync",
                           "primary/cloud-brain", "primary/notify", "primary/vault", "primary/context",
                           "pair/create", "pair/claim", "pair/status", "pair/remove"} | _TENANT_MANAGEMENT
        if route not in ({_TENANT + op for op in tenant_routes} | {_DIPLOMAT + op for op in diplomat_routes}):
            return False
        operation = route.removeprefix(_DIPLOMAT).removeprefix(_TENANT)
        try:
            if method != "POST" and not (method == "GET" and operation == "pair/status"):
                raise _Rejected(405, "method_not_allowed")
            limits = {"send": _SEND_LIMIT, "primary/state-sync": 512 * 1024, "primary/notify": MAX_BODY_BYTES,
                      "reply": MAX_BODY_BYTES, "push": MAX_BODY_BYTES, "outbox/upsert": MAX_BODY_BYTES}
            limit = 256 * 1024 if operation == "reminders" else limits.get(operation, 64 * 1024)
            raw = _body(handler, 4 * ((limit + 2) // 3) + 1024)
            try:
                data = json.loads(raw.decode("utf-8") if raw else "{}", object_pairs_hook=_object)
            except (ValueError, RecursionError):
                if operation == "push" and len(raw) > 16 * 1024:
                    raise _Rejected(413, "body_too_large") from None
                raise
            if not isinstance(data, dict):
                raise _Rejected(400, "invalid_json_body")
            legacy = data.get("v") != secure_relay.VERSION or "box" not in data
            if legacy:
                if method != "POST" or not self._legacy_tls(handler, operation, data):
                    raise _Rejected(426, secure_relay.UPGRADE)
                self._ensure()
            else:
                if operation != "push":
                    self._ensure()
                elif not hasattr(self, "_box_private"):
                    with self._init_lock:
                        self._box_private, self._box_public = load_relay_box_key(self.data_dir)
                data, reply_key = secure_relay.open_request(
                    self._box_private, handler.path, handler.headers.get("X-Jarvis-Id", ""), data,
                )
            size = len(canonical_json(data))
            if size > limit or (operation == "push" and size > 16 * 1024
                                and not data.keys() & {"chunks", "image", "images", "file"}):
                raise _Rejected(413, "body_too_large")
            try:
                instance_id, key, card = self._authenticate(handler, method, operation, data, raw, legacy=legacy)
            except _Rejected as exc:
                if operation == "primary/cloud-brain" and exc.status == 403:
                    raise _Rejected(403, _CLOUD_BRAIN_FORBIDDEN) from None
                if operation.startswith("primary/") and exc.status == 403:
                    raise _Rejected(403, "primary_only") from None
                raise
            if route.startswith(_TENANT):
                tenant = self._binding(instance_id) if operation in _OUTBOX else self._tenant(instance_id)
                if tenant is None or (operation == "self-offline" and tenant["pubkey_hex"] != key):
                    raise _Rejected(403, "tenant_required")
            if operation == "reminders":
                if legacy or tenant["paused"] or tenant["pubkey_hex"] != key:
                    raise _Rejected(403, "active_member_required")
                from scripts.cloud_member_alarms import exchange
                result = exchange(self.vaults.for_identity(instance_id), tenant, data)
            elif operation in _OUTBOX:
                self._outbox.start()
                action = {"outbox/upsert": self._outbox.upsert, "outbox/cancel": self._outbox.cancel,
                          "outbox/receipts": self._outbox.receipts}[operation]
                result = action(tenant, data)
            elif operation in {"poll", "inbox"}:
                result = self._poll(instance_id, data, wechat=operation == "poll")
            elif operation == "presence":
                result = self._peer_presence(instance_id, data)
            elif operation == "reply":
                result = self._reply(instance_id, data)
            elif operation == "lease_renew":
                result = self._lease_renew(instance_id, data)
            elif operation == "self-offline":
                result = self._self_offline(tenant, data)
            elif operation == "admin/slots":
                result = self._admin_slots(instance_id, data)
            elif operation == "primary/cloud-brain":
                result = self._cloud_brain(instance_id, data)
            elif operation == "primary/notify":
                from scripts.cloud_primary_notify import notify_primary

                result = notify_primary(self, instance_id, key, data)
            elif operation.startswith("primary/"):
                result = self._private_state(operation, instance_id, data)
            elif operation == "push":
                result = self._push(tenant, data)
            elif operation == "ack":
                result = self._ack(instance_id, data)
            elif operation == "send":
                result = self._send(instance_id, key, data)
            elif operation == "register-self":
                if legacy:
                    # Already authenticated against the stored key. Never rotate the old binding here.
                    role = "primary" if self._primary() == instance_id else "tenant" if self._tenant(instance_id) else "peer"
                    result = {"card": card, "role": role, "relay_box_pubkey_hex": self._box_public}
                else:
                    result = self._register(handler, instance_id, card, data.get("device_fp"))
            elif operation in _TENANT_MANAGEMENT:
                result = self._manage_tenant(operation, instance_id, data)
            else:
                result = self._pair(handler, operation, instance_id, card, data)
            response = {"ok": True, **result}
            handler._send_json(200, response if legacy else secure_relay.seal_reply(reply_key, raw, response))
        except _Rejected as exc:
            handler._send_json(exc.status, {"ok": False, "error": exc.error})
        except OutboxRejected as exc:
            handler._send_json(exc.status, {"ok": False, "error": str(exc)})
        except WeComSetupError as exc:
            handler._send_json(400, {"ok": False, "error": str(exc)})
        except (ValueError, TypeError, RecursionError):
            handler._send_json(400, {"ok": False, "error": "invalid_request"})
        except (OSError, sqlite3.Error):
            handler._send_json(503, {"ok": False, "error": "temporarily_unavailable"})
        return True
