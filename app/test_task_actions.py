"""Disposable archives only. Local tools are real unless a fault is explicitly injected."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import os
import sys
import tempfile
from unittest import TestCase, mock

from app import tools
from app.task_actions import Actions, Plan, Settings
from app.task_assist import Route, Permission
from core.task_context import Brief
from core.task_continuity import Changed
from core.special_dates import manage_special_dates


class Integrated(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.base), "JARVIS_TEST_MODE": "1", "JARVIS_LANG": "en",
            "JARVIS_AUTO_BOOTSTRAP": "0", "JARVIS_IDENTITY_ANCHOR_PATH": "off",
        }))
        self.enterContext(mock.patch.object(tools, "find_python_cli", return_value=sys.executable))
        self.actions = self.open()
        self.path = self.base / "dashboard/todos.md"
        self.plan = Plan("return", Settings("2028-01-01", "Hidden Exhibit", "soft"))
        self.brief = Brief("Exhibit", (("a", "Prepare"), ("b", "Wrap")), ())
        self.graph = {"a": [], "b": ["a"]}
        self.actions.desk.task.revise(0, self.brief, self.graph)
        self.save(self.plan)

    def open(self, owner="user", task="exhibit"):
        return Actions(self.base, owner, task, clock=lambda: 10)

    def save(self, plan):
        return self.actions.save(self.actions.desk.status(), "a", plan)

    def test_handoff_and_learn_only_after_receipt(self):
        self.save(self.plan.change("shift", 4).change("shift", -1))
        other = self.open()
        status = other.desk.status()
        plan = other.load(status, "a").change("keep", None, "hard")
        self.assertEqual(plan.current, Settings("2028-01-04", "Hidden Exhibit", "hard"))
        other.save(status, "a", plan)
        view = other.desk.status()
        delta = plan.current.relative_to(plan.base)
        with self.assertRaises(ValueError):
            other.learn(view, "a", delta, 0)
        for vendor in ("one", "two"):
            wire = other.desk.preview(Route(vendor, "model", "alias"), "Next?", ()).wire
            for term in ("Hidden Exhibit", "2028", "hard", "shift"):
                self.assertNotIn(term, wire)
        shown = other.preview("a")
        self.assertIn("1/2", other.execute(shown, lambda k: k == shown.key))
        after = self.open()
        self.assertEqual(after.desk.status().ready, ("b",))
        self.assertEqual(self.path.read_bytes().count(b"Hidden Exhibit 2028-01-04 [tier:hard]"), 1)
        with self.assertRaises(ValueError):
            after.learn(after.desk.status(), "a", ("shift", 12, ""), 0)
        rev = after.learn(after.desk.status(), "a", delta, 0)
        new = replace(plan.base, value="2031-05-10")
        expected = replace(new, value="2031-05-13", tier="hard")
        self.assertEqual(self.open(task="fresh").suggest("return", new)[1].current, expected)
        self.assertEqual(self.open(owner="other").suggest("return", new)[1].current, new)
        self.assertEqual(self.open().suggest("other", new)[1].current, new)
        self.assertNotIn("Hidden Exhibit", after.rules.path.read_text(encoding="utf-8"))
        after.forget(plan, rev)
        self.assertEqual(self.open().suggest("return", new)[1].current, new)
        self.assertEqual(self.path.read_bytes().count(b"Hidden Exhibit"), 1)

    def test_saved_draft_never_restores_approval(self):
        shown = self.actions.preview("a")
        for actor, proposal in ((self.open(), shown), (self.actions, replace(shown))):
            with self.assertRaises(Changed):
                actor.execute(proposal, lambda _: True)
        with self.assertRaises(Changed):
            self.actions.execute(shown, lambda _: False)
        with self.assertRaises(Changed):
            self.actions.execute(shown, lambda _: True)
        self.assertFalse(self.path.exists())

    def test_clock_expiry_and_tool_removal(self):
        for target, val in (("app.task_actions.time.monotonic", float("inf")),
                            ("app.task_actions.tools._api_tool_names", set())):
            shown = self.actions.preview("a")
            with mock.patch(target, return_value=val), self.assertRaises(Changed):
                self.actions.execute(shown, lambda _: True)
        self.assertFalse(self.path.exists())

    def test_changed_draft_invalidates_grant_and_previous_model_prompt(self):
        desk = self.actions.desk
        p = desk.preview(Route("p", "m", "a"), "Next?", ())
        shown = self.actions.preview("a")
        self.save(self.plan.change("shift", 1))
        with self.assertRaises(Changed):
            self.actions.execute(shown, lambda _: True)
        send = mock.Mock()
        with self.assertRaises(Changed):
            desk.advise(p, "Next?", (), lambda: Permission(p.key, "v", 30, True, True), send)
        send.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_two_instances_one_dispatch(self):
        def race(actor):
            shown = actor.preview("a")
            def start():
                try:
                    return actor.execute(shown, lambda _: True)
                except Changed:
                    return None
            return start
        work = [race(self.open()) for _ in range(3)]
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda run: run(), work))
        self.assertEqual(sum(bool(r) for r in results), 1)
        self.assertEqual(self.path.read_bytes().count(b"Hidden Exhibit"), 1)

    def test_cancel_while_queued(self):
        shown = self.actions.preview("a")
        original = tools.execute_structured_tool
        allowed = True
        def queued(*args, **kwargs):
            nonlocal allowed
            allowed = False
            return original(*args, **kwargs)
        with mock.patch.object(tools, "execute_structured_tool", side_effect=queued):
            self.actions.execute(shown, lambda _: allowed)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.open().desk.status().ready, ("a",))
        self.assertFalse(self.open().desk.status().pending)

    def test_late_edit_stops_learning_and_replay(self):
        self.actions.execute(self.actions.preview("a"), lambda _: True)
        self.path.write_bytes(self.path.read_bytes().replace(b"Hidden Exhibit", b"manual"))
        view = self.open().desk.status()
        self.assertFalse(view.ready)
        self.assertEqual(view.pending, ("a",))
        with self.assertRaises(ValueError):
            self.open().preview("a")
        with self.assertRaises(ValueError):
            self.actions.learn(view, "a", ("shift", 1, ""), 0)
        with self.assertRaises(ValueError):
            self.save(None)

    def test_private_calendar_and_selective_undo(self):
        manage_special_dates("set_prefs", data_dir=self.base, builtins_enabled=False)
        plan = Plan("calendar", Settings(30)).change("scale", 2).change("set", 45).change("shift", 7)
        self.save(plan)
        other = self.open()
        restored = other.load(other.desk.status(), "a")
        self.assertEqual(restored.current.value, 52)
        self.assertEqual(restored.undo(1).current.value, 67)
        card = other.execute(other.preview("a"), lambda _: True, lang="en")
        self.assertIn("52 days", card)
        self.assertNotIn("interrupted", card)
        self.assertEqual(other.desk.status().ready, ("b",))
        self.assertEqual(self.open().desk.status().ready, ("b",))
        self.assertFalse(self.path.exists())

    def test_no_invalid_operations_or_silent_rebase(self):
        for change in (("scale", 2), ("set", "2028-02-31"), ("shift", True),
                       ("write", 1), ("set", 1), ("keep", None, "new")):
            with self.assertRaises(ValueError):
                self.plan.change(*change)
        invalid = Plan("calendar", Settings(360)).change("set", 1).change("shift", 8)
        with self.assertRaises(ValueError):
            invalid.undo(0)
        with self.assertRaises(ValueError):
            Plan.decode(self.plan.encode()[:-1]+',"family":"second"}')
        with self.assertRaises(ValueError):
            self.plan.change("shift", 1).undo(-1)

    def test_pure_work_cannot_consume_bound_step(self):
        worker = mock.Mock(return_value="done")
        view, _ = self.actions.desk.task.advance(lambda: 10, lambda _: "proof",
                                                  {"a": worker}, lambda *_: True)
        worker.assert_not_called()
        self.assertFalse(view.verified)
        self.save(None)
        with self.assertRaises(ValueError):
            self.actions.preview("a")

    def test_other_revision_retains_edits_but_retires_old_permission(self):
        draft = self.plan.change("shift", 2)
        self.save(draft)
        shown = self.actions.preview("a")
        desk = self.actions.desk
        same = replace(self.brief, steps=(("a", "Prepare"), ("b", "Updated")))
        rev = desk.task.revise(shown.view.revision, same, self.graph)
        with self.assertRaises(Changed):
            self.actions.execute(shown, lambda _: True)
        self.assertEqual(self.open().load(desk.status(), "a"), draft)
        with self.assertRaises(Changed):
            desk.task.revise(rev, replace(same, goal="Replacement"), self.graph)
        self.assertFalse(self.path.exists())
        self.save(None)
        desk.task.revise(desk.status().revision, replace(same, goal="Replacement"), self.graph)

    def test_reject_wrong_proposal_target_and_extra_rights(self):
        fields = dict(id=1, op="shift", value=1, tier="keep")
        self.assertEqual(self.plan.propose(fields, slot=1).current.value, "2028-01-02")
        for extra in (dict(id=True), dict(id=2), dict(execute=True), dict(title="other"), dict(value=False)):
            with self.assertRaises(ValueError):
                self.plan.propose({**fields, **extra}, slot=1)
        self.assertIsNone(self.plan.propose(dict(id=0, op="hold", value=None, tier=""), slot=1))
        self.assertFalse(self.path.exists())

    def test_permission_callback_cannot_change_inputs_during_dispatch(self):
        desk = self.actions.desk
        p = desk.preview(Route("p", "m", "a"), "Next?", ())
        def grant():
            self.save(self.plan.change("shift", 2))
            return Permission(p.key, "epoch", 60, True, True)
        send = mock.Mock()
        with self.assertRaises(Changed):
            desk.advise(p, "Next?", (), grant, send)
        send.assert_not_called()

    def test_override_drops_retained_session(self):
        desk = self.actions.desk
        desk.corrections.edit(0, "tone", ("help",), user="short", quote="short")
        route = Route("p", "m", "a")
        send = mock.Mock(return_value=('{"needs":{"a":[],"b":["a"]},"next":"a","answer":"a"}', "session"))
        for override in ((), ("tone",)):
            p = desk.preview(route, "Next?", ("help",), override=override)
            grant = Permission(p.key, "epoch", 60, True, True, desk.history)
            desk.advise(p, "Next?", ("help",), lambda: grant, send, override=override)
        self.assertIsNone(send.call_args.args[-1])
