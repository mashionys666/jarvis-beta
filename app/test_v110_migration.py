"""Exercise the v1.1 offline migration only against synthetic temporary trees."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.identity import derive_instance_id
from scripts import migrate_cloud_vaults as migration


def _put(path: Path, value) -> Path:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if isinstance(value, bytes):
        path.write_bytes(value)
    else:
        path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _snapshot(base: Path) -> dict[str, bytes]:
    return {p.relative_to(base).as_posix(): p.read_bytes() for p in base.rglob("*") if p.is_file()}


class CloudMigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.code = self.base / "code"
        self.code.mkdir()
        self.state, self.backup = self.base / "new", self.base / "quarantine"
        self.relay = self.code / "cloud_peer" / "memory"
        self.args = ["--code-root", str(self.code), "--state-root", str(self.state),
                     "--backup-dir", str(self.backup)]
        self.primary = derive_instance_id(bytes(range(32)))
        self.key = bytes(reversed(range(32)))
        self.member = derive_instance_id(self.key)

    def cli(self, *options, error=False) -> dict:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = migration.main([*self.args, *options])
        self.assertEqual(status, 2 if error else 0, stdout.getvalue() + stderr.getvalue())
        output = stdout.getvalue() + stderr.getvalue()
        for secret in ("PRIVATE_TEST_VALUE", "confidential.md", self.primary, self.member, self.key.hex()):
            self.assertNotIn(secret, output)
        return json.loads(output)

    def task(self, slot, owner, digit) -> Path:
        task_id = digit * 32
        path = self.relay / "tenants" / slot / "staging" / (task_id + ".json")
        return _put(path, {"seen_until": 1, "task": {"instance_id": owner, "task_id": task_id}})

    def seed(self):
        self.relay.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(self.relay / "cloud_peer.sqlite3")) as db:
            db.execute("CREATE TABLE primary_binding (singleton INTEGER PRIMARY KEY, id TEXT)")
            db.execute("INSERT INTO primary_binding VALUES (1, ?)", (self.primary,))
            db.commit()
        _put(self.relay / "cloud_tenants.json",
             [{"slot": "member1", "instance_id": self.member, "pubkey_hex": self.key.hex()}])
        _put(self.relay / "relay_box_key.json", b"PRIVATE_TEST_VALUE")
        _put(self.relay / "peer_relay/memory/.agent_identity.json", b"PRIVATE_TEST_VALUE")
        _put(self.relay / "tenants/_devices" / ("dev_" + "7" * 24) / "offline_quota.json", {"count": 1})
        _put(self.relay / "tenants/member1/offline_quota.json", {"count": 2})
        _put(self.relay / "tenants/member1/offline_turns.json", b"PRIVATE_TEST_VALUE")
        _put(self.relay / "unknown.dat", b"PRIVATE_TEST_VALUE")
        self.task("_primary", self.primary, "a")
        self.task("member1", self.member, "b").with_suffix(".bin").write_bytes(b"\x00\xffmedia")
        self.private = [
            "memory/profile.md", "memory/rules.md", "memory/vault/confidential.md",
            "instance/memory/vault/INDEX.md", "instance/dashboard/TODAY.md",
            "memory/reminders.json", "memory/special_dates.json", "memory/.cloud_context_cache.json",
            "memory/.cloud_ecs_turns.json", "memory/.state_sync_server.json",
            "dashboard/TODAY.md", "inbox.md", "logs/2026-01.md", "logs/blackbox/2026-01-01.md",
            "scripts/.mail_state.json", "dashboard/jarvis_cockpit.html", "app/voice_aliases_private.py",
        ]
        for name in self.private:
            _put(self.code / name, b"PRIVATE_TEST_VALUE")
        self.keep = ["AGENTS.md", "dashboard/HEARTBEAT.md", "scripts/cloud_node.py",
                     "templates/memory/profile.md", "memory/.gitkeep", ".git/HEAD"]
        for name in self.keep:
            _put(self.code / name, b"unrelated")

    def test_preview_private_files_are_quarantine_only(self):
        self.seed()
        before = _snapshot(self.code)
        preview = self.cli("--dry-run")
        self.assertEqual(preview["quarantine_only"], len(self.private) + 2)
        self.assertEqual((preview["relay_files"], preview["task_files"]), (6, 3))
        self.assertFalse(self.state.exists() or self.backup.exists())
        self.assertEqual(_snapshot(self.code), before)

    def test_preview_migrate_repeat_and_rollback(self):
        self.seed()
        before = _snapshot(self.code)
        preview = self.cli()
        self.assertEqual(preview, self.cli("--dry-run"))
        self.assertTrue(preview["dry_run"])
        self.assertFalse(self.state.exists() or self.backup.exists())
        self.assertEqual(_snapshot(self.code), before)
        self.assertEqual(preview["quarantine_only"], len(self.private) + 2)
        self.assertEqual(preview["relay_files"], 6)
        self.assertEqual(preview["task_files"], 3)
        result = self.cli("--apply")
        self.assertEqual(result["phase"], "applied")
        self.assertEqual(set(_snapshot(self.code)), set(self.keep))
        live = _snapshot(self.state)
        for name, content in before.items():
            if name in self.keep:
                continue
            if name.startswith("cloud_peer/"):
                key = "relay/" + name.removeprefix("cloud_peer/")
                if "/staging/" in key:
                    owner = self.primary if "/_primary/" in key else self.member
                    target = f"vaults/{owner}/tasks/staging/{Path(name).name}"
                    self.assertEqual(live[target], content)
                elif name.endswith(("offline_turns.json", "unknown.dat")):
                    self.assertNotIn(key, live)
                else:
                    self.assertEqual(live[key], content)
            elif name.startswith("instance/"):
                key = name
            else:
                key = "code/" + name
            self.assertEqual((self.backup / "files" / key).read_bytes(), content)
        self.assertTrue((self.state / "runtime").is_dir())
        self.assertFalse(any("PRIVATE_TEST_VALUE" in str(value) for key, value in live.items()
                             if key.startswith("vaults/")))
        if os.name == "posix":
            for dest in (self.backup, self.state):
                for path in (dest, *dest.rglob("*")):
                    self.assertEqual(path.stat().st_mode & 0o077, 0)
        migrated = _snapshot(self.base)
        self.assertEqual(self.cli("--apply"), result)
        self.assertTrue(self.cli("--rollback", "--dry-run")["dry_run"])
        self.assertEqual(_snapshot(self.base), migrated)
        self.assertEqual(self.cli("--rollback")["phase"], "restored")
        self.assertEqual(_snapshot(self.code), before)
        self.assertEqual(set(_snapshot(self.state)), {".migration.lock"})
        self.assertEqual(self.cli("--rollback")["phase"], "restored")
        self.assertTrue((self.backup / "manifest.json").exists())

    def test_custom_paths_and_no_ambient_discovery(self):
        host, relay = self.base / "host", self.base / "relay"
        self.relay = relay / "memory"
        _put(self.relay / "relay_box_key.json", b"PRIVATE_TEST_VALUE")
        _put(self.code / "cloud_peer/memory/relay_box_key.json", b"retired")
        _put(host / "dashboard/TODAY.md", b"PRIVATE_TEST_VALUE")
        self.args.extend(["--legacy-data-dir", str(host), "--legacy-relay-dir", str(relay)])
        unused = self.base / "not-selected"
        _put(unused / "memory/keep.md", b"keep")
        with patch.dict(os.environ, {"JARVIS_DATA_DIR": str(unused), "JARVIS_CLOUD_DATA_DIR": str(unused)}):
            self.cli("--apply")
            self.assertEqual(_snapshot(unused), {"memory/keep.md": b"keep"})
            self.assertFalse(_snapshot(host))
            self.assertFalse(_snapshot(relay))
            self.assertFalse(_snapshot(self.code))
            self.assertEqual((self.state / "relay/memory/relay_box_key.json").read_bytes(), b"PRIVATE_TEST_VALUE")
            self.cli("--rollback")
            self.assertTrue((host / "dashboard/TODAY.md").exists())
            self.assertTrue((self.relay / "relay_box_key.json").exists())

    def test_instance_and_colocated_legacy_relay(self):
        self.relay = self.code / "instance" / "memory"
        _put(self.relay / "cloud_tenants.json", [])
        _put(self.relay / "vault/INDEX.md", b"PRIVATE_TEST_VALUE")
        self.cli("--apply", error=True)
        self.args.extend(["--legacy-relay-dir", str(self.code / "instance")])
        self.cli("--apply")
        self.assertTrue((self.state / "relay/memory/cloud_tenants.json").exists())
        self.assertFalse((self.state / "relay/memory/vault/INDEX.md").exists())
        self.cli("--rollback")
        self.assertTrue((self.relay / "cloud_tenants.json").exists())

    def test_dry_run_reads_wal_without_touching_source(self):
        self.relay.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(self.relay / "cloud_peer.sqlite3")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE primary_binding (id TEXT)")
            db.execute("INSERT INTO primary_binding VALUES (?)", (self.primary,))
            db.commit()
            self.task("_primary", self.primary, "a")
            before = _snapshot(self.code)
            self.assertTrue(any(key.endswith("-wal") for key in before))
            self.assertEqual(self.cli()["task_files"], 1)
            self.assertEqual(_snapshot(self.code), before)

    def test_existing_target_and_backup_conflicts_leave_source_intact(self):
        _put(self.code / "memory/profile.md", b"PRIVATE_TEST_VALUE")
        before = _snapshot(self.code)
        _put(self.backup / "unrelated", b"keep")
        self.cli("--apply", error=True)
        self.assertEqual(_snapshot(self.backup), {"unrelated": b"keep"})
        self.backup = self.base / "different-backup"
        self.args[-1] = str(self.backup)
        self.state.mkdir(mode=0o700)
        (self.state / "relay").mkdir(mode=0o700)
        _put(self.state / "relay/memory/cloud_tenants.json", b"keep")
        self.cli("--apply", error=True)
        self.assertFalse(self.backup.exists())
        self.assertEqual(_snapshot(self.code), before)

    def test_no_overwrite_on_changed_source_live_or_backup(self):
        _put(self.code / "memory/profile.md", b"before")
        _put(self.relay / "relay_box_key.json", b"original")
        self.cli("--apply")
        source = self.code / "memory/profile.md"
        target = self.state / "relay/memory/relay_box_key.json"
        saved = self.backup / "files/code/memory/profile.md"
        _put(source, b"changed")
        self.cli("--rollback", error=True)
        self.assertEqual(source.read_bytes(), b"changed")
        source.unlink()
        target.write_bytes(b"rotated")
        self.cli("--rollback", error=True)
        self.cli("--apply")
        self.assertEqual(target.read_bytes(), b"rotated")
        target.write_bytes(b"original")
        saved.write_bytes(b"corrupt")
        self.cli("--rollback", error=True)
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), b"original")

    def test_completed_apply_does_not_resurrect_expired_tasks(self):
        _put(self.relay / "cloud_tenants.json",
             [{"slot": "user", "instance_id": self.member, "pubkey_hex": self.key.hex()}])
        self.task("user", self.member, "a")
        self.cli("--apply")
        task = self.state / "vaults" / self.member / "tasks/staging" / ("a" * 32 + ".json")
        task.unlink()
        self.cli("--apply")
        self.assertFalse(task.exists())
        self.cli("--rollback", error=True)

    def test_unbound_or_mismatched_task_aborts_before_copy(self):
        task = self.task("_primary", self.member, "a")
        self.cli("--apply", error=True)
        self.assertTrue(task.exists())
        _put(self.relay / "cloud_tenants.json", [
            {"slot": "member1", "instance_id": self.member, "pubkey_hex": self.key.hex()}
        ])
        task.unlink()
        self.task("member1", self.primary, "a")
        self.cli("--apply", error=True)
        self.assertFalse(self.state.exists() or self.backup.exists())

    def test_case_collision_and_tampered_tenant_identity(self):
        entry = {"slot": "abc", "instance_id": self.member, "pubkey_hex": self.key.hex()}
        path = _put(self.relay / "cloud_tenants.json", [entry, {**entry, "slot": "ABC"}])
        self.cli("--apply", error=True)
        _put(path, [{**entry, "instance_id": self.member.lower()}])
        self.cli("--apply", error=True)
        _put(path, [{**entry, "instance_id": self.primary}])
        self.cli("--apply", error=True)
        self.assertFalse(self.backup.exists())

    def test_interruption_after_backup_can_resume(self):
        _put(self.code / "memory/profile.md", b"PRIVATE_TEST_VALUE")
        _put(self.relay / "relay_box_key.json", b"key")
        before = _snapshot(self.code)
        with patch.object(migration, "_remove_verified", side_effect=OSError("injected")):
            self.cli("--apply", error=True)
        self.assertEqual(_snapshot(self.code), before)
        self.assertTrue((self.backup / "manifest.json").exists())
        self.assertEqual(self.cli("--apply")["phase"], "applied")
        self.cli("--rollback")
        self.assertEqual(_snapshot(self.code), before)

    def test_interruption_during_source_removal_can_rollback(self):
        _put(self.code / "memory/profile.md", b"PRIVATE_TEST_VALUE")
        _put(self.relay / "relay_box_key.json", b"key")
        before = _snapshot(self.code)
        remove = migration._remove_verified

        def stop_after_one(path, digest):
            remove(path, digest)
            raise OSError("simulated interruption")

        with patch.object(migration, "_remove_verified", side_effect=stop_after_one):
            self.cli("--apply", error=True)
        self.assertEqual(len(_snapshot(self.code)), len(before) - 1)
        self.cli("--rollback")
        self.assertEqual(_snapshot(self.code), before)

    def test_unsafe_paths_and_hardlinks(self):
        _put(self.code / "memory/keep", b"keep")
        for target in (self.code, self.code / "nested", self.backup, self.base / "VAULTS~1",
                       self.base / "other" / ".." / "state"):
            self.cli("--apply", "--state-root", str(target), error=True)
        os.link(self.code / "memory/keep", self.base / "external")
        self.cli("--apply", error=True)
        self.assertFalse(self.backup.exists() or self.state.exists())

    def test_verify_deployer_path_list_only_allows_saved_deletions(self):
        _put(self.code / "memory/profile.md", b"PRIVATE_TEST_VALUE")
        _put(self.code / "instance/dashboard/TODAY.md", b"PRIVATE_TEST_VALUE")
        _put(self.relay / "relay_box_key.json", b"key")
        self.cli("--apply")
        valid = b"memory/profile.md\0instance/dashboard/TODAY.md\0cloud_peer/memory/relay_box_key.json\0"
        listing = _put(self.base / "deleted.nul", valid)
        before = _snapshot(self.base)
        self.assertEqual(self.cli("--verify-deletions", str(listing)), {"verified_deletions": 3})
        self.assertEqual(_snapshot(self.base), before)
        for bad in (valid[:-1], valid + b"scripts/cloud_node.py\0", valid * 2, b"../memory/profile.md\0"):
            listing.write_bytes(bad)
            self.cli("--verify-deletions", str(listing), error=True)

    def test_symlink_rejected(self):
        outside = _put(self.base / "outside", b"untouched")
        (self.code / "memory").mkdir()
        link = self.code / "memory/link"
        try:
            link.symlink_to(outside)
        except OSError:
            # Windows sandboxes may deny creating links. Exercise the same lstat
            # guard with a reparse-point attribute on a synthetic plain file.
            _put(link, b"placeholder")
            original = Path.lstat

            def lstat(path):
                if path == link:
                    return type("ReparsePoint", (), {"st_mode": 0o100600, "st_file_attributes": 0x400})()
                return original(path)

            with patch.object(Path, "lstat", lstat):
                self.cli("--apply", error=True)
        else:
            self.cli("--apply", error=True)
        self.assertFalse(self.backup.exists() or self.state.exists())
        self.assertEqual(outside.read_bytes(), b"untouched")


if __name__ == "__main__":
    unittest.main()
