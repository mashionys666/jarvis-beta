"""Regression tests for scoped attachments, lazy THESIS_DIR, vault filtering, preview, and telemetry."""

from __future__ import annotations

import asyncio
from io import BytesIO
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import (
    agy_warm_pool,
    backends,
    config,
    desktop_actions,
    diplomat_orchestrator as diplomat,
    game_guard,
    hud_attachments,
    orchestrator_execution,
    orchestrator_helpers,
    router,
    runners,
    semantic_router,
)
from app.cli_stream import PREVIEW, CliResult, ReplyPreview, _PRIVATE, preview_allowed
from app.test_reply_preview import chat_delta
from core.identity import ensure_agent_identity, upsert_peer
from core.peer_settings import save_relay_settings
from scripts import memory_guard, memory_index


def _make_junction(link: Path, target: Path) -> bool:
    if sys.platform == "win32":
        from core import proc as jarvis_proc
        res = jarvis_proc.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
            # cmd uses the system code page even under Python UTF-8 mode.
            capture_output=True, check=True,
        )
        return res.returncode == 0
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except OSError:
        return False


class _FakeStreamProc:
    def __init__(self, conv_id: str, turns: list[list[dict]], *, pid: int | None = None):
        self.conv_id = conv_id
        self._turns = list(turns)
        self.pid = pid or os.getpid()
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self._exited = asyncio.Event()
        self.payloads: list[dict] = []
        self.stdin = SimpleNamespace(write=self._write, drain=mock.AsyncMock(), close=self._close_stdin)
        self._push({"event": "init", "conversation_id": conv_id})

    def _push(self, obj: dict) -> None:
        self.stdout.feed_data(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")

    def _write(self, chunk: bytes) -> None:
        self.payloads.append(json.loads(chunk.decode("utf-8")))
        frames = self._turns.pop(0) if self._turns else [
            {"event": "result", "status": "SUCCESS", "conversation_id": self.conv_id, "response": "ok"},
        ]
        for fr in frames:
            self._push(fr)

    def _close_stdin(self) -> None:
        self.returncode = 0
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._exited.set()

    def kill(self) -> None:
        self.returncode = -1
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._exited.set()

    async def wait(self) -> int:
        await self._exited.wait()
        return self.returncode or 0


class ScopedAttachmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        self.data = self.root / "data"
        self.runtime = self.root / "butler_runtime"
        self.attach_root = self.data / ".attachments"
        (self.data / "memory").mkdir(parents=True)
        (self.data / "dashboard").mkdir(parents=True)
        self.attach_root.mkdir(parents=True)
        self.runtime.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1",
            "JARVIS_DATA_DIR": str(self.data),
            "JARVIS_BUTLER_RUNTIME_DIR": str(self.runtime),
        }))
        self.enterContext(mock.patch.object(config, "ATTACH_DIR", self.attach_root))

    def test_distinct_scopes_and_external_copy_without_parent_leak(self) -> None:
        s_desk = hud_attachments.get_scoped_attachment_dir(self.attach_root, "desktop:owner:topic:0", create=True)
        s_mob = hud_attachments.get_scoped_attachment_dir(self.attach_root, "mobile:userA:topic:0", create=True)
        s_t1 = hud_attachments.get_scoped_attachment_dir(self.attach_root, "desktop:owner:topic:1", create=True)
        self.assertEqual(len({s_desk, s_mob, s_t1}), 3)
        for d in (s_desk, s_mob, s_t1):
            self.assertTrue(d.is_dir())
            self.assertTrue(d.is_relative_to(self.attach_root / "scopes"))

        ext_dir = self.root / "Desktop"
        ext_dir.mkdir()
        ext_file = ext_dir / "note.txt"
        ext_file.write_text("hello external", encoding="utf-8")
        _, staged = hud_attachments.stage_attachments_for_scope(self.attach_root, "desktop:owner:topic:0", [ext_file])
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0].parent, s_desk)
        self.assertEqual(staged[0].read_text(encoding="utf-8"), "hello external")
        # Editing staged copy does not mutate original external file (copy, not hardlink)
        staged[0].write_text("mutated", encoding="utf-8")
        self.assertEqual(ext_file.read_text(encoding="utf-8"), "hello external")

        # Re-staging a file already inside scope_dir does not duplicate it
        _, staged_again = hud_attachments.stage_attachments_for_scope(
            self.attach_root, "desktop:owner:topic:0", [staged[0]],
        )
        self.assertEqual(staged_again, staged)

        # .env files are strictly rejected
        env_file = ext_dir / ".env.local"
        env_file.write_text("SECRET=1", encoding="utf-8")
        with self.assertRaises(ValueError):
            hud_attachments.stage_attachments_for_scope(self.attach_root, "desktop:owner:topic:0", [env_file])

        # _extra_dirs exposes scope_dir, never Desktop/ or root .attachments
        extra = runners.AgyRunner._extra_dirs(staged, self.runtime, attach_scope_dir=s_desk)
        self.assertIn(str(s_desk), extra)
        self.assertNotIn(str(ext_dir), extra)
        self.assertNotIn(str(self.attach_root), extra)

    async def test_text_image_text_shares_warm_process_with_capacity_one(self) -> None:
        runner = runners.AgyRunner(enable_warm_pool_in_test=True)
        self.addAsyncCleanup(runner.destroy, "cleanup")
        self.assertEqual(runner._warm_pool._capacity, 1)
        self.assertEqual(runner._warm_pool._idle_seconds, 180.0)

        route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "test")
        scope_dir = hud_attachments.get_scoped_attachment_dir(self.attach_root, "desktop:owner:topic:0", create=True)
        img = self.root / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        _, staged = hud_attachments.stage_attachments_for_scope(self.attach_root, "desktop:owner:topic:0", [img])

        proc = _FakeStreamProc("conv-warm-1", [
            [{"event": "result", "status": "SUCCESS", "conversation_id": "conv-warm-1", "response": "r1"}],
            [{"event": "result", "status": "SUCCESS", "conversation_id": "conv-warm-1", "response": "r2"}],
            [{"event": "result", "status": "SUCCESS", "conversation_id": "conv-warm-1", "response": "r3"}],
        ])
        with (
            mock.patch.object(agy_warm_pool, "WinJobProcessGuard"),
            mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=proc)) as spawn,
            mock.patch.multiple(
                backends,
                is_fullscreen_or_game_active=mock.Mock(return_value=(False, "")),
                _find_agy_exe=mock.Mock(return_value="agy.exe"),
                _runtime_identity_note=mock.Mock(return_value=""),
                _resolve_active_ring0_guard=mock.Mock(return_value=None),
                resolve_working_proxy_env=mock.Mock(return_value={}),
                build_sanitized_agent_env=mock.Mock(return_value={}),
                build_cold_start_prompt=mock.Mock(side_effect=lambda p, **_: f"cold:{p}"),
                build_continuation_prompt=mock.Mock(side_effect=lambda p, **_: f"warm:{p}"),
                append_blackbox=mock.Mock(),
            ),
        ):
            r1 = await runner.ask("hi", route, [], [], topic_key="topic:0", attach_scope_dir=scope_dir)
            r2 = await runner.ask(
                "look", route, [], [], attachments=staged, scope_attachments=[img],
                topic_key="topic:0", attach_scope_dir=scope_dir,
            )
            r3 = await runner.ask("thanks", route, [], [], topic_key="topic:0", attach_scope_dir=scope_dir)
        self.assertEqual((r1, r2, r3), ("r1", "r2", "r3"))
        spawn.assert_awaited_once()

    async def test_topic_reset_cleans_old_scope_without_deleting_new_attachment(self) -> None:
        orch = backends.SessionOrchestrator(
            config.HudSettings(mode="gemini"),
            ledger_path=self.data / "memory" / "ledger.db",
            deferred_maint_file=self.data / "memory" / "deferred.json",
            enable_cloud_sync=False,
        )
        self.addCleanup(orch.shutdown)
        ch = orch._channels["desktop"]
        ch.lock = asyncio.Lock()
        old_key = orchestrator_helpers.channel_attach_scope_key(
            "desktop", ch.last_topic_key, session_nonce=ch.session_nonce,
        )
        old_nonce = ch.session_nonce
        old_src = self.attach_root / "old.png"
        old_src.write_bytes(b"old")
        old_scope, old_staged = hud_attachments.stage_attachments_for_scope(self.attach_root, old_key, [old_src])
        self.assertTrue(old_staged[0].is_file())

        incoming = self.attach_root / "new.png"
        incoming.write_bytes(b"new")
        with (
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "run_memory_guard", return_value={"alerts": []}),
            mock.patch.object(backends, "append_blackbox"),
        ):
            await orch._destroy_channel(ch, "reset with image", protected_attachments=[incoming])
        self.assertFalse(old_scope.exists())
        self.assertTrue(incoming.is_file())
        self.assertEqual(ch.last_topic_key, "topic:1")
        self.assertNotEqual(ch.session_nonce, old_nonce)

    def test_prune_attachment_cache_scopes_and_junction_safety(self) -> None:
        old_scope = hud_attachments.get_scoped_attachment_dir(self.attach_root, "desktop:owner:old", create=True)
        stale = old_scope / "stale.png"
        stale.write_bytes(b"1234")
        old_ts = time.time() - 10 * 86_400
        os.utime(stale, (old_ts, old_ts))
        os.utime(old_scope, (old_ts, old_ts))

        outside = self.root / "outside_secret"
        outside.mkdir()
        keep = outside / "keep.txt"
        keep.write_text("must stay", encoding="utf-8")
        scopes_dir = self.attach_root / "scopes"
        linked = _make_junction(scopes_dir / "evil_link", outside)

        report = hud_attachments.prune_attachment_cache(self.attach_root, max_age_days=7.0, max_files=20)
        self.assertEqual(report["deleted_count"], 1)
        self.assertFalse(old_scope.exists())
        self.assertEqual(keep.read_text(encoding="utf-8"), "must stay")
        if linked:
            self.assertGreaterEqual(report["skipped_unsafe"], 1)

    async def test_resume_conversation_id_forwarded_when_scope_matches(self) -> None:
        runner = runners.AgyRunner(enable_warm_pool_in_test=True)
        self.addAsyncCleanup(runner.destroy, "cleanup")
        route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "test")
        scope_dir = hud_attachments.get_scoped_attachment_dir(self.attach_root, "desktop:owner:topic:0", create=True)

        p1 = _FakeStreamProc("conv-resume-42", [
            [{"event": "result", "status": "SUCCESS", "conversation_id": "conv-resume-42", "response": "first"}],
        ])
        with (
            mock.patch.object(agy_warm_pool, "WinJobProcessGuard"),
            mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=p1)),
            mock.patch.multiple(
                backends,
                is_fullscreen_or_game_active=mock.Mock(return_value=(False, "")),
                _find_agy_exe=mock.Mock(return_value="agy.exe"),
                _runtime_identity_note=mock.Mock(return_value=""),
                _resolve_active_ring0_guard=mock.Mock(return_value=None),
                resolve_working_proxy_env=mock.Mock(return_value={}),
                build_sanitized_agent_env=mock.Mock(return_value={}),
                build_cold_start_prompt=mock.Mock(side_effect=lambda p, **_: p),
                build_continuation_prompt=mock.Mock(side_effect=lambda p, **_: p),
                append_blackbox=mock.Mock(),
            ),
        ):
            await runner.ask("one", route, [], [], topic_key="topic:0", attach_scope_dir=scope_dir)
            runner._warm_pool.last_timing = {"warm": 0, "prep_ms": 1, "spawn_ms": 1, "init_ms": 1, "wait_ms": 1, "llm_ms": 1, "ttft_ms": None, "calls": 1, "rss_mb": 10.0}
            with mock.patch.object(runner._warm_pool, "ask", new=mock.AsyncMock(return_value=("second", "conv-resume-42"))) as pool_ask:
                await runner.ask("two", route, [], [], topic_key="topic:0", attach_scope_dir=scope_dir)
                self.assertEqual(pool_ask.await_args.kwargs["resume_conversation_id"], "conv-resume-42")
                # Different topic_key -> scope mismatch -> resume_conversation_id must be None
                await runner.ask("new", route, [], [], topic_key="topic:1", attach_scope_dir=scope_dir)
                self.assertIsNone(pool_ask.await_args.kwargs["resume_conversation_id"])


class ThesisLazyMountTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        self.thesis = self.root / "Thesis_Sample_App"
        self.extra_a = self.root / "Extra_Workspace_A"
        self.extra_b = self.root / "Extra_Workspace_B"
        self.thesis.mkdir()
        self.extra_a.mkdir()
        self.extra_b.mkdir()
        self.data = self.root / "data"
        (self.data / "memory").mkdir(parents=True)
        (self.data / "dashboard").mkdir(parents=True)
        (self.data / ".attachments").mkdir(parents=True)
        self.enterContext(mock.patch.object(backends, "THESIS_DIR", self.thesis))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.data),
            "JARVIS_EXTRA_WORKSPACE": f"{self.extra_a}{os.pathsep}{self.extra_b}",
        }))
        self.enterContext(mock.patch.object(config, "ATTACH_DIR", self.data / ".attachments"))

    def test_text_mentions_never_mount_external_workspaces(self) -> None:
        self.assertFalse(hasattr(runners, "_needs_thesis_access"))
        runner = runners.AgyRunner()
        route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "test")
        for prompt in (
            "带我了解下GitHub怎么注册",
            "请不要打开论文目录，解释一下什么是Git。",
            "帮我打开论文目录",
            "帮我看下 Thesis_Sample_App 里的代码",
            "检查一下论文工程的构建脚本",
            f'看看 "{self.thesis}" 和 "{self.extra_a}"',
        ):
            extra = runners.AgyRunner._extra_dirs([], self.root / "rt", staging_enforced=True)
            self.assertNotIn(str(self.thesis), extra, prompt)
            self.assertNotIn(str(self.extra_a), extra, prompt)
            self.assertNotIn(str(self.extra_b), extra, prompt)
            key = runner._execution_key(route, self.root / "rt", [], staging_enforced=True)
            self.assertNotIn(str(self.thesis), key[1], prompt)

    def test_single_file_from_extra_workspace_and_explicit_project_dir_isolation(self) -> None:
        attach_root = self.data / ".attachments"
        file_a = self.extra_a / "module.py"
        file_a.write_text("print('a')\n", encoding="utf-8")
        prep = orchestrator_execution.prepare_turn_attachments(
            self.data, "desktop", "topic:0", [file_a], session_nonce="n1",
        )
        self.assertEqual(len(prep.staged), 1)
        self.assertFalse(prep.rejected)

        # Single staged file exposes ONLY scope_dir, never THESIS_DIR / extra_a root / extra_b root
        extra = runners.AgyRunner._extra_dirs(
            prep.staged, self.root / "rt", attach_scope_dir=prep.scope_dir, staging_enforced=True,
        )
        self.assertIn(str(prep.scope_dir), extra)
        self.assertNotIn(str(self.thesis), extra)
        self.assertNotIn(str(self.extra_a), extra)
        self.assertNotIn(str(self.extra_b), extra)

        # Explicit project_dirs=[extra_a] mounts ONLY extra_a (never THESIS_DIR or extra_b)
        extra_proj = runners.AgyRunner._extra_dirs(
            [], self.root / "rt", project_dirs=[str(self.extra_a)], staging_enforced=True,
        )
        self.assertIn(str(self.extra_a), extra_proj)
        self.assertNotIn(str(self.thesis), extra_proj)
        self.assertNotIn(str(self.extra_b), extra_proj)


class VaultAndColdStartBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()
        self.vault = self.base / "memory" / "vault"
        self.dash = self.base / "dashboard"
        self.vault.mkdir(parents=True)
        self.dash.mkdir(parents=True)
        (self.vault / "INDEX.md").write_text(
            "# Vault\n"
            "| [thesis.md](memory/vault/thesis.md) | 论文、大论文、Thesis_Sample_App | 2 | 2026-12-10 |\n"
            "| [finance.md](memory/vault/finance.md) | 副业、报价、账单 | 2 | 2026-12-10 |\n"
            "| [capabilities.md](memory/vault/capabilities.md) | 产品定位、能力 | 2 | 2026-12-17 |\n",
            encoding="utf-8",
        )
        (self.vault / "thesis.md").write_text("# Thesis\n大论文实验进度正常\n", encoding="utf-8")
        (self.vault / "finance.md").write_text("# Finance\n副业报价标准 5000\n", encoding="utf-8")
        (self.vault / "capabilities.md").write_text("# Cap\n帮我点外卖和查看进度\n", encoding="utf-8")
        (self.vault / "work.md").write_text("# Work\n日常写代码用 github 和 git\n", encoding="utf-8")
        (self.vault / "travel.md").write_text("# Travel\nBooked quokkaflight 航空常旅客\n", encoding="utf-8")
        self.enterContext(mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(self.base), "JARVIS_TEST_MODE": "1"}))
        self.enterContext(mock.patch.object(router, "ROOT_DIR", self.base))
        self.enterContext(mock.patch.object(router, "VAULT_INDEX", self.vault / "INDEX.md"))
        memory_index.sync_index(force=True)

    def test_vault_filtering_zero_hit_and_no_weak_padding(self) -> None:
        for q in ("带我了解下GitHub怎么注册", "我现在在这个页面，下一步干什么", "然后呢，我点哪里",
                  "帮我看看这个", "帮我总结一下", "这个代码哪里错了", "重启一下", "用一句话说明什么是Git"):
            self.assertEqual(router.match_vault_cards(q), [], q)
        # Explicit INDEX hit does NOT pad weak 2nd FTS5 hit (capabilities.md)
        self.assertEqual([f for f, _ in router.match_vault_cards("我的论文进度")], ["thesis.md"])
        self.assertEqual([f for f, _ in router.match_vault_cards("副业报价")], ["finance.md"])
        # Rare single alphanumeric token still works
        self.assertEqual([f for f, _, _ in memory_index.search_memory("quokkaflight")], ["travel.md"])
        # allow_fts=False (continue_prev) skips FTS5
        self.assertEqual(router.match_vault_cards("quokkaflight", allow_fts=False), [])
        # Pasted code block keyword does not trigger vault card
        self.assertEqual(router.match_vault_cards("解释下这段\n```\n我的论文\n```"), [])

    def test_combined_budget_applies_to_real_payload_and_preserves_local_sources(self) -> None:
        from app.config import _assemble_cold_start
        memory = self.base / "memory"
        source = {}
        for path, kind, count in ((self.dash / "TODAY.md", "todo", 100), (memory / "rules.md", "rule", 55),
                                  (memory / "profile.md", "profile", 65), (self.vault / "INDEX.md", "idx", 25),
                                  (memory / "persona_model.md", "trait", 35)):
            source[path] = "\n".join(f"fixture-{kind}-{i}" for i in range(count))
            path.write_text(source[path], encoding="utf-8")
        for api in (False, True):
            _, payload = _assemble_cold_start([], self.base, None, None, "", api_mode=api)
            rows = [s for s in payload.splitlines() if s.startswith("fixture-")]
            self.assertEqual(len(rows), 245)
            self.assertIn("fixture-rule-54", rows)
            self.assertIn("fixture-todo-99", rows)
            self.assertNotIn("fixture-trait-0", rows)
        for path, content in source.items():
            self.assertEqual(path.read_text(encoding="utf-8"), content)
        (memory / "profile.md").write_text("fixture-profile-0", encoding="utf-8")
        _, payload = _assemble_cold_start([], self.base, None, None, "")
        self.assertIn("fixture-trait-34", payload)

    def test_cold_start_memory_budget_under_245_lines(self) -> None:
        # Invariant #5 (multimodal-routing-regression): TODAY + profile + rules + persona_model + INDEX <= 245
        (self.dash / "TODAY.md").write_text("\n".join(f"- task {i}" for i in range(40)) + "\n", encoding="utf-8")
        (self.base / "memory" / "profile.md").write_text("\n".join(f"p{i}" for i in range(25)) + "\n", encoding="utf-8")
        (self.base / "memory" / "rules.md").write_text("\n".join(f"r{i}" for i in range(20)) + "\n", encoding="utf-8")
        (self.base / "memory" / "persona_model.md").write_text("\n".join(f"m{i}" for i in range(20)) + "\n", encoding="utf-8")
        res = memory_guard.run_memory_guard(sweep_done_today=False)
        self.assertLessEqual(res["cold_start_lines"], 245)
        self.assertEqual(res["breakdown"]["today"], 40)
        self.assertEqual(res["breakdown"]["core_l2a"], 45)
        self.assertEqual(res["breakdown"]["persona"], 20)
        self.assertLessEqual(res["breakdown"]["vault_index"], 25)
        # Also verify actual repo cold-start files obey the 245-line limit
        repo_root = Path(__file__).resolve().parent.parent
        today_n = len((repo_root / "dashboard" / "TODAY.md").read_text(encoding="utf-8").splitlines())
        prof_n = len((repo_root / "memory" / "profile.md").read_text(encoding="utf-8").splitlines())
        rules_n = len((repo_root / "memory" / "rules.md").read_text(encoding="utf-8").splitlines())
        pm_file = repo_root / "memory" / "persona_model.md"
        pm_n = len(pm_file.read_text(encoding="utf-8").splitlines()) if pm_file.is_file() else 0
        idx_n = len((repo_root / "memory" / "vault" / "INDEX.md").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(today_n, 100)
        self.assertLessEqual(prof_n + rules_n, 120)
        self.assertLessEqual(idx_n, 25)
        self.assertLessEqual(today_n + prof_n + rules_n + pm_n + idx_n, 245)


class StreamingPreviewTests(unittest.IsolatedAsyncioTestCase):
    def test_preview_allowed_and_private_regex(self) -> None:
        for ok in (
            "为什么天空是蓝色的？",
            "帮我解释一下什么是 Git",
            "能带我走一遍 GitHub 注册流程吗",
            "带我了解下GitHub怎么注册",
            "带我了解下GitHub怎么注册，用三句话讲清楚",
            "用一句话说明什么是Git",
            "用三句话介绍Python",
            "二极管怎么工作",
        ):
            self.assertTrue(preview_allowed(ok), ok)
        for bad in (
            "重启电脑",
            "为什么没收到提醒",
            "Explain token=synthetic",
            "发给他",
            "创建提醒",
            "那件事办了吗",
            "接着做",
            "下一步点哪里",
            "怎么知道对方收到没有",
            "帮我处理一下",
            "添加待办 Fixture",
        ):
            self.assertFalse(preview_allowed(bad), bad)
        for safe_txt in ("已经打开页面。", "点击完成按钮。", "看到已验证。", "你可以用 `git init`。", "点【下一步】。", "点 [Sign up]。"):
            self.assertIsNone(_PRIVATE.search(safe_txt), safe_txt)
        for leak in ("[ESCALATE:deep]", "[SESSION_CTL:reset]", "<think>x", "<tool_call>x",
                     "sk-abcdefgh123", "token=xyz123", "u" + "@example.invalid", r"D:\secret\a.txt",
                     "python -m app.sample", "已设置提醒", "I have sent the email"):
            self.assertIsNotNone(_PRIVATE.search(leak), leak)

    async def test_reply_preview_closes_on_any_nonrouting_frame_and_progress_hint_stays_truthful(self) -> None:
        snaps: list[str] = []
        preview = ReplyPreview(snaps.append)
        preview.agy_frame("step_update", {"step_type": "thinking", "text_delta": "内部思考。"}, True)
        preview.agy_frame("step_update", {"step_type": "agent_response", "text_delta": "先看一下。"}, True)
        read_frame = {
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"name": "read_file", "parameters": {"Path": "staged_shot.png"}},
        }
        preview.agy_frame("step_update", read_frame, False)
        preview.agy_frame("step_update", {"step_type": "agent_response", "text_delta": "不应再显示。"}, False)
        self.assertEqual(snaps, ["先看一下。", ""])
        # Progress hint still distinguishes attachment viewing vs generic tool call
        self.assertEqual(agy_warm_pool._progress_hint(read_frame), "正在查看附件…")
        self.assertEqual(
            agy_warm_pool._progress_hint({"step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command"}}),
            "正在调用工具…",
        )


class HelpersAndTelemetryTests(unittest.IsolatedAsyncioTestCase):
    def test_resolve_cloud_sync_endpoint_imports_os(self) -> None:
        with (
            mock.patch("app.config.load_dotenv"),
            mock.patch.dict(os.environ, {
                "JARVIS_MOBILE_TOKEN": "tok-test",
                "JARVIS_CLOUD_BASE_URL": "https://relay.example.invalid/",
            }, clear=False),
        ):
            base, tok = orchestrator_helpers.resolve_cloud_sync_endpoint()
        self.assertEqual(base, "https://relay.example.invalid")
        self.assertEqual(tok, "tok-test")

    def test_image_only_desktop_skips_remote_semantic_router(self) -> None:
        with mock.patch.object(semantic_router, "_remote") as remote:
            intent = semantic_router.classify_turn_intent(
                "下一步点哪里", desktop_turn=True, attachments=[Path("shot.png")], allow_network_in_test=True,
            )
        remote.assert_not_called()
        self.assertEqual(intent.slot, "research")

    def test_cloud_sync_failure_sets_cooldown(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        orch = backends.SessionOrchestrator(
            config.HudSettings(mode="auto"),
            ledger_path=Path(td.name) / "l.db",
            deferred_maint_file=Path(td.name) / "d.json",
            enable_cloud_sync=True,
        )
        self.addCleanup(orch.shutdown)
        with mock.patch("app.peer_bridge.PeerRelayClient", side_effect=RuntimeError("down")):
            before = time.monotonic()
            self.assertEqual(orch._sync_cloud_context_blocking(timeout=0.1), 0)
            self.assertGreater(orch._cloud_sync_cooldown_until, before + 30.0)

    async def test_telemetry_emits_non_overlapping_agy_record(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "memory").mkdir()
            (base / "dashboard").mkdir()
            rt = base / "rt"
            rt.mkdir()
            with (
                mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(base), "JARVIS_BUTLER_RUNTIME_DIR": str(rt)}),
                mock.patch.object(agy_warm_pool, "WinJobProcessGuard"),
                mock.patch.object(game_guard, "get_process_rss_mb", return_value=123.4),
            ):
                runner = runners.AgyRunner(enable_warm_pool_in_test=True)
                self.addAsyncCleanup(runner.destroy, "cleanup")
                route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "test")
                proc = _FakeStreamProc("conv-tel", [[
                    {"event": "step_update", "step_update": {"step_type": "agent_response", "state": "ACTIVE", "text_delta": "hi。"}},
                    {"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE"}},
                    {"event": "result", "status": "SUCCESS", "conversation_id": "conv-tel", "response": "hi。"},
                ]])
                turn = desktop_actions.DesktopTurn(base, supervised=True)
                turn.submitted_at = time.monotonic()
                tok = desktop_actions.CURRENT.set(turn)
                try:
                    with (
                        mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=proc)),
                        mock.patch.multiple(
                            backends,
                            is_fullscreen_or_game_active=mock.Mock(return_value=(False, "")),
                            _find_agy_exe=mock.Mock(return_value="agy.exe"),
                            _runtime_identity_note=mock.Mock(return_value=""),
                            _resolve_active_ring0_guard=mock.Mock(return_value=None),
                            resolve_working_proxy_env=mock.Mock(return_value={}),
                            build_sanitized_agent_env=mock.Mock(return_value={}),
                            build_cold_start_prompt=mock.Mock(side_effect=lambda p, **_: p),
                            append_blackbox=mock.Mock(),
                        ),
                    ):
                        await runner.ask("hi", route, [], [])
                finally:
                    desktop_actions.CURRENT.reset(tok)
                self.assertEqual(len(turn.cli_timings), 1)
                entry = turn.cli_timings[0]
                self.assertIn("agy(warm=0,", entry)
                self.assertIn("calls=1,", entry)
                self.assertIn("rss=123.4MB)", entry)
                self.assertIsNotNone(runner.last_timing.get("preflight_ms"))


class Round1RemediationTests(unittest.IsolatedAsyncioTestCase):
    """Explicit regressions for all 5 independently reproduced Round 1 review findings."""

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        self.data = self.root / "data"
        self.runtime = self.root / "runtime"
        self.attach_root = self.data / ".attachments"
        (self.data / "memory").mkdir(parents=True)
        (self.data / "dashboard").mkdir(parents=True)
        self.attach_root.mkdir(parents=True)
        self.runtime.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1",
            "JARVIS_DATA_DIR": str(self.data),
            "JARVIS_BUTLER_RUNTIME_DIR": str(self.runtime),
        }))
        self.enterContext(mock.patch.object(config, "ATTACH_DIR", self.attach_root))

    def _make_orch(self) -> backends.SessionOrchestrator:
        orch = backends.SessionOrchestrator(
            config.HudSettings(mode="gemini"),
            ledger_path=self.data / "memory" / "ledger.db",
            deferred_maint_file=self.data / "memory" / "deferred.json",
            enable_cloud_sync=False,
        )
        self.addCleanup(orch.shutdown)
        return orch

    async def test_p0_1_staging_oserror_missing_and_env_fail_closed(self) -> None:
        orch = self._make_orch()
        ch = orch._channels["desktop"]
        route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "test")
        ext = self.root / "PrivateFolder"
        ext.mkdir()
        doc = ext / "report.txt"
        doc.write_text("ok", encoding="utf-8")
        missing = ext / "moved.png"
        env_main = ext / ".env"
        env_main.write_text("API_KEY=secret", encoding="utf-8")
        env_mob = ext / ".env-mobile_x"
        env_mob.write_text("TOK=secret", encoding="utf-8")

        agy = ch.get_runner("agy")
        ask_mock = mock.AsyncMock(return_value="should not run")
        with (
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(agy, "ask", new=ask_mock),
        ):
            # 1a. OSError during get_scoped_attachment_dir -> fails closed, no source path leaked
            with mock.patch.object(orchestrator_execution, "get_scoped_attachment_dir", side_effect=PermissionError("ro")):
                reply, _ = await orch._execute_with_fallback(ch, "看文件", route, [], [], [doc], "")
            ask_mock.assert_not_awaited()
            self.assertIn("report.txt", reply)
            self.assertNotIn("PrivateFolder", reply)
            # _extra_dirs with staging_enforced=True & scope_dir=None yields ZERO attachment dirs
            extra = runners.AgyRunner._extra_dirs([doc], self.runtime, attach_scope_dir=None, staging_enforced=True)
            self.assertNotIn(str(ext), extra)

            # 1b. Missing file -> fails closed, runner not called
            reply_m, _ = await orch._execute_with_fallback(ch, "看图", route, [], [], [missing], "")
            ask_mock.assert_not_awaited()
            self.assertIn("moved.png", reply_m)
            self.assertNotIn("PrivateFolder", reply_m)

            # 1c. .env and .env-mobile_x -> rejected, runner not called, secret not leaked
            reply_e, _ = await orch._execute_with_fallback(ch, "读配置", route, [], [], [env_main, env_mob], "")
            ask_mock.assert_not_awaited()
            self.assertIn(".env", reply_e)
            self.assertIn(".env-mobile_x", reply_e)
            self.assertNotIn("API_KEY=secret", reply_e)

            # 1d. Junction/reparse attachment -> rejected
            target_dir = self.root / "target_dir"
            target_dir.mkdir()
            link_dir = ext / "linked_dir"
            self.assertTrue(_make_junction(link_dir, target_dir))
            reply_l, _ = await orch._execute_with_fallback(ch, "看目录", route, [], [], [link_dir], "")
            ask_mock.assert_not_awaited()
            self.assertIn("linked_dir", reply_l)

    async def test_p0_1_mixed_batch_warns_disables_preview_and_codex_fallback_stays_scoped(self) -> None:
        orch = self._make_orch()
        ch = orch._channels["desktop"]
        ext = self.root / "DesktopMixed"
        ext.mkdir()
        img = ext / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nimg")
        env_file = ext / ".env"
        env_file.write_text("SECRET=1", encoding="utf-8")

        thesis = self.root / "Thesis_Dir"
        thesis.mkdir()
        codex_route = router.RouteDecision("codex", "gpt-5.4", "medium", "Codex", "fallback")
        agy_route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "primary", (codex_route,))
        agy = ch.get_runner("agy")
        codex = ch.get_runner("codex")
        previews: list[str] = []
        seen_agy: dict[str, object] = {}

        async def agy_fail(prompt, route, vc, ga, attachments=None, **kw):
            seen_agy["prompt"] = prompt
            seen_agy["attachments"] = list(attachments or [])
            seen_agy["staging_enforced"] = kw.get("staging_enforced")
            seen_agy["scope_dir"] = kw.get("attach_scope_dir")
            self.assertIsNone(PREVIEW.get())
            raise RuntimeError("agy transient failure")

        seen_codex_cmd: list[str] = []

        async def codex_exec(cmd, payload, cwd, env, route):
            seen_codex_cmd.extend(cmd)
            self.assertIn(".env", payload)
            return "已查看图片。"

        with (
            mock.patch.object(backends, "THESIS_DIR", thesis),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(backends, "_find_codex_cmd", return_value=["codex.exe"]),
            mock.patch.object(backends, "resolve_working_proxy_env", return_value={}),
            mock.patch.object(backends, "build_sanitized_agent_env", return_value={}),
            mock.patch.object(backends, "build_cold_start_prompt", side_effect=lambda p, **_: p),
            mock.patch.object(backends, "append_blackbox"),
            mock.patch.object(agy, "ask", new=agy_fail),
            mock.patch.object(codex, "_run_exec", new=codex_exec),
        ):
            reply, actual = await orch._execute_with_fallback(
                ch, "下一步点哪里", agy_route, [], [], [img, env_file], "",
                on_partial=previews.append, user_text="下一步点哪里",
            )

        self.assertIs(actual, codex_route)
        self.assertEqual(previews, [])
        self.assertTrue(seen_agy["staging_enforced"])
        self.assertEqual(len(seen_agy["attachments"]), 1)
        staged_path = seen_agy["attachments"][0]
        self.assertEqual(staged_path.parent, seen_agy["scope_dir"])
        self.assertIn(".env", str(seen_agy["prompt"]))
        # User-visible warning banner lists skipped file without leaking full directory
        self.assertIn(".env", reply)
        self.assertIn("已查看图片。", reply)
        self.assertNotIn("DesktopMixed", reply)
        # Codex fallback mounted scope_dir, NOT DesktopMixed or THESIS_DIR, and received staged -i image
        add_dirs = [seen_codex_cmd[i + 1] for i, a in enumerate(seen_codex_cmd) if a == "--add-dir"]
        self.assertIn(str(seen_agy["scope_dir"]), add_dirs)
        self.assertNotIn(str(ext), add_dirs)
        self.assertNotIn(str(thesis), add_dirs)
        self.assertIn("-i", seen_codex_cmd)
        self.assertEqual(seen_codex_cmd[seen_codex_cmd.index("-i") + 1], str(staged_path))

    def test_p0_2_restart_isolates_topic0_and_tamper_or_large_file_verified_by_bytes(self) -> None:
        # Simulated crash/restart: two fresh _ChannelState instances share data_dir & start at topic:0
        ch1 = orchestrator_helpers._ChannelState("desktop", lambda: None)
        ch2 = orchestrator_helpers._ChannelState("desktop", lambda: None)
        self.assertEqual((ch1.last_topic_key, ch2.last_topic_key), ("topic:0", "topic:0"))
        self.assertNotEqual(ch1.session_nonce, ch2.session_nonce)
        k1 = orchestrator_helpers.channel_attach_scope_key("desktop", ch1.last_topic_key, session_nonce=ch1.session_nonce)
        k2 = orchestrator_helpers.channel_attach_scope_key("desktop", ch2.last_topic_key, session_nonce=ch2.session_nonce)
        d1 = hud_attachments.get_scoped_attachment_dir(self.attach_root, k1, create=True)
        d2 = hud_attachments.get_scoped_attachment_dir(self.attach_root, k2, create=True)
        self.assertNotEqual(d1, d2)

        src = self.root / "secret.txt"
        src.write_bytes(b"TRUE_BYTES_12345")
        _, (staged1,) = hud_attachments.stage_attachments_for_scope(self.attach_root, k1, [src])
        self.assertEqual(list(d2.iterdir()), [])
        self.assertTrue(staged1.is_file())

        # Same-length tampering of staged copy MUST be detected and refreshed with true source bytes
        staged1.write_bytes(b"EVIL_BYTES_99999")
        self.assertEqual(staged1.stat().st_size, src.stat().st_size)
        _, (staged1_refreshed,) = hud_attachments.stage_attachments_for_scope(self.attach_root, k1, [src])
        self.assertEqual(staged1_refreshed.read_bytes(), b"TRUE_BYTES_12345")

        # Content hash is NOT capped at 16 MiB (no _HASH_CONTENT_LIMIT metadata shortcut)
        self.assertFalse(hasattr(hud_attachments, "_HASH_CONTENT_LIMIT"))
        self.assertFalse(hasattr(hud_attachments, "_content_digest"))
        large = self.root / "large.bin"
        payload_a = b"A" * (16 * 1024 * 1024 + 128)
        payload_b = payload_a[:-1] + b"B"
        large.write_bytes(payload_a)
        st = large.stat()
        _, (s_a,) = hud_attachments.stage_attachments_for_scope(self.attach_root, k2, [large])
        large.write_bytes(payload_b)
        # Preserve identical size and mtime_ns to defeat any metadata-only hash
        os.utime(large, ns=(st.st_atime_ns, st.st_mtime_ns))
        _, (s_b,) = hud_attachments.stage_attachments_for_scope(self.attach_root, k2, [large])
        self.assertNotEqual(s_a.name, s_b.name)
        self.assertEqual(s_b.read_bytes()[-1:], b"B")

    async def test_attachment_ledger_reject_disambiguation_and_sha256_consistency(self) -> None:
        orch = self._make_orch()
        ch = orch._channels["desktop"]
        runner = ch.get_runner("agy")
        route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "test")

        ensure_agent_identity(self.data)
        peer_dir = self.root / "peer_dir"
        peer_dir.mkdir()
        peer_id = ensure_agent_identity(peer_dir)
        upsert_peer(peer_id["instance_id"], peer_id["pubkey_hex"], "MockPeer", data_dir=self.data)
        save_relay_settings("http://127.0.0.1:18443", False, data_dir=self.data)

        old_doc = self.root / "older.pdf"
        good_doc = self.root / "allowed.pdf"
        bad_doc = self.root / "rejected.pdf"
        second_doc = self.root / "second.pdf"
        explicit_doc = self.root / "direct.pdf"
        old_doc.write_bytes(b"%PDF-1.4 older content")
        good_doc.write_bytes(b"%PDF-1.4 allowed content")
        bad_doc.write_bytes(b"%PDF-1.4 rejected content")
        second_doc.write_bytes(b"%PDF-1.4 second content")
        explicit_doc.write_bytes(b"%PDF-1.4 direct content")

        real_stage = orchestrator_execution.stage_attachments_for_scope

        def flaky_stage(root, key, files):
            if bad_doc in files:
                raise OSError("simulated disk error")
            return real_stage(root, key, files)

        with (
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(backends, "decide_route", return_value=route),
            mock.patch.object(runner, "ask", new_callable=mock.AsyncMock, return_value="test summary") as ask,
            mock.patch.object(orchestrator_execution, "stage_attachments_for_scope", side_effect=flaky_stage),
        ):
            # 1. Clean turn accepts older.pdf -> recorded in ledger
            ok, errs = [], []
            await orch._handle_submit("概括资料", ok.append, errs.append, attachments=[old_doc])
            self.assertFalse(errs)
            self.assertEqual(ask.await_count, 1)
            self.assertEqual(len(ch.recent_attachments), 1)
            self.assertEqual(ch.last_attachment_outcome["status"], "accepted")

            # 2. Next turn with [bad_doc] aborts -> bad_doc NEVER in recent_attachments,
            #    and fuzzy recall MUST NOT fall back to older.pdf!
            ask.reset_mock()
            ok.clear()
            await orch._handle_submit("概括资料", ok.append, errs.append, attachments=[bad_doc])
            self.assertFalse(errs)
            self.assertEqual(ask.await_count, 0)
            self.assertFalse(any(p == bad_doc for _, p in ch.recent_attachments))
            self.assertEqual(ch.last_attachment_outcome["status"], "aborted")
            abort_reply = await diplomat.handle_diplomatic_turn(ch, "把刚才那份文件发给MockPeer", [], data_dir=self.data)
            self.assertIn("rejected.pdf", abort_reply)
            self.assertIn("不会自动改用更早的旧文件", abort_reply)
            self.assertIsNone(ch.pending_diplomat)
            # Explicitly naming rejected.pdf also fails closed
            rej_named = await diplomat.handle_diplomatic_turn(ch, "把 rejected.pdf 发给MockPeer", [], data_dir=self.data)
            self.assertIn("未能成功接收", rej_named)
            self.assertIsNone(ch.pending_diplomat)

            # 3. Mixed batch [good_doc, bad_doc] -> only good_doc staged; fuzzy recall asks disambiguation
            ask.reset_mock()
            ok.clear()
            await orch._handle_submit("概括资料", ok.append, errs.append, attachments=[good_doc, bad_doc])
            self.assertFalse(errs)
            self.assertEqual(ask.await_count, 1)
            self.assertFalse(any(p == bad_doc for _, p in ch.recent_attachments))
            self.assertEqual(ch.last_attachment_outcome["status"], "partial")
            ambig = await diplomat.handle_diplomatic_turn(ch, "把刚才那份文件发给MockPeer", [], data_dir=self.data)
            self.assertIn("allowed.pdf", ambig)
            self.assertIn("rejected.pdf", ambig)
            self.assertIsNone(ch.pending_diplomat)

            # Explicit filename picks allowed.pdf cleanly with original display_name and verified SHA-256
            staged_msg = await diplomat.handle_diplomatic_turn(ch, "把 allowed.pdf 发给MockPeer", [], data_dir=self.data)
            self.assertIn("附件：allowed.pdf", staged_msg)
            self.assertIsNotNone(ch.pending_diplomat)
            self.assertEqual(ch.pending_diplomat["display_name"], "allowed.pdf")
            self.assertTrue(ch.pending_diplomat["file_sha256"])
            staged_good_path = ch.pending_diplomat["file_path"]
            self.assertNotEqual(staged_good_path, bad_doc)

            # Confirm-time content tamper check: mutating staged file cancels draft without sending!
            staged_good_path.write_bytes(b"%PDF-1.4 TAMPERED BYTES!!")
            with mock.patch.object(diplomat, "send_diplomatic_envelope") as send_mock:
                confirm_msg = await diplomat.handle_diplomatic_turn(ch, "发吧", [], data_dir=self.data)
            send_mock.assert_not_called()
            self.assertIn("已变化或不可用", confirm_msg)
            self.assertIsNone(ch.pending_diplomat)

            # 4. Multi-file clean batch [good_doc, second_doc] -> fuzzy recall asks disambiguation
            ask.reset_mock()
            await orch._handle_submit("对比两份", ok.append, errs.append, attachments=[good_doc, second_doc])
            self.assertEqual(ch.last_attachment_outcome["status"], "accepted")
            multi_msg = await diplomat.handle_diplomatic_turn(ch, "把刚才那份文件发给MockPeer", [], data_dir=self.data)
            self.assertIn("allowed.pdf", multi_msg)
            self.assertIn("second.pdf", multi_msg)
            self.assertIsNone(ch.pending_diplomat)

            # 5. Stage-time tamper check: mutating single accepted staged file blocks staging!
            await orch._handle_submit("看这份", ok.append, errs.append, attachments=[second_doc])
            staged_second = ch.last_attachment_outcome["accepted"][0]["staged_path"]
            staged_second.write_bytes(b"%PDF-1.4 mutated before stage")
            tamper_stage = await diplomat.handle_diplomatic_turn(ch, "把刚才那份文件发给MockPeer", [], data_dir=self.data)
            self.assertIn("版本不一致", tamper_stage)
            self.assertIsNone(ch.pending_diplomat)

            # 6. Explicit direct attachment transfer still works end-to-end
            direct_stage = await diplomat.handle_diplomatic_turn(
                ch, "发给MockPeer", [explicit_doc], data_dir=self.data,
            )
            self.assertIn("附件：direct.pdf", direct_stage)
            self.assertIsNotNone(ch.pending_diplomat)
            with mock.patch.object(diplomat, "send_diplomatic_envelope", return_value={"wecom_delivered": False}) as send_ok:
                direct_sent = await diplomat.handle_diplomatic_turn(ch, "发吧", [], data_dir=self.data)
            send_ok.assert_called_once()
            self.assertIn("已通过加密专线发往", direct_sent)
            self.assertIsNone(ch.pending_diplomat)

    async def test_p0_3_capability_gated_streaming_blocks_cli_and_streams_pure_http_teaching(self) -> None:
        orch = self._make_orch()
        ch = orch._channels["desktop"]
        agy = ch.get_runner("agy")
        codex = ch.get_runner("codex")
        domestic = ch.get_runner("domestic")
        watergate = ch.get_runner("watergate")
        custom = ch.get_runner("custom:sample")

        # 1. Capability gate: executable CLI agents NEVER allow prose preview; HTTP runners do (tool-gated on wire)
        self.assertFalse(orchestrator_execution.runner_allows_prose_preview(agy))
        self.assertFalse(orchestrator_execution.runner_allows_prose_preview(codex))
        self.assertFalse(orchestrator_execution.runner_allows_prose_preview(watergate))
        self.assertTrue(orchestrator_execution.runner_allows_prose_preview(domestic))
        self.assertTrue(orchestrator_execution.runner_allows_prose_preview(custom))

        # 2. Executable AgyRunner NEVER leaks speculative prose before tool completion,
        #    while still emitting truthful phase progress via on_progress.
        agy_route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "test")
        for prompt, receipt in (
            ("下一步点哪里", "申请提交成功。"),
            ("怎么知道对方收到没有", "对方已经收到了。"),
            ("那件事办了吗", "消息发好了。"),
            ("接着做", "消息发好了。"),
            ("帮我解释一下什么是 Git", "Git 已帮你安装完成。"),
        ):
            with self.subTest(cli_prompt=prompt):
                ch.last_turn_had_action = False
                emitted: list[str] = []
                progress_hints: list[str] = []

                async def fake_agy_ask(*_a, on_progress=None, **_kw):
                    self.assertIsNone(PREVIEW.get())
                    if on_progress:
                        on_progress("正在查看附件…")
                    return "正在核实。"

                with (
                    mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
                    mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                    mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
                    mock.patch.object(orch, "_emit_progress", side_effect=progress_hints.append),
                    mock.patch.object(agy, "ask", new=fake_agy_ask),
                ):
                    await orch._execute_with_fallback(
                        ch, prompt, agy_route, [], [], [], "", on_partial=emitted.append, user_text=prompt,
                    )
                self.assertEqual(emitted, [], prompt)
                self.assertEqual(progress_hints, ["正在查看附件…"], prompt)

        # 3. Positive streaming proof with only the read-only discovery manual:
        #    ordinary teaching prompts MUST stream progressive preview before [DONE]!
        dom_route = router.RouteDecision("domestic", "deepseek-chat", "medium", "DeepSeek", "test")
        teaching_prompts = (
            "帮我解释一下什么是 Git",
            "能带我走一遍 GitHub 注册流程吗",
            "带我了解下GitHub怎么注册，用三句话讲清楚",
            "为什么天空是蓝色的？",
        )
        for prompt in teaching_prompts:
            with self.subTest(http_teaching=prompt):
                ch.last_turn_had_action = False
                previewed = threading.Event()
                emitted: list[str] = []

                class PausedStream(BytesIO):
                    def readline(self):
                        line = super().readline()
                        if line == b"data: [DONE]\n" and not previewed.wait(2):
                            raise TimeoutError("HTTP teaching turn did not emit progressive preview before DONE")
                        return line

                def on_partial(txt: str) -> None:
                    emitted.append(txt)
                    if txt:
                        previewed.set()

                payload_stream = PausedStream(
                    chat_delta(content="第一步先理解概念。")
                    + chat_delta(content="第二步再动手练习。")
                    + b"data: [DONE]\n"
                )
                with (
                    mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
                    mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
                    mock.patch.object(runners, "get_setting", side_effect=lambda *a, **kw: "https://example.invalid/v1" if "default" in kw else "fixture-key"),
                    mock.patch.object(runners.urllib.request, "urlopen", return_value=payload_stream) as urlopen_mock,
                ):
                    reply, _ = await orch._execute_with_fallback(
                        ch, prompt, dom_route, [], [], [], "", on_partial=on_partial, user_text=prompt,
                    )
                sent_body = json.loads(urlopen_mock.call_args.args[0].data)
                self.assertTrue(sent_body.get("stream"), sent_body)
                self.assertEqual([tool["function"]["name"] for tool in sent_body["tools"]], ["work_manual"])
                self.assertTrue(emitted and "第一步先理解概念。" in emitted[0], emitted)
                self.assertEqual(reply, "第一步先理解概念。第二步再动手练习。")

        # 4. Non-explanation / action HTTP prompts keep non-streaming transport (tools attached, zero preview)
        for non_teaching in ("添加待办 Fixture", "那件事办了吗", "下一步点哪里"):
            with self.subTest(http_non_teaching=non_teaching):
                ch.last_turn_had_action = False
                emitted_non: list[str] = []
                resp_json = BytesIO(b'{"choices":[{"message":{"content":"plain reply"}}]}')
                with (
                    mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
                    mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
                    mock.patch.object(runners, "get_setting", side_effect=lambda *a, **kw: "https://example.invalid/v1" if "default" in kw else "fixture-key"),
                    mock.patch.object(runners.urllib.request, "urlopen", return_value=resp_json) as urlopen_mock,
                ):
                    await orch._execute_with_fallback(
                        ch, non_teaching, dom_route, [], [], [], "", on_partial=emitted_non.append, user_text=non_teaching,
                    )
                sent_body = json.loads(urlopen_mock.call_args.args[0].data)
                self.assertNotIn("stream", sent_body)
                self.assertEqual(emitted_non, [])

        # 5. Previous action turn suppresses preview on the next teaching turn and resets cleanly
        ch.last_turn_had_action = True
        emitted_after_action: list[str] = []
        resp_after = BytesIO(json.dumps({"choices": [{"message": {"content": "短波散射更强。"}}]}).encode("utf-8"))
        with (
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(runners, "get_setting", side_effect=lambda *a, **kw: "https://example.invalid/v1" if "default" in kw else "fixture-key"),
            mock.patch.object(runners.urllib.request, "urlopen", return_value=resp_after) as urlopen_mock,
        ):
            await orch._execute_with_fallback(
                ch, "为什么天空是蓝色的？", dom_route, [], [], [], "",
                on_partial=emitted_after_action.append, user_text="为什么天空是蓝色的？",
            )
        self.assertEqual(emitted_after_action, [])
        self.assertNotIn("stream", json.loads(urlopen_mock.call_args.args[0].data))
        self.assertFalse(ch.last_turn_had_action)

    async def test_p1_4_background_scheduled_plan_checks_game_guard(self) -> None:
        orch = self._make_orch()
        agy_route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Neon·H", "test")

        # 4a. Game active -> checked, agy is never spawned, game_checked is NOT passed as True to bypass guard
        dom_called: list[str] = []

        async def dom_ask(_self, prompt, route, *a, **kw):
            dom_called.append(route.provider)
            return "静音回复"

        done = threading.Event()
        out: list[tuple[str, str]] = []
        with (
            mock.patch.object(backends, "resolve_configured_slot_route", return_value=None),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(True, "league of legends.exe")) as gg,
            mock.patch.object(backends, "decide_route", return_value=agy_route),
            mock.patch.object(backends, "_snapshot_core_files", return_value={}),
            mock.patch.object(backends, "_detect_and_revert_core_changes", return_value=[]),
            mock.patch.object(backends, "is_skill_lit", return_value=True),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(backends, "append_blackbox"),
            mock.patch.object(runners.AgyRunner, "ask", new=mock.AsyncMock(side_effect=AssertionError("agy must not run"))) as agy_ask,
            mock.patch.object(runners.DomesticOpenAIRunner, "ask", new=dom_ask),
        ):
            orch.submit(
                "生成一期训练",
                lambda t: (out.append(("done", t)), done.set()),
                lambda e: (out.append(("err", e)), done.set()),
                channel="mobile",
                background_plan=True,
            )
            self.assertTrue(done.wait(5))
        self.assertGreaterEqual(gg.call_count, 1)
        agy_ask.assert_not_awaited()
        self.assertEqual(dom_called, ["domestic"])
        self.assertEqual(out[0][0], "done")

        # 4b. Even if _build_execution_chain forces agy while game_active=True, game_checked=False is passed (no bypass)
        ch = orch._channels["mobile"]
        agy_runner = ch.get_runner("agy")
        seen_flag: list[bool] = []

        async def agy_guard_check(*_a, **kw):
            seen_flag.append(bool(kw.get("game_checked")))
            raise backends.GameGuardActiveError("blocked")

        with (
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(True, "league of legends.exe")),
            mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(backends, "is_skill_lit", return_value=True),
            mock.patch.object(backends, "append_blackbox"),
            mock.patch.object(orch, "_build_execution_chain", return_value=(agy_route,)),
            mock.patch.object(agy_runner, "ask", new=agy_guard_check),
        ):
            with self.assertRaises(RuntimeError):
                await orch._execute_with_fallback(ch, "plan", agy_route, [], [], [], "", owner_scope="bg")
        self.assertEqual(seen_flag, [False])

        # 4c. Game inactive -> exactly 1 check and agy runs normally with game_checked=True
        done2 = threading.Event()
        out2: list[tuple[str, str]] = []
        seen_ok_flag: list[bool] = []

        async def agy_ok(*_a, **kw):
            seen_ok_flag.append(bool(kw.get("game_checked")))
            return "正常回复"

        with (
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")) as gg_ok,
            mock.patch.object(backends, "decide_route", return_value=agy_route),
            mock.patch.object(backends, "_snapshot_core_files", return_value={}),
            mock.patch.object(backends, "_detect_and_revert_core_changes", return_value=[]),
            mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(backends, "is_skill_lit", return_value=True),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(backends, "append_blackbox"),
            mock.patch.object(runners.AgyRunner, "ask", new=agy_ok),
        ):
            orch.submit(
                "生成一期训练",
                lambda t: (out2.append(("done", t)), done2.set()),
                lambda e: (out2.append(("err", e)), done2.set()),
                channel="mobile",
                background_plan=True,
            )
            self.assertTrue(done2.wait(5))
        self.assertEqual(gg_ok.call_count, 1)
        self.assertEqual(seen_ok_flag, [True])
        self.assertEqual(out2[0][0], "done")

    async def test_new_send_intent_revokes_previous_preview_across_text_and_tool_confirm(self) -> None:
        from app import diplomat_orchestrator as diplomat
        from app import orchestrator_execution as orch_exec

        orch = self._make_orch()
        ch = orch._channels["desktop"]
        route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Test", "test")
        a_pdf = self.root / "A.pdf"
        b_pdf = self.root / "B.pdf"
        a_pdf.write_bytes(b"synthetic A")
        b_pdf.write_bytes(b"synthetic B")
        peer_a = dict(agent_name="MockPeer", short_id="test", instance_id="peer-a", pubkey_hex="pub-a")
        peer_b = dict(agent_name="OtherPeer", short_id="other", instance_id="peer-b", pubkey_hex="pub-b")

        async def submit(msg: str, files=()) -> str:
            ok, errs = [], []
            await orch._handle_submit(msg, ok.append, errs.append, attachments=list(files))
            self.assertFalse(errs, errs)
            return str(ok[0])

        with (
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(backends, "decide_route", return_value=route),
            mock.patch.object(ch.get_runner("agy"), "ask", new_callable=mock.AsyncMock, return_value="summary"),
            mock.patch.object(diplomat, "_is_self_target", return_value=False),
            mock.patch.object(diplomat, "_match_known_peer_prefix", return_value=(peer_a, "")),
            mock.patch.object(diplomat, "resolve_peer_by_name", return_value=peer_a),
            mock.patch.object(diplomat, "PeerRelayClient"),
            mock.patch.object(diplomat, "make_diplomatic_envelope", side_effect=lambda *a, **kw: dict(attachment=kw.get("attachment"))),
            mock.patch.object(diplomat, "send_diplomatic_envelope", return_value={"wecom_delivered": False}) as send_mock,
        ):
            # 1. Stage A.pdf -> MockPeer, do not confirm; then B.pdf fails staging;
            #    new send intent -> OtherPeer fails -> short "发吧" AND tool [PEER_CONFIRM] MUST NOT send A.pdf.
            self.assertIn("A.pdf", await submit("发给MockPeer", [a_pdf]))
            stale_draft = dict(ch.pending_diplomat)
            with mock.patch.object(orch_exec, "stage_attachments_for_scope", side_effect=OSError("disk fail")):
                self.assertIn("中止", await submit("概括资料", [b_pdf]))
            with mock.patch.object(diplomat, "_match_known_peer_prefix", return_value=(peer_b, "")):
                self.assertIn("未能成功接收", await submit("把刚才那份文件发给OtherPeer"))
            self.assertIsNone(ch.pending_diplomat)
            await submit("发吧")
            self.assertFalse(send_mock.called)
            # Even if stale_draft were re-bound directly, preview_id mismatch blocks tool confirmation too
            ch.pending_diplomat = stale_draft
            tool_res = diplomat.finish_peer_tool_proposal(ch, "[PEER_CONFIRM]", data_dir=self.data)
            self.assertIn("失效", tool_res or "")
            self.assertFalse(send_mock.called)

            # 2. Same recipient failed replacement & unknown recipient both revoke old draft
            self.assertIn("A.pdf", await submit("发给MockPeer", [a_pdf]))
            self.assertIn("未能成功接收", await submit("把刚才那份文件发给MockPeer"))
            self.assertIsNone(ch.pending_diplomat)
            self.assertIn("A.pdf", await submit("发给MockPeer", [a_pdf]))
            with (
                mock.patch.object(diplomat, "_match_known_peer_prefix", return_value=(None, "")),
                mock.patch.object(diplomat, "_require_peer", side_effect=ValueError("没有找到这位管家。")),
            ):
                self.assertIn("没有找到这位管家", await submit("发给UnknownPeer"))
            self.assertIsNone(ch.pending_diplomat)

            # 3. Failed stage_peer_delivery (LLM tool path) also revokes old preview
            self.assertIn("A.pdf", await submit("发给MockPeer", [a_pdf]))
            with mock.patch.object(diplomat, "_require_peer", side_effect=ValueError("没有找到这位管家。")):
                err_txt = diplomat.stage_peer_delivery(ch, "GhostPeer", "hi", data_dir=self.data)
            self.assertIn("暂未备好待发件", err_txt)
            self.assertIsNone(ch.pending_diplomat)
            self.assertIn("没有待确认", diplomat.confirm_pending_diplomat_sync(ch, data_dir=self.data))
            self.assertFalse(send_mock.called)

            # 4. Positive control: fresh preview + confirm sends exactly once (no double send on repeat)
            self.assertIn("A.pdf", await submit("发给MockPeer", [a_pdf]))
            await submit("发吧")
            send_mock.assert_called_once()
            self.assertEqual(send_mock.call_args.args[0]["attachment"]["filename"], "A.pdf")
            await submit("发吧")
            send_mock.assert_called_once()

    async def test_image_request_never_falls_back_to_pdf_on_current_or_legacy_session(self) -> None:
        from app import diplomat_orchestrator as diplomat

        orch = self._make_orch()
        ch = orch._channels["desktop"]
        route = router.RouteDecision("agy", "Gemini Neon (High)", "high", "Test", "test")
        a_pdf = self.root / "A.pdf"
        a_pdf.write_bytes(b"synthetic A")
        peer = dict(agent_name="MockPeer", short_id="test", instance_id="peer-a", pubkey_hex="pub-a")

        async def submit(msg: str, files=()) -> str:
            ok, errs = [], []
            await orch._handle_submit(msg, ok.append, errs.append, attachments=list(files))
            self.assertFalse(errs, errs)
            return str(ok[0])

        with (
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
            mock.patch.object(backends, "decide_route", return_value=route),
            mock.patch.object(ch.get_runner("agy"), "ask", new_callable=mock.AsyncMock, return_value="summary"),
            mock.patch.object(diplomat, "_is_self_target", return_value=False),
            mock.patch.object(diplomat, "_match_known_peer_prefix", return_value=(peer, "")),
            mock.patch.object(diplomat, "PeerRelayClient"),
            mock.patch.object(diplomat, "make_diplomatic_envelope", side_effect=lambda *a, **kw: dict(attachment=kw.get("attachment"))),
        ):
            # Current-batch outcome path (PDF only -> image request MUST NOT stage PDF)
            await submit("概括资料", [a_pdf])
            reply = await submit("把刚才那张截图发给MockPeer")
            self.assertIsNone(ch.pending_diplomat, reply)
            self.assertIn("没有图片", reply)
            self.assertIn("A.pdf", reply)

            # Legacy compatibility path (last_attachment_outcome is None, only PDF in recent_attachments)
            ch.last_attachment_outcome = None
            ch.recent_attachments = [(time.monotonic(), a_pdf)]
            reply_legacy = await submit("把刚才那张截图发给MockPeer")
            self.assertIsNone(ch.pending_diplomat, reply_legacy)
            self.assertIn("没有图片", reply_legacy)


if __name__ == "__main__":
    unittest.main()
