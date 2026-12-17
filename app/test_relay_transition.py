"""Closed-loop V2 relay compatibility and idle traffic tests, without real accounts."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import peer_bridge as bridge


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(bridge, "get_relay_settings", return_value=("https://relay.invalid", False)))
        self.enterContext(patch.object(bridge, "make_peer_card", return_value={"sig": "same"}))
        self.factory = self.enterContext(patch.object(bridge, "PeerRelayClient"))
        self.client = self.factory.return_value
        self.worker = bridge.PeerBridge(None, data_dir=self.data)

    def run_responses(self, items):
        self.client.poll.side_effect = items
        self.worker.process_poll = Mock(side_effect=lambda *a, **kw: (
            self.worker.stop() if self.client.poll.call_count == len(items) else None))
        self.worker._run()

    def test_idle_polls_reuse_client_and_old_relay_still_refreshes(self):
        self.run_responses([{"cards_pending": False}] * 4 + [{"cards_pending": True}, {}, {}])
        self.assertEqual(self.client.poll.call_count, 7)
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(self.client.sync_paired_cards.call_count, 3)

    def test_incompatible_relay_backs_off_and_can_be_interrupted(self):
        self.client.register_self.side_effect = bridge.PeerRelayError(426, "upgrade")
        with patch.object(self.worker._wake, "wait", side_effect=lambda delay: self.worker.stop()) as wait:
            self.worker._run()
        wait.assert_called_once_with(300)
        self.client.poll.assert_not_called()


class PollFlagTests(unittest.TestCase):
    def test_authenticated_pair_change_is_visible_until_acknowledged(self):
        from app.test_peer_identity_and_federation import FederationTests
        fixture = FederationTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        ca, cb = fixture.ca, fixture.cb
        self.assertFalse(ca.poll()["cards_pending"])
        invitation = ca.pair_create("first owner")
        cb.pair_claim(invitation["code"])
        self.assertTrue(ca.poll()["cards_pending"])
        self.assertTrue(ca.poll()["cards_pending"])
        self.assertEqual(len(ca.sync_paired_cards()), 1)
        self.assertFalse(ca.poll()["cards_pending"])
