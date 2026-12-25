"""Signed relay transport shared by scheduled work and interactive clients."""
from __future__ import annotations

import json
import ssl
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from core import secure_relay
from core.device_anchor import compute_device_fingerprint_hex
from core.identity import (
    PeerRevokedError, get_agent_profile, get_identity_data_dir, is_peers_synced, list_peers, mark_peers_synced,
    sign_peer_http_request, upsert_peer,
)
from core.peer_protocol import make_peer_card, verify_peer_card
from core.peer_settings import get_relay_settings, normalize_relay_url, pin_relay_box_key, remember_name_registration

_RESPONSE_LIMIT = 72 * 1024 * 1024
_CONNECT_HINT = "无法连接中继服务器，请检查地址端口（如 :18443）与网络连通性。"
_FORBIDDEN_HINT = "中继拒绝访问（HTTP 403）。请核对 relay_url，并同步本机与服务器时钟，确保相差不超过 2 分钟。"


def _tls_hint(url: str) -> str:
    if urlsplit(url).port == 18443:
        return "中继端口未开启 HTTPS，请核实服务端配置，首次连接请使用 HTTPS 端口。"
    return "中继 HTTPS 握手失败。请核对中继地址和服务器证书。"


class PeerRelayError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class PeerRelayClient:
    def __init__(self, relay_url: str | None = None, *, data_dir=None, env_path=None):
        self.data_dir = get_identity_data_dir(data_dir)
        self.env_path = env_path
        self._transport_key = None
        self.url = normalize_relay_url(relay_url) if relay_url is not None else get_relay_settings(data_dir, env_path=env_path)[0]
        if not self.url:
            raise PeerRelayError(0, "请在「身份与互联」配置中继地址。")

    def post(self, path: str, payload: dict, *, timeout: float = 35) -> dict:
        try:
            public = secure_relay.pinned_key(self.url, self.data_dir)
            if not public or self._transport_key != public:
                if not public and not secure_relay.trusted_bootstrap(self.url):
                    raise PeerRelayError(426, "首次连接请使用 HTTPS 或在本机预先固定已核实的中继公钥。")
                hello = self._exchange(secure_relay.HELLO, b"{}", {}, timeout)
                if hello.get("v") != secure_relay.VERSION:
                    raise PeerRelayError(426, secure_relay.UPGRADE)
                if public and hello.get("public") != public:
                    raise PeerRelayError(0, "中继加密公钥已变更。请通过可信渠道重新核实。")
                public = public or self.pin_box_key(hello.get("public"))
                self._transport_key = public
            raw, key = secure_relay.seal_request(public, path, payload, self.data_dir)
            headers = sign_peer_http_request("POST", path, raw, data_dir=self.data_dir)
            reply = self._exchange(path, raw, headers, timeout)
            return secure_relay.open_reply(key, raw, reply)
        except ValueError as exc:
            raise PeerRelayError(426, secure_relay.UPGRADE) from exc

    def _exchange(self, path, raw, headers, timeout):
        request = urllib.request.Request(self.url + path, raw, {**headers, "Content-Type": "application/json"}, method="POST")
        try:
            with _DIRECT.open(request, timeout=timeout) as response:
                body = response.read(2 * _RESPONSE_LIMIT + 1)
            if len(body) > 2 * _RESPONSE_LIMIT:
                raise PeerRelayError(0, "中继返回的数据过大。")
            result = json.loads(body)
            if not isinstance(result, dict) or result.get("ok") is False:
                raise PeerRelayError(0, "中继返回无效响应。")
            return result
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    payload = json.loads(exc.read(4096))
                    error = payload.get("error") or payload.get("detail")
                except (OSError, ValueError, AttributeError):
                    error = None
            if path == secure_relay.HELLO and exc.code in (404, 405):
                raise PeerRelayError(426, secure_relay.UPGRADE) from None
            if not isinstance(error, str) or not error.strip():
                error = _FORBIDDEN_HINT if exc.code == 403 else f"中继 HTTP {exc.code}"
            raise PeerRelayError(exc.code, error) from None
        except ssl.SSLError as exc:
            raise PeerRelayError(0, _tls_hint(self.url)) from exc
        except urllib.error.URLError as exc:
            hint = _tls_hint(self.url) if isinstance(exc.reason, ssl.SSLError) else _CONNECT_HINT
            raise PeerRelayError(0, hint) from exc
        except OSError as exc:
            raise PeerRelayError(0, _CONNECT_HINT) from exc
        except ValueError as exc:
            raise PeerRelayError(0, "中继返回无效响应。") from exc

    def register_self(self) -> dict:
        card = make_peer_card(data_dir=self.data_dir)
        profile = get_agent_profile(self.data_dir)
        if any(card[key] != profile.get(key) for key in ("instance_id", "agent_name")):
            raise PeerRelayError(0, "本机名片已更新，请重试。")
        result = self.post("/api/diplomat/register-self", {"card": card, "device_fp": compute_device_fingerprint_hex(self.data_dir)}, timeout=10)
        if not isinstance(result, dict) or result.get("ok") is False or result.get("card") != card:
            raise PeerRelayError(0, "中继未确认本次名片。")
        if "relay_box_pubkey_hex" in result:
            self.pin_box_key(result["relay_box_pubkey_hex"])
        remember_name_registration(profile, self.url, self._transport_key, data_dir=self.data_dir, env_path=self.env_path)
        return result

    def pin_box_key(self, pubkey_hex: str) -> str:
        try:
            return pin_relay_box_key(self.url, pubkey_hex, data_dir=self.data_dir)
        except ValueError as exc:
            raise PeerRelayError(0, str(exc)) from exc

    def pair_create(self, owner_alias: str = "") -> dict:
        card = make_peer_card(data_dir=self.data_dir, owner_alias=owner_alias)
        return self.post("/api/diplomat/pair/create", {"card": card, "device_fp": compute_device_fingerprint_hex(self.data_dir)}, timeout=10)

    def pair_remove(self, peer_id: str) -> dict:
        return self.post("/api/diplomat/pair/remove", {"peer_id": peer_id}, timeout=10)

    def _save_card(self, card: dict, *, claimed: bool = False) -> dict:
        if not verify_peer_card(card):
            raise PeerRelayError(0, "配对返回的身份卡签名无效。")
        return upsert_peer(
            *(card[key] for key in ("instance_id", "pubkey_hex", "agent_name", "owner_alias")),
            data_dir=self.data_dir, preserve_empty_alias=True, clear_revoked=claimed, skip_revoked=not claimed,
        )

    def pair_claim(self, code: str, owner_alias: str = "") -> dict:
        card = make_peer_card(data_dir=self.data_dir, owner_alias=owner_alias)
        result = self.post("/api/diplomat/pair/claim", {
            "card": card, "code": code.strip(), "device_fp": compute_device_fingerprint_hex(self.data_dir),
        }, timeout=10)
        peer = self._save_card(result.get("card"), claimed=True)
        mark_peers_synced(self.data_dir)
        try:
            self.post("/api/diplomat/pair/status", {"card": card, "received": [peer["instance_id"]]}, timeout=10)
        except PeerRelayError:
            pass  # The signed card is saved. A later poll can acknowledge it again.
        return peer

    def sync_paired_cards(self, *, include_seen: bool | None = None) -> list[dict]:
        card = make_peer_card(data_dir=self.data_dir)
        status_path = "/api/diplomat/pair/status"
        full_sync = (not list_peers(self.data_dir) and not is_peers_synced(self.data_dir)) if include_seen is None else bool(include_seen)
        body: dict[str, Any] = {"card": card}
        if full_sync:
            body["include_seen"] = True
        response = self.post(status_path, body, timeout=10)
        cards = response.get("cards", [])
        saved, received = [], {}
        for peer_card in cards:
            try:
                saved.append(self._save_card(peer_card))
            except PeerRevokedError:
                pass
            received[peer_card["instance_id"]] = peer_card["sig"]
        if received:
            ack = {"card": card, "received": list(received)}
            if response.get("ack_by_card") is True:
                ack["received_sigs"] = received
            self.post(status_path, ack, timeout=10)
        mark_peers_synced(self.data_dir)
        return saved

    def poll(self, tenant_bridge: bool = False, *, timeout: float = 26, control_only: bool = False) -> dict:
        path = "/api/tenant/poll" if tenant_bridge else "/api/diplomat/inbox"
        try:
            payload = {"control_only": True} if control_only else {"supports_lease_renew": True} if tenant_bridge else {}
            return self.post(path, payload, timeout=timeout)
        except PeerRelayError as exc:
            if tenant_bridge and exc.status == 403 and str(exc) in {"tenant_required", "slot_paused"}:
                # No WeCom binding. Keep the paired mailbox alive without claiming owner work.
                inbox = self.poll(False, timeout=timeout, control_only=control_only)
                return {**inbox, "wechat_unavailable": True}
            if tenant_bridge and not control_only and exc.status == 400 and str(exc) == "invalid_poll":
                return self.post(path, {}, timeout=timeout)
            if isinstance(exc.__cause__, TimeoutError):
                return {}  # Older relays can hold an idle poll beyond the new client timeout.
            raise
