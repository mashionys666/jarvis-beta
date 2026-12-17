"""Signed requests emitted by 1.0.1 before polling an existing pairing."""

from unittest import TestCase, mock
import time

from app import test_cloud_cutover as wire
from core import secure_relay
from core.identity import canonical_json, sign_peer_http_request
from core.peer_protocol import build_control_envelope, make_peer_card


class LegacyPollTests(TestCase):
    # Same isolated SSL socket fixture as the original cutover suite.
    setUp = wire.CutoverTests.setUp
    post = wire.CutoverTests.post
    status = "/api/diplomat/pair/status"
    send = "/api/diplomat/send"

    def v2(self, path, body, sender):
        raw, key = secure_relay.seal_request(self.key, path, body, sender)
        status, reply = self.post(path, raw, sender=sender, tls=False)
        self.assertEqual(status, 200)
        return secure_relay.open_reply(key, raw, reply)

    def pair(self):
        self.other_card = make_peer_card(data_dir=self.other)
        self.v2(self.register, self.body, self.pc)
        code = self.v2("/api/diplomat/pair/create", self.body, self.pc)["code"]
        self.v2("/api/diplomat/pair/claim", {"card": self.other_card, "code": code}, self.other)
        self.hub.env["JARVIS_V1_TLS_UNTIL"] = str(int(time.time()) + 300)

    def test_poll_sync_ack_is_scoped_to_signed_pair_and_does_not_rotate_identity(self):
        self.pair()
        old_card = make_peer_card(data_dir=self.pc, owner_alias="not a new registration")
        self.assertEqual(self.post(self.register, {"card": old_card, "device_fp": "invalid"})[0], 400)
        self.assertEqual(self.post(self.register, {"card": old_card, "device_fp": "a" * 64})[0], 200)
        self.assertEqual(self.post(self.status, {"card": old_card})[1]["cards"], [self.other_card])
        received = {"received": [self.other_card["instance_id"]], "card": old_card}
        self.assertEqual(self.post(self.status, received)[1]["cards"], [])
        self.assertEqual(self.post(self.status, self.body)[1]["cards"], [])
        self.assertEqual(self.post(self.status, dict(self.body, include_seen=True))[1]["cards"], [self.other_card])
        self.assertEqual(self.post(self.status, {"card": self.other_card}, sender=self.other)[1]["cards"],
                         [self.body["card"]])
        self.assertEqual(self.hub._card(old_card["instance_id"]), self.body["card"])
        with self.hub._db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM device_identities").fetchone()[0], 0)
        self.assertEqual(self.post("/api/diplomat/inbox", {})[0], 200)

    def test_bad_card_wrong_issuer_and_replay_do_not_consume_pending_cards(self):
        self.pair()
        self.assertEqual(self.post(self.status, self.body, tls=False)[0], 426)
        self.assertEqual(self.post(self.status, {}, sender=self.other)[0], 426)
        self.assertEqual(self.post(self.status, dict(self.body, admin=True))[0], 426)
        self.assertEqual(self.post(self.status, {"card": self.other_card})[0], 403)
        self.assertEqual(self.post(self.status, {"card": dict(self.body["card"], owner_alias="edited")})[0], 403)
        self.assertEqual(self.post(self.status, dict(self.body, received=[self.other_card["instance_id"]]),
                                   bad_signature=True)[0], 403)
        self.assertEqual(self.post(self.status, dict(self.body, include_seen=1))[0], 400)
        signed = sign_peer_http_request("POST", self.status, canonical_json(self.body), data_dir=self.pc)
        with mock.patch.object(wire, "sign_peer_http_request", return_value=signed):
            self.assertEqual(self.post(self.status, self.body)[1]["cards"], [self.other_card])
            self.assertEqual(self.post(self.status, self.body)[0], 403)
        for route in ("pair/create", "pair/claim", "pair/remove", "primary/state-sync", "tenant/upsert"):
            self.assertEqual(self.post("/api/diplomat/" + route, self.body)[0], 426)
        stranger = self.pc.parent / "unknown"
        self.assertEqual(self.post(self.status, {"card": make_peer_card(data_dir=stranger)}, sender=stranger)[0], 426)
        self.hub.env["JARVIS_V1_TLS_UNTIL"] = str(int(time.time()) - 1)
        self.assertEqual(self.post(self.status, self.body)[0], 426)
        self.assertEqual(self.v2(self.status, self.body, self.pc)["cards"], [self.other_card])

    def test_only_paired_signed_control_boxes_survive_tls_grace(self):
        self.pair()
        ping = build_control_envelope(self.other_card, "PING", {"sent_ts": time.time(), "nonce": "test"},
                                      data_dir=self.pc)
        self.assertEqual(self.post(self.send, ping, tls=False)[0], 426)
        self.assertEqual(self.post(self.send, dict(ping, v=2))[0], 400)
        self.assertEqual(self.post(self.send, {"box": ping["box"]})[0], 426)
        self.assertEqual(self.post(self.send, dict(ping, sig="0" * 128))[0], 403)
        self.assertEqual(self.post(self.send, ping)[0], 200)
        self.assertEqual(self.v2("/api/diplomat/inbox", {}, self.other)["envelopes"], [ping])
        self.v2("/api/diplomat/pair/remove", {"peer_id": self.other_card["instance_id"]}, self.pc)
        again = build_control_envelope(self.other_card, "PING", {"sent_ts": time.time(), "nonce": "another"},
                                       data_dir=self.pc)
        self.assertEqual(self.post(self.send, again)[0], 403)
