"""No external relay or real user data in these tests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core import state_sync


class LocalStatePrivacyTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.flag = self.base / state_sync._LOCAL_ONLY
        self.flag.parent.mkdir()
        self.client = Mock()
        self.enterContext(patch("core.peer_settings.get_relay_settings", return_value=("test", None)))

    def tick(self):
        return state_sync.tick_primary_state_sync(data_dir=self.base, client=self.client, min_interval_sec=0)

    def test_marker_prevents_read_check_and_upload(self):
        self.flag.touch()
        with patch.object(state_sync.zoning, "project") as project:
            self.assertFalse(self.tick())
            with self.assertRaises(PermissionError):
                state_sync.collect_primary_state_bundle(self.base)
            project.assert_not_called()
        self.client.post.assert_not_called()
        self.assertFalse((self.base / "memory/.state_sync_local.json").exists())

    def test_flag_added_while_collecting_blocks_post(self):
        self.client.post.return_value = {"primary": True, "enabled": True}
        def collect(_):
            self.flag.touch()
            return {"memory/cloud_brief.md": "language: en\n"}
        with patch.object(state_sync.zoning, "project", side_effect=collect):
            self.assertFalse(self.tick())
        self.client.post.assert_called_once_with(state_sync._STATE_SYNC_ROUTE, {"check": True}, timeout=8)

    def test_unreadable_flag_fails_closed(self):
        with patch.object(Path, "lstat", side_effect=PermissionError):
            self.assertTrue(state_sync._local_only(self.base))

    def test_unmarked_instance_retains_existing_opt_in(self):
        self.client.post.return_value = {"primary": True, "enabled": False}
        self.assertFalse(self.tick())
        self.client.post.assert_called_once_with(state_sync._STATE_SYNC_ROUTE, {"check": True}, timeout=8)
