"""Production entry and restart checks, no network or personal data."""
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest import TestCase, mock
import json
import re

from app import backends, config, desktop_actions, runners, tools
from app import test_desktop_recovery as desktop, test_task_actions as tasks
from core import agenda, cloud_zoning
from core.special_dates import manage_special_dates
from core.task_journal import load_task_checkpoint, save_task_checkpoint
from scripts import memory_guard


def query():
    return {"choices": [{"message": {"tool_calls": [{"id": "days", "type": "function",
        "function": {"name": "special_dates", "arguments": '{"action":"upcoming","days":7}'}}]}}]}


def add(text):
    return {"choices": [{"message": {"tool_calls": [{"id": "write", "type": "function",
        "function": {"name": "todo_manage", "arguments": json.dumps(dict(
            action="add", content=text, date=date.today().isoformat()))}}]}}]}


class Main(TestCase):
    def setUp(self):
        f = desktop.Recovery()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.ask, self.send, self.root = f.submit, f.send, f.base
        self.path = self.root/"dashboard/todos.md"

    def seed(self):
        self.send.side_effect = [add("Exhibit743"), "Noted"]
        self.ask("添加待办 Exhibit743 今天")
        self.assertEqual(self.send.call_count, 2)
        return self.code()

    def code(self):
        return re.search(r"([a-f0-9]{12}) \(", self.ask("/agenda"))[1]

    def cold(self):
        return config.build_cold_start_prompt("agenda", api_mode=True, split_layout=True)[0]

    def cloud(self):
        return cloud_zoning.project(self.root).get(cloud_zoning.TODAY, "")

    def test_desktop_next_turn_and_scopes(self):
        token = self.seed()
        self.assertIn("Exhibit743", self.ask("我今天有啥安排？"))
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("local_open_todos", self.cold())
        self.assertNotIn("Exhibit743", self.cold())
        self.assertFalse(self.cloud())
        self.ask("/agenda context "+token)
        self.assertIn("Exhibit743", self.cold())
        self.assertNotIn("jv-todo:", self.cold())
        self.assertFalse(self.cloud())
        self.ask("/agenda cloud "+token)
        self.assertFalse(self.cloud(), "An earlier code must be stale after a scope change")
        self.ask("/agenda cloud "+self.code())
        self.assertIn("Exhibit743", self.cloud())
        self.assertNotIn("Exhibit743", self.cold())
        self.assertNotIn("jv-", self.cloud())
        self.ask("/agenda private "+self.code())
        self.assertFalse(self.cloud())
        self.assertNotIn("Exhibit743", self.cold())
        self.assertFalse((self.root/"dashboard/TODAY.md").exists())

    def test_cockpit_morning_and_local_list_strip_metadata(self):
        from scripts import heartbeat
        from scripts.build_cockpit import _parse_today_highlights
        self.ask("/agenda both "+self.seed())
        card = _parse_today_highlights(self.path)["todos"]
        morning = heartbeat._extract_recent_todos(date.today(), paths=(self.path,))
        result = tools.execute_structured_tool("todo_manage", {"action": "list"}, data_dir=self.root)
        self.assertTrue(result["ok"])
        for view in (card, morning, result["output"]):
            self.assertIn("Exhibit743", str(view))
            self.assertNotIn("jv-", str(view))

    def test_finish_and_archive(self):
        self.ask("/agenda both "+self.seed())
        self.assertIn("Exhibit743", self.cloud())
        self.ask("/agenda done "+self.code())
        self.assertFalse(self.cloud())
        self.assertNotIn("Exhibit743", self.cold())
        self.assertIn("[x]", self.path.read_text(encoding="utf-8"))
        with mock.patch.object(memory_guard, "_archive_lines", side_effect=OSError):
            with self.assertRaises(OSError):
                memory_guard._archive_local_todos()
        self.assertIn("Exhibit743", self.path.read_text(encoding="utf-8"))
        self.assertEqual(memory_guard._archive_local_todos(), 1)
        self.assertEqual(memory_guard._archive_local_todos(), 0)
        archive = "".join(p.read_text(encoding="utf-8") for p in (self.root/"logs").glob("????-??.md"))
        self.assertEqual(archive.count("Exhibit743"), 1)
        self.assertNotIn("jv-", archive)
        self.assertNotIn("Exhibit743", self.path.read_text(encoding="utf-8"))

    def test_legacy_todo_and_manual_agenda(self):
        from core.cron_plans import add_plan, list_plans
        add_plan("Check labels", "daily@23:59", "static_remind", "Private plan details", data_dir=self.root)
        original = list_plans(self.root)
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text("1. [ ] Legacy item "+date.today().isoformat(), encoding="utf-8")
        manual = self.path.with_name("TODAY.md")
        manual.write_text("- [ ] Manual item [ttl:2099-01-01]", encoding="utf-8")
        with mock.patch.object(tools, "_api_tool_names", return_value={"todo_manage", "plan_schedule"}):
            answer = self.ask("今天有什么安排？")
        for phrase in ("Manual item", "Legacy item", "23:59", "Check labels"):
            self.assertIn(phrase, answer)
        self.assertNotIn("Private plan details", answer)
        self.assertEqual(list_plans(self.root), original)
        self.ask("/agenda context "+self.code())
        self.assertIn("Legacy item", self.cold())
        self.assertNotIn("Legacy item", self.cloud())
        self.ask("/agenda done "+self.code())
        self.assertNotIn("Legacy item", self.cold())
        self.assertFalse(b"jv-" in manual.read_bytes())
        self.send.assert_not_called()

    def test_disabled_tool_and_invalid_commands(self):
        token = self.seed()
        with mock.patch.object(tools, "_api_tool_names", return_value=set()):
            self.assertIn("disabled", self.ask("/agenda both "+token))
            self.assertNotIn("Exhibit743", self.ask("今天有什么安排"))
        self.ask("/agenda cloud "+token+" more")
        self.assertFalse(self.cloud())
        self.assertNotIn("Exhibit743", self.cold())
        self.assertEqual(self.send.call_count, 2)

    def test_model_text_is_not_consent(self):
        self.send.side_effect = [add("Example [cloud] [context]"), "ok"]
        self.ask("添加待办 Example")
        self.assertTrue(self.path.exists())
        self.assertFalse(self.cloud())
        self.assertNotIn("Example", self.cold())

    def test_edit_invalidates_disclosure(self):
        self.ask("/agenda both "+self.seed())
        self.assertIn("Exhibit743", self.cloud())
        self.path.write_bytes(self.path.read_bytes().replace(b"Exhibit743", b"Edited743"))
        self.assertNotIn("Edited743", self.cold())
        self.assertFalse(self.cloud())

    def test_timeout_then_continue_targets_latest(self):
        save_task_checkpoint("OldMarker743", data_dir=self.root)
        self.send.side_effect = [TimeoutError(), "OK"]
        self.assertIn("No final reply", self.ask("Compare NewMarker743"))
        self.assertIn("NewMarker743", load_task_checkpoint(data_dir=self.root)["prompt"])
        self.ask("继续")
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("NewMarker743", str(self.send.call_args))
        self.assertNotIn("OldMarker743", str(self.send.call_args))

    def test_cli_no_second_submission(self):
        route = backends.RouteDecision("codex", "fixture", "medium", "Fixture", "offline")
        calls = []
        async def provider(_runner, prompt, *args, **kwargs):
            desktop_actions.CURRENT.get().arm_cli()
            calls.append(prompt)
            return "[ESCALATE:deep]"
        with mock.patch.object(backends, "decide_route", return_value=route), \
                mock.patch.object(backends, "build_escalated_route", return_value=route), \
                mock.patch.object(runners.CodexRunner, "ask", new=provider):
            self.assertIn("No final reply", self.ask("Compare fixture X743"))
            self.assertIn("No final reply", self.ask("继续"))
        self.assertEqual(len(calls), 1)

    def test_stale_calendar_blocks_dependent_write(self):
        manage_special_dates("set_prefs", data_dir=self.root, builtins_enabled=False)
        def response(*args, **kw):
            if self.send.call_count == 1:
                return query()
            if self.send.call_count == 2:
                manage_special_dates("add", data_dir=self.root, title="New", month=date.today().month,
                                     day=date.today().day)
                return add("stale")
            return "ok"
        self.send.side_effect = response
        self.ask("查询近期重要日子，然后新增待办 stale")
        self.assertGreaterEqual(self.send.call_count, 2)
        self.assertFalse(self.path.exists())


class State(TestCase):
    def setUp(self):
        self.case = c = tasks.Integrated()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.a = c.actions
        self.desk = c.actions.desk

    def test_clock_change_ack_and_cache_eviction(self):
        c = self.case
        self.a.execute(self.a.preview("a"), lambda _: True)
        self.assertEqual(self.desk.status().recorded, ("a",))
        updated = replace(c.brief, facts=(("now", "Day 2"),))
        self.desk.task.revise(self.desk.status().revision, updated, c.graph)
        self.assertTrue(tools.execute_structured_tool("todo_manage", {"action":"ack","keyword":"Hidden Exhibit"},
                                                     data_dir=c.base)["ok"])
        self.assertEqual(c.open().desk.status().ready, ("b",))
        for _ in range(128):
            t = desktop_actions.DesktopTurn(c.base)
            t.invoke(lambda *a, **kw: {"ok":False, "status":"blocked"}, "batch","todo_manage",
                     {"action":"add","content":"Not written"}, data_dir=c.base)
        after = c.open().desk.status()
        self.assertEqual(after.ready, ("b",))
        with self.assertRaises(ValueError):
            self.desk.task.reconcile(after.revision, self.desk.task.outstanding(after.revision, "a"))
        c.path.write_bytes(c.path.read_bytes().replace(b"Hidden Exhibit", b"new"))
        self.assertEqual(c.open().desk.status().recorded, ("a",))
        self.assertEqual(c.open().desk.status().pending, ("a",))

    def test_read_receipt_expires_before_dependent_dispatch(self):
        c = self.case
        manage_special_dates("set_prefs", data_dir=c.base, builtins_enabled=False)
        c.save(tasks.Plan("calendar", tasks.Settings(7)))
        self.a.execute(self.a.preview("a"), lambda _: True)
        self.assertEqual(c.open().desk.status().ready, ("b",))
        manage_special_dates("add", data_dir=c.base, title="Changed", month=date.today().month,
                             day=date.today().day)
        self.assertEqual(c.open().desk.status().ready, ("a",))
        self.assertEqual(c.open().desk.status().waiting, ("b",))

    def test_pre_dispatch_revocation_is_not_ambiguous(self):
        checks = iter((True,False))
        with mock.patch.object(desktop_actions.DesktopTurn, "invoke") as invoke:
            self.a.execute(self.a.preview("a"), lambda _: next(checks))
        invoke.assert_not_called()
        self.assertEqual(self.case.open().desk.status().ready, ("a",))

    def test_explicit_scope_for_distinct_titles(self):
        c = self.case
        c.save(c.plan.change("shift", 2))
        self.a.execute(self.a.preview("a"), lambda _: True)
        view = self.desk.status()
        changed = replace(c.plan.base, title="Completely different event")
        revision = self.a.learn(view, "a", ("shift", 2, ""), 0)
        self.assertEqual(self.a.suggest("return", changed)[1].current, changed)
        revision = self.a.learn(view, "a", ("shift", 2, ""), revision, scope="family")
        self.assertEqual(c.open().suggest("return", changed)[1].current.value, "2028-01-03")
        self.assertEqual(c.open("other").suggest("return", changed)[1].current, changed)
        self.assertEqual(c.open().suggest("another", changed)[1].current, changed)
        self.a.forget(c.plan, revision, scope="family")
        self.assertEqual(self.a.suggest("return", changed)[1].current, changed)
        self.assertNotIn(b"Completely different event", c.path.read_bytes())

    def test_explicit_dependency_retained(self):
        c = self.case
        self.desk.task.revise(2, replace(c.brief, facts=(("key","first"),)), c.graph,
                              uses={"a":["key"],"b":[]})
        self.a.execute(self.a.preview("a"), lambda _: True)
        self.desk.task.revise(self.desk.status().revision, replace(c.brief, facts=(("key","next"),)), c.graph)
        self.assertEqual(self.desk.status().pending, ("a",))
