"""Offline behavior contracts. All records, prompts and provider frames are synthetic."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, mock

from app import api_tool_loop, codex_live, desktop_actions, native_work, turn_control, turn_updates
from app import test_owner_control as fixtures
from core import cron_plans


class Decisions(TestCase):
    setUp = fixtures.Channels.setUp
    seed = fixtures.Channels.seed
    desktop = fixtures.Channels.desktop

    def test_read_first_local_plan(self):
        self.seed()
        self.answers = [dict(jarvis_read=[r]) for r in fixtures.REQUEST["jarvis_read"]]
        self.answers.append(dict(jarvis_tool="plan_schedule", arguments=fixtures.PLAN))
        answer = self.desktop(fixtures.QUESTION)
        self.assertIn("方向准备", answer)
        self.assertEqual(len(cron_plans.list_plans(self.base)), 1)
        self.assertEqual(len(self.calls), 3)
        self.assertIn("T-33", self.calls[-1])
        self.assertIn("D-81", self.calls[-1])
        self.approve.assert_called_once()
        self.assertIn("方向准备", self.approve.call_args.args[0])

    def test_denial_after_read_is_final(self):
        self.seed()
        self.approve.return_value = False
        self.answers = [dict(jarvis_read=fixtures.REQUEST["jarvis_read"]),
                        dict(jarvis_tool="plan_schedule", arguments=fixtures.PLAN)]
        self.assertIn("未", self.desktop(fixtures.QUESTION))
        self.approve.assert_called_once()
        self.assertFalse(cron_plans.list_plans(self.base))

    def test_dynamic_plan_is_reviewed_in_originating_wechat_only(self):
        from app import mobile_gateway
        self.base = self.gateway().base
        self.seed()
        self.answers = [dict(jarvis_read=fixtures.REQUEST["jarvis_read"]),
                        dict(jarvis_tool="plan_schedule", arguments=fixtures.PLAN)]
        sent = threading.Event()
        preview = []
        def send(title, text):
            preview.append(text)
            sent.set()
            return True, "ok"
        with mock.patch.object(mobile_gateway, "send_wechat", side_effect=send):
            worker = threading.Thread(target=self.message, args=(fixtures.QUESTION,), daemon=True)
            worker.start()
            self.assertTrue(sent.wait(8))
            self.assertFalse(cron_plans.list_plans(self.base))
            self.assertIn("方向准备", preview[0])
            token = preview[0].split("授权 ")[1].split("」")[0]
            self.message("授权 " + token)
            worker.join(8)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(cron_plans.list_plans(self.base)), 1)
            self.message("授权 " + token)
            self.assertIn("没有匹配", self.outbound.call_args.args[-1])
        self.approve.assert_not_called()
        self.assertEqual(len(self.calls), 2)

    def test_followup_cannot_create_a_cloud_write(self):
        self.seed()
        self.answers = [dict(jarvis_read=fixtures.REQUEST["jarvis_read"]),
                        dict(jarvis_tool="timer_remind", arguments=dict(action="add", at="+15m", content="demo", cloud=True))]
        self.assertIn("没有执行", self.desktop(fixtures.QUESTION))
        self.approve.assert_not_called()

    def test_wechat_owner_can_correct_pending_plan_without_replaying_it(self):
        from app import mobile_gateway
        from queue import Queue
        self.base = self.gateway().base
        self.seed()
        revised = dict(fixtures.PLAN, title="新版安排", schedule="every14d@17:00")
        self.answers = [dict(jarvis_read=fixtures.REQUEST["jarvis_read"]),
                        dict(jarvis_tool="plan_schedule", arguments=fixtures.PLAN),
                        dict(jarvis_tool="plan_schedule", arguments=revised)]
        notices = Queue()

        def send(title, body):
            notices.put(body)
            return True, "ok"

        with mock.patch.object(mobile_gateway, "send_wechat", side_effect=send):
            worker = threading.Thread(target=self.message, args=(fixtures.QUESTION,), daemon=True)
            worker.start()
            first = notices.get(timeout=9)
            self.assertIn("方向准备", first)
            self.message("名字改成新版安排，放到下午五点")
            second = notices.get(timeout=7)
            self.assertIn("新版安排", second)
            self.assertIn("17:00", second)
            old, new = [text.split("授权 ")[1].split("」")[0] for text in (first, second)]
            self.assertNotEqual(old, new)
            self.message("授权 " + old)
            self.assertIn("没有匹配", self.outbound.call_args.args[-1])
            self.assertFalse(cron_plans.list_plans(self.base))
            self.message("授权 " + new)
            worker.join(8)
            self.assertFalse(worker.is_alive())
            row, = cron_plans.list_plans(self.base)
            self.assertEqual((row["title"], row["schedule"]), ("新版安排", revised["schedule"]))
            self.assertEqual(len(self.calls), 3)
        self.approve.assert_not_called()

    def test_read_linked_timer_requires_explicit_local_scope(self):
        import json
        from app.owner_skills import parse
        args = dict(action="add", at="+15m", content="fixture")
        request = dict(jarvis_read=[fixtures.REQUEST["jarvis_read"][0]],
                       jarvis_tool="timer_remind", arguments=args)
        for extra in ({}, dict(cloud=True)):
            args.update(extra)
            with self.assertRaises(ValueError):
                parse(json.dumps(request), self.base)
        args.update(cloud=False)
        self.assertEqual(parse(json.dumps(request), self.base)[1], ("timer_remind", args))

    def test_repeat_read_is_bounded(self):
        self.seed()
        self.answers = [dict(jarvis_read=fixtures.REQUEST["jarvis_read"])] * 6
        self.desktop(fixtures.QUESTION)
        self.assertEqual(len(self.calls), 2)
        self.approve.assert_not_called()

    def test_api_read_then_local_plan(self):
        from app.test_v065_api_tool_loop_and_evolve import _reply, _call
        self.seed()
        token = turn_control.ORIGIN.set(turn_control.Origin("desktop", self.approve))
        self.addCleanup(turn_control.ORIGIN.reset, token)
        frames = [_call("todo_manage", {"action":"list"}), _call("plan_schedule", fixtures.PLAN, ident="b"), _reply("done")]
        schemas = [dict(function=dict(name=n)) for n in ("todo_manage", "plan_schedule")]
        with mock.patch.object(api_tool_loop, "get_api_tool_schemas", return_value=schemas):
            asyncio.run(api_tool_loop.run_api_tool_loop(mock.Mock(side_effect=frames),
                {"messages":[{"role":"user","content":fixtures.QUESTION}]}, endpoint="fixture",
                user_text=fixtures.QUESTION, data_dir=self.base))
        self.approve.assert_called_once()
        self.assertEqual(len(cron_plans.list_plans(self.base)), 1)

    def test_mobile_todo_receipt_is_not_a_visibility_grant(self):
        from core import agenda
        from datetime import date
        self.base = self.gateway().base
        self.answers = [dict(jarvis_tool="todo_manage", arguments=dict(action="add", content="spindle-57"))]
        self.message("帮我记下 spindle-57")
        self.assertIn("spindle-57", self.outbound.call_args.args[-1])
        row, = agenda.read(self.base, date.today())
        self.assertEqual((row.body, row.scope), ("spindle-57", "private"))
        self.assertNotIn("spindle-57", agenda.tool_view(agenda.sources(self.base), date.today()))

    def test_api_failed_prerequisite_cannot_release_predeclared_write(self):
        from app.test_v065_api_tool_loop_and_evolve import _call, _reply
        token = turn_control.ORIGIN.set(turn_control.Origin("desktop", self.approve))
        self.addCleanup(turn_control.ORIGIN.reset, token)
        read = _call("special_dates", {"action": "upcoming"})
        write = _call("plan_schedule", fixtures.PLAN, ident="b")
        schemas = [dict(function=dict(name=n)) for n in ("special_dates", "plan_schedule")]
        for success in (False, True):
            with self.subTest(success=success):
                frames = [read, write, _reply("done")]
                if not success:
                    import copy
                    batch = copy.deepcopy(read)
                    batch["choices"][0]["message"]["tool_calls"].extend(write["choices"][0]["message"]["tool_calls"])
                    frames = [batch, _reply("done")]
                self.approve.return_value = False
                with mock.patch.object(api_tool_loop, "get_api_tool_schemas", return_value=schemas), \
                     mock.patch.object(api_tool_loop, "execute_structured_tool",
                                       return_value={"ok": success, "tainted": False}) as execute:
                    asyncio.run(api_tool_loop.run_api_tool_loop(mock.Mock(side_effect=frames),
                        {"messages":[{"role":"user","content":fixtures.QUESTION}]}, endpoint="fixture",
                        user_text=fixtures.QUESTION, data_dir=self.base))
                self.assertEqual(execute.call_count, 1)
                self.assertEqual(execute.call_args.args[0], "special_dates")
                self.assertEqual(self.approve.call_count, int(success))


class Reviews(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.inputs = t = turn_updates.TurnUpdates()
        t._open(SimpleNamespace(name="desktop"), None, SimpleNamespace(staged=("fixture",)), None)
        self.addCleanup(t.close)
        self.addCleanup(turn_updates.CURRENT.reset, turn_updates.CURRENT.set(t))
        self.addCleanup(turn_control.ORIGIN.reset, turn_control.ORIGIN.set(turn_control.Origin("desktop")))
        self.turn = SimpleNamespace(supervised=True, closed=False, approve_native=mock.Mock(return_value=True))
        self.addCleanup(desktop_actions.CURRENT.reset, desktop_actions.CURRENT.set(self.turn))

    async def test_review_with_material_and_steering(self):
        t = self.inputs
        self.assertEqual(codex_live.Session(None, t).policy, "on-request")
        self.assertFalse(native_work.automatic_turn())
        self.assertTrue(await native_work.review("edit", {"file":"a"}))
        t.offer(turn_updates.Addition("change", (), "change"))
        self.assertFalse(await native_work.review("edit", {"file":"a"}))
        await t.take()
        self.assertTrue(await native_work.review("edit", {"file":"b"}))
        self.assertEqual(self.turn.approve_native.call_count, 2)
        t.inspecting = True
        self.assertIsNone(native_work.owner_turn())
        self.assertFalse(await native_work.review("edit", {"file":"b"}))

    async def test_new_input_invalidates_open_review(self):
        self.turn.approve_native.side_effect = lambda *_: self.inputs.offer(turn_updates.Addition("new", (), "new"))
        self.assertFalse(await native_work.review("edit", {"file":"a"}))
        self.turn.approve_native.assert_called_once()

    async def test_mobile_identity_and_revision_must_match(self):
        t = self.inputs
        t.channel.name, t.owner_chat = "mobile", "owner"
        t.review = SimpleNamespace(ask=mock.AsyncMock(return_value=True))
        self.assertIsNone(native_work.owner_turn())
        self.assertFalse(await native_work.review("execute", {"command": "demo"}))
        t.review.ask.assert_not_awaited()
        turn_control.ORIGIN.set(turn_control.Origin("wechat/owner"))
        self.assertEqual(codex_live.Session(None, t).policy, "on-request")
        self.assertTrue(await native_work.review("execute", {"command": "demo"}))
        t.offer(turn_updates.Addition("updated", (), "updated"))
        await t.take()
        self.assertTrue(await native_work.review("execute", {"command": "revised"}))
        t.close()
        self.assertFalse(await native_work.review("execute", {"command": "stale"}))
        self.assertEqual(t.review.ask.await_count, 2)
        self.turn.approve_native.assert_not_called()

    async def start_mobile_review(self):
        loop = asyncio.get_running_loop()
        sent = loop.create_future()

        def send(message):
            token = message.split("授权 ", 1)[1].split("」", 1)[0]
            loop.call_soon_threadsafe(sent.set_result, token)
            return True

        self.inputs.channel.name, self.inputs.owner_chat = "mobile", "owner"
        self.inputs.review = phone = native_work.MobileReview(send)
        ask = asyncio.create_task(phone.ask("Apply a fixture edit?"))
        return phone, ask, await asyncio.wait_for(sent, 2)

    async def test_mobile_steering_revokes_pending_review(self):
        phone, ask, token = await self.start_mobile_review()
        update = turn_updates.Addition("revised instructions", (), "revised instructions")

        def steer():
            return self.inputs.offer(update), phone.answer(token)

        self.assertEqual(await asyncio.to_thread(steer), (True, False))
        self.assertFalse(await asyncio.wait_for(ask, 2))
        self.assertIn(update.text, (await self.inputs.take()).text)

    async def test_mobile_close_revokes_pending_review(self):
        phone, ask, token = await self.start_mobile_review()

        def close():
            self.inputs.close()
            return phone.answer(token)

        self.assertFalse(await asyncio.to_thread(close))
        self.assertFalse(await asyncio.wait_for(ask, 2))

    async def test_mobile_answer_is_single_use_after_rejected_input(self):
        phone, ask, token = await self.start_mobile_review()
        self.assertFalse(phone.answer("wrong code"))
        self.assertFalse(self.inputs.offer(turn_updates.Addition(" ", (), "")))
        barrier = threading.Barrier(2, timeout=2)

        def answer():
            barrier.wait()
            return phone.answer(token)

        # Keep the event loop from consuming the answer until both workers return.
        with ThreadPoolExecutor(max_workers=2) as workers:
            replies = [workers.submit(answer) for _ in range(2)]
            self.assertEqual(sorted(reply.result(timeout=2) for reply in replies), [False, True])
        self.assertFalse(phone.answer(token))
        self.assertTrue(await asyncio.wait_for(ask, 2))
