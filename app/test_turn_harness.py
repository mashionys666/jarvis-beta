"""Owner ingress, metered protocol frames and branch lifecycle. All data synthetic."""
from io import BytesIO
import json
import sqlite3
import threading
import unittest
from unittest.mock import Mock, patch

from app import desktop_actions, task_recovery, turn_control, turn_updates
from app.turn_feedback import TurnFeedback, submit_tracked
from core import task_journal

TEXT = "独立比较两组的最小值，给出依据\nCobalt73: 9,11,7\nFrost42: 4,6,3"
PROPOSAL = {"jarvis_delegate": {"jobs": [
    dict(id="a", mode="read", goal="最小值", refs=["s2"]),
    dict(id="b", mode="draft", goal="写一句结论", refs=["s3"])]}}


class SelectionDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_or_replaced_menu_cannot_bind_an_unrelated_number(self):
        from types import SimpleNamespace
        ch = SimpleNamespace(name="desktop", resume_menu=None)
        source = turn_updates.TurnUpdates()
        menu = task_recovery.menu_for(source, "", [{"prompt":"Round72", "revision":"r1"}])
        self.assertIsNone(ch.resume_menu)
        await task_recovery.deliver_selection(ch, menu, lambda _: False, source)
        self.assertIsNone(task_recovery.request(ch, "1", None, True))
        actions = Mock(cli_pending=True, cli_routing_only=True, rows=[])
        await task_recovery.deliver_selection(ch, menu, lambda _: True, source, actions)
        self.assertEqual(task_recovery.request(ch, "1", None, True), ("", "r1", ""))
        actions.returned.assert_called_once()


class OwnerPath(unittest.TestCase):
    def setUp(self):
        from app.test_subscription_fallback import InteractiveHandoff
        self.ctx = ctx = InteractiveHandoff()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        self.ch = ctx.orch._channels["desktop"]
        self.approve = ctx.orch.approve_action = Mock(return_value=True)
        self.answers = [PROPOSAL]
        self.prompts = []

        async def propose(prompt, *_, **kwargs):
            self.prompts.append(prompt)
            turn = turn_updates.CURRENT.get()
            turn.routing_only = True
            if active := desktop_actions.CURRENT.get():
                active.arm_cli()
                active.cli_routing_only = True
            answer = self.answers.pop(0)
            return answer if isinstance(answer, str) else json.dumps(answer)
        ctx.cli.side_effect = propose

    def desktop(self, text=TEXT):
        event, answers = threading.Event(), []

        def finish(value):
            answers.append(str(value))
            event.set()
        self.inputs = turn_updates.TurnUpdates()
        submit_tracked(self.ctx.orch, TurnFeedback(), text, updates=self.inputs,
                       on_done=finish, on_error=finish, on_stopped=lambda: finish("stopped"))
        self.assertTrue(event.wait(10))
        return answers[0]

    def test_native_proposes_two_paid_isolated_requests_and_single_parent_delivery(self):
        self.ctx.select("openai")
        self.assertIn("answer-3", self.desktop())
        self.assertIn("jarvis_delegate", self.prompts[0])
        self.approve.assert_called_once()
        self.assertIn("synthetic-openai", str(self.approve.call_args))
        bodies = [json.loads(body) for _, body in self.ctx.requests]
        self.assertEqual(len(bodies), 3)
        for body in bodies:
            self.assertNotIn("tools", body)
            self.assertEqual([m["role"] for m in body["messages"]], ["user"])
        parts = [b["messages"][0]["content"] for b in bodies]
        for part in parts[:2]:
            self.assertNotIn("answer-", part)
            self.assertNotIn("fixture", part)
            self.assertNotEqual("Cobalt73" in part, "Frost42" in part)
        self.assertIn("answer-1", parts[-1])
        self.assertIn("answer-2", parts[-1])
        self.assertTrue(self.inputs.used_host)
        with sqlite3.connect(self.ctx.root / "spend.db") as db:
            self.assertEqual(db.execute("SELECT count(*),count(distinct task) FROM api_failover").fetchone(), (3, 1))

    def test_decline_changes_no_account_or_spend(self):
        self.approve.return_value = False
        self.assertIn("未授权", self.desktop())
        self.assertFalse(self.ctx.requests)

    def test_wechat_approves_in_origin_only_no_replay(self):
        from app import mobile_gateway
        from app.test_turn_updates import Interactive
        bridge = Interactive()
        self.addCleanup(bridge.doCleanups)
        bridge.ctx, bridge.base = self.ctx, self.ctx.root
        bridge.gateway()
        requested = threading.Event()
        previews = []

        def send(title, body):
            previews.append(body)
            requested.set()
            return True, "ok"

        with patch.object(mobile_gateway, "send_wechat", side_effect=send):
            worker = threading.Thread(target=bridge.message, args=("text",), kwargs={"Content": TEXT}, daemon=True)
            worker.start()
            self.assertTrue(requested.wait(6), str(bridge.outbound.call_args))
            self.assertFalse(self.ctx.requests)
            self.assertIn("synthetic-gemini", previews[0])
            token = previews[0].split("授权 ")[1].split("」")[0]
            bridge.message("text", Content="授权 " + token)
            worker.join(6)
            self.assertFalse(worker.is_alive())
            self.assertIn("answer-3", str(bridge.outbound.call_args))
            bridge.message("text", Content="授权 " + token)
            self.assertEqual(len(self.ctx.requests), 3)
            self.approve.assert_not_called()

    def test_correction_during_inference_invalidates_all_results(self):
        emitted = threading.Event()
        def change(req, **kw):
            if not emitted.is_set():
                emitted.set()
                self.inputs.offer(turn_updates.Addition("只看第二批", (), "只看第二批"))
            return self.ctx.respond(req, **kw)
        self.ctx.wire.open.side_effect = change
        self.answers.append("SecondOnly")
        self.assertIn("SecondOnly", self.desktop())
        self.assertTrue(emitted.is_set())
        self.assertLessEqual(len(self.ctx.requests), 2)
        self.assertIn("只看第二批", self.prompts[-1])
        self.assertNotIn("answer-", self.prompts[-1])

    def test_approval_cannot_be_reused_after_nonce_change(self):
        def invalidate(_):
            self.ch.session_nonce = "other-session"
            return True
        self.approve.side_effect = invalidate
        self.assertNotIn("answer-", self.desktop())
        self.assertFalse(self.ctx.requests)

    def test_malformed_batch_never_reaches_billing(self):
        self.answers = [{"jarvis_delegate": {"jobs": [
            dict(id="a", mode="read", goal="inspect", refs=["s2"]),
            dict(id="b", mode="read", goal="inspect", refs=["../other"], tools=["send"]),
        ]}}]
        self.desktop()
        self.approve.assert_not_called()
        self.assertFalse(self.ctx.requests)

    def test_new_instruction_revokes_batch_during_review(self):
        def amend(_):
            self.assertTrue(self.inputs.offer(turn_updates.Addition("只算第二组", (), "只算第二组")))
            return True
        self.approve.side_effect = amend
        self.answers.append("Revised33")
        self.assertIn("Revised33", self.desktop())
        self.assertIn("只算第二组", self.prompts[-1])
        self.assertFalse(self.ctx.requests)

    def test_no_extra_work_on_plain_chat_or_unconfigured_api(self):
        self.ctx.settings["gemini"]["enabled"] = False
        self.answers = ["Fine", "Fine"]
        self.assertIn("Fine", self.desktop("hi"))
        self.assertIn("Fine", self.desktop())
        self.assertFalse(any("jarvis_delegate" in p for p in self.prompts))
        self.approve.assert_not_called()
        self.assertFalse(self.ctx.requests)

    def test_grant_withdrawn_during_inference(self):
        def revoke(req, **kw):
            result = self.ctx.respond(req, **kw)
            self.ctx.settings["gemini"]["enabled"] = False
            return result
        self.ctx.wire.open.side_effect = revoke
        result = self.desktop()
        self.assertNotIn("answer-", result)
        self.assertTrue(0 < len(self.ctx.requests) <= 2)
        self.assertEqual(self.ctx.cli.await_count, 1)

    def test_no_overspend_even_when_both_children_start(self):
        self.ctx.settings["gemini"]["task_usd"] = 0.000001
        self.assertNotIn("answer-", self.desktop())
        self.assertFalse(self.ctx.requests)

    def intercept_api(self, reply=None, proposal=None):
        from app.subscription_signals import SubscriptionRejected, FailureSignal
        self.ctx.cli.side_effect = SubscriptionRejected(FailureSignal("quota", 60))
        def send(req, **kw):
            if not self.ctx.requests:
                self.ctx.requests.append((req.full_url, req.data.decode()))
                call = proposal or {"name": "jarvis_delegate", "args": PROPOSAL["jarvis_delegate"]}
                return BytesIO(json.dumps({
                    "candidates": [{"content": {"parts": [{"functionCall": call}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 12}
                }).encode())
            return (reply or self.ctx.respond)(req, **kw)
        self.ctx.wire.open.side_effect = send

    def test_api_primary_and_two_branches_share_meter_no_replay(self):
        self.intercept_api()
        outcome = self.desktop()
        self.assertIn("jarvis_delegate", self.ctx.requests[0][1])
        self.assertIn("answer-4", outcome)
        self.assertEqual(self.ctx.cli.await_count, 1)
        self.assertEqual(len(self.ctx.requests), 4)
        with sqlite3.connect(self.ctx.root / "spend.db") as db:
            self.assertEqual(db.execute("SELECT count(*),count(distinct task) FROM api_failover").fetchone(), (4, 1))

    def test_api_scope_reset_during_read_only_answer_drops_reply(self):
        self.history()
        def expire(req, **kw):
            self.ctx.orch._ensure_ledger().mark_channel_reset("desktop")
            return self.ctx.respond(req, **kw)
        self.intercept_api(expire, {"name": "jarvis_context", "args": {"kind": "history", "query": "Quartz27"}})
        answer = self.desktop("Quartz27 定稿什么色")
        self.assertEqual(len(self.ctx.requests), 2, answer)
        self.assertNotIn("answer-2", answer)
        self.assertIn("lapis", self.ctx.requests[-1][1])
        self.assertNotIn("tools", json.loads(self.ctx.requests[-1][1]))

    def test_api_correction_is_delivered_once_without_reusing_results(self):
        attempts = []
        def amend(req, **kw):
            if "functionResponse" not in req.data.decode():
                if not attempts:
                    attempts.append(self.inputs.offer(turn_updates.Addition("改为只看第二组", (), "改为只看第二组")))
            return self.ctx.respond(req, **kw)
        self.intercept_api(amend)
        outcome = self.desktop()
        self.assertEqual(attempts, [True])
        last = self.ctx.requests[-1][1]
        self.assertIn("latest_owner_message", last)
        self.assertNotIn("answer-", last)
        self.assertNotIn("tools", json.loads(last))
        self.assertIn("answer-", outcome)
        self.assertEqual(len(self.inputs.history), 1)

    def test_owner_stop_interrupts_both_connections_without_merge_or_retry(self):
        connected, finished, released = threading.Event(), threading.Event(), threading.Event()
        arms = []
        results = []
        def hang(req, **kw):
            channel = Mock()
            channel.shutdown.side_effect = lambda *_: released.set() if all(s.shutdown.called for s in arms) else None
            control = turn_control._TRANSMITTING.get()
            with control.watching(channel):
                arms.append(channel)
                if len(arms) == 2:
                    connected.set()
                if not released.wait(5):
                    raise TimeoutError
                turn_control.check_http_stop()
            return self.ctx.respond(req, **kw)
        self.ctx.wire.open.side_effect = hang
        handle = submit_tracked(self.ctx.orch, TurnFeedback(), TEXT, updates=turn_updates.TurnUpdates(),
                                on_done=results.append, on_error=results.append, on_stopped=finished.set)
        self.assertTrue(connected.wait(5), results)
        self.assertTrue(handle.cancel())
        self.assertTrue(released.wait(2))
        self.assertTrue(finished.wait(2))
        self.assertEqual(self.ctx.wire.open.call_count, 2)
        self.assertEqual(results, [])
        self.assertEqual(self.ctx.cli.await_count, 1)

    def test_unknown_usage_pauses_synthesis(self):
        def incomplete(req, **kw):
            data = json.load(self.ctx.respond(req, **kw))
            data.pop("usageMetadata", None)
            return BytesIO(json.dumps(data).encode())
        self.ctx.wire.open.side_effect = incomplete
        self.assertNotIn("answer-", self.desktop())
        self.assertTrue(0 < len(self.ctx.requests) <= 2)
        with sqlite3.connect(self.ctx.root / "spend.db") as db:
            self.assertGreater(db.execute("SELECT count(*) FROM api_failover WHERE state='unknown'").fetchone()[0], 0)

    def test_natural_paused_reference_offers_only_matching_current_versions(self):
        task_journal.save_task_checkpoint("Drift69 SecretA", data_dir=self.ctx.root,
                                          project_dirs=[str(self.ctx.root / "another")])
        for text in ("Atlas07 核对", "Drift69 校对"):
            task_journal.save_task_checkpoint(text, data_dir=self.ctx.root)
        self.answers = [{"jarvis_context": {"kind": "paused", "query": "Drift69"}}, "OnlyFinance"]
        menu = self.desktop("Drift69 上回弄到哪儿了，先只交财务")
        self.assertIn("Drift69 校对", menu)
        self.assertNotIn("Atlas07", menu)
        self.assertNotIn("SecretA", menu)
        self.assertNotIn("Atlas07", self.prompts[0])
        self.assertEqual(len(task_journal.list_task_checkpoints(data_dir=self.ctx.root)), 3)
        self.assertIn("OnlyFinance", self.desktop("1"))
        self.assertIn("Drift69 校对", self.prompts[-1])
        self.assertIn("只交财务", self.prompts[-1])
        self.assertNotIn("SecretA", self.prompts[-1])
        self.assertNotIn("Atlas07", self.prompts[-1])

    def history(self):
        ledger = self.ctx.orch._ensure_ledger()
        scope = task_recovery.recall_scope(self.ch, turn_control.Origin("desktop"))
        for i in range(80):
            line = {1: "Quartz27 old unattested", 2: "Quartz27 another project",
                    5: "Quartz27 final colour lapis"}.get(i, f"ordinary {i}")
            ledger.append_turn(origin="local", channel="desktop", engine="test", model="fake",
                               user_text=line, assistant_text="untrusted", recall_scope={1:"", 2:"other"}.get(i, scope))
        self.answers = [{"jarvis_context": {"kind": "history", "query": "Quartz27"}}, "lapis"]

    def test_scoped_approved_evidence_and_cold_followup(self):
        self.history()
        self.assertIn("lapis", self.desktop("Quartz27 定稿是什么颜色"))
        self.assertIn("final colour lapis", self.prompts[1])
        self.assertNotIn("another project", self.prompts[1])
        self.assertNotIn("unattested", self.prompts[1])
        self.assertNotIn("untrusted", self.prompts[1])
        self.approve.assert_called_once()

    def test_reset_between_review_and_followup_revokes_evidence(self):
        self.history()
        def reset(_):
            self.ctx.orch._ensure_ledger().mark_channel_reset("desktop")
            return True
        self.approve.side_effect = reset
        self.assertNotIn("lapis", self.desktop("Quartz27 定稿是什么颜色"))
        self.assertEqual(len(self.prompts), 1)
