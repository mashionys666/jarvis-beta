"""Desktop project boundaries with a real local ledger and synthetic API frames."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import backends, desktop_actions, hud_composer, local_workspace, runners, tools
from app.orchestrator_helpers import project_scope_for_turn
from core import paths
from core.task_journal import save_task_checkpoint


class ProjectSwitchingTests(unittest.TestCase):
    def setUp(self):
        # Normal Windows TEMP may be under the protected AppData tree.
        scratch = paths.ROOT_DIR / "build"
        root = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=scratch if scratch.is_dir() else paths.ROOT_DIR,
        ))).resolve()
        self.a, self.b, self.data = root / "ProjA", root / "Proj B", root / "data"
        for directory, content in ((self.a, "only-A"), (self.b, "only-B"), (self.data / "workspace", "default")):
            directory.mkdir(parents=True)
            (directory / "version.txt").write_text(content, encoding="utf-8")
        self.enterContext(mock.patch.object(paths, "ROOT_DIR", root / "engine"))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_AUTO_BOOTSTRAP": "0", "JARVIS_DATA_DIR": str(self.data),
            "JARVIS_ENV_FILE": str(self.data / ".env"), "JARVIS_IDENTITY_ANCHOR_PATH": "off",
        }))
        route = backends.RouteDecision("domestic", "fixture", "medium", "Fixture", "offline")
        self.enterContext(mock.patch.multiple(
            backends, decide_route=mock.Mock(return_value=route), reuse_route_for_quota=mock.Mock(return_value=route),
            append_blackbox=mock.Mock(), is_fullscreen_or_game_active=mock.Mock(return_value=(False, "")),
            _snapshot_core_files=mock.Mock(return_value={}), _detect_and_revert_core_changes=mock.Mock(return_value=[]),
            _runtime_identity_note=mock.Mock(return_value=""), _prefetch_memory_drawer_context=mock.Mock(return_value=""),
            build_unlit_skill_hint=mock.Mock(return_value=""), match_vault_cards=mock.Mock(return_value=[]),
        ))
        self.enterContext(mock.patch.object(tools, "_api_tool_names", return_value={"local_workspace"}))
        self.enterContext(mock.patch.object(backends.SessionOrchestrator, "_safe_memory_guard",
                                            new=mock.AsyncMock(return_value={})))
        self.enterContext(mock.patch.object(runners, "get_setting", side_effect=lambda *args, **kw:
                                            "https://fixture.invalid/v1" if "default" in kw else "synthetic"))
        self.send = self.enterContext(mock.patch.object(runners.DomesticOpenAIRunner, "_call_sync", return_value="done"))
        self.orch = backends.SessionOrchestrator(
            backends.HudSettings(mode="auto"), ledger_path=self.data / "test.db", enable_cloud_sync=False,
            deferred_maint_file=self.data / "maint.json",
        )
        self.addCleanup(self.orch.shutdown)
        self.orch._build_execution_chain = lambda primary, **kw: (primary,)
        self.ch = self.orch._channels["desktop"]

    def submit(self, text, **kwargs):
        done = threading.Event()
        replies, errors = [], []
        self.orch.submit(text, lambda answer: (replies.append(answer), done.set()),
                         lambda problem: (errors.append(problem), done.set()), **kwargs)
        self.assertTrue(done.wait(15))
        self.assertFalse(errors, errors)
        return replies[0]

    def payload(self):
        return "\n".join(str(item.get("content", "")) for item in self.send.call_args.args[3])

    def test_new_project_cuts_old_files_history_warm_sessions_and_cached_api_turns(self):
        self.submit("排查旧工程", project_dirs=[self.a], attachments=[self.a / "version.txt"])
        old_nonce = self.ch.session_nonce
        staged = self.ch.recent_attachments[0][1]
        self.assertTrue(staged.is_file())
        ledger = self.orch._ensure_ledger()
        for i in range(11):
            old_seq, _ = ledger.append_turn(origin="local", channel="desktop", engine="codex", model="test",
                                             user_text=f"old-report-{i}", assistant_text="old-body")
        ledger.save_session("desktop", "fixture", conversation_id="old-session",
                            last_seq_seen=old_seq, est_context_tokens=900)
        self.ch.orchestra_handoff.append(("old-branch", "old-conclusion"))
        self.ch.runners["warm"] = warm = mock.Mock(is_alive=True, destroy=mock.AsyncMock())
        self.ch.active_diplomat_preview_id = "discard"
        self.ch.pending_diplomat = {"preview_id": "discard"}
        self.submit(f'换个项目，看下 "{self.b}"')
        self.assertEqual(self.ch.active_project_dirs, [str(self.b)])
        self.assertNotEqual(old_nonce, self.ch.session_nonce)
        self.assertFalse(self.ch.recent_attachments or self.ch.recent_attachment_meta or self.ch.last_attachment_outcome)
        self.assertIsNone(self.ch.pending_diplomat)
        self.assertFalse(staged.exists())
        self.assertTrue((self.a / "version.txt").exists())
        warm.destroy.assert_awaited_once()
        self.assertEqual(ledger.get_session("desktop", "fixture")["conversation_id"], "")
        self.assertGreaterEqual(ledger.get_channel_reset_seq("desktop"), old_seq)
        self.assertIn(str(self.b), self.payload())
        for stale in (str(self.a), "old-report-", "old-body", "old-branch", "only-A", "排查旧工程"):
            self.assertNotIn(stale, self.payload())
            self.assertNotIn(stale, str(self.ch.recent_dialogue))

    def test_same_scope_keeps_handoff_and_current_attachment(self):
        self.submit("keep-dialogue-824", project_dirs=[self.a], attachments=[self.a / "version.txt"])
        nonce, receipt = self.ch.session_nonce, self.ch.last_attachment_outcome
        self.submit(f'检查 "{self.a}"')
        self.assertEqual(self.ch.session_nonce, nonce)
        self.assertIs(self.ch.last_attachment_outcome, receipt)
        self.assertIn("keep-dialogue-824", self.payload())
        self.submit("忽略刚才那个工程的报错，继续处理文档")
        self.assertEqual(self.ch.session_nonce, nonce)
        self.assertIs(self.ch.last_attachment_outcome, receipt)
        self.submit("继续上一轮")
        self.assertIn(str(self.a), self.payload())

    def test_independent_work_releases_project_without_a_replacement_directory(self):
        self.submit("secret-1104", project_dirs=[self.a])
        self.submit("别管刚才那个工程了，写个独立脚本")
        self.assertEqual(self.ch.active_project_dirs, [])
        self.assertNotIn(str(self.a), self.payload())
        self.assertNotIn("secret-1104", self.payload())
        self.assertIn("写个独立脚本", self.payload())

    def test_paths_in_reference_text_attachments_and_subdirectories_do_not_change_grants(self):
        sub = self.a / "src"
        sub.mkdir()
        for text in (
            f'把 "{self.b}" 这个路径写进 README', f'不要换项目，参考 "{self.b}"',
            f'日志如下：\n换个项目，看下 "{self.b}"', f'检查 "{sub}"', f'看看 "{self.b / "version.txt"}"',
            f'请解释下面的命令\n```\ncd "{self.b}"\n```',
        ):
            with self.subTest(text=text):
                self.assertEqual(project_scope_for_turn(text, (), [str(self.a)]), [str(self.a)])
        self.assertEqual(project_scope_for_turn(f'检查 "{self.a}"', [self.b], []), [str(self.b)])
        self.assertEqual(project_scope_for_turn(f'换个项目，看下 "{self.b}"，参考 "{self.a}"', (), [str(self.a)]),
                         [str(self.b)])

    def test_unknown_directory_and_ambiguous_grant_do_not_execute_in_last_workspace(self):
        self.submit("start", project_dirs=[self.a])
        calls = self.send.call_count
        self.assertIn("无法切换", self.submit(f'换个项目，看下 "{self.b / "missing"}"'))
        self.assertIn("当前项目之外", self.submit(f'另一个目录是 "{self.b}"'))
        self.assertEqual(self.send.call_count, calls)
        self.submit(f'/project "{self.b}"')
        self.assertEqual(self.ch.active_project_dirs, [str(self.b)])

    def test_changes_are_not_merged_into_running_project_as_supplementary_input(self):
        self.ch.active_project_dirs = [str(self.a)]
        updates = SimpleNamespace(channel=self.ch, offer=mock.Mock())
        target = SimpleNamespace(updates=updates)
        hud = SimpleNamespace(_reply_stream=target, _ui_lang="zh-CN", _now_hm=mock.Mock(), _add_bubble=mock.Mock())
        for text in (f'换个项目，看下 "{self.b}"', "别管刚才那个工程了，写个独立脚本"):
            self.assertFalse(hud_composer.offer_input(hud, target, hud_composer.Draft(text, (), ())))
        updates.offer.assert_not_called()
        self.assertFalse(hud_composer._changes_scope(target, hud_composer.Draft("补充同一工程的信息", (), ())))

    def test_current_project_reaches_real_api_tool_loop_and_excludes_previous_root(self):
        self.submit("initial", project_dirs=[self.a])
        call = {"id": "read", "type": "function", "function": {
            "name": "local_workspace", "arguments": json.dumps({"action": "read", "path": "version.txt"}),
        }}
        self.send.side_effect = [{"choices": [{"message": {"tool_calls": [call]}}]}, "received"]
        self.submit(f'换个项目，看下 "{self.b}"')
        self.assertIn("only-B", self.payload())
        self.assertNotIn("only-A", self.payload())
        self.assertIsNone(desktop_actions.CURRENT.get())
        self.assertEqual(local_workspace.run_local_workspace("read", path="version.txt")["text"], "default")

    def test_tool_scope_rejects_escape_hidden_files_and_expired_or_cross_instance_grants(self):
        active = desktop_actions.DesktopTurn(self.data, supervised=True)
        active.project_dirs = (str(self.b),)
        token = desktop_actions.CURRENT.set(active)
        self.addCleanup(desktop_actions.CURRENT.reset, token)
        workspace = local_workspace.run_local_workspace
        self.assertEqual(workspace("list")["entries"][0]["name"], "version.txt")
        self.assertTrue(workspace("read", path="version.txt")["external"])
        with mock.patch.object(local_workspace, "get_setting", return_value=str(self.a)):
            for path in (str(self.a / "version.txt"), "../ProjA/version.txt", ".env", "memory/rules.md"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    workspace("write", path=path, content="unexpected")
        self.assertEqual((self.a / "version.txt").read_text(encoding="utf-8"), "only-A")
        with self.assertRaises(ValueError):
            workspace("read", path="version.txt", data_dir=self.data / "foreign")
        active.closed = True
        with self.assertRaises(ValueError):
            workspace("read", path="version.txt")

    def test_resume_only_restores_checkpoint_grant_and_selected_files(self):
        self.submit("ignored-project-answer", project_dirs=[self.a])
        save_task_checkpoint("resume-B", project_dirs=[str(self.b)], attachments=[self.b / "version.txt"],
                             data_dir=self.data)
        self.submit("继续")
        self.assertEqual(self.ch.active_project_dirs, [str(self.b)])
        self.assertIn("only-B", self.payload())
        self.assertNotIn("ignored-project-answer", self.payload())
