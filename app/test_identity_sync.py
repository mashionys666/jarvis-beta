"""Local rename and signed registration tests with an in-memory relay transport."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import identity_service as service
from app.peer_bridge import PeerBridge, PeerRelayClient, PeerRelayError, probe_peer_status
from core import peer_settings, secure_relay
from core.identity import ensure_agent_identity, get_agent_profile, update_agent_profile, upsert_peer
from core.peer_crypto import load_relay_box_key
from core.peer_protocol import verify_peer_card
from scripts import cockpit_identity_api as cockpit, peer_cli


class NameSyncTests(unittest.TestCase):
    url = "https://relay.invalid"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = root / "desktop"
        self.enterContext(mock.patch.dict(os.environ, JARVIS_TEST_MODE="1", JARVIS_DATA_DIR=str(self.data),
                                          JARVIS_ENV_FILE=str(self.data / ".env"), JARVIS_IDENTITY_ANCHOR_PATH="off"))
        self.private, self.public = load_relay_box_key(root / "relay")
        self.posts = []
        self.on_register = None
        self.exchange = self.enterContext(mock.patch.object(PeerRelayClient, "_exchange", side_effect=self._exchange))
        peer_settings.save_relay_settings(self.url, False, data_dir=self.data)

    def _exchange(self, path, raw, headers, timeout):
        if path == secure_relay.HELLO:
            return {"v": secure_relay.VERSION, "public": self.public}
        payload, key = secure_relay.open_request(self.private, path, headers["X-Jarvis-Id"], json.loads(raw))
        self.assertEqual(path, "/api/diplomat/register-self")
        self.assertEqual(set(payload), {"card", "device_fp"})
        self.assertTrue(verify_peer_card(payload["card"]))
        self.posts.append(payload["card"])
        reply = {"ok": True, "card": payload["card"]}
        if self.on_register:
            self.on_register(reply)
        return secure_relay.seal_reply(key, raw, reply)

    def test_private_local_state_and_validation(self):
        peer_settings.save_relay_settings("", False, data_dir=self.data)
        self.assertEqual(service.identity_status()["sync"], "local_only")
        self.assertNotIn("instance_id", get_agent_profile(self.data))
        for invalid in (None, "", "one\ntwo", "a" * 25):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                service.rename_self(invalid)
        before = update_agent_profile(owner_title="Captain", capabilities=["peer.deliver"], data_dir=self.data)
        status = service.rename_self(" 星河 ")
        self.assertEqual(set(status), {"agent_name", "previous_names", "sync"})
        self.assertEqual(status["agent_name"], "星河")
        self.assertEqual(status["sync"], "local_only")
        self.assertEqual(service.rename_self("星河"), status)
        after = ensure_agent_identity(self.data)
        for field in ("owner_title", "instance_id", "pubkey_hex", "capabilities", "capabilities_sig"):
            self.assertEqual(before[field], after[field])
        self.exchange.assert_not_called()

    def test_cli_cockpit_and_skill_share_one_pending_profile(self):
        args = SimpleNamespace(data_dir=self.data, set_name="星桥", set_title="Captain")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(peer_cli._identity(args), 0)
        self.assertEqual(json.loads(output.getvalue())["sync"], "pending")
        result = cockpit._save_identity({"agent_name": "流光"}, self.data, self.data / ".env")
        self.assertEqual(result["state"]["owner_title"], "Captain")
        self.assertEqual(result["state"]["sync"], "pending")
        status = service.rename_self("北辰")
        self.assertEqual(status["previous_names"][:2], ["流光", "星桥"])
        self.exchange.assert_not_called()
        PeerRelayClient(data_dir=self.data).register_self()
        self.assertEqual([p["agent_name"] for p in self.posts], ["北辰"])
        self.assertEqual(set(self.posts[0]), {"instance_id", "pubkey_hex", "agent_name", "owner_alias", "sig"})
        self.assertEqual(cockpit.identity_state(self.data)["sync"], "registered")
        self.assertEqual(service.identity_status()["sync"], "registered")
        self.assertEqual(service.rename_self("北辰")["sync"], "registered")
        self.assertEqual(len(self.posts), 1)

    def test_stale_editor_cannot_undo_a_chat_rename(self):
        old = cockpit.identity_state(self.data)
        service.rename_self("云杉", data_dir=self.data)
        title = cockpit._save_identity({"user_title": "Captain"}, self.data, self.data / ".env")
        self.assertEqual(title["state"]["agent_name"], "云杉")
        with self.assertRaises(ValueError):
            cockpit._save_identity({"agent_name": "过时的编辑", "expected_name_revision": old["name_revision"]},
                                   self.data, self.data / ".env")
        self.assertEqual(cockpit.identity_state(self.data)["agent_name"], "云杉")

    def test_late_receipt_cannot_confirm_same_spelling_or_erase_a_newer_receipt(self):
        service.rename_self("北辰")

        def rename_back(reply):
            service.rename_self("落星")
            service.rename_self("北辰")

        self.on_register = rename_back
        client = PeerRelayClient(data_dir=self.data)
        client.register_self()
        self.assertEqual(service.identity_status()["sync"], "pending")

        def register_newer(reply):
            self.on_register = None
            service.rename_self("新名")
            PeerRelayClient(data_dir=self.data).register_self()

        self.on_register = register_newer
        client.register_self()
        state = service.identity_status()
        self.assertEqual((state["agent_name"], state["sync"]), ("新名", "registered"))

    def test_mismatched_card_and_changed_relay_never_count_as_confirmed(self):
        service.rename_self("晴空")
        client = PeerRelayClient(data_dir=self.data)
        self.on_register = lambda reply: reply.update(card={})
        with self.assertRaises(PeerRelayError):
            client.register_self()
        self.assertEqual(service.identity_status()["sync"], "pending")
        self.on_register = None
        client.register_self()
        self.assertEqual(service.identity_status()["sync"], "registered")
        peer_settings.reset_relay_box_pin(self.url, data_dir=self.data)
        self.assertEqual(service.identity_status()["sync"], "pending")
        self.on_register = lambda reply: peer_settings.save_relay_settings(
            "https://second.invalid", False, data_dir=self.data)
        client.register_self()
        self.assertEqual(service.identity_status()["sync"], "pending")

    def test_bridge_restarts_after_offline_changes_and_ignores_its_own_receipt(self):
        service.rename_self("离线甲")
        offline = PeerBridge(None, data_dir=self.data)
        with (mock.patch.object(PeerRelayClient, "_exchange", side_effect=PeerRelayError(0, "offline")),
              mock.patch.object(offline._wake, "wait", side_effect=lambda delay: offline.stop()) as wait):
            offline._run()
        wait.assert_called_once_with(1)
        self.assertEqual(service.rename_self("离线乙")["sync"], "pending")
        worker = PeerBridge(None, data_dir=self.data)

        def poll(bridge):
            if poll_mock.call_count == 1:
                worker.notify_settings_changed()  # HUD noticed the receipt itself.
            elif poll_mock.call_count == 2:
                # Two offline writes can coalesce before the HUD observes either.
                service.rename_self("另一个名字")
                service.rename_self("离线乙")
            else:
                worker.stop()
            return {"cards_pending": False}

        with (mock.patch.object(PeerRelayClient, "sync_paired_cards"),
              mock.patch.object(PeerRelayClient, "poll", side_effect=poll) as poll_mock,
              mock.patch.object(worker._wake, "wait", side_effect=AssertionError("unexpected retry"))):
            worker._run()
        self.assertEqual([post["agent_name"] for post in self.posts], ["离线乙", "离线乙"])
        self.assertEqual(service.identity_status()["sync"], "registered")

    def test_probe_resolves_previous_names_and_rejects_ambiguous_matches_before_network(self):
        peer = ensure_agent_identity(self.data.parent / "peer")
        for name in ("天际", "天明"):
            upsert_peer(peer["instance_id"], peer["pubkey_hex"], name, data_dir=self.data)
        with mock.patch.object(PeerRelayClient, "post", return_value={}) as send:
            self.assertEqual(probe_peer_status("天际", handshake=False)["agent_name"], "天明")
            other = ensure_agent_identity(self.data.parent / "another")
            upsert_peer(other["instance_id"], other["pubkey_hex"], "天际", data_dir=self.data)
            with self.assertRaises(ValueError):
                probe_peer_status("天际", handshake=False)
            send.assert_called_once()
