"""Offline transition tests for personalized portable profiles."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import skill_governance as skills, windows_install as install
from core.settings import _parse_env_file


def _put(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


class MigrationTransitionTests(unittest.TestCase):
    def test_transient_windows_handle_retries_without_overwriting_a_new_target(self):
        staged = self.base / "staged"
        _put(staged / "file", "fixture")
        busy = PermissionError("temporary handle")
        busy.winerror = 5
        with patch.object(Path, "rename", autospec=True, side_effect=[busy, busy]) as attempt, \
                patch.object(install.time, "sleep", side_effect=lambda _: _put(self.data / "mine", "keep")):
            with self.assertRaises(FileExistsError):
                install._publish(staged, self.data)
            attempt.assert_called_once()
        self.assertEqual(_files(self.data), {"mine": b"keep"})
        other = self.base / "other"
        rename = Path.rename
        def held_once(source, target):
            if retry.call_count == 1:
                raise busy
            return rename(source, target)
        with patch.object(Path, "rename", autospec=True, side_effect=held_once) as retry, \
                patch.object(install.time, "sleep"):
            install._publish(staged, other)
            self.assertEqual(retry.call_count, 2)
        self.assertEqual(_files(other), {"file": b"fixture"})

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.old, self.data = self.base / "portable", self.base / "JarvisOS"
        self.saved = self.data / "portable-overrides"
        self.enterContext(patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.base), "JARVIS_DATA_DIR": str(self.data),
            "JARVIS_ENV_FILE": str(self.data / ".env"), "JARVIS_BUTLER_RUNTIME_DIR": "",
            "JARVIS_INSTALLED": "1", "JARVIS_TEST_MODE": "1",
        }))
        _put(self.old / "jarvis_ctl.py", "raise AssertionError('never execute portable code')")
        self.skill = self.old / ".agents/skills/photo-tone/SKILL.md"
        self.markdown = "---\nname: photo-tone\ndescription: Render natural color\nscope: workshop\n---\nGentle contrast.\n"

    def test_personal_rules_visible_in_legacy_order_and_each_has_its_own_limit(self):
        from app import config
        _put(self.old / "AGENTS.local.md", "root preference\n" * 90)
        _put(self.old / "instance/AGENTS.local.md", "instance preference")
        _put(self.old / "workspace/picture.txt", "old workspace")
        _put(self.old / "instance/workspace/picture.txt", "active workspace")
        _put(self.old / "app/.eq_state.json", '{"counter": 5}')
        _put(self.old / "app/.brain_config.json", '{"model": "demo"}')
        _put(self.old / ".env", "A=old\nB=old\n")
        _put(self.old / "instance/.env", "A=active\n")
        before = _files(self.old)
        install.migrate_portable(self.old, self.data)
        with patch.object(config, "ROOT_DIR", self.base / "engine"):
            context = "\n".join(config._read_agents_with_local())
        self.assertIn("root preference", context)
        self.assertIn("instance preference", context)
        self.assertLess(context.index("root preference"), context.index("instance preference"))
        self.assertEqual(_parse_env_file(self.data / ".env"), {"A": "active", "B": "old"})
        self.assertEqual((self.data / "workspace/picture.txt").read_bytes(), b"active workspace")
        self.assertEqual((self.saved / "workspace/picture.txt").read_bytes(), b"old workspace")
        self.assertEqual((self.data / ".eq_state.json").read_bytes(), before["app/.eq_state.json"])
        self.assertEqual((self.data / "brain_config.json").read_bytes(), before["app/.brain_config.json"])
        self.assertEqual(before, _files(self.old))

    def test_root_rules_and_work_only_profile_is_discoverable(self):
        _put(self.old / "AGENTS.local.md", "personal")
        _put(self.old / "workspace/music.txt", "lyrics")
        self.assertEqual(install._portable_root(self.old, self.data), self.old)
        install.migrate_portable(self.old, self.data)
        self.assertEqual((self.data / "AGENTS.local.md").read_bytes(), b"personal")
        self.assertEqual((self.data / "workspace/music.txt").read_bytes(), b"lyrics")

    def test_skill_originals_retained_but_only_approved_markdown_becomes_active(self):
        _put(self.skill, self.markdown)
        _put(self.skill.with_name("helper.py"), "raise AssertionError('must not execute')")
        _put(self.old / ".agents/skills_archive/misc/version.SKILL.md", "previous")
        _put(self.old / ".agents/skills/legacy-x/SKILL.md", "no yaml")
        before = _files(self.old)
        install.migrate_portable(self.old, self.data)
        self.assertEqual(before, _files(self.old))
        self.assertFalse((self.data / ".agents").exists())
        for rel, content in before.items():
            if rel.startswith(".agents/"):
                self.assertEqual((self.saved / rel).read_bytes(), content)
        self.assertIn("legacy-x", (self.saved / "README.txt").read_text(encoding="utf-8"))
        self.assertFalse((self.data / "butler_runtime").exists())
        pending, = skills.list_skill_proposals(data_dir=self.data)
        self.assertEqual((pending["slug"], pending["scope"], pending["status"]), ("photo-tone", "runtime", "pending"))
        self.assertIn("Gentle contrast.", pending["content"])
        self.assertNotIn("scope: workshop", pending["content"])
        with self.assertRaises(skills.SkillProposalConflictError):
            skills.decide_skill_proposal(pending["id"], "approve", expected_sha256="different", data_dir=self.data)
        self.assertFalse(skills.list_active_skills("runtime", data_dir=self.data))
        skills.decide_skill_proposal(pending["id"], "approve", expected_sha256=pending["content_sha256"], data_dir=self.data)
        active, = skills.list_active_skills("runtime", data_dir=self.data)
        self.assertEqual(active["slug"], "photo-tone")
        self.assertFalse(active["path"].with_name("helper.py").exists())

    def test_live_skill_wins_over_incoming_skill(self):
        _put(self.skill, self.markdown)
        existing = self.data / "butler_runtime/.agents/skills/photo-tone/SKILL.md"
        _put(existing, "preexisting bytes")
        install.migrate_portable(self.old, self.data)
        self.assertEqual(existing.read_bytes(), b"preexisting bytes")
        self.assertEqual(skills.list_skill_proposals(data_dir=self.data), [])
        self.assertIn("photo-tone", (self.saved / "README.txt").read_text(encoding="utf-8"))

    def test_declared_workshop_and_instance_skill_conflict_does_not_replace_pending(self):
        _put(self.skill, self.markdown)
        _put(self.old / "instance/.agents/skills/photo-tone/SKILL.md", self.markdown.replace("Gentle", "Different"))
        install.migrate_portable(self.old, self.data)
        pending, = skills.list_skill_proposals(data_dir=self.data)
        self.assertIn("Gentle contrast.", pending["content"])
        retained = self.saved / "instance/.agents/skills/photo-tone/SKILL.md"
        self.assertIn("Different contrast.", retained.read_text(encoding="utf-8"))
        self.assertFalse((self.data / "butler_runtime").exists())

    def test_untrusted_runtime_and_linked_resources_abort_without_modifying_target(self):
        _put(self.data / ".jarvis-data-root", "JarvisOS v1")
        before = _files(self.data)
        _put(self.old / "instance/butler_runtime/.agents/skills/demo/SKILL.md", "never mount")
        with self.assertRaises(ValueError):
            install.migrate_portable(self.old, self.data)
        self.assertEqual(_files(self.data), before)
        (self.old / "instance").rename(self.old / "ignored")
        _put(self.skill, self.markdown)
        self.skill.with_name("linked").hardlink_to(_put(self.base / "external", "private"))
        with self.assertRaises(ValueError):
            install.migrate_portable(self.old, self.data)
        self.assertEqual(_files(self.data), before)

    def test_interruption_blocks_hidden_bootstrap_and_resumes_after_consent(self):
        from launchers import windows_entry
        _put(self.data / ".jarvis-data-root", "JarvisOS v1")
        _put(self.old / "instance/memory/profile.md", "known user")
        _put(self.old / "instance/.initialized", "present")
        _put(self.old / ".env", "A=example")
        original = Path.rename
        count = 0

        def crash(path, dest):
            nonlocal count
            if path.parent == self.data / install._PENDING:
                count += 1
                if count == 2:
                    raise KeyboardInterrupt
            return original(path, dest)

        with patch.object(Path, "rename", crash), self.assertRaises(KeyboardInterrupt):
            install.migrate_portable(self.old, self.data)
        self.assertTrue(install.migration_pending(self.data))
        with patch("core.paths.is_instance_initialized", return_value=True), patch("jarvis_ctl.main") as launch:
            self.assertEqual(windows_entry.main("--hidden"), 0)
            launch.assert_not_called()
        paused = _files(self.data)
        with patch("tkinter.messagebox.askyesno", return_value=False):
            self.assertFalse(install.maybe_migrate_portable())
        self.assertEqual(_files(self.data), paused)
        with patch("tkinter.messagebox.askyesno", return_value=True):
            self.assertTrue(install.maybe_migrate_portable())
        self.assertFalse(install.migration_pending(self.data))
        self.assertEqual((self.data / "memory/profile.md").read_bytes(), b"known user")
        self.assertEqual((self.data / ".env").read_bytes(), b"A=example")
        self.assertEqual((self.data / ".jarvis-data-root").read_bytes(), b"JarvisOS v1")

    def test_resume_never_overwrites_existing_files(self):
        _put(self.data / install._PENDING / ".env", "A=incoming")
        _put(self.data / ".env", "A=local")
        before = _files(self.data)
        with patch("tkinter.messagebox.askyesno", return_value=True), self.assertRaises(FileExistsError):
            install.maybe_migrate_portable()
        self.assertEqual(before, _files(self.data))

    def test_failed_rollback_keeps_a_recoverable_pending_profile(self):
        _put(self.data / ".jarvis-data-root", "JarvisOS v1")
        _put(self.old / "instance/memory/profile.md", "profile")
        _put(self.old / ".env", "A=portable")
        original = Path.rename
        moved = []

        def deny(path, dest):
            if path.parent == self.data / install._PENDING:
                if moved:
                    raise PermissionError("locked destination")
                moved.append(dest)
            if path in moved:
                raise PermissionError("locked rollback")
            return original(path, dest)

        with patch.object(Path, "rename", deny), self.assertRaises(PermissionError):
            install.migrate_portable(self.old, self.data)
        self.assertTrue(install.migration_pending(self.data))
        with patch("tkinter.messagebox.askyesno", return_value=True):
            self.assertTrue(install.maybe_migrate_portable())
        self.assertEqual((self.data / "memory/profile.md").read_bytes(), b"profile")
        self.assertEqual((self.data / ".env").read_bytes(), b"A=portable")
