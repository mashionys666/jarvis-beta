"""Discovery, composition and delivery. Synthetic data, no provider or recipient."""
import asyncio
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

from app import api_tool_loop, desktop_actions, owner_wechat, personal_ledger, tools, work_manual
from app.test_action_integration import Isolated
from app.test_work_manual import _call
from app.tool_budget import model_receipt
from core import skill_governance, work_methods


class SkillFlows(Isolated):
    def setUp(self):
        super().setUp()
        self.base = self.base.resolve()
        self.enterContext(patch.dict(os.environ, {
            "JARVIS_MANAGED_TURN": "", "JARVIS_DISABLED_TOOLS": "",
            "JARVIS_BUTLER_RUNTIME_DIR": str(self.base / "runtime"),
        }))
        self.enterContext(patch.object(tools, "_paired_peer_aliases", return_value=()))
        self.enterContext(patch.object(tools, "_available_tools", return_value={"notify_wechat"}))
        self.enterContext(patch.object(owner_wechat, "_destination",
                                       return_value=owner_wechat._Destination("test", "test", None, "")))
        self.send = self.enterContext(patch("scripts.notify_wechat.send_wechat", return_value=(True, "test")))
        self.turn = desktop_actions.DesktopTurn(self.base, supervised=True)
        self.turn.approve = Mock(return_value=True)
        self.addCleanup(desktop_actions.CURRENT.reset, desktop_actions.CURRENT.set(self.turn))

    def seed(self):
        with personal_ledger.book(self.base) as book:
            book.record_entry("ledger", "咖啡0.30元", event_date="2026-01-01", category="PRIVATE")
            book.record_entry("ledger", "工资 +9", event_date="2026-01-31")
            book.record_entry("ledger", "coffee $5", event_date="2026-01-30")
            book.record_entry("ledger", "地铁5元", event_date="2026-02-01")

    def test_only_totals_are_safe_input(self):
        self.seed()
        def report(**kwargs):
            return tools.execute_structured_tool("memory_drawer", dict(
                action="report", period="2026-01", **kwargs), data_dir=self.base)
        totals = report(currency="CNY")
        self.assertFalse(totals["tainted"])
        self.assertEqual(json.loads(totals["output"]), {
            "period": "2026-01", "currencies": [{
                "currency": "CNY", "count": 2, "income": "9.00", "expense": "0.30", "net": "8.70"}]})
        self.assertEqual(json.loads(report()["output"])["currencies"][1]["net"], "-5.00")
        detail = report(currency="CNY", breakdown=True)
        self.assertIn("PRIVATE", detail["output"])
        self.assertTrue(detail["tainted"])
        self.assertFalse(report(currency="INVALID")["ok"])
        self.assertFalse(report(breakdown="false")["ok"])

    def test_projections_preserve_local_evidence_and_hide_native_paths(self):
        for name in ("local_workspace", "media_craft"):
            for external, path, expected in (
                (False, "workspace/sub/a.txt", "sub/a.txt"), (False, "private/a.txt", None),
                (True, "workspace/b.txt", None), (False, "workspace/../a.txt", None),
            ):
                native = str(self.base / path)
                raw = dict(ok=True, data=dict(path=native, bytes=8, external=external))
                result = model_receipt(name, "write", raw, self.base)
                self.assertEqual(result["data"].get("path"), expected)
                self.assertEqual(raw["data"]["path"], native)
        stored = dict(ok=True, output=json.dumps(dict(uid="32", drawer="notes", path="secret", content="text")))
        view = model_receipt("memory_drawer", "record", stored, self.base)
        self.assertEqual(json.loads(view["output"]), dict(uid="32", drawer="notes"))
        self.assertIn("secret", stored["output"])

    def test_pointer_requires_review_live_access_and_space(self):
        draft = work_methods.propose_method("end-shift", "Record a shift with supply counts.",
            "@tools memory_drawer local_workspace pc_control\nRecord counts and verify.",
            "Verified using sample counts.", data_dir=self.base)
        key = "@end-shift"
        def lookup(*extra, tainted=False):
            return work_manual.resolve_lookup({"ids": [key, *extra]},
                {key, "memory_drawer", "local_workspace", "timer_remind", "todo_manage"},
                self.base, tainted=tainted)
        self.assertFalse(lookup()[1]["ok"])
        authorization = dict(data_dir=self.base, expected_sha256=draft["content_sha256"])
        skill_governance.decide_skill_proposal(draft["id"], "approve", share_with_api=True, **authorization)
        self.assertEqual(lookup()[0], {"memory_drawer", "local_workspace"})
        self.assertFalse(lookup()[1]["executed"])
        self.assertFalse(lookup(tainted=True)[1]["ok"])
        self.assertEqual(lookup("timer_remind", "todo_manage")[0], {"timer_remind", "todo_manage", "memory_drawer"})
        with patch.object(tools, "_api_tool_names", return_value={"skill_forge", "local_workspace"}):
            self.assertEqual(lookup()[0], {"local_workspace"})
        skill_governance.decide_skill_proposal(draft["id"], "revoke_api", **authorization)
        self.assertFalse(lookup()[1]["ok"])
        self.assertFalse(self.turn.rows)

    def loop(self, frames, protocol="openai"):
        field = {"gemini": "contents", "openai_responses": "input"}.get(protocol, "messages")
        self.requests = []
        def next_frame(request):
            self.requests.append(json.dumps(request, ensure_ascii=False))
            return next(frames)
        return asyncio.run(api_tool_loop.run_api_tool_loop(
            next_frame, {field: []}, endpoint="offline-flow", protocol=protocol,
            user_text="汇总一月人民币收入减支出，存成文件发给我微信。", data_dir=self.base))

    def test_failed_write_cannot_send_same_named_old_file_in_batch(self):
        old = self.base / "workspace" / "old.txt"
        old.parent.mkdir(exist_ok=True)
        old.write_text("stale", encoding="utf-8")
        batch = _call("openai", "local_workspace", dict(action="write", path="old.txt", content="new"))
        send = _call("openai", "notify_wechat", dict(title="", body="", file="old.txt"), "two")
        batch["choices"][0]["message"]["tool_calls"].extend(send["choices"][0]["message"]["tool_calls"])
        with patch("app.local_workspace.run_local_workspace", side_effect=OSError("disk full")):
            self.loop(iter([batch]))
        self.assertEqual(old.read_text(encoding="utf-8"), "stale")
        self.turn.approve.assert_not_called()
        self.send.assert_not_called()

    def test_failed_read_stops_a_combined_batch_without_desktop(self):
        batch = _call("openai", "memory_drawer", dict(action="report", period="2026-04"))
        write = _call("openai", "local_workspace", dict(action="write", path="bad.txt", content="0"), "two")
        batch["choices"][0]["message"]["tool_calls"].extend(write["choices"][0]["message"]["tool_calls"])
        self.addCleanup(desktop_actions.CURRENT.reset, desktop_actions.CURRENT.set(None))
        with patch.object(api_tool_loop, "execute_structured_tool", return_value={"ok": False}) as run:
            answer = self.loop(iter([batch]))
        run.assert_called_once()
        self.assertIn("skipped", answer)

    def test_detail_cannot_authorize_a_write_even_after_a_safe_report(self):
        self.seed()
        args = dict(action="report", period="2026-01")
        self.loop(iter([_call("openai", "memory_drawer", dict(args, breakdown=True)),
                        _call("openai", "memory_drawer", args, "two"),
                        _call("openai", "local_workspace", dict(action="write", path="bad.txt", content="x"), "three")]))
        self.assertFalse((self.base / "workspace/bad.txt").exists())
        self.assertTrue(self.turn.uncertain)

    def deliver(self, protocol):
        self.seed()
        self.loop(iter([
            _call(protocol, "memory_drawer", dict(action="report", period="2026-01", currency="CNY")),
            _call(protocol, "local_workspace", dict(action="write", path="summary.txt", content="CNY 8.70"), "two"),
            _call(protocol, "notify_wechat", dict(action="send", title="", body="", file="summary.txt"), "three"),
        ]), protocol)
        self.assertEqual(len(self.requests), 3)
        self.assertIn("8.70", self.requests[1])
        for request in self.requests:
            self.assertNotIn("PRIVATE", request)
            self.assertNotIn(self.base.name, request)
        self.turn.approve.assert_called_once()
        self.send.assert_called_once()
        path = Path(self.send.call_args.kwargs["file_path"])
        self.assertEqual(path, self.base / "workspace/summary.txt")
        self.assertEqual(path.read_text(encoding="utf-8").strip(), "CNY 8.70")

    def test_openai(self):
        self.deliver("openai")

    def test_responses(self):
        self.deliver("openai_responses")

    def test_gemini(self):
        self.deliver("gemini")

    def test_anthropic(self):
        self.deliver("anthropic")
