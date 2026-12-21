"""Run the mobile gateway and capture the actual WeCom request bodies offline."""
import json
import os
import re
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from app import mobile_gateway, owner_wechat
from app.style.delivery import finalize_channel_delivery
from app.style.policy import resolve_turn_style_policy
from app.test_v0811_wechat_progress_and_responses_api import start_server
from scripts import cloud_node, notify_wechat


ANSWER = (
    "有两个环节值得看。\n\n**1. 采集**\n第一部分数据已经整理完了。\n\n"
    "**2. 复核**\n第二部分还需要复核，尤其要核对单位。\n\n"
    "接下来请留意以下两点。\n- 记录当前读数。\n- 和昨天的记录对照。\n\n完整结尾。"
)


class ReplyIntegrity(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.base), "JARVIS_WECHAT_SLOW_NOTICE_SEC": "0",
            "WECOM_TO_USER": "fixture", "WECOM_ALLOW_USER": "fixture", "WECOM_CORP_ID": "test",
            "WECOM_AGENT_ID": "123", "WECOM_SECRET": "test", "WECOM_PROXY_URL": "",
        }))
        self.enterContext(mock.patch("app.config.load_dotenv"))
        self.enterContext(mock.patch("app.mobile_gateway.ensure_mobile_token", return_value="test"))
        self.enterContext(mock.patch("app.mobile_gateway.append_blackbox"))
        self.enterContext(mock.patch("scripts.blackbox_trim.append_blackbox"))
        self.enterContext(mock.patch.object(notify_wechat, "_cloud_owner", "fixture"))
        self.sent = []
        self.enterContext(mock.patch.object(notify_wechat, "_http_json", side_effect=self.wecom))
        self.orch = mock.Mock()
        self.orch.submit.side_effect = self.submit
        gateway = mobile_gateway.MobileGatewayServer(self.orch, port=0)
        self.port = start_server(self, gateway._make_handler())

    def wecom(self, url, payload=None, **kwargs):
        if payload is None:
            return {"errcode": 0, "access_token": "fake"}
        self.assertEqual(payload["touser"], "fixture")
        self.sent.append(payload["text"]["content"])
        return {"errcode": 0}

    def forward(self, raw, token, **kwargs):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=6)
        try:
            conn.request("POST", "/ask", raw, {"Authorization": "Bearer " + token})
            with conn.getresponse() as resp:
                self.assertEqual(resp.status, 200)
                return json.loads(resp.read())
        finally:
            conn.close()

    def submit(self, text, on_done, **kwargs):
        self.assertEqual(kwargs["channel"], "mobile")
        on_done(self.render("mobile"))

    def render(self, channel):
        policy = resolve_turn_style_policy("看看这两部分。", channel=channel, data_dir=self.base)
        self.assertEqual(policy.kind, "brief_action")
        return finalize_channel_delivery(self.answer, style_policy=policy, channel=channel,
                                         data_dir=self.base, provenance="——Test")

    def test_body_after_the_fourth_line_and_full_tail_reach_the_owner(self):
        with mock.patch.object(cloud_node, "_try_forward_to_desktop", side_effect=self.forward):
            for style in ("adaptive", "concise"):
                for suffix in ("", "\n\n" + ("数据✅" * 1300) + "\n最后一行。"):
                    with self.subTest(style=style, size=len(suffix)):
                        self.sent.clear()
                        self.answer = ANSWER + suffix
                        (self.base / "brain_config.json").write_text(
                            json.dumps({"response_style": style}), encoding="utf-8")
                        self.assertEqual(self.render("desktop"), self.answer)
                        reply = cloud_node._answer_payload_unified({"text": "看看这两部分。"}, "", "test")
                        self.assertTrue(cloud_node.send_wechat("", reply)[0])
                        if suffix:
                            self.assertGreater(len(self.sent), 1)
                        else:
                            self.assertEqual(len(self.sent), 1)
                        parts = []
                        for i, text in enumerate(self.sent, 1):
                            self.assertLessEqual(len(text.encode()), 1800)
                            if len(self.sent) > 1:
                                self.assertTrue(text.startswith(f"({i}/{len(self.sent)})\n"))
                                text = text.split("\n", 1)[1]
                            parts.append(text)
                        expected = self.answer.replace("**", "").replace("- ", "• ") + "\n——Test"
                        self.assertEqual(re.sub(r"\s+", "", "".join(parts)), re.sub(r"\s+", "", expected))

    def test_plain_wecom_and_old_unstructured_reply_are_never_sliced(self):
        raw = "外部观测🌐" * 1550 + "最终结论"
        reply = notify_wechat.read_desktop_wechat_reply({"reply": raw})
        self.assertTrue(notify_wechat.send_chat_reply("", reply)[0])
        self.assertEqual("".join(s.split("\n", 1)[1] for s in self.sent), raw)
        self.assertTrue(all(len(s.encode()) <= 1800 for s in self.sent))

    def test_tenant_stops_after_a_partial_send_and_never_replays_the_first_batch(self):
        chunks = [str(i) for i in range(9)]
        with (mock.patch.object(notify_wechat, "get_relay_settings", return_value=("https://test.invalid", True)),
              mock.patch("app.peer_bridge.PeerRelayClient") as relay):
            send = relay.return_value.post
            send.side_effect = [{"pushed": True}, {"pushed": False, "not_submitted": True}]
            ok, detail = notify_wechat._send_tenant_push("", "", chunks=chunks)
            self.assertFalse(ok)
            self.assertIn("UNCERTAIN", detail)
            self.assertEqual([call.args[1]["chunks"] for call in send.call_args_list],
                             [chunks[:4], chunks[4:8]])

    def test_long_member_text_survives_normal_and_expired_leases(self):
        from app.peer_bridge import PeerRelayError
        from app.peer_owner_tasks import OwnerTasks

        raw = "长段落" * 4400 + "校对终点"
        for expired in (False, True):
            calls = []
            def submit(path, data, **kwargs):
                if path.endswith("/reply") and expired:
                    raise PeerRelayError(409, "lease_expired")
                calls.extend(data["chunks"])
                return {"pushed": True, "wecom_delivered": True}
            client = mock.Mock()
            client.post.side_effect = submit
            OwnerTasks(None, self.base)._reply(client, {"task_id": "synthetic"}, raw)
            self.assertGreater(len(calls), 16)
            self.assertEqual("".join(x.split("\n", 1)[1] for x in calls), raw)

    def test_failed_notice_does_not_suppress_handoff_or_duplicate_final(self):
        self.orch.submit.side_effect = None
        done = threading.Event()
        def push(title, body):
            if body == "final":
                done.set()
                return True, "WECOM_OK"
            return False, "WECOM_CONFIG_ERR"
        with (mock.patch.dict(os.environ, JARVIS_WECHAT_SLOW_NOTICE_SEC="0.01"),
              mock.patch.object(mobile_gateway, "WECHAT_SYNC_WAIT_SEC", 0.35),
              mock.patch.object(mobile_gateway, "send_wechat", side_effect=push) as sender):
            handoff = self.forward(b'{"source":"wechat","text":"test"}', "test")
            self.assertTrue(handoff["async_handoff"])
            self.assertTrue(handoff["reply"])
            callback = self.orch.submit.call_args.kwargs["on_done"]
            callback("final")
            callback("duplicate")
            self.assertTrue(done.wait(2))
            self.assertEqual(sender.call_count, 2)

    def test_progress_and_late_answer_use_the_bound_primary(self):
        from app.test_peer_identity_and_federation import FederationTests

        relay = FederationTests()
        self.addCleanup(relay.doCleanups)
        relay.setUp()
        self.orch.submit.side_effect = None
        with (mock.patch.dict(os.environ, JARVIS_DATA_DIR=str(relay.a), WECOM_TO_USER="@all",
                              WECOM_ALLOW_USER="", PUSHPLUS_TOKEN="", WECOM_PROXY_URL=relay.url + "/wecom",
                              JARVIS_WECHAT_SLOW_NOTICE_SEC="0.02"),
              mock.patch("core.settings.get_cloud_host", return_value="127.0.0.1"),
              mock.patch.object(notify_wechat, "_cloud_owner", None),
              mock.patch.object(mobile_gateway, "WECHAT_SYNC_WAIT_SEC", 0.6)):
            self.assertTrue(owner_wechat._destination().pin)
            result = self.forward(b'{"source":"wechat","text":"test"}', "test")
            self.assertEqual(result, {"ok": True, "async_handoff": True, "reply": ""})
            self.assertEqual(len(relay.wecom.outbox), 1)
            callback = self.orch.submit.call_args.kwargs["on_done"]
            self.answer = ANSWER + "\n" + "返回" * 420 + "终点"
            rendered = self.render("mobile")
            finished = threading.Event()

            def deliver(title, body):
                try:
                    return owner_wechat.send_mobile_reply(title, body)
                finally:
                    finished.set()

            with mock.patch.object(mobile_gateway, "send_wechat", side_effect=deliver) as sender:
                callback(rendered)
                callback("duplicate")
                self.assertTrue(finished.wait(5))
                self.assertEqual(sender.call_count, 1)
            self.assertEqual([p[3] for p in relay.wecom.outbox[1:]], rendered.wechat.chunks)
            self.assertTrue(all(p[2] == "member_a" for p in relay.wecom.outbox))
            self.assertTrue(relay.wecom.outbox[-1][3].endswith("终点\n——Test"))
            self.assertFalse(self.sent)
