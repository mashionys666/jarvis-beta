"""Deterministic transport races. Real JSON on both pipes, no account or model."""
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, mock

from app import agy_live, codex_live, wechat_output
from app.orchestrator_execution import prepare_turn_attachments
from app.turn_updates import Addition, CURRENT, TurnUpdates, UpdateFailed


class Transport(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ch = SimpleNamespace(name="mobile", last_topic_key="test", record_attachment_outcome=mock.Mock())
        self.route = SimpleNamespace(model="fixture", effort="medium")
        self.writes = []
        self.stdout = asyncio.StreamReader()
        self.proc = SimpleNamespace(stdin=SimpleNamespace(write=self.write, drain=mock.AsyncMock()), stdout=self.stdout)
        self.updates = TurnUpdates()
        self.addCleanup(CURRENT.reset, CURRENT.set(self.updates))
        self.addCleanup(wechat_output.MEDIA_INPUT.reset, wechat_output.MEDIA_INPUT.set(False))
        self.prepared = prepare_turn_attachments(self.root, "mobile", "test", [])
        self.updates._open(self.ch, self.root, self.prepared, prepare_turn_attachments)
        self.photo = self.root / "shot.png"
        from app.test_wechat_output import picture
        picture(self.photo)

    def write(self, raw):
        msg = json.loads(raw)
        self.writes.append(msg)
        self.respond(msg)

    def emit(self, **frame):
        self.stdout.feed_data((json.dumps(frame) + "\n").encode())

    def inject(self):
        assert self.updates.offer(Addition("the new note", (self.photo,), "new note"))

    def codex_event(self, text, turn="one", phase="final_answer"):
        item = dict(type="agentMessage", text=text, phase=phase)
        self.emit(method="item/completed", params=dict(turnId=turn, threadId="thread", item=item))

    def codex_done(self):
        self.emit(method="turn/completed", params=dict(threadId="thread", turn=dict(id="one", status="completed")))

    def codex(self, msg):
        method = msg["method"]
        if method == "turn/start":
            self.emit(id=msg["id"], result={"turn": {"id": "one"}})
            self.codex_event("not an answer", phase="commentary")
            self.inject()
        elif method == "turn/steer":
            self.emit(id=msg["id"], result={"turnId": "one"})
            self.codex_event("edited")
            self.codex_event("wrong", turn="different")
            self.codex_done()

    async def test_codex_steers_without_another_turn_and_only_accepts_matching_final(self):
        self.respond = self.codex
        client = codex_live.Session(self.proc, self.updates)
        client.thread = "thread"
        result = await asyncio.wait_for(client.drive("original", [], self.route, []), 3)
        self.assertEqual(result, "edited")
        self.assertEqual([x["method"] for x in self.writes], ["turn/start", "turn/steer"])
        self.assertEqual(self.writes[0]["params"]["approvalPolicy"], "never")
        self.assertEqual(self.writes[0]["params"]["sandboxPolicy"]["type"], "workspaceWrite")
        addition = self.writes[-1]["params"]
        self.assertEqual((addition["threadId"], addition["expectedTurnId"]), ("thread", "one"))
        self.assertIn("the new note", addition["input"][0]["text"])
        self.assertEqual(addition["input"][1]["type"], "localImage")
        self.assertNotEqual(addition["input"][1]["path"], str(self.photo))

    async def test_unverified_steer_never_replays_or_returns_original_draft(self):
        def wrong(msg):
            if msg["method"] == "turn/start":
                self.codex(msg)
            else:
                self.codex_event("stale")
                self.emit(id=msg["id"], result={"turnId": "two"})
                self.codex_done()
        self.respond = wrong
        client = codex_live.Session(self.proc, self.updates)
        client.thread = "thread"
        with self.assertRaises(UpdateFailed):
            await asyncio.wait_for(client.drive("original", [], self.route, []), 3)
        self.assertEqual(len(self.writes), 2)

    def acp_event(self, text, kind="agent_message_chunk"):
        update = dict(sessionUpdate=kind, content={"type": "text", "text": text})
        self.emit(method="session/update", params={"sessionId": "shared", "update": update})

    def acp(self, msg):
        method, key = msg["method"], msg["id"]
        if method == "initialize":
            self.emit(id=key, result=dict(protocolVersion=1, agentCapabilities={"promptCapabilities": {"image": True}},
                                          agentInfo={"name": "Antigravity ACP Server", "version": "1.6.2"}))
        elif method == "session/new":
            self.options = [
                dict(id="model", currentValue="old", options=[dict(name="Fixture", value="id")]),
                dict(id="thought_level", currentValue="low", options=[dict(name="Medium", value="med")]),
            ]
            self.emit(id=key, result=dict(sessionId="shared", configOptions=self.options))
        elif method == "session/set_config_option":
            p = msg["params"]
            for item in self.options:
                if p["configId"] == item["id"]:
                    item["currentValue"] = p["value"]
            self.emit(id=key, result={"configOptions": self.options})
        elif method == "session/prompt":
            if not hasattr(self, "first_prompt"):
                self.first_prompt = key
                self.acp_event("private", "agent_thought_chunk")
                self.acp_event("discard this draft")
                self.inject()
            else:
                self.emit(id=key, result={"stopReason": "end_turn"})
                self.acp_event("updated ")
                self.acp_event("answer")
                self.emit(id=self.first_prompt, result={"stopReason": "end_turn"})

    def verified_owner(self):
        from app.turn_control import ORIGIN, Origin
        self.updates.owner_chat = "fixture"
        self.addCleanup(ORIGIN.reset, ORIGIN.set(Origin("wechat/fixture")))

    async def test_codex_host_followup_keeps_native_evidence_in_one_thread(self):
        self.verified_owner()
        self.updates.keep_native_session = True
        self.proc.pid = 123
        self.proc.stdin.close = mock.Mock()
        self.proc.communicate = mock.AsyncMock(return_value=(b"", b""))
        runner = SimpleNamespace()
        starts = []
        async def setup(session, cwd, route):
            session.thread = "thread"
        def respond(msg):
            self.assertEqual(msg["method"], "turn/start")
            starts.append(msg["params"])
            ident = "one" if len(starts) == 1 else "two"
            self.emit(id=msg["id"], result={"turn": {"id": ident}})
            if ident == "one":
                self.emit(method="item/completed", params=dict(turnId=ident, threadId="thread",
                    item=dict(type="fileChange", status="completed")))
            self.codex_event(ident, turn=ident)
            self.emit(method="turn/completed", params=dict(threadId="thread", turn=dict(id=ident,status="completed")))
        self.respond = respond
        with mock.patch.object(codex_live.asyncio, "create_subprocess_exec", return_value=self.proc) as start, \
             mock.patch.object(codex_live, "WinJobProcessGuard") as guard, \
             mock.patch.object(codex_live.Session, "setup", setup):
            args = (runner,self.updates,["synthetic"],[],"test",[],self.root,[],{},self.route)
            try:
                self.assertEqual(await codex_live.ask(*args), "one")
                self.assertTrue(self.updates.native_activity)
                self.updates.inspecting = True
                self.assertEqual(await codex_live.ask(*args), "two")
                self.assertTrue(self.updates.native_activity)
                start.assert_awaited_once()
                self.proc.stdin.close.assert_not_called()
                self.assertEqual([p["threadId"] for p in starts], ["thread", "thread"])
                self.assertEqual(starts[1]["approvalPolicy"], "never")
                self.assertEqual(starts[1]["sandboxPolicy"]["type"], "readOnly")
            finally:
                await codex_live.close(self.updates)
            self.assertIsNone(self.updates.codex_connection)
            self.assertIsNone(runner._active_proc)
            self.proc.stdin.close.assert_called_once()
            guard.return_value.terminate_and_close.assert_called()

    async def test_codex_cancel_during_start_closes_guard_without_a_connection(self):
        with mock.patch.object(codex_live.asyncio, "create_subprocess_exec", side_effect=asyncio.CancelledError), \
             mock.patch.object(codex_live, "WinJobProcessGuard") as guard:
            with self.assertRaises(asyncio.CancelledError):
                await codex_live.ask(SimpleNamespace(),self.updates,["synthetic"],[],"test",[],self.root,[],{},self.route)
            self.assertIsNone(self.updates.codex_connection)
            guard.return_value.terminate_and_close.assert_called_once()

    async def test_both_native_protocols_can_continue_with_a_scoped_read(self):
        from app import owner_skills
        self.verified_owner()
        query = json.dumps(dict(jarvis_read=[dict(tool="todo_manage", action="list")]))

        def respond(msg):
            if msg["method"] == "session/prompt":
                event = dict(sessionUpdate="tool_call", toolCallId="lookup")
                self.emit(method="session/update", params=dict(sessionId="shared", update=event))
                self.acp_event(query)
                self.emit(id=msg["id"], result=dict(stopReason="end_turn"))
            else:
                self.emit(id=msg["id"], result=dict(turn=dict(id="one")))
                item = dict(type=item_type, exitCode=0, status="completed")
                self.emit(method="item/completed", params=dict(turnId="one", threadId="thread", item=item))
                self.codex_event(query)
                self.codex_done()

        self.respond = respond
        for provider, item_type in (("agy", None), ("codex", "commandExecution"), ("codex", "fileChange")):
            with self.subTest(provider=provider, item_type=item_type):
                self.updates.native_activity = False
                self.updates.routing_only = None
                self.route.provider = provider
                if provider == "agy":
                    client = agy_live.Session(self.proc)
                    client.session = "shared"
                    reply = await client.prompt("fixture", 2)
                else:
                    client = codex_live.Session(self.proc, self.updates)
                    client.thread = "thread"
                    reply = await asyncio.wait_for(client.drive("fixture", [], self.route, []), 3)
                self.assertTrue(self.updates.native_activity)
                self.assertFalse(self.updates.routing_only)
                self.assertTrue(owner_skills.safe(self.updates))
                self.assertEqual(reply, query)
                self.assertFalse(owner_skills.can_submit(self.updates, (
                    "todo_manage", dict(action="add", content="unreviewed")), 0))
                async def explain(payload, *args, **kwargs):
                    self.assertTrue(self.updates.inspecting)
                    self.assertIn("agenda-marker", payload)
                    self.updates.routing_only = True
                    return "answer"

                with mock.patch.object(owner_skills.tools, "_api_tool_names", return_value={"todo_manage"}), \
                     mock.patch.object(owner_skills, "invoke", return_value=dict(ok=True, output="agenda-marker")) as read:
                    result = await owner_skills.route(self.updates, reply, SimpleNamespace(ask=explain),
                                                      "fixture", self.route, {})
                    self.assertEqual(result, ("answer", None))
                    read.assert_awaited_once()
                    self.assertFalse(owner_skills.can_submit(self.updates, (
                        "todo_manage", dict(action="add", content="unreviewed")), 0))

    async def test_incomplete_or_unknown_codex_activity_cannot_enable_host_handoff(self):
        from app import owner_skills
        self.verified_owner()
        self.route.provider = "codex"
        query = json.dumps(dict(jarvis_read=[dict(tool="todo_manage", action="list")]))

        def respond(msg):
            self.emit(id=msg["id"], result=dict(turn=dict(id="one")))
            self.emit(method=method, params=dict(turnId="one", threadId="thread", item=dict(type=item_type)))
            self.codex_event(query)
            self.codex_done()

        self.respond = respond
        for method, item_type in (("item/started", "fileChange"), ("item/completed", "futureAction")):
            with self.subTest(method=method, item_type=item_type):
                self.updates.native_activity = False
                self.updates.routing_only = None
                client = codex_live.Session(self.proc, self.updates)
                client.thread = "thread"
                reply = await asyncio.wait_for(client.drive("fixture", [], self.route, []), 3)
                self.assertEqual(reply, query)
                self.assertFalse(self.updates.native_activity)
                self.assertFalse(self.updates.routing_only)
                with mock.patch.object(owner_skills.tools, "_api_tool_names", return_value={"todo_manage"}), \
                     mock.patch.object(owner_skills, "invoke") as read:
                    answer, proposal = await owner_skills.route(self.updates, reply, None, "fixture", self.route, {})
                self.assertIn("没有执行", answer)
                self.assertIsNone(proposal)
                read.assert_not_called()

    async def test_native_mode_selected_per_request_on_a_warm_session(self):
        self.verified_owner()
        self.respond = self.acp
        client = agy_live.Session(self.proc)
        await client.setup(str(self.root), "Fixture (Medium)", None)
        self.options.append(dict(id="mode", currentValue="default",
                                 options=[dict(value="default"), dict(value="auto"), dict(value="plan")]))
        client._modes(self.options)
        await client._work_mode()
        self.assertEqual(client.mode, "auto")
        before = len(self.writes)
        await client._work_mode()
        self.assertEqual(len(self.writes), before)
        self.updates.inspecting = True
        await client._work_mode()
        self.assertEqual(client.mode, "plan")
        self.updates.inspecting = False
        self.updates.owner_chat = "other"
        await client._work_mode()
        self.assertEqual(client.mode, "default")
        self.assertNotIn("session/prompt", [x["method"] for x in self.writes])

    async def test_legacy_session_cannot_receive_evidence_in_write_mode(self):
        self.verified_owner()
        self.updates.inspecting = True
        client = agy_live.Session(self.proc)
        client.mode, client.modes = "auto", {"auto", "default"}
        with self.assertRaises(UpdateFailed):
            await client._work_mode()
        self.assertFalse(self.writes)

    async def test_acp_late_mode_notices_do_not_look_like_actions(self):
        self.verified_owner()
        client = agy_live.Session(self.proc)
        client.session = "shared"
        client.mode, client.modes = "auto", {"auto", "plan"}

        def respond(msg):
            for event in events:
                self.emit(method="session/update", params=dict(sessionId="shared", update=event))
            self.acp_event('{"jarvis_read":[]}')
            self.emit(id=msg["id"], result={"stopReason": "end_turn"})
        self.respond = respond
        for mode in ("auto", "plan"):
            client.mode = mode
            self.updates.inspecting = mode == "plan"
            events = [dict(sessionUpdate="current_mode_update", currentModeId=mode),
                      dict(sessionUpdate="config_option_update", configOptions=[dict(id="mode", currentValue=mode)])]
            await client.prompt("fixture", 2)
            self.assertTrue(self.updates.routing_only)
            for other in (dict(sessionUpdate="tool_call", toolCallId="t"), dict(sessionUpdate="future_action")):
                events.insert(0, other)
                await client.prompt("fixture", 2)
                self.assertFalse(self.updates.routing_only)
                events.pop(0)
        events = [dict(sessionUpdate="current_mode_update", currentModeId="auto")]
        with self.assertRaises(UpdateFailed):
            await client.prompt("fixture", 2)

    async def test_codex_one_command_decision_cannot_cross_turns(self):
        self.verified_owner()
        client = codex_live.Session(self.proc, self.updates)
        self.assertEqual(client.policy, "on-request")
        client.thread, client.turn = "thread", "live"
        self.respond = lambda _: None
        params = dict(threadId="thread", turnId="live", itemId="call", command="example", cwd=str(self.root))
        for i, request in enumerate((dict(params, turnId="old"), params)):
            self.emit(method="item/commandExecution/requestApproval", id=i, params=request)
        self.emit(id=3, result={})
        with mock.patch.object(codex_live.native_work, "review", return_value=True) as check:
            await client.read()
            check.assert_awaited_once()
        self.assertEqual([x["result"]["decision"] for x in self.writes], ["decline", "accept"])

    async def test_acp_same_session_before_first_response_keeps_model_and_effort(self):
        self.respond = self.acp
        client = agy_live.Session(self.proc)
        self.assertEqual(await client.setup(str(self.root), "Fixture (Medium)", None), "shared")
        self.assertEqual([v["currentValue"] for v in self.options], ["id", "med"])
        answer = await asyncio.wait_for(client.prompt("first", 2), 3)
        self.assertEqual(answer, "updated answer")
        prompts = [x["params"] for x in self.writes if x["method"] == "session/prompt"]
        self.assertEqual([p["sessionId"] for p in prompts], ["shared", "shared"])
        self.assertIn("the new note", prompts[-1]["prompt"][0]["text"])
        self.assertEqual(prompts[-1]["prompt"][1]["type"], "image")
        self.assertFalse(client.routing_only)

    async def test_acp_unknown_model_fails_before_sending_user_input(self):
        self.respond = self.acp
        with self.assertRaises(ValueError):
            await agy_live.Session(self.proc).setup(str(self.root), "Unavailable (High)", None)
        self.assertEqual([m["method"] for m in self.writes], ["initialize", "session/new"])

    async def test_microphone_stt_failure_does_not_send_half_a_batch(self):
        recording = self.root / "speech.wav"
        recording.write_bytes(b"synthetic")
        self.assertTrue(self.updates.offer(Addition("", (self.photo, recording), "voice", True)))
        with mock.patch("app.voice_stt.transcribe_turn_audio", return_value=[""]), self.assertRaises(UpdateFailed):
            await self.updates.take()
        self.ch.record_attachment_outcome.assert_not_called()

    async def test_material_display_policy_survives_native_subtask(self):
        async def native(*args, **kwargs):
            self.inject()
            await asyncio.wait_for(self.updates.take(), 2)
            return "ok"
        await self.updates.run(self.ch, self.root, self.prepared, prepare_turn_attachments,
                               SimpleNamespace(ask=native), "first", self.route, [], [])
        self.assertTrue(wechat_output.MEDIA_INPUT.get())
        self.assertFalse(self.updates.accepting)

    async def test_authenticated_adapter_uses_scoped_warm_session_without_extra_approvals(self):
        from app import agy_warm_pool as pool
        proc = self.proc
        self.respond = self.acp
        proc.returncode, proc.pid, proc.stderr = None, 77, asyncio.StreamReader()
        proc.wait, proc.kill, proc.stdin.close = mock.AsyncMock(), mock.Mock(), mock.Mock()
        key = ("Fixture", (str(self.root),), str(self.root), "scope", "default", "medium")
        session = pool.AgyWarmSession(key, 1, mock.Mock())
        with (mock.patch.object(pool, "WinJobProcessGuard"),
              mock.patch.object(pool.game_guard, "prepare_agy_headless_env", return_value={}),
              mock.patch.object(pool.game_guard, "check_agy_ready"),
              mock.patch.object(pool, "register_jarvis_agy_session"),
              mock.patch.object(pool, "retire_jarvis_agy_session"),
              mock.patch.object(asyncio, "create_subprocess_exec", return_value=proc) as spawn):
            try:
                result, conversation = await session.ask("agy", {}, lambda *_: ("question", {}),
                                                        wall_timeout=4, idle_timeout=2, enforce_guards=True)
                self.assertEqual((result, conversation), ("updated answer", "shared"))
                self.assertEqual(session.turn_count, 1)
                spawn.assert_awaited_once()
                self.assertIn("acp", spawn.call_args.args)
                self.assertIn(str(self.root), spawn.call_args.args)
                self.assertNotIn("--dangerously-skip-permissions", spawn.call_args.args)
            finally:
                await session.aclose()

    async def test_staged_file_cannot_be_silently_replaced_during_inference(self):
        self.inject()
        job = self.updates._pending[0][1]
        prepared = await asyncio.wrap_future(job)
        prepared.staged[0].write_bytes(b"changed")
        with self.assertRaises(UpdateFailed):
            await self.updates.take()
        self.ch.record_attachment_outcome.assert_not_called()

    async def test_native_stop_targets_only_the_running_session(self):
        sent = asyncio.Event()
        self.updates.handle = SimpleNamespace(stopped=True, stop_result="")
        def respond(msg):
            if msg.get("method") == "session/cancel":
                self.emit(id=999, result={"stopReason": "cancelled"})
                self.emit(id=self.writes[0]["id"], result={"stopReason": "cancelled"})
            sent.set()
        self.respond = respond
        client = agy_live.Session(self.proc)
        client.session = "demo"
        wait = asyncio.create_task(client.prompt("fixture", 2))
        await asyncio.wait_for(sent.wait(), 1)
        wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait
        self.assertEqual(self.updates.handle.stop_result, "ack")
        self.assertEqual(self.writes[-1]["method"], "session/cancel")
        self.assertEqual(self.writes[-1]["params"], {"sessionId": "demo"})

    async def test_native_codex_interrupt_references_the_accepted_turn(self):
        self.updates.handle = SimpleNamespace(stopped=True, stop_result="")
        def ack(msg):
            if msg["method"] == "turn/interrupt":
                self.emit(id=msg["id"], result={})
                self.emit(method="turn/completed", params=dict(threadId="other", turn=dict(id="original", status="interrupted")))
                self.emit(method="turn/completed", params=dict(threadId="shared", turn=dict(id="original", status="interrupted")))
            if msg["method"] == "turn/start":
                self.emit(id=msg["id"], result={"turn": {"id": "original"}})
        self.respond = ack
        client = codex_live.Session(self.proc, self.updates)
        client.thread = "shared"
        wait = asyncio.create_task(client.drive("fixture", [], self.route, []))
        for _ in range(100):
            if client.turn:
                break
            await asyncio.sleep(0.005)
        wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait
        self.assertEqual(self.updates.handle.stop_result, "ack")
        self.assertEqual(self.writes[-1]["method"], "turn/interrupt")
        self.assertEqual(self.writes[-1]["params"], {"threadId": "shared", "turnId": "original"})

    async def test_permission_request_is_not_a_new_approval(self):
        def permission(msg):
            self.emit(id=5, result={})

        self.respond = permission
        self.emit(id=4, method="session/request_permission", params={"sessionId": "shared"})
        client = agy_live.Session(self.proc)
        self.assertEqual((await client.read())["id"], 5)
        self.assertTrue(client.denied)
        self.assertEqual(self.writes[0]["result"]["outcome"], {"outcome": "cancelled"})

    async def test_requires_exact_one_time_permission_local_to_this_session(self):
        from app import desktop_actions
        turn = desktop_actions.DesktopTurn()
        turn.supervised = True
        self.ch.name = "desktop"
        turn.approve_native = mock.Mock(return_value=True)
        self.addCleanup(desktop_actions.CURRENT.reset, desktop_actions.CURRENT.set(turn))
        call = dict(kind="execute", toolCallId="c", title="decoy", rawInput={"CommandLine": "Write-Output example"})
        once = dict(kind="allow_once", optionId="one")
        req = dict(sessionId="here", toolCall=call, options=[once, dict(kind="allow_always", optionId="all")])
        for bad in (dict(req, sessionId="other"), dict(req, options=[once, once]),
                    dict(req, options=req["options"][1:]), dict(req, toolCall=dict(call, rawInput={})),
                    dict(req, toolCall=dict(call, rawInput={"cmd": "a" * 1500}))):
            self.assertIsNone(await agy_live._permission(bad, "here"))
        turn.approve_native.assert_not_called()
        self.respond = lambda msg: self.emit(id=10, result={})
        self.emit(id=23, method="session/request_permission", params=req)
        client = agy_live.Session(self.proc)
        client.session = "here"
        await client.read()
        preview = turn.approve_native.call_args.args[0]
        self.assertIn("Write-Output example", preview)
        self.assertNotIn("decoy", preview)
        self.assertEqual(self.writes[0]["result"]["outcome"], {"outcome":"selected", "optionId":"one"})
        turn.approve_native.return_value = False
        self.assertIsNone(await agy_live._permission(req, "here"))
        self.assertEqual(turn.approve_native.call_count, 2)

    def test_model_effort_is_a_session_dimension_not_a_skills_revision(self):
        from app.agy_warm_pool import AgyWarmPool
        from app.runners import AgyRunner
        runner = AgyRunner()
        with mock.patch("app.runners.compute_scope_skill_index_hash", return_value="identical"):
            first = runner._execution_key(self.route, self.root, [], ())
            second = runner._execution_key(SimpleNamespace(model="fixture", effort="high"), self.root, [], ())
        self.assertNotEqual(first, second)
        self.assertEqual(first[:4], second[:4])
        self.assertNotEqual(AgyWarmPool._topic_key(first, "same"), AgyWarmPool._topic_key(second, "same"))
