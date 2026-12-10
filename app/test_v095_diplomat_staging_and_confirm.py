"""Regression suite for v0.9.5 diplomatic staging, model-footer PEER_SEND & pronoun confirmation."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import diplomat_orchestrator as diplomat
from core.identity import ensure_agent_identity, upsert_peer
from core.peer_settings import save_relay_settings


class DiplomatStagingAndConfirmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.peer_dir = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        ensure_agent_identity(self.data_dir)
        friday = ensure_agent_identity(self.peer_dir)
        self.friday = upsert_peer(
            friday["instance_id"], friday["pubkey_hex"], "星期五", "乐意", data_dir=self.data_dir
        )
        save_relay_settings("http://127.0.0.1:18443", False, data_dir=self.data_dir)
        self.session = SimpleNamespace(pending_diplomat=None, recent_dialogue=[], recent_attachments=[])

    def test_exact_screenshot_flow_give_msg_then_send_to_it(self) -> None:
        """Reproduces the exact screenshot: '给星期五发条消息，就说在测试' -> '发给它'."""
        preview = asyncio.run(
            diplomat.handle_diplomatic_turn(self.session, "给星期五发条消息，就说在测试", data_dir=self.data_dir)
        )
        self.assertIsInstance(preview, str)
        self.assertIn("📤 待发件", preview)
        self.assertIn("星期五", preview)
        self.assertIn("正文：在测试", preview)
        self.assertIsNotNone(self.session.pending_diplomat)
        self.assertEqual(self.session.pending_diplomat["text"], "在测试")

        with mock.patch.object(diplomat, "send_diplomatic_envelope", return_value={"wecom_delivered": True}) as send_mock:
            sent = asyncio.run(
                diplomat.handle_diplomatic_turn(self.session, "发给它", data_dir=self.data_dir)
            )
        send_mock.assert_called_once()
        self.assertIn("已通过加密专线发往「星期五", sent)
        self.assertIsNone(self.session.pending_diplomat)

    def test_finish_peer_tool_proposal_parses_above_model_signature_footer(self) -> None:
        """Reproduces '[PEER_SEND:...]\n——Gemini 4 Hydrogen (Medium)' leaking raw onto screen."""
        llm_output = (
            f"已备好发给「星期五」（{self.friday['short_id']}）的消息草稿，正文为「在测试」，确认后即可发出。\n"
            f'[PEER_SEND:{{"target":"{self.friday["short_id"]}","text":"在测试"}}]\n'
            "——Gemini 4 Hydrogen (Medium)"
        )
        staged = diplomat.finish_peer_tool_proposal(self.session, llm_output, data_dir=self.data_dir)
        self.assertIsNotNone(staged)
        self.assertNotIn("[PEER_SEND:", staged)
        self.assertIn("📤 待发件 · 收件管家：星期五", staged)
        self.assertIsNotNone(self.session.pending_diplomat)

        # Confirming with diverse natural phrases ('发出去', '好的，发吧', '发给他') must all match
        for phrase in ("发给它", "发给他", "发给她", "发出去", "好的，发吧", "确认", "send it"):
            with self.subTest(phrase=phrase):
                diplomat.finish_peer_tool_proposal(self.session, llm_output, data_dir=self.data_dir)
                with mock.patch.object(diplomat, "send_diplomatic_envelope", return_value={"wecom_delivered": False}):
                    res = asyncio.run(diplomat.handle_diplomatic_turn(self.session, phrase, data_dir=self.data_dir))
                self.assertIn("已通过加密专线发往", res)
                self.assertIsNone(self.session.pending_diplomat)

    def test_natural_variants_and_non_peer_daily_chat_safety(self) -> None:
        for text, expected_body in (
            ("跟星期五说一声今晚晚点回", "今晚晚点回"),
            ("帮我给星期五带句话，让她更新一下后台", "让她更新一下后台"),
            ("转告星期五，就说云端已升级", "云端已升级"),
        ):
            with self.subTest(text=text):
                res = asyncio.run(diplomat.handle_diplomatic_turn(self.session, text, data_dir=self.data_dir))
                self.assertIn(f"正文：{expected_body}", res)

        # Daily non-peer conversation ('跟你说一下我的计划' or '给张三发封邮件说改好了') must NOT hijack into '没有找到这位管家'
        self.session.pending_diplomat = None
        self.assertIsNone(
            asyncio.run(diplomat.handle_diplomatic_turn(self.session, "跟你说一下我的计划", data_dir=self.data_dir))
        )
        self.assertIsNone(
            asyncio.run(diplomat.handle_diplomatic_turn(self.session, "告诉导师一声论文初稿改好了", data_dir=self.data_dir))
        )

    def test_pronoun_delivery_without_pending_resolves_recent_peer_or_guides_cleanly(self) -> None:
        fresh = SimpleNamespace(pending_diplomat=None, recent_dialogue=[], recent_attachments=[])
        msg = asyncio.run(diplomat.handle_diplomatic_turn(fresh, "把测试结果发给它", data_dir=self.data_dir))
        self.assertEqual(msg, "请指明要发给哪位已配对管家（例如：发给星期五）。")

        fresh.recent_dialogue.append(("星期五在不在线", "星期五当前在线。"))
        staged = asyncio.run(diplomat.handle_diplomatic_turn(fresh, "把测试结果发给它", data_dir=self.data_dir))
        self.assertIn("📤 待发件 · 收件管家：星期五", staged)
        self.assertEqual(fresh.pending_diplomat["text"], "把测试结果")


if __name__ == "__main__":
    unittest.main()
