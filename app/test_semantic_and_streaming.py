"""Offline regression tests for semantic routing, CLI streams and creator sessions."""

import asyncio
import hashlib
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

from app import backends, router, semantic_router
from app.cli_stream import CliResult, drain_cli_process
from core import lineage
from core.bg_tasks import drain_bg_notifications, enqueue_bg_task_result
from core.task_journal import load_task_checkpoint, save_task_checkpoint


class SemanticRoutingTests(unittest.TestCase):
    def test_meta_questions_never_switch_or_escalate(self):
        for text in (
            "你现在是满血吗", "超了网关时限是什么意思，算bug吗，需要我修吗",
            "回复我的后缀怎么又切到GPT去了", "这算是bug吗", "why is it using GPT?",
        ):
            with self.subTest(text=text):
                self.assertIsNone(router.extract_explicit_mode(text))
                self.assertEqual(router.extract_switch_intent(text), (None, False, False))
                self.assertEqual(router._classify_intent(text), ("fast", False))
                intent = semantic_router.classify_turn_intent(text, last_route_summary={"slot": "workload"})
                self.assertIn(intent.action, ("route", "query_status"))
                self.assertEqual(intent.slot, "fast")

    def test_http_payload_and_result(self):
        provider = {"protocol": "openai", "model": "test", "api_key": "test",
                    "base_url": "https://example.com/v1", "use_proxy": "direct"}
        response = {"choices": [{"message": {"content": json.dumps({
            "action": "switch_model", "slot": "research", "target_mode": "sonnet",
            "effort": "medium", "persistent_lock": False,
        })}}]}
        with (
            patch.object(semantic_router, "_candidate_providers", return_value=[provider]),
            patch.object(semantic_router, "_post_json", return_value=response) as post,
        ):
            intent = semantic_router.classify_turn_intent(
                "用Claude sonnet中档看下", recent_dialogue=[("old", "old"), ("U"*180, "A"*240), ("Q", "R")],
                allow_network_in_test=True,
            )
        self.assertEqual(intent, semantic_router.SemanticIntent("switch_model", "research", "sonnet", "medium", False, "llm"))
        request, _, timeout = post.call_args.args
        body = json.loads(request.data)
        self.assertTrue(0 < timeout <= 2.2)
        self.assertEqual((body["temperature"], body["max_tokens"]), (0, 72))
        context = json.loads(body["messages"][-1]["content"])
        self.assertEqual(context["recent_dialogue"], f"U: {'U'*140}\nA: {'A'*180}\nU: Q\nA: R")

    def test_deadline_and_test_network_guard(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        with (
            patch.object(semantic_router, "_DEADLINE_SECONDS", 0.05),
            patch.object(semantic_router, "_remote", side_effect=lambda *_: gate.wait(2)) as remote,
        ):
            expected = semantic_router.SemanticIntent("route", "fast")
            self.assertEqual(semantic_router.classify_turn_intent("你好"), expected)
            remote.assert_not_called()
            self.assertEqual(semantic_router.classify_turn_intent(
                "你好", allow_network_in_test=True,
            ), expected)
            remote.assert_called_once()

    def test_auto_continuation_keeps_context_and_rechecks_daily_route(self):
        neon = router.RouteDecision("agy", "Gemini 4 Neon (High)", "high", "Neon", "deep research")
        observed = []
        prompts = []

        async def execute(orch, ch, text, route, *args, **kwargs):
            observed.append(route)
            prompts.append((text, kwargs["user_text"]))
            return "我可以继续做讲稿。", route

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            patch.object(backends, "_prefetch_memory_drawer_context", return_value=""),
            patch.object(backends, "_snapshot_core_files", return_value={}),
            patch.object(backends, "_detect_and_revert_core_changes", return_value=[]),
            patch.object(backends, "match_vault_cards", return_value=[]),
            patch.object(backends, "build_unlit_skill_hint", return_value=""),
            patch.object(backends, "append_blackbox"),
            patch.object(backends.SessionOrchestrator, "_safe_memory_guard", new=mock.AsyncMock(return_value={})),
            patch.object(backends.SessionOrchestrator, "_execute_with_fallback", new=execute),
            patch.object(backends.SessionOrchestrator, "_journal_data_dir", return_value=Path(tmp)),
            patch.object(backends, "decide_route", return_value=neon) as decide,
        ):
            orch = backends.SessionOrchestrator(
                backends.HudSettings(mode="auto"), ledger_path=Path(tmp)/"test.db",
                deferred_maint_file=Path(tmp)/"maint.json",
            )
            try:
                def submit(text):
                    completed = threading.Event()
                    errors = []
                    orch.submit(text, lambda _: completed.set(), lambda msg: (errors.append(msg), completed.set()))
                    self.assertTrue(completed.wait(5))
                    self.assertEqual(errors, [])

                submit("深度调研并做PPT和长报告")
                submit("好，做吧")
                self.assertIs(observed[0], neon)
                self.assertIs(observed[1], neon)
                # A short reply is not evidence that the previous reasoning tier is still needed.
                self.assertEqual(decide.call_count, 2)
                self.assertEqual([c.kwargs["preclassified_slot"] for c in decide.call_args_list], ["fast", "fast"])
                channel = orch._channels["desktop"]
                self.assertIsNone(channel.sticky_mode)
                self.assertEqual(len(channel.recent_dialogue), 2)
                submit("/new")
                self.assertIsNone(channel.last_route)
                self.assertEqual(channel.recent_dialogue, [])
                save_task_checkpoint("上次未完成的任务", last_step="正在调用工具…", data_dir=Path(tmp))
                submit("继续")
                self.assertIn("上次未完成的任务", prompts[-1][0])
                self.assertIn("正在调用工具…", prompts[-1][0])
                self.assertEqual(prompts[-1][1], "继续")
                # Completion is acknowledged by the UI before a checkpoint
                # can be retired. Wait for that same turn's transaction.
                async def after_delivery():
                    async with channel.lock:
                        return load_task_checkpoint(data_dir=Path(tmp))
                self.assertIsNone(asyncio.run_coroutine_threadsafe(after_delivery(), orch._loop).result(5))
            finally:
                orch.shutdown()

    def test_bg_notifications_survive_until_consumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            enqueue_bg_task_result("第一项完成", data_dir=data_dir)
            enqueue_bg_task_result("第二项完成", data_dir=data_dir)
            self.assertEqual(drain_bg_notifications(data_dir=data_dir), ["第一项完成", "第二项完成"])
            self.assertEqual(drain_bg_notifications(data_dir=data_dir), [])


class StreamingCases(unittest.IsolatedAsyncioTestCase):
    def test_only_final_agy_and_codex_events_reach_reply(self):
        for provider, events in (
            ("agy", [
                {"event": "step_update", "step_update": {"step_type": "thinking", "text_delta": "private"}},
                {"event": "result", "result": {"status": "SUCCESS", "response": "完毕", "conversation_id": "conv"}},
            ]),
            ("codex", [
                {"type": "item.completed", "item": {"type": "reasoning", "text": "private"}},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "完毕"}},
                {"type": "turn.completed", "usage": {}},
            ]),
        ):
            result = CliResult(provider)
            data = ("diagnostic\n" + "\n".join(json.dumps(e, ensure_ascii=False) for e in events)).encode()
            for byte in data:
                result.feed(bytes([byte]))
            self.assertEqual(result.finish(), "完毕")
            if provider == "agy":
                self.assertEqual(result.conversation_id, "conv")

        result = CliResult("codex")
        result.feed(b"legacy plain\nanswer\n")
        self.assertEqual(result.finish(), "legacy plain\nanswer")
        result = CliResult("codex")
        result.feed(b'{"type":"reasoning","text":"private"\nnoise\n')
        self.assertEqual(result.finish(), "")

    async def _watch(self, *, idle, wall, ticks):
        stopped = asyncio.Event()
        proc = SimpleNamespace(
            stdin=mock.Mock(drain=mock.AsyncMock()), stdout=asyncio.StreamReader(),
            stderr=asyncio.StreamReader(), wait=stopped.wait,
        )
        outputs = []

        async def feed():
            for index in range(ticks):
                (proc.stdout if index % 2 else proc.stderr).feed_data(b".")
                await asyncio.sleep(0.04)
            proc.stdout.feed_eof()
            proc.stderr.feed_eof()
            stopped.set()

        writer = asyncio.create_task(feed())
        try:
            await drain_cli_process(proc, b"hello", outputs.append, outputs.append,
                                    idle=idle, wall=wall, terminate=stopped.set)
        finally:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            proc.stdin.close.assert_called_once()
        return outputs

    async def test_progress_without_newlines_keeps_process_alive(self):
        self.assertEqual(len(await self._watch(idle=0.1, wall=2, ticks=5)), 5)

    async def test_sustained_progress_still_hits_wall(self):
        with self.assertRaisesRegex(TimeoutError, "wall"):
            await self._watch(idle=0.2, wall=0.12, ticks=20)

    async def test_silent_process_hits_idle(self):
        with self.assertRaisesRegex(TimeoutError, "idle"):
            await self._watch(idle=0.01, wall=2, ticks=20)

    async def test_agy_runner_uses_only_agent_deltas_when_final_is_empty(self):
        from app import backends, game_guard
        from app.router import RouteDecision

        events = [
            {"event": "step_update", "step_update": {"step_type": step, "text_delta": delta}}
            for step, delta in [
                ("thinking", "Authentication required" + "x"*131072), ("agent_response", "第一"), ("tool_call", "private"),
                ("agent_response", "第二"), ("user_input", "private"),
            ]
        ]
        events.append({"event": "result", "result": {"status": "SUCCESS", "response": "", "conversation_id": "c01"}})
        stdout = asyncio.StreamReader()
        stdout.feed_data("\n".join(json.dumps(e) for e in events).encode())
        stdout.feed_eof()
        stderr = asyncio.StreamReader()
        stderr.feed_eof()
        proc = SimpleNamespace(stdin=mock.Mock(drain=mock.AsyncMock()), stdout=stdout, stderr=stderr,
                               pid=123, returncode=0, wait=mock.AsyncMock(return_value=0))

        async def start(*cmd, **kwargs):
            self.assertEqual(cmd[1:5], ("--output-format", "stream-json", "--print-timeout", "0"))
            return proc

        route = RouteDecision("agy", "test", "high", "Test", "test")
        with (
            mock.patch.object(backends, "_find_agy_exe", return_value="agy.exe"),
            mock.patch.object(backends, "_resolve_active_ring0_guard", return_value=None),
            mock.patch.object(backends, "_runtime_identity_note", return_value=""),
            mock.patch.object(backends, "build_cold_start_prompt", return_value="task"),
            mock.patch.object(backends, "resolve_working_proxy_env", return_value={}),
            mock.patch.object(backends, "build_sanitized_agent_env", return_value={}),
            mock.patch.object(game_guard, "WinJobProcessGuard"),
            mock.patch.object(game_guard, "check_agy_ready"),
            mock.patch.object(game_guard, "prepare_agy_headless_env", return_value={}),
            mock.patch.object(game_guard.asyncio, "create_subprocess_exec", side_effect=start),
        ):
            runner = backends.AgyRunner()
            self.assertEqual(await runner.ask("task", route, [], []), "第一第二")
        self.assertEqual(runner._conversation_id, "c01")
        proc.stdin.write.assert_called_once_with(b"task")
        proc.stdin.close.assert_called_once()
        self.assertIsNone(runner._active_proc)

    async def test_codex_runner_prefers_agent_message_and_closes_stdin(self):
        from app import backends
        from app.router import RouteDecision

        stdout = asyncio.StreamReader()
        stdout.feed_data(b'{"type":"item.completed","item":{"type":"agent_message","text":"from stream"}}\n')
        stdout.feed_eof()
        stderr = asyncio.StreamReader()
        stderr.feed_data(b"private diagnostics")
        stderr.feed_eof()
        proc = SimpleNamespace(stdin=mock.Mock(drain=mock.AsyncMock()), stdout=stdout, stderr=stderr,
                               pid=123, returncode=0, wait=mock.AsyncMock(return_value=0))
        final_paths = []

        async def start(*cmd, **kwargs):
            self.assertEqual(cmd[:4], ("codex", "--search", "exec", "--json"))
            self.assertEqual(cmd[cmd.index("analytics.enabled=false") - 1], "-c")
            self.assertIn('model_reasoning_effort="high"', cmd)
            self.assertEqual(cmd[cmd.index("-m") + 1], "test")
            self.assertEqual(cmd[-1], "-")
            final = Path(cmd[cmd.index("-o") + 1])
            final.write_text("来自最终文件", encoding="utf-8")
            final_paths.append(final)
            return proc

        route = RouteDecision("codex", "test", "high", "Test", "test")
        with (
            mock.patch.object(backends, "_find_codex_cmd", return_value=["codex"]),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "_resolve_active_ring0_guard", return_value=None),
            mock.patch.object(backends, "_runtime_identity_note", return_value=""),
            mock.patch.object(backends, "build_cold_start_prompt", return_value="task"),
            mock.patch.object(backends, "resolve_working_proxy_env", return_value={}),
            mock.patch.object(backends, "build_sanitized_agent_env", return_value={}),
            mock.patch.object(backends, "WinJobProcessGuard"),
            mock.patch.object(backends.asyncio, "create_subprocess_exec", side_effect=start),
        ):
            runner = backends.CodexRunner()
            self.assertEqual(await runner.ask("task", route, [], []), "from stream")
            proc.stdout = asyncio.StreamReader()
            proc.stdout.feed_data(b'{"type":"item.completed","item":{"type":"reasoning","text":"private"}}')
            proc.stdout.feed_eof()
            self.assertEqual(await runner.ask("task", route, [], []), "来自最终文件")
        self.assertEqual(proc.stdin.write.call_args_list, [mock.call(b"task")] * 2)
        self.assertEqual(proc.stdin.close.call_count, 2)
        self.assertIsNone(runner._active_proc)
        self.assertTrue(all(not path.exists() for path in final_paths))

    async def test_midtask_failure_preserves_route_and_skips_fallback(self):
        from app import backends
        from app.router import RouteDecision
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        data_dir = Path(directory.name)
        for provider in ("agy", "codex"):
            primary = RouteDecision(provider, "test-model", "high", "Test", "test")
            fallback = RouteDecision("domestic", "test-backup", "low", "Backup", "test")
            runner = mock.Mock(ask=mock.AsyncMock(side_effect=RuntimeError("connection lost")))
            channel = SimpleNamespace(name="desktop", orchestra_handoff=[], get_runner=mock.Mock(return_value=runner))
            orch = mock.Mock(
                _lineage_seal_path=None, _build_execution_chain=mock.Mock(return_value=[primary, fallback]),
                _journal_data_dir=mock.Mock(return_value=data_dir),
            )
            with (
                mock.patch.object(backends, "_is_test_runtime", return_value=True),
                mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "append_blackbox"),
                mock.patch.object(backends, "time", monotonic=mock.Mock(side_effect=[10, 55])),
            ):
                reply, actual = await backends.SessionOrchestrator._execute_with_fallback(
                    orch, channel, "执行", primary, [], [], [], "mock context",
                )
            self.assertIn("继续", reply)
            self.assertIs(actual, primary)
            self.assertIs(channel.last_route, primary)
            channel.get_runner.assert_called_once_with(provider)
            self.assertEqual(load_task_checkpoint(data_dir=data_dir)["prompt"], "执行")


@unittest.skipUnless(sys.platform == "win32", "Local sovereign activation requires Windows DPAPI")
class LocalSovereignTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.instance = Path(temp.name)
        self.seal = self.instance / "memory" / "test-seal"
        self.root_key = self.instance / "test-root"
        self.private = Ed25519PrivateKey.generate()
        public = self.private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        commitment = hashlib.blake2b(public, key=lineage._GENESIS_COMMITMENT_KEY, digest_size=32)
        constants = patch.multiple(
            lineage, ROOT_DIR=self.instance,
            GENESIS_ROOT_PUBKEY_HEX=public.hex(), _GENESIS_EXPECTED_COMMITMENT_HEX=commitment.hexdigest(),
        )
        constants.start()
        self.addCleanup(constants.stop)
        lineage.revoke_creator_session()
        self.addCleanup(lineage.revoke_creator_session)

    def store_root(self, private):
        seed = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        self.root_key.write_bytes(lineage.dpapi_protect(seed, lineage._SOVEREIGN_ROOT_DPAPI_ENTROPY))

    def activate(self):
        return lineage.auto_activate_local_sovereign(self.seal, self.root_key)

    def test_matching_root_stays_active_until_revocation(self):
        self.store_root(self.private)
        self.assertTrue(self.activate())
        with patch.object(lineage.time, "monotonic", return_value=10**12):
            status = lineage.get_lineage_status(seal_path=self.seal)
        self.assertTrue(status["creator_verified"])
        self.assertEqual(status["verified_until"], "session")
        lineage.revoke_creator_session()
        self.assertIsNone(lineage.get_lineage_status(seal_path=self.seal)["verified_until"])

    def test_wrong_root_and_corrupt_seal_fail(self):
        self.store_root(Ed25519PrivateKey.generate())
        self.seal.parent.mkdir()
        self.seal.write_bytes(b"damaged seal")
        self.assertFalse(self.activate())
        self.assertFalse(lineage.get_lineage_status(seal_path=self.seal)["creator_verified"])

    def test_bound_seal_friend_marker_and_commitment(self):
        record = {"version": 1, "secret_b32": "MFRGGZDF",
                  "genesis_commit_prefix": lineage._GENESIS_EXPECTED_COMMITMENT_HEX[:16]}
        lineage._save_seal_record_unlocked(self.seal, record)
        self.assertTrue(self.activate())
        lineage.revoke_creator_session()
        with patch.object(lineage, "_GENESIS_EXPECTED_COMMITMENT_HEX", "0" * 64):
            self.assertFalse(self.activate())
        (self.seal.parent / ".friend_instance").touch()
        self.assertFalse(self.activate())
        self.assertFalse(lineage.get_lineage_status(seal_path=self.seal)["creator_verified"])
