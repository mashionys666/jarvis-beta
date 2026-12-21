"""Acceptance coverage for the Host quota panel and member-owned sealed standby keys."""

from __future__ import annotations

import base64
import json
import re
import secrets
import shutil
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core import peer_relay
from core import proc as jarvis_proc
from app import peer_bridge
from app.peer_bridge import PeerRelayClient, PeerRelayError
from core.cloud_task_lease import OFFLINE_KEY_REQUIRED, OFFLINE_QUOTA_NOTICE, SLOT_PAUSED_NOTICE
from core.identity import canonical_json, ensure_agent_identity, read_private_json, sign_peer_http_request, write_private_json
from core.peer_crypto import open_from_primary, seal_for_relay, tenant_self_offline_aad
from core.peer_settings import save_relay_settings
from scripts import cloud_peer_hub, cloud_peer_wecom
from scripts.cloud_node import _RateGuard, make_cloud_handler
from scripts.cockpit_server import COOKIE_NAME, CockpitAuthManager, CockpitHttpServer

_ADMIN = "/api/diplomat/admin/slots"
_SELF_OFFLINE = "/api/tenant/self-offline"
_OFFLINE_FIELDS = {"offline_api_key", "offline_base_url", "offline_model"}
_ROOT = Path(__file__).resolve().parents[1]


class MemberOfflineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.host_dir = self.root / "host"
        self.member_dir = self.root / "member"
        self.relay_dir = self.root / "relay"
        self.registry = self.relay_dir / "memory" / "cloud_tenants.json"
        self.host = ensure_agent_identity(self.host_dir)
        self.member = ensure_agent_identity(self.member_dir)
        self.host_key = secrets.token_hex(16)
        self.member_key = secrets.token_hex(16)
        self.env = {
            "JARVIS_PRIMARY_INSTANCE_ID": self.host["instance_id"],
            "DOMESTIC_API_KEY": self.host_key,
            "DOMESTIC_BASE_URL": "https://host-model.invalid/v1",
            "DOMESTIC_MODEL": "host-model",
        }
        self.hub = cloud_peer_hub.PeerHub(self.relay_dir, env=self.env, wecom=mock.Mock(), poll_timeout=0)
        self.addCleanup(self.hub.close)
        self.tenant = cloud_peer_hub.upsert_tenant({
            "slot": "member", "instance_id": self.member["instance_id"], "pubkey_hex": self.member["pubkey_hex"],
            "agent_name": "Fixture member", "owner_userid": "member", "wecom_corp_id": "fixture-corp",
            "wecom_agent_id": "102", "wecom_secret": secrets.token_hex(16), "wecom_token": secrets.token_hex(16),
            "wecom_aes_key": base64.b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("="),
        }, data_dir=self.relay_dir)
        self.enterContext(mock.patch("scripts.cloud_node._record_waf_event"))
        relay = ThreadingHTTPServer(("127.0.0.1", 0), make_cloud_handler("fixture-mobile", _RateGuard(), peer_hub=self.hub))
        self.relay_url = self._serve(relay)
        self.host_client = self._client(self.host_dir)
        self.member_client = self._client(self.member_dir, bridge=True)
        self.host_client.register_self()

    def _serve(self, server):
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def _client(self, data_dir, bridge=False):
        save_relay_settings(self.relay_url, bridge, data_dir=data_dir)
        return PeerRelayClient(data_dir=data_dir)

    def _cockpit(self, data_dir):
        auth = CockpitAuthManager(data_dir / "auth.json")
        _, cookie, _ = auth.setup_initial_password("fixture-password")
        server = CockpitHttpServer(("127.0.0.1", 0), auth_manager=auth, data_dir=data_dir, env_path=data_dir / ".env",
                                   config_path=data_dir / "brain.json", enable_auto_shutdown=False)
        return self._serve(server) + "/api/identity/", {"X-Cockpit-Req": "1", "Cookie": f"{COOKIE_NAME}={cookie}"}

    def _local_post(self, cockpit, path, body=None):
        url, headers = cockpit
        request = urllib.request.Request(url + path, canonical_json(body or {}), {**headers, "Content-Type": "application/json"})
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.code, json.load(response)

    def _reject(self, client, route, payload, status, error=None):
        with self.assertRaises(PeerRelayError) as caught:
            client.post(route, payload, timeout=5)
        self.assertEqual(caught.exception.status, status)
        if error:
            self.assertEqual(str(caught.exception), error)

    def _sealed(self, payload, *, aad=None):
        if aad is None:
            aad = tenant_self_offline_aad(self.member["instance_id"], self.member["pubkey_hex"])
        return seal_for_relay(self.hub._box_public, payload, aad=aad)

    def _member_slot(self):
        return self.hub._tenant(self.member["instance_id"])

    def _grant(self, limit=1):
        member = self.host_client.post(_ADMIN, {"action": "list"})["slots"][0]
        return {"slot": member["slot"], "shared_offline": True,
                "binding_id": member["binding_id"], "daily_offline_limit": limit}

    def _assert_redacted(self, response):
        self.assertNotIn("offline_api_key", response)
        self.assertNotIn(self.member_key, json.dumps(response))

    def test_standby_switches_survive_restarts_and_do_not_grant_group_privileges(self):
        from core import cloud_standby_brain as brain

        founder, member = self._cockpit(self.host_dir), self._cockpit(self.member_dir)
        self.assertEqual(self._local_post(founder, "slots/list")[1]["group_kind"], "standard")
        self.env["JARVIS_GROUP_KIND"] = "development"
        self.assertEqual(self._local_post(founder, "slots/list")[1]["group_kind"], "development")
        self.assertNotEqual(self._local_post(member, "slots/standby", {"enabled": False})[0], 200)
        self.assertNotEqual(self._local_post(member, "self-offline/save", {"enabled": True})[0], 200)
        self.assertEqual(self._local_post(founder, "slots/policy", self._grant())[0], 200)
        before = self._member_slot()
        with mock.patch.object(cloud_peer_hub, "isolated_offline") as call:
            status, saved = self._local_post(member, "self-offline/save", {"enabled": False})
            self.assertEqual(status, 200)
            self.assertFalse(saved["standby_enabled"])
            self.assertTrue(saved["shared_offline"])
            self.assertIn("关闭", self.hub.offline(before, "test", []))
            call.assert_not_called()
            self.assertFalse(self._local_post(founder, "slots/standby", {"enabled": False})[1]["standby_enabled"])
            brain.set_cloud_brain_preference("deepseek", data_dir=self.relay_dir, env=self.env)
            fake = mock.Mock()
            self.assertIsNone(brain.infer_cloud_brain([], data_dir=self.relay_dir, env=self.env, opener=fake))
            fake.open.assert_not_called()
            self.assertTrue(self._local_post(member, "self-offline/save", {"enabled": True})[1]["standby_enabled"])
            self.hub.offline(self._member_slot(), "test", [])
            call.assert_called_once()
            self.assertFalse(self._local_post(founder, "slots/list")[1]["standby_enabled"])
        self.env.pop("DOMESTIC_API_KEY")
        self.assertNotEqual(self._local_post(founder, "slots/standby", {"enabled": True})[0], 200)
        self.assertNotEqual(self._local_post(founder, "slots/policy", self._grant())[0], 200)
        self.assertFalse(self._local_post(member, "self-offline/status")[1]["standby_ready"])

    def test_host_handoff_is_independent_of_member_bridge_and_model_key(self):
        from core.peer_settings import get_relay_settings, host_handoff_enabled
        from core.schedule.outbox_sync import _handoff_enabled

        self.env.pop("DOMESTIC_API_KEY")
        self.env.update(WECOM_CORP_ID="fixture-host", WECOM_AGENT_ID="101",
                        WECOM_SECRET="fixture-secret", WECOM_ALLOW_USER="host")
        founder = self._cockpit(self.host_dir)
        body = {"enabled": True, "url": self.relay_url}
        self.assertFalse(_handoff_enabled(self.host_dir))
        self.assertNotEqual(self._local_post(self._cockpit(self.member_dir), "slots/handoff", body)[0], 200)
        self.assertEqual(self._local_post(founder, "slots/handoff", body)[0], 200)
        self.assertTrue(_handoff_enabled(self.host_dir))
        self.assertFalse(get_relay_settings(self.host_dir)[1])
        self.assertTrue(self._local_post(founder, "slots/list")[1]["handoff"])
        save_relay_settings("https://new.invalid", False, data_dir=self.host_dir)
        self.assertFalse(host_handoff_enabled(self.host_dir, self.relay_url))
        self.assertFalse(_handoff_enabled(self.host_dir))

    def test_group_label_never_proves_creator_and_contributors_only_see_totals(self):
        founder, member = self._cockpit(self.host_dir), self._cockpit(self.member_dir)
        grant = self._grant()
        request = {"binding_id": grant["binding_id"], "slot": grant["slot"], "role": "codev"}
        self.assertNotEqual(self._local_post(founder, "slots/policy", request)[0], 200)
        self.env["JARVIS_GROUP_KIND"] = "development"
        with mock.patch("core.theme.is_creator_active", return_value=False):
            result = self._local_post(founder, "slots/list")[1]
            self.assertFalse(result["creator"])
            self.assertEqual(result["health"], {"queued": 0, "accepted": 0, "unconfirmed": 0})
        self.assertEqual(self._local_post(founder, "slots/policy", request)[0], 200)
        result = self._local_post(member, "slots/list")[1]
        self.assertEqual(set(result), {"ok", "slots", "is_host", "health"})
        self.assertFalse(result["is_host"])
        self.assertEqual(result["slots"], [])
        self.assertEqual(self.member_client.post(_ADMIN, {"action":"list"})["slots"], [])
        self.assertNotEqual(self._local_post(member, "slots/policy", grant)[0], 200)
        self.assertEqual(self._local_post(founder, "slots/policy", {**request, "role":"member"})[0], 200)
        self.assertNotIn("health", self._local_post(member, "slots/list")[1])

    def test_status_question_never_consumes_the_members_allowance(self):
        self.host_client.post(_ADMIN, {"action":"set_policy", **self._grant()})
        with mock.patch.object(cloud_peer_hub, "isolated_offline", return_value="answer") as call:
            self.assertIn("未调用模型", self.hub.offline(self._member_slot(), "/status", []))
            self.assertEqual(self.hub.offline(self._member_slot(), "hello", []), "answer")
            self.assertEqual(self.hub.offline(self._member_slot(), "hello", []), OFFLINE_QUOTA_NOTICE)
        call.assert_called_once()

    def test_legacy_limit_is_not_a_grant_and_revocation_beats_a_queued_task(self):
        records = read_private_json(self.registry, [])
        records[0].pop("shared_offline")
        records[0]["daily_offline_limit"] = 40
        write_private_json(self.registry, records)
        cockpit = self._cockpit(self.host_dir)
        self.assertEqual(self._local_post(cockpit, "slots/list")[1]["slots"][0]["daily_offline_limit"], 0)
        legacy = {"slot": "member", "daily_offline_limit": 40}
        self._reject(self.host_client, _ADMIN, {"action": "set_policy", **legacy}, 400)
        self._reject(self.host_client, _ADMIN, {"action": "set_policy", **legacy, "shared_offline": True}, 400)
        grant = self._grant(2)
        self._reject(self.member_client, _ADMIN, {"action": "set_policy", **grant}, 403)
        self._reject(self.member_client, _SELF_OFFLINE, {
            "action": "set", "sealed_offline": self._sealed({"shared_offline": True}),
        }, 400)
        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", autospec=True) as call:
            call.return_value = SimpleNamespace(text="ok", model="provider-choice")
            self.assertEqual(self.hub.offline(self._member_slot(), "old limit", []), OFFLINE_KEY_REQUIRED)
            call.assert_not_called()
            self.assertEqual(self._local_post(cockpit, "slots/policy", grant)[0], 200)
            queued = self._member_slot()
            self.assertTrue(self.member_client.post(_SELF_OFFLINE, {})["shared_offline"])
            self.assertEqual(self.hub.offline(queued, "approved", []), "ok\n——provider-choice")
            self.assertEqual(call.call_args.args[0].env["DOMESTIC_API_KEY"], self.host_key)
            revoke = {**grant, "shared_offline": False, "daily_offline_limit": 0}
            self.assertEqual(self._local_post(cockpit, "slots/policy", revoke)[0], 200)
            self.assertFalse(self.member_client.post(_SELF_OFFLINE, {})["shared_offline"])
            self.assertEqual(self.hub.offline(queued, "queued", []), OFFLINE_KEY_REQUIRED)
            self.assertEqual(self._local_post(cockpit, "slots/policy", grant)[0], 200)
            self.hub.offline(self._member_slot(), "second", [])
            self.assertEqual(self.hub.offline(self._member_slot(), "over limit", []), OFFLINE_QUOTA_NOTICE)
            self.assertEqual(call.call_count, 2)

    def test_rebinding_owner_invalidates_saved_grant_and_member_key(self):
        grant = {"action": "set_policy", **self._grant()}
        self.host_client.post(_ADMIN, grant)
        previous = self._member_slot()
        rebound = cloud_peer_hub.upsert_tenant(dict(previous, owner_userid="next"), data_dir=self.relay_dir)
        self.assertFalse(rebound["shared_offline"])
        self.assertEqual(rebound["daily_offline_limit"], 0)
        self._reject(self.host_client, _ADMIN, grant, 409)
        self.assertEqual(self.hub.offline(previous, "stale", []), OFFLINE_KEY_REQUIRED)
        self.member_client.post(_SELF_OFFLINE, {
            "action": "set", "sealed_offline": self._sealed({"offline_api_key": self.member_key}),
        })
        self._reject(self.host_client, _ADMIN, {"action": "set_policy", **self._grant()}, 409)
        previous = self._member_slot()
        rebound = cloud_peer_hub.upsert_tenant(dict(previous, wecom_agent_id="103"), data_dir=self.relay_dir)
        self.assertFalse(rebound["offline_api_key"])
        self.assertFalse(rebound["shared_offline"])
        self.assertEqual(self.hub.offline(previous, "stale", []), OFFLINE_KEY_REQUIRED)

    def test_cloud_credential_redirect_never_reaches_second_endpoint(self):
        from core.watergate import WatergateUnavailable, _post_json_with_proxy_compat

        forwarded = []

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", "/unrelated-provider")
                self.end_headers()

            def do_GET(self):
                forwarded.append(self.path)
                self.send_error(403)

        origin = self._serve(ThreadingHTTPServer(("127.0.0.1", 0), Redirect))
        with self.assertRaises(WatergateUnavailable):
            _post_json_with_proxy_compat(origin + "/chat", {"Authorization": "Bearer fixture"}, {},
                                         provider="domestic", env={}, overseas=False, timeout_sec=3)
        self.assertEqual(forwarded, [])

    def test_standby_history_cannot_cross_owner_and_member_endpoints(self):
        queue = self.hub._owners

        def fallback(text):
            task = queue.enqueue(self._member_slot(), {"MsgId": secrets.token_hex(6), "MsgType": "text", "Content": text})
            queue._fallback(queue.pending[task])

        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", autospec=True) as call:
            call.return_value = SimpleNamespace(text="ok")
            fallback("unauthorized-turn")
            call.assert_not_called()
            self.host_client.post(_ADMIN, {"action": "set_policy", **self._grant(2)})
            fallback("host-turn")
            self.assertNotIn("unauthorized-turn", call.call_args.kwargs["system_instruction"])
            fallback("second-host-turn")
            self.assertIn("host-turn", call.call_args.kwargs["system_instruction"])
            self.member_client.post(_SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed({
                "offline_api_key": self.member_key, "offline_base_url": "https://member.invalid/v1",
            })})
            fallback("member-turn")
            self.assertNotIn("host-turn", call.call_args.kwargs["system_instruction"])
            self.assertEqual(call.call_count, 3)

    def test_cannot_redirect_shared_or_member_key_to_another_origin(self):
        self.host_client.post(_ADMIN, {"action": "set_policy", **self._grant()})
        records = read_private_json(self.registry, [])
        records[0].update(offline_model="old-member-model", offline_base_url="https://old.invalid/v1")
        write_private_json(self.registry, records)
        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", autospec=True) as call:
            call.return_value = SimpleNamespace(text="ok")
            self.hub.offline(self._member_slot(), "authorized", [])
            self.assertEqual(call.call_args.kwargs["model"], self.env["DOMESTIC_MODEL"])
            self.assertEqual(call.call_args.args[0]._resolve_endpoint(), "https://host-model.invalid/v1/chat/completions")
        for base in ("https://localhost/v1", "https://127.0.0.1/v1", "https://@evil.invalid", "https://a.invalid/?k=x"):
            self._reject(self.member_client, _SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed({
                "offline_api_key": self.member_key, "offline_base_url": base,
            })}, 400)
        self.member_client.post(_SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed({
            "offline_api_key": self.member_key, "offline_base_url": "https://owned.invalid/v1",
        })})
        self._reject(self.host_client, _ADMIN, {
            "action": "set_policy", "slot": "member", "offline_base_url": "https://other.invalid",
        }, 400)
        self._reject(self.member_client, _SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed({
            "offline_base_url": "https://other.invalid",
        })}, 400)
        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", autospec=True) as call:
            call.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                self.hub.offline(self._member_slot(), "member failure", [])
            call.assert_called_once()
            env = call.call_args.args[0].env
            self.assertNotIn(self.host_key, str(env))
            self.assertEqual(env["DOMESTIC_API_KEY"], self.member_key)
            self.assertEqual(env["DOMESTIC_BASE_URL"], "https://owned.invalid/v1")

    def test_member_key_ends_sharing_without_erasing_usage_or_credentials(self):
        status = self.member_client.post(_SELF_OFFLINE, {})
        self.assertEqual(status["slot"], self.tenant["slot"])
        self.assertEqual(status["daily_offline_limit"], 0)
        self.assertFalse(status["shared_offline"])
        self.assertFalse(status["has_offline_api_key"])
        self.assertEqual(status["relay_box_pubkey_hex"], self.hub._box_public)
        self._assert_redacted(status)
        self.host_client.post(_ADMIN, {"action": "set_policy", **self._grant(), "role": "codev"})
        records = read_private_json(self.registry, [])
        records[0]["extension_metadata"] = {"version": 1}
        write_private_json(self.registry, records)
        before = records[0]

        quota = self.relay_dir / "memory" / "tenants" / "member" / "offline_quota.json"
        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", autospec=True) as call:
            call.return_value = SimpleNamespace(text="answer")
            self.assertEqual(self.hub.offline(self._member_slot(), "shared", []), "answer\n——host-model")
            self.assertEqual(call.call_args.args[0].env["DOMESTIC_API_KEY"], self.host_key)
            self.assertEqual(read_private_json(quota, {})["shared"], 1)

            payload = {"offline_api_key": f"  {self.member_key}  ", "offline_base_url": "https://member-model.invalid/v1",
                       "offline_model": "member-model"}
            result = self.member_client.post(_SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed(payload)})
            self.assertTrue(result["has_offline_api_key"])
            self._assert_redacted(result)
            stored = read_private_json(self.registry, [])[0]
            before.update(shared_offline=False, daily_offline_limit=0)
            self.assertEqual(stored, {**before, **payload, "offline_api_key": self.member_key})
            self.assertEqual(self.hub.offline(self._member_slot(), "own", []), "answer\n——member-model")
            transport = call.call_args.args[0]
            self.assertEqual(transport.env["DOMESTIC_API_KEY"], self.member_key)
            self.assertEqual(transport._resolve_endpoint(), "https://member-model.invalid/v1/chat/completions")
            self.assertEqual(call.call_args.kwargs["model"], "member-model")
            usage = read_private_json(quota, {})
            self.assertEqual((usage["shared"], usage["byok"]), (1, 1))

            edit = {"offline_api_key": " ", "offline_base_url": "", "offline_model": ""}
            self._reject(self.member_client, _SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed(edit)}, 400)
            self.assertEqual(self._member_slot()["offline_base_url"], payload["offline_base_url"])
            edit["offline_api_key"] = self.member_key
            self.member_client.post(_SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed(edit)})
            self.assertEqual(self._member_slot()["offline_api_key"], self.member_key)
            self.hub.offline(self._member_slot(), "use default standby", [])
            self.assertEqual(call.call_args.args[0]._resolve_endpoint(), "https://api.deepseek.com/v1/chat/completions")
            self.assertEqual(call.call_args.kwargs["model"], "deepseek-flash")

            status = self.member_client.post(_SELF_OFFLINE, {"action": "status"})
            self.assertTrue(status["has_offline_api_key"])
            self._assert_redacted(status)
            result = self.member_client.post(_SELF_OFFLINE, {"action": "clear"})
            self.assertFalse(result["has_offline_api_key"])
            self._assert_redacted(result)
            self.assertEqual(read_private_json(self.registry, [])[0], {**before, **dict.fromkeys(_OFFLINE_FIELDS, "")})
            self.assertEqual(self.hub.offline(self._member_slot(), "shared again", []), OFFLINE_KEY_REQUIRED)
            self.assertEqual(call.call_count, 3)

    def test_self_offline_rejects_wrong_identity_envelope_and_policy(self):
        self._reject(self.host_client, _SELF_OFFLINE, {}, 403, "tenant_required")
        outsider = self._client(self.root / "outsider")
        self._reject(outsider, _SELF_OFFLINE, {}, 403)
        invitation = self.host_client.pair_create()
        outsider.pair_claim(invitation["code"])
        self._reject(outsider, _SELF_OFFLINE, {}, 403, "tenant_required")

        from app.relay_test_support import relay_wire
        raw, _ = relay_wire(self.hub, _SELF_OFFLINE, {"action": "clear"}, outsider.data_dir)
        headers = sign_peer_http_request("POST", _SELF_OFFLINE, raw, data_dir=outsider.data_dir)
        headers["X-Jarvis-Id"] = self.member["instance_id"]
        request = urllib.request.Request(self.relay_url + _SELF_OFFLINE, raw, headers)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        with caught.exception as response:
            self.assertEqual(response.code, 400)
        self._reject(self.member_client, _SELF_OFFLINE, {"instance_id": self.host["instance_id"]}, 403)

        data = {"offline_api_key": self.member_key}
        cases = [
            ({"action": "set", "sealed_offline": self._sealed(data, aad=b"wrong AAD")}, "invalid_request"),
            ({"action": "set", "sealed_offline": self._sealed({})}, "请填写有效的离线 API Key。"),
            ({"action": "set", "sealed_offline": self._sealed({**data, "paused": False})}, "invalid_self_offline_fields"),
            ({"action": "set", "sealed_offline": self._sealed({**data, "daily_offline_limit": 500})},
             "invalid_self_offline_fields"),
            ({"action": "status", "paused": False}, "invalid_self_offline_action"),
            ({"action": "clear", "daily_offline_limit": 500}, "invalid_self_offline_action"),
            ({"action": "set", "offline_api_key": self.member_key}, "invalid_self_offline_action"),
        ]
        for payload, error in cases:
            self._reject(self.member_client, _SELF_OFFLINE, payload, 400, error)
        for bad in (
            {"offline_base_url": "ftp://standby.invalid"}, {"offline_base_url": "http://" + "a" * 250},
            {"offline_base_url": "http://standby.invalid\n/path"}, {"offline_model": "a" * 129},
            {"offline_model": "model\x00name"},
        ):
            with self.subTest(bad=bad):
                self._reject(self.member_client, _SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed({**data, **bad})}, 400)
        self.assertEqual(self._member_slot(), self.tenant)

    def test_cockpit_member_saves_a_sealed_envelope_and_verifies_the_relay_pin(self):
        cockpit = self._cockpit(self.member_dir)
        status, unbound = self._local_post(self._cockpit(self.host_dir), "self-offline/status")
        self.assertEqual((status, unbound), (200, {"ok": True, "bound": False}))
        no_cookie = (cockpit[0], {"X-Cockpit-Req": "1"})
        self.assertEqual(self._local_post(no_cookie, "self-offline/status")[0], 401)

        payload = {"offline_api_key": self.member_key, "offline_base_url": "https://member-model.invalid/v1",
                   "offline_model": "member-model"}
        with mock.patch.object(peer_relay._DIRECT, "open", wraps=peer_relay._DIRECT.open) as opened:
            status, saved = self._local_post(cockpit, "self-offline/save", payload)
        self.assertEqual(status, 200)
        self.assertTrue(saved["bound"])
        self.assertTrue(saved["has_offline_api_key"])
        self._assert_redacted(saved)
        self.assertEqual(saved.pop("relay_box_pubkey_hex"), self.hub._box_public)
        from core.secure_relay import HELLO, open_request
        outbound = [call.args[0] for call in opened.call_args_list if call.args[0].selector != HELLO]
        self.assertEqual([request.selector for request in outbound], [_SELF_OFFLINE, _SELF_OFFLINE])
        plain = [open_request(self.hub._box_private, _SELF_OFFLINE, self.member["instance_id"],
                              json.loads(req.data))[0] for req in outbound]
        self.assertEqual(plain[0], {"action": "status"})
        wire = plain[1]
        self.assertEqual(set(wire), {"action", "sealed_offline"})
        self.assertNotIn(self.member_key.encode("utf-8"), outbound[1].data)
        aad = tenant_self_offline_aad(self.member["instance_id"], self.member["pubkey_hex"])
        self.assertEqual(open_from_primary(self.hub._box_private, wire["sealed_offline"], aad=aad), payload)

        self.assertEqual(self._local_post(cockpit, "self-offline/status"), (200, saved))
        with mock.patch.object(self.hub, "_box_public", "01" * 32):
            self.assertEqual(self._local_post(cockpit, "self-offline/status")[0], 502)
            self.assertEqual(self._local_post(cockpit, "self-offline/save", payload)[0], 502)
        self.assertEqual(self._local_post(cockpit, "self-offline/save", {"clear": True, "paused": False})[0], 400)
        status, cleared = self._local_post(cockpit, "self-offline/save", {"clear": True})
        self.assertEqual(status, 200)
        self.assertTrue(cleared["bound"])
        self.assertFalse(cleared["has_offline_api_key"])
        self.assertEqual(cleared["offline_base_url"], "")
        self.assertEqual(cleared["offline_model"], "")

    def test_host_cockpit_controls_quota_and_pause_and_revokes_active_lease(self):
        host_ui = self._cockpit(self.host_dir)
        member_ui = self._cockpit(self.member_dir)
        standalone = self.root / "standalone"
        save_relay_settings("", False, data_dir=standalone)
        hidden = (200, {"ok": True, "is_host": False, "slots": []})
        self.assertEqual(self._local_post(self._cockpit(standalone), "slots/list"), hidden)
        self.assertEqual(self._local_post(member_ui, "slots/list"), hidden)
        host_status, host_view = self._local_post(host_ui, "slots/list")
        self.assertEqual(host_status, 200)
        self.assertTrue(host_view["is_host"])
        self.assertEqual([slot["slot"] for slot in host_view["slots"]], ["member"])
        policy = {"slot": "member", "daily_offline_limit": 0}
        self._reject(self.member_client, _ADMIN, {"action": "set_policy", **policy}, 403)
        self.assertEqual(self._local_post(member_ui, "slots/policy", policy)[0], 403)
        for invalid in ({"daily_offline_limit": -1}, {"daily_offline_limit": 501}, {"daily_offline_limit": True},
                        {"daily_offline_limit": "5"}, {"paused": 1}, {"offline_api_key": self.member_key}):
            self.assertEqual(self._local_post(host_ui, "slots/policy", {**policy, **invalid})[0], 400)

        status, update = self._local_post(host_ui, "slots/policy", policy)
        self.assertEqual(status, 200)
        self.assertEqual(update["slot"]["daily_offline_limit"], 0)
        self.assertEqual(self.hub.offline(self._member_slot(), "blocked shared", []), OFFLINE_KEY_REQUIRED)
        self.member_client.post(_SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed({"offline_api_key": self.member_key})})
        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", return_value=SimpleNamespace(text="own")) as call:
            self.assertEqual(self.hub.offline(self._member_slot(), "allowed BYOK", []), "own\n——deepseek-flash")
            self.member_client.poll(True)
            task_id = self.hub._owners.enqueue(self._member_slot(), {"MsgId": "fixture-task", "MsgType": "text", "Content": "lease"})
            claimed = self.member_client.poll(True)["tasks"][0]
            self.assertEqual(task_id, claimed["task_id"])

            status, paused = self._local_post(host_ui, "slots/policy", {"slot": "member", "paused": True})
            self.assertEqual(status, 200)
            self.assertTrue(paused["slot"]["paused"])
            self.assertTrue(paused["slot"]["has_offline_api_key"])
            self._assert_redacted(paused["slot"])
            self._assert_redacted(self._local_post(host_ui, "slots/list")[1]["slots"][0])
            self.assertNotIn(task_id, self.hub._owners.pending)
            self._reject(self.member_client, "/api/tenant/lease_renew",
                         {"task_id": task_id, "lease_epoch": claimed["lease_epoch"]}, 409, "lease_expired")
            self.assertEqual(self.hub.offline(self._member_slot(), "blocked BYOK", []), SLOT_PAUSED_NOTICE)
            self.member_client.post(_SELF_OFFLINE, {"action": "clear"})
            member_status = self.member_client.post(_SELF_OFFLINE, {
                "action": "set", "sealed_offline": self._sealed({"offline_api_key": self.member_key}),
            })
            self.assertTrue(member_status["paused"])
            self.assertEqual(member_status["daily_offline_limit"], 0)
            status, resumed = self._local_post(host_ui, "slots/policy", {"slot": "member", "paused": False})
            self.assertEqual(status, 200)
            self.assertFalse(resumed["slot"]["paused"])
            self.assertEqual(self.hub.offline(self._member_slot(), "resumed BYOK", []), "own\n——deepseek-flash")
            self.assertEqual(call.call_count, 2)
        self.host_client.post(_ADMIN, {"action": "set_policy", "slot": "member", "role": "codev"})
        self.assertEqual(self.member_client.post(_ADMIN, {"action": "list"})["caller_role"], "codev")
        self.assertEqual(self._local_post(member_ui, "slots/list"), hidden)
        self._reject(self.member_client, _ADMIN, {"action": "set_policy", **policy}, 403, "founder_required")


class CockpitPanelTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required for cockpit DOM test")
    def test_quota_authorization_requires_member_confirmation_and_revokes_directly(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs');
const source = fs.readFileSync('scripts/cockpit_assets/cockpit_identity.js', 'utf8');
function element(tag) {
  return {
    tag, style: {}, children: [], isConnected: true,
    setAttribute(key, value) { this[key] = value; },
    append(...items) { for (const child of items) { child.parent = this; this.children.push(child); } },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    replaceWith(other) {
      this.parent.children[this.parent.children.indexOf(this)] = other;
      other.parent = this.parent;
      this.isConnected = false;
    },
    find(field, value) {
      if (this[field] === value) return this;
      for (const child of this.children) {
        const result = child.find(field, value);
        if (result) return result;
      }
    },
    checkValidity() { return this.valueAsNumber > 0 && this.valueAsNumber <= 500; }
  };
}
const document = {getElementById: () => null, createElement: element};
const panel = element('div'), member = element('div'), calls = [], prompts = [];
const slot = {agent_name:'Test One', slot:'one', binding_id:'x'.repeat(32), shared_offline:false, daily_offline_limit:0};
const uiT = (key, values) => key.endsWith('confirm') ? JSON.stringify(values) : key;
const showCfgToast = (msg, ok) => assert.notEqual(ok, false, msg);
let accepted = false, dev = false;
const window = {confirm: question => { prompts.push(question); return accepted; }};
async function apiCall(path, method, body) {
  const controls = dev ? {group_kind:'development',health:{queued:1,accepted:3,unconfirmed:0},
                           standby_enabled:true,standby_ready:true,sharing_ready:true,handoff:false} : {};
  if (path.endsWith('/list')) return {ok:true, data:{is_host:true, ...controls, slots:[{...slot}]}};
  if (path.endsWith('/status')) return {ok:true, data:{bound:true, ...slot}};
  if (path.endsWith('/standby') || path.endsWith('/handoff') || path.endsWith('/save')) {
    calls.push(body);
    return {ok:true, data:{bound:true,...slot,standby_enabled:body.enabled}};
  }
  assert.equal(path, '/api/identity/slots/policy');
  calls.push(body);
  Object.assign(slot, body);
  return {ok:true, data:{slot:{...slot}}};
}
const [host, self] = eval(source + '\n[mountHostSlots(panel, () => {}), mountSelfOffline(member)]');
const submit = () => panel.find('tag','form').onsubmit({preventDefault(){}});
(async () => {
  await host('test');
  await self(true);
  assert(member.find('textContent','self_offline.status_local'));
  await submit();
  assert.equal(prompts.length, 0);
  panel.find('tag','input').valueAsNumber = 3;
  await submit();
  assert.equal(calls.length,0);
  assert.deepEqual(JSON.parse(prompts[0]), {name:'Test One', slot:'one', limit:3});
  accepted = true;
  await submit();
  assert.deepEqual(calls[0], {slot:'one', binding_id:slot.binding_id, shared_offline:true, daily_offline_limit:3});
  await self(true);
  assert(member.find('textContent','self_offline.status_shared'));
  await panel.find('textContent','member_slots.revoke').onclick();
  assert.deepEqual(calls[1], {slot:'one', binding_id:slot.binding_id, shared_offline:false, daily_offline_limit:0});
  slot.has_offline_api_key = true;
  await host('test');
  assert(!panel.find('textContent','member_slots.grant'));
  delete slot.shared_offline;
  await host('test');
  assert(panel.find('textContent','member_slots.upgrade'));
  dev = true;
  Object.assign(slot, {standby_enabled:true, standby_ready:true, shared_offline:false, group_kind:'development'});
  await host('test');
  assert(panel.find('textContent','group.development · group.manager'));
  assert(panel.find('textContent','group.share'));
  assert(!panel.find('textContent','group.development · group.creator'));
  const standby = panel.find('role','switch');
  standby.checked=false;
  await standby.onchange();
  assert.deepEqual(calls.at(-1), {enabled:false});
  const handoff = panel.find('textContent','group.handoff').parent.find('role','switch');
  handoff.checked=true;
  await handoff.onchange();
  assert.deepEqual(calls.at(-1), {enabled:true,url:'test'});
  await self(true);
  const personal = member.find('role','switch');
  personal.checked=false;
  await personal.onchange();
  assert.deepEqual(calls.at(-1), {enabled:false});
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = jarvis_proc.run([shutil.which("node"), "-e", script], cwd=_ROOT, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_bilingual_ui_keys_placeholders_and_compiled_panels(self):
        def placeholders(data, parent=""):
            result = {}
            for key, value in data.items():
                path = parent + key
                if isinstance(value, dict):
                    result.update(placeholders(value, path + "."))
                else:
                    result[path] = set(re.findall(r"\{(\w+)\}", value))
            return result

        zh, en = [tomllib.loads((_ROOT / "locales" / lang / "ui.toml").read_text(encoding="utf-8")) for lang in ("zh-CN", "en")]
        self.assertEqual(placeholders(zh), placeholders(en))
        compiled = (_ROOT / "dashboard" / "jarvis_cockpit.html").read_text(encoding="utf-8")
        for marker in ("data-host-slots", "data-self-offline", "'slots/list'", "'slots/policy'",
                       "'self-offline/status'", "'self-offline/save'", "type: 'password'", "textContent"):
            self.assertIn(marker, compiled)
        for lang in (zh, en):
            for section in ("member_slots", "self_offline", "family_wecom"):
                self.assertIn(lang["cockpit"][section]["title"], compiled)
                for text in lang["cockpit"][section].values():
                    self.assertFalse(any(label in text for label in ("亲友", "同事", "开发组", "生父", "家庭管家")))
        cockpit_server = (_ROOT / "scripts" / "cockpit_server.py").read_text(encoding="utf-8")
        self.assertLessEqual(len(cockpit_server.splitlines()), 1579)


if __name__ == "__main__":
    unittest.main()
