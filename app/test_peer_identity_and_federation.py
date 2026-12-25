"""Federation acceptance tests with temporary identities and a loopback relay."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.diplomat_orchestrator import GenerationPlan, finish_generation, handle_diplomatic_turn
from app.peer_bridge import PeerBridge, PeerRelayClient, PeerRelayError
from core.identity import (
    AmbiguousPeerError, canonical_json, derive_instance_id, ensure_agent_identity, list_peers,
    resolve_peer_by_name, sign_identity_payload, sign_peer_http_request, update_agent_profile, upsert_peer,
    validate_instance_id, verify_identity_payload, verify_peer_http_request,
)
from core.peer_protocol import make_diplomatic_envelope
from core.peer_settings import save_relay_settings

ROOT = Path(__file__).resolve().parent.parent
PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


class _Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.a, self.b = self.tmp / "left", self.tmp / "right"
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": "", "JARVIS_DATA_DIR": str(self.a),
        }))


class IdentityTests(_Sandbox):
    def test_bilingual_labels_follow_the_selected_instance(self):
        from core.i18n import get_persona_prompt, t

        update_agent_profile(agent_name="Nova{text}", owner_title="Captain", data_dir=self.b)
        for lang in ("en", "zh-CN"):
            with self.subTest(lang=lang):
                message = t("cockpit.radar.impact", lang, data_dir=self.b, text="42")
                self.assertIn("Nova{text}", message)
                self.assertIn("42", message)
                prompt = get_persona_prompt("continuation_reminder", lang, data_dir=self.b, include_identity=False)
                self.assertIn("Nova{text}", prompt)
                self.assertIn("Captain", prompt)
                self.assertNotIn("J.A.R.V.I.S.", prompt)
                self.assertIn("J.A.R.V.I.S.", t("cockpit.topbar.title", lang, data_dir=self.a))

    def test_id_checksum_rename_capabilities_and_ambiguous_names(self):
        identity = ensure_agent_identity(self.a)
        pub = bytes.fromhex(identity["pubkey_hex"])
        chars = base64.b32encode(hashlib.sha256(b"JarvisAgentID:v1:" + pub).digest()).decode()[:12]
        grouped = "-".join((chars[:4], chars[4:8], chars[8:]))
        checksum = hashlib.blake2s(grouped.encode(), digest_size=2).hexdigest()[:2].upper()
        self.assertEqual(identity["instance_id"], f"JV-{grouped}-{checksum}")
        self.assertEqual(identity["instance_id"], derive_instance_id(pub))
        self.assertTrue(validate_instance_id(identity["instance_id"]))
        self.assertFalse(validate_instance_id(identity["instance_id"][:-1] + ("0" if checksum[-1] != "0" else "1")))
        modified = update_agent_profile(agent_name=" 星桥 ", owner_title="Boss", capabilities=["peer.deliver"], data_dir=self.a)
        self.assertEqual((modified["instance_id"], modified["agent_name"]), (identity["instance_id"], "星桥"))
        self.assertEqual(ensure_agent_identity(self.a), modified)
        self.assertNotIn("private_seed", modified)
        self.assertTrue(verify_identity_payload({"instance_id": modified["instance_id"], "capabilities": ["peer.deliver"]},
                                                modified["capabilities_sig"], modified["pubkey_hex"]))
        with self.assertRaises(ValueError):
            update_agent_profile(agent_name="\n", data_dir=self.a)
        for directory in (self.b, self.tmp / "third"):
            peer = ensure_agent_identity(directory)
            upsert_peer(peer["instance_id"], peer["pubkey_hex"], "Friday", owner_alias="friend", data_dir=self.a)
        with self.assertRaises(AmbiguousPeerError):
            resolve_peer_by_name("friend", data_dir=self.a)
        self.assertEqual(resolve_peer_by_name(peer["short_id"], data_dir=self.a)["instance_id"], peer["instance_id"])

    def test_http_transcript_body_path_key_freshness_and_nonce(self):
        pub = ensure_agent_identity(self.a)["pubkey_hex"]
        body, path = b'{"task":"one"}', "/api/tenant/poll"
        headers = sign_peer_http_request("post", path, body, data_dir=self.a)
        replay = {}
        self.assertFalse(verify_peer_http_request(headers, "POST", path, b"{}", pub, replay))
        self.assertFalse(verify_peer_http_request(headers, "POST", "/api/tenant/reply", body, pub, replay))
        self.assertFalse(verify_peer_http_request(headers, "POST", path, body, ensure_agent_identity(self.b)["pubkey_hex"], replay))
        self.assertTrue(verify_peer_http_request(headers, "POST", path, body, pub, replay))
        self.assertFalse(verify_peer_http_request(headers, "POST", path, body, pub, replay))
        with mock.patch("core.identity.time.time", return_value=time.time() - 123):
            old = sign_peer_http_request("POST", path, body, data_dir=self.a)
        self.assertFalse(verify_peer_http_request(old, "POST", path, body, pub, replay))

    def test_model_signature_preserves_persona_fallback(self):
        from app.config import format_model_signature

        update_agent_profile(agent_name="DeepSeek's Butler", data_dir=self.a)
        self.assertEqual(format_model_signature(None), "——DeepSeek's Butler")
        self.assertEqual(format_model_signature("deepseek-chat"), "——DeepSeek")

    def test_hud_and_live_cockpit_brand_and_system_prompt(self):
        from app import config, jarvis_hud
        from core.i18n import get_persona_prompt
        from scripts import build_cockpit

        identity = update_agent_profile(agent_name="星桥", owner_title="Boss", data_dir=self.a)
        hud = jarvis_hud.JarvisHUD.__new__(jarvis_hud.JarvisHUD)
        hud.root, hud.status_canvas, hud.input_text = mock.Mock(), mock.Mock(), mock.Mock()
        hud._ui_lang, hud._placeholder_active, hud._status_text, hud._busy = "zh-CN", True, "AUTO", False
        hud.voice = SimpleNamespace(listening=False)
        hud.status_canvas.tk.call.return_value = 5
        hud.status_canvas.bbox.return_value = (0, 0, 60, 20)
        hud._sync_input_height = mock.Mock()
        hud._load_peer_profile()
        hud.root.title.assert_called_once_with("星桥")
        hud._draw_status_badge()
        self.assertIn("星桥", [call.kwargs["text"] for call in hud.status_canvas.create_text.call_args_list])
        self.assertIn("星桥", hud._peer_tooltip())
        hud._set_placeholder()
        self.assertIn("Boss", hud.input_text.insert.call_args.args[1])
        with mock.patch.object(build_cockpit, "_probe_local_port", return_value=False), mock.patch.object(
            build_cockpit, "_read_safe_memory_tree_snapshot", return_value=None
        ):
            for live, name in [(True, "星桥"), (False, "J.A.R.V.I.S.")]:
                rendered = build_cockpit.build_cockpit_html(live_server=live, data_dir=self.a, env_path=self.a / ".env",
                                                          config_path=self.a / "brain.json")
                self.assertIn(f"<title>{name} 后台</title>", rendered)
                self.assertIn(f'id="brandTitle">{name}</span>', rendered)
        for prompt in (config.build_cold_start_prompt("hello", include_agents=False), get_persona_prompt("cold_start_style", "en")):
            self.assertIn("星桥", prompt)
            self.assertIn("Boss", prompt)
            self.assertNotIn(identity["instance_id"], prompt)
            self.assertNotIn("必须始终以", prompt)
        self.assertEqual(ensure_agent_identity(self.a)["instance_id"], identity["instance_id"])

    def test_cockpit_settings_auth_and_onboarding(self):
        from core.bootstrap import save_icebreaker_answers
        from scripts.cockpit_server import CockpitAuthManager, CockpitHttpServer

        icebreaker = save_icebreaker_answers({"agent_name": "星桥", "address": "Boss"}, data_dir=self.b)
        self.assertEqual(icebreaker["agent_name"], "星桥")
        manager = CockpitAuthManager(self.a / "auth.json")
        _, session, _ = manager.setup_initial_password("fixture-password")
        server = CockpitHttpServer(("127.0.0.1", 0), auth_manager=manager, data_dir=self.a, env_path=self.a / ".env",
                                   config_path=self.a / "brain.json", enable_auto_shutdown=False)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/identity"
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(urllib.request.Request(url + "/state", headers={"X-Cockpit-Req": "1"}), timeout=2)
        self.assertEqual(denied.exception.code, 401)
        denied.exception.close()
        from scripts.cockpit_server import COOKIE_NAME

        headers = {"X-Cockpit-Req": "1", "Cookie": f"{COOKIE_NAME}={session}", "Content-Type": "application/json"}
        body = canonical_json({"agent_name": "Friday", "owner_title": "Boss", "relay_url": "", "tenant_bridge_enabled": True})
        with urllib.request.urlopen(urllib.request.Request(url + "/save", body, headers), timeout=3) as reply:
            state = json.load(reply)["state"]
        self.assertEqual((state["agent_name"], state["owner_title"], state["tenant_bridge_enabled"]), ("Friday", "Boss", True))


class _WeComMock:
    def __init__(self):
        self.outbox = []

    def fetch_media(self, tenant, media_id):
        return PDF, "agenda.pdf"

    def push(self, tenant, text, attachment=None):
        self.outbox.append((tenant["slot"], tenant["wecom_agent_id"], tenant["owner_userid"], text,
                            attachment.read_bytes() if attachment else None))
        return True


class FederationTests(_Sandbox):
    def setUp(self):
        super().setUp()
        from scripts.cloud_node import _RateGuard, make_cloud_handler
        from scripts.cloud_peer_hub import PeerHub, upsert_tenant

        self.left = ensure_agent_identity(self.a)
        self.right = update_agent_profile(agent_name="星桥", data_dir=self.b)
        self.cloud = self.tmp / "relay"
        self.wecom, self.offline_history = _WeComMock(), []
        self.tenant = dict(slot="second-member", instance_id=self.right["instance_id"], pubkey_hex=self.right["pubkey_hex"],
                           agent_name="星桥", owner_userid="member_b", wecom_corp_id="fixture_corp", wecom_agent_id="102",
                           wecom_secret="fixture-secret", wecom_token="fixture-token",
                           wecom_aes_key=base64.b64encode(bytes(range(32))).decode().rstrip("="))
        upsert_tenant(self.tenant, data_dir=self.cloud)
        env = dict(JARVIS_PRIMARY_INSTANCE_ID=self.left["instance_id"], WECOM_CORP_ID="fixture_corp",
                   WECOM_AGENT_ID="101", WECOM_SECRET="fixture-primary", WECOM_ALLOW_USER="member_a")

        def offline(tenant, text, history):
            self.offline_history.append((tenant["slot"], text, history))
            return f"{tenant['agent_name']}：{text}"

        self.hub = PeerHub(self.cloud, env=env, wecom=self.wecom, offline=offline, poll_timeout=.05, task_timeout=.35)
        self.enterContext(mock.patch("scripts.cloud_node._record_waf_event"))
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_cloud_handler("fixture-mobile", _RateGuard(), peer_hub=self.hub))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(self.hub.close)
        self.url = f"http://127.0.0.1:{server.server_port}"
        for data in (self.a, self.b):
            save_relay_settings(self.url, data == self.b, data_dir=data)
        self.ca, self.cb = PeerRelayClient(data_dir=self.a), PeerRelayClient(data_dir=self.b)
        self.ca.register_self()
        self.cb.register_self()

    def _pair(self):
        invitation = self.ca.pair_create("first owner")
        self.assertRegex(invitation["code"], r"^\d{6}$")
        self.ca.register_self()
        self.ca.sync_paired_cards()
        self.assertEqual(self.cb.pair_claim(invitation["code"])["instance_id"], self.left["instance_id"])
        self.assertEqual(self.ca.sync_paired_cards()[0]["instance_id"], self.right["instance_id"])
        self.assertEqual(list_peers(self.b)[0]["owner_alias"], "first owner")

    def _callback(self, *, user="member_b", agent="102", content="hello", kind="text", msg_id=None, token=None,
                  recognition=None):
        from scripts.wecom_crypto import _aes_encrypt, _sha1_signature

        ts, nonce = str(int(time.time())), uuid.uuid4().hex
        message = ElementTree.Element("xml")
        if recognition is not None:
            ElementTree.SubElement(message, "Recognition").text = recognition
        for field, value in dict(FromUserName=user, AgentID=agent, Content=content, MsgType=kind,
                                 MsgId=msg_id or uuid.uuid4().hex, MediaId="fixture-media").items():
            ElementTree.SubElement(message, field).text = value
        cipher = _aes_encrypt(self.tenant["wecom_aes_key"], ElementTree.tostring(message), self.tenant["wecom_corp_id"])
        signed = urllib.parse.urlencode(dict(timestamp=ts, nonce=nonce,
                                             msg_signature=_sha1_signature(token or self.tenant["wecom_token"], ts, nonce, cipher)))
        request = urllib.request.Request(f"{self.url}/wecom/tenant/second-member?{signed}", f"<xml><Encrypt>{cipher}</Encrypt></xml>".encode())
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code

    def assertRelayStatus(self, code, client, path, payload):
        with self.assertRaises(PeerRelayError) as failure:
            client.post(path, payload)
        self.assertEqual(failure.exception.status, code)

    def test_signed_rename_across_offline_changes_and_late_directory_ack(self):
        from app.identity_service import identity_status, rename_self
        self._pair()
        # Two local edits while offline. Only the final spelling gets registered.
        for new in ("离线草稿", "清泉"):
            self.assertEqual(rename_self(new, data_dir=self.b)["sync"], "pending")
        self.assertEqual(list_peers(self.a)[0]["agent_name"], "星桥")
        self.cb.register_self()
        self.assertEqual(identity_status(data_dir=self.b)["sync"], "registered")
        post = self.ca.post
        def race(path, payload, **kw):
            if "received" in payload:
                self.assertIn(self.right["instance_id"], payload["received_sigs"])
                rename_self("海风", data_dir=self.b)
                self.cb.register_self()
            return post(path, payload, **kw)
        with mock.patch.object(self.ca, "post", side_effect=race):
            self.assertEqual(self.ca.sync_paired_cards()[0]["agent_name"], "清泉")
        self.assertEqual(self.ca.sync_paired_cards()[0]["agent_name"], "海风")
        self.assertEqual(self.ca.sync_paired_cards(), [])
        for query in ("星桥", "清泉", "海风"):
            self.assertEqual(resolve_peer_by_name(query, data_dir=self.a)["instance_id"], self.right["instance_id"])
        self.assertIsNone(resolve_peer_by_name("离线草稿", data_dir=self.a))
        rename_self("长夜", data_dir=self.a)
        self.ca.register_self()
        self.assertEqual(self.hub.primary_agent_name(), "长夜")
        from scripts.cloud_vault_runtime import service_display_name
        with mock.patch.dict(os.environ, JARVIS_CLOUD_DATA_DIR=str(self.cloud),
                             JARVIS_PRIMARY_INSTANCE_ID=self.left["instance_id"]):
            self.assertEqual(service_display_name(), "长夜")
            os.environ["JARVIS_PRIMARY_INSTANCE_ID"] = self.right["instance_id"]
            self.assertEqual(service_display_name(), "J.A.R.V.I.S.")
        self.assertEqual(self.cb.sync_paired_cards()[0]["agent_name"], "长夜")
        self.assertEqual(list_peers(self.b)[0]["owner_alias"], "first owner")
        self.assertEqual(self.wecom.outbox, [])

    def test_rename_invalidates_only_invitations_with_the_old_name(self):
        from app.identity_service import rename_self
        stale = self.ca.pair_create("owner")
        rename_self("月亮", data_dir=self.a)
        self.ca.register_self()
        with self.assertRaises(PeerRelayError):
            self.cb.pair_claim(stale["code"])
        fresh = self.ca.pair_create("owner")
        self.ca.register_self()
        self.assertEqual(self.cb.pair_claim(fresh["code"])["agent_name"], "月亮")

    def test_cross_control_rejected_and_executable_extensions_blocked(self):
        self.assertEqual(self._callback(user="member_a"), 403)
        self.assertEqual(self._callback(agent="101"), 403)
        self.assertEqual(self._callback(token="wrong-fixture-token"), 403)
        self.assertRelayStatus(403, self.ca, "/api/tenant/poll", {"instance_id": self.right["instance_id"]})
        self.assertRelayStatus(403, self.ca, "/api/tenant/poll", {})
        stranger = self.tmp / "stranger"
        client = PeerRelayClient(self.url, data_dir=stranger)
        client.pair_create()
        envelope = make_diplomatic_envelope(self.right["instance_id"], "DELIVER", "foreign", data_dir=stranger)
        self.assertRelayStatus(403, client, "/api/diplomat/send", envelope)
        self._pair()
        for suffix in (".exe", ".html", ".svg"):
            with self.subTest(suffix=suffix):
                envelope = make_diplomatic_envelope(self.right["instance_id"], "DELIVER", "file", data_dir=self.a)
                envelope["attachment"] = dict(filename="attachment" + suffix, b64_data=base64.b64encode(PDF).decode(),
                                              sha256=hashlib.sha256(PDF).hexdigest(), mime="application/pdf")
                envelope["sig"] = sign_identity_payload({k: v for k, v in envelope.items() if k != "sig"}, data_dir=self.a)
                self.assertRelayStatus(400, self.ca, "/api/diplomat/send", envelope)
        self.assertEqual(self.wecom.outbox, [])

    def test_pair_pdf_delivery_confirmation_and_one_hop_consult(self):
        self._pair()
        session_a, session_b = SimpleNamespace(pending_diplomat=None), SimpleNamespace(pending_diplomat=None)
        runner = mock.Mock()
        cards = []
        bridge = PeerBridge(runner, data_dir=self.b, on_card=cards.append)
        b_memory = {path.name: path.read_bytes() for path in (self.b / "memory").iterdir() if path.is_file()}

        def turn(session, text, data, attachments=None):
            return asyncio.run(handle_diplomatic_turn(session, text, attachments, data_dir=data))

        self.assertIsNone(turn(session_a, "```\n发给星桥：无效\n```", self.a))
        plan = turn(session_a, "帮我做个周末攻略 PDF 发给星桥", self.a)
        self.assertIsInstance(plan, GenerationPlan)
        self.assertNotIn("发给星桥", plan.prompt)
        self.assertEqual(self.wecom.outbox, [])
        file = plan.outbox / "weekend.pdf"
        file.write_bytes(PDF)
        self.assertIn("weekend.pdf", finish_generation(session_a, plan, "生成完成", data_dir=self.a))
        self.assertEqual(self.wecom.outbox, [])
        self.assertIsNone(turn(session_a, "「发吧」", self.a))
        file.write_bytes(b"changed after staging")
        self.assertIn("已通过", turn(session_a, "发吧", self.a))
        self.assertIsNone(session_a.pending_diplomat)
        pushed = self.wecom.outbox[-1]
        self.assertEqual(pushed[:3], ("second-member", "102", "member_b"))
        self.assertIn(f"📨【来自 J.A.R.V.I.S. · {self.left['short_id']} 转交】", pushed[3])
        self.assertEqual(pushed[4], PDF)
        inbound = self.cb.poll(True)
        bridge.process_poll(self.cb, inbound, tenant_bridge=True)
        bridge.process_poll(self.cb, inbound, tenant_bridge=True)
        self.assertEqual(len(cards), 1)
        self.assertIn("已存至收件箱", cards[0])
        self.assertEqual((self.b / "inbox" / f"from_{self.left['short_id']}" / "weekend.pdf").read_bytes(), PDF)
        self.assertEqual({path.name: path.read_bytes() for path in (self.b / "memory").iterdir() if path.is_file()}, b_memory)
        runner.submit.assert_not_called()
        self.assertEqual(self.cb.poll(True)["envelopes"], [])

        self.assertIn("代问", turn(session_a, "让星桥问问今晚想吃什么", self.a))
        self.assertIn("已通过", turn(session_a, "确认发送", self.a))
        inbound = self.cb.poll(True)
        consult = inbound["envelopes"][0]
        bridge.process_poll(self.cb, inbound, tenant_bridge=True)
        self.assertIn("已向", turn(session_b, "回他：吃火锅", self.b))
        self.assertIn("没有匹配", turn(session_b, "回他：再回一次", self.b))
        reply = self.ca.poll()["envelopes"][0]
        self.assertEqual((reply["kind"], reply["hop"], reply["reply_to"], reply["text"]),
                         ("CONSULT_REPLY", 1, consult["msg_id"], "吃火锅"))
        self.assertEqual(self.wecom.outbox[-1][:3], ("primary", "101", "member_a"))
        extra = make_diplomatic_envelope(self.left["instance_id"], "CONSULT_REPLY", "again", reply_to=consult["msg_id"], data_dir=self.b)
        self.assertRelayStatus(409, self.cb, "/api/diplomat/send", extra)
        extra["hop"] = 2
        self.assertRelayStatus(400, self.cb, "/api/diplomat/send", extra)
        runner.submit.assert_not_called()

    def test_legacy_primary_desktop_push_uses_pinned_relay_and_confirmed_receipt(self):
        from app import desktop_actions, tools
        from scripts import notify_wechat

        call = json.dumps({"jarvis_tool": "notify_wechat", "arguments": {"title": "", "body": "Synthetic ping"}})
        with (
            mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(self.a), "WECOM_TO_USER": "@all",
                                        "WECOM_PROXY_URL": self.url + "/wecom", "PUSHPLUS_TOKEN": ""}),
            mock.patch("app.config.load_dotenv"),
            mock.patch("core.settings.get_cloud_host", return_value="127.0.0.1"),
            mock.patch.object(tools, "_api_tool_names", return_value={"notify_wechat"}),
            mock.patch.object(notify_wechat, "_http_json", side_effect=AssertionError("no external endpoint")),
        ):
            turn = desktop_actions.DesktopTurn(self.a, supervised=True)
            turn.approve = mock.Mock(return_value=True)
            turn.arm_cli()
            turn.cli_routing_only = True
            result = turn.cli_proposal(call, "codex", False)
            self.assertIn("受理", result)
            self.assertIn("主管中继", turn.approve.call_args.args[0])
            self.assertEqual(len(self.wecom.outbox), 1)
            self.assertEqual(self.wecom.outbox[0][:4], ("primary", "101", "member_a", "Synthetic ping"))

    def test_voice_callback_prefers_transcript_and_deduplicates(self):
        with mock.patch.object(self.wecom, "fetch_media") as media:
            for _ in range(2):
                self.assertEqual(self._callback(kind="voice", recognition="只回复绿色", msg_id="18001"), 200)
            poll = self.cb.poll(True)
            self.assertEqual(len(poll["tasks"]), 1)
            runner = mock.Mock()
            runner.submit.side_effect = lambda text, done, error, **kw: done("绿色")
            bridge = PeerBridge(runner, data_dir=self.b)
            bridge.process_poll(self.cb, poll, tenant_bridge=True)
            self._wait_for(lambda: bool(self.wecom.outbox))
            bridge.process_poll(self.cb, poll, tenant_bridge=True)
            late = self.cb.post("/api/tenant/push", {"late_task_id": poll["tasks"][0]["task_id"], "body": "late"})
            self.assertTrue(late["deduplicated"])
            self.assertEqual(len(self.wecom.outbox), 1)
            self.assertEqual(self.wecom.outbox[0][:4], ("second-member", "102", "member_b", "绿色"))
            runner.submit.assert_called_once()
            self.assertEqual(runner.submit.call_args.args[0], "只回复绿色")
            self.assertFalse(runner.submit.call_args.kwargs["attachments"])
            media.assert_not_called()

    def test_voice_without_transcript_has_audio_not_a_fake_user_instruction(self):
        with mock.patch.object(self.wecom, "fetch_media", return_value=(b"#!AMR\nfixture", "opaque.bin")), \
                mock.patch("scripts.wecom_voice.shutil.which", return_value=None):
            self.assertEqual(self._callback(kind="voice", content=""), 200)
            self._wait_for(lambda: any(v["ready"] for v in self.hub._owners.pending.values()))
            runner = mock.Mock()
            runner.submit.side_effect = lambda text, done, error, **kw: done("heard")
            PeerBridge(runner, data_dir=self.b).process_poll(self.cb, self.cb.poll(True), tenant_bridge=True)
            self._wait_for(lambda: len(self.wecom.outbox) == 1)
            kw = runner.submit.call_args.kwargs
            self.assertTrue(kw["voice_without_transcript"])
            self.assertEqual(kw["attachments"][0].suffix, ".amr")
            self.assertEqual(kw["attachments"][0].read_bytes(), b"#!AMR\nfixture")

    def test_failed_voice_fetched_once_never_sent_to_model(self):
        from scripts import wecom_voice
        with mock.patch.object(self.wecom, "fetch_media", side_effect=TimeoutError) as fetch:
            for _ in range(2):
                self.assertEqual(self._callback(kind="voice", msg_id="18003"), 200)
            self._wait_for(lambda: bool(self.wecom.outbox))
            self.assertEqual(self.wecom.outbox[0][3], wecom_voice.UNREADABLE)
            self.assertFalse(self.cb.poll(True)["tasks"])
            fetch.assert_called_once()

    def test_same_member_desktop_push_and_encrypted_phone_reply(self):
        from app import desktop_actions
        from scripts import notify_wechat

        self._pair()
        # A signed desktop request must reach only the sending member's app.
        with (
            mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(self.b), "WECOM_CORP_ID": "", "PUSHPLUS_TOKEN": ""}),
            mock.patch("app.config.load_dotenv"),
            mock.patch.object(notify_wechat, "_http_json", side_effect=AssertionError("no external endpoint")),
        ):
            turn = desktop_actions.DesktopTurn(self.b, supervised=True)
            turn.approve = mock.Mock(return_value=True)
            turn.arm_cli()
            turn.cli_routing_only = True
            call = json.dumps({"jarvis_tool": "notify_wechat", "arguments": {"title": "Fixture", "body": "ping"}})
            self.assertIn("受理", turn.cli_proposal(call, "codex", False))
            self.assertEqual(self.wecom.outbox[-1][:3], ("second-member", "102", "member_b"))
            self.assertIn("ping", self.wecom.outbox[-1][3])
            self.assertEqual(self._callback(content="phone reply", msg_id="11223344"), 200)
            self.assertEqual(self._callback(content="phone reply", msg_id="11223344"), 200)
            runner = mock.Mock()
            runner.submit.side_effect = lambda text, done, error, **kw: done("desktop response")
            incoming = self.cb.poll(True)
            self.assertEqual(len(incoming["tasks"]), 1)
            PeerBridge(runner, data_dir=self.b).process_poll(self.cb, incoming, tenant_bridge=True)
            self._wait_for(lambda: any("desktop response" in item[3] for item in self.wecom.outbox))
            runner.submit.assert_called_once()
            self.assertEqual(runner.submit.call_args.args[0], "phone reply")
            self.assertEqual(self.wecom.outbox[-1][:3], ("second-member", "102", "member_b"))
            self.assertFalse(self.offline_history)

    def test_owner_task_signature_binding_and_offline_isolation(self):
        self.assertEqual(self._callback(kind="file"), 200)
        incoming = self.cb.poll(True)
        self.assertEqual(len(incoming["tasks"]), 1)
        runner = mock.Mock()
        runner.submit.side_effect = lambda text, done, error, *, attachments, channel: done(f"processed {attachments[0].suffix}")
        bridge = PeerBridge(runner, data_dir=self.b)
        forged = {**incoming, "tasks": [{**incoming["tasks"][0], "text": "altered"}]}
        bridge.process_poll(self.cb, forged, tenant_bridge=True)
        runner.submit.assert_not_called()
        bridge.process_poll(self.cb, incoming, tenant_bridge=True)
        runner.submit.assert_called_once()
        self._wait_for(lambda: any("processed .pdf" in row[3] for row in self.wecom.outbox))
        self.assertEqual(self._callback(content="first offline"), 200)
        self._wait_for(lambda: len(self.offline_history) == 1)
        self._wait_for(lambda: any("first offline" in row[3] for row in self.wecom.outbox))
        self.assertEqual(self._callback(content="second offline"), 200)
        self._wait_for(lambda: len(self.offline_history) == 2)
        self._wait_for(lambda: any("second offline" in row[3] for row in self.wecom.outbox))
        first, second = self.offline_history
        self.assertEqual(first, ("second-member", "first offline", []))
        self.assertIn("first offline", json.dumps(second[2], ensure_ascii=False))
        self.assertFalse((self.cloud / "dashboard" / "TODAY.md").exists())

    def test_wecom_consult_reply_waits_for_and_is_signed_by_owner_device(self):
        self._pair()
        consult = make_diplomatic_envelope(self.right["instance_id"], "CONSULT", "晚饭吃什么？", data_dir=self.a)
        self.ca.post("/api/diplomat/send", consult)
        self.assertIn("直接回复『回他：…』即可转达", self.wecom.outbox[-1][3])
        self.assertEqual(self._callback(content="转告贾维斯：吃面"), 200)
        self.assertEqual(self.ca.poll()["envelopes"], [])
        runner = mock.Mock()
        bridge = PeerBridge(runner, data_dir=self.b)
        bridge.process_poll(self.cb, self.cb.poll(True), tenant_bridge=True)
        reply = self.ca.poll()["envelopes"][0]
        self.assertEqual((reply["from_id"], reply["hop"], reply["reply_to"], reply["text"]),
                         (self.right["instance_id"], 1, consult["msg_id"], "吃面"))
        runner.submit.assert_not_called()

    def _wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(predicate())


class ExportTests(_Sandbox):
    def test_export_privacy_and_attested_docs(self):
        from core import release_integrity
        from scripts import export_public_repo, privacy_scan

        key = Ed25519PrivateKey.generate()
        target = self.tmp / "public"
        with mock.patch.object(release_integrity.lineage, "_unseal_matching_root", return_value=key), mock.patch.object(
            privacy_scan, "load_local_rules", return_value={}
        ):
            unversioned = export_public_repo.export_public_repo(target, source_dir=ROOT, strict_scan=True, sign=True)
            self.assertFalse(unversioned["ok"])
            self.assertIn("--version", unversioned["error"])
            result = export_public_repo.export_public_repo(
                target, source_dir=ROOT, strict_scan=True, sign=True, release_version="v9.8.7-beta")
        findings = [(finding["file"], finding["line"], finding["rule"]) for finding in result["privacy_scan"]["blocking_findings"]]
        self.assertEqual(findings, [])
        self.assertTrue(result["ok"])
        guide = "docs/PEER_FEDERATION_GUIDE.md"
        self.assertTrue((target / guide).is_file())
        manifest = json.loads((target / release_integrity.MANIFEST_FILENAME).read_text(encoding="utf-8"))
        self.assertIn(guide, manifest["files"])
        self.assertEqual(manifest["version"], "9.8.7-beta")
        verified = release_integrity.verify_release_manifest(target, pubkey_hex=key.public_key().public_bytes_raw().hex())
        self.assertTrue(verified["intact"], verified)
        self.assertEqual((target / "README.md").read_text(encoding="utf-8").count("\n---\n"), 1)


if __name__ == "__main__":
    unittest.main()
