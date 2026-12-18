"""Signed relay client and desktop long-poll lifecycle."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
import os
import math
import secrets
import time
from collections import OrderedDict
from typing import Any
import ssl
import threading
import urllib.error
import urllib.request
from urllib.parse import urlsplit

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.peer_inbox import accept_envelope, accept_envelope_status
from core.device_anchor import compute_device_fingerprint_hex
from core.file_store import file_lock, read_json, write_json
from core.identity import (
    PeerRevokedError, canonical_json, ensure_agent_identity, get_identity_data_dir, is_peers_synced,
    list_peers, mark_peers_synced, sign_peer_http_request, upsert_peer,
)
from core import secure_relay
from core.peer_crypto import open_peer_identity_box
from core.peer_protocol import (
    CONTROL_KINDS, build_control_envelope, control_aad, make_peer_card, valid_message_id, validate_envelope,
    verify_envelope_signature, verify_peer_card,
)
from core.peer_settings import get_relay_settings, normalize_relay_url, pin_relay_box_key

_LOG = logging.getLogger(__name__)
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
        result = self.post("/api/diplomat/register-self", {"card": card, "device_fp": compute_device_fingerprint_hex(self.data_dir)}, timeout=10)
        if "relay_box_pubkey_hex" in result:
            self.pin_box_key(result["relay_box_pubkey_hex"])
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
        cards = self.post(status_path, body, timeout=10).get("cards", [])
        saved, received = [], []
        for peer_card in cards:
            try:
                saved.append(self._save_card(peer_card))
            except PeerRevokedError:
                pass
            received.append(peer_card["instance_id"])
        if received:
            self.post(status_path, {"card": card, "received": received}, timeout=10)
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


def send_diplomatic_envelope(envelope: dict, *, data_dir=None, relay_url=None) -> dict:
    return PeerRelayClient(relay_url, data_dir=data_dir).post("/api/diplomat/send", envelope, timeout=60)


class _PeerControl:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.receipt_path = data_dir / "logs" / "peer_pong_receipts.json"
        self.receipts: list[dict] = []
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()

    def handle(self, client: PeerRelayClient, envelope: dict, *, timeout: float = 4.0) -> None:
        try:
            validate_envelope(envelope)
            sender = envelope["from_id"]
            peer = next((p for p in list_peers(self.data_dir) if p["instance_id"] == sender), None)
            if (not peer or envelope["to_id"] != ensure_agent_identity(self.data_dir)["instance_id"]
                    or not verify_envelope_signature(envelope, peer["pubkey_hex"])):
                return
            payload = json.loads(open_peer_identity_box(envelope["box"], aad=control_aad(envelope), data_dir=self.data_dir))
            nonce = payload.get("nonce") if isinstance(payload, dict) else None
            if not isinstance(nonce, str) or not 1 <= len(nonce) <= 96:
                return
            kind = envelope["kind"]
            sent = payload.get("sent_ts") if kind == "PING" else payload.get("pong_ts")
            now = time.time()
            if type(sent) not in (int, float) or not now - 120 <= sent <= now + 120:
                return
            if kind == "PONG" and payload.get("agent_state") not in ("idle", "busy"):
                return
        except (ValueError, TypeError, RecursionError):
            return
        key = (sender, nonce)
        if key not in self._seen:
            if kind == "PING":
                response = build_control_envelope(peer, "PONG", {
                    "nonce": nonce, "agent_state": "idle", "pong_ts": time.time(),
                }, data_dir=self.data_dir)
                client.post("/api/diplomat/send", response, timeout=timeout)
            else:
                receipt = dict(from_id=sender, nonce=nonce, pong_ts=sent, recv_ts=now, agent_state=payload["agent_state"])
                with file_lock(self.receipt_path.with_suffix(".lock")):
                    receipts = read_json(self.receipt_path, [])
                    if not any(r.get("nonce") == nonce and r.get("from_id") == sender for r in receipts):
                        receipts = (receipts + [receipt])[-32:]
                        write_json(self.receipt_path, receipts)
                    self.receipts = receipts
            self._seen[key] = None
            if len(self._seen) > 256:
                self._seen.popitem(last=False)
        else:
            self._seen.move_to_end(key)
        client.post("/api/diplomat/ack", {"msg_id": envelope["msg_id"]}, timeout=timeout)


def _hud_running(data_dir) -> bool:
    if os.environ.get("JARVIS_TEST_MODE") == "1" or data_dir != get_identity_data_dir():
        return False
    try:
        from core.ipc_bus import IpcBusClient

        return bool(IpcBusClient().call("hud.control", {"action": "STATUS"}, timeout=0.3))
    except (OSError, RuntimeError, ValueError):
        return False


def probe_peer_status(peer_query: str, *, handshake: bool = True, timeout: float = 4.0, data_dir=None,
                      env_path=None) -> dict[str, Any]:
    if not isinstance(peer_query, str) or type(handshake) is not bool or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("请核对管家名称与握手参数。")
    data_dir = get_identity_data_dir(data_dir)
    peers = list_peers(data_dir)
    query = peer_query.strip().casefold()
    if query:
        matches = [(peer, [str(peer.get(field, "")).casefold() for field in
                           ("instance_id", "short_id", "agent_name", "owner_alias")]) for peer in peers]
        peers = [peer for peer, names in matches if query in names] or [
            peer for peer, names in matches if any(query in name for name in names)]
    if len(peers) != 1:
        raise ValueError("请指定唯一一位已配对的管家。")
    peer = peers[0]
    peer_id = peer["instance_id"]
    client = PeerRelayClient(data_dir=data_dir, env_path=env_path)
    presence = client.post("/api/diplomat/presence", {"peer_id": peer_id}, timeout=timeout)
    result = {**presence.get("peers", {}).get(peer_id, {}), "instance_id": peer_id,
              "agent_name": peer["agent_name"], "handshake": False}
    if not handshake:
        return result
    nonce = secrets.token_hex(16)
    envelope = build_control_envelope(peer, "PING", {"nonce": nonce, "sent_ts": time.time()}, data_dir=data_dir)
    client.post("/api/diplomat/send", envelope, timeout=timeout)
    control = _PeerControl(data_dir)
    start = time.monotonic()
    deadline = start + timeout
    hud = _hud_running(data_dir)
    while True:
        for receipt in reversed(read_json(control.receipt_path, [])):
            if receipt.get("from_id") == peer_id and receipt.get("nonce") == nonce:
                return {**result, "handshake": True, "online": True, "status": "online", "receipt": receipt}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        if not hud and time.monotonic() - start >= 0.8:
            response = client.poll(timeout=min(2, remaining), control_only=True)
            for item in response.get("envelopes", []):
                if isinstance(item, dict) and item.get("kind") == "PONG":
                    control.handle(client, item, timeout=max(0.01, min(2, deadline - time.monotonic())))
        time.sleep(min(0.08, max(0, deadline - time.monotonic())))


class PeerBridge:
    def __init__(self, orchestrator, *, data_dir=None, on_card=None, on_exchange=None):
        from app.peer_owner_tasks import OwnerTasks

        self.data_dir = get_identity_data_dir(data_dir)
        self.on_card = on_card
        self._control = _PeerControl(self.data_dir)
        self._retry_counts: dict[str, int] = {}
        self._last_warning = ""
        self.owner_tasks = OwnerTasks(orchestrator, self.data_dir, on_exchange)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def _connection_warning(self, text: str) -> None:
        from core.bg_tasks import enqueue_bg_notification
        if text and self._last_warning != text:
            try:
                enqueue_bg_notification(text, data_dir=self.data_dir, notification_id="peer-connection")
            except (ValueError, OSError, RuntimeError):
                return
        self._last_warning = text

    def process_poll(self, client: PeerRelayClient, response: dict, *, tenant_bridge: bool) -> None:
        envelopes = response.get("envelopes", [])
        for envelope in envelopes:
            if not isinstance(envelope, dict) or not valid_message_id(envelope.get("msg_id")):
                continue
            msg_id = envelope["msg_id"]
            try:
                if isinstance(envelope.get("kind"), str) and envelope["kind"] in CONTROL_KINDS:
                    self._control.handle(client, envelope)
                    continue
                status = accept_envelope_status(envelope, data_dir=self.data_dir, on_card=self.on_card)
                if status == "retry":
                    try:
                        client.sync_paired_cards()
                    except PeerRelayError:
                        pass
                    status = accept_envelope_status(envelope, data_dir=self.data_dir, on_card=self.on_card)
                if status == "retry":
                    self._retry_counts[msg_id] = self._retry_counts.get(msg_id, 0) + 1
                if status in {"accepted", "rejected"} or self._retry_counts.get(msg_id, 0) >= 3:
                    client.post("/api/diplomat/ack", {"msg_id": msg_id}, timeout=10)
                    self._retry_counts.pop(msg_id, None)
            except Exception:
                _LOG.warning("Could not process diplomatic envelope %s", msg_id, exc_info=True)
        for task in response.get("tasks", []):
            self.owner_tasks.handle(client, response, task, tenant_bridge=tenant_bridge)

    def start(self) -> None:
        if os.environ.get("JARVIS_TEST_MODE") == "1" or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="JarvisPeerBridge", daemon=True)
        self._thread.start()

    def notify_settings_changed(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        current_url = ""
        current_card_sig = ""
        client = None
        refresh_cards = True
        delay = 1
        while not self._stop.is_set():
            if self._wake.is_set():
                client = None
            self._wake.clear()
            try:
                relay_url, tenant_bridge = get_relay_settings(self.data_dir)
                if self._stop.is_set() or self._wake.is_set():
                    continue
                if not relay_url:
                    current_url = ""
                    current_card_sig = ""
                    client = None
                    delay = 1
                    self._wake.wait(2)
                    continue
                card_sig = str(make_peer_card(data_dir=self.data_dir).get("sig") or "")
                if client is None or current_url != relay_url or current_card_sig != card_sig:
                    # post() re-reads the pin and seals/signs each request independently.
                    client = PeerRelayClient(relay_url, data_dir=self.data_dir)
                    refresh_cards = True
                    try:
                        client.register_self()
                        current_card_sig = card_sig
                    except PeerRelayError as exc:
                        if exc.status not in {401, 403}:
                            raise
                    current_url = relay_url
                if self._stop.is_set() or self._wake.is_set():
                    continue
                if refresh_cards:
                    client.sync_paired_cards()
                if self._stop.is_set() or self._wake.is_set():
                    continue
                response = client.poll(tenant_bridge)
                unavailable = response.get("wechat_unavailable") is True
                self._connection_warning("管家组仍可通信。个人微信桥接未绑定或已暂停，请检查「身份与互联」。"
                                         if unavailable else "")
                # A missing flag (older V2 peer, idle timeout) keeps the old refresh policy.
                refresh_cards = response.get("cards_pending") is not False
                if not self._stop.is_set() and not self._wake.is_set():
                    self.process_poll(client, response, tenant_bridge=tenant_bridge and not unavailable)
                delay = 1
            except (OSError, ValueError, TypeError, PeerRelayError) as exc:
                if self._stop.is_set():
                    break
                client = None
                if isinstance(exc, PeerRelayError) and exc.status == 426:
                    self._connection_warning("中继未通过验证。请在「身份与互联」检查版本和中继公钥。")
                    delay = 300
                delay = 1 if self._wake.wait(delay) else min(delay * 2, 30)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()


def main() -> None:
    parser = argparse.ArgumentParser(description="Check a trusted peer's presence")
    parser.add_argument("--peer", default="")
    parser.add_argument("--presence-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(probe_peer_status(args.peer, handshake=not args.presence_only), ensure_ascii=False))


if __name__ == "__main__":
    main()
