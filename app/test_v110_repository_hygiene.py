"""Privacy regression tests using only synthetic data and mocked delivery."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import export_public_repo as exporter
from scripts import heartbeat, privacy_scan


class LocalChangeTests(unittest.TestCase):
    def test_no_git_or_unrequested_delivery(self):
        with (
            patch("core.proc.run", side_effect=AssertionError("unexpected command")) as run,
            patch.object(heartbeat, "append_blackbox") as log,
            patch.object(heartbeat, "send_wechat", return_value=(True, "ok")) as send,
            patch.object(heartbeat, "get_owner_title", return_value="test"),
            patch.object(heartbeat, "get_agent_display_name", return_value="test"),
        ):
            for legacy in (False, True):
                self.assertTrue(heartbeat.sync_memory_and_notify("add", "sample", False, legacy)[0])
                send.assert_not_called()
                self.assertTrue(heartbeat.sync_memory_and_notify("add", "sample", True, legacy)[0])
                self.assertIn("sample", send.call_args.args[1])
                self.assertNotIn("云端", send.call_args.args[1])
                send.reset_mock()
            run.assert_not_called()
            self.assertEqual(log.call_count, 4)

    def test_mail_resolution_refuses_plaintext(self):
        with (
            patch.dict(os.environ, WECOM_PROXY_URL="http://example.com/wecom", JARVIS_MOBILE_TOKEN="test"),
            patch.object(sys, "argv", ["heartbeat.py", "--ack-mail", "test"]),
            patch.object(heartbeat, "load_dotenv"),
            patch.object(heartbeat, "resolve_pending_followups", return_value=[]),
            patch("urllib.request.build_opener") as opener,
            patch("builtins.print"),
        ):
            self.assertEqual(heartbeat.main(), 0)
            opener.assert_not_called()

    def test_manual_workflow_read_only(self):
        workflow = exporter.ROOT_DIR / ".github/workflows/jarvis_cloud_watch.yml"
        source = workflow.read_text(encoding="utf-8")
        self.assertIn("contents: read", source)
        self.assertIn("persist-credentials: false", source)
        for name in ("watch", "urgent", "brief"):
            self.assertIn(name + ")", source)
        for forbidden in ("git add", "git commit", "git push", "CTRL_TEXT", "contents: write"):
            self.assertNotIn(forbidden, source)


class ExportProfilesTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, self.target = base / "src", base / "out"
        self.enterContext(patch.object(privacy_scan, "ROOT_DIR", self.source))

    def write(self, rel, text="sample"):
        path = self.source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def export(self, **options):
        return exporter.export_public_repo(self.target, source_dir=self.source, **options)

    def test_shared_exclusions_and_internal_docs(self):
        common = ["scripts/cloud_node.py", "core/personal_vault.py", "templates/en/vault/INDEX.md",
                  "templates/zh-CN/profile.md", "templates/.env.example"]
        private = ["memory/profile.md", "dashboard/TODAY.md", "logs/2026-01.md",
                   "docs/internal/MEMORY/private.md", "docs/internal/vaults/member/key.json",
                   "app/voice_aliases_private.py", "core/Cloud_Brief.md", "app/.ENV.local",
                   "worker/.agent_identity.json.bak", "app/.BRAIN_CONFIG.JSON", "scripts/reminders.json"]
        internal = ["docs/internal/DEVELOPER_SETUP.md"]
        internal.extend(path for path in exporter.BUSINESS_EXCLUSIONS
                        if path.startswith("scripts/") and path.endswith(".py"))
        for rel in [*common, *private, *internal]:
            self.write(rel)
        result = self.export(profile="internal")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["privacy_scan"]["strict"])
        for rel in [*common, *internal]:
            self.assertTrue((self.target / rel).is_file(), rel)
        for rel in private:
            self.assertFalse((self.target / rel).exists(), rel)
        self.assertIn("DEVELOPER_SETUP.md", (self.target / "README.md").read_text(encoding="utf-8"))
        self.assertTrue(self.export(strict_scan=True, overwrite=True)["ok"])
        for rel in [*private, *internal]:
            self.assertFalse((self.target / rel).exists(), rel)
        for rel in common:
            self.assertTrue((self.target / rel).is_file(), rel)

    def test_internal_scan_blocks_local_terms_and_credentials_before_overwrite(self):
        self.write(privacy_scan.LOCAL_RULES_FILE, '{"strict_terms":["sample_private_identity"]}')
        self.write("docs/internal/notes.md", "sample_private_identity")
        self.write("worker/module.py", "sk" + "-" + "z" * 24)
        self.target.mkdir()
        (self.target / "old.txt").write_text("keep", encoding="utf-8")
        with patch("core.proc.run") as run:
            result = self.export(profile="internal", overwrite=True, init_git=True)
            run.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertEqual({f["rule"] for f in result["privacy_scan"]["blocking_findings"]},
                         {"private_name", "secret"})
        self.assertEqual(result["privacy_scan"]["deferred_warnings"], [])
        self.assertEqual([f.name for f in self.target.iterdir()], ["old.txt"])

    def test_internal_names_are_public_only_exclusions(self):
        self.write("worker/module.py", privacy_scan.PUBLIC_ONLY_TERMS[0])
        self.assertFalse(self.export(strict_scan=True)["ok"])
        self.assertTrue(self.export(profile="internal")["ok"])
        self.assertFalse(privacy_scan.run_privacy_scan(self.target, strict=True)["ok"])
        self.assertTrue(privacy_scan.run_privacy_scan(self.target, profile="internal")["ok"])

    def test_invalid_or_signed_internal_profile_rejected(self):
        self.assertFalse(self.export(profile="unknown")["ok"])
        self.assertFalse(self.export(profile="internal", sign=True)["ok"])
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
