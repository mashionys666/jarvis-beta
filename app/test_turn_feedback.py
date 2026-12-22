"""Synthetic desktop/phone callbacks, including hidden reasoning and stale replies."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.cli_stream import CliResult
from app.mobile_gateway import build_wechat_slow_notice
from app import turn_feedback as feedback
from core.turn_feedback import Phase, ToolReturn, TurnFeedback


class FeedbackTests(unittest.TestCase):
    def test_finished_text_suppresses_a_late_interruption_but_never_hides_a_stall(self):
        now = [0.]
        slot = TurnFeedback(lambda: now[0])
        now[0] = 7.6
        slot.finishing()
        now[0] = 8.1
        self.assertEqual(slot.desktop(), "")
        self.assertAlmostEqual(slot.notice_delay(), 3.5)
        now[0] = 11.7
        self.assertEqual(slot.desktop(), "等待结果 · 11 秒")
        self.assertEqual(slot.notice_delay(), 0)
        slot.finishing()
        slot.observe(Phase.SEARCH)
        self.assertEqual(slot.notice_delay(), 0)

    def test_only_current_operations_justify_an_early_interrupt(self):
        now = [0.]
        slot = TurnFeedback(lambda: now[0])
        for phase in (Phase.WAIT, Phase.PROCESSING, Phase.COMPOSE):
            slot.observe(phase)
            self.assertFalse(slot.has_operation_progress())
        for phase in (Phase.ATTACHMENT, Phase.SEARCH, Phase.COMMAND, Phase.TOOL):
            slot.observe(phase)
            self.assertTrue(slot.has_operation_progress())
            now[0] += 21
            self.assertFalse(slot.has_operation_progress())
        slot.observe(ToolReturn.RECEIVED)
        self.assertFalse(slot.has_operation_progress())
        self.assertEqual(slot.mobile(), Phase.WAIT.text())
        slot.observe(Phase.COMPOSE)
        self.assertFalse(slot.has_operation_progress())

    def test_only_a_terminal_with_actual_text_can_quiet_a_notice(self):
        for stage, content, valid in (("commentary", "interim", False), ("final_answer", "  ", False),
                                      ("final_answer", "unverified answer", True)):
            signals = []
            result = CliResult("codex")
            token = feedback.TURN_EVENT.set(signals.append)
            try:
                message = dict(type="agent_message", phase=stage, text=content)
                result.feed((json.dumps(dict(type="item.completed", item=message)) + "\n").encode())
                self.assertIsNone(result.terminal_at)
                self.assertEqual(signals, [])
                result.feed(b'{"type":"turn.completed"}\n')
                stamp = result.terminal_at
                self.assertIsNotNone(stamp)
                result.feed(b'{"type":"turn.completed"}\n')
                self.assertEqual(result.terminal_at, stamp)
                self.assertEqual(signals, [feedback.FINAL_FRAME] if valid else [])
            finally:
                feedback.TURN_EVENT.reset(token)

    def test_short_turn_is_silent_and_late_event_is_not_reported_as_current(self):
        now = [0]
        slot = TurnFeedback(lambda: now[0])
        slot.observe(Phase.ATTACHMENT)
        self.assertEqual(slot.desktop(), "")
        now[0] = 8
        self.assertEqual(slot.desktop(), "查看附件 · 8 秒")
        slot.observe("private path")
        self.assertEqual(slot.desktop(), "")
        now[0] = 9
        slot.observe(Phase.SEARCH)
        self.assertEqual(slot.desktop(), "")
        now[0] = 13
        self.assertEqual(slot.desktop(), "查找资料 · 13 秒")
        now[0] = 26
        self.assertEqual(slot.desktop(), "")
        now[0] = 31
        self.assertEqual(slot.desktop(), "等待结果 · 31 秒")
        self.assertEqual(slot.mobile(english=True), Phase.WAIT.text(True))
        now[0] = 46
        self.assertEqual(slot.desktop(english=True), "Awaiting result · 46s")

    def test_only_observable_cli_metadata_can_reach_the_user(self):
        records = []
        token = feedback.TURN_EVENT.set(records.append)
        try:
            for vendor, frames in (
                ("codex", [
                    dict(type="item.started", item=dict(type="reasoning", text="private")),
                    dict(type="item.started", item=dict(type="command_execution", command="private")),
                    dict(type="item.completed", item=dict(type="command_execution", aggregated_output="private")),
                    dict(type="item.started", item=dict(type="web_search", query="private")),
                    dict(type="turn.completed"),
                    dict(type="item.started", item=dict(type="command_execution", command="too late")),
                ]),
                ("agy", [
                    dict(event="step_update", step_update=dict(step_type="tool", tool_name="private")),
                    dict(event="step_update", step_update=dict(step_type="agent_response", text_delta="private")),
                ]),
            ):
                result = CliResult(vendor)
                for frame in frames:
                    result.feed((json.dumps(frame) + "\n").encode())
                result.finish()
        finally:
            feedback.TURN_EVENT.reset(token)
        self.assertEqual(records, [Phase.COMMAND, ToolReturn.RECEIVED, Phase.SEARCH, Phase.TOOL, Phase.COMPOSE])
        self.assertNotIn("private", str(records))
        self.assertIsNone(feedback.phase_of("model secret"))

    def test_recorded_rapid_agy_tool_burst_preserves_every_receipt(self):
        now = [0.]
        slot = TurnFeedback(lambda: now[0])
        token = feedback.TURN_EVENT.set(slot.observe)
        try:
            def feed(step, state):
                feedback.observe_event("agy", {"event": "step_update", "step_update": {
                    "step_type": step, "state": state, "text_delta": "private", "tool_name": "private"}})
            now[0] = 5.43
            feed("user_input", "DONE")
            now[0] = 8
            self.assertIn("处理中", slot.desktop())
            for now[0] in (12.88, 12.9, 12.91):
                feed("tool", "ACTIVE")
                feed("tool", "DONE")
            self.assertEqual(slot.desktop(), "收到 3 次操作反馈 · 等待结果 · 12 秒")
            now[0] = 33.24
            feed("agent_response", "ACTIVE")
            self.assertEqual(slot.desktop(), "收到 3 次操作反馈 · 整理答复 · 33 秒")
            self.assertNotIn("private", slot.mobile())
        finally:
            feedback.TURN_EVENT.reset(token)

    def test_codex_rejection_is_not_success_or_a_final_message(self):
        now = [0]
        slot = TurnFeedback(lambda: now[0])
        token = feedback.TURN_EVENT.set(slot.observe)
        try:
            result = CliResult("codex")
            for item in (dict(type="agent_message", phase="commentary", text="unverified update"),
                         dict(type="command_execution", status="failed", command="private"),
                         dict(type="command_execution", exit_code=1),
                         dict(type="reasoning", text="private")):
                result.feed((json.dumps(dict(type="item.completed",item=item))+"\n").encode())
            now[0] = 10
            self.assertEqual(slot.desktop(), "收到 2 次操作反馈 · 2 次未成功 · 等待结果 · 10 秒")
            self.assertEqual(slot.mobile(english=True), Phase.WAIT.text(True))
            self.assertEqual(result.finish(), "")
            result.feed(b'{"type":"item.completed","item":{"type":"agent_message","phase":"final_answer","text":"ok"}}\n')
            self.assertEqual(result.finish(), "ok")
        finally:
            feedback.TURN_EVENT.reset(token)

    def test_wechat_returns_a_phase_only_for_the_owning_turn(self):
        first, other = TurnFeedback(), TurnFeedback()
        first.observe(Phase.SEARCH)
        with patch("app.mobile_gateway.get_lang", return_value="zh-CN"), \
             patch("app.mobile_gateway.get_owner_title", return_value="林先生"):
            self.assertIn(Phase.SEARCH.text(), build_wechat_slow_notice(feedback=first))
            self.assertNotIn(Phase.SEARCH.text(), build_wechat_slow_notice(feedback=other))

    def test_desktop_ticker_does_not_overwrite_streamed_answer(self):
        from app.jarvis_hud import JarvisHUD
        slot = Mock()
        slot.desktop.return_value = "synthetic"
        stream = SimpleNamespace(feedback=slot, preview="in flight")
        hud = SimpleNamespace(_busy=True, _busy_since_mono=1, _reply_stream=stream, _on_progress=Mock())
        self.assertFalse(JarvisHUD._refresh_busy_hint(hud, 20))
        hud._on_progress.assert_not_called()
        stream.preview = None
        self.assertTrue(JarvisHUD._refresh_busy_hint(hud, 21))
        hud._on_progress.assert_called_once_with("synthetic")


class DialogueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_cli_instructions_keep_permissions_without_duplication_or_family_bleed(self):
        from app import config
        from core.i18n import get_persona_prompt
        def copy(key):
            return get_persona_prompt(key, "zh-CN", data_dir=self.root, include_identity=False)
        with patch.object(config, "get_data_dir", return_value=self.root), \
             patch.object(config, "get_lang", return_value="zh-CN"), \
             patch.object(config, "_assemble_cold_start", side_effect=lambda b,*a,**kw: ("\n".join(b),"")):
            for vendor,other in (("gemini","openai"), ("openai","gemini")):
                result = config.build_cold_start_prompt("正文", include_agents=False, include_persona=False,
                                                       dialogue_family=vendor, time_context="")
                self.assertEqual(result.count(copy("dialogue_" + vendor)), 1)
                self.assertNotIn(copy("dialogue_" + other), result)
                self.assertNotIn(copy("cold_start_style").splitlines()[1], result)
                self.assertIn(copy("cold_start_execution"), result)
                self.assertIn(copy("cold_start_capability_gap"), result)
                self.assertIn("[ESCALATE:", result)
                self.assertIn("正文", result)

    def test_operator_preferences_and_task_specific_evidence_take_precedence(self):
        from app.style.policy import resolve_turn_style_policy
        def select(**kwargs):
            return resolve_turn_style_policy("不想说话了。", data_dir=self.root, **kwargs)
        for lang in ("zh-CN", "en"):
            policy = select(lang=lang)
            self.assertEqual(policy.prompt_directive, "")
            self.assertTrue(policy.adaptive_dialogue)
        for explicit in ("concise","detailed"):
            with patch("app.style.policy._preferred_style", return_value=explicit):
                self.assertFalse(select().adaptive_dialogue)
                self.assertTrue(select().prompt_directive)
        with patch("app.style.policy._followup_context", return_value="original data"):
            self.assertEqual(select(session=SimpleNamespace(last_topic_key="demo", turn_count=0)).prompt_directive,
                             "original data")
        self.assertFalse(select(background_plan=True).adaptive_dialogue)
        teaching = resolve_turn_style_policy("为什么会这样？", data_dir=self.root)
        self.assertEqual(teaching.prompt_directive, "")
        self.assertTrue(teaching.allow_visual_aid)


class ConcurrentFeedback(unittest.IsolatedAsyncioTestCase):
    async def test_cross_thread_submissions_preserve_distinct_contexts(self):
        loop = asyncio.get_running_loop()
        async def work(stage):
            await asyncio.sleep(0)
            feedback.CURRENT.get().observe(stage)

        orch = SimpleNamespace(submit=lambda stage: asyncio.run_coroutine_threadsafe(work(stage), loop))
        slots = [TurnFeedback(), TurnFeedback()]
        phases = [Phase.ATTACHMENT, Phase.SEARCH]
        pending = await asyncio.gather(*(asyncio.to_thread(
            feedback.submit_tracked, orch, slot, stage,
        ) for slot, stage in zip(slots, phases)))
        await asyncio.gather(*(asyncio.wrap_future(f) for f in pending))
        self.assertIsNone(feedback.CURRENT.get())
        self.assertEqual([s.mobile() for s in slots], [p.text() for p in phases])
