"""Offline wire capture, key binding and protocol negotiation."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.peer_bridge import PeerRelayClient, PeerRelayError
from core import secure_relay as wire
from core.identity import ensure_agent_identity, sign_peer_http_request
from core.peer_crypto import load_relay_box_key
from core.peer_protocol import make_peer_card
from scripts.cloud_peer_hub import PeerHub


class TransportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = root / "client"
        self.principal = ensure_agent_identity(self.data)["instance_id"]
        self.hub = PeerHub(root / "relay", env={"JARVIS_PRIMARY_INSTANCE_ID": self.principal})
        self.addCleanup(self.hub.close)
        self.private, self.public = load_relay_box_key(self.hub.data_dir)
        self.route = "/api/diplomat/register-self"

    def call(self, raw):
        headers = sign_peer_http_request("POST", self.route, raw, data_dir=self.data)
        handler = SimpleNamespace(path=self.route, rfile=io.BytesIO(raw), _send_json=mock.Mock(),
                                  headers={**headers, "Content-Length": str(len(raw))})
        self.assertTrue(self.hub.dispatch(handler, "POST", self.route))
        return handler._send_json.call_args.args

    def test_no_plaintext_either_way(self):
        card = make_peer_card(data_dir=self.data)
        raw, key = wire.seal_request(self.public, self.route, {"card": card}, self.data)
        code, reply = self.call(raw)
        self.assertEqual(code, 200)
        self.assertNotIn(card["pubkey_hex"].encode(), raw)
        self.assertNotIn(card["pubkey_hex"], json.dumps(reply))
        self.assertEqual(wire.open_reply(key, raw, reply)["card"], card)
        for altered in [raw + b" ", b""]:
            with self.assertRaises(ValueError):
                wire.open_reply(key, altered, reply)
        with self.assertRaises(ValueError):
            wire.open_reply(key, raw, {"ok": True})

    def test_old_client_426_and_context_binding(self):
        self.assertEqual(self.call(b'{"check":true}')[0], 426)
        self.route = "/api/diplomat/primary/state-sync"
        self.assertEqual(self.call(b'{"files":{}}')[0], 426)
        raw, _ = wire.seal_request(self.public, self.route, {"files": {"test": "private sentinel"}}, self.data)
        self.assertNotIn(b"private sentinel", raw)
        self.assertNotIn(b"files", raw)
        for route, principal in [(self.route + "/", self.principal), (self.route, "other")]:
            with self.assertRaises(ValueError):
                wire.open_request(self.private, route, principal, json.loads(raw))

    def test_already_pinned_client_negotiates_before_sending_any_data(self):
        client = PeerRelayClient("http://relay.invalid:18443", data_dir=self.data)
        client.pin_box_key(self.public)
        with mock.patch.object(client, "_exchange", return_value={"v": 1}) as send:
            with self.assertRaises(PeerRelayError) as denied:
                client.post(self.route, {"private": "never"})
        self.assertEqual(denied.exception.status, 426)
        send.assert_called_once_with(wire.HELLO, b"{}", {}, 35)

    def test_unpinned_http_never_sends(self):
        client = PeerRelayClient("http://relay.invalid:18443", data_dir=self.data)
        with mock.patch("app.peer_bridge._DIRECT.open") as send, self.assertRaises(PeerRelayError) as denied:
            client.post(self.route, {"private": "never"})
        send.assert_not_called()
        self.assertEqual(denied.exception.status, 426)


class CrossIdentityTests(unittest.TestCase):
    from app.test_v090_unified_lease_routing_and_sync import LeaseAndStateTests as _Fixture

    setUp = _Fixture.setUp
    _make_tenant = _Fixture._make_tenant
    _reject = _Fixture._reject
    _enqueue = _Fixture._enqueue

    def test_member_cannot_select_owner_or_read_context(self):
        from core.vault_control import ROUTE, turns
        context = "/api/diplomat/primary/context"
        primary = self.hub._primary()
        self.founder.post(ROUTE, {"action": "enable"})
        turns(self.hub.primary_vault(), append={"ts": 10, "text": "private"})
        for caller in (self.member, self.second):
            for route, data in [(ROUTE, {"action": "clear"}), (context, {"since": 0}),
                                (ROUTE, {"action": "status", "instance_id": primary})]:
                self._reject(caller, route, data, 403, "primary_only")
        self._reject(self.founder, ROUTE, {"action": "clear", "principal": self.tenant["instance_id"]},
                     400, "invalid_request")
        self.assertEqual(self.founder.post(context, {"since": 0})["ecs_turns"][0]["text"], "private")
        self.founder.post(ROUTE, {"action": "clear"})
        self.assertEqual(self.founder.post(context, {"since": 0})["ecs_turns"], [])

    def test_cross_member_renew_reply_and_peer_ack(self):
        from core.peer_protocol import make_diplomatic_envelope
        self._enqueue("first tenant private task")
        task = self.member.poll(True)["tasks"][0]
        identity = {"task_id": task["task_id"], "lease_epoch": task["lease_epoch"]}
        self._reject(self.second, "/api/tenant/lease_renew", identity, 409, "lease_expired")
        self._reject(self.second, "/api/tenant/reply", dict(identity, text="test"), 404, "task_unavailable")
        target = self.tenant["instance_id"]
        envelope = make_diplomatic_envelope(target, "DELIVER", "for first member", data_dir=self.founder.data_dir)
        self.founder.post("/api/diplomat/send", envelope)
        self.assertFalse(self.second.poll(True)["envelopes"])
        self._reject(self.second, "/api/diplomat/ack", {"msg_id": envelope["msg_id"]}, 404, "message_unavailable")
        self.assertEqual(self.member.poll(True)["envelopes"], [envelope])
        with self.hub._db() as conn:
            self.assertEqual(conn.execute("SELECT envelope FROM messages").fetchone()[0], "@vault")

    def test_lease_is_encrypted_and_outbox_contains_only_routing_metadata(self):
        import time
        self.enterContext(mock.patch.dict("os.environ", JARVIS_VAULT_ENCRYPT="1"))
        self.hub.vaults.encrypted = True
        from scripts.cloud_peer_hub import remove_tenant
        from core.identity import ensure_agent_identity
        client, member = self._make_tenant("third", "104")
        principal = ensure_agent_identity(client.data_dir)["instance_id"]
        vault = self.hub.vaults.for_identity(principal)
        self.hub._owners.enqueue(member, {"MsgId": "t", "MsgType": "text", "Content": "private task"})
        client.post("/api/tenant/outbox/upsert", {
            "item_id": "next", "plan_id": "plan", "due_key": "key", "due_ts": time.time() + 300,
            "rev": 1, "title": "private title", "chunks": ["private message"], "progress": "private progress"})
        with self.hub._db() as conn:
            self.assertNotIn("private", str(tuple(conn.execute("SELECT * FROM tenant_outbox").fetchone())))
        self.assertTrue(list(vault.root.glob("tasks/staging/*.json")))
        for path in vault.root.glob("tasks/*/*.json"):
            self.assertNotIn(b"private", path.read_bytes())
        self.assertEqual(client.poll(True)["tasks"][0]["text"], "private task")
        self.assertTrue(remove_tenant("third", data_dir=self.relay))
        self.assertEqual(vault.info()["status"], "frozen")

    def test_http_control_sync_disable_clear(self):
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from core.peer_settings import save_relay_settings
        from core.state_sync import tick_primary_state_sync
        from core.vault_control import manage_vault_remote, standby_context
        from scripts.cloud_node import make_cloud_handler, _RateGuard

        handler = make_cloud_handler("local-test", _RateGuard(), peer_hub=self.hub)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                base = self.founder.data_dir
                save_relay_settings(url, False, data_dir=base)
                self.assertFalse(manage_vault_remote("status", data_dir=base)["enabled"])
                self.assertTrue(manage_vault_remote("enable", data_dir=base)["enabled"])
                with mock.patch.dict("os.environ", JARVIS_TEST_MODE="0"):
                    self.assertTrue(tick_primary_state_sync(data_dir=base))
                self.assertIn("language:", standby_context(self.hub.primary_vault()))
                manage_vault_remote("disable", data_dir=base)
                self.assertFalse(standby_context(self.hub.primary_vault()))
                status = manage_vault_remote("clear", data_dir=base)
                self.assertFalse(status["enabled"])
                self.assertFalse(self.hub.primary_vault().record("mirror.json").exists())
                direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    direct.open(url + "/sentinel/status", timeout=3)
                with denied.exception as error:
                    self.assertEqual(error.code, 426)
            finally:
                server.shutdown()
                worker.join(timeout=3)
