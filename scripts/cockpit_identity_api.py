"""Local, authenticated identity and peer settings actions."""

from __future__ import annotations

import base64
import dataclasses
import os
import re
import secrets
import string
import sys
from collections.abc import Mapping
from typing import Any

from app.peer_bridge import PeerRelayClient, PeerRelayError, probe_peer_status
from core.identity import (
    ensure_agent_identity, get_identity_data_dir, list_peers, remove_peer, update_agent_profile, validate_display_text,
)
from core.peer_crypto import seal_for_relay, tenant_credentials_aad, tenant_self_offline_aad
from core.peer_protocol import tenant_slot_for_instance, valid_tenant_slot
from core.peer_settings import get_relay_settings, host_handoff_enabled, normalize_relay_url, save_relay_settings, set_host_handoff
from core.peer_settings import member_timer_grant
from scripts.cockpit_vault_api import VAULT_ROUTE, vault_request

_SLOTS_LIST = "/api/identity/slots/list"
_RELAY_PIN = "/api/identity/relay-pin"
_SLOTS_POLICY = "/api/identity/slots/policy"
_HOST_STANDBY = "/api/identity/slots/standby"
_HOST_HANDOFF = "/api/identity/slots/handoff"
_SELF_OFFLINE_STATUS = "/api/identity/self-offline/status"
_SELF_OFFLINE_SAVE = "/api/identity/self-offline/save"
_RELAY_SLOTS = "/api/diplomat/admin/slots"
_RELAY_SELF_OFFLINE = "/api/tenant/self-offline"
_OFFLINE_FIELDS = ("offline_api_key", "offline_base_url", "offline_model")
_OFFLINE_STATUS_FIELDS = ("slot", "paused", "daily_offline_limit", "shared_offline", "has_offline_api_key",
                          "standby_ready", "standby_enabled", "desktop_online", "group_kind", "role",
                          "offline_base_url", "offline_model")

_TENANT_ROUTES = {"/api/identity/tenant/" + action for action in ("prepare", "upsert", "test-push")}
_ROUTES = {
    ("POST", _RELAY_PIN),
    ("POST", _HOST_HANDOFF),
    ("POST", VAULT_ROUTE),
    *(("POST", path) for path in (_SLOTS_LIST, _SLOTS_POLICY, _HOST_STANDBY, _SELF_OFFLINE_STATUS, _SELF_OFFLINE_SAVE)),
    *(("POST", path) for path in _TENANT_ROUTES),
    ("POST", "/api/identity/peer/ping"),
    ("GET", "/api/identity/state"), ("POST", "/api/identity"), ("POST", "/api/identity/save"), ("POST", "/api/identity/peer/remove"),
    ("POST", "/api/identity/pair/create"), ("POST", "/api/identity/pair/claim"), ("POST", "/api/identity/pair/status"),
}


def notify_hud_identity_changed(data_dir=None, *, action: str = "RELOAD_IDENTITY", reload_theme: bool = False) -> bool:
    if os.environ.get("JARVIS_TEST_MODE") == "1" or get_identity_data_dir(data_dir) != get_identity_data_dir():
        return False
    try:
        from core.ipc_bus import IpcBusClient

        request = {"action": action, "reload_theme": True} if reload_theme else {"action": action}
        reply = IpcBusClient().call("hud.control", request, timeout=0.4)
        return bool(reply and reply.get("ok"))
    except Exception:
        return False


def ensure_hud_for_bridge(data_dir=None) -> bool:
    notified = notify_hud_identity_changed(data_dir)
    if (notified or "unittest" in sys.modules or os.environ.get("JARVIS_TEST_MODE") == "1"
            or os.environ.get("JARVIS_DISABLE_AUTO_HUD_SPAWN") == "1"
            or get_identity_data_dir(data_dir) != get_identity_data_dir()):
        return notified

    from jarvis_ctl import spawn_detached_hud

    spawn_detached_hud(hidden=True)
    return False


def identity_state(data_dir, *, env_path=None) -> dict:
    identity = ensure_agent_identity(data_dir)
    relay_url, bridge = get_relay_settings(data_dir, env_path=env_path)
    fields = ("instance_id", "short_id", "pubkey_hex", "agent_name", "owner_title")
    return {**{key: identity[key] for key in fields}, "relay_url": relay_url, "tenant_bridge_enabled": bridge,
            "member_timers": bridge and member_timer_grant(data_dir, relay_url), "peers": list_peers(data_dir)}


def _save_identity(body: dict, data_dir, env_path) -> dict:
    old_url, old_bridge = get_relay_settings(data_dir, env_path=env_path)
    relay = normalize_relay_url(body.get("relay_url", old_url))
    bridge = body.get("tenant_bridge_enabled", old_bridge)
    timers = body.get("member_timers")
    if "member_timers" in body and type(timers) is not bool:
        raise ValueError("Invalid timer setting")
    if timers and (relay != old_url or not bridge):
        raise ValueError("请先保存成员微信桥接并核验中继，再启用定时提醒托管。")
    if timers and not member_timer_grant(data_dir, relay):
        from core.schedule.member_timers import check_capability
        check_capability(data_dir, PeerRelayClient(relay, data_dir=data_dir, env_path=env_path))
    if type(bridge) is not bool:
        raise ValueError("Tenant bridge setting must be a boolean")
    if "user_title" in body and "owner_title" not in body:
        body = {**body, "owner_title": body["user_title"]}
    profile = {key: validate_display_text(body[key], length) for key, length in (("agent_name", 24), ("owner_title", 16))
               if key in body}
    if profile:
        update_agent_profile(**profile, data_dir=data_dir)
    if (relay, bridge) != (old_url, old_bridge) or timers is not None:
        save_relay_settings(relay, bridge, data_dir=data_dir, timers=timers)
    if profile and relay:
        try:
            PeerRelayClient(relay, data_dir=data_dir, env_path=env_path).register_self()
        except PeerRelayError:
            pass
    notify = ensure_hud_for_bridge if bridge or relay else notify_hud_identity_changed
    return {"state": identity_state(data_dir, env_path=env_path), "hud_notified": notify(data_dir)}


def generate_wecom_callback_credentials() -> dict[str, str]:
    alphabet = string.ascii_letters + string.digits
    return {"wecom_token": "".join(secrets.choice(alphabet) for _ in range(24)),
            "wecom_aes_key": base64.b64encode(os.urandom(32)).decode("ascii").rstrip("=")}


def _tenant_wizard(path: str, body: dict, data_dir, env_path) -> dict:
    peer = next((item for item in list_peers(data_dir) if item["instance_id"] == body.get("instance_id")), None)
    if peer is None:
        raise ValueError("请先选择已配对的成员。")
    client = PeerRelayClient(data_dir=data_dir, env_path=env_path)
    prepare = path.endswith("/prepare")
    if prepare:
        client.register_self()
    elif body.get("relay_url") != client.url:
        raise ValueError("中继地址已变更。请重新选择管家并复制新的回调 URL。")
    info = client.post("/api/diplomat/tenant/info", {}, timeout=10)
    relay_key = client.pin_box_key(info.get("relay_box_pubkey_hex"))
    instance_id = peer["instance_id"]
    if not isinstance(info.get("tenants"), list):
        raise PeerRelayError(0, "中继返回的成员列表无效。")
    slot = tenant_slot_for_instance(instance_id, info["tenants"])
    callback_url = f"{client.url}/wecom/tenant/{slot}"
    if prepare:
        return {"slot": slot, "relay_url": client.url, "callback_url": callback_url,
                "default_corp_id": info.get("default_corp_id") is True, **generate_wecom_callback_credentials()}
    if body.get("slot") != slot:
        raise ValueError("回调路径已变更。请重新选择管家并复制更新后的 URL。")
    if path.endswith("/test-push"):
        return client.post("/api/diplomat/tenant/test-push", {"instance_id": instance_id, "slot": slot}, timeout=20)
    fields = ("wecom_corp_id", "wecom_agent_id", "wecom_secret", "wecom_token", "wecom_aes_key", "owner_userid")
    credentials = {field: body.get(field, "") for field in fields}
    if any(not isinstance(value, str) or len(value) > 512 for value in credentials.values()):
        raise ValueError("请核对企业微信配置字段。")
    primary = ensure_agent_identity(data_dir)["instance_id"]
    peer_key = peer["pubkey_hex"]
    sealed = seal_for_relay(relay_key, credentials, aad=tenant_credentials_aad(primary, instance_id, peer_key))
    saved = client.post("/api/diplomat/tenant/upsert",
                        {"instance_id": instance_id, "pubkey_hex": peer_key, "agent_name": peer["agent_name"],
                         "slot": slot, "sealed_credentials": sealed}, timeout=25)
    if (saved.get("slot") != slot or not isinstance(saved.get("owner_userid"), str)
            or saved.get("callback_path") != f"/wecom/tenant/{slot}"):
        raise PeerRelayError(0, "中继返回的绑定结果无效。请核对回调路径后重试。")
    return {**saved, "callback_url": callback_url}


def _slots(path: str, body: dict, data_dir, env_path) -> dict:
    if path == _HOST_HANDOFF:
        if set(body) != {"enabled", "url"} or type(body["enabled"]) is not bool:
            raise ValueError("Invalid handoff switch")
        client = PeerRelayClient(data_dir=data_dir, env_path=env_path)
        if client.url != body["url"]:
            raise ValueError("中继已变更，请刷新页面。")
        if body["enabled"]:
            from core.state_sync import _local_only
            if _local_only(data_dir):
                raise ValueError("本机已禁止云端同步。")
            if client.post(_RELAY_SLOTS, {"action": "list"}, timeout=10).get("caller_role") != "founder":
                raise ValueError("仅主管可配置主应用托管。")
            client.post("/api/tenant/outbox/receipts", {}, timeout=10)
        set_host_handoff(data_dir, client.url, body["enabled"], env_path=env_path)
        return {"handoff": body["enabled"]}
    if path == _HOST_STANDBY:
        if set(body) != {"enabled"} or type(body["enabled"]) is not bool:
            raise ValueError("Invalid standby switch")
        client = PeerRelayClient(data_dir=data_dir, env_path=env_path)
        result = client.post("/api/diplomat/primary/cloud-brain", {"action": "toggle", **body}, timeout=10)
        return {"standby_enabled": result["standby_enabled"]}
    if path == _SLOTS_LIST:
        hidden = {"is_host": False, "slots": []}
        if not get_relay_settings(data_dir, env_path=env_path)[0]:
            return hidden
        client = PeerRelayClient(data_dir=data_dir, env_path=env_path)
        try:
            result = client.post(_RELAY_SLOTS, {"action": "list"}, timeout=10)
        except PeerRelayError as exc:
            if exc.status == 403:
                return hidden
            raise
        health = {}
        if result.get("group_kind") == "development" and isinstance(result.get("health"), dict):
            counts = {k: result["health"].get(k) for k in ("queued", "accepted", "unconfirmed")}
            if all(type(v) is int and v >= 0 for v in counts.values()):
                health["health"] = counts
        if result.get("caller_role") == "codev" and health:
            return {**hidden, **health}
        if result.get("caller_role") != "founder":
            return hidden
        from core.theme import is_creator_active
        extra = ("standby_enabled", "standby_ready", "sharing_ready", "group_kind")
        return {"is_host": True, "creator": is_creator_active(), **health, "slots": result.get("slots", []),
                "handoff": host_handoff_enabled(data_dir, client.url),
                **{k: result[k] for k in extra if k in result}}

    if (body.keys() - {"slot", "paused", "daily_offline_limit", "shared_offline", "binding_id", "role"}
            or not valid_tenant_slot(body.get("slot"))):
        raise ValueError("Invalid slot policy")
    if "binding_id" in body and not re.fullmatch("[0-9a-f]{32}", str(body["binding_id"])):
        raise ValueError("Invalid member binding")
    if "shared_offline" in body and (type(body["shared_offline"]) is not bool or "binding_id" not in body):
        raise ValueError("Choose one member before sharing")
    if "paused" in body and type(body["paused"]) is not bool:
        raise ValueError("Paused must be a boolean")
    if "daily_offline_limit" in body:
        limit = body["daily_offline_limit"]
        if type(limit) is not int or not 0 <= limit <= 500:
            raise ValueError("Daily offline limit must be an integer between 0 and 500")
    if bool(body.get("daily_offline_limit")) != (body.get("shared_offline") is True):
        raise ValueError("Positive quota requires explicit sharing")
    client = PeerRelayClient(data_dir=data_dir, env_path=env_path)
    if "role" in body:
        if set(body) != {"slot", "role", "binding_id"} or body["role"] not in ("codev", "member"):
            raise ValueError("Invalid collaboration role")
        if client.post(_RELAY_SLOTS, {"action": "list"}, timeout=10).get("group_kind") != "development":
            raise ValueError("仅开发组支持共享汇总。")
    return client.post(_RELAY_SLOTS, {"action": "set_policy", **body}, timeout=10)


def _self_offline(path: str, body: dict, data_dir, env_path) -> dict:
    client = PeerRelayClient(data_dir=data_dir, env_path=env_path)
    if path == _SELF_OFFLINE_STATUS:
        try:
            result = client.post(_RELAY_SELF_OFFLINE, {"action": "status"}, timeout=10)
        except PeerRelayError as exc:
            if exc.status == 403:
                return {"bound": False}
            raise
        if "relay_box_pubkey_hex" in result:
            client.pin_box_key(result["relay_box_pubkey_hex"])
    elif body.keys() == {"enabled"} and type(body["enabled"]) is bool:
        result = client.post(_RELAY_SELF_OFFLINE, {"action": "toggle", **body}, timeout=10)
    elif body.get("clear") is True and body.keys() == {"clear"}:
        result = client.post(_RELAY_SELF_OFFLINE, {"action": "clear"}, timeout=10)
    else:
        payload = {field: body.get(field, "") for field in _OFFLINE_FIELDS}
        if body.keys() - payload.keys() or any(not isinstance(value, str) for value in payload.values()):
            raise ValueError("Invalid offline API settings")
        identity = ensure_agent_identity(data_dir)
        status = client.post(_RELAY_SELF_OFFLINE, {"action": "status"}, timeout=10)
        relay_key = client.pin_box_key(status.get("relay_box_pubkey_hex"))
        aad = tenant_self_offline_aad(identity["instance_id"], identity["pubkey_hex"])
        sealed = seal_for_relay(relay_key, payload, aad=aad)
        result = client.post(_RELAY_SELF_OFFLINE, {"action": "set", "sealed_offline": sealed}, timeout=10)
    fields = _OFFLINE_STATUS_FIELDS if path == _SELF_OFFLINE_STATUS else (*_OFFLINE_STATUS_FIELDS, "relay_box_pubkey_hex")
    return {"bound": True, **{field: result[field] for field in fields if field in result}}


def _relay_pin(body, data_dir, env_path):
    """Inspect or set a local trust anchor. Never discover keys from an untrusted endpoint."""
    from core.peer_crypto import normalize_relay_box_public_key
    from core.peer_settings import pin_relay_box_key
    from core.secure_relay import pinned_key

    fields = {"action", "relay_url"}
    importing = body.get("action") == "pin"
    if importing:
        fields.update(("verified_public", "confirm"))
    if (body.keys() != fields or body.get("action") not in ("status", "pin")
            or (importing and body["confirm"] is not True)):
        return 400, {"ok": False, "error": "invalid_request"}
    try:
        url = get_relay_settings(data_dir, env_path=env_path)[0]
        if not url or body["relay_url"] != url:
            return 409, {"ok": False, "error": "address_changed"}
        public = pinned_key(url, data_dir)
        if importing:
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

            if public:
                return 409, {"ok": False, "error": "already_pinned"}
            verified = normalize_relay_box_public_key(body["verified_public"])
            # Reject low-order keys before recording an immutable pin.
            X25519PrivateKey.generate().exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(verified)))
            public = pin_relay_box_key(url, verified, data_dir=data_dir, require_current=True, env_path=env_path)
            notify_hud_identity_changed(data_dir)
        return 200, {"ok": True, "relay_url": url, "public": public}
    except (ValueError, TypeError, OSError, AttributeError):
        return 400, {"ok": False, "error": "invalid_pin"}


def handle_identity_api(request, path: str) -> bool:
    method = request.command
    if (method, path) not in _ROUTES:
        return False
    if not request._check_host_and_origin(require_csrf_header=True):
        return True
    protected = (VAULT_ROUTE, _RELAY_PIN, _SLOTS_LIST, _SLOTS_POLICY, _SELF_OFFLINE_STATUS, _SELF_OFFLINE_SAVE)
    if (path in protected or request.server.auth.is_initialized()) and not request._require_unlocked():
        return True
    request.server.touch_activity(clear_window_closed=True)
    data_dir, env_path = request.server.effective_data_dir, request.server.env_path
    body = request._read_json_body() if method == "POST" else {}
    if body is None:
        return True
    if path == VAULT_ROUTE:
        request._send_json(*vault_request(body, data_dir))
        return True
    if path == _RELAY_PIN:
        request._send_json(*_relay_pin(body, data_dir, env_path))
        return True
    try:
        if method == "GET":
            result = {"state": identity_state(data_dir, env_path=env_path)}
        elif path in (_SLOTS_LIST, _SLOTS_POLICY, _HOST_STANDBY, _HOST_HANDOFF):
            result = _slots(path, body, data_dir, env_path)
        elif path in (_SELF_OFFLINE_STATUS, _SELF_OFFLINE_SAVE):
            result = _self_offline(path, body, data_dir, env_path)
        elif path in ("/api/identity", "/api/identity/save"):
            if path == "/api/identity" and body.get("action") != "save_profile":
                raise ValueError("Unknown identity action")
            result = _save_identity(body, data_dir, env_path)
        elif path in _TENANT_ROUTES:
            result = _tenant_wizard(path, body, data_dir, env_path)
        elif path == "/api/identity/peer/ping":
            result = probe_peer_status(body.get("instance_id") or body.get("peer") or "", handshake=True,
                                       data_dir=data_dir, env_path=env_path)
        elif path.endswith("/remove"):
            instance_id = body.get("instance_id")
            if not isinstance(instance_id, str):
                raise ValueError("Expected a peer instance ID")
            removed = remove_peer(instance_id, data_dir=data_dir)
            try:
                PeerRelayClient(data_dir=data_dir, env_path=env_path).pair_remove(instance_id)
            except PeerRelayError:
                pass
            result = {"removed": removed, "peers": list_peers(data_dir)}
        else:
            client = PeerRelayClient(data_dir=data_dir, env_path=env_path)
            owner_alias = body.get("owner_alias", "")
            if path.endswith("/create"):
                result = client.pair_create(owner_alias)
            elif path.endswith("/claim"):
                code = body.get("code", "")
                if not isinstance(code, str):
                    raise ValueError("Expected a six-digit pairing code")
                result = {"peer": client.pair_claim(code, owner_alias), "peers": list_peers(data_dir)}
            else:
                client.sync_paired_cards()
                result = {"peers": list_peers(data_dir)}
        request._send_json(200, {**result, "ok": True})
    except PeerRelayError as exc:
        status = exc.status if 400 <= exc.status <= 499 else 502
        request._send_json(status, {"ok": False, "error": str(exc)})
    except (ValueError, OSError) as exc:
        request._send_json(400, {"ok": False, "error": str(exc)})
    return True


def to_plain_dict(obj: Any) -> dict[str, Any]:
    """将 dict / dataclass / NamedTuple / 自定义对象安全转换为普通字典。"""
    if isinstance(obj, Mapping):
        return dict(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        res = obj.to_dict()
        if isinstance(res, Mapping):
            return dict(res)
    if hasattr(obj, "_asdict") and callable(obj._asdict):
        res = obj._asdict()
        if isinstance(res, Mapping):
            return dict(res)
    return {}


def lineage_status_payload(lineage, mem_overview) -> tuple[int, dict[str, Any]]:
    if lineage is None:
        payload: dict[str, Any] = {
            "ok": True,
            "available": False,
            "enrolled": False,
            "verified": False,
            "status_label": "未绑定动态口令验证器",
        }
        if mem_overview is not None:
            payload["memory_tree"] = mem_overview
        return 200, payload

    try:
        raw = lineage.get_lineage_status()
        data = to_plain_dict(raw)
        intact = bool(data.get("genesis_intact", True))
        enrolled = bool(
            data.get(
                "totp_bound",
                data.get(
                    "enrolled",
                    data.get("totp_enrolled", data.get("bound", data.get("is_enrolled", False))),
                ),
            )
        )
        verified = bool(data.get("creator_verified", data.get("verified", False)))
        if not intact:
            default_lbl = str(data.get("lineage_label") or "独立衍生分支（非原始签名）")
        elif verified:
            default_lbl = "已绑定动态口令验证器 · 当前会话已校验"
        elif enrolled:
            default_lbl = "已绑定动态口令验证器"
        else:
            default_lbl = "未绑定动态口令验证器"
        out: dict[str, Any] = {
            **data,
            "ok": bool(data.get("ok", True)),
            "available": True,
            "genesis_intact": intact,
            "enrolled": enrolled,
            "verified": verified,
            "requires_root_seal": not enrolled,
            "status_label": str(data.get("status_label") or default_lbl),
        }
        if not enrolled and hasattr(lineage, "issue_enrollment_challenge"):
            out["enroll_challenge"] = lineage.issue_enrollment_challenge()
        if mem_overview is not None:
            out["memory_tree"] = mem_overview
        return 200, out
    except Exception as exc:
        return 500, {"ok": False, "error": f"读取身份校验状态异常：{exc}"}
