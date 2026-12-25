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
import threading
import time
from collections import OrderedDict
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.peer_inbox import accept_envelope, accept_envelope_status
from core.file_store import file_lock, read_json, write_json
from core.identity import (
    AmbiguousPeerError, ensure_agent_identity, get_agent_profile, get_identity_data_dir, list_peers, peer_disambiguation,
    resolve_peer_by_name,
)
from core.peer_crypto import open_peer_identity_box
from core.peer_protocol import (
    CONTROL_KINDS, build_control_envelope, control_aad, make_peer_card, valid_message_id, validate_envelope,
    verify_envelope_signature,
)
from core.peer_relay import PeerRelayClient, PeerRelayError
from core.peer_settings import get_relay_settings, name_sync_state

_LOG = logging.getLogger(__name__)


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
    if peer_query.strip():
        try:
            peer = resolve_peer_by_name(peer_query, data_dir=data_dir)
        except AmbiguousPeerError as exc:
            raise ValueError(peer_disambiguation(exc.peers)) from None
    else:
        peers = list_peers(data_dir)
        peer = peers[0] if len(peers) == 1 else None
    if peer is None:
        raise ValueError("请指定唯一一位已配对的管家。")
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
        current_card = None
        client = None
        refresh_cards = True
        delay = 1
        while not self._stop.is_set():
            reloaded = self._wake.is_set()
            self._wake.clear()
            try:
                relay_url, tenant_bridge = get_relay_settings(self.data_dir)
                if self._stop.is_set() or self._wake.is_set():
                    continue
                if not relay_url:
                    current_url = ""
                    current_card = None
                    client = None
                    delay = 1
                    self._wake.wait(2)
                    continue
                # A -> B -> A has the original signature but a new local revision,
                # even if the reload notification was missed during a long poll.
                card = make_peer_card(data_dir=self.data_dir)
                profile = get_agent_profile(self.data_dir)
                version = (card.get("sig"), profile.get("name_revision"))
                # The HUD watches .peer_settings.json, including our own receipt.
                pending = reloaded and name_sync_state(profile, relay_url, data_dir=self.data_dir) == "pending"
                if client is None or current_url != relay_url or current_card != version or pending:
                    # post() re-reads the pin and seals/signs each request independently.
                    client = PeerRelayClient(relay_url, data_dir=self.data_dir)
                    refresh_cards = True
                    try:
                        client.register_self()
                        current_card = version
                    except PeerRelayError as exc:
                        if exc.status not in {401, 403}:
                            raise
                        current_card = None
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
