"""Regression suite for v0.9.6 memory-continuous & LLM-tool-driven diplomatic drafts (zero hardcoded regex soup)."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import diplomat_orchestrator as diplomat
from app import tools
from core.identity import ensure_agent_identity, upsert_peer
from core.peer_settings import save_relay_settings


class DiplomatMemoryAndToolConfirmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.peer_dir = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        ensure_agent_identity(self.data_dir)
        friday = ensure_agent_identity(self.peer_dir)
        self.friday = upsert_peer(
            friday["instance_id"], friday["pubkey_hex"], "星期五", "乐意", data_dir=self.data_dir
        )
        save_relay_settings("http://127.0.0.1:18443", False, data_dir=self.data_dir)
        self.ledger = mock.Mock()
        self.session = SimpleNamespace(name="desktop", pending_diplomat=None, recent_dialogue=[], recent_attachments=[])

    def test_llm_tool_stage_above_model_footer_then_conversational_confirm_via_llm_tool(self) -> None:
        """
        End-to-end conversational flow without hardcoded regex enumeration:
        1. LLM stages via peer_send(stage) with trailing '——Gemini 4 Hydrogen (Medium)' footer -> parsed & staged cleanly.
        2. User replies '发给它' (or '改成明天见再看' etc.) -> regex pre-interceptor does NOT hijack with '没有找到这位管家';
           instead returns None so LLM receives format_pending_diplomat_hint() + full conversation memory.
        3. LLM calls peer_send(confirm) -> emits [PEER_CONFIRM] -> sends envelope & clears pending draft!
        """
        stage_res = tools.execute_structured_tool(
            "peer_send", {"action": "stage", "target": "星期五", "text": "在测试"}, data_dir=self.data_dir
        )
        self.assertEqual(stage_res["status"], "confirmation_required")
        llm_turn1_output = (
            f"已备好发给「星期五」（{self.friday['short_id']}）的消息草稿。\n"
            f"{stage_res['message']}\n"
            "——Gemini 4 Hydrogen (Medium)"
        )
        staged_card = diplomat.finish_peer_tool_proposal(self.session, llm_turn1_output, data_dir=self.data_dir)
        self.assertIsNotNone(staged_card)
        self.assertNotIn("[PEER_SEND:", staged_card)
        self.assertIn("📤 待发件 · 收件管家：星期五", staged_card)
        self.assertIsNotNone(self.session.pending_diplomat)

        # Regex pre-interceptor MUST NOT hijack conversational replies ('发给它', '改成晚上见再发给它') into '没有找到这位管家'!
        for natural_followup in ("发给它", "改成晚上八点见再发给它", "先别发给它，我再想想"):
            with self.subTest(followup=natural_followup):
                pre = asyncio.run(
                    diplomat.handle_diplomatic_turn(
                        self.session, natural_followup, data_dir=self.data_dir, ledger=self.ledger
                    )
                )
                self.assertIsNone(pre, "Pre-interceptor must yield conversational follow-ups to the LLM!")

        # Live pending draft state is injected into the LLM's context
        hint = diplomat.format_pending_diplomat_hint(self.session)
        self.assertIn("星期五", hint)
        self.assertIn("在测试", hint)
        self.assertIn("peer_send confirm", hint)

        # LLM understands '发给它' and invokes peer_send(action='confirm') (blocked if tainted!)
        blocked = tools.execute_structured_tool(
            "peer_send", {"action": "confirm"}, tainted=True, data_dir=self.data_dir
        )
        self.assertEqual(blocked["status"], "blocked")

        confirm_res = tools.execute_structured_tool(
            "peer_send", {"action": "confirm"}, tainted=False, data_dir=self.data_dir
        )
        self.assertEqual(confirm_res["status"], "confirmation_required")
        self.assertEqual(confirm_res["message"], "[PEER_CONFIRM]")

        with mock.patch.object(diplomat, "send_diplomatic_envelope", return_value={"wecom_delivered": True}) as send_mock:
            final_reply = diplomat.finish_peer_tool_proposal(
                self.session, f"好的，马上发出。\n{confirm_res['message']}\n——Gemini 4 Hydrogen (Medium)", data_dir=self.data_dir
            )
        send_mock.assert_called_once()
        self.assertIn("已通过加密专线发往「星期五", final_reply)
        self.assertIsNone(self.session.pending_diplomat)

    def test_pronoun_without_pending_defers_to_llm_instead_of_false_unpaired_error(self) -> None:
        """'把刚才那段发给它' without pending draft yields None to the LLM (which remembers who '它' is!) rather than '没有找到这位管家'."""
        res = asyncio.run(
            diplomat.handle_diplomatic_turn(self.session, "把刚才那段发给它", data_dir=self.data_dir, ledger=self.ledger)
        )
        self.assertIsNone(res)

    def test_fast_confirm_and_cancel_persist_to_dialogue_and_context_ledger(self) -> None:
        staged = asyncio.run(
            diplomat.handle_diplomatic_turn(
                self.session, "发给星期五：今晚七点开会", data_dir=self.data_dir, ledger=self.ledger
            )
        )
        self.assertIn("📤 待发件", staged)
        self.assertEqual(len(self.session.recent_dialogue), 1)
        self.assertEqual(self.ledger.append_turn.call_count, 1)

        with mock.patch.object(diplomat, "send_diplomatic_envelope", return_value={"wecom_delivered": False}):
            sent = asyncio.run(
                diplomat.handle_diplomatic_turn(self.session, "发吧", data_dir=self.data_dir, ledger=self.ledger)
            )
        self.assertIn("已通过加密专线发往", sent)
        self.assertEqual(len(self.session.recent_dialogue), 2)
        self.assertEqual(self.ledger.append_turn.call_count, 2)


if __name__ == "__main__":
    unittest.main()
