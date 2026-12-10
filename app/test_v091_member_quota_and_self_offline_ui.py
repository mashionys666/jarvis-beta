"""Acceptance coverage for the Host quota panel and member-owned sealed standby keys."""

from __future__ import annotations

import base64
import json
import re
import secrets
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import peer_bridge
from app.peer_bridge import PeerRelayClient, PeerRelayError
from core.cloud_task_lease import OFFLINE_QUOTA_NOTICE, SLOT_PAUSED_NOTICE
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

    def _assert_redacted(self, response):
        self.assertNotIn("offline_api_key", response)
        self.assertNotIn(self.member_key, json.dumps(response))

    def test_member_status_set_edit_and_clear_preserve_quota_and_credentials(self):
        status = self.member_client.post(_SELF_OFFLINE, {})
        self.assertEqual(status["slot"], self.tenant["slot"])
        self.assertEqual(status["daily_offline_limit"], 40)
        self.assertFalse(status["has_offline_api_key"])
        self.assertEqual(status["relay_box_pubkey_hex"], self.hub._box_public)
        self._assert_redacted(status)
        self.host_client.post(_ADMIN, {"action": "set_policy", "slot": "member", "role": "codev", "daily_offline_limit": 1})
        records = read_private_json(self.registry, [])
        records[0]["extension_metadata"] = {"version": 1}
        write_private_json(self.registry, records)
        before = records[0]

        quota = self.relay_dir / "memory" / "tenants" / "member" / "offline_quota.json"
        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", autospec=True) as call:
            call.return_value = SimpleNamespace(text="answer")
            self.assertEqual(self.hub.offline(self._member_slot(), "shared", []), "answer\n——DeepSeek")
            self.assertEqual(call.call_args.args[0].env["DOMESTIC_API_KEY"], self.host_key)
            self.assertEqual(read_private_json(quota, {})["shared"], 1)

            payload = {"offline_api_key": f"  {self.member_key}  ", "offline_base_url": "https://member-model.invalid/v1",
                       "offline_model": "member-model"}
            result = self.member_client.post(_SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed(payload)})
            self.assertTrue(result["has_offline_api_key"])
            self._assert_redacted(result)
            stored = read_private_json(self.registry, [])[0]
            self.assertEqual(stored, {**before, **payload, "offline_api_key": self.member_key})
            self.assertEqual(self.hub.offline(self._member_slot(), "own", []), "answer\n——member-model")
            transport = call.call_args.args[0]
            self.assertEqual(transport.env["DOMESTIC_API_KEY"], self.member_key)
            self.assertEqual(transport._resolve_endpoint(), "https://member-model.invalid/v1/chat/completions")
            self.assertEqual(call.call_args.kwargs["model"], "member-model")
            usage = read_private_json(quota, {})
            self.assertEqual((usage["shared"], usage["byok"]), (1, 1))

            edit = {"offline_api_key": " ", "offline_base_url": "", "offline_model": ""}
            self.member_client.post(_SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed(edit)})
            self.assertEqual(self._member_slot()["offline_api_key"], self.member_key)
            self.hub.offline(self._member_slot(), "use default standby", [])
            self.assertEqual(call.call_args.args[0]._resolve_endpoint(), "https://api.deepseek.com/v1/chat/completions")
            self.assertEqual(call.call_args.kwargs["model"], "deepseek-chat")

            status = self.member_client.post(_SELF_OFFLINE, {"action": "status"})
            self.assertTrue(status["has_offline_api_key"])
            self._assert_redacted(status)
            result = self.member_client.post(_SELF_OFFLINE, {"action": "clear"})
            self.assertFalse(result["has_offline_api_key"])
            self._assert_redacted(result)
            self.assertEqual(read_private_json(self.registry, [])[0], {**before, **dict.fromkeys(_OFFLINE_FIELDS, "")})
            self.assertEqual(self.hub.offline(self._member_slot(), "shared again", []), OFFLINE_QUOTA_NOTICE)
            self.assertEqual(call.call_count, 3)

    def test_self_offline_rejects_wrong_identity_envelope_and_policy(self):
        self._reject(self.host_client, _SELF_OFFLINE, {}, 403, "tenant_required")
        outsider = self._client(self.root / "outsider")
        self._reject(outsider, _SELF_OFFLINE, {}, 403)
        invitation = self.host_client.pair_create()
        outsider.pair_claim(invitation["code"])
        self._reject(outsider, _SELF_OFFLINE, {}, 403, "tenant_required")

        raw = canonical_json({"action": "clear"})
        headers = sign_peer_http_request("POST", _SELF_OFFLINE, raw, data_dir=outsider.data_dir)
        headers["X-Jarvis-Id"] = self.member["instance_id"]
        request = urllib.request.Request(self.relay_url + _SELF_OFFLINE, raw, headers)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        with caught.exception as response:
            self.assertEqual(response.code, 403)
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

        payload = {"offline_api_key": self.member_key, "offline_base_url": "http://member-model.invalid/v1",
                   "offline_model": "member-model"}
        with mock.patch.object(peer_bridge._DIRECT, "open", wraps=peer_bridge._DIRECT.open) as opened:
            status, saved = self._local_post(cockpit, "self-offline/save", payload)
        self.assertEqual(status, 200)
        self.assertTrue(saved["bound"])
        self.assertTrue(saved["has_offline_api_key"])
        self._assert_redacted(saved)
        self.assertEqual(saved.pop("relay_box_pubkey_hex"), self.hub._box_public)
        outbound = [call.args[0] for call in opened.call_args_list]
        self.assertEqual([request.selector for request in outbound], [_SELF_OFFLINE, _SELF_OFFLINE])
        self.assertEqual(json.loads(outbound[0].data), {"action": "status"})
        wire = json.loads(outbound[1].data)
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
        self.assertEqual(self.hub.offline(self._member_slot(), "blocked shared", []), OFFLINE_QUOTA_NOTICE)
        self.member_client.post(_SELF_OFFLINE, {"action": "set", "sealed_offline": self._sealed({"offline_api_key": self.member_key})})
        with mock.patch.object(cloud_peer_wecom.DomesticChatTransport, "call", return_value=SimpleNamespace(text="own")) as call:
            self.assertEqual(self.hub.offline(self._member_slot(), "allowed BYOK", []), "own\n——DeepSeek")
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
            self.assertEqual(self.hub.offline(self._member_slot(), "resumed BYOK", []), "own\n——DeepSeek")
            self.assertEqual(call.call_count, 2)
        self.host_client.post(_ADMIN, {"action": "set_policy", "slot": "member", "role": "codev"})
        self.assertEqual(self.member_client.post(_ADMIN, {"action": "list"})["caller_role"], "codev")
        self.assertEqual(self._local_post(member_ui, "slots/list"), hidden)
        self._reject(self.member_client, _ADMIN, {"action": "set_policy", **policy}, 403, "founder_required")


class CockpitPanelTests(unittest.TestCase):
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
