"""Run signed V2 owner notifications through the loopback cloud server and a fake WeCom."""
import base64
import os
import unittest
from unittest import mock

from app.peer_bridge import PeerRelayError
from core.identity import canonical_json, sign_peer_http_request
from scripts.cloud_peer_wecom import TokenUnavailable

PATH = "/api/diplomat/primary/notify"
PNG = b"\x89PNG\r\n\x1a\nfixture"
IMAGE = {"name": "test.png", "data_b64": base64.b64encode(PNG).decode("ascii")}


class PrimaryNotificationTests(unittest.TestCase):
    def setUp(self):
        from app.test_peer_identity_and_federation import FederationTests

        self.fx = FederationTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.hub = self.fx.hub
        self.outbox = self.fx.wecom.outbox
        self.enterContext(mock.patch.object(self.hub, "_resolve_primary_owner",
                                            side_effect=AssertionError("Do not infer a recipient")))

    def legacy_sender(self):
        from app.owner_wechat import send_mobile_reply

        self.enterContext(mock.patch.dict(os.environ, WECOM_TO_USER="@all", WECOM_PROXY_URL=self.fx.url + "/wecom",
                                          JARVIS_DATA_DIR=str(self.fx.a), PUSHPLUS_TOKEN=""))
        self.enterContext(mock.patch("app.config.load_dotenv"))
        self.enterContext(mock.patch("core.settings.get_cloud_host", return_value="127.0.0.1"))
        self.enterContext(mock.patch("scripts.blackbox_trim.append_blackbox"))
        self.direct_push = self.enterContext(mock.patch("scripts.notify_wechat.send_wechat"))
        self.queued_push = self.enterContext(mock.patch.object(self.hub._outbox, "upsert"))
        return send_mobile_reply

    def test_pinned_legacy_desktop_routes_notice_and_late_delivery_to_primary(self):
        from app.style.delivery import ChannelReply
        from core.render.wechat_fmt import WeChatDelivery

        send_mobile_reply = self.legacy_sender()
        image = self.fx.tmp / "report.png"
        image.write_bytes(PNG)
        chunks = [f"第 {i} 段" for i in range(1, 18)]
        body = "".join(chunks)
        final = ChannelReply(body, wechat=WeChatDelivery(chunks, [image], body))
        for reply in ("正在整理", final):
            self.assertEqual(send_mobile_reply("Assistant", reply), (True, "WECOM_RELAY_OK"))
        self.assertEqual(os.environ["WECOM_TO_USER"], "@all")
        self.assertEqual(os.environ["WECOM_PROXY_URL"], self.fx.url + "/wecom")
        self.assertEqual([part[3] for part in self.outbox], ["正在整理", *chunks, ""])
        self.assertEqual(self.outbox[-1][-1], PNG)
        self.assertEqual({part[:3] for part in self.outbox}, {("primary", "101", "member_a")})
        self.direct_push.assert_not_called()
        self.queued_push.assert_not_called()

    def test_missing_pin_never_bootstraps_or_falls_back(self):
        send_mobile_reply = self.legacy_sender()
        with (mock.patch("core.secure_relay.pinned_key", return_value=None),
              mock.patch("app.peer_bridge.PeerRelayClient.post") as post):
            self.assertEqual(send_mobile_reply("", "test"), (False, "WECOM_CONFIG_ERR"))
        post.assert_not_called()
        self.direct_push.assert_not_called()
        self.queued_push.assert_not_called()
        self.assertEqual(self.outbox, [])

    def test_lost_ack_after_acceptance_never_replays(self):
        from app.peer_bridge import PeerRelayClient

        send_mobile_reply = self.legacy_sender()
        exchange = PeerRelayClient._exchange

        def lose_ack(client, path, *args):
            reply = exchange(client, path, *args)
            if path == PATH:
                raise PeerRelayError(0, "Synthetic interruption after acceptance")
            return reply

        with mock.patch.object(PeerRelayClient, "_exchange", lose_ack):
            self.assertFalse(send_mobile_reply("", "test")[0])
        self.assertEqual([part[3] for part in self.outbox], ["test"])
        self.direct_push.assert_not_called()
        self.queued_push.assert_not_called()

    def test_signed_owner_only_and_ordered_delivery(self):
        chunks = [f"第 {i} 段" for i in range(1, 17)]
        self.fx.assertRelayStatus(403, self.fx.cb, PATH, {"chunks": chunks})
        self.assertEqual(self.fx.ca.post(PATH, {"chunks": chunks, "images": [IMAGE]}),
                         {"ok": True, "pushed": True})
        self.assertEqual([part[3] for part in self.outbox], chunks + [""])
        self.assertEqual(self.outbox[-1][-1], PNG)
        self.assertEqual({part[:3] for part in self.outbox}, {("primary", "101", "member_a")})

    def test_invalid_destination_and_invalid_parts_never_submit(self):
        for data in (
            {"chunks": ["a"], "touser": "@all"}, {"chunks": ["a"], "instance_id": self.fx.left["instance_id"]},
            {"chunks": ["a"], "owner_userid": "member_b"}, {"chunks": []}, {"images": [IMAGE]},
            {"chunks": ["a"] * 17}, {"chunks": ["a", "字" * 667]}, {"chunks": ["a"], "images": [IMAGE] * 3},
            {"chunks": ["a"], "images": [dict(IMAGE, name="../test.png")]},
        ):
            with self.subTest(keys=data.keys()):
                self.fx.assertRelayStatus(400, self.fx.ca, PATH, data)
        for owner, target in (("", ""), ("", "@all"), ("member_a", "member_b"), ("a|b", ""), ("a,b", "")):
            with mock.patch.dict(self.hub.env, WECOM_ALLOW_USER=owner, WECOM_TO_USER=target):
                self.fx.assertRelayStatus(400, self.fx.ca, PATH, {"chunks": ["one"]})
        self.assertEqual(self.outbox, [])

    def test_signed_legacy_rejected_and_same_v2_request_cannot_replay(self):
        client = self.fx.ca
        body = canonical_json({"chunks": ["legacy"]})
        headers = sign_peer_http_request("POST", PATH, body, data_dir=client.data_dir)
        with self.assertRaises(PeerRelayError) as old:
            client._exchange(PATH, body, headers, 3)
        self.assertEqual(old.exception.status, 426)
        with mock.patch.object(client, "_exchange", wraps=client._exchange) as sent:
            self.assertTrue(client.post(PATH, {"chunks": ["one"]})["pushed"])
        with self.assertRaises(PeerRelayError) as replay:
            client._exchange(*sent.call_args.args)
        self.assertEqual(replay.exception.status, 403)
        self.assertEqual([p[3] for p in self.outbox], ["one"])

    def test_binding_rechecked_before_each_part_and_image(self):
        for chunks in (["one", "two"], ["one"]):
            def changed(*args):
                self.hub.env["WECOM_ALLOW_USER"] = "other"
                return True

            with mock.patch.dict(self.hub.env), mock.patch.object(self.fx.wecom, "push", side_effect=changed) as push:
                result = self.fx.ca.post(PATH, {"chunks": chunks, "images": [IMAGE]})
                self.assertEqual(result, {"ok": True, "pushed": False})
                push.assert_called_once()

    def test_only_first_token_failure_confirms_no_submission(self):
        for events, expected in (([TokenUnavailable()], {"not_submitted": True}),
                                 ([TimeoutError()], {}), ([False], {}), ([True, TokenUnavailable()], {})):
            with mock.patch.object(self.fx.wecom, "push", side_effect=events) as push:
                result = self.fx.ca.post(PATH, {"chunks": ["a", "b", "c"]})
                self.assertEqual(result, {"ok": True, "pushed": False, **expected})
                self.assertEqual(push.call_count, len(events))

    def test_burst_limit_does_not_consume_member_quota(self):
        for _ in range(16):
            self.assertTrue(self.fx.ca.post(PATH, {"chunks": ["one"]})["pushed"])
        self.fx.assertRelayStatus(429, self.fx.ca, PATH, {"chunks": ["blocked"]})
        self.assertTrue(self.fx.cb.post("/api/tenant/push", {"chunks": ["tenant"]})["pushed"])
        self.assertEqual(len(self.outbox), 17)
        self.assertEqual(self.outbox[-1][2:4], ("member_b", "tenant"))
