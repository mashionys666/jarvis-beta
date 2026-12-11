"""Offline checks for workspace grants, local evolution and managed CLI storage."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core import paths, self_evolve, toolchain

with tempfile.TemporaryDirectory() as import_dir, mock.patch.dict(
    os.environ, {"JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": "", "JARVIS_DATA_DIR": import_dir},
):
    from app import backends, brain_config, runners
    from app.hud_attachments import stage_directory_drop
    from app.self_evolve_bridge import EvolutionBridge
    from scripts import cockpit_cli_bootstrap


def _write(root: Path, rel: str, value: str) -> Path:
    file = root / rel
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(value, encoding="utf-8", newline="\n")
    return file


def _console_with_channel():
    orchestrator = object.__new__(backends.SessionOrchestrator)
    orchestrator.policy = mock.Mock(spec=backends.ButlerPolicy)
    orchestrator._ring0_guard = None
    orchestrator._lineage_seal_path = None
    orchestrator._channels = {}
    orchestrator._emit_busy = mock.Mock()
    orchestrator._emit_status = mock.Mock()
    return orchestrator, orchestrator._get_channel("desktop")


def _mounted(args: list[str]) -> list[str]:
    return [args[i + 1] for i, arg in enumerate(args) if arg == "--add-dir"]


class WorkspaceMountTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # Windows' default temp directory is inside a protected browser/settings tree.
        sandbox = self.enterContext(tempfile.TemporaryDirectory(dir=paths.ROOT_DIR))
        self.root = Path(sandbox).resolve()
        self.project = self.root / "external engineering"
        self.project.mkdir()
        self.engine = self.root / "engine"
        self.engine.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.enterContext(mock.patch.object(paths, "ROOT_DIR", self.engine))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": "", "JARVIS_DATA_DIR": str(self.root / "data"),
        }))

    async def test_hud_project_grant_survives_continuation_and_reaches_both_clis(self):
        _write(self.project, "src/fixture.py", "VALUE = 1\n")
        manifest, original = stage_directory_drop(self.project, self.root / "attachments")
        self.assertEqual(original, self.project)
        self.assertIn("fixture.py", manifest.read_text(encoding="utf-8"))
        orchestrator, ch = _console_with_channel()
        orchestrator._mode = "auto"
        orchestrator._safe_memory_guard = mock.AsyncMock(return_value={})
        orchestrator._flush_pending_ledger_reset = mock.Mock()
        orchestrator._ensure_ledger = mock.Mock()
        orchestrator._ensure_ledger.return_value.build_seed_context.return_value = ("", 0)
        orchestrator._enable_cloud_sync = False
        orchestrator._schedule_cloud_context_sync = mock.Mock()
        orchestrator._sweep_pending = orchestrator._dream_pending = False
        orchestrator._has_session_event = None
        orchestrator._memory_tree_engine = orchestrator._memory_tree_ref_date = None
        orchestrator._build_execution_chain = lambda primary, **_: (primary,)
        reply, error = mock.Mock(), mock.Mock()
        route = backends.RouteDecision("codex", "fixture", "high", "Fixture", "Engineering")
        classify = mock.Mock(side_effect=[
            SimpleNamespace(action="route", slot="workload", effort=None),
            SimpleNamespace(action="continue_prev", slot="workload", effort=None),
            SimpleNamespace(action="route", slot="workload", effort=None),
        ])
        common = {
            "classify_turn_intent": classify,
            "decide_route": mock.Mock(return_value=route),
            "reuse_route_for_quota": mock.Mock(return_value=route),
            "match_vault_cards": mock.Mock(return_value=[]),
            "_prefetch_memory_drawer_context": mock.Mock(return_value=""),
            "_active_creator_prompt_block": mock.Mock(return_value=""),
            "build_unlit_skill_hint": mock.Mock(return_value=""),
            "_snapshot_core_files": mock.Mock(return_value={}),
            "_detect_and_revert_core_changes": mock.Mock(return_value=[]),
            "is_fullscreen_or_game_active": mock.Mock(return_value=(False, "")),
            "_runtime_identity_note": mock.Mock(return_value=""),
            "_find_codex_cmd": mock.Mock(return_value=["codex.exe"]),
            "_find_agy_exe": mock.Mock(return_value="agy.exe"),
            "build_cold_start_prompt": mock.Mock(side_effect=lambda text, **_: text),
            "resolve_working_proxy_env": mock.Mock(return_value={}),
            "build_sanitized_agent_env": mock.Mock(return_value={}),
            "append_blackbox": mock.Mock(),
        }
        codex = ch.get_runner("codex")
        agy = ch.get_runner("agy")
        with (
            mock.patch.object(runners, "ensure_butler_runtime_isolated", return_value=self.runtime),
            mock.patch.object(backends.session_ctl, "consume_pending_session_ctl", return_value=None),
            mock.patch.multiple(backends, **common),
            mock.patch.object(codex, "_run_exec", new_callable=mock.AsyncMock, return_value="done") as run_codex,
        ):
            await orchestrator._handle_submit("检查工程", reply, error, [manifest], project_dirs=[original])
            await orchestrator._handle_submit("继续上一轮", reply, error)
            self.assertEqual(ch.active_project_dirs, [str(self.project)])
            self.assertEqual(run_codex.await_count, 2)
            for call in run_codex.await_args_list:
                cmd, _, cwd, _, _ = call.args
                self.assertIn(str(self.project), _mounted(cmd))
                self.assertEqual(cwd, self.project)
                self.assertNotIn("project_doc_max_bytes=0", cmd)

            with (
                mock.patch.object(agy, "uses_warm_pool", return_value=True),
                mock.patch.object(agy._warm_pool, "ask", new_callable=mock.AsyncMock, return_value=("done", "id")),
            ):
                agy_route = backends.RouteDecision("agy", "fixture", "high", "Fixture", "Engineering")
                await orchestrator._execute_with_fallback(ch, "继续", agy_route, [], [], [], "")
                key = agy._warm_pool.ask.await_args.args[0]
                self.assertEqual(Path(key[2]), self.project)
                self.assertTrue(key[4].startswith("proj:"))

            await orchestrator._handle_submit("/new", reply, error)
            self.assertEqual(ch.active_project_dirs, [])
            await orchestrator._handle_submit(f'请检查 "{self.project}"', reply, error)
            self.assertEqual(ch.active_project_dirs, [str(self.project)])
        self.assertFalse(error.called, error.call_args)

    def test_system_credentials_and_untrusted_paths_are_rejected(self):
        from app.orchestrator_helpers import extract_project_dirs_from_prompt

        self.assertTrue(paths.is_safe_project_workspace(self.project))
        for invalid in (
            self.engine, self.root, Path(self.root.anchor), Path.home() / ".ssh",
            Path(os.environ.get("SystemRoot", "C:/Windows")), self.root / "AppData",
        ):
            with self.subTest(path=invalid.name):
                self.assertFalse(paths.is_safe_project_workspace(invalid))
        self.assertEqual(extract_project_dirs_from_prompt(f'排查\n日志如下：\n"{self.project}"'), [])
        self.assertEqual(extract_project_dirs_from_prompt(f'排查\n```\n"{self.project}"\n```'), [])
        with self.assertRaises(ValueError):
            stage_directory_drop(self.engine, self.root / "attachments")


@unittest.skipUnless(shutil.which("git"), "Git CLI required")
class LocalEvolutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": ""}))
        _write(self.repo, ".gitignore", ".env\nworkspace/\napp/ignored.py\n")
        self.rules = _write(self.repo, "memory/rules.md", "Original rules\n")
        _write(self.repo, "AGENTS.md", "Original charter\n")
        _write(self.repo, "core/lineage.py", "IMMUTABLE = True\n")
        _write(self.repo, "app/fixture.py", "VALUE = 1\n")
        _write(self.repo, "app/ignored.py", "CACHED = True\n")
        _write(self.repo, "tests/test_fixture.py", (
            "import unittest\nfrom app.fixture import VALUE\n"
            "class FixtureTests(unittest.TestCase):\n"
            "    def test_value(self):\n        self.assertGreater(VALUE, 0)\n"
        ))
        self.orchestrator, self.ch = _console_with_channel()
        self.guard = mock.Mock()
        self.guard.sync_host_baseline.return_value = {}
        self.target = "memory/rules.md"
        self.content = "Audited rules\n"
        self.worktrees = []
        bridge = EvolutionBridge(self._edit, repo_root=self.repo, ring0_guard=self.guard)
        self.orchestrator._evolution_bridge = lambda: bridge

    async def _edit(self, _goal: str, worktree: Path) -> None:
        self.worktrees.append(worktree)
        self.assertNotEqual(worktree, self.repo)
        self.assertEqual(self.rules.read_text(encoding="utf-8"), "Original rules\n")
        _write(worktree, self.target, self.content)

    async def _submit(self, text: str) -> str:
        reply, error = mock.Mock(), mock.Mock()
        await self.orchestrator._handle_submit(text, reply, error)
        self.assertFalse(error.called, error.call_args)
        return reply.call_args.args[0]

    def _git(self, *args: str) -> str:
        return self_evolve._run_git(args, cwd=self.repo).stdout.strip()

    async def test_instance_bootstrap_creates_the_local_baseline(self):
        from core import bootstrap

        self.assertFalse(self_evolve.ensure_local_git_baseline())
        data = self.root / "instance"
        with mock.patch.object(bootstrap, "ROOT_DIR", self.repo):
            self.assertEqual(bootstrap.ensure_instance_initialized(data), data)
        self.assertTrue((data / ".initialized").is_file())
        self.assertEqual(self._git("rev-parse", "jarvis-golden-init"), self._git("rev-parse", "HEAD"))
        self.assertEqual(self._git("config", "--local", "user.name"), "Jarvis Local Guard")
        self.assertEqual(self._git("config", "--local", "user.email"), "local@jarvis.internal")

    async def test_zip_baseline_charter_confirmation_and_rollback(self):
        self.assertTrue(self_evolve.ensure_local_git_baseline(self.repo))
        self.assertFalse(self_evolve.ensure_local_git_baseline(self.repo))
        original_head = self._git("rev-parse", "HEAD")
        self.assertEqual(self._git("branch", "--show-current"), "main")
        self.assertEqual(self._git("rev-parse", "jarvis-golden-init"), original_head)
        self.assertNotIn("app/ignored.py", self._git("ls-files"))

        self.assertIn("确认合入", await self._submit("请修改 `memory/rules.md` 增补规则"))
        self.assertIn("memory/rules.md", self.ch.pending_evolution["critical_files"])
        self.assertEqual(self.rules.read_text(encoding="utf-8"), "Original rules\n")
        self.assertEqual(self._git("rev-parse", "HEAD"), original_head)
        self.assertIsNone(await self.orchestrator._maybe_handle_evolution(self.ch, "日志如下：\n确认合入"))
        self.assertIsNone(await self.orchestrator._maybe_handle_evolution(self.ch, "```\n/evolve rollback\n```"))

        self.assertIn("已合入", await self._submit("确认合入"))
        self.assertIsNone(self.ch.pending_evolution)
        self.assertFalse(self.worktrees[-1].exists())
        self.assertEqual(self.rules.read_text(encoding="utf-8"), self.content)
        self.assertTrue(self._git("tag", "--list", "jarvis-pre-evolve-*"))
        status = self_evolve.evolution_status(repo_root=self.repo)
        self.assertFalse(self_evolve.rollback_last_evolution(
            repo_root=self.repo, expected_diff_sha256=status.diff_sha256,
        ).ok)
        self.assertFalse(self_evolve.rollback_last_evolution(
            repo_root=self.repo, local_owner_confirmed=True, expected_diff_sha256="0" * 64,
        ).ok)
        self.assertTrue(status.can_rollback)

        unrelated = _write(self.repo, "app/fixture.py", "VALUE = 42\n")
        rollback = await self._submit("回退上一版改动")
        self.assertIn(original_head, rollback)
        self.assertIn("memory/rules.md", rollback)
        self.assertEqual(self._git("rev-parse", "HEAD"), original_head)
        self.assertEqual(self.rules.read_text(encoding="utf-8"), "Original rules\n")
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "VALUE = 42\n")
        self.assertEqual(self.guard.sync_host_baseline.call_count, 2)

    async def test_ignored_secrets_ring0_and_audit_gates(self):
        for file, body, expected in (
            ("core/lineage.py", "IMMUTABLE = False\n", "受保护路径"),
            (".env", "FIXTURE_ONLY=1\n", "受保护路径"),
            ("app/fixture.py", "VALUE = eval('1')\n", "静态安全检查"),
            ("app/fixture.py", "VALUE = -1\n", "回归测试未通过"),
        ):
            with self.subTest(file=file, expected=expected):
                self.target, self.content = file, body
                self.assertIn(expected, await self._submit("/evolve run a fixture change"))
                self.assertFalse(self.worktrees[-1].exists())
                self.assertIsNone(self.ch.pending_evolution)
        self.assertEqual(self._git("rev-parse", "HEAD"), self._git("rev-parse", "jarvis-golden-init"))
        self.guard.sync_host_baseline.assert_not_called()

    async def test_draft_tampering_cancel_and_safe_automatic_promotion(self):
        self.target = "AGENTS.md"
        self.assertIn("确认合入", await self._submit("修改 AGENTS.md"))
        _write(self.worktrees[-1], self.target, "Extra unapproved lines\n")
        self.assertIn("diff_sha256", await self._submit("yes, apply"))
        self.assertFalse(self.worktrees[-1].exists())
        self.assertIsNone(self.ch.pending_evolution)
        self.assertIn("确认合入", await self._submit("修改 AGENTS.md"))
        self.assertIn("已放弃", await self._submit("取消"))
        self.assertFalse(self.worktrees[-1].exists())
        self.target, self.content = "app/fixture.py", "VALUE = 2\n"
        self.assertIn("已合入", await self._submit("给你自己加个示例能力"))
        self.assertIsNone(self.ch.pending_evolution)

    async def test_coding_runner_receives_only_the_worktree(self):
        self_evolve.ensure_local_git_baseline(self.repo)
        draft = self_evolve.create_evolution_session(repo_root=self.repo)
        worktree = Path(draft.worktree_path)
        route = backends.RouteDecision("codex", "fixture", "high", "Fixture", "Isolated edit")
        with (
            mock.patch.object(backends, "_find_codex_cmd", return_value=["codex.exe"]),
            mock.patch.object(backends, "resolve_working_proxy_env", return_value={}),
            mock.patch.object(runners.CodexRunner, "_run_exec", new_callable=mock.AsyncMock) as run,
        ):
            await runners.CodexRunner().ask_in_evolution_worktree("fixture wish", route, worktree)
        cmd, text, cwd, _, _ = run.await_args.args
        self.assertEqual(cwd, worktree)
        self.assertEqual(cmd[cmd.index("-C") + 1], str(worktree))
        self.assertIn("workspace-write", cmd)
        self.assertFalse(_mounted(cmd))
        self.assertEqual(text, "fixture wish")
        self_evolve.discard_evolution_session(draft.session_id, repo_root=self.repo)

    async def test_evolution_uses_sandboxed_agy_when_codex_is_unavailable(self):
        from app import orchestrator_execution as execution

        self_evolve.ensure_local_git_baseline(self.repo)
        draft = self_evolve.create_evolution_session(repo_root=self.repo)
        worktree = Path(draft.worktree_path)
        orchestrator = execution._OrchestratorExecution()
        orchestrator._emit_status = mock.Mock()
        route = backends.RouteDecision("agy", "fixture", "high", "Fixture", "Isolated edit")
        try:
            with (
                mock.patch.object(execution, "inspect_codex_auth_status", return_value={"logged_in": False}),
                mock.patch.object(execution, "inspect_agy_status", return_value={"logged_in": True}) as agy,
                mock.patch.object(execution, "has_configured_api_coding_brain", return_value=False),
                mock.patch.object(backends, "decide_route", return_value=route),
                mock.patch.object(backends, "_find_agy_exe", return_value="agy.exe"),
                mock.patch.object(backends, "build_sanitized_agent_env", return_value={}),
                mock.patch.object(backends, "run_agy_async", return_value=(0, '{"response":"done"}', "")) as run,
            ):
                await orchestrator._edit_evolution_worktree("fixture wish", worktree)
                cmd, prompt = run.await_args.args
                self.assertIn("--sandbox", cmd)
                self.assertFalse(_mounted(cmd))
                self.assertNotIn("--dangerously-skip-permissions", cmd)
                self.assertEqual(run.await_args.kwargs["cwd"], worktree)
                self.assertIn(b"fixture wish", prompt)
                agy.return_value = {"logged_in": False}
                with self.assertRaises(execution.EvolutionCodingBackendMissingError):
                    await orchestrator._edit_evolution_worktree("fixture wish", worktree)
                run.assert_awaited_once()
        finally:
            self_evolve.discard_evolution_session(draft.session_id, repo_root=self.repo)


class ToolchainIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / "data"
        self.appdata = self.root / "user-appdata"
        self.user_bin = self.root / "user-bin"
        self.user_bin.mkdir()
        self.cmd = "codex.cmd" if os.name == "nt" else "codex"
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": "", "JARVIS_DATA_DIR": str(self.data),
            "PATH": str(self.user_bin), "APPDATA": str(self.appdata),
        }))
        self.enterContext(mock.patch.object(toolchain, "_windows_registry_paths", return_value=[]))

    def test_existing_user_cli_is_reused_before_any_install(self):
        user = _write(self.user_bin, self.cmd, "user-owned\n")
        user.chmod(0o700)
        with mock.patch.object(cockpit_cli_bootstrap, "find_npm_cmd") as find_npm:
            found = cockpit_cli_bootstrap.install_codex(dict(os.environ), brain_config._find_codex_cmd, mock.Mock())
        self.assertEqual([Path(item) for item in found], [user])
        find_npm.assert_not_called()
        self.assertFalse(toolchain.get_managed_toolchain_dir().exists())

    def test_managed_install_discovery_manifest_and_toolchain_only_purge(self):
        npm = str(self.root / "npm.cmd")
        shim = toolchain.managed_npm_bin_dir(self.data) / self.cmd
        expected = [
            npm, "install", "--prefix", str(toolchain.managed_npm_prefix(self.data)),
            "--cache", str(toolchain.managed_npm_cache(self.data)), "--no-audit", "--no-fund", "@openai/codex",
        ]

        def install(args, _env, *, timeout):
            self.assertEqual(args, expected)
            self.assertGreater(timeout, 0)
            _write(shim.parent, shim.name, "managed fixture\n")
            return 0

        self.assertIsNone(brain_config._find_codex_cmd())
        with (
            mock.patch.object(cockpit_cli_bootstrap, "find_npm_cmd", return_value=npm),
            mock.patch.object(cockpit_cli_bootstrap, "_run_installer", side_effect=install) as npm_install,
        ):
            cmd = cockpit_cli_bootstrap.install_codex(dict(os.environ), brain_config._find_codex_cmd, mock.Mock())
        npm_install.assert_called_once()
        self.assertEqual(cmd, [str(shim)])
        self.assertEqual(brain_config._find_codex_cmd(), cmd)
        manifest = toolchain.get_managed_toolchain_dir() / "manifest.json"
        record = json.loads(manifest.read_text(encoding="utf-8"))["tools"]["codex"]
        self.assertEqual(record["installer"], "npm")
        self.assertEqual(manifest.parent / record["path"], shim)
        user = _write(self.appdata, "npm/codex.cmd", "user-owned\n")
        if os.name == "nt":
            self.assertEqual(brain_config._find_codex_cmd(), [str(user)])
        self.assertTrue(toolchain.purge_managed_toolchain(dry_run=True)["exists"])
        self.assertTrue(shim.is_file())
        self.assertTrue(toolchain.purge_managed_toolchain()["purged"])
        self.assertFalse(manifest.parent.exists())
        self.assertEqual(user.read_text(encoding="utf-8"), "user-owned\n")


if __name__ == "__main__":
    unittest.main()
