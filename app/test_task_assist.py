"""Synthetic task lifecycle tests. No tool or network access."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import tempfile
from threading import Barrier
from unittest import TestCase, mock

from app.task_assist import Desk, Permission, Route
from core.task_context import Brief, suggestion
from core.task_continuity import Changed, Task


class Continuity(TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.now = 10
        self.proofs = {}
        self.observe = self.proofs.get
        self.desk = self.open()
        self.task = self.desk.task
        self.route = Route("p", "one", "user")
        self.roles = ("schedule", "spoken")
        self.brief = Brief("Prepare a field trip", (("kit", "Pack"), ("leave", "Depart")),
                           (("time", "Friday"),))
        self.graph = {"kit": [], "leave": ["kit"]}
        self.payload = json.dumps(dict(needs=self.graph, next="kit", answer="Pack"))
        self.task.revise(0, self.brief, self.graph)

    def open(self, owner="profile"):
        return Desk(self.root, owner, "trip", self.observe, lambda: self.now)

    def preview(self, **kw):
        return self.desk.preview(self.route, "Next?", self.roles, **kw)

    def auth(self, p, **kw):
        return replace(Permission(p.key, "epoch", 20, True, True), **kw)

    def ask(self, p, send, auth=None):
        return self.desk.advise(p, "Next?", self.roles, auth or (lambda: self.auth(p)), send)

    def test_proposal_cannot_complete_or_run(self):
        p = self.preview()
        draft = self.ask(p, lambda *a: (self.payload.replace("Pack", "All done"), "id"))
        self.assertTrue(draft.same_plan)
        self.assertFalse(self.desk.status().complete)
        self.assertEqual(self.desk.status().ready, ("kit",))
        other = json.dumps(dict(needs={"kit": [], "leave": []}, next="leave", answer="Depart"))
        self.assertFalse(self.ask(p, lambda *a: (other, None)).same_plan)
        self.assertEqual(self.desk.status().ready, ("kit",))

    def test_scoped_read_only_grant(self):
        p = self.preview()
        for options in (dict(included=False), dict(tools_disabled=False), dict(until=10),
                        dict(until=float("nan")), dict(key="wrong")):
            send = mock.Mock()
            with self.assertRaises(PermissionError):
                self.ask(p, send, lambda: self.auth(p, **options))
            send.assert_not_called()
        for altered in (replace(p, route=replace(self.route, account="other")), replace(p, wire=p.wire+"?")):
            with self.assertRaises((Changed, PermissionError)):
                self.ask(altered, send, lambda: self.auth(p))
            send.assert_not_called()

    def test_permission_revoked_during_inference(self):
        p = self.preview()
        grants = iter([self.auth(p), self.auth(p, epoch="revoked")])
        with self.assertRaises(Changed):
            self.ask(p, lambda *a: (self.payload, "one"), lambda: next(grants))
        self.assertEqual(self.desk.history, "")

    def test_edit_while_answer_pending(self):
        p = self.preview()
        def send(*args):
            self.task.revise(1, replace(self.brief, facts=(("time", "Saturday"),)), self.graph)
            return self.payload, "old"
        with self.assertRaises(Changed):
            self.ask(p, send)
        self.assertNotIn("Friday", self.preview().wire)

    def test_only_explicitly_retained_session(self):
        p = self.preview()
        seen = []
        def send(route, wire, session):
            seen.append(session)
            return self.payload, session or "same"
        self.ask(p, send)
        one = self.desk.history
        self.ask(p, send, lambda: self.auth(p, history=one))
        self.assertNotEqual(one, self.desk.history)
        self.ask(p, send, lambda: self.auth(p, history=one))
        self.route = replace(self.route, model="two")
        p = self.preview()
        self.ask(p, send, lambda: self.auth(p, history=self.desk.history))
        self.assertEqual(seen, [None, "same", None, None])
        self.assertEqual(self.open().history, "")

    def test_preference_transfer_override_and_removal(self):
        book = self.desk.corrections
        quote = "Start with the deadline"
        r = book.edit(0, "order", ("schedule",), user="Music lesson. "+quote, quote=quote)
        self.assertIn(quote, self.preview().wire)
        self.assertNotIn("Music lesson", self.preview().wire)
        self.assertNotIn(quote, self.preview(override=("order",)).wire)
        self.assertFalse(self.open("someone").corrections.select(self.roles)[1])
        self.assertFalse(book.select(("shopping",))[1])
        self.assertIn(quote, self.open().corrections.select(self.roles)[1])
        p = self.preview()
        book.edit(r, "order", ("schedule",))
        self.assertNotIn(quote, self.preview().wire)
        with self.assertRaises(Changed):
            self.ask(p, mock.Mock())

    def test_incomparable_rules_and_scoped_override(self):
        book = self.desk.corrections
        for idx, role, value in ((0, ("schedule",), "time"), (1, ("spoken",), "place")):
            book.edit(idx, "order", role, user=value, quote=value)
        with self.assertRaises(Changed):
            self.preview()
        book.edit(2, "order", self.roles, user="name", quote="name")
        self.assertEqual(book.select(self.roles)[1], ("name",))
        self.assertEqual(book.select(("schedule",))[1], ("time",))
        with self.assertRaises(ValueError):
            book.edit(3, "order", self.roles, user="a", quote="b")
        with self.assertRaises(Changed):
            book.edit(1, "order", self.roles)

    def test_over_budget_or_private_fails_closed(self):
        with self.assertRaises(ValueError):
            self.preview(budget=5)
        r = self.task.revise(1, self.brief, self.graph, private=True)
        self.task.revise(r, self.brief, self.graph)
        with self.assertRaises(Changed):
            self.preview()
        self.assertTrue(self.desk.status().private)

    def test_no_forged_receipt_and_restart(self):
        before = self.desk.status()
        work = self.task.claim(before, "kit", self.now, self.observe)
        restarted = self.open()
        self.assertEqual(restarted.status().pending, ("kit",))
        self.assertEqual(restarted.task.outstanding(2, "kit"), work)
        with self.assertRaises(Changed):
            self.task.claim(before, "kit", self.now, self.observe)
        self.proofs[replace(work, request="different")] = "fake"
        self.assertFalse(restarted.status().ready)
        with self.assertRaises(Changed):
            self.preview()
        self.proofs[work] = "evidence-one"
        view = restarted.status()
        self.assertEqual(view.ready, ("leave",))
        final = self.task.claim(view, "leave", self.now, self.observe)
        self.proofs[final] = "evidence-two"
        self.assertTrue(self.open().status().complete)
        self.proofs[work] = "changed"
        self.assertEqual(self.open().status().pending, ("leave",))
        self.assertFalse(self.open().status().complete)
        del self.proofs[work]
        self.assertFalse(self.open().status().ready)

    def test_dependency_change_and_explicit_reconciliation(self):
        work = self.task.claim(self.desk.status(), "kit", self.now, self.observe)
        r = self.task.revise(2, replace(self.brief, goal="Other"), self.graph)
        self.proofs[work] = "late"
        self.assertEqual(self.desk.status().pending, ("kit",))
        with self.assertRaises(ValueError):
            self.task.reconcile(r, replace(work, request="other"))
        self.task.reconcile(r, work)
        self.assertEqual(self.desk.status().ready, ("kit",))

    def test_concurrent_claim(self):
        original = self.desk.status()
        barrier = Barrier(4)
        def compete(_):
            barrier.wait(timeout=5)
            try:
                return self.open().task.claim(original, "kit", self.now, self.observe)
            except Changed:
                return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(x is not None for x in pool.map(compete, range(4))), 1)

    def test_reject_untrusted_formats(self):
        for raw in ("", "[]", '{"next":"kit","next":"kit"}', self.payload.replace('"kit": []', '"kit": ["leave"]'),
                    self.payload.replace('"kit": []', '"kit": ["ghost"]'), self.payload.replace('"kit": []', '"kit": 0'),
                    self.payload.replace('"next": "kit"', '"next": "leave"'),
                    self.payload[:-1]+',"executed": true}'):
            with self.assertRaises(ValueError):
                suggestion(self.brief, raw)
        self.assertEqual(self.desk.status().revision, 1)

    def test_date_pause_and_resume(self):
        self.task.revise(1, self.brief, self.graph, after={"kit": 30})
        self.assertFalse(self.desk.status().ready)
        self.task.pause(2)
        self.now = 31
        self.assertFalse(self.open().status().ready)
        self.task.pause(3, False)
        self.assertEqual(self.open().status().ready, ("kit",))

    def test_failed_verifier_blocks_only_its_dependents(self):
        brief = replace(self.brief, steps=self.brief.steps+(("map", "Map"),))
        self.task.revise(1, brief, dict(self.graph, map=[]))
        def proof(work):
            return "ok" if work.value == work.step else None
        jobs = {"kit": lambda _: "wrong", "map": lambda _: "map", "leave": mock.Mock()}
        view, failed = self.task.advance(lambda: 10, proof, jobs, lambda *a: True)
        self.assertEqual(failed, ("kit",))
        self.assertEqual(dict(view.results), {"map": "map"})
        jobs["leave"].assert_not_called()

    def test_revoke_mid_computation(self):
        grants = iter([True, False])
        with self.assertRaises(Changed):
            self.task.advance(lambda: 10, lambda w: "ok", {"kit": lambda _: "ok"}, lambda *a: next(grants))
        self.assertFalse(self.desk.status().verified)

    def test_reschedule_requires_an_explicit_edit(self):
        self.task.revise(1, self.brief, self.graph, after={"kit": 20, "leave": 25})
        self.task.revise(2, replace(self.brief, goal="New"), self.graph)
        self.assertFalse(self.open().status().ready)
        self.assertEqual(self.open().status().wake_at, 20)
        self.assertIn("Waiting", self.desk.local_status(lang="en"))
        self.task.pause(3)
        self.assertIsNone(self.desk.status().wake_at)
        self.task.pause(4, False)
        self.now = 21
        self.assertEqual(self.open().status().ready, ("kit",))
        self.assertIsNone(self.open().status().wake_at)

    def test_revocation_drops_even_explicitly_resumed_history(self):
        book = self.desk.corrections
        book.edit(0, "time", self.roles, user="time", quote="time")
        self.ask(self.preview(), lambda *a: (self.payload, "previous"))
        old = self.desk.history
        book.edit(1, "time", self.roles)
        p = self.preview()
        send = mock.Mock(return_value=(self.payload, None))
        self.ask(p, send, lambda: self.auth(p, history=old))
        self.assertIsNone(send.call_args.args[-1])

    def test_local_processor_cannot_depend_on_hidden_inputs(self):
        self.task.revise(1, self.brief, self.graph, uses={"kit": [], "leave": ["time"]})
        jobs = {node: mock.Mock(return_value=node) for node in self.graph}
        view, rejected = self.task.advance(lambda: 10, lambda w: "proof", jobs, lambda *_: True)
        self.assertTrue(view.complete)
        self.assertFalse(rejected)
        self.assertEqual(jobs["kit"].call_args.args[0].facts, ())
        self.assertEqual(jobs["leave"].call_args.args[0].results, (("kit", "kit"),))

    def test_real_desktop_receipt_and_late_edit(self):
        from pathlib import Path
        from app import desktop_actions, tools
        from app.task_assist import todo_evidence
        from core.todo_receipts import checksum
        import os
        import sys
        base = Path(self.root)
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(base), "JARVIS_TEST_MODE": "1", "JARVIS_LANG": "en",
            "JARVIS_AUTO_BOOTSTRAP": "0", "JARVIS_IDENTITY_ANCHOR_PATH": "off",
        }))
        self.enterContext(mock.patch.object(tools, "find_python_cli", return_value=sys.executable))
        self.observe = lambda w: todo_evidence(base, w, checksum("Fixture41"))
        work = self.task.claim(self.desk.status(), "kit", self.now, self.observe)
        turn = desktop_actions.DesktopTurn(base)
        turn.key = work.request
        res = turn.invoke(tools.execute_structured_tool, "batch", "todo_manage",
                          {"action": "add", "content": "Fixture41"}, data_dir=base)
        self.assertTrue(res["ok"])
        self.assertIsNone(todo_evidence(base, work, checksum("different")))
        self.assertEqual(self.open().status().ready, ("leave",))
        self.assertIn("1/2", self.open().local_status())
        path = base / "dashboard" / "todos.md"
        path.write_bytes(path.read_bytes().replace(b"Fixture41", b"changed"))
        self.assertEqual(self.open().status().pending, ("kit",))
        self.assertIn("0/2", self.open().local_status())
        self.assertEqual(path.read_bytes().count(b"changed"), 1)
