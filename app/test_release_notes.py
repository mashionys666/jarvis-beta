"""Exercise the real updater using only a temporary signing key and an offline transport."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import release_integrity as integrity, updater
from scripts.export_public_repo import release_notes


class ReleaseNotesTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.key = Ed25519PrivateKey.generate()
        pub = self.key.public_key().public_bytes_raw().hex()
        self.enterContext(patch.object(integrity.lineage, "GENESIS_ROOT_PUBKEY_HEX", pub))
        self.enterContext(patch.object(updater, "is_private_author_repo", return_value=False))
        self.local = self.base / "current"
        self.remote = self.base / "target"
        for root in (self.local, self.remote):
            (root / "docs").mkdir(parents=True)
            (root / "jarvis_ctl.py").write_bytes(b"pass")
        self.doc = self.remote / "docs/RELEASE_1_1_1.md"
        self.doc.write_text("# 1.1.1\n## 本次更新\n更方便了。\n方便在哪。\n"
                            "## What's new\nEasier to use.\n## Install\nExtra details", encoding="utf8")
        self.sign(self.local, "1.1.0")

    def sign(self, root, version):
        return integrity.sign_release_manifest(root, version=version, private_key_bytes=self.key.private_bytes_raw(),
                                               release_notes=release_notes(root, version))

    def check(self, extra=(), **kwargs):
        commit = dict(sha="b" * 40, commit=dict(committer=dict(date=""), message="internal refactor (#1)"))
        raw = (self.remote / integrity.MANIFEST_FILENAME).read_bytes()
        with patch.object(updater, "_download", side_effect=[json.dumps(commit).encode(), raw, *extra]) as download:
            result = updater.check_for_updates(self.local, **kwargs)
            self.assertTrue(result["ok"], result)
            self.assertNotIn("internal refactor", str(result))
            self.assertEqual(download.call_count, 2 + len(extra))
            return result

    def test_scanned_public_sections_only(self):
        self.sign(self.remote, "1.1.1")
        result = self.check([(self.remote / integrity.SIG_FILENAME).read_bytes()])
        self.assertTrue(result["update_available"])
        self.assertEqual(result["remote_message"], "更方便了。\n方便在哪。")
        self.assertEqual(result["remote_message_en"], "Easier to use.")

    def test_old_and_current_manifests_do_not_fetch_preview_signature(self):
        self.sign(self.remote, "1.1.0")
        self.assertFalse(self.check()["update_available"])
        self.sign(self.remote, "1.1.2")
        self.assertEqual(self.check()["remote_message"], "")
        self.sign(self.local, "1.1.1")
        self.sign(self.remote, "1.1.1")
        self.assertFalse(self.check()["update_available"])

    def test_tampered_or_unavailable_preview_never_shows_commit_or_notes(self):
        self.sign(self.remote, "1.1.1")
        signature = (self.remote / integrity.SIG_FILENAME).read_bytes()
        path = self.remote / integrity.MANIFEST_FILENAME
        path.write_bytes(path.read_bytes().replace(b"Easier", b"Edited"))
        for unavailable in [signature, OSError("offline")]:
            result = self.check([unavailable])
            self.assertEqual((result["remote_message"], result["remote_message_en"]), ("", ""))

    def test_installation_recheck_does_not_redownload_the_preview(self):
        self.sign(self.remote, "1.1.1")
        result = self.check(include_notes=False)
        self.assertTrue(result["update_available"])
        self.assertEqual(result["remote_message"], "")

    def test_long_summary_is_not_silently_truncated(self):
        self.doc.write_text("## 本次更新\n" + "字" * 73, encoding="utf8")
        self.assertEqual(release_notes(self.remote, "1.1.1"), {})
