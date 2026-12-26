"""H1 invariants: later owner evidence, delivery scope and independent resumptions."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from app.context_ledger import ContextLedger, compact_excerpts


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger = ContextLedger(self.base / "fixture.db")
        self.addCleanup(self.ledger.close)

    def record(self, question, answer="ok", channel="desktop", **opts):
        return self.ledger.append_turn(origin="local", channel=channel, user_text=question,
            assistant_text=answer, engine="codex", model="fake", **opts)[0]

    def test_short_interleaved_requests_survive_window_size_not_just_token_limit(self):
        for i in range(80):
            self.record({0: "稿件原色 #31feff", 39: "稿件用 #217a95，另外一张保持原样。",
                         66: "第二张图保留竖版", 79: "交付前再核对一下"}.get(i, f"运行第 {i} 批样本"))
        text, cost = self.ledger.build_seed_context("desktop", resume_adjacent=True)
        self.assertLessEqual(cost, 4000)
        self.assertLess(text.index("#31feff"), text.index("#217a95"))
        self.assertLess(text.index("#217a95"), text.index("竖版"))
        self.assertEqual(text.count("#217a95"), 1)

    def test_mid_course_owner_evidence_survives_repeated_compaction_and_cold_restart(self):
        card = ""
        for i in range(1, 241):
            self.record({1:"Bundle name Aster", 78:"Use Kestrel-9 for this bundle. Keep both manuals.",
                         120:"For the other job: leave Aster alone.", 240:"Verify the bundle now."}.get(i, f"Check sample {i}"),
                        "old verbose tool output " * 350)
            if i % 80 == 0:
                card = compact_excerpts(card, self.ledger.get_turns_since(i-80))
                self.ledger.save_working_memory(card, i)
        with self.subTest("session"):
            seed, seq = self.ledger.session_handoff("desktop", "gemini", None)
            self.assertIn("Kestrel-9", seed)
            self.assertEqual(seq, 240)
        db = ContextLedger(self.base / "fixture.db")
        self.addCleanup(db.close)
        seed, cost = db.build_seed_context("desktop", resume_adjacent=True)
        self.assertIn("Kestrel-9", seed)
        self.assertIn("Verify the bundle", seed)
        self.assertLessEqual(cost, 4000)

    def test_no_resurrection_across_reset_or_authorized_window(self):
        self.record("private-marker-prior")
        self.ledger.mark_channel_reset("desktop")
        self.record("private-marker-expired", ts=time.time()-172800)
        for i in range(100):
            text = {20:"private-marker-mobile", 35:"private-marker-session", 65:"release-with-Jade9"}.get(i, f"read sample {i}")
            self.record(text, "p" * 5500, "mobile" if i==20 else "desktop",
                        session_ref="active" if i==35 else "")
        seed, cost = self.ledger.build_seed_context("desktop", channel_only=True)
        self.assertNotIn("private-marker", seed)
        self.assertIn("仅当前通道近期记录", seed)
        self.assertNotIn("release-with-Jade9", seed)
        self.assertLessEqual(cost, 4000)
        delta, cost = self.ledger.build_delta_context("desktop", "gemini", current_session_ref="active")
        self.assertNotIn("private-marker-session", delta)
        self.assertNotIn("private-marker-prior", delta)
        self.assertIn("release-with-Jade9", delta)
        self.assertLessEqual(cost, 4000)

    def test_recent_answer_preserved_with_card_and_new_topic(self):
        for i in range(80):
            self.record(f"旧项目核对{i}", "答复" * 200)
        self.ledger.save_working_memory(compact_excerpts("", self.ledger.get_turns_since(0)), 80)
        self.ledger.mark_channel_reset("desktop")
        self.record("新项目", "intact answer")
        seed, _ = self.ledger.build_seed_context("desktop", resume_adjacent=True)
        self.assertNotIn("旧项目", seed)
        self.assertIn("intact answer", seed)

    def test_backup_uses_only_visible_owner_turns_even_if_chat_contains_a_shared_card(self):
        for i in range(40):
            self.record({1: "outside-window", 18: "use violet ink for page two"}.get(i, f"sample{i}"),
                        "verbose " * 1200)
        self.record("another-device", channel="mobile")
        self.ledger.save_working_memory("restricted-shared-card", 41)
        seed, cost = self.ledger.build_seed_context("desktop", channel_only=True)
        self.assertLessEqual(cost, 4000)
        self.assertIn("violet ink", seed)
        for marker in ("outside-window", "another-device", "restricted-shared-card"):
            self.assertNotIn(marker, seed)


class RecoveryTests(unittest.TestCase):
    """Real desktop submit and authenticated local WeChat bridge. No network model."""

    def setUp(self):
        from app.test_action_integration import DesktopIntegration
        from core import task_journal
        self.journal = task_journal
        self.ctx = ctx = DesktopIntegration()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        self.ch = ctx.orch._channels["desktop"]

    def paused(self, channel="desktop"):
        # The UI callback signals first. Acknowledgement and retirement follow
        # it under the channel lock, before the next owner turn can begin.
        import asyncio
        async def after_delivery():
            async with self.ctx.orch._channels[channel].lock:
                return self.journal.list_task_checkpoints(channel=channel, data_dir=self.ctx.base)
        return asyncio.run_coroutine_threadsafe(after_delivery(), self.ctx.orch._loop).result(5)

    def test_restart_between_two_failures_pick_amend_then_retry_only_the_new_revision(self):
        ctx = self.ctx
        ctx.send.side_effect = [TimeoutError(), TimeoutError(), TimeoutError(), "Done A", "Done B"]
        for text in ("Review Elm27", "Review Indigo93"):
            self.assertIn("No final reply", ctx.submit(text))
        self.assertEqual(len(self.paused()), 2)
        original = {r["prompt"]: r for r in self.paused()}
        # New orchestrator and ledger connection. No cached topic, route, or focus.
        from app import backends
        ctx.orch.shutdown()
        ctx.orch = backends.SessionOrchestrator(backends.HudSettings(mode="auto"),
                        ledger_path=ctx.base / "test.db", deferred_maint_file=ctx.base / "maint.json")
        self.addCleanup(ctx.orch.shutdown)
        ctx.orch._build_execution_chain = lambda primary, **kw: (primary,)
        menu = ctx.submit("继续")
        self.assertIn("Elm27", menu)
        self.assertIn("Indigo93", menu)
        self.assertEqual(ctx.send.call_count, 2)
        idx = next(s.split(".")[0] for s in menu.splitlines() if "Elm27" in s)
        self.assertIn("No final reply", ctx.submit(idx + "\n用桦木98替换第一种材料"))
        self.assertEqual(len(self.paused()), 2)
        revised = next(r for r in self.paused() if "Elm27" in r["prompt"])
        self.assertIn("桦木98", revised["prompt"])
        self.assertEqual(revised["task_id"], original["Review Elm27"]["task_id"])
        self.assertNotEqual(revised["revision"], original["Review Elm27"]["revision"])
        self.journal.clear_task_checkpoint(original["Review Elm27"], data_dir=ctx.base)
        self.assertIn("Done A", ctx.submit("继续"))
        self.assertNotIn("Indigo93", str(ctx.send.call_args))
        self.assertIn("桦木98", str(ctx.send.call_args))
        self.assertEqual([r["prompt"] for r in self.paused()], ["Review Indigo93"])
        self.assertIn("Done B", ctx.submit("继续"))
        self.assertNotIn("Elm27", str(ctx.send.call_args))
        self.assertFalse(self.paused())

    def test_stale_selection_and_changed_attachment_do_not_run(self):
        a = self.ctx.base / "source.txt"
        a.write_text("correct", encoding="utf-8")
        from app.hud_attachments import sha256_regular_file
        row = self.journal.save_task_checkpoint("Draft27", data_dir=self.ctx.base)
        self.journal.save_task_checkpoint("Draft98", data_dir=self.ctx.base, attachments=[a],
                                          digests=[sha256_regular_file(a)])
        menu = self.ctx.submit("resume")
        idx = next(s.split(".")[0] for s in menu.splitlines() if "Draft27" in s)
        self.journal.clear_task_checkpoint(row, data_dir=self.ctx.base)
        self.assertIn("expired", self.ctx.submit(idx))
        a.write_text("swapped", encoding="utf-8")
        self.assertIn("附件", self.ctx.submit("继续"))
        self.assertFalse(self.paused()[0].get("action_turn"))
        self.ctx.send.assert_not_called()

    def test_revision_survives_selection_and_later_correction(self):
        for name in ("Citrine42", "Aster47"):
            self.journal.save_task_checkpoint(name, data_dir=self.ctx.base)
        menu = self.ctx.submit("继续\n只预览，不投递")
        idx = next(line.split(".")[0] for line in menu.splitlines() if "Aster47" in line)
        self.ctx.send.return_value = "now ready"
        self.assertIn("now ready", self.ctx.submit(idx + "\n改用靛蓝"))
        submitted = str(self.ctx.send.call_args)
        for required in ("只预览，不投递", "改用靛蓝", "Aster47"):
            self.assertIn(required, submitted)
        self.assertNotIn("Citrine42", submitted)
        self.assertEqual([r["prompt"] for r in self.paused()], ["Citrine42"])

    def test_direct_revision_and_stop_apply_only_to_current_work(self):
        self.journal.save_task_checkpoint("Citrine42", data_dir=self.ctx.base)
        self.ctx.send.return_value = "ready"
        self.assertIn("ready", self.ctx.submit("继续\n使用 26 mm"))
        self.assertIn("26 mm", str(self.ctx.send.call_args))
        self.paused()
        self.journal.save_task_checkpoint("Aster47", data_dir=self.ctx.base)
        self.ctx.submit("继续\n停止")
        self.assertEqual(self.paused(), [])
        self.assertEqual(self.ctx.send.call_count, 1)

    def test_armed_resumption_only_recalls_a_receipt_after_crash(self):
        row = self.journal.save_task_checkpoint("Uncertain83", data_dir=self.ctx.base)
        self.journal.claim_task_checkpoint(row, "request904", channel="desktop", data_dir=self.ctx.base)
        with self.assertRaises(ValueError):
            self.journal.claim_task_checkpoint(row, "request905", channel="desktop", data_dir=self.ctx.base)
        self.assertIn("No matching receipt", self.ctx.submit("resume"))
        self.ctx.send.assert_not_called()

    def test_desktop_reset_retires_all_candidates_only_on_desktop(self):
        for i in range(3):
            self.journal.save_task_checkpoint(f"Draft{i}", data_dir=self.ctx.base)
        self.journal.save_task_checkpoint("Phone", channel="mobile", data_dir=self.ctx.base)
        self.ctx.submit("/new")
        self.assertFalse(self.paused())
        self.assertEqual(len(self.paused("mobile")), 1)

    def test_cancel_only_one_selected_revision_without_calling_the_model(self):
        for label in ("Review Elm27", "Review Indigo93"):
            self.journal.save_task_checkpoint(label, data_dir=self.ctx.base)
        menu = self.ctx.submit("继续")
        idx = next(s.split(".")[0] for s in menu.splitlines() if "Elm27" in s)
        self.assertIn("Removed this continuation", self.ctx.submit(idx + "\n停止"))
        self.assertEqual([r["prompt"] for r in self.paused()], ["Review Indigo93"])
        self.ctx.send.assert_not_called()

    def bridge(self):
        from app.test_turn_updates import Interactive
        bridge = Interactive()
        self.addCleanup(bridge.doCleanups)
        bridge.ctx, bridge.base = self.ctx, self.ctx.base
        bridge.gateway()
        import os
        self.enterContext(mock.patch.dict(os.environ, JARVIS_DATA_DIR=str(self.ctx.base)))
        return bridge

    def test_wechat_timeout_voice_resume_without_desktop_or_another_owner(self):
        bridge = self.bridge()
        ctx = self.ctx
        self.journal.save_task_checkpoint("PrivateDesk29", data_dir=ctx.base)
        self.journal.save_task_checkpoint("PrivateOther97", channel="mobile", owner="other", data_dir=ctx.base)
        ctx.send.side_effect = [TimeoutError(), "Ready72"]
        bridge.message("text", Content="整理 Maple61 的审核要点")
        self.assertEqual(bridge.outbound.call_count, 1)
        self.assertEqual(len(self.paused("mobile")), 2, str(bridge.outbound.call_args))
        bridge.message("voice", Recognition="继续")
        self.assertEqual(bridge.outbound.call_count, 2)
        self.assertIn("Ready72", str(bridge.outbound.call_args))
        self.assertIn("Maple61", str(ctx.send.call_args))
        self.assertNotIn("PrivateDesk29", str(ctx.send.call_args))
        self.assertNotIn("PrivateOther97", str(ctx.send.call_args))
        self.assertEqual(len(self.paused()), 1)
        self.assertEqual([r["owner"] for r in self.paused("mobile")], ["other"])


    def test_wechat_new_topic_clears_only_the_requesting_chat(self):
        bridge = self.bridge()
        self.journal.save_task_checkpoint("Other97", channel="mobile", owner="other", data_dir=self.ctx.base)
        self.ctx.send.side_effect = [TimeoutError()]
        bridge.message("text", Content="整理一次 Maple99 的审查要点")
        self.assertEqual(len(self.paused("mobile")), 2)
        bridge.message("text", Content="新话题")
        self.assertEqual([r["owner"] for r in self.paused("mobile")], ["other"])
        self.ctx.send.assert_called_once()

    def test_immediate_retry_keeps_referent_and_interrupted_write_only_returns_receipt(self):
        from app.test_desktop_actions import calls
        ctx = self.ctx
        ctx.send.side_effect = ["Use Cedar64.", TimeoutError(), "Draft ready.",
                                calls("openai", "garden"), TimeoutError()]
        ctx.submit("选定一个简短的代号")
        ctx.submit("按前面的代号出一份简报")
        ctx.submit("继续")
        self.assertIn("Cedar64", str(ctx.send.call_args))
        self.assertFalse(self.paused())
        ctx.submit("添加待办 garden")
        todos = ctx.base / "dashboard" / "todos.md"
        self.assertEqual(todos.read_text(encoding="utf-8").count("garden"), 1)
        self.assertIn("Write verified", ctx.submit("继续"))
        self.assertEqual(todos.read_text(encoding="utf-8").count("garden"), 1)
        self.assertEqual(ctx.send.call_count, 5)


    def test_accepted_change_survives_interruption_and_changes_provider(self):
        from app import backends, runners
        from app.test_turn_updates import Interactive
        from app.turn_updates import Addition

        trial = Interactive()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        trial.ctx.orch._build_execution_chain = lambda primary, **kw: (primary,)
        first = runners.AgyRunner.ask
        async def drop_second(runner, prompt, *args, **kwargs):
            if trial.calls:
                raise TimeoutError()
            return await first(runner, prompt, *args, **kwargs)

        with mock.patch.object(runners.AgyRunner, "ask", drop_second):
            trial.begin()
            text = "只在本地看 Nimbus65 的预览，先别发送。"
            self.assertTrue(trial.updates.offer(Addition(text, (), text)))
            trial.finish()
        rows = self.journal.list_task_checkpoints(data_dir=trial.base)
        self.assertEqual(len(rows), 1)
        self.assertIn("Nimbus65", rows[0]["prompt"])
        self.assertFalse(rows[0].get("action_turn"))
        route = backends.RouteDecision("codex", "fixture", "low", "Test", "fixture")
        backends.decide_route.return_value = backends.reuse_route_for_quota.return_value = route
        second = mock.AsyncMock(return_value="Preview only.")
        with mock.patch.object(runners.CodexRunner, "ask", second):
            self.assertIn("Preview only", trial.ctx.submit("继续"))
        self.assertIn("Nimbus65", second.call_args.args[0])
        self.assertIn("先别发送", second.call_args.args[0])
        self.assertNotIn("notify_wechat", second.call_args.args[0])
        trial.actions.assert_not_called()

    def test_resume_rejected_by_display_is_never_replayed(self):
        import threading
        ctx = self.ctx
        ctx.send.return_value = "Prepared."
        self.journal.save_task_checkpoint("Prepare Fern73", data_dir=ctx.base)
        returned = threading.Event()
        def reject(_):
            returned.set()
            return False
        ctx.orch.submit("继续", reject, self.fail, on_stopped=returned.set)
        self.assertTrue(returned.wait(5))
        self.assertTrue(self.paused()[0]["action_turn"])
        self.assertIn("No matching receipt", ctx.submit("继续"))
        ctx.send.assert_called_once()

    def test_mobile_confirmed_write_is_not_submitted_twice_on_interrupted_summary(self):
        from app.test_desktop_actions import calls
        bridge = self.bridge()
        self.ctx.send.side_effect = [calls("openai", "garden"), TimeoutError()]
        bridge.message("text", Content="添加待办 garden")
        self.assertEqual(bridge.outbound.call_count, 1)
        self.assertEqual(self.ctx.send.call_count, 2)
        todos = self.ctx.base / "dashboard" / "todos.md"
        self.assertEqual(todos.read_text(encoding="utf-8").count("garden"), 1)
        self.assertEqual(self.paused("mobile")[0]["outcome"], "acknowledged")
        bridge.message("text", Content="继续")
        self.assertEqual(bridge.outbound.call_count, 2)
        self.assertIn("No action was repeated", str(bridge.outbound.call_args))
        self.assertEqual(self.ctx.send.call_count, 2)
        self.assertEqual(todos.read_text(encoding="utf-8").count("garden"), 1)
