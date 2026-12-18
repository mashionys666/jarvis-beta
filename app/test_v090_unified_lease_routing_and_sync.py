"""Acceptance tests for the v0.9.0 lease, routing and state-sync paths."""

from __future__ import annotations

import base64
import io
import json
import math
import secrets
import socket
import socketserver
import tempfile
import threading
import time
import unittest
import uuid
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import brain_config, game_guard, router
from app.peer_bridge import PeerRelayClient, PeerRelayError
from app.peer_owner_tasks import OwnerTasks
from core import cloud_task_lease as leases, state_sync
from core.identity import canonical_json, ensure_agent_identity, sign_peer_http_request
from core.peer_crypto import seal_for_relay, tenant_self_offline_aad
from core.peer_protocol import make_peer_card
from core.peer_settings import save_relay_settings
from scripts import cloud_peer_hub, cloud_peer_wecom, heartbeat, mail_watch
from scripts.export_public_repo import _skip

_ADMIN = "/api/diplomat/admin/slots"
_SYNC = "/api/diplomat/primary/state-sync"
_REPLY = "/api/tenant/reply"
_RENEW = "/api/tenant/lease_renew"


def _write_text(base: Path, relative: str, content: str) -> Path:
    path = base / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class _SignedClient(PeerRelayClient):
    """Drive the real signed relay dispatcher in-process with no external network."""

    def __init__(self, data_dir: Path, hub: cloud_peer_hub.PeerHub):
        self.data_dir, self.hub = data_dir, hub
        self.url = "http://localhost:47293"
        self.calls = []

    def post(self, path, payload, *, timeout=35):
        self.calls.append((path, payload.copy()))
        from app.relay_test_support import relay_wire
        raw, decode = relay_wire(self.hub, path, payload, self.data_dir)
        headers = sign_peer_http_request("POST", path, raw, data_dir=self.data_dir)
        handler = SimpleNamespace(
            headers={**headers, "Content-Length": str(len(raw))}, path=path, rfile=io.BytesIO(raw),
            _verify_token=lambda: False, _send_json=mock.Mock(),
        )
        if not self.hub.dispatch(handler, "POST", path):
            raise AssertionError(f"Unexpected route {path}")
        status, reply = decode(*handler._send_json.call_args.args)
        if status != 200:
            raise PeerRelayError(status, reply["error"])
        return reply


class LeaseAndStateTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host, self.relay = self.base / "host", self.base / "relay"
        self.now = time.time()
        self.enterContext(mock.patch.object(cloud_peer_wecom, "time", SimpleNamespace(time=lambda: self.now)))
        self.enterContext(mock.patch.object(cloud_peer_wecom, "_daemon", side_effect=lambda fn, *args: fn(*args)))
        self.enterContext(mock.patch.object(cloud_peer_hub.PeerHub, "_maintain"))
        self.wecom = mock.Mock()
        self.wecom.push.return_value = True
        self.wecom.push_image_only.return_value = True
        self.offline = mock.Mock(return_value="offline result")
        primary = ensure_agent_identity(self.base / "founder")
        self.hub = cloud_peer_hub.PeerHub(
            self.relay, host_data_dir=self.host, env={"JARVIS_PRIMARY_INSTANCE_ID": primary["instance_id"]},
            wecom=self.wecom, offline=self.offline, poll_timeout=0,
        )
        self.addCleanup(self.hub.close)
        self.founder = _SignedClient(self.base / "founder", self.hub)
        self.founder.post("/api/diplomat/register-self", {"card": make_peer_card(data_dir=self.founder.data_dir)})
        self.member, self.tenant = self._make_tenant("member", "102")
        self.second, self.second_tenant = self._make_tenant("second", "103")

    def _make_tenant(self, slot: str, agent: str):
        base = self.base / slot
        identity = ensure_agent_identity(base)
        record = cloud_peer_hub.upsert_tenant({
            "slot": slot, "instance_id": identity["instance_id"], "pubkey_hex": identity["pubkey_hex"],
            "agent_name": "Fixture", "owner_userid": slot, "wecom_corp_id": uuid.uuid4().hex,
            "wecom_agent_id": agent, "wecom_secret": secrets.token_hex(16), "wecom_token": secrets.token_hex(16),
            "wecom_aes_key": base64.b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("="),
        }, data_dir=self.relay)
        return _SignedClient(base, self.hub), record

    def _enqueue(self, text="request"):
        return self.hub._owners.enqueue(
            self.tenant, {"MsgId": uuid.uuid4().hex, "MsgType": "text", "Content": text},
        )

    def _epoch_payload(self, task):
        return {"task_id": task["task_id"], "lease_epoch": task["lease_epoch"]}

    def _reject(self, client, route, payload, status, error):
        with self.assertRaises(PeerRelayError) as caught:
            client.post(route, payload)
        self.assertEqual((caught.exception.status, str(caught.exception)), (status, error))

    def test_group_only_poll_neither_takes_personal_messages_nor_delays_standby(self):
        self.member.poll(False)
        task_id = self._enqueue()
        self.assertEqual(self.hub._owners.pending[task_id]["deadline"], self.now + 5)
        self.assertEqual(self.member.poll(False)["tasks"], [])
        self.assertEqual(self.member.poll(True)["tasks"][0]["task_id"], task_id)

    def test_stale_desktop_uses_five_second_grace_and_bounds_the_queue(self):
        instance = self.tenant["instance_id"]
        self.hub._wechat_presence[instance] = {"poll_ended_ts": self.now - 26}
        task_id = self._enqueue()
        start = self.now
        self.assertEqual(self.hub._owners.pending[task_id]["deadline"], start + 5)
        self.now = start + 4.99
        self.hub._owners.sweep()
        self.offline.assert_not_called()
        self.now = start + 5
        self.hub._owners.sweep()
        self.offline.assert_called_once()
        self.assertEqual(self.wecom.push.call_args.args[1], "offline result")
        for _ in range(leases.MAX_PENDING_PER_SLOT):
            self.assertIsNotNone(self._enqueue())
        self.assertIsNone(self._enqueue())
        self.assertEqual(leases.compute_initial_deadline(start, 0.35, desktop_online=False), start + 0.35)
        self.assertTrue(leases.is_presence_online({"inflight": 1}, self.now))
        self.assertTrue(leases.is_presence_online({"renew_ts": self.now - 25}, self.now))

    def test_signed_desktop_lease_renews_past_120_seconds(self):
        self.member.poll(True)
        start = self.now
        task_id = self._enqueue()
        self.assertEqual(self.hub._owners.pending[task_id]["deadline"], start + 120)
        poll = self.member.poll(True)
        task = poll["tasks"][0]
        self.assertEqual(task["task_id"], task_id)
        self.assertTrue(OwnerTasks(None, self.member.data_dir)._verify(self.member.url, poll, task))
        self.assertEqual(self.member.calls[-1][1], {"supports_lease_renew": True})
        self.assertEqual(task["expires_at"], math.ceil(start + 45))
        for elapsed in range(15, 151, 15):
            self.now = start + elapsed
            self.hub._owners.sweep()
            renewed = self.member.post(_RENEW, self._epoch_payload(task))
            self.assertEqual(renewed, {"ok": True, "lease_epoch": 1, "expires_at": math.ceil(self.now + 45)})
        path = self.hub._owners.pending[task_id]["path"]
        persisted = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["lease_epoch"], 1)
        self.assertEqual(persisted["deadline"], self.now + 45)
        delivered = self.member.post(_REPLY, {**self._epoch_payload(task), "text": "desktop finished"})
        self.assertTrue(delivered["wecom_delivered"])
        self.offline.assert_not_called()
        self.assertEqual(self.wecom.push.call_args.args[1], "desktop finished")
        self.member.poll(True, control_only=True)
        self.assertEqual(self.member.calls[-1][1], {"control_only": True})

    def test_epoch_fencing_and_late_delivery_after_fallback(self):
        self.member.poll(True)
        self._enqueue()
        first = self.member.post("/api/tenant/poll", {})["tasks"][0]
        self.now += 31
        current = self.member.poll(True)["tasks"][0]
        self.assertEqual(current["lease_epoch"], first["lease_epoch"] + 1)
        self._reject(self.member, _RENEW, self._epoch_payload(first), 409, "lease_expired")
        self._reject(self.member, _REPLY, {**self._epoch_payload(first), "text": "stale"}, 409, "epoch_mismatch")
        self.now += 46
        self.hub._owners.sweep()
        self.offline.assert_called_once()
        worker = OwnerTasks(None, self.member.data_dir)
        worker._reply(self.member, current, "full desktop result")
        worker._reply(self.member, current, "full desktop result")
        messages = [call.args[1] for call in self.wecom.push.call_args_list]
        self.assertEqual(messages, ["offline result", "【桌面端完整结果补充】\nfull desktop result"])
        self.assertEqual(len(self.hub._push_times[self.tenant["instance_id"]]), 1)
        duplicate = self.member.post("/api/tenant/push", {"late_task_id": current["task_id"], "body": "same result"})
        self.assertEqual(duplicate, {"ok": True, "pushed": False, "deduplicated": True})

    def test_late_rich_reply_delivers_all_chunks_and_images_once(self):
        self.member.poll(True)
        self._enqueue()
        task = self.member.poll(True)["tasks"][0]
        self.now += 46
        self.hub._owners.sweep()
        self.wecom.reset_mock()
        reply = {
            "chunks": [f"Part {number}" for number in range(1, 6)],
            "images": [{"name": "diagram.png", "data_b64": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")}],
        }
        desktop = OwnerTasks(None, self.member.data_dir)
        desktop._reply(self.member, task, reply)
        desktop._reply(self.member, task, reply)
        self.assertEqual([call.args[1] for call in self.wecom.push.call_args_list],
                         ["【桌面端完整结果补充】\nPart 1", *reply["chunks"][1:]])
        self.wecom.push_image_only.assert_called_once()

    def test_short_claim_window_only_extends_on_explicit_renewal(self):
        self.hub._owners.timeout = 0.35
        task_id = self._enqueue()
        claim_deadline = self.hub._owners.pending[task_id]["deadline"]
        self.now += 0.1
        task = self.member.poll(True)["tasks"][0]
        self.assertEqual(self.hub._owners.pending[task_id]["deadline"], claim_deadline)
        self.member.post(_RENEW, self._epoch_payload(task))
        self.assertEqual(self.hub._owners.pending[task_id]["deadline"], self.now + 45)

    def test_run_cap_releases_queue_without_offline_model(self):
        self.hub._owners.max_run_sec = 12
        self.member.poll(True)
        task_id = self._enqueue()
        task = self.member.poll(True)["tasks"][0]
        self.now += 11
        self.member.post(_RENEW, self._epoch_payload(task))
        self.now += 1
        self.hub._owners.sweep()
        self.assertNotIn(task_id, self.hub._owners.pending)
        self.assertEqual(self.wecom.push.call_args.args[1], leases.MAX_RUN_NOTICE)
        self.offline.assert_not_called()

    def test_founder_codev_member_policy_and_pause_revocation(self):
        self._reject(self.member, _ADMIN, {"action": "list"}, 403, "founder_or_codev_required")
        self.assertEqual(self.founder.post(_ADMIN, {"action": "list"})["caller_role"], "founder")
        key = secrets.token_hex(16)
        creds = {
            "offline_api_key": key, "offline_model": "tenant-model", "offline_base_url": "https://offline.invalid/v1",
        }
        self._reject(self.founder, _ADMIN, {"action": "set_policy", "slot": "member", **creds}, 400, "invalid_slot_policy")
        aad = tenant_self_offline_aad(self.tenant["instance_id"], self.tenant["pubkey_hex"])
        self.member.post("/api/tenant/self-offline", {
            "action": "set", "sealed_offline": seal_for_relay(self.hub._box_public, creds, aad=aad),
        })
        updated = self.founder.post(_ADMIN, {
            "action": "set_policy", "slot": self.tenant["slot"], "role": "codev",
        })["slot"]
        self.assertTrue(updated["has_offline_api_key"])
        self.assertFalse(updated["shared_offline"])
        self.assertEqual(updated["daily_offline_limit"], 0)
        self.assertEqual(updated["offline_model"], "tenant-model")
        visible = self.member.post(_ADMIN, {"action": "list"})
        self.assertEqual(visible["caller_role"], "codev")
        self.assertNotIn(key, json.dumps(visible, ensure_ascii=False))
        for slot in visible["slots"]:
            self.assertFalse({"wecom_secret", "wecom_aes_key", "wecom_token", "offline_api_key"} & slot.keys())
        self._reject(self.member, _ADMIN, {"action": "set_policy", "slot": "second"}, 403, "founder_required")
        fields = {"role", "paused", "daily_offline_limit", "offline_api_key", "offline_base_url", "offline_model"}
        previous = self.hub._tenant(self.tenant["instance_id"])
        saved = cloud_peer_hub.upsert_tenant(
            {name: value for name, value in self.tenant.items() if name not in fields}, data_dir=self.relay,
        )
        self.assertEqual({k: saved[k] for k in fields}, {k: previous[k] for k in fields})
        self.member.poll(True)
        task_id = self._enqueue()
        task = self.member.poll(True)["tasks"][0]
        self.founder.post(_ADMIN, {"action": "set_policy", "slot": "member", "paused": True})
        self.assertNotIn(task_id, self.hub._owners.pending)
        self._reject(self.member, _RENEW, self._epoch_payload(task), 409, "lease_expired")
        self._reject(self.member, _REPLY, {**self._epoch_payload(task), "text": "finished"}, 403, "slot_paused")
        self._reject(self.member, _ADMIN, {"action": "list"}, 403, "founder_or_codev_required")
        self.assertEqual(self.member.poll(True)["tasks"], [])

    def test_offline_quota_and_tenant_owned_transport(self):
        quota = leases.OfflineQuotaGuard(self.relay)
        host_key, member_key = secrets.token_hex(16), secrets.token_hex(16)
        env = {"DOMESTIC_API_KEY": host_key, "DOMESTIC_MODEL": "deepseek-flash"}
        shared = {**self.tenant, "shared_offline": True, "daily_offline_limit": 1}
        own = {**shared, "offline_api_key": member_key, "offline_model": "dedicated",
               "offline_base_url": "https://offline.invalid/v1"}
        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", autospec=True) as call:
            call.return_value = SimpleNamespace(text="answered")
            offline = cloud_peer_wecom.isolated_offline
            self.assertEqual(offline(env, shared, "one", [], quota_guard=quota), "answered\n——deepseek-flash")
            fresh_guard = leases.OfflineQuotaGuard(self.relay)
            self.assertEqual(offline(env, shared, "two", [], quota_guard=fresh_guard), leases.OFFLINE_QUOTA_NOTICE)
            self.assertEqual(offline(env, own, "three", [], quota_guard=quota), "answered\n——dedicated")
            transport = call.call_args.args[0]
            self.assertEqual(transport.env["DOMESTIC_API_KEY"], member_key)
            self.assertEqual(transport._resolve_endpoint(), "https://offline.invalid/v1/chat/completions")
            self.assertEqual(call.call_args.kwargs["model"], "dedicated")
            self.assertEqual(env["DOMESTIC_API_KEY"], host_key)
            self.assertEqual(offline(env, {**shared, "paused": True}, "four", [], quota_guard=quota),
                             leases.SLOT_PAUSED_NOTICE)
            other = {**self.second_tenant, "shared_offline": True, "daily_offline_limit": 1}
            self.assertEqual(offline(env, other, "five", [], quota_guard=quota), "answered\n——deepseek-flash")
            self.assertEqual(call.call_count, 3)

    def test_wal_and_poll_capacity(self):
        with self.hub._db() as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 3000)
        for _ in range(24):
            self.assertTrue(self.hub._poll_sem.acquire(blocking=False))
        try:
            self._reject(self.member, "/api/tenant/poll", {}, 503, "server_busy")
        finally:
            for _ in range(24):
                self.hub._poll_sem.release()
        self.assertEqual(self.member.poll(True)["tasks"], [])

    def test_physical_isolation_and_atomic_state_validation(self):
        self.founder.post(_ADMIN, {"action": "set_policy", "slot": "second", "role": "codev"})
        tenant_file = _write_text(self.relay, "memory/tenants/member/dashboard/TODAY.md", "tenant only")
        mail_path = _write_text(self.host, "scripts/.mail_state.json", json.dumps({
            "pending_followups": [{"subject": "conference mail", "matched_rule": "ccai_conf", "status": "pending"}],
        }))
        from core.vault_control import ROUTE
        self.founder.post(ROUTE, {"action": "enable"})
        payload = {"rev_ms": 10, "files": {"dashboard/TODAY.md": "- [ ] trip 2027-01-01 [cloud]",
                                           "memory/vault/finance.md": "cloud: full\n- 到期"}}
        for caller in (self.member, self.second, _SignedClient(self.base / "unknown", self.hub)):
            self._reject(caller, _SYNC, payload, 403, "primary_only")
        self.assertFalse((self.host / "dashboard/TODAY.md").exists())
        self.assertEqual(self.founder.post(_SYNC, payload), {"ok": True, "applied": 2, "rev_ms": 10})
        for rel, content in payload["files"].items():
            self.assertFalse((self.host / rel).exists())
            self.assertEqual(self.hub.primary_vault().get("mirror.json")["files"][rel], content)
        item = json.loads(mail_path.read_text(encoding="utf-8"))["pending_followups"][0]
        self.assertEqual(item["status"], "pending")
        self.assertEqual(tenant_file.read_text(encoding="utf-8"), "tenant only")
        self.assertFalse((self.relay / "dashboard/TODAY.md").exists())
        self._reject(self.founder, _SYNC, {"rev_ms": 11, "files": {
            "dashboard/TODAY.md": "changed", "../escape.md": "external",
        }}, 400, "invalid_request")
        self._reject(self.founder, _SYNC, {"rev_ms": 9, "files": {"dashboard/TODAY.md": "stale"}}, 400, "invalid_request")
        self.assertEqual(self.hub.primary_vault().get("mirror.json")["files"], payload["files"])
        self.assertFalse((self.base / "escape.md").exists())

    def test_desktop_sync_skips_unchanged_state_and_never_uploads_secondary_files(self):
        for client in (self.founder, self.member):
            save_relay_settings(client.url, client is self.member, data_dir=client.data_dir)
            _write_text(client.data_dir, "dashboard/TODAY.md", f"## {client.data_dir.name}\n")
        _write_text(self.founder.data_dir, "memory/vault/INDEX.md", "index")
        _write_text(self.founder.data_dir, "memory/profile.md", "private profile")
        first_digest, bundle = state_sync.collect_primary_state_bundle(self.founder.data_dir)
        self.assertEqual(bundle["vault_present"], [])
        self.founder.post("/api/diplomat/primary/vault", {"action": "enable"})
        self.assertNotIn("memory/profile.md", bundle["files"])
        tick = state_sync.tick_primary_state_sync
        self.assertTrue(tick(data_dir=self.founder.data_dir, client=self.founder, min_interval_sec=0))
        self.assertEqual(self.founder.calls[-2], (_SYNC, {"check": True}))
        self.assertEqual(self.founder.calls[-1][1]["digest"], first_digest)
        before = len(self.founder.calls)
        self.assertFalse(tick(data_dir=self.founder.data_dir, client=self.founder, min_interval_sec=0))
        self.assertEqual(self.founder.calls[before:], [(_SYNC, {"check": True})])
        _write_text(self.founder.data_dir, "dashboard/TODAY.md", "- [ ] changed 2027-02-01 [cloud]")
        self.assertFalse(tick(data_dir=self.founder.data_dir, client=self.founder, min_interval_sec=600))
        self.assertTrue(tick(data_dir=self.founder.data_dir, client=self.founder, min_interval_sec=0))
        self.assertIn("changed", self.hub.primary_vault().get("mirror.json")["files"]["dashboard/TODAY.md"])
        self.assertFalse(tick(data_dir=self.member.data_dir, client=self.member, min_interval_sec=0))
        self.assertEqual(self.member.calls, [(_SYNC, {"check": True})])
        self.assertFalse(tick(data_dir=self.member.data_dir, client=self.member, min_interval_sec=0))
        self.assertEqual(len(self.member.calls), 1)
        manifest = self.member.data_dir / "memory/.state_sync_local.json"
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["role"], "secondary_skip")


class DesktopRenewalTests(unittest.TestCase):
    def test_owner_task_uses_a_renewal_thread_and_stops_on_conflict(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        orchestrator = mock.Mock()
        worker = OwnerTasks(orchestrator, base)
        task = {"task_id": uuid.uuid4().hex, "lease_epoch": 4, "text": "long request", "expires_at": time.time() + 45}
        renewed, completed = threading.Event(), threading.Event()

        def post(path, body, *, timeout):
            if path == _RENEW:
                renewed.set()
                raise PeerRelayError(409, "lease_expired")
            completed.set()
            return {"ok": True}

        client = mock.Mock(url="http://localhost", post=mock.Mock(side_effect=post))
        with (
            mock.patch.object(worker, "_verify", return_value=True),
            mock.patch("app.peer_owner_tasks.LEASE_RENEW_INTERVAL_SEC", 0.01),
            mock.patch("app.peer_owner_tasks._get_wechat_slow_notice_sec", return_value=0),
            mock.patch("app.peer_owner_tasks.threading.Timer") as timer,
        ):
            worker.handle(client, {}, task, tenant_bridge=True)
            self.assertTrue(renewed.wait(2))
            callback = orchestrator.submit.call_args.args[1]
            callback("done")
            self.assertTrue(completed.wait(2))
        timer.assert_not_called()
        self.assertEqual(client.post.call_args_list, [
            mock.call(_RENEW, {"task_id": task["task_id"], "lease_epoch": 4}, timeout=8),
            mock.call(_REPLY, {"task_id": task["task_id"], "lease_epoch": 4, "text": "done"}, timeout=20),
        ])


class ProxyAndRoutingTests(unittest.TestCase):
    def _proxy(self, exchange) -> str:
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(2)
                exchange(self.rfile, self.wfile)

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"127.0.0.1:{server.server_address[1]}"

    def test_http_connect_success_failure_and_proxy_sensitive_cache(self):
        connections = []

        def exchange(status):
            def respond(reader, writer):
                request = reader.readline()
                while (line := reader.readline()) not in (b"\r\n", b""):
                    request += line
                connections.append(request)
                writer.write(b"HTTP/1.1 " + status + b"\r\n\r\n")
            return respond

        good = "http://" + self._proxy(exchange(b"200 Connection Established"))
        bad = "http://" + self._proxy(exchange(b"502 Bad Gateway"))
        connect = socket.create_connection

        def local_only(address, *args, **kwargs):
            if address[0] == "127.0.0.1":
                return connect(address, *args, **kwargs)
            raise OSError("Fixture blocks direct internet")

        with (
            mock.patch.object(router, "_NET_CACHE", {"ts": 0.0, "ok": False}),
            mock.patch.object(router.socket, "create_connection", side_effect=local_only) as dial,
            mock.patch.object(game_guard, "detect_local_proxy_url", return_value=good) as active,
        ):
            self.assertTrue(router._is_overseas_reachable())
            self.assertEqual(dial.call_count, 1)
            self.assertTrue(router._is_overseas_reachable())
            self.assertEqual(dial.call_count, 1)
            active.return_value = bad
            self.assertFalse(router._is_overseas_reachable())
            self.assertEqual(dial.call_count, 5)
        self.assertEqual(len(connections), 3)
        self.assertTrue(connections[0].startswith(b"CONNECT api.openai.com:443 HTTP/1.1\r\n"))
        self.assertTrue(all(b"authorization:" not in request.lower() for request in connections))

    def test_socks5_connect_checks_no_auth_and_uses_domain(self):
        handshake = []

        def exchange(reader, writer):
            handshake.append(reader.read(3))
            writer.write(b"\x05")
            writer.write(b"\x00")
            header = reader.read(5)
            handshake.append((header, reader.read(header[-1]), reader.read(2)))
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")

        url = "socks5://" + self._proxy(exchange)
        self.assertTrue(router._probe_via_proxy(url, "api.openai.com"))
        self.assertEqual(handshake, [
            b"\x05\x01\x00",
            (b"\x05\x01\x00\x03\x0e", b"api.openai.com", b"\x01\xbb"),
        ])

    def test_auto_prefers_direct_custom_primary_or_backup(self):
        provider = {"id": "custom_zhende_gpt", "name": "Direct fixture", "default_model": "relay-model", "use_proxy": "direct"}
        direct = {"provider_id": "custom:custom_zhende_gpt", "model": "relay-model"}
        remote = {"provider_id": "codex", "model": "remote-model"}
        slots = {"fast": {"primary": direct}, "fallback": {"primary": {"provider_id": "domestic"}}}
        with (
            mock.patch.object(brain_config, "get_brain_config", return_value={"custom_providers": [provider]}),
            mock.patch.object(router, "resolve_auto_default_slots", return_value=slots),
            mock.patch.object(router, "get_provider_display_tag", return_value="fixture"),
            mock.patch.object(router, "_is_overseas_reachable", return_value=False) as reachable,
        ):
            self.assertTrue(brain_config.is_direct_provider_id("custom_zhende_gpt"))
            self.assertTrue(brain_config.is_direct_provider_id(direct["provider_id"]))
            self.assertFalse(brain_config.is_direct_provider_id("codex"))
            self.assertEqual(router.decide_route("hello", mode="auto", preclassified_slot="fast").provider,
                             direct["provider_id"])
            reachable.assert_not_called()
            slots["fast"] = {"primary": remote, "fallback_1": direct}
            route = router.decide_route("hello", mode="auto", preclassified_slot="fast")
            self.assertEqual(route.provider, direct["provider_id"])
            self.assertEqual(route.fallbacks[0].provider, "domestic")
            slots["fast"] = {"primary": remote}
            self.assertEqual(router.decide_route("hello", mode="auto", preclassified_slot="fast").provider, "domestic")


class DeadlineAndMailTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_explicit_deadline_and_vault_obligation_barrier(self):
        today_file = _write_text(self.base, "dashboard/TODAY.md",
                                 "## 死线\n1. [ ] alpha draft 2026-12-10 [tier:hard]\n")
        finance = _write_text(self.base, "memory/vault/finance.md",
                              "- GPT 5x：原号 12-08 已到期，已于 2026-12-09 在本机切换至新 Codex 订阅账号\n"
                              "- Google Ultra：2026-12-24 到期\n"
                              "- 明确事项 2026-12-04 [due:2026-12-09]\n"
                              "- 无关笔记 2026-12-09\n"
                              "- 订阅 2026-12-09 到期 [nodue]\n"
                              "- 无效标签 [due:2026-02-30]\n")
        with (
            mock.patch.object(heartbeat, "TODAY_FILE", today_file),
            mock.patch.object(heartbeat, "TRACKED_FILES", (("死线", today_file), ("账单", finance))),
        ):
            alerts = heartbeat.scan_smart_deadlines(date(2026, 12, 10))
        self.assertEqual([(a.due_date, a.cadence_tag, a.summary) for a in alerts], [
            (date(2026, 12, 9), "逾期1天", "明确事项 2026-12-04"),
            (date(2026, 12, 10), "今天截止·加急", "alpha draft 2026-12-10"),
            (date(2026, 12, 24), "D-14", "Google Ultra：2026-12-24 到期"),
        ])

    def test_mail_reconcile_keeps_active_rules_and_guards_missing_or_blank_today(self):
        state = _write_text(self.base, "scripts/.mail_state.json", json.dumps({"pending_followups": [
            {"id": "stale", "matched_rule": "ccai_conf", "status": "pending"},
            {"id": "active", "keywords": ["other_topic"], "status": "pending"},
        ]}))
        today = self.base / "dashboard/TODAY.md"
        now = datetime(2026, 12, 10)
        with mock.patch.multiple(mail_watch, TODAY_FILE=today, STATE_FILE=state):
            self.assertEqual(mail_watch.reconcile_pending_followups_with_rules(now), 0)
            _write_text(self.base, "dashboard/TODAY.md", " \n")
            self.assertEqual(mail_watch.reconcile_pending_followups_with_rules(now), 0)
            _write_text(self.base, "dashboard/TODAY.md",
                        "- [mute] [mail:ccai_conf] Conference\n- [mail:other_topic] Other\n")
            self.assertEqual([x["id"] for x in mail_watch.get_active_pending_followups(now)], ["active"])
            stale, active = json.loads(state.read_text(encoding="utf-8"))["pending_followups"]
            self.assertTrue(stale["resolved"])
            self.assertEqual(stale["resolved_reason"], "rule_removed_or_muted")
            self.assertEqual(active["status"], "pending")
            self.assertEqual(mail_watch.reconcile_pending_followups_with_rules(now), 0)

    def test_internal_architecture_document_is_excluded_from_export(self):
        self.assertTrue(_skip("docs/internal/CLOUD_ARCHITECTURE_PANORAMA.md")
                        or _skip("docs/internal"))


if __name__ == "__main__":
    unittest.main()
