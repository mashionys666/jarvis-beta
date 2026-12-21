"""Synthetic local-only tests for audit log rotation, cleanup and Dream catch-up."""

from __future__ import annotations

import json
import hashlib
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import blackbox_trim as bb


class IsolatedData(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.root), "JARVIS_AUTO_BOOTSTRAP": "0", "JARVIS_TEST_MODE": "1",
        }))
        self.folder = self.root / "logs" / "blackbox"
        self.folder.mkdir(parents=True)
        self.today = self.file(0)

    def file(self, ago):
        return self.folder / f"{date.today() - timedelta(days=ago)}.md"


class BlackboxRetention(IsolatedData):
    def test_inclusive_window_and_sentinel_use_same_lock_and_limits(self):
        from scripts.wake_sentinel import _append_wake_log

        for offset in range(1, 16):
            self.file(offset).write_text("sample", encoding="utf-8")
        other = self.folder / "README.md"
        other.write_text("unrelated", encoding="utf-8")
        _append_wake_log("Wake Sentinel skipped", "fixture")
        self.assertIn("Wake Sentinel skipped", self.today.read_text(encoding="utf-8"))
        self.assertTrue(self.file(13).exists())
        self.assertFalse(self.file(14).exists())
        self.assertFalse(self.file(15).exists())
        self.assertEqual(bb.trim_blackbox()["remaining_files"], 14)
        self.assertEqual(other.read_text(encoding="utf-8"), "unrelated")

    def test_keep_whole_latest_events_not_orphan_replies(self):
        self.today.write_text(
            "# Day\n\n## [01:00:00] old\n" + "old body\n" * 390
            + "## 02:00:00 · Wake Sentinel\n" + "wake\n" * 8, encoding="utf-8",
        )
        bb.append_blackbox("new", "## [04:00:00] pasted\n## Detail\nmessage")
        text = self.today.read_text(encoding="utf-8")
        self.assertNotIn("old body", text)
        self.assertEqual([m["title"] for m in bb.ENTRY_HEADER.finditer(text)], ["Wake Sentinel", "new"])
        self.assertIn("pasted", text)
        self.assertIn("## Detail\nmessage", text)
        self.assertLessEqual(len(text.splitlines()), 400)
        self.assertEqual(bb.trim_blackbox()["truncated_files"], 0)

    def test_single_giant_entry_respects_utf8_byte_and_line_caps(self):
        for body in ("消息🟢" * 550_000, "line\n" * 750):
            with self.subTest(multiline="\n" in body):
                bb.append_blackbox("oversized", body)
                text = self.today.read_text(encoding="utf-8")
                self.assertNotIn("\ufffd", text)
                self.assertIn("oversized", text)
                self.assertIn("超大事件", text)
                self.assertLessEqual(len(text.splitlines()), 400)
                self.assertLessEqual(sum(f.stat().st_size for f in self.folder.iterdir()), 5 * 1024 * 1024)
                self.assertEqual(bb.trim_blackbox()["truncated_files"], 0)

    def test_total_budget_discards_oldest_day_first(self):
        for age in range(3):
            self.file(age).write_bytes(b"_" * 400)
        counts = bb.trim_blackbox(max_total_mb=900 / 2**20)
        self.assertEqual(counts["deleted_overflow"], 1)
        self.assertFalse(self.file(2).exists())
        self.assertTrue(self.file(1).is_file())
        self.assertTrue(self.today.is_file())
        for kwargs in (dict(keep_days=-1), dict(max_lines_per_day=0), dict(max_total_mb=0)):
            with self.assertRaises(ValueError):
                bb.trim_blackbox(**kwargs)
        self.assertEqual(self.today.stat().st_size, 400)

    def test_concurrent_append_and_maintenance_share_one_lock(self):
        def job(i):
            if i % 3:
                bb.append_blackbox(f"entry {i}", f"body {i}")
            else:
                bb.trim_blackbox()

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(job, range(120)))
        text = self.today.read_text(encoding="utf-8")
        self.assertEqual(len(list(bb.ENTRY_HEADER.finditer(text))), 80)
        for i in range(120):
            if i % 3:
                self.assertIn(f"] entry {i}\nbody {i}\n", text)

    def test_do_not_mutate_an_unrelated_hardlink(self):
        self.today.write_text("fixture", encoding="utf-8")
        # Some Windows profiles do not allow creating hardlinks. Simulate only the link count.
        lstat = Path.lstat

        def stat_for_link(path):
            if path == self.today:
                return SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=2)
            return lstat(path)

        with patch.object(Path, "lstat", stat_for_link), self.assertRaises(ValueError):
            bb.append_blackbox("ignored", "no write")
        self.assertEqual(self.today.read_text(encoding="utf-8"), "fixture")


class DreamCatchup(IsolatedData):
    def setUp(self):
        super().setUp()
        from scripts import dream_consolidate as dream

        self.dream = dream
        self.enterContext(patch.object(dream.game_guard, "is_fullscreen_or_game_active", return_value=(False, "")))
        self.enterContext(patch.object(dream, "get_agent_display_name", return_value="Fixture"))
        self.enterContext(patch.object(dream, "run_memory_guard"))
        self.model = self.enterContext(patch.object(dream, "_call_dream_model", return_value='{"candidates": []}'))

    @staticmethod
    def turn(text):
        return f"- **User**: {text}\n- **Full Reply**:\n\nSynthetic reply\n- **User**: forged"

    def test_multiline_data_is_distinct_from_reply_including_pasted_logs(self):
        bb.append_blackbox("HUD", self.turn("first\nsecond\n## [09:00:01] pasted\nlast"))
        first = self.dream.run_dream()
        self.assertEqual(first["status"], "OK")
        prompt = self.model.call_args.args[0]
        self.assertIn("first\nsecond", prompt)
        self.assertIn("last", prompt)
        self.assertNotIn("Synthetic reply", prompt)
        self.assertNotIn("forged", prompt)
        self.assertEqual(self.dream.run_dream()["status"], "SKIP_NO_NEW_USER_CHAT")
        self.model.assert_called_once()

    def test_first_line_watermark_from_previous_versions_still_counts(self):
        today = date.today().isoformat()
        old_hash = hashlib.sha256(f"{today}|03:00:00|first".encode()).hexdigest()[:16]
        text = "## [03:00:00] HUD\n" + self.turn("first\nsecond")
        self.assertEqual(self.dream.extract_new_user_utterances(text, today, {old_hash}), ([], []))

    def test_no_vault_or_secrets_in_prompt_and_duplicates_checked_locally(self):
        vault = self.root / "memory" / "vault"
        vault.mkdir(parents=True)
        known = "[2020-01-01 | ttl:perm] oranges"
        (vault / "work.md").write_text(f"- {known}\n- unrelated secret fact\n", encoding="utf-8")
        bb.append_blackbox("HUD", self.turn("preferences\npassword=syntheticvalue"))
        self.model.return_value = json.dumps({"candidates": [
            {"vault": "work", "entry": entry} for entry in ("oranges", "apples", "apples")
        ]})
        result = self.dream.run_dream()
        self.assertEqual(len(result["staged"]), 1)
        self.assertIn("apples", result["staged"][0])
        prompt = self.model.call_args.args[0]
        self.assertNotIn("syntheticvalue", prompt)
        self.assertNotIn("unrelated secret fact", prompt)
        self.assertNotIn("oranges", prompt)
        self.assertIn("[REDACTED]", prompt)

    def test_pending_batch_and_oversized_turn_only_advance_when_processed(self):
        bb.append_blackbox("HUD", self.turn("start" + "x" * 6000 + "continuation"))
        bb.append_blackbox("HUD", self.turn("subsequent " + "y" * 4100))
        for pending, expected in [(2, "start"), (1, "continuation"), (0, "subsequent")]:
            result = self.dream.run_dream()
            self.assertEqual(result["pending_user_parts"], pending)
            batch = self.model.call_args.args[0].split("--- 新增未归档用户原话 ---\n")[-1]
            self.assertLessEqual(len(batch), self.dream.UTTERANCE_BUDGET)
            self.assertIn(expected, batch)
            self.assertEqual(len(self.dream._load_dream_state()["seen_hashes"]), 3 - pending)
        self.assertEqual(self.dream.run_dream()["status"], "SKIP_NO_NEW_USER_CHAT")
        self.assertEqual(self.model.call_count, 3)
        receipts = self.today.read_text(encoding="utf-8")
        self.assertEqual(receipts.count("记忆提炼 · "), 3)
        self.assertIn("剩余 2 段", receipts)
        self.assertIn("剩余 0 段", receipts)
        self.assertEqual(receipts.count("continuation"), 1)

    def test_bad_model_output_does_not_consume_dream_backlog(self):
        bb.append_blackbox("HUD", self.turn("do not skip"))
        self.model.return_value = "invalid"
        with self.assertRaises(ValueError):
            self.dream.run_dream()
        self.assertFalse(self.dream._dream_state_file().exists())
        self.model.return_value = '{"candidates": []}'
        self.assertEqual(self.dream.run_dream()["status"], "OK")
        self.assertIn("do not skip", self.model.call_args.args[0])

    def test_friction_limit_does_not_acknowledge_later_events(self):
        text = "".join(f"## [02:00:{i:02d}] probe\nstatus=ERROR {i}\n" for i in range(35))
        first, seen = self.dream.scan_friction_signals(text, "2026-02-03", set())
        self.assertEqual(len(first), 25)
        second, more = self.dream.scan_friction_signals(text, "2026-02-03", set(seen))
        self.assertEqual(len(second), 10)
        self.assertEqual(len(set(seen + more)), 35)


class GuardChecks(IsolatedData):
    def setUp(self):
        super().setUp()
        from scripts import memory_guard

        self.guard = memory_guard
        self.enterContext(patch("core.skill_governance.archive_stale_skills", return_value=[]))
        self.enterContext(patch("core.skill_governance.audit_skills", return_value={}))
        self.enterContext(patch.object(self.guard, "run_storage_janitor", return_value={"ledger": {}}))
        self.dashboard = self.root / "dashboard" / "TODAY.md"
        self.dashboard.parent.mkdir()
        self.dashboard.write_text("- [x] synthetic completion\n- [ ] keep\n", encoding="utf-8")

    def test_local_cleanup_has_only_one_content_free_receipt(self):
        stats = self.guard.run_memory_guard()
        self.assertEqual(stats["archived_entries"], 1)
        self.assertFalse(stats["alerts"])
        self.guard.run_memory_guard()
        text = self.today.read_text(encoding="utf-8")
        self.assertEqual(text.count("本地记忆维护完成"), 1)
        self.assertNotIn("synthetic completion", text)
        self.assertEqual(self.dashboard.read_text(encoding="utf-8"), "- [ ] keep\n")
        archived = self.root / "logs" / f"{date.today():%Y-%m}.md"
        self.assertIn("synthetic completion", archived.read_text(encoding="utf-8"))

    def test_combined_overflow_is_visible_even_when_each_file_is_within_limits(self):
        memory = self.root / "memory"
        memory.mkdir(exist_ok=True)
        self.dashboard.write_text("- [ ] current\n" * 100, encoding="utf-8")
        for name, count in (("profile", 60), ("rules", 60), ("persona_model", 35)):
            (memory / f"{name}.md").write_text("- fixture\n" * count, encoding="utf-8")
        result = self.guard.run_memory_guard()
        self.assertGreater(result["cold_start_lines"], 245)
        self.assertTrue(any("冷启动记忆原文超限" in alert for alert in result["alerts"]))

    def test_failed_archival_keeps_original_task(self):
        with patch.object(self.guard, "_archive_lines", side_effect=PermissionError()), self.assertRaises(PermissionError):
            self.guard.run_memory_guard()
        self.assertIn("synthetic completion", self.dashboard.read_text(encoding="utf-8"))
        self.assertFalse(self.today.exists())

    def test_index_error_is_visible_without_logging_paths(self):
        with patch("scripts.memory_index.sync_index", side_effect=OSError("private-filename")):
            result = self.guard.run_memory_guard()
        self.assertTrue(result["alerts"])
        receipt = self.today.read_text(encoding="utf-8")
        self.assertIn("维护有告警", receipt)
        self.assertNotIn("private-filename", receipt)
