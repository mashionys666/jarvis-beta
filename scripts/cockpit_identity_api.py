"""Local, authenticated identity and peer settings actions."""

from __future__ import annotations

import dataclasses
import os
import sys
from collections.abc import Mapping
from typing import Any

from app.peer_bridge import PeerRelayClient, PeerRelayError
from core.identity import (
    ensure_agent_identity, get_identity_data_dir, list_peers, remove_peer, update_agent_profile, validate_display_text,
)
from core.peer_settings import get_relay_settings, normalize_relay_url, save_relay_settings

_ROUTES = {
    ("GET", "/api/identity/state"), ("POST", "/api/identity"), ("POST", "/api/identity/save"), ("POST", "/api/identity/peer/remove"),
    ("POST", "/api/identity/pair/create"), ("POST", "/api/identity/pair/claim"), ("POST", "/api/identity/pair/status"),
}


def notify_hud_identity_changed(data_dir=None, *, action: str = "RELOAD_IDENTITY") -> bool:
    if os.environ.get("JARVIS_TEST_MODE") == "1" or get_identity_data_dir(data_dir) != get_identity_data_dir():
        return False
    try:
        from core.ipc_bus import IpcBusClient

        reply = IpcBusClient().call("hud.control", {"action": action}, timeout=0.4)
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
            "peers": list_peers(data_dir)}


def _save_identity(body: dict, data_dir, env_path) -> dict:
    old_url, old_bridge = get_relay_settings(data_dir, env_path=env_path)
    relay = normalize_relay_url(body.get("relay_url", old_url))
    bridge = body.get("tenant_bridge_enabled", old_bridge)
    if type(bridge) is not bool:
        raise ValueError("Tenant bridge setting must be a boolean")
    if "user_title" in body and "owner_title" not in body:
        body = {**body, "owner_title": body["user_title"]}
    profile = {key: validate_display_text(body[key], length) for key, length in (("agent_name", 24), ("owner_title", 16))
               if key in body}
    if profile:
        update_agent_profile(**profile, data_dir=data_dir)
    if (relay, bridge) != (old_url, old_bridge):
        save_relay_settings(relay, bridge, data_dir=data_dir)
    notify = ensure_hud_for_bridge if bridge or relay else notify_hud_identity_changed
    return {"state": identity_state(data_dir, env_path=env_path), "hud_notified": notify(data_dir)}


def handle_identity_api(request, path: str) -> bool:
    method = request.command
    if (method, path) not in _ROUTES:
        return False
    if not request._check_host_and_origin(require_csrf_header=True):
        return True
    if request.server.auth.is_initialized() and not request._require_unlocked():
        return True
    request.server.touch_activity(clear_window_closed=True)
    data_dir, env_path = request.server.effective_data_dir, request.server.env_path
    body = request._read_json_body() if method == "POST" else {}
    if body is None:
        return True
    try:
        if method == "GET":
            result = {"state": identity_state(data_dir, env_path=env_path)}
        elif path == "/api/identity" or path.endswith("/save"):
            if path == "/api/identity" and body.get("action") != "save_profile":
                raise ValueError("Unknown identity action")
            result = _save_identity(body, data_dir, env_path)
        elif path.endswith("/remove"):
            instance_id = body.get("instance_id")
            if not isinstance(instance_id, str):
                raise ValueError("Expected a peer instance ID")
            result = {"removed": remove_peer(instance_id, data_dir=data_dir), "peers": list_peers(data_dir)}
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
