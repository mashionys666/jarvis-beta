"""Offline structured-call receipts. Use temporary user data and synthetic model frames."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest import TestCase, mock

from app import api_tool_loop as loop, desktop_actions as actions, tools
from core import todo_receipts
from core.task_journal import save_task_checkpoint, load_task_checkpoint
from scripts import heartbeat


def calls(protocol, *values):
    details = [(str(n + 1), {"action": "add", "content": v}) for n, v in enumerate(values)]
    if protocol == "anthropic":
        return {"content": [{"type": "tool_use", "id": i, "name": "todo_manage", "input": a} for i, a in details]}
    if protocol == "gemini":
        parts = [{"functionCall": {"id": i, "name": "todo_manage", "args": a}} for i, a in details]
        return {"candidates": [{"content": {"parts": parts}}]}
    if protocol == "openai_responses":
        return {"output": [{"type": "function_call", "call_id": i, "name": "todo_manage",
                           "arguments": json.dumps(a)} for i, a in details]}
    tools = [{"type": "function", "id": i, "function": {
        "name": "todo_manage", "arguments": json.dumps(a)}} for i, a in details]
    return {"choices": [{"message": {"tool_calls": tools}}]}


class Receipts(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.base), "JARVIS_TEST_MODE": "1", "JARVIS_LANG": "en",
            "JARVIS_AUTO_BOOTSTRAP": "0", "JARVIS_IDENTITY_ANCHOR_PATH": "off",
        }))
        self.enterContext(mock.patch.object(tools, "find_python_cli", return_value=sys.executable))
        self.todo = self.base / "dashboard" / "todos.md"
        self.journal = self.base / "task_journal" / "desktop_actions.json"

    def run_api(self, turn, frames, protocol="openai", **options):
        schema = {"name": "todo_manage"}
        if protocol == "openai":
            schema = {"type": "function", "function": schema}
        field = {"openai_responses": "input", "gemini": "contents"}.get(protocol, "messages")
        send = mock.Mock(side_effect=frames)
        token = actions.CURRENT.set(turn)
        try:
            with mock.patch.object(loop, "get_api_tool_schemas", return_value=[schema]):
                return asyncio.run(loop.run_api_tool_loop(
                    send, {field: []}, endpoint="fixture", protocol=protocol, user_text="add tasks",
                    data_dir=self.base, **options))
        finally:
            actions.CURRENT.reset(token)

    def test_four_protocols_real_local_write_new_user_request(self):
        for i, protocol in enumerate(("openai", "openai_responses", "anthropic", "gemini"), 1):
            turn = actions.DesktopTurn(self.base)
            reply = self.run_api(turn, [calls(protocol, "synthetic entry"), "acknowledged"], protocol)
            self.assertEqual(reply, "acknowledged", turn.rows)
            self.assertEqual([r["status"] for r in turn.rows], ["verified"])
            raw = self.todo.read_text(encoding="utf-8")
            self.assertEqual(raw.count("synthetic entry"), i)
            self.assertNotIn("synthetic entry", self.journal.read_text(encoding="utf-8"))
            self.assertEqual(actions.recall(self.base, "en", turn.key), turn.summary())
            self.assertNotIn("jv-todo:", heartbeat._clean_summary(raw.splitlines()[-1]))

    def test_repeat_and_provider_rewrite_do_not_create_more_todos(self):
        turn = actions.DesktopTurn(self.base)
        self.run_api(turn, [calls("openai", "one"), "ok"])
        self.run_api(turn, [calls("openai", "one")])
        self.run_api(turn, [calls("anthropic", "one changed")], "anthropic")
        self.assertEqual(self.todo.read_text(encoding="utf-8").count("[ ]"), 1)
        self.assertTrue(turn.uncertain)

    def test_partial_failure_suppresses_unverified_completion(self):
        turn = actions.DesktopTurn(self.base)
        real = tools.execute_structured_tool
        def dispatch(name, args, **opts):
            if args["content"] == "two":
                raise TimeoutError
            return real(name, args, **opts)
        with mock.patch.object(loop, "execute_structured_tool", side_effect=dispatch):
            reply = self.run_api(turn, [calls("openai", "one", "two"), "BOTH DONE"])
        self.assertIn("Write verified", reply)
        self.assertIn("Outcome unknown", reply)
        self.assertEqual(reply, actions.recall(self.base, "en"))
        self.assertEqual(len(turn.rows), 2)
        self.assertNotIn("BOTH DONE", reply)
        again = actions.recall(self.base, "zh-CN")
        self.assertIn("已核实写入", again)
        self.assertIn("结果待核实", again)

    def test_lost_ack_readback_and_same_title_isolation(self):
        turn = actions.DesktopTurn(self.base)
        with mock.patch.object(actions, "present", return_value=False):
            self.run_api(turn, [calls("openai", "title")])
        self.assertTrue(turn.uncertain)
        self.assertIn("Write verified", actions.recall(self.base, "en", turn.key))
        next_turn = actions.DesktopTurn(self.base)
        with mock.patch.object(loop, "execute_structured_tool", return_value={"ok": True}):
            self.run_api(next_turn, [calls("openai", "title")])
        self.assertIn("Outcome unknown", actions.recall(self.base, "en", next_turn.key))

    def test_shared_nonce_requires_exact_unique_row(self):
        token = "1"*32
        marker = todo_receipts.marked("exact", token)
        self.todo.parent.mkdir(exist_ok=True)
        for lines in (["1. [ ] other " + marker], ["1. [ ] " + marker]*2, ["1. [x] " + marker]):
            self.todo.write_text("\n".join(lines), encoding="utf-8")
            self.assertFalse(todo_receipts.present(self.base, token, todo_receipts.checksum("exact")))

    def test_claim_is_durable_before_callback_and_survives_crash(self):
        turn = actions.DesktopTurn(self.base)
        def dying(*args, **kw):
            self.assertIn("pending", self.journal.read_text(encoding="utf-8"))
            raise SystemExit
        args = {"action": "add", "content": "task"}
        with self.assertRaises(SystemExit):
            turn.invoke(dying, "batch", "todo_manage", args)
        replay = actions.DesktopTurn(self.base)
        replay.key = turn.key
        result = replay.invoke(lambda *a, **kw:self.fail("duplicate"), "new", "todo_manage", args)
        self.assertFalse(result["ok"])
        self.assertIn("Outcome unknown", actions.recall(self.base, "en"))

    def test_non_authoritative_ok_and_pending_approval(self):
        turn = actions.DesktopTurn(self.base)
        call = lambda *a, **kw: {"status": "confirmation_required", "ok": False, "message": "confirm"}
        result = turn.invoke(call, "b", "todo_manage", {"action": "ack", "keyword": "example"})
        self.assertEqual(result["message"], "confirm")
        self.assertEqual(turn.rows[0]["status"], "approval")
        turn.invoke(lambda *a, **kw:{"ok": True}, "b", "todo_manage", {"action": "mute", "keyword": "example"})
        self.assertEqual(turn.rows[1]["status"], "reported")

    def test_cancelled_or_disabled_after_queueing(self):
        for revoke in (False, True):
            with mock.patch.object(tools, "_api_tool_names", side_effect=[{"todo_manage"}, set() if revoke else {"todo_manage"}]), \
                    mock.patch.object(tools.jarvis_proc, "run") as launcher:
                result = tools.execute_structured_tool(
                    "todo_manage", {"action": "add", "content": "sample"},
                    data_dir=self.base, still_active=lambda:revoke)
                self.assertEqual(result["status"], "blocked")
                launcher.assert_not_called()

    def test_tainted_and_disabled_rechecked(self):
        for tainted in (False, True):
            turn = actions.DesktopTurn(self.base)
            allowed = {"todo_manage"} if tainted else set()
            with mock.patch.object(tools, "_api_tool_names", return_value=allowed):
                self.run_api(turn, [calls("openai", "one")], tainted=tainted)
            self.assertEqual(turn.rows[0]["status"], "blocked")
            self.assertFalse(self.todo.exists())

    def test_corrupt_journal_and_mismatched_root_fail_closed(self):
        self.journal.parent.mkdir(exist_ok=True)
        self.journal.write_text("[", encoding="utf-8")
        handler = mock.Mock()
        for base in (self.base, self.base / "other"):
            turn = actions.DesktopTurn(self.base)
            turn.invoke(handler, "b", "todo_manage", {"action": "add", "content": "text"}, data_dir=base)
            self.assertTrue(turn.uncertain)
        handler.assert_not_called()

    def test_missing_or_evicted_claim_cannot_reopen_an_active_write(self):
        turn = actions.DesktopTurn(self.base)
        args = {"action": "add", "content": "unique"}
        handler = mock.Mock(side_effect=TimeoutError)
        turn.invoke(handler, "first", "todo_manage", args)
        data = json.loads(self.journal.read_text(encoding="utf-8"))
        for i in range(127):
            data["turns"][str(i)] = data["turns"][turn.key]
        data["interrupted"] = "126"
        self.journal.write_text(json.dumps(data), encoding="utf-8")
        fresh = actions.DesktopTurn(self.base)
        fresh.invoke(handler, "next", "todo_manage", args)
        stored = json.loads(self.journal.read_text(encoding="utf-8"))["turns"]
        self.assertEqual(len(stored), 128)
        self.assertIn(fresh.key, stored)
        self.assertNotIn(turn.key, stored)
        turn.invoke(handler, "retry", "todo_manage", args)
        self.assertEqual(handler.call_count, 2)
        self.assertEqual(turn.rows[-1]["status"], "fault")

    def test_action_boundary_in_all_protection_lists(self):
        from app.orchestrator_helpers import PROTECTED_CORE_FILES, ROOT_DIR
        from core.isolation_guard import ACTION_BOUNDARY_PATHS, RING0_PROTECTED_REL_PATHS
        from core.self_evolve import CRITICAL_CHARTER_PATHS
        self.assertIn("app/desktop_actions.py", ACTION_BOUNDARY_PATHS)
        self.assertIn("core/todo_receipts.py", ACTION_BOUNDARY_PATHS)
        for rel in ACTION_BOUNDARY_PATHS:
            self.assertIn(rel, RING0_PROTECTED_REL_PATHS)
            self.assertIn(rel, CRITICAL_CHARTER_PATHS)
            self.assertIn(ROOT_DIR / rel, PROTECTED_CORE_FILES)

    def test_concurrent_attempts_claim_once(self):
        gate = threading.Barrier(4)
        handler = mock.Mock(return_value={"ok": True})
        turn = actions.DesktopTurn(self.base)
        def race(i):
            gate.wait(timeout=5)
            return turn.invoke(handler, str(i), "todo_manage", {"action": "add", "content": "example"})
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(race, range(4)))
        handler.assert_called_once()

    def test_chat_readonly_and_tool_budget(self):
        turn = actions.DesktopTurn(self.base)
        self.assertEqual(self.run_api(turn, ["hello"]), "hello")
        self.assertTrue(turn.api)
        read = mock.Mock(return_value={"ok": True})
        turn.invoke(read, "b", "todo_manage", {"action": "list"})
        read.assert_called_once()
        self.assertFalse(self.journal.exists())
        self.assertFalse(turn.rows)

    def test_checkpoint_is_local_and_optional(self):
        save_task_checkpoint("task", data_dir=self.base)
        self.assertNotIn("action_turn", load_task_checkpoint(data_dir=self.base))
        save_task_checkpoint("task", action_turn="demo", data_dir=self.base)
        self.assertEqual(load_task_checkpoint(data_dir=self.base)["action_turn"], "demo")
