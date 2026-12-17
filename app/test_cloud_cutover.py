"""The V1 grace period cannot enroll a new sender or write a primary mirror."""
import io
from pathlib import Path
import ssl
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from app import tools
from core import secure_relay
from core.identity import canonical_json, ensure_agent_identity, sign_peer_http_request
from core.peer_crypto import load_relay_box_key
from core.peer_protocol import make_peer_card
from scripts.cloud_peer_hub import PeerHub


class CutoverTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pc = root / "client"
        self.other = root / "unregistered"
        owner = ensure_agent_identity(self.pc)["instance_id"]
        self.hub = PeerHub(root / "relay", env={"JARVIS_PRIMARY_INSTANCE_ID": owner}, poll_timeout=0)
        self.addCleanup(self.hub.close)
        _, self.key = load_relay_box_key(self.hub.data_dir)
        self.register = "/api/diplomat/register-self"
        self.body = {"card": make_peer_card(data_dir=self.pc)}

    def post(self, route, payload, *, tls=True, sender=None, bad_signature=False):
        raw = canonical_json(payload) if isinstance(payload, dict) else payload
        headers = sign_peer_http_request("POST", route, raw, data_dir=sender or self.pc)
        if bad_signature:
            raw += b" "
        connection = mock.Mock(spec=ssl.SSLSocket) if tls else None
        h = SimpleNamespace(path=route, connection=connection, rfile=io.BytesIO(raw), _send_json=mock.Mock(),
                            headers={**headers, "Content-Length": str(len(raw))})
        self.assertTrue(self.hub.dispatch(h, "POST", route))
        return h._send_json.call_args.args

    def test_signed_tls_grace_is_narrow_and_expires(self):
        raw, key = secure_relay.seal_request(self.key, self.register, self.body, self.pc)
        status, sealed = self.post(self.register, raw, tls=False)
        self.assertEqual(status, 200)
        self.assertEqual(secure_relay.open_reply(key, raw, sealed)["role"], "primary")
        self.assertEqual(self.post(self.register, self.body)[0], 426)
        self.hub.env["JARVIS_V1_TLS_UNTIL"] = "2000000000"
        with mock.patch("scripts.cloud_peer_hub.time.time", return_value=1900000000):
            self.assertEqual(self.post(self.register, self.body)[0], 200)
            self.assertEqual(self.post(self.register, self.body, tls=False)[0], 426)
            self.assertEqual(self.post(self.register, self.body, bad_signature=True)[0], 403)
            self.assertEqual(self.post(self.register, {"card": make_peer_card(data_dir=self.other)},
                                       sender=self.other)[0], 426)
            for op in ("primary/state-sync", "primary/vault", "admin/slots", "pair/create"):
                self.assertEqual(self.post("/api/diplomat/" + op, {"check": True})[0], 426)
        with mock.patch("scripts.cloud_peer_hub.time.time", return_value=2000000000):
            self.assertEqual(self.post(self.register, self.body)[0], 426)

    def test_cloud_timer_consent_is_scoped_to_its_content_and_time(self):
        payload = {"action": "add", "content": "synthetic", "at": "+2m"}
        action, args = tools._call_arguments("timer_remind", payload)
        build = lambda a: tools._tool_argv("timer_remind", action, a, self.pc, {})[0]
        self.assertNotIn("--cloud", build(args))
        _, hosted = tools._call_arguments("timer_remind", dict(payload, cloud=True))
        self.assertIn("--cloud", build(hosted))
        with mock.patch.dict(tools._PENDING_APPROVALS, {}, clear=True):
            def validate(a, token=""):
                return tools._approval("timer_remind", action, a, self.pc, {}, build(a), (), token)

            challenge = validate(hosted)
            self.assertEqual(challenge["status"], "confirmation_required")
            token = challenge["confirmation_code"]
            signed = dict(hosted, confirmation_code=token)
            self.assertEqual(validate(dict(signed, content="other"), token)["status"], "blocked")
            self.assertIsNone(validate(signed, token))
            self.assertEqual(validate(signed, token)["status"], "blocked")
