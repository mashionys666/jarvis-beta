"""Acceptance coverage for the encrypted, primary-only WeCom wizard."""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from app.peer_bridge import PeerRelayClient, PeerRelayError
from app.tools import execute_structured_tool, get_api_tool_schemas, render_tool_schema
from core.identity import canonical_json, ensure_agent_identity, sign_peer_http_request, update_agent_profile
from core.peer_crypto import load_relay_box_key, open_from_primary, seal_for_relay, tenant_credentials_aad
from core.peer_settings import reset_relay_box_pin, save_relay_settings
from scripts.cloud_node import _RateGuard, make_cloud_handler
from scripts.cloud_peer_hub import PeerHub, list_tenants, upsert_tenant
from scripts.cockpit_identity_api import generate_wecom_callback_credentials
from scripts.cockpit_server import COOKIE_NAME, CockpitAuthManager, CockpitHttpServer
from scripts.wecom_crypto import _aes_encrypt, _sha1_signature

_TENANT = "/api/diplomat/tenant/"


class EnvelopeTests(unittest.TestCase):
    def test_sealed_roundtrip_and_aad_authentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            private, public = load_relay_box_key(root)
            self.assertEqual((private, public), load_relay_box_key(root))
            if os.name != "nt":
                self.assertEqual((root / "memory" / "relay_box_key.json").stat().st_mode & 0o777, 0o600)
            payload = {"wecom_secret": "fixture-secret", "owner_userid": "测试成员"}
            sealed = seal_for_relay(public, payload, aad=b"primary and tenant binding")
            self.assertEqual(open_from_primary(private, sealed, aad=b"primary and tenant binding"), payload)
            self.assertNotEqual(sealed, seal_for_relay(public, payload, aad=b"primary and tenant binding"))
            self.assertNotIn(payload["wecom_secret"], json.dumps(sealed))
            with self.assertRaises(ValueError):
                open_from_primary(private, sealed, aad=b"another tenant binding")

    def test_callback_credentials_format(self):
        result = generate_wecom_callback_credentials()
        self.assertRegex(result["wecom_token"], r"^[A-Za-z0-9]{24}$")
        key = result["wecom_aes_key"]
        self.assertEqual(len(key), 43)
        self.assertEqual(len(base64.b64decode(key + "=", validate=True)), 32)
        self.assertNotEqual(result, generate_wecom_callback_credentials())


class WizardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.primary_dir = self.root / "primary"
        self.peer_dir = self.root / "family"
        self.cloud = self.root / "cloud"
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": "", "JARVIS_DATA_DIR": str(self.primary_dir),
        }))
        self.primary = ensure_agent_identity(self.primary_dir)
        self.peer = update_agent_profile(agent_name="星桥", data_dir=self.peer_dir)
        self.creds = {**generate_wecom_callback_credentials(), "wecom_agent_id": "102", "wecom_secret": "fixture-secret"}
        self.agent_response = {"errcode": 0, "agentid": 102, "allow_userinfos": {"user": [{"userid": "family_member"}]}}
        self.token_response = {"errcode": 0, "access_token": "fixture-access"}
        self.pushes = []
        self.enterContext(mock.patch("scripts.cloud_peer_wecom._http_json", side_effect=self._wecom_request))
        self.enterContext(mock.patch("scripts.cloud_node._record_waf_event"))
        self.hub = PeerHub(self.cloud, env={"JARVIS_PRIMARY_INSTANCE_ID": self.primary["instance_id"],
                                           "WECOM_CORP_ID": "fixture-corp", "WECOM_AGENT_ID": "101"}, poll_timeout=0)
        self.addCleanup(self.hub.close)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_cloud_handler("fixture-mobile", _RateGuard(), peer_hub=self.hub))
        self.url = self._serve(server)
        save_relay_settings(self.url, False, data_dir=self.primary_dir)
        self.client = PeerRelayClient(self.url, data_dir=self.primary_dir)
        self.other = PeerRelayClient(self.url, data_dir=self.peer_dir)
        self.relay_pub = self.client.register_self()["relay_box_pubkey_hex"]
        self.other.pair_claim(self.client.pair_create()["code"])
        self.client.sync_paired_cards()

    def _serve(self, server):
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def _wecom_request(self, url, payload=None, **_):
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query)
        if parts.path == "/cgi-bin/gettoken":
            self.assertEqual(query, {"corpid": ["fixture-corp"], "corpsecret": [self.creds["wecom_secret"]]})
            return self.token_response
        if parts.path == "/cgi-bin/agent/get":
            self.assertEqual(query, {"access_token": ["fixture-access"], "agentid": ["102"]})
            return self.agent_response
        self.assertEqual(parts.path, "/cgi-bin/message/send")
        self.pushes.append(payload)
        return {"errcode": 0}

    def _upsert_payload(self, *, aad=None, credentials=None):
        peer_fields = {key: self.peer[key] for key in ("instance_id", "pubkey_hex", "agent_name")}
        if aad is None:
            aad = tenant_credentials_aad(self.primary["instance_id"], self.peer["instance_id"], self.peer["pubkey_hex"])
        return {**peer_fields, "sealed_credentials": seal_for_relay(self.relay_pub, credentials or self.creds, aad=aad)}

    def _error(self, client, action, body, status):
        with self.assertRaises(PeerRelayError) as failure:
            client.post(_TENANT + action, body)
        self.assertEqual(failure.exception.status, status)
        return str(failure.exception)

    def test_tenant_info_upsert_push_and_primary_auth(self):
        initial = self.client.post(_TENANT + "info", {})
        self.assertEqual(initial["tenants"], [])
        self.assertIs(initial["default_corp_id"], True)
        self.assertEqual(initial["relay_box_pubkey_hex"], self.relay_pub)
        body = self._upsert_payload()
        target = {"instance_id": self.peer["instance_id"]}
        for action, request in (("info", {}), ("upsert", body), ("test-push", target)):
            self._error(self.other, action, request, 403)
        self._error(self.client, "upsert", self._upsert_payload(aad=b"wrong binding"), 400)
        saved = self.client.post(_TENANT + "upsert", body)
        expected_slot = "t-" + re.sub(r"[^a-z0-9]", "", self.peer["instance_id"].lower())[2:12]
        expected_metadata = {**target, "slot": expected_slot, "callback_path": f"/wecom/tenant/{expected_slot}",
                             "owner_userid": "family_member", "agent_name": "星桥", "wecom_agent_id": "102"}
        self.assertEqual({k: saved[k] for k in expected_metadata.keys() - {"instance_id", "wecom_agent_id"}},
                         {k: v for k, v in expected_metadata.items() if k not in {"instance_id", "wecom_agent_id"}})
        self.assertEqual(self.client.post(_TENANT + "info", {})["tenants"], [expected_metadata])
        self.assertEqual(list_tenants(self.cloud)[0]["wecom_corp_id"], "fixture-corp")
        echo = _aes_encrypt(self.creds["wecom_aes_key"], b"callback-ready", "fixture-corp")
        timestamp, nonce = str(int(time.time())), "fixture-callback"
        query = urllib.parse.urlencode({"timestamp": timestamp, "nonce": nonce, "echostr": echo,
                                        "msg_signature": _sha1_signature(self.creds["wecom_token"], timestamp, nonce, echo)})
        with urllib.request.urlopen(self.url + saved["callback_path"] + "?" + query, timeout=3) as response:
            self.assertEqual(response.read(), b"callback-ready")
        self.assertTrue(self.client.post(_TENANT + "test-push", target)["pushed"])
        self.assertEqual(self.pushes[0]["touser"], "family_member")
        self.assertEqual(self.pushes[0]["text"]["content"], "你好，我是星桥，独立企业微信通道已连接就绪！")
        with mock.patch.object(self.hub.wecom, "push", return_value=False):
            failed = self.client.post(_TENANT + "test-push", target)
        self.assertIs(failed["pushed"], False)
        self.assertIn("可见范围", failed["hint"])

    def test_preserves_existing_slot_and_probes_before_writing(self):
        upsert_tenant({**self.creds, **self.peer, "slot": "existing-family", "wecom_corp_id": "fixture-corp",
                       "owner_userid": "former_member", "created_at": 100}, data_dir=self.cloud)
        body = self._upsert_payload()
        self.token_response = {"errcode": 60020, "errmsg": self.creds["wecom_secret"]}
        hint = self._error(self.client, "upsert", body, 400)
        self.assertIn("企业可信 IP", hint)
        self.assertNotIn(self.creds["wecom_secret"], hint)
        self.token_response = {"errcode": 0, "access_token": "fixture-access"}
        for users in ([], [{"userid": "first"}, {"userid": "second"}]):
            self.agent_response["allow_userinfos"]["user"] = users
            self.assertIn("唯一可见成员", self._error(self.client, "upsert", body, 400))
        self.assertEqual(list_tenants(self.cloud)[0]["owner_userid"], "former_member")
        saved = self.client.post(_TENANT + "upsert", self._upsert_payload(
            credentials={**self.creds, "owner_userid": "chosen_member"}
        ))
        self.assertEqual((saved["slot"], saved["owner_userid"]), ("existing-family", "chosen_member"))
        self.assertEqual(list_tenants(self.cloud)[0]["created_at"], 100)

    def test_reused_signed_http_nonce_is_rejected(self):
        path = _TENANT + "info"
        from app.relay_test_support import relay_wire
        raw, _ = relay_wire(self.hub, path, {}, self.primary_dir)
        headers = sign_peer_http_request("POST", path, raw, data_dir=self.primary_dir)
        request = urllib.request.Request(self.url + path, raw, headers)
        with urllib.request.urlopen(request, timeout=3) as response:
            self.assertEqual(response.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    def test_relay_key_change_requires_explicit_reset(self):
        replacement_private, replacement = load_relay_box_key(self.root / "replacement")
        save_relay_settings(self.url, True, data_dir=self.primary_dir)
        with mock.patch.object(self.hub, "_box_public", replacement):
            with self.assertRaisesRegex(PeerRelayError, "公钥已变更"):
                self.client.register_self()
            self.assertTrue(reset_relay_box_pin(self.url, data_dir=self.primary_dir))
            with mock.patch.object(self.hub, "_box_private", replacement_private):
                self.assertEqual(self.client.register_self()["relay_box_pubkey_hex"], replacement)

    def test_cockpit_prepare_sync_and_push_sends_only_a_sealed_envelope(self):
        manager = CockpitAuthManager(self.primary_dir / "auth.json")
        _, session, _ = manager.setup_initial_password("fixture-password")
        server = CockpitHttpServer(("127.0.0.1", 0), auth_manager=manager, data_dir=self.primary_dir,
                                   env_path=self.primary_dir / ".env", enable_auto_shutdown=False)
        url = self._serve(server)
        headers = {"X-Cockpit-Req": "1", "Cookie": f"{COOKIE_NAME}={session}", "Content-Type": "application/json"}

        def cockpit(action, data):
            request = urllib.request.Request(url + "/api/identity/tenant/" + action, canonical_json(data), headers)
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)

        target = {"instance_id": self.peer["instance_id"]}
        prepared = cockpit("prepare", target)
        self.assertEqual(len(prepared["wecom_aes_key"]), 43)
        details = {**target, "relay_url": prepared["relay_url"], "slot": prepared["slot"]}
        with mock.patch.object(PeerRelayClient, "post", autospec=True, side_effect=PeerRelayClient.post) as post:
            saved = cockpit("upsert", {**details, "wecom_agent_id": self.creds["wecom_agent_id"],
                                     "wecom_secret": self.creds["wecom_secret"], "wecom_token": prepared["wecom_token"],
                                     "wecom_aes_key": prepared["wecom_aes_key"]})
        sent = next(call.args[2] for call in post.call_args_list if call.args[1] == _TENANT + "upsert")
        for field in ("wecom_secret", "wecom_token", "wecom_aes_key"):
            self.assertNotIn(field, sent)
            self.assertNotIn(prepared.get(field, self.creds[field]), json.dumps(sent))
        self.assertEqual(saved["callback_url"], prepared["callback_url"])
        self.assertEqual(saved["owner_userid"], "family_member")
        self.assertTrue(cockpit("test-push", details)["pushed"])


class ToolPolicyTests(unittest.TestCase):
    def test_disabled_tools_from_process_dotenv_and_instance_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            other = root / "other"
            other.mkdir()
            (other / "config.toml").write_text('[security]\ndisabled_tools = ["pc_control", "worker_ctl"]\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(root), "JARVIS_ENV_FILE": str(env_path),
                                            "JARVIS_CONFIG_TOML": str(root / "config.toml"), "JARVIS_DISABLED_TOOLS": ""}), mock.patch(
                "app.tools.get_exposed_tool_names", return_value={"worker_ctl"}
            ), mock.patch("app.tools.subprocess.run") as launch:
                def names(data_dir=None):
                    return {tool["function"]["name"] for tool in get_api_tool_schemas(data_dir=data_dir)}

                self.assertTrue({"pc_control", "worker_ctl"} <= names())
                self.assertNotIn("pc_control", names(other))
                self.assertEqual(execute_structured_tool("pc_control", {}, data_dir=other)["status"], "blocked")
                os.environ["JARVIS_DISABLED_TOOLS"] = " PC_CONTROL, worker_ctl, skill_forge "
                self.assertFalse({"pc_control", "worker_ctl"} & names())
                self.assertIn("todo_manage", names())
                self.assertNotIn("skill_forge", render_tool_schema())
                self.assertEqual(execute_structured_tool("worker_ctl", {"action": "status"})["status"], "blocked")
                launch.assert_not_called()
                del os.environ["JARVIS_DISABLED_TOOLS"]
                env_path.write_text("JARVIS_DISABLED_TOOLS=pc_control\n", encoding="utf-8")
                self.assertNotIn("pc_control", names())
                self.assertIn("worker_ctl", names())
                env_path.write_text("", encoding="utf-8")
                self.assertIn("pc_control", names())
