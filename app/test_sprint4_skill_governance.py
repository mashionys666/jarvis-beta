"""Offline checks for skill isolation, admissions, and retention."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core import proc as jarvis_proc
from core import paths, skill_governance as skills
from scripts import skill_forge


def _competing_approval(data_dir: Path, item: dict) -> str:
    try:
        return skills.decide_skill_proposal(
            item["id"], "approve", expected_sha256=item["content_sha256"], data_dir=data_dir,
        )["status"]
    except skills.SkillBudgetError:
        return "over-budget"


class SkillSandbox:
    def setUp(self) -> None:
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.top = Path(sandbox.name).resolve()
        self.data = self.top / "data"
        self.env = self.data / "fixture.env"
        self.workshop = self.top / "engine"
        self.enterContext(mock.patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.top / "profile" / "AppData" / "Local"),
            "JARVIS_TEST_MODE": "1",
            "JARVIS_DATA_DIR": str(self.data),
            "JARVIS_ENV_FILE": str(self.env),
            "JARVIS_BUTLER_RUNTIME_DIR": "",
        }))
        self.enterContext(mock.patch.object(skills, "ROOT_DIR", self.workshop))

    def _mount_fixture(self, slug: str, desc: str, scope="runtime", flags="", body="Fixture.", *, data_dir=None) -> Path:
        root, _ = skills.skill_roots(scope, data_dir or self.data)
        target = skills.skill_target(root, slug)
        target.parent.mkdir(parents=True, exist_ok=True)
        content = f"---\nname: {slug}\ndescription: {json.dumps(desc, ensure_ascii=False)}\n{flags}---\n\n{body}\n"
        target.write_text(content, encoding="utf-8", newline="\n")
        return target

    @staticmethod
    def _budget_desc(prefix: str) -> str:
        return " ".join(f"{prefix}action{i:02d}" for i in range(10))

    def _fill_index(self, scope: str) -> int:
        remaining = skills.SCOPE_BUDGETS[scope]
        index = 0
        while True:
            slug = f"budget-{index:02d}"
            desc = self._budget_desc(f"{index:02d}")
            tokens = skills.estimate_skill_index_tokens(slug, desc)
            self.assertLessEqual(tokens, 60)
            if tokens > remaining:
                return remaining
            self._mount_fixture(slug, desc, scope=scope)
            index += 1
            remaining -= tokens


class TestSkillGovernance(SkillSandbox, unittest.TestCase):
    def test_runtime_has_its_own_git_boundary(self) -> None:
        parent = self.top / "with-dotfiles"
        parent.mkdir()
        git = shutil.which("git")
        # On Windows patch.dict can drop empty values from the native process
        # environment while retaining them in os.environ. Pass all Git settings
        # intact to both children, including empty GIT_CONFIG_VALUE_n entries.
        env = os.environ.copy()
        if git:
            jarvis_proc.run([git, "init", "--quiet", str(parent)], check=True, capture_output=True, env=env)
        data = parent / "fixture"
        runtime = skills.ensure_butler_runtime_isolated(data)
        self.assertEqual(runtime, (data / "butler_runtime").resolve())
        self.assertFalse(runtime.is_relative_to(paths.ROOT_DIR.resolve()))
        self.assertTrue((runtime / ".agents" / "skills").is_dir())
        self.assertEqual((runtime / ".git" / "HEAD").read_text(encoding="utf-8"), "ref: refs/heads/main\n")
        self.assertEqual((runtime / ".git" / "config").read_text(encoding="utf-8"), "[core]\n\trepositoryformatversion = 0\n")
        self.assertTrue((runtime / ".git" / "refs" / "heads").is_dir())
        self.assertEqual(skills.ensure_butler_runtime_isolated(data), runtime)
        if git:
            top = jarvis_proc.check_output([git, "-C", str(runtime), "rev-parse", "--show-toplevel"],
                                           encoding="utf-8", env=env)
            self.assertEqual(Path(top.strip()).resolve(), runtime)
        with mock.patch.dict(os.environ, {"JARVIS_BUTLER_RUNTIME_DIR": str(paths.ROOT_DIR / "inside-repo")}):
            with self.assertRaises(ValueError):
                skills.ensure_butler_runtime_isolated()

    def test_scope_follows_original_target_and_attachments(self) -> None:
        from app.runners import resolve_agy_execution_cwd

        runtime = paths.get_butler_runtime_dir()
        root = paths.ROOT_DIR.resolve()
        daily = (
            "帮我调一下游戏画质", "整理这些论文参考文献", "把微信对话写成会议纪要",
            f'请总结外部项目的 "{self.top / "project" / "core" / "driver.py"}"',
            '帮我解释这份日志\n~~~log\nFile "core/paths.py", line 1\n~~~',
        )
        for prompt in daily:
            with self.subTest(prompt=prompt):
                self.assertEqual(resolve_agy_execution_cwd(prompt), runtime)
        for prompt in ("维护 Jarvis_OS", "检查 AGENTS.md", "改 app/runners.py", "更新 core/paths.py",
                       "review scripts/skill_forge.py", "修复 jarvis_ctl"):
            with self.subTest(prompt=prompt):
                self.assertEqual(resolve_agy_execution_cwd(prompt), runtime)
        self.assertEqual(resolve_agy_execution_cwd("看一下附件", attachments=[self.top / "report.docx"]), runtime)
        self.assertEqual(resolve_agy_execution_cwd("看一下附件", attachments=[root / "core" / "paths.py"]), runtime)
        self.assertEqual(resolve_agy_execution_cwd("看一下附件", attachments=[root / "dashboard" / "TODAY.md"]), runtime)
        self.assertEqual(resolve_agy_execution_cwd("看一下附件", attachments=[root / "app" / ".attachments" / "upload.docx"]), runtime)

    def test_folded_yaml_and_text_budgets(self) -> None:
        slug = "folded-skill"
        folded = "\ufeff---\r\nname: folded-skill\r\ndescription: >-\r\n  " + "测试" * 16 + "\r\n  " + "报告" * 16
        folded += "\r\n---\r\n\r\n本文正文。\r\n"
        with self.assertRaisesRegex(skills.SkillBudgetError, "60 tokens"):
            skills.propose_skill(slug, "", folded, data_dir=self.data)
        literal = "---\nname: folded-skill\ndescription: |\n  Analyze \"roster\"\n  Match attendance\n---\n\nSteps."
        item = skills.propose_skill(slug, "", literal, data_dir=self.data)
        self.assertEqual(item["estimated_tokens"], skills.estimate_skill_index_tokens(slug, 'Analyze "roster" Match attendance'))
        with self.assertRaisesRegex(skills.SkillBudgetError, "120"):
            skills.propose_skill("long-body", "Review logistics", "step\n" * 121, data_dir=self.data)
        with self.assertRaisesRegex(skills.SkillBudgetError, "180"):
            skills.propose_skill("long-description", "x" * 181, "Fixture.", data_dir=self.data)
        with self.assertRaisesRegex(ValueError, "未知或重复字段"):
            skills.propose_skill("unsafe-metadata", "", "---\nname: unsafe-metadata\ndescription: Safe description\n"
                                 "allowed-tools: Bash\n---\nFixture.", data_dir=self.data)
        self._mount_fixture("legacy-protected", "Inventory serial numbers", flags="protected: true\n", body="step\n" * 121)
        self.assertEqual(skills.audit_skills("runtime", data_dir=self.data)["runtime"]["violations"], [])

    def test_both_scope_index_caps(self) -> None:
        for scope in ("runtime", "workshop"):
            with self.subTest(scope=scope):
                remaining = self._fill_index(scope)
                actual = skills.audit_skills(scope, data_dir=self.data)[scope]
                budget = skills.SCOPE_BUDGETS[scope]
                self.assertEqual(actual["total_tokens"], budget - remaining)
                self.assertFalse(actual["violations"])
                with self.assertRaisesRegex(skills.SkillBudgetError, f"/{budget} tokens"):
                    skills.propose_skill("budget-zz", self._budget_desc("zz"), "Fixture.", scope=scope, data_dir=self.data)

    def test_english_and_cjk_trigger_overlap(self) -> None:
        cases = (
            ("ledger-core", "reconcile vendor invoice receipt accounting balances", "invoice-helper",
             "Reconcile vendor invoice receipt accounting balances"),
            ("photo-base", "批量整理相册备份归档", "album-tool", "批量整理相册备份归档流程"),
        )
        for base, desc, proposed, proposed_desc in cases:
            with self.subTest(slug=base):
                self._mount_fixture(base, desc)
                with self.assertRaisesRegex(skills.SkillOverlapError, f"--patch-pitfall {base}"):
                    skills.propose_skill(proposed, proposed_desc, "Fixture.", data_dir=self.data)
        with self.assertRaisesRegex(ValueError, "触发词"):
            skills.propose_skill("the", "and with", "Fixture.", data_dir=self.data)

    def test_slug_and_reparse_points_are_rejected(self) -> None:
        for slug in ("CON", "con", "aux", "com5", "lpt9", "../evil", "bad\\slug", "xx", "good\n"):
            with self.subTest(slug=slug), self.assertRaises(ValueError):
                skills.propose_skill(slug, "Archive duplicate records", "Fixture.", data_dir=self.data)
        root, _ = skills.skill_roots("runtime", self.data)
        root.mkdir(parents=True)
        outside = self.top / "untouched"
        outside.mkdir()
        link = root / "bad-target"
        if sys.platform == "win32":
            jarvis_proc.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "reparse|Symlink"):
            skills.propose_skill("bad-target", "Open documents", "Fixture.", data_dir=self.data)
        self.assertFalse((outside / "SKILL.md").exists())

    def test_proposal_requires_matching_preview_and_rechecks_disk(self) -> None:
        candidate = skills.propose_skill("report-summary", "Summarize daily progress logs", "Fixture.", data_dir=self.data)
        target = skills.skill_target(skills.skill_roots("runtime", self.data)[0], candidate["slug"])
        self.assertFalse(target.exists())
        self.assertEqual(candidate["rev"], 1)
        with self.assertRaises(skills.SkillProposalConflictError):
            skills.decide_skill_proposal(candidate["id"], "approve", expected_sha256="0" * 64, data_dir=self.data)
        queue = self.data / "logs" / "skill_proposals.json"
        tampered = dict(candidate, content=candidate["content"] + "Changed after review.\n")
        queue.write_text(json.dumps([tampered]), encoding="utf-8")
        with self.assertRaises(skills.SkillProposalConflictError):
            skills.decide_skill_proposal(candidate["id"], "approve", expected_sha256=candidate["content_sha256"], data_dir=self.data)
        queue.write_text(json.dumps([dict(candidate, scope="workshop")]), encoding="utf-8")
        with self.assertRaises(skills.SkillProposalConflictError):
            skills.decide_skill_proposal(candidate["id"], "approve", expected_sha256=candidate["content_sha256"], data_dir=self.data)
        queue.write_text(json.dumps([candidate]), encoding="utf-8")
        approved = skills.decide_skill_proposal(candidate["id"], "approve", expected_sha256=candidate["content_sha256"],
                                               data_dir=self.data)
        self.assertEqual((approved["status"], approved["rev"]), ("approved", 2))
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), candidate["content_sha256"])
        self.assertEqual([path.name for path in target.parent.iterdir()], ["SKILL.md"])

    def test_approval_recovers_from_store_write_failure(self) -> None:
        item = skills.propose_skill("round-dimensions", "Round dimensions consistently", "Fixture.", data_dir=self.data)
        target = skills.skill_target(skills.skill_roots("runtime", self.data)[0], item["slug"])
        with mock.patch.object(skills, "write_json", side_effect=OSError("fixture write failure")):
            with self.assertRaises(OSError):
                skills.decide_skill_proposal(item["id"], "approve", expected_sha256=item["content_sha256"], data_dir=self.data)
        self.assertFalse(target.exists())
        self.assertEqual(skills.list_skill_proposals(data_dir=self.data)[0]["status"], "pending")
        self.assertEqual(skills.decide_skill_proposal(item["id"], "approve", expected_sha256=item["content_sha256"],
                                                      data_dir=self.data)["status"], "approved")

    def test_local_cli_approval_uses_the_running_instance(self) -> None:
        from jarvis_ctl import main

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["skills", "--propose", "overnight-report", "--desc", "Compile overnight jobs", "--body", "Fixture."]), 0)
        proposal = json.loads(output.getvalue())
        target = skills.skill_target(skills.skill_roots("runtime")[0], proposal["slug"])
        self.assertFalse(target.exists())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["skills", "--approve", proposal["id"]]), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "approved")
        self.assertEqual(target.read_text(encoding="utf-8"), proposal["content"])

    def test_competing_approvals_serialize_the_scope_budget(self) -> None:
        first, second = [
            skills.propose_skill(f"budget-{prefix}", self._budget_desc(prefix), "Fixture.", data_dir=self.data)
            for prefix in ("xx", "yy")
        ]
        remaining = self._fill_index("runtime")
        last_seed = sorted(skills.skill_roots("runtime", self.data)[0].glob("budget-*/SKILL.md"))[-1]
        remaining += skills.estimate_skill_index_tokens(last_seed.parent.name, self._budget_desc(last_seed.parent.name[-2:]))
        last_seed.unlink()
        last_seed.parent.rmdir()
        self.assertGreaterEqual(remaining, first["estimated_tokens"])
        self.assertLess(remaining, first["estimated_tokens"] + second["estimated_tokens"])
        with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context("spawn")) as pool:
            jobs = [pool.submit(_competing_approval, self.data, item) for item in (first, second)]
            statuses = [job.result(timeout=15) for job in jobs]
        self.assertCountEqual(statuses, ["approved", "over-budget"])
        self.assertCountEqual([item["status"] for item in skills.list_skill_proposals(data_dir=self.data)], ["pending", "approved"])

    def test_stale_zero_hit_skills_are_preserved_in_archive(self) -> None:
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=70)).timestamp()
        runtime, archive = skills.skill_roots("runtime", self.data)
        stale = self._mount_fixture("stale-packing", "Bundle presentation layouts")
        stale_data = stale.read_bytes()
        helper = stale.parent / "reference.txt"
        helper.write_text("Retained resource.", encoding="utf-8")
        protected = self._mount_fixture("protected-transport", "Compare shipment delays", flags="protected: true\n")
        exempt = self._mount_fixture("exempt-inventory", "Rotate warehouse inventory", flags="archive_exempt: true\n")
        hit = self._mount_fixture("used-recipes", "Sort cookbooks alphabetically")
        young = self._mount_fixture("recent-handwriting", "Extract handwritten notes")
        for path in (stale, protected, exempt, hit):
            os.utime(path, (old, old))
        skills.record_skill_hit(hit.parent.name, data_dir=self.data)
        skills.record_skill_hit(hit.parent.name, data_dir=self.data)
        last_hash = skills.compute_scope_skill_index_hash(runtime.parent.parent)
        self.assertEqual(skills.archive_stale_skills(scope="runtime", now_utc=now, data_dir=self.data), ["stale-packing"])
        self.assertFalse(stale.parent.exists())
        self.assertFalse(archive.is_relative_to(runtime))
        self.assertEqual(next(archive.glob("stale-packing/*.SKILL.md")).read_bytes(), stale_data)
        self.assertEqual(next(archive.glob("stale-packing/*.resources/reference.txt")).read_text(encoding="utf-8"),
                         "Retained resource.")
        self.assertTrue(all(path.is_file() for path in (protected, exempt, hit, young)))
        self.assertNotEqual(skills.compute_scope_skill_index_hash(runtime.parent.parent), last_hash)
        ledger = json.loads((self.data / "logs" / "skill_usage.json").read_text(encoding="utf-8"))
        self.assertEqual(ledger["runtime"]["used-recipes"]["hit_count"], 2)
        self.assertTrue(skills.check_skill_overlap("stale-packing", "Bundle presentation layouts", data_dir=self.data))
        self.assertTrue(skills.check_skill_overlap("layout-bundle", "Bundle presentation layouts", data_dir=self.data))

    def test_live_workshop_audits_cleanly(self) -> None:
        with mock.patch.object(skills, "ROOT_DIR", paths.ROOT_DIR):
            report = skills.audit_skills("workshop")["workshop"]
        self.assertEqual(report["skills"], 5)
        self.assertEqual(report["violations"], [])
        self.assertLess(report["total_tokens"], 300)

    def test_memory_guard_runs_automatic_skill_maintenance(self) -> None:
        from scripts import memory_guard

        target = self._mount_fixture("old-speaker-notes", "Rehearse public presentation")
        default_runtime, _ = skills.skill_roots("runtime")
        self.assertEqual(default_runtime, skills.skill_roots("runtime", self.data)[0])
        other_root = self.top / "other-instance"
        with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(other_root),
                                          "JARVIS_BUTLER_RUNTIME_DIR": str(paths.get_butler_runtime_dir(self.data))}):
            old = (datetime.now(timezone.utc) - timedelta(days=61)).timestamp()
            os.utime(target, (old, old))
            with (
                mock.patch.object(memory_guard, "_refresh_vault_index", return_value=({}, {})),
                mock.patch.object(memory_guard, "trim_blackbox", return_value={}),
                mock.patch("scripts.memory_index.sync_index"),
            ):
                result = memory_guard.run_memory_guard()
        self.assertIn("old-speaker-notes", result["archived_skills"])
        self.assertEqual(result["skill_audit"]["runtime"]["violations"], [])
        self.assertFalse(target.exists())
        self.assertFalse(paths.get_butler_runtime_dir(other_root).exists())
        self.assertFalse((Path(os.environ["LOCALAPPDATA"]) / "JarvisOS" / "butler_runtime").exists())


class TestAgyScopeFencing(SkillSandbox, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from app import agy_warm_pool, backends, router, runners

        self.runner = runners.AgyRunner(enable_warm_pool_in_test=True)
        self.route = router.RouteDecision("agy", "fixture-model", "low", "Fixture", "unit test")
        self.enterContext(mock.patch.object(runners, "ROOT_DIR", self.workshop))
        self.enterContext(mock.patch.object(agy_warm_pool, "WinJobProcessGuard"))
        self.enterContext(mock.patch.multiple(
            backends, _find_agy_exe=mock.Mock(return_value="agy.exe"),
            _runtime_identity_note=mock.Mock(return_value=""),
            _resolve_active_ring0_guard=mock.Mock(return_value=None),
            resolve_working_proxy_env=mock.Mock(return_value={}),
            build_sanitized_agent_env=mock.Mock(return_value={}),
            build_cold_start_prompt=mock.Mock(side_effect=lambda prompt, **_: f"cold {prompt}"),
            build_continuation_prompt=mock.Mock(side_effect=lambda prompt, **_: f"warm {prompt}"),
            append_blackbox=mock.Mock(),
        ))
        self.backend = backends
        self.spawn = self.enterContext(mock.patch.object(agy_warm_pool.asyncio, "create_subprocess_exec", side_effect=self._spawn))
        self.processes = []
        self.addAsyncCleanup(self.runner.destroy, "fixture cleanup")

    async def _spawn(self, *args, **_kwargs):
        if "--conversation" in args:
            session_id = str(args[args.index("--conversation") + 1])
        else:
            session_id = f"fixture-{len(self.processes)}"
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        exited = asyncio.Event()

        def write(_chunk):
            event = {"event": "result", "result": {"status": "SUCCESS", "response": session_id}}
            stdout.feed_data(json.dumps(event).encode("utf-8") + b"\n")

        def kill():
            process.returncode = -1
            stdout.feed_eof()
            stderr.feed_eof()
            exited.set()

        process = SimpleNamespace(pid=9001, stdout=stdout, stderr=stderr, returncode=None,
                                  stdin=SimpleNamespace(write=write, drain=mock.AsyncMock(), close=mock.Mock()),
                                  kill=kill, wait=exited.wait)
        self.processes.append(process)
        stdout.feed_data(json.dumps({"event": "init", "conversation_id": session_id}).encode("utf-8") + b"\n")
        return process

    async def test_multi_capacity_warm_pool_keys_include_scope_dirs_and_current_hash(self) -> None:
        from app.agy_warm_pool import AgyWarmPool

        self.runner._warm_pool = AgyWarmPool(capacity=2, idle_seconds=180.0)
        runtime = skills.ensure_butler_runtime_isolated()
        self.workshop.mkdir()
        for name in ("memory", "dashboard"):
            (self.data / name).mkdir(parents=True, exist_ok=True)
        report = self.top / "external" / "report.txt"
        report.parent.mkdir()
        report.write_text("Example.", encoding="utf-8")

        async def ask(user_text, expected):
            answer = await self.runner.ask(
                "Expanded context includes AGENTS.md\n" + user_text, self.route, [], [],
                attachments=[report], scope_prompt=user_text,
            )
            self.assertEqual(answer, expected)

        self.assertEqual(skills.compute_scope_skill_index_hash(runtime), skills.compute_scope_skill_index_hash(self.workshop))
        await ask("准备复习笔记", "fixture-0")
        await ask("改 app/runners.py", "fixture-1")
        await ask("总结这份报告", "fixture-0")
        self.assertEqual([Path(call.kwargs["cwd"]) for call in self.spawn.call_args_list], [runtime, runtime])
        cli = self.spawn.call_args.args
        actual_dirs = [Path(cli[i + 1]) for i, arg in enumerate(cli) if arg == "--add-dir"]
        self.assertEqual(actual_dirs, sorted(set(actual_dirs), key=str))
        self.assertTrue(all(path.is_absolute() for path in actual_dirs))
        self.assertTrue({self.data / "memory", self.data / "dashboard", report.parent, self.workshop}.issubset(actual_dirs))

        proposal = skills.propose_skill("mail-digest", "Summarize inbound correspondence", "Group by sender.")
        skills.decide_skill_proposal(proposal["id"], "approve", expected_sha256=proposal["content_sha256"])
        await ask("重新整理报告", "fixture-2")
        root, _ = skills.skill_roots("runtime")
        skill_forge.patch_pitfall("mail-digest", "Preserve dates.", skills_root=root, scope="runtime")
        await ask("提取邮件摘要", "fixture-3")
        skills.archive_stale_skills(scope="runtime", now_utc=datetime.now(timezone.utc) + timedelta(days=61))
        await ask("继续看之前的报告", "fixture-4")
        self.assertEqual(self.spawn.await_count, 5)
        self.assertEqual(self.processes[0].returncode, -1)

    async def test_single_capacity_product_runner_parks_resumes_and_isolates_on_scope_change(self) -> None:
        runtime = skills.ensure_butler_runtime_isolated()
        self.workshop.mkdir()
        for name in ("memory", "dashboard"):
            (self.data / name).mkdir(parents=True, exist_ok=True)
        report = self.top / "external" / "report.txt"
        report.parent.mkdir()
        report.write_text("Example.", encoding="utf-8")
        other_dir = self.top / "other_ext"
        other_dir.mkdir()
        other_file = other_dir / "other.txt"
        other_file.write_text("Other.", encoding="utf-8")
        from core import paths

        # Windows' default temp dir sits under AppData, which resolve_project_workspace rejects.
        proj_root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=paths.ROOT_DIR))).resolve()
        self.enterContext(mock.patch.object(paths, "ROOT_DIR", self.workshop))
        project = proj_root / "sample_project"
        project.mkdir()

        self.assertEqual(self.runner._warm_pool._capacity, 1)
        self.assertEqual(self.runner._warm_pool._idle_seconds, 180.0)

        def conv_arg(call) -> str | None:
            cli = call.args
            return str(cli[cli.index("--conversation") + 1]) if "--conversation" in cli else None

        # A -> fixture-0
        self.assertEqual(
            await self.runner.ask("ctx\n准备复习笔记", self.route, [], [], attachments=[report], scope_prompt="准备复习笔记"),
            "fixture-0",
        )
        self.assertIsNone(conv_arg(self.spawn.call_args_list[0]))

        # B -> fixture-1 (evicts A from capacity=1 pool and parks fixture-0)
        self.assertEqual(
            await self.runner.ask("ctx\n改 app/runners.py", self.route, [], [], attachments=[report], scope_prompt="改 app/runners.py"),
            "fixture-1",
        )
        self.assertIsNone(conv_arg(self.spawn.call_args_list[1]))
        self.assertIn("fixture-0", self.runner._warm_pool._parked_conversations.values())
        self.assertEqual(len(self.runner._warm_pool._sessions), 1)
        cli_b = self.spawn.call_args_list[1].args
        dirs_b = [Path(cli_b[i + 1]) for i, arg in enumerate(cli_b) if arg == "--add-dir"]
        self.assertTrue({self.data / "memory", self.data / "dashboard", report.parent, self.workshop}.issubset(dirs_b))

        # B -> A starts a fresh process receiving --conversation fixture-0 to resume A's exact scope
        self.assertEqual(
            await self.runner.ask("ctx\n总结这份报告", self.route, [], [], attachments=[report], scope_prompt="总结这份报告"),
            "fixture-0",
        )
        self.assertEqual(self.spawn.await_count, 3)
        self.assertEqual(conv_arg(self.spawn.call_args_list[2]), "fixture-0")
        self.assertEqual([Path(c.kwargs["cwd"]) for c in self.spawn.call_args_list[:3]], [runtime, runtime, runtime])

        # Changing extra_dirs isolates into a cold session without --conversation
        self.assertEqual(
            await self.runner.ask("ctx\n看另一份", self.route, [], [], attachments=[other_file], scope_prompt="看另一份"),
            "fixture-3",
        )
        self.assertIsNone(conv_arg(self.spawn.call_args_list[3]))

        # Changing cwd (explicit project_dirs) isolates into a cold session without --conversation
        self.assertEqual(
            await self.runner.ask("ctx\n检查项目", self.route, [], [], project_dirs=[project], scope_prompt="检查项目"),
            "fixture-4",
        )
        self.assertEqual(Path(self.spawn.call_args_list[4].kwargs["cwd"]), project)
        self.assertIsNone(conv_arg(self.spawn.call_args_list[4]))

        # Changing skill_index_hash isolates into a cold session without --conversation
        proposal = skills.propose_skill("mail-digest-cap1", "Summarize inbound correspondence", "Group by sender.")
        skills.decide_skill_proposal(proposal["id"], "approve", expected_sha256=proposal["content_sha256"])
        self.assertEqual(
            await self.runner.ask("ctx\n重新整理报告", self.route, [], [], attachments=[report], scope_prompt="重新整理报告"),
            "fixture-5",
        )
        self.assertIsNone(conv_arg(self.spawn.call_args_list[5]))
        self.assertEqual(self.spawn.await_count, 6)

    async def test_one_off_conversation_is_never_resumed_across_scope(self) -> None:
        self.workshop.mkdir()

        async def respond(_cmd, _payload, **opts):
            self.assertEqual(opts["cwd"], skills.ensure_butler_runtime_isolated())
            conv_id = "12345678-workshop" if str(self.workshop) in _cmd else "87654321-runtime"
            result = {"event": "result", "result": {"status": "SUCCESS", "response": conv_id, "conversation_id": conv_id}}
            return 0, json.dumps(result) + "\n", ""

        run = self.enterContext(mock.patch.object(self.backend, "run_agy_async", side_effect=respond))
        self.assertEqual(await self.runner.ask("review app/runners.py", self.route, [], []), "12345678-workshop")
        self.assertEqual(await self.runner.ask("检查 core/paths.py", self.route, [], []), "12345678-workshop")
        self.assertIn("--conversation", run.call_args.args[0])
        self.assertEqual(await self.runner.ask("总结我的文档", self.route, [], []), "87654321-runtime")
        self.assertNotIn("--conversation", run.call_args.args[0])


class TestCockpitSkillApproval(SkillSandbox, unittest.TestCase):
    def test_real_http_requires_initialized_password_and_session(self) -> None:
        from scripts.cockpit_server import COOKIE_NAME, CockpitAuthManager, CockpitHttpServer

        item = skills.propose_skill("fixture-review", "Summarize meeting feedback", "<script>literal</script>", data_dir=self.data)
        root, _ = skills.skill_roots("runtime", self.data)
        target = skills.skill_target(root, item["slug"])
        auth = CockpitAuthManager(self.data / "auth.json")
        server = CockpitHttpServer(("127.0.0.1", 0), auth_manager=auth, env_path=self.env,
                                   data_dir=self.data, enable_auto_shutdown=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        def request(method, path, body=None, *, session=None, csrf=True):
            headers = {"X-Cockpit-Req": "1"} if csrf else {}
            if session:
                headers["Cookie"] = f"{COOKIE_NAME}={session}"
            if body is not None:
                headers["Content-Type"] = "application/json"
            client = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                client.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        inbox, decide = "/api/skills/proposals", "/api/skills/proposals/decide"
        status, preview = request("GET", inbox)
        self.assertEqual((status, preview["pending_count"], preview["proposals"][0]["content"]), (200, 1, item["content"]))
        body = {"id": item["id"], "action": "approve", "expected_sha256": item["content_sha256"]}
        status, response = request("POST", decide, body)
        self.assertEqual(status, 403)
        self.assertIn("请先在配置中心设置管理密码后再审批挂载技能", response["error"])
        ok, session, error = auth.setup_initial_password("fixture-sprint4-pass")
        self.assertTrue(ok, error)
        self.assertEqual(request("POST", decide, body)[0], 401)
        self.assertEqual(request("POST", decide, body, session=session, csrf=False)[0], 403)
        self.assertEqual(request("POST", decide, dict(body, expected_sha256="0" * 64), session=session)[0], 409)
        self.assertFalse(target.exists())
        status, result = request("POST", decide, body, session=session)
        self.assertEqual((status, result["proposal"]["status"]), (200, "approved"))
        self.assertEqual(target.read_text(encoding="utf-8"), item["content"])
        self.assertNotIn("share_with_api", result["proposal"])
        self.assertEqual(request("GET", inbox)[1]["pending_count"], 0)
        from core.work_methods import shared_methods
        extra = skills.propose_skill("stabilize-camera", "Stabilize camera", "Use a tripod.", data_dir=self.data)
        approve = {"id": extra["id"], "action": "approve", "expected_sha256": extra["content_sha256"],
                   "share_with_api": True}
        self.assertEqual(request("POST", decide, approve, session=session)[0], 200)
        self.assertIn("@stabilize-camera", shared_methods(self.data))
        revoke = dict(approve, action="revoke_api")
        self.assertEqual(request("POST", decide, revoke)[0], 401)
        self.assertEqual(request("POST", decide, revoke, session=session)[0], 200)
        self.assertFalse(shared_methods(self.data))
        self.assertTrue(skills.skill_target(root, extra["slug"]).exists())
        other = skills.propose_skill("organize-diagrams", "Sort architecture diagrams", "Fixture.", data_dir=self.data)
        status, result = request("POST", decide, {"id": other["id"], "action": "reject",
                                                "expected_sha256": other["content_sha256"]}, session=session)
        self.assertEqual((status, result["proposal"]["status"]), (200, "rejected"))
        self.assertFalse(skills.skill_target(root, other["slug"]).exists())


if __name__ == "__main__":
    unittest.main()
