"""Signed relay client and desktop long-poll lifecycle."""

from __future__ import annotations

import json
import os
import ssl
import threading
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from app.peer_inbox import accept_envelope
from core.identity import canonical_json, get_identity_data_dir, sign_peer_http_request, upsert_peer
from core.peer_protocol import make_peer_card, valid_message_id, verify_peer_card
from core.peer_settings import get_relay_settings, normalize_relay_url, pin_relay_box_key

_RESPONSE_LIMIT = 72 * 1024 * 1024
_CONNECT_HINT = "无法连接中继服务器，请检查地址端口（如 :18443）与网络连通性。"
_FORBIDDEN_HINT = "中继拒绝访问（HTTP 403）。请核对 relay_url，并同步本机与服务器时钟，确保相差不超过 2 分钟。"


def _tls_hint(url: str) -> str:
    if urlsplit(url).port == 18443:
        return "中继端口未开启 HTTPS，请将 https:// 改为 http://（如 http://<服务器IP>:18443）。"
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
        self.url = normalize_relay_url(relay_url) if relay_url is not None else get_relay_settings(data_dir, env_path=env_path)[0]
        if not self.url:
            raise PeerRelayError(0, "请在「身份与互联」配置中继地址。")

    def post(self, path: str, payload: dict, *, timeout: float = 35) -> dict:
        raw = canonical_json(payload)
        headers = sign_peer_http_request("POST", path, raw, data_dir=self.data_dir)
        request = urllib.request.Request(self.url + path, raw, {**headers, "Content-Type": "application/json"}, method="POST")
        try:
            with _DIRECT.open(request, timeout=timeout) as response:
                body = response.read(_RESPONSE_LIMIT + 1)
            if len(body) > _RESPONSE_LIMIT:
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
        result = self.post("/api/diplomat/register-self", {"card": make_peer_card(data_dir=self.data_dir)}, timeout=10)
        if "relay_box_pubkey_hex" in result:
            self.pin_box_key(result["relay_box_pubkey_hex"])
        return result

    def pin_box_key(self, pubkey_hex: str) -> str:
        try:
            return pin_relay_box_key(self.url, pubkey_hex, data_dir=self.data_dir)
        except ValueError as exc:
            raise PeerRelayError(0, str(exc)) from exc

    def pair_create(self, owner_alias: str = "") -> dict:
        return self.post("/api/diplomat/pair/create", {"card": make_peer_card(data_dir=self.data_dir, owner_alias=owner_alias)}, timeout=10)

    def _save_card(self, card: dict) -> dict:
        if not verify_peer_card(card):
            raise PeerRelayError(0, "配对返回的身份卡签名无效。")
        return upsert_peer(*(card[key] for key in ("instance_id", "pubkey_hex", "agent_name", "owner_alias")), data_dir=self.data_dir)

    def pair_claim(self, code: str, owner_alias: str = "") -> dict:
        card = make_peer_card(data_dir=self.data_dir, owner_alias=owner_alias)
        result = self.post("/api/diplomat/pair/claim", {"card": card, "code": code.strip()}, timeout=10)
        peer = self._save_card(result.get("card"))
        try:
            self.post("/api/diplomat/pair/status", {"card": card, "received": [peer["instance_id"]]}, timeout=10)
        except PeerRelayError:
            pass  # The signed card is saved. A later poll can acknowledge it again.
        return peer

    def sync_paired_cards(self) -> list[dict]:
        card = make_peer_card(data_dir=self.data_dir)
        status_path = "/api/diplomat/pair/status"
        cards = self.post(status_path, {"card": card}, timeout=10).get("cards", [])
        saved = [self._save_card(peer_card) for peer_card in cards]
        if saved:
            self.post(status_path, {"card": card, "received": [peer["instance_id"] for peer in saved]}, timeout=10)
        return saved

    def poll(self, tenant_bridge: bool = False, *, timeout: float = 26) -> dict:
        path = "/api/tenant/poll" if tenant_bridge else "/api/diplomat/inbox"
        try:
            return self.post(path, {}, timeout=timeout)
        except PeerRelayError as exc:
            if isinstance(exc.__cause__, TimeoutError):
                return {}  # Older relays can hold an idle poll beyond the new client timeout.
            raise


def send_diplomatic_envelope(envelope: dict, *, data_dir=None, relay_url=None) -> dict:
    return PeerRelayClient(relay_url, data_dir=data_dir).post("/api/diplomat/send", envelope, timeout=60)


class PeerBridge:
    def __init__(self, orchestrator, *, data_dir=None, on_card=None, on_exchange=None):
        from app.peer_owner_tasks import OwnerTasks

        self.data_dir = get_identity_data_dir(data_dir)
        self.on_card = on_card
        self.owner_tasks = OwnerTasks(orchestrator, self.data_dir, on_exchange)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def process_poll(self, client: PeerRelayClient, response: dict, *, tenant_bridge: bool) -> None:
        envelopes = response.get("envelopes", [])
        for envelope in envelopes:
            if not isinstance(envelope, dict) or not valid_message_id(envelope.get("msg_id")):
                continue
            if not accept_envelope(envelope, data_dir=self.data_dir, on_card=self.on_card):
                client.sync_paired_cards()
                accept_envelope(envelope, data_dir=self.data_dir, on_card=self.on_card)
            client.post("/api/diplomat/ack", {"msg_id": envelope["msg_id"]}, timeout=10)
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
        delay = 1
        while not self._stop.is_set():
            self._wake.clear()
            try:
                relay_url, tenant_bridge = get_relay_settings(self.data_dir)
                if self._stop.is_set() or self._wake.is_set():
                    continue
                if not relay_url:
                    current_url = ""
                    delay = 1
                    self._wake.wait(2)
                    continue
                client = PeerRelayClient(relay_url, data_dir=self.data_dir)
                if current_url != relay_url:
                    try:
                        client.register_self()
                    except PeerRelayError as exc:
                        if exc.status not in {401, 403}:
                            raise
                    current_url = relay_url
                if self._stop.is_set() or self._wake.is_set():
                    continue
                client.sync_paired_cards()
                if self._stop.is_set() or self._wake.is_set():
                    continue
                response = client.poll(tenant_bridge)
                if not self._stop.is_set() and not self._wake.is_set():
                    self.process_poll(client, response, tenant_bridge=tenant_bridge)
                delay = 1
            except (OSError, ValueError, TypeError, PeerRelayError):
                if self._stop.is_set():
                    break
                delay = 1 if self._wake.wait(delay) else min(delay * 2, 30)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
