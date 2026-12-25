"""Offline, bounded handoff and long tool-result regression tests."""
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from app import api_tool_loop
from app.context_ledger import ContextLedger, compact_excerpts
from app.tool_budget import READ_RESULT, budget_receipt, micro_compact_messages, read_result_page


class LongContextTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(root)}))
        self.db = ContextLedger(root / "fixture.db")
        self.addCleanup(self.db.close)

    def append(self, request, answer="debug " * 800, **kwargs):
        return self.db.append_turn(origin="local", channel="desktop", engine="codex", model="fixture",
                                   user_text=request, assistant_text=answer, **kwargs)

    def test_ephemeral_seed_and_three_compactions_retain_early_revisions(self):
        opening = ("架构用 Adapter12", "更正为 Adapter27", "否决缓存 Layer31", "限定单线程52", "禁用上传63")
        card = ""
        for i in range(1, 241):
            self.append(opening[i - 1] if i <= len(opening) else f"排错第{i}轮")
            if i in (6, 64, 240):
                seed, cost = self.db.build_seed_context("desktop", resume_adjacent=True)
                self.assertLessEqual(cost, 4000)
                self.assertIn(f"排错第{i}轮", seed)
                for request in opening:
                    self.assertEqual(seed.count(request), 1)
                self.assertLess(seed.index(opening[0]), seed.index(opening[1]))
            if i % 80 == 0:
                card = compact_excerpts(card, self.db.get_turns_since(i - 80))
                self.assertLessEqual(len(card), 1600)
                for request in opening:
                    self.assertIn(request, card)
                self.assertIn(f"排错第{i}轮", card)
        self.assertNotIn(opening[0], self.db.build_seed_context("desktop", channel_only=True)[0])
        self.db.save_working_memory(card, self.db.latest_seq())
        seed, _ = self.db.session_handoff("desktop", "gemini", None)
        self.assertIn(opening[2], seed)
        self.assertEqual(self.db.get_turns_since(120, limit=1)[0]["assistant_text"], ("debug " * 800).strip())
        self.db.mark_channel_reset("desktop")
        self.append("新话题")
        self.assertNotIn(opening[0], self.db.session_handoff("desktop", "gemini", None)[0])

    def test_large_latest_reply_and_topic_floor(self):
        self.append("old-project")
        self.db.mark_channel_reset("desktop")
        self.append("new-project")
        self.append("current-correction", "输出" * 30000 + "tail")
        seed, cost = self.db.build_seed_context("desktop", resume_adjacent=True)
        self.assertLessEqual(cost, 4000)
        for marker in ("new-project", "current-correction", "tail", "摘录"):
            self.assertIn(marker, seed)
        self.assertNotIn("old-project", seed)
        delta, cost = self.db.build_delta_context("desktop", "gemini")
        self.assertLessEqual(cost, 4000)
        self.assertIn("tail", delta)
        self.assertNotIn("old-project", delta)

    def test_api_handoff_excludes_shared_card_and_other_channel_tail(self):
        self.append("desktop-only", "noted")
        for i in range(6):
            self.db.append_turn(origin="local", channel="mobile", engine="agy", model="fixture",
                                user_text=f"mobile-private-{i}", assistant_text="private response")
        self.db.save_working_memory("shared-private", self.db.latest_seq())
        seed, _ = self.db.build_seed_context("desktop", channel_only=True, resume_adjacent=True)
        self.assertIn("desktop-only", seed)
        self.assertNotIn("private", seed)
        self.db.mark_channel_reset("desktop")
        self.assertEqual(self.db.build_seed_context("desktop", channel_only=True), ("", 0))


def _call(protocol, name, args, ident):
    if protocol == "gemini":
        call = {"functionCall": {"name": name, "args": args, "id": ident}}
        return {"candidates": [{"content": {"parts": [call]}}]}
    if protocol == "anthropic":
        return {"content": [{"type": "tool_use", "id": ident, "name": name, "input": args}]}
    function = {"name": name, "arguments": json.dumps(args)}
    if protocol == "openai_responses":
        return {"output": [{"type": "function_call", "call_id": ident, **function}]}
    return {"choices": [{"message": {"tool_calls": [{"id": ident, "function": function}]}}]}


class ResultPageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def test_read_back_only_when_requested_across_transports(self):
        for protocol, field in (("openai", "messages"), ("openai_responses", "input"),
                                ("anthropic", "messages"), ("gemini", "contents")):
            with self.subTest(protocol=protocol):
                count = 0
                raw = "文本" * 4200 + "END_241"
                source = ({"data": {"text": raw, "path": str(self.root / "private.txt"), "external": True}}
                          if protocol in {"anthropic", "gemini"} else {"output": raw})

                def send(request):
                    nonlocal count
                    count += 1
                    tools = json.dumps(request["tools"])
                    if count == 1:
                        self.assertNotIn(READ_RESULT, tools)
                        return _call(protocol, "local_workspace", {"action": "read", "path": "f.txt"}, "a")
                    self.assertIn(READ_RESULT, tools)
                    item = request[field][-1]
                    if protocol == "anthropic":
                        receipt = json.loads(item["content"][0]["content"])
                    elif protocol == "gemini":
                        receipt = item["parts"][0]["functionResponse"]["response"]
                    else:
                        receipt = json.loads(item.get("output") or item["content"])
                    last = str(receipt)
                    self.assertNotIn("private.txt", last)
                    if count == 2:
                        self.assertNotIn("END_241", last)
                        key, offset = re.search(r'path="([^"]+)" offset=(\d+)', last).groups()
                        self.assertIn(key, tools)
                        return _call(protocol, READ_RESULT, {"path": key, "offset": int(offset)}, "b")
                    self.assertIn("END_241", last)
                    return "fixture reply"

                schema = {"name": "local_workspace", "parameters": {"type": "object"}}
                with mock.patch.object(api_tool_loop, "get_api_tool_schemas", return_value=[schema]), \
                        mock.patch.object(api_tool_loop, "execute_structured_tool",
                                          return_value={"ok": True, "tainted": True, **source}) as execute:
                    result = await api_tool_loop.run_api_tool_loop(
                        send, {field: []}, protocol=protocol, endpoint="offline", data_dir=self.root)
                self.assertEqual(result, "fixture reply")
                self.assertEqual(count, 3)
                execute.assert_called_once()

    def test_references_are_turn_local_and_immutable(self):
        pages = {}
        raw = "长" * 13000 + "original"
        preview = budget_receipt("fixture", {"ok": True, "output": raw}, self.root, pages)
        self.assertLessEqual(len(preview["output"]), 6000)
        key, = pages
        archive = self.root / key
        self.assertEqual(archive.read_text(encoding="utf-8"), raw)
        archive.write_text("replacement", encoding="utf-8")
        self.assertEqual(read_result_page(pages, {"path": key, "offset": 13000})["output"], "original")
        self.assertFalse(read_result_page({}, {"path": key})["ok"])
        for args in ({"path": "../" + key}, {"path": str(archive)}, {"path": key, "offset": -1},
                     {"path": key, "offset": True}, {"path": key, "file": "private.txt"}):
            self.assertFalse(read_result_page(pages, args)["ok"])

    def test_gemini_compaction_keeps_function_pairing(self):
        parts = [{"functionResponse": {"name": "read", "id": str(i), "response": {"text": "raw"}}}
                 for i in range(5)]
        original = [{"role": "user", "parts": parts}]
        trimmed = micro_compact_messages(original)[0]["parts"]
        self.assertEqual(trimmed[2:], parts[2:])
        self.assertEqual(trimmed[0]["functionResponse"], {"name": "read", "id": "0", "response": {"archived": True}})
        self.assertIn("raw", str(parts[0]))
