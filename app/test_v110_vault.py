"""Storage boundaries, fail-closed decryption, lifecycle and local projections."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core import cloud_zoning as zoning
from core.identity import derive_instance_id
from core.personal_vault import VaultStore
from core.state_sync import apply_primary_state_bundle, collect_primary_state_bundle
from core.vault_control import control, standby_context, turns


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = VaultStore(self.base / "vaults", encrypted=True)
        self.first, self.second = [self.store.for_identity(derive_instance_id(bytes([i]) * 32)).create()
                                   for i in (1, 2)]
        self.first.policy("enable")

    def test_independent_keys_record_binding_and_missing_key(self):
        a, b = self.first, self.second
        b.policy("enable")
        self.assertNotEqual(a.key.read_bytes(), b.key.read_bytes())
        secret = {"test": "only in the first vault"}
        a.put("mirror.json", secret)
        self.assertEqual(a.get("mirror.json"), secret)
        raw = a.record("mirror.json").read_bytes()
        self.assertNotIn(b"only in", raw)
        for target, name in [(b, "mirror.json"), (a, "turns.json")]:
            target.record(name).write_bytes(raw)
            with self.assertRaises(ValueError):
                target.get(name)
        a.key.unlink()
        with self.assertRaises(FileNotFoundError):
            a.get("mirror.json")
        self.assertFalse(a.key.exists())

    def test_path_spelling_hardlink_and_symlink(self):
        a, b = self.first, self.second
        for principal in [a.principal.lower(), "x/../x", "%252e%252e", a.principal + ".", "JV~1"]:
            with self.assertRaises(ValueError):
                self.store.for_identity(principal)
        for rel in ("../policy.json", "MIRROR.JSON", "mirror.json ", "mirror.json:ads",
                    "tasks%2foffline_turns.json", "MIRROR~1.JSO", r"tasks\offline_turns.json",
                    "tasks/../../mirror.json", "/turns.json", "tasks//offline_turns.json"):
            with self.assertRaises(ValueError):
                a.get(rel)
        a.put("mirror.json", {"private": True})
        alias = b.root / "mirror.json"
        os.link(a.root / "mirror.json", alias)
        with self.assertRaises(ValueError):
            b.record("mirror.json")
        alias.unlink()
        try:
            alias.symlink_to(a.root / "mirror.json")
        except OSError:
            import stat
            real = Path.lstat
            def fake(p):
                if p == alias:
                    return os.stat_result((stat.S_IFLNK, *([0] * 9)))
                return real(p)
            self.enterContext(patch.object(Path, "lstat", fake))
        with self.assertRaises(ValueError):
            b.record("mirror.json")

    def test_frozen_export_inventory_destroy_confirmation(self):
        a, b = self.first, self.second
        b.put("tasks/offline_turns.json", [{"item": "private"}])
        b.policy("freeze")
        with self.assertRaises(PermissionError):
            b.get("tasks/offline_turns.json")
        status = control(a, {"action": "status"}, [{"instance_id": b.principal, "slot": "sample"}])
        self.assertEqual(set(status["vaults"][0]), {"slot", "bytes", "updated_at", "status"})
        self.assertNotIn("private", json.dumps(status))
        request = {"action": "destroy", "principal": b.principal, "confirm": "yes"}
        with self.assertRaises(ValueError):
            control(a, request, [])
        request["confirm"] = "DESTROY " + b.principal
        with self.assertRaises(ValueError):
            control(a, request, [{"instance_id": b.principal}])
        control(a, request, [])
        self.assertFalse(b.root.exists())
        self.assertFalse(b.key.exists())
        self.assertTrue(a.root.is_dir())

    def test_default_deny_disable_clear_and_expiry(self):
        a = self.first
        with self.assertRaises(PermissionError):
            self.second.put("mirror.json", {})
        apply_primary_state_bundle(a, {"rev_ms": 1, "files": {zoning.BRIEF: "approved"}})
        turns(a, append={"ts": 10, "text": "cloud only"})
        a.policy("disable")
        self.assertEqual(standby_context(a), "")
        self.assertFalse(turns(a))
        a.policy("enable")
        self.assertEqual(standby_context(a), "approved")
        self.store.expire(time.time() + 31 * 86400)
        self.assertFalse(a.info()["enabled"])
        self.assertFalse(a.record("mirror.json").exists())
        self.assertFalse(a.record("turns.json").exists())
        a.policy("enable")
        turns(a, append={"ts": 15})
        a.policy("clear")
        self.assertFalse(a.info()["enabled"])
        self.assertFalse(a.record("turns.json").exists())

    def test_minimal_projection_and_header_scope(self):
        base = self.base / "desktop"
        capsule = base / "memory/vault"
        capsule.mkdir(parents=True)
        (base / "dashboard").mkdir()
        for name, text in {
            "private": "# private\ncloud: full", "index": "cloud: full\nprivate",
            "bad": "---\ncloud: none\ncloud: full\n---\nprivate",
            "summary": "cloud: brief\ncloud-summary: concise\n\nprivate",
            "visible": "---\ncloud: full\n---\nfull test",
        }.items():
            (capsule / (name + ".md")).write_text(text, encoding="utf-8")
        (base / zoning.TODAY).write_text("- [ ] private 2027-01-02\n- [ ] test 2027-03-04 [cloud]", encoding="utf-8")
        dates = {"items": [dict(title="date", month=2, day=4, year=1990, relation="private", note="private")]}
        (base / zoning.DATES).write_text(json.dumps(dates), encoding="utf-8")
        digest, payload = collect_primary_state_bundle(base)
        self.assertNotIn("private", json.dumps(payload))
        self.assertNotIn("1990", json.dumps(payload))
        self.assertEqual(payload["vault_present"], ["memory/vault/visible.md"])
        self.assertIn("concise", payload["files"][zoning.BRIEF])
        self.assertLessEqual(len(payload["files"][zoning.BRIEF].splitlines()), 40)
        apply_primary_state_bundle(self.first, payload)
        self.assertNotIn("full test", standby_context(self.first))
        self.assertIn("full test", standby_context(self.first, allow_memory=True))
        self.assertEqual(digest, self.first.get("mirror.json")["digest"])
        for name, content in [(zoning.DATES, json.dumps(dates)), ("memory/vault/z.md", "unsigned"),
                              (zoning.BRIEF, "line\n" * 41), (zoning.TODAY, "private"), ("memory/profile.md", "")]:
            with self.assertRaises(ValueError):
                zoning.validate({name: content})

    def test_signed_export_is_readable_only_by_the_owner(self):
        from core.identity import ensure_agent_identity
        from scripts.vault_admin import export_frozen, receive
        desktop = self.base / "desktop"
        owner = ensure_agent_identity(desktop)
        vault = self.store.for_identity(owner["instance_id"]).create()
        vault.put("tasks/offline_turns.json", [{"text": "only for owner"}])
        vault.policy("freeze")
        output, received = self.base / "export.packet", self.base / "received.json"
        export_frozen(vault, owner["pubkey_hex"], output)
        self.assertNotIn(b"only for owner", output.read_bytes())
        with self.assertRaises(ValueError):
            receive(output, received, data_dir=self.base / "other")
        receive(output, received, data_dir=desktop)
        self.assertIn("only for owner", received.read_text(encoding="utf-8"))

    def test_due_items_and_dates_no_replay_after_republish(self):
        from datetime import datetime
        from scripts.cloud_vault_runtime import tick_vault_reminders
        now = datetime(2026, 12, 25, 9)
        root = self.base / "local"
        (root / "memory").mkdir(parents=True)
        reminder = dict(id="one", text="private reminder", fire_at="2026-12-25T08:00", repeat="")
        (root / zoning.REMINDERS).write_text(json.dumps([reminder]), encoding="utf-8")
        dates = {"items": [dict(title="test holiday", month=12, day=25)]}
        (root / zoning.DATES).write_text(json.dumps(dates), encoding="utf-8")
        _, data = collect_primary_state_bundle(root)
        apply_primary_state_bundle(self.first, data)
        self.assertEqual(len(tick_vault_reminders(self.first, now=now, notify=False)), 2)
        self.assertNotIn(b"private reminder", self.first.record("mirror.json").read_bytes())
        apply_primary_state_bundle(self.first, dict(data, rev_ms=data["rev_ms"] + 1))
        self.assertFalse(tick_vault_reminders(self.first, now=now, notify=False))

    def test_runtime_rejects_code_tree_and_overlapping_roots(self):
        from core.paths import ROOT_DIR
        from scripts.cloud_vault_runtime import configure_private_roots
        with self.assertRaises(ValueError):
            VaultStore(ROOT_DIR / "somewhere")
        with self.assertRaises(ValueError):
            configure_private_roots({"JARVIS_DATA_DIR": str(self.base),
                                     "JARVIS_CLOUD_DATA_DIR": str(self.base / "nested")})

    def test_primary_callback_rejects_other_accounts_and_broadcast(self):
        from scripts.cloud_vault_runtime import accepts_primary_message, primary_owner
        env = dict(WECOM_AGENT_ID="101", WECOM_CORP_ID="corp", WECOM_ALLOW_USER="primary")
        info = dict(FromUserName="primary", AgentID="101", ToUserName="corp")
        self.assertTrue(accepts_primary_message(info, env))
        for key in info:
            self.assertFalse(accepts_primary_message({**info, key: "other"}, env))
        self.assertFalse(accepts_primary_message(info, dict(env, WECOM_TO_USER="other")))
        with self.assertRaises(ValueError):
            primary_owner({"WECOM_TO_USER": "@all"})

    def test_offline_encryption_resumes_after_interruption(self):
        from core import personal_vault
        vault = self.store.for_identity(derive_instance_id(bytes([3]) * 32)).create(encrypted=False)
        name = "tasks/staging/" + "a" * 32
        vault.put(name + ".json", {"text": "private note"})
        vault.put(name + ".bin", b"private blob")
        with self.assertRaises(ValueError):
            vault.encrypt_frozen()
        vault.policy("freeze")
        original = personal_vault._write
        def fail_once(path, data):
            if path.suffix == ".json":
                raise OSError("offline")
            original(path, data)
        with patch.object(personal_vault, "_write", side_effect=fail_once), self.assertRaises(OSError):
            vault.encrypt_frozen()
        with self.assertRaises(ValueError):
            vault.policy("thaw")
        vault.encrypt_frozen()
        vault.encrypt_frozen()
        self.assertTrue(vault.info()["encrypted"])
        vault.policy("thaw")
        self.assertEqual(vault.get(name + ".json"), {"text": "private note"})
        self.assertEqual(vault.get(name + ".bin"), b"private blob")
        for suffix in (".bin", ".json"):
            self.assertNotIn(b"private", vault.record(name + suffix).read_bytes())
