"""Transport and session integration using only synthetic data."""
import asyncio
from pathlib import Path
import json
import os
import sys
import tempfile
import threading
from unittest import TestCase, mock

from app import backends, config, desktop_actions, runners, semantic_router, tools
from app.test_desktop_actions import calls
from core.task_journal import save_task_checkpoint


class Isolated(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.base), "JARVIS_LANG": "en",
            "JARVIS_IDENTITY_ANCHOR_PATH": "off", "JARVIS_AUTO_BOOTSTRAP": "0",
        }))


class ContextTests(Isolated):
    def test_desktop_triage_minimizes_secondary_context(self):
        with mock.patch.object(semantic_router, "_remote", return_value=None) as remote:
            semantic_router.classify_turn_intent("帮我整理一份目录", desktop_turn=True,
                recent_dialogue=[("old", "withdrawn")], allow_network_in_test=True)
            remote.assert_not_called()
            semantic_router.classify_turn_intent("帮我整理一份目录", desktop_turn=True, has_attachments=True,
                last_route_summary={"slot": "research", "model": "foreign", "effort": "medium"},
                recent_dialogue=[("old", "withdrawn")], allow_network_in_test=True)
        remote.assert_called_once()
        context = remote.call_args.args[0]
        self.assertEqual(context["last_route_summary"], {"slot": "research"})
        self.assertEqual(context["recent_dialogue"], "")

    def test_explicit_control_and_locked_desktop_stay_local(self):
        with mock.patch.object(semantic_router, "_remote") as remote:
            for mode, text in (("auto", "恢复自动模式"), ("auto", "新话题，聊聊围棋。"),
                              ("auto", "改用 Gemini 帮我写一句开场白。"),
                              ("gpt", "Explain what Gemini means.")):
                semantic_router.classify_turn_intent(text, current_mode=mode, desktop_turn=True,
                                                     allow_network_in_test=True)
            remote.assert_not_called()

    def test_api_prompt_matches_transport_and_keeps_content(self):
        memory = self.base / "memory"
        memory.mkdir(exist_ok=True)
        (memory / "profile.md").write_text("SYNTHETIC_STYLE", encoding="utf-8")
        with mock.patch.object(tools, "_api_tool_names", return_value={"notify_wechat"}) as inventory:
            sys_prompt, _ = config.build_cold_start_prompt(
                "hello", api_mode=True, split_layout=True, vault_cards=[("sample.md", "SYNTHETIC_FACT")])
        inventory.assert_not_called()
        self.assertNotIn(self.base.as_posix(), sys_prompt)
        self.assertIn("SYNTHETIC_STYLE", sys_prompt)
        self.assertIn("SYNTHETIC_FACT", sys_prompt)
        self.assertIn("functions attached", sys_prompt)


class DesktopIntegration(Isolated):
    def setUp(self):
        super().setUp()
        route = backends.RouteDecision("domestic", "sample", "medium", "Fixture", "offline")
        self.enterContext(mock.patch.multiple(
            backends, is_fullscreen_or_game_active=mock.Mock(return_value=(False, "")),
            _prefetch_memory_drawer_context=mock.Mock(return_value=""), _snapshot_core_files=mock.Mock(return_value={}),
            _detect_and_revert_core_changes=mock.Mock(return_value=[]), _runtime_identity_note=mock.Mock(return_value=""),
            match_vault_cards=mock.Mock(return_value=[]), build_unlit_skill_hint=mock.Mock(return_value=""),
            append_blackbox=mock.Mock(), decide_route=mock.Mock(return_value=route),
            reuse_route_for_quota=mock.Mock(return_value=route),
        ))
        self.enterContext(mock.patch.object(tools, "find_python_cli", return_value=sys.executable))
        self.enterContext(mock.patch.object(backends.SessionOrchestrator, "_safe_memory_guard",
                                            new=mock.AsyncMock(return_value={})))
        self.enterContext(mock.patch.object(runners, "get_setting", side_effect=lambda *a, **kw:
                                            "https://example.invalid/v1" if "default" in kw else "fixture-key"))
        self.send = self.enterContext(mock.patch.object(runners.DomesticOpenAIRunner, "_call_sync"))
        self.orch = backends.SessionOrchestrator(backends.HudSettings(mode="auto"),
                  ledger_path=self.base / "test.db", deferred_maint_file=self.base / "maint.json")
        self.addCleanup(self.orch.shutdown)
        self.orch._build_execution_chain = lambda primary, **kw:(primary,)

    def submit(self, text):
        finished = threading.Event()
        replies, errors = [], []
        self.orch.submit(text, lambda t:(replies.append(t), finished.set()),
                         lambda e:(errors.append(e), finished.set()))
        self.assertTrue(finished.wait(20))
        self.assertEqual(errors, [])
        return replies[0]

    def append(self, text, channel="desktop"):
        ledger = self.orch._ensure_ledger()
        seq, _ = ledger.append_turn(origin="local", channel=channel, engine="codex",
                                    model="offline-engine", user_text=text,
                                    assistant_text="Noted", session_ref="other-model")
        return seq

    def compact(self, channel="desktop"):
        future = asyncio.run_coroutine_threadsafe(
            self.orch._run_background_compaction(channel, "fixture"), self.orch._loop)
        return future.result(timeout=10)

    def test_cross_provider_correction_and_reference(self):
        self.append("Choice A = alpha-21. Choice B = beta-32.")
        self.append("Update the second choice to coral-86.")
        self.send.return_value = "fixture response"
        self.submit("还是按刚才第二种方案来")
        sent = json.dumps(self.send.call_args.args[3], ensure_ascii=False)
        self.assertIn("还是按刚才第二种方案来", sent)
        self.assertIn("beta-32", sent)
        self.assertIn("coral-86", sent)
        self.assertLess(sent.index("beta-32"), sent.index("coral-86"))

    def test_warm_model_sees_current_topic_once(self):
        self.send.side_effect = ["Choice A Alpha12 or Choice B River79.", "fixture response"]
        self.submit("Help me choose a color for a notice.")
        self.submit("选刚才第二个，背景再浅一点")
        sent = json.dumps(self.send.call_args.args[3], ensure_ascii=False)
        self.assertEqual(sent.count("River79"), 1)

    def test_compaction_respects_reset(self):
        ledger = self.orch._ensure_ledger()
        seq = self.append("OldAnchor77")
        ledger.save_working_memory("OldAnchor77", seq)
        ledger.mark_channel_reset("desktop")
        self.append("NewAnchor45")
        self.assertTrue(self.compact())
        seed = ledger.build_seed_context("desktop")[0]
        self.assertIn("NewAnchor45", seed)
        self.assertNotIn("OldAnchor77", seed)
        self.assertIn("OldAnchor77", ledger.build_seed_context("mobile")[0])
        self.assertTrue(ledger.search_turns("OldAnchor77"))

    def test_other_channel_compaction_cannot_revive_old_topic(self):
        ledger = self.orch._ensure_ledger()
        self.append("Dormant93")
        ledger.mark_channel_reset("desktop")
        self.append("Current41", channel="mobile")
        self.assertTrue(self.compact("mobile"))
        seed = ledger.build_seed_context("desktop")[0]
        delta = ledger.build_delta_context("desktop", "fixture", max_tokens=1)[0]
        for text in (seed, delta):
            self.assertNotIn("Dormant93", text)
            self.assertIn("Current41", text)

    def test_local_compaction_pages_to_snapshot_and_keeps_the_source(self):
        ledger = self.orch._ensure_ledger()
        self.append("Opening10")
        for i in range(169):
            self.append(f"Entry{i} " + "long text " * 30 + f"Tail{i}")
        with mock.patch.dict(os.environ, {"DOMESTIC_API_KEY": "offline-only"}), \
                mock.patch("urllib.request.build_opener", side_effect=AssertionError("No network")) as network:
            self.assertTrue(self.compact())
            network.assert_not_called()
        wm = ledger.get_working_memory()
        self.assertLessEqual(len(wm["summary_text"]), 1600)
        self.assertEqual(wm["covered_until_seq"], ledger.latest_seq())
        for text in ("Opening10", "Entry168", "Tail168"):
            self.assertIn(text, wm["summary_text"])
        self.assertIn("Tail92", ledger.search_turns("Entry92")[0]["user_text"])
        self.append("Updated31")
        self.assertTrue(self.compact())
        card = ledger.get_working_memory()["summary_text"]
        self.assertIn("Opening10", card)
        self.assertIn("Updated31", card)
        self.assertLessEqual(len(card), 1600)

    def test_failed_page_does_not_advance_working_summary(self):
        ledger = self.orch._ensure_ledger()
        for i in range(82):
            self.append(f"Entry{i}")
        with mock.patch.object(self.orch, "_summarize_for_working_memory_sync", side_effect=["first", ""]):
            self.assertFalse(self.compact())
        self.assertEqual(ledger.get_working_memory()["covered_until_seq"], 0)

    def test_reset_during_summary_does_not_drop_new_session(self):
        ledger = self.orch._ensure_ledger()
        self.append("PreReset29")
        def change_topic(*unused):
            ledger.mark_channel_reset("desktop")
            new_seq = self.append("PostReset31")
            ledger.save_session("desktop", "fixture", conversation_id="new-session",
                                last_seq_seen=new_seq, est_context_tokens=82)
            return "PreReset29"
        with mock.patch.object(self.orch, "_summarize_for_working_memory_sync", side_effect=change_topic):
            self.compact()
        self.assertEqual(ledger.get_session("desktop", "fixture")["conversation_id"], "new-session")
        self.assertNotIn("PreReset29", ledger.build_seed_context("desktop")[0])

    def test_normal_checkpoint_is_preserved(self):
        save_task_checkpoint("UnresolvedDraft42", last_step="S1", data_dir=self.base)
        self.send.return_value = "fixture response"
        self.submit("继续")
        self.assertIn("UnresolvedDraft42", json.dumps(self.send.call_args.args[3]))

    def test_reset_retires_receipt_without_erasing_evidence(self):
        from app import api_tool_loop
        self.send.side_effect = [calls("openai", "garden"), "fresh session"]
        with mock.patch.object(api_tool_loop, "execute_structured_tool", side_effect=TimeoutError):
            self.assertIn("Outcome unknown", self.submit("添加待办 garden"))
        self.submit("新话题")
        self.assertNotIn("Outcome unknown", self.submit("继续"))
        self.assertIn("Outcome unknown", self.submit("/receipts"))

    def test_explicit_topic_reset_hides_old_text(self):
        self.send.side_effect = ["OldName87", "something else"]
        self.submit("Make a calendar.")
        self.submit("新话题")
        self.submit("What color is the sky?")
        self.assertNotIn("OldName87", json.dumps(self.send.call_args.args[3]))

    def test_repeated_reset_does_not_reuse_previous_card(self):
        ledger = self.orch._ensure_ledger()
        self.append("FirstTopic01")
        ledger.mark_channel_reset("desktop")
        self.append("SecondTopic02")
        self.assertTrue(self.compact())
        ledger.mark_channel_reset("desktop")
        self.append("ThirdTopic03")
        with mock.patch.object(self.orch, "_summarize_for_working_memory_sync",
                               return_value="Latest topic") as summarizer:
            self.assertTrue(self.compact())
        self.assertEqual(summarizer.call_args.args[0], "")
        seed = ledger.build_seed_context("desktop")[0]
        self.assertIn("Latest topic", seed)
        self.assertIn("ThirdTopic03", seed)
        self.assertNotIn("SecondTopic02", seed)

    def test_real_submit_receipt_and_explicit_repeat(self):
        self.send.side_effect = [calls("openai", "garden"), "Added.", calls("openai", "garden"), "Added."]
        for n in range(2):
            reply = self.submit("添加待办 garden")
            self.assertIn("Write verified", getattr(reply, "action_summary", ""), str(reply))
            self.assertIn("Write verified", self.submit("/receipts"))
            self.assertEqual((self.base / "dashboard" / "todos.md").read_text(encoding="utf-8").count("garden"), n + 1)
        self.assertEqual(self.send.call_count, 4)

    def test_unknown_then_continue_in_fullscreen_is_receipt_only(self):
        from app import api_tool_loop
        self.send.side_effect = [calls("openai", "garden")]
        with mock.patch.object(api_tool_loop, "execute_structured_tool", side_effect=TimeoutError):
            reply = self.submit("添加待办 garden")
        self.assertIn("Outcome unknown", reply)
        with mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(True, "game")):
            self.assertEqual(self.submit("继续"), reply)
        self.send.assert_called_once()
        self.assertIn("Outcome unknown", desktop_actions.recall(self.base, "en", interrupted_only=True))

    def test_cold_continue_uses_unreturned_receipt(self):
        turn = desktop_actions.DesktopTurn(self.base)
        turn.invoke(lambda *a, **kw: {"ok": True}, "batch", "todo_manage",
                    {"action": "add", "content": "sample"})
        self.assertIn("Outcome unknown", self.submit("继续"))
        self.send.assert_not_called()
        turn.returned()
        self.assertFalse(desktop_actions.recall(self.base, "en", interrupted_only=True))
        self.assertIn("Outcome unknown", desktop_actions.recall(self.base, "en"))

    def test_recovery_never_calls_provider(self):
        save_task_checkpoint("incomplete", action_turn="missing", data_dir=self.base)
        self.assertIn("No matching receipt", self.submit("继续"))
        self.send.assert_not_called()

    def test_normal_chat_has_no_write_receipt_or_new_journal(self):
        self.send.side_effect = ["The moon reflects sunlight."]
        reply = self.submit("What lights the moon?")
        self.assertIn("reflects", reply)
        self.assertEqual(reply.action_summary, "")
        self.assertFalse((self.base / "task_journal" / "desktop_actions.json").exists())
        self.assertIsNone(desktop_actions.CURRENT.get())
