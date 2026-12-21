"""Regression tests for v0.8.10 peer forwarding and reply formatting."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import backends, runners
from app.config import clamp_boss_view, format_wechat_body
from app.diplomat_orchestrator import handle_diplomatic_turn
from app.peer_hud import PeerHud
from core.bg_tasks import drain_bg_notifications
from core.identity import update_agent_profile, upsert_peer
from core.peer_protocol import encode_attachment, make_diplomatic_envelope, make_peer_card
from core.peer_settings import save_relay_settings
from scripts import cloud_peer_hub, cloud_peer_wecom

ROOT = Path(__file__).resolve().parent.parent
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aE1sAAAAASUVORK5CYII="
)
FORWARD = "把这个截图转发给贾维斯让他解决问题"


class PeerFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.local = self.root / "local"
        self.remote = self.root / "remote"
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": "", "JARVIS_DATA_DIR": str(self.local),
        }))


class DiplomaticTurnTests(PeerFixture):
    def setUp(self):
        super().setUp()
        update_agent_profile(agent_name="星期五", owner_title="姐姐", data_dir=self.local)
        self.peer = update_agent_profile(agent_name="J.A.R.V.I.S.", data_dir=self.remote)
        save_relay_settings("http://127.0.0.1:18210", True, data_dir=self.local)
        self.session = SimpleNamespace(pending_diplomat=None)

    def pair(self, owner_alias=""):
        return upsert_peer(self.peer["instance_id"], self.peer["pubkey_hex"], self.peer["agent_name"],
                           owner_alias, data_dir=self.local)

    async def turn(self, text, attachments=None):
        return await handle_diplomatic_turn(self.session, text, attachments, data_dir=self.local)

    async def test_self_targets_fall_through_to_normal_reply(self):
        for text in (
            "把这个几个二极管的典型电路发给我", "把整理好的结果发给我看看", "把清单发送到我微信",
            "发给我微信", "把清单发给我自己的邮箱吧", "把清单发给当前对话里",
            "发给姐姐", "发给星期五", "please send the circuit diagram to me",
            "send the summary to my inbox for review",
        ):
            with self.subTest(text=text):
                self.assertIsNone(await self.turn(text))
        self.assertIsNone(self.session.pending_diplomat)

    async def test_prose_is_not_a_recipient_or_authority_to_send(self):
        for prompt in (
            "给我一句能直接转给同伴的话，写清最晚出发时间和余量，不要实际发送。",
            "Can this be sent? Please draft a line to share.",
            "send the translation to a colleague, in theory only",
        ):
            with self.subTest(prompt=prompt), mock.patch("app.diplomat_orchestrator.PeerRelayClient") as client:
                self.assertIsNone(await self.turn(prompt))
                self.assertIsNone(self.session.pending_diplomat)
                client.assert_not_called()

    async def test_unpaired_recipient_gets_current_instructions_and_paired_peer_stages(self):
        self.assertEqual(
            await self.turn("把这份资料发给老王"),
            "没有找到这位管家。请在后台「身份与互联」使用六位配对码互加。",
        )
        self.pair()
        document = self.root / "notes.txt"
        document.write_text("notes", encoding="utf-8")
        self.assertIn("待发件", await self.turn("把这份资料发给贾维斯", [document]))
        envelope = self.session.pending_diplomat["envelope"]
        self.assertEqual((envelope["to_id"], envelope["kind"]), (self.peer["instance_id"], "DELIVER"))
        self.assertEqual(envelope["attachment"]["filename"], "notes.txt")

    async def test_paired_and_ambiguous_names_take_precedence_over_local_title(self):
        self.pair("姐姐")
        self.assertIn("待发件", await self.turn("发给姐姐：资料"))
        self.assertIn("处理要求：让他看看", await self.turn("把资料发给姐姐让他看看"))
        other = update_agent_profile(agent_name="星桥", data_dir=self.root / "other")
        upsert_peer(other["instance_id"], other["pubkey_hex"], other["agent_name"], "姐姐", data_dir=self.local)
        self.assertIn("有多位管家符合此称呼", await self.turn("发给姐姐：资料"))

    async def test_channel_recalls_image_from_previous_submission_and_keeps_purpose(self):
        self.pair()
        image = self.root / "circuit.png"
        image.write_bytes(PNG)
        document = self.root / "notes.txt"
        document.write_text("notes", encoding="utf-8")

        orchestrator = object.__new__(backends.SessionOrchestrator)
        orchestrator.policy = mock.Mock(spec=backends.ButlerPolicy)
        orchestrator._ring0_guard = None
        orchestrator._lineage_seal_path = None
        orchestrator._channels = {}
        orchestrator._emit_busy = mock.Mock()
        orchestrator._maybe_handle_evolution = mock.AsyncMock(return_value="一般回复")
        reply, error = mock.Mock(), mock.Mock()

        await orchestrator._handle_submit("", reply, error, [image], channel="mobile")
        reply.assert_called_once_with("一般回复")
        mobile = orchestrator._get_channel("mobile")
        self.assertEqual([p for _, p in mobile.recent_attachments], [image])
        mobile.recent_attachments.extend([(time.monotonic() - 601, image), (time.monotonic(), self.root / "missing.png")])
        await orchestrator._handle_submit("看看文档", reply, error, [document], channel="mobile")
        await orchestrator._handle_submit(FORWARD, reply, error, [], channel="mobile")
        envelope = mobile.pending_diplomat["envelope"]
        self.assertEqual(envelope["attachment"], encode_attachment("circuit.png", PNG))
        self.assertEqual(envelope["text"], "处理要求：让他解决问题")
        self.assertEqual([p for _, p in mobile.recent_attachments], [image, document])
        self.assertEqual(orchestrator._get_channel("desktop").recent_attachments, [])

        # The previous-turn wording also matches the dialogue-forwarding pattern.
        await orchestrator._handle_submit("把上一条截图发给贾维斯", reply, error, channel="mobile")
        self.assertEqual(mobile.pending_diplomat["envelope"]["attachment"]["filename"], "circuit.png")
        mobile.clear_routing_context()
        self.assertEqual(mobile.recent_attachments, [])
        error.assert_not_called()

    async def test_attachment_filters_expired_and_missing_files_and_prefers_explicit_file(self):
        self.pair()
        image = self.root / "expired.png"
        image.write_bytes(PNG)
        document = self.root / "explicit.txt"
        document.write_text("notes", encoding="utf-8")
        self.session.recent_attachments = [(time.monotonic() - 601, image), (time.monotonic(), self.root / "gone.png")]
        await self.turn(FORWARD)
        self.assertIsNone(self.session.pending_diplomat["envelope"]["attachment"])
        self.session.recent_attachments.append((time.monotonic(), image))
        await self.turn(FORWARD, [document])
        self.assertEqual(self.session.pending_diplomat["envelope"]["attachment"]["filename"], "explicit.txt")


class OwnerQueueTests(PeerFixture):
    def setUp(self):
        super().setUp()
        from core.identity import derive_instance_id
        self.owner = dict(slot="first", instance_id=derive_instance_id(bytes(32)), owner_userid="first",
                          wecom_corp_id="fixture", wecom_agent_id="101")
        self.other = dict(self.owner, slot="second", owner_userid="second", wecom_agent_id="102",
                          instance_id=derive_instance_id(bytes(range(32))))
        self.clock = 1000.0
        self.enterContext(mock.patch.object(cloud_peer_wecom, "time", SimpleNamespace(time=lambda: self.clock)))
        self.adapter = mock.Mock()
        self.adapter.fetch_media.return_value = (PNG, "circuit.png")
        self.queue = cloud_peer_wecom.OwnerQueue(
            self.root, threading.Condition(), self.adapter, mock.Mock(), lambda _: self.owner, 120, 3600,
        )
        self.image_id = self.queue.enqueue(self.owner, dict(MsgType="image", MsgId="image1", MediaId="test-media"))
        self.clock += 0.5
        self.text_id = self.queue.enqueue(self.owner, dict(MsgType="text", MsgId="text1", Content=FORWARD))

    def test_split_turn_media_lease_precedes_text_after_download(self):
        image = self.queue.pending[self.image_id]
        self.assertEqual(image["enqueued_at"], 1000.0)
        self.assertFalse(image["ready"])
        self.assertIsNone(self.queue.lease(self.owner, diplomatic_only=False))
        other_id = self.queue.enqueue(self.other, dict(MsgType="text", MsgId="text2", Content="other"))
        self.assertEqual(self.queue.lease(self.other, diplomatic_only=False)["task_id"], other_id)
        self.queue._fetch(self.image_id, image)
        self.assertTrue(image["ready"])
        first = self.queue.lease(self.owner, diplomatic_only=False)
        self.assertEqual(first["task_id"], self.image_id)
        self.assertEqual(first["attachments"], [{"name": "circuit.png", "data_b64": base64.b64encode(PNG).decode("ascii")}])
        second = self.queue.lease(self.owner, diplomatic_only=False)
        self.assertEqual((second["task_id"], second["text"]), (self.text_id, FORWARD))

    def test_pending_media_holds_for_twelve_seconds(self):
        self.clock = 1011.99
        self.assertIsNone(self.queue.lease(self.owner, diplomatic_only=False))
        self.clock = 1012.0
        self.assertEqual(self.queue.lease(self.owner, diplomatic_only=False)["task_id"], self.text_id)

    def test_diplomatic_only_skips_unrelated_media(self):
        reply = dict(msg_id="a" * 32, sender="peer", sender_name="星期五", owner_text="收到", expires=1120)
        reply_id = self.queue.enqueue(self.owner, dict(MsgType="text", MsgId="reply1", Content="回他：收到"), reply)
        self.assertEqual(self.queue.lease(self.owner, diplomatic_only=True)["task_id"], reply_id)


class WeComAndHudTests(PeerFixture):
    def primary_env(self, instance_id):
        return dict(JARVIS_PRIMARY_INSTANCE_ID=instance_id, WECOM_TO_USER="@all", WECOM_ALLOW_USER="",
                    WECOM_CORP_ID="fixture-corp", WECOM_AGENT_ID="101", WECOM_SECRET="fixture-secret")

    def test_primary_owner_resolution_and_real_delivery_path(self):
        primary = make_peer_card(data_dir=self.local)
        sender = update_agent_profile(agent_name="星期五", data_dir=self.remote)
        cloud = self.root / "cloud"
        cloud_peer_hub.upsert_tenant(
            dict(slot="friday", instance_id=sender["instance_id"], pubkey_hex=sender["pubkey_hex"],
                 agent_name="星期五", owner_userid="friday_user", wecom_corp_id="fixture-corp",
                 wecom_agent_id="102", wecom_secret="fixture-secondary", wecom_token="test-token",
                 wecom_aes_key=base64.b64encode(bytes(range(32))).decode("ascii").rstrip("=")),
            data_dir=cloud,
        )
        adapter = cloud_peer_wecom.TenantWeCom()
        hub = cloud_peer_hub.PeerHub(cloud, env=self.primary_env(primary["instance_id"]), wecom=adapter)
        self.addCleanup(hub.close)
        hub._ensure()
        hub._register(None, primary["instance_id"], primary)
        envelope = make_diplomatic_envelope(
            primary["instance_id"], "DELIVER", "处理要求：让他解决问题",
            attachment=encode_attachment("circuit.png", PNG), data_dir=self.remote,
        )
        pushes, uploads = [], []

        def upload(origin, token, kind, filename):
            uploads.append((token, kind, filename.name, filename.read_bytes()))
            return "media-123"

        def send(tenant, kind, content):
            pushes.append((tenant["owner_userid"], tenant["wecom_agent_id"], kind, content))
            return True

        with (
            mock.patch.object(cloud_peer_hub, "probe_tenant_wecom_app", return_value="chen123") as probe,
            mock.patch.object(cloud_peer_wecom, "_wecom_upload_media", side_effect=upload),
            mock.patch.object(adapter, "_token", return_value="fixture-access"),
            mock.patch.object(adapter, "_send_message", side_effect=send),
        ):
            self.assertEqual(hub._binding(primary["instance_id"])["owner_userid"], "chen123")
            self.assertEqual(hub._binding(primary["instance_id"])["owner_userid"], "chen123")
            result = hub._send(sender["instance_id"], sender["pubkey_hex"], envelope)

        self.assertIs(result["wecom_delivered"], True)
        probe.assert_called_once_with(
            dict(wecom_corp_id="fixture-corp", wecom_agent_id="101", wecom_secret="fixture-secret"), "",
        )
        self.assertEqual(uploads, [("fixture-access", "image", "circuit.png", PNG)])
        text, image = pushes
        self.assertEqual(text[:3], ("chen123", "101", "text"))
        self.assertIn("星期五", text[3]["content"])
        self.assertIn("处理要求：让他解决问题", text[3]["content"])
        self.assertEqual(image, ("chen123", "101", "image", {"media_id": "media-123"}))

    def test_primary_resolution_backs_off_and_respects_adapter_and_explicit_owner(self):
        env = self.primary_env("primary")
        hub = cloud_peer_hub.PeerHub(self.root / "cloud", env=env, wecom=SimpleNamespace())
        self.addCleanup(hub.close)
        self.enterContext(mock.patch.object(hub, "_primary", return_value="primary"))
        clock = mock.Mock(return_value=1000.0)
        with (
            mock.patch.object(cloud_peer_hub, "time", SimpleNamespace(monotonic=clock)),
            mock.patch.object(cloud_peer_hub, "probe_tenant_wecom_app",
                              side_effect=[OSError("offline"), "chen123", "new_owner"]) as probe,
        ):
            self.assertIsNone(hub._binding("primary"))
            probe.assert_not_called()
            hub.wecom = cloud_peer_wecom.TenantWeCom()
            clock.return_value = 1060.0
            self.assertIsNone(hub._binding("primary"))
            clock.return_value = 1119.0
            self.assertIsNone(hub._binding("primary"))
            self.assertEqual(probe.call_count, 1)
            clock.return_value = 1120.0
            self.assertEqual(hub._binding("primary")["owner_userid"], "chen123")
            clock.return_value = 4719.0
            self.assertEqual(hub._binding("primary")["owner_userid"], "chen123")
            clock.return_value = 4720.0
            self.assertEqual(hub._binding("primary")["owner_userid"], "new_owner")
            env["WECOM_ALLOW_USER"] = "explicit_owner"
            self.assertEqual(hub._binding("primary")["owner_userid"], "explicit_owner")
            self.assertEqual(probe.call_count, 3)

    def test_hidden_or_minimizing_peer_cards_are_persisted_and_visible_cards_render(self):
        hud = PeerHud()
        hud.orchestrator = mock.Mock()
        hud._visible = False
        hud._add_bubble = mock.Mock()
        hud._now_hm = mock.Mock(return_value="12:10")
        hud._post_ui = lambda callback, *args: callback(*args)
        with mock.patch("app.peer_hud.PeerBridge") as bridge:
            hud._start_peer_bridge()
            bridge.return_value.start.assert_called_once_with()
            on_card = bridge.call_args.kwargs["on_card"]

        on_card("星期五发来一份文件")
        hud._visible, hud._minimizing = True, True
        on_card("星期五发来另一份文件")
        hud._add_bubble.assert_not_called()
        saved = ["星期五发来一份文件", "星期五发来另一份文件"]
        notification_file = self.local / "bg" / "notifications.json"
        self.assertEqual(json.loads(notification_file.read_text(encoding="utf-8")), saved)
        self.assertEqual(drain_bg_notifications(), saved)
        hud._minimizing = False
        on_card("星期五发来消息")
        hud._add_bubble.assert_called_once_with("peer", "星期五发来消息", "12:10")
        self.assertEqual(drain_bg_notifications(), [])


class ReplyAndRunnerTests(PeerFixture):
    def test_prose_entities_decode_once_and_html_xml_preserve_source(self):
        self.assertEqual(format_wechat_body("交流电源 ——|&gt;|—— 负载 &amp; GND"), "交流电源 ——|>|—— 负载 & GND")
        self.assertEqual(clamp_boss_view("A &lt;--&gt; B"), "A <--> B")
        fence = chr(96) * 3
        prose = "A&nbsp;B &quot;quoted&quot; &#39; &#x27; &apos; &amp;gt;"
        markup = f"{fence}html\n<div>&gt;</div>\n{fence}\n~~~XML\n<item>&amp;</item>\n~~~"
        diagram = f"{fence}text\nA --&gt; B\n{fence}"
        source = f"{prose}\n\n{markup}\n\n{diagram}\n\n| &lt; | &gt; |\n- A &amp; B"
        expected = f"A B \"quoted\" ' ' ' &gt;\n\n{markup}\n\n{diagram.replace('&gt;', '>')}\n\n| < | > |\n- A & B"
        for formatter in (clamp_boss_view, format_wechat_body):
            with self.subTest(formatter=formatter.__name__):
                self.assertEqual(formatter(markup), markup)
                self.assertEqual(formatter(source), expected)
        from app.style.policy import resolve_turn_style_policy
        from core.render.wechat_fmt import render_wechat_delivery
        policy = resolve_turn_style_policy("讲讲二极管整流电路", data_dir=self.local)
        rich = render_wechat_delivery(
            "① 整流\n\n交流电源 ——|>|—— 负载\n\n交流电源 ——|&gt;|—— 负载 &amp; GND",
            policy=policy, provenance="——gpt-6.1-terra", out_dir=self.local,
        )
        self.assertIn("交流电源 ——|>|—— 负载", rich.plain_text)
        self.assertIn("交流电源 ——|>|—— 负载 & GND", rich.plain_text)
        self.assertNotIn("&gt;", rich.plain_text)
        self.assertNotIn("&amp;", rich.plain_text)

    async def test_codex_live_search_is_only_enabled_for_normal_chat(self):
        runner = runners.CodexRunner()
        route = backends.RouteDecision("codex", "fixture", "high", "Fixture", "Codex")
        with (
            mock.patch.object(backends, "_find_codex_cmd", return_value=["codex.exe"]),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "build_cold_start_prompt", side_effect=lambda prompt, **_: prompt),
            mock.patch.object(backends, "_runtime_identity_note", return_value=""),
            mock.patch.object(backends, "_resolve_active_ring0_guard", return_value=None),
            mock.patch.object(backends, "resolve_working_proxy_env", return_value={}),
            mock.patch.object(backends, "build_sanitized_agent_env", return_value={}),
            mock.patch.object(runners, "refresh_windows_path_env"),
            mock.patch.object(runner, "_run_exec", new_callable=mock.AsyncMock, return_value="done") as execute,
        ):
            self.assertEqual(await runner.ask("Find current information", route, [], []), "done")
            self.assertEqual(await runner.ask_in_evolution_worktree("Implement", route, self.root), "done")
        chat_cmd, evolution_cmd = (call.args[0] for call in execute.await_args_list)
        self.assertEqual(chat_cmd[:3], ["codex.exe", "--search", "exec"])
        self.assertEqual(evolution_cmd[:2], ["codex.exe", "exec"])
        self.assertNotIn("--search", evolution_cmd)

    def test_capability_gap_prompts_require_plain_speech_and_explicit_scout_request(self):
        from app import tools, work_manual

        # Keep the authorization boundary in all three layers. The model
        # chooses how to explain an obstacle without a canned error glossary.
        expectations = {
            "zh-CN": ("日常语言", "未确认", "用户明确要求", "本地草稿"),
            "en": ("everyday language", "unconfirmed", "explicitly requests", "local draft"),
        }
        for lang, phrases in expectations.items():
            with self.subTest(lang=lang):
                path = ROOT / "locales" / lang / "prompts.toml"
                prompt = tomllib.loads(path.read_text(encoding="utf-8"))["cold_start_capability_gap"]
                for phrase in (*phrases, "capability_scout"):
                    self.assertIn(phrase, prompt)
                self.assertNotIn("memory/vault/", prompt)
                page = work_manual.cli_pages(["capability_scout"], lang)
                self.assertIn("--record-only", page)
                self.assertNotIn("--run", page)
        with tempfile.TemporaryDirectory() as tmp:
            argv, _ = tools._tool_argv("capability_scout", "record", {"task": "example", "gap": "missing"},
                                      Path(tmp), {})
            self.assertIn("--record-only", argv)


if __name__ == "__main__":
    unittest.main()
