"""Ownership and retention tests with disposable brain, attachment, and SQLite paths."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from functools import partial
from pathlib import Path
from unittest import mock
from uuid import UUID, uuid4

from app.context_ledger import ContextLedger
from app.hud_attachments import prune_attachment_cache
from core import proc as jarvis_proc
from core import agy_janitor as janitor
from core.paths import ROOT_DIR

_MIB = 1024 * 1024
_DAY = 86400


class JanitorSandbox:
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data_dir = self.top / "data"
        self.temp_brain_dir = self.top / "temp_brain_dir"
        self.temp_brain_dir.mkdir()
        self.attach_dir = self.data_dir / ".attachments"
        self.ledger_path = self.data_dir / "memory" / "context_ledger.db"
        self.registry_path = self.data_dir / "logs" / "agy_owned_sessions.json"
        self.now = time.time()
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1",
            "JARVIS_AGY_BRAIN_DIR": str(self.temp_brain_dir),
            "JARVIS_DATA_DIR": str(self.data_dir),
            "JARVIS_ENV_FILE": str(self.top / "fixture.env"),
            "AGY_CONVERSATION_ID": "",
        }))

    def register(self, session_id, *, hours_ago=0, active=False):
        with mock.patch.object(janitor.time, "time", return_value=self.now - hours_ago * 3600):
            janitor.register_jarvis_agy_session(session_id, data_dir=self.data_dir, active=active)

    def read_registry(self):
        return json.loads(self.registry_path.read_text(encoding="utf-8"))

    def folder(self, *, size=1, hours_ago=0, owned=False, active=False):
        folder = self.temp_brain_dir / str(uuid4())
        folder.mkdir()
        with (folder / "reply.txt").open("wb") as handle:
            handle.truncate(size)
        timestamp = self.now - hours_ago * 3600
        os.utime(folder, (timestamp, timestamp))
        if owned:
            self.register(folder.name, hours_ago=hours_ago, active=active)
        return folder

    def sweep(self, **kwargs):
        return janitor.sweep_jarvis_agy_brain(brain_dir=self.temp_brain_dir, data_dir=self.data_dir, **kwargs)

    @staticmethod
    def link_directory(link, target):
        if os.name == "nt":
            jarvis_proc.run(["cmd.exe", "/d", "/c", "mklink", "/j", str(link), str(target)],
                           check=True, capture_output=True)
        else:
            link.symlink_to(target, target_is_directory=True)

    def append_turn(self, ledger, *, channel="desktop", engine="agy", session_ref="", days_ago=31, text="fixture"):
        return ledger.append_turn(
            origin="local", channel=channel, engine=engine, model="fixture", user_text=text,
            assistant_text="reply", session_ref=session_ref, ts=self.now - days_ago * _DAY,
        )[0]


class BrainJanitorTests(JanitorSandbox, unittest.TestCase):
    def test_brain_root_cannot_redirect_to_another_cache(self):
        linked = self.top / "linked-root"
        self.link_directory(linked, self.temp_brain_dir)
        with self.assertRaises(ValueError):
            janitor.resolve_agy_brain_dir(linked)

    def test_cli_cache_takes_precedence_without_opening_the_ide_tree(self):
        with mock.patch.object(Path, "home", return_value=self.top):
            cli, legacy = janitor._brain_locations()
            legacy.mkdir(parents=True)
            self.assertEqual(janitor.resolve_agy_brain_dir(legacy), legacy.resolve())
            self.assertEqual(janitor._default_brain_dir(), legacy)
            cli.mkdir(parents=True)
            self.assertEqual(janitor._default_brain_dir(), cli)
            self.assertEqual(janitor.resolve_agy_brain_dir(), self.temp_brain_dir)
            for cache in (cli, legacy):
                self.assertIsNone(janitor._sweep_root(cache))

    def test_unregistered_ide_folder_survives_all_limits(self):
        stranger = self.folder(hours_ago=100 * 24, size=500 * _MIB)
        owned = self.folder(hours_ago=100 * 24, owned=True)

        report = self.sweep(keep_recent_retired=0, max_total_mb=0)

        self.assertEqual(report["scanned_owned"], 1)
        self.assertEqual(report["deleted_count"], 1)
        self.assertFalse(owned.exists())
        self.assertEqual((stranger / "reply.txt").stat().st_size, 500 * _MIB)

    def test_active_ids_and_ide_metadata_block_deletion(self):
        ide = self.folder(owned=True)
        (ide / "plan.md.metadata.json").write_text("{}", encoding="utf-8")
        active_channel = self.folder(owned=True)
        active_warm = self.folder(owned=True, active=True)
        environment = self.folder(owned=True)
        with mock.patch.dict(os.environ, {"AGY_CONVERSATION_ID": environment.name.upper()}):
            report = self.sweep(active_ids={active_channel.name.upper()}, keep_recent_retired=0, max_total_mb=0)

        self.assertEqual(report["skipped_active"], 3)
        self.assertEqual(report["skipped_ide_guard"], 1)
        self.assertEqual(report["deleted_count"], 0)
        self.assertTrue(all(path.is_dir() for path in (ide, active_channel, active_warm, environment)))

    def test_count_and_age_limits(self):
        newest = [self.folder(hours_ago=age, owned=True) for age in (1, 2, 3)]
        overflow = self.folder(hours_ago=4, owned=True)
        self.assertEqual(self.sweep()["deleted_count"], 1)
        self.assertFalse(overflow.exists())
        self.assertTrue(all(folder.is_dir() for folder in newest))

        self.register(newest[-1].name, hours_ago=13)
        self.assertEqual(self.sweep()["deleted_count"], 1)
        self.assertFalse(newest[-1].exists())
        self.assertTrue(all(folder.is_dir() for folder in newest[:-1]))

    def test_bytes_limit_evicts_oldest_and_dry_run_preserves_files(self):
        oldest = self.folder(hours_ago=3, size=15 * _MIB, owned=True)
        survivors = [self.folder(hours_ago=age, size=14 * _MIB, owned=True) for age in (1, 2)]
        before = self.registry_path.read_bytes()

        preview = self.sweep(dry_run=True)
        self.assertEqual((preview["deleted_count"], preview["freed_bytes"]), (1, 15 * _MIB))
        self.assertTrue(oldest.is_dir())
        self.assertEqual(self.registry_path.read_bytes(), before)
        live = self.sweep()
        self.assertEqual(live["freed_bytes"], preview["freed_bytes"])
        self.assertFalse(oldest.exists())
        self.assertTrue(all(folder.is_dir() for folder in survivors))

    def test_folder_and_nested_reparse_points_are_refused(self):
        outside = self.top / "outside_brain"
        outside.mkdir()
        marker = outside / "user.txt"
        marker.write_text("fixture", encoding="utf-8")
        direct = self.temp_brain_dir / str(uuid4())
        self.register(direct.name)
        nested = self.folder(owned=True)
        self.link_directory(direct, outside)
        (nested / "child").mkdir()
        self.link_directory(nested / "child" / "redirect", outside)

        self.assertEqual(self.sweep(keep_recent_retired=0)["deleted_count"], 0)
        self.assertTrue(direct.is_dir())
        self.assertTrue((nested / "child" / "redirect").is_dir())
        self.assertEqual(marker.read_text(encoding="utf-8"), "fixture")

    def test_valid_seed_survives_loss_of_ledger_evidence(self):
        owned = self.folder()
        invalid = self.temp_brain_dir / "not-a-uuid"
        invalid.mkdir()
        result = self.sweep(seeded_owned_ids={owned.name.upper(), invalid.name})
        self.assertEqual(result["deleted_count"], 0)
        self.assertIn(owned.name, self.read_registry())
        self.assertEqual(self.sweep(keep_recent_retired=0)["deleted_count"], 1)
        self.assertFalse(owned.exists())
        self.assertTrue(invalid.is_dir())

    def test_registry_cap_discards_only_missing_retired_records(self):
        ids = [str(UUID(int=index)) for index in range(1, 2002)]
        self.registry_path.parent.mkdir(parents=True)
        (self.temp_brain_dir / ids[0]).mkdir()
        records = {
            key: {"first_seen": self.now, "last_used": self.now, "retired_at": index}
            for index, key in enumerate(ids[:-1])
        }
        records[ids[1]]["retired_at"] = None
        self.registry_path.write_text(json.dumps(records), encoding="utf-8")
        self.register(ids[-1])
        saved = self.read_registry()
        self.assertEqual(len(saved), 2000)
        self.assertIn(ids[0], saved)
        self.assertIn(ids[1], saved)
        self.assertNotIn(ids[2], saved)
        self.assertIn(ids[-1], saved)

    def test_test_mode_requires_explicit_brain_and_registration_data_paths(self):
        session_id = str(uuid4())
        janitor.register_jarvis_agy_session(session_id)
        self.assertFalse(self.registry_path.exists())
        self.register(session_id + "\n")
        self.assertFalse(self.registry_path.exists())
        with (
            mock.patch.dict(os.environ, {"JARVIS_AGY_BRAIN_DIR": ""}),
            mock.patch.object(janitor, "resolve_agy_brain_dir") as resolve,
        ):
            janitor.sweep_jarvis_agy_brain(data_dir=self.data_dir, seeded_owned_ids={session_id})
        resolve.assert_not_called()

        with mock.patch.object(janitor, "_default_brain_dir", return_value=self.temp_brain_dir):
            with mock.patch.object(janitor, "_choose_retired") as choose_retired:
                self.sweep(seeded_owned_ids={session_id})
        choose_retired.assert_not_called()


class AgyLifecycleTests(JanitorSandbox, unittest.IsolatedAsyncioTestCase):
    async def test_warm_init_and_close_register_and_retire(self):
        from app import agy_warm_pool as warm

        session_id = str(uuid4())
        proc = mock.Mock(returncode=None, stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader())
        proc.wait = mock.AsyncMock(return_value=0)
        proc.stdout.feed_data(json.dumps({"event": "init", "conversation_id": session_id}).encode("utf-8") + b"\n")
        register = partial(janitor.register_jarvis_agy_session, data_dir=self.data_dir)
        retire = partial(janitor.retire_jarvis_agy_session, data_dir=self.data_dir)
        session = warm.AgyWarmSession(("fixture", (), str(self.top), ""), 1, mock.Mock())

        with (
            mock.patch.object(warm.asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=proc)),
            mock.patch.object(warm, "WinJobProcessGuard"),
            mock.patch.object(warm, "register_jarvis_agy_session", side_effect=register),
            mock.patch.object(warm, "retire_jarvis_agy_session", side_effect=retire),
        ):
            try:
                await session._start("agy.exe", {}, enforce_guards=False, idle_timeout=1)
                self.assertIsNone(self.read_registry()[session_id]["retired_at"])
                self.assertIn(session_id, warm.live_agy_conversation_ids())
            finally:
                session.close()
            await asyncio.gather(session.stderr_task, session.exit_task, return_exceptions=True)

        self.assertIsInstance(self.read_registry()[session_id]["retired_at"], float)
        self.assertNotIn(session_id, warm.live_agy_conversation_ids())

    async def test_one_off_continuation_is_retired_on_destroy(self):
        from app import backends, runners
        from app.router import RouteDecision

        runner = runners.AgyRunner()
        route = RouteDecision("agy", "fixture", "low", "Fixture", "unit test")
        session_id = str(uuid4())
        output = json.dumps({"event": "result", "status": "SUCCESS", "conversation_id": session_id, "response": "ok"})
        with (
            mock.patch.object(backends, "run_agy_async", new=mock.AsyncMock(return_value=(0, output, ""))),
            mock.patch.object(backends, "append_blackbox"),
            mock.patch.object(runners, "_schedule_agy_brain_sweep") as schedule,
            mock.patch.object(runners, "register_jarvis_agy_session", side_effect=partial(
                janitor.register_jarvis_agy_session, data_dir=self.data_dir,
            )),
            mock.patch.object(runners, "retire_jarvis_agy_session", side_effect=partial(
                janitor.retire_jarvis_agy_session, data_dir=self.data_dir,
            )),
        ):
            result = await runner._ask_one_off("agy.exe", route, ("fixture", (), str(self.top), ""), {}, None, "hi", [], 0)
            self.assertEqual(result, "ok")
            self.assertIsNone(self.read_registry()[session_id]["retired_at"])
            await runner.destroy("fixture reset")

        self.assertIsInstance(self.read_registry()[session_id]["retired_at"], float)
        schedule.assert_not_called()


class StorageJanitorTests(JanitorSandbox, unittest.TestCase):
    def attachment(self, name, *, size=1, days_ago=0):
        self.attach_dir.mkdir(parents=True, exist_ok=True)
        path = self.attach_dir / name
        path.write_bytes(b"a" * size)
        timestamp = self.now - days_ago * _DAY
        os.utime(path, (timestamp, timestamp))
        return path

    def test_attachment_age_count_and_size_limits(self):
        expired = self.attachment("expired.png", days_ago=8)
        oldest = self.attachment("oldest.png", days_ago=5, size=4)
        large = self.attachment("large.png", days_ago=3, size=15)
        recent = self.attachment("recent.png", days_ago=1, size=10)
        outside = self.top / "other_files"
        outside.mkdir()
        marker = outside / "keep.txt"
        marker.write_bytes(b"safe")
        self.link_directory(self.attach_dir / "redirect", outside)

        counts = prune_attachment_cache(self.attach_dir, max_files=2)
        self.assertEqual(counts["deleted_count"], 2)
        self.assertEqual(counts["remaining_files"], 2)
        self.assertEqual(counts["skipped_unsafe"], 1)
        self.assertFalse(expired.exists())
        self.assertFalse(oldest.exists())
        self.assertTrue(large.is_file())
        size = prune_attachment_cache(self.attach_dir, max_total_mb=10 / _MIB)
        self.assertEqual(size["freed_bytes"], 15)
        self.assertFalse(large.exists())
        self.assertTrue(recent.is_file())
        self.assertEqual(marker.read_bytes(), b"safe")

    def test_turn_pruning_preserves_minimum_per_channel_and_active_slots(self):
        ledger = ContextLedger(self.ledger_path)
        self.addCleanup(ledger.close)
        active_id, old_id, other_provider_id = (str(uuid4()) for _ in range(3))
        self.append_turn(ledger, days_ago=35, session_ref=old_id, text="expirationfixture")
        self.append_turn(ledger, days_ago=32, session_ref=active_id)
        self.append_turn(ledger, days_ago=2)
        self.append_turn(ledger, channel="mobile", days_ago=50)
        self.append_turn(ledger, channel="mobile", days_ago=40, engine="codex", session_ref=other_provider_id)
        last_seq = self.append_turn(ledger, days_ago=90)
        ledger.save_session("desktop", "gemini", conversation_id=active_id, last_seq_seen=last_seq,
                            est_context_tokens=100)

        self.assertEqual(ledger.list_historical_agy_conv_ids(), ({active_id}, {active_id, old_id}))
        self.assertEqual(ledger.preview_prune_old_turns(min_keep_per_channel=2), (2, ["desktop"]))
        self.assertEqual(ledger.prune_old_turns(min_keep_per_channel=2), (2, ["desktop"]))
        remaining = ledger.get_turns_since(0)
        self.assertEqual([row["channel"] for row in remaining].count("desktop"), 2)
        self.assertEqual([row["channel"] for row in remaining].count("mobile"), 2)
        self.assertEqual(ledger.latest_seq(), last_seq)
        self.assertEqual(ledger.search_turns("expirationfixture"), [])
        self.assertEqual(ledger.list_historical_agy_conv_ids(), ({active_id}, {active_id}))

    def test_missing_ledger_stays_absent(self):
        from scripts import memory_guard

        expired = self.attachment("expired.png", days_ago=8)
        with (
            mock.patch.object(memory_guard, "trim_blackbox", return_value={}),
            mock.patch("scripts.memory_index.sync_index"),
            mock.patch("core.skill_governance.archive_stale_skills", return_value=[]),
            mock.patch("core.skill_governance.audit_skills", return_value={}),
        ):
            report = memory_guard.run_memory_guard(brain_dir=self.temp_brain_dir)["janitor"]
        self.assertEqual(report["attachments"]["deleted_count"], 1)
        self.assertFalse(expired.exists())
        self.assertEqual(report["ledger"]["deleted_count"], 0)
        self.assertFalse(self.ledger_path.exists())

    def test_cli_dry_run_reports_all_three_stores_without_writing(self):
        from scripts.memory_guard import run_storage_janitor

        retired = self.folder(hours_ago=50)
        active = self.folder(hours_ago=50)
        expired = self.attachment("expired.png", days_ago=8)
        ledger = ContextLedger(self.ledger_path)
        try:
            self.append_turn(ledger, days_ago=40, session_ref=retired.name)
            last_seq = self.append_turn(ledger, days_ago=1, session_ref=active.name)
            ledger.save_session("desktop", "gemini", conversation_id=active.name, last_seq_seen=last_seq,
                                est_context_tokens=200)
            for _ in range(59):
                self.append_turn(ledger, days_ago=1)
        finally:
            ledger.close()
        before = self.ledger_path.read_bytes()
        sidecars = set(self.ledger_path.parent.iterdir())
        launcher = [sys.executable]  # Also works without a system Python launcher.
        result = jarvis_proc.run(
            [*launcher, str(ROOT_DIR / "jarvis_ctl.py"), "janitor", "--dry-run"],
            cwd=self.top, env=dict(os.environ, JARVIS_AUTO_BOOTSTRAP="1"),
            capture_output=True, encoding="utf-8", check=True, timeout=30,
        )

        self.assertEqual(result.stderr, "")
        summary = json.loads(result.stdout)
        self.assertEqual(set(summary), {"agy_brain", "attachments", "ledger"})
        self.assertTrue(all(part["dry_run"] for part in summary.values()))
        self.assertTrue(all(part["deleted_count"] == 1 for part in summary.values()), summary)
        self.assertEqual(summary["agy_brain"]["skipped_active"], 1)
        self.assertEqual(set(self.ledger_path.parent.iterdir()), sidecars)
        self.assertEqual(self.ledger_path.read_bytes(), before)
        self.assertFalse(self.registry_path.parent.exists())
        self.assertTrue(expired.is_file())
        self.assertTrue(retired.is_dir())

        actual = run_storage_janitor(data_dir=self.data_dir, brain_dir=self.temp_brain_dir)
        self.assertTrue(all(part["deleted_count"] == 1 for part in actual.values()), actual)
        self.assertFalse(expired.exists())
        self.assertFalse(retired.exists())
        self.assertTrue(active.is_dir())


if __name__ == "__main__":
    unittest.main()
