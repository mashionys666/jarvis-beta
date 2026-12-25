"""Synthetic career-planning requests through desktop and authenticated WeChat ingress."""
import asyncio
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import urllib.request
from unittest import TestCase, IsolatedAsyncioTestCase, mock

from app import api_tool_loop, backends, desktop_actions, runners, tools, turn_control, turn_updates
from app.turn_feedback import submit_tracked, TurnFeedback
from core import cron_plans, agenda


QUESTION = "帮我查下明年换工作的那条待办和准备方向，先不用面试。每两周挑一遍市场信息提醒我。"
PLAN = dict(action="add", title="方向准备", schedule="every14d@09:00", mode="fresh_digest",
            source="business", prompt="岗位|就业", start_date="2027-01-04")
REQUEST = dict(jarvis_read=[dict(tool="todo_manage", action="list"),
                            dict(tool="memory_drawer", action="query", query="准备方向")],
               jarvis_tool="plan_schedule", arguments=PLAN)


class InstalledApplications(TestCase):
    def test_generic_launch_verified_once_and_status_never_starts(self):
        from scripts import pc_ctl
        from pathlib import Path
        target = Path("unused.exe")
        with mock.patch.object(pc_ctl.installed_apps, "resolve", return_value=(target, "")), \
             mock.patch.object(pc_ctl, "_launch") as launch, \
             mock.patch.object(pc_ctl, "_matching_clients", side_effect=[[], [], [1], [1], None]):
            self.assertFalse(pc_ctl.app_control("星图", start=False)["running"])
            launch.assert_not_called()
            first = pc_ctl.app_control("星图", start=True)
            self.assertTrue(first["running"])
            self.assertFalse(first["already_running"])
            self.assertTrue(pc_ctl.app_control("星图", start=True)["already_running"])
            self.assertFalse(pc_ctl.app_control("星图", start=True)["ok"])
            launch.assert_called_once_with(target)

    def test_catalog_exact_unique_and_refresh(self):
        from core import installed_apps as apps
        from pathlib import Path
        items = [("Nebula Game", "other.exe"), ("Nebula Studio", "alpha.exe")]
        with mock.patch.object(apps.packaged_apps, "resolve", return_value=(set(), True)), \
             mock.patch.object(apps.sys, "platform", "win32"), mock.patch.object(apps, "_programs", return_value=[]), \
             mock.patch.object(apps, "_registrations", return_value=items), mock.patch.object(apps, "_target", side_effect=Path):
            self.assertEqual(apps.resolve("Nebula")[1], "missing")
            self.assertEqual(apps.resolve("NEBULAstudio")[0], Path("alpha.exe"))
            items.append(("星图", "new.exe"))
            self.assertEqual(apps.resolve("星图")[0], Path("new.exe"))
            items.append(("星图", "another.exe"))
            self.assertEqual(apps.resolve("星图"), (None, "ambiguous"))

    def test_unsupported_shortcuts_and_duplicates_never_launch(self):
        from scripts import pc_ctl
        from core import installed_apps as apps
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "example.lnk"
            for flags in (0x20, 0x2000):
                p.write_bytes(bytes([76]) + bytes(19) + flags.to_bytes(4, "little"))
                self.assertEqual(apps._shortcut(p), "")
        with mock.patch.object(pc_ctl, "_launch") as launch:
            for reason in ("missing", "ambiguous", "unsupported"):
                with mock.patch.object(apps, "resolve", return_value=(None, reason)):
                    self.assertFalse(pc_ctl.app_control("Sample", start=True)["ok"])
            launch.assert_not_called()


class Channels(TestCase):
    def setUp(self):
        from app.test_action_integration import DesktopIntegration
        from app.test_turn_updates import Interactive
        self.gateway = lambda: Interactive.gateway(self)
        self.message = lambda text: Interactive.message(self, "text", Content=text)
        self.ctx = ctx = DesktopIntegration()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        self.base = ctx.base
        route = backends.RouteDecision("agy", "fixture", "medium", "Fixture", "offline")
        backends.decide_route.return_value = backends.reuse_route_for_quota.return_value = route
        self.approve = ctx.orch.approve_action = mock.Mock(return_value=True)
        ctx.orch.approve_native = mock.Mock(return_value=False)
        self.enterContext(mock.patch.object(tools, "is_skill_lit", return_value=True))
        self.calls = []
        self.answers = [REQUEST, {"jarvis_commit": True}]

        async def ask(runner, prompt, route, cards, alerts, **kw):
            self.calls.append(prompt)
            turn = turn_updates.CURRENT.get()
            turn.routing_only = getattr(self, "routing_only", True)
            if getattr(self, "native_activity", False) and not turn.inspecting:
                turn.native_activity, turn.routing_only = True, False
            if active := desktop_actions.CURRENT.get():
                active.arm_cli()
                active.cli_routing_only = turn_updates.CURRENT.get().routing_only
            answer = self.answers.pop(0)
            return answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        self.enterContext(mock.patch.object(runners.AgyRunner, "ask", ask))

    def desktop(self, question):
        event = threading.Event()
        done = []
        def finish(text):
            done.append(str(text))
            event.set()
        submit_tracked(self.ctx.orch, TurnFeedback(), question, updates=turn_updates.TurnUpdates(),
                       on_done=finish, on_stopped=lambda: finish("STOP"), on_error=finish)
        self.assertTrue(event.wait(12))
        return done[0]

    def seed(self):
        for name, args in (("todo_manage", dict(action="add", content="明年跳槽 参考 T-33")),
                           ("memory_drawer", dict(action="record", drawer="note", text="准备方向 D-81"))):
            result = tools.execute_structured_tool(name, args, data_dir=self.base)
            self.assertTrue(result["ok"], result)

        row, = agenda.read(self.base, datetime.now().date())
        agenda.update(self.base, row.code, "context")
        out = tools.execute_structured_tool("todo_manage", dict(action="add", content="private-X89"), data_dir=self.base)
        self.assertTrue(out["ok"])

    def verify(self, reply):
        self.assertIn("方向准备", reply)
        self.assertIn("T-33", self.calls[-1])
        self.assertNotIn("private-X89", self.calls[-1])
        self.assertIn("D-81", self.calls[-1])
        self.assertEqual(len(self.calls), 2)
        self.ctx.orch.approve_native.assert_not_called()
        self.approve.assert_not_called()
        plan, = cron_plans.list_plans(self.base)
        start = datetime(2027, 1, 4, 9)
        for days, due in ((-1, False), (0, True), (0, False), (7, False), (14, True), (14, False), (0, False)):
            claimed = cron_plans.claim_due_plan(plan["id"], start+timedelta(days=days), data_dir=self.base)
            self.assertEqual(bool(claimed), due)

    def test_missed_model_keyword_recovers_only_an_existing_owner_phrase(self):
        self.seed()
        self.answers[0] = dict(REQUEST, jarvis_read=[REQUEST["jarvis_read"][0],
                               dict(tool="memory_drawer", action="query", query="换工作")])
        self.verify(self.desktop(QUESTION))

    def test_api_only_an_already_proposed_local_addition_can_follow_reads(self):
        from app.test_v065_api_tool_loop_and_evolve import _reply, _call

        self.seed()
        token = turn_control.ORIGIN.set(turn_control.Origin("wechat/owner"))
        self.addCleanup(turn_control.ORIGIN.reset, token)
        def run(batched):
            read = _call("todo_manage", {"action": "list"})
            write = _call("plan_schedule", PLAN, ident="b")
            if batched:
                read["choices"][0]["message"]["tool_calls"].extend(write["choices"][0]["message"]["tool_calls"])
            frames = [read] + ([] if batched else [write]) + [_reply("done")]
            schemas = [dict(function=dict(name=n)) for n in ("todo_manage", "plan_schedule")]
            with mock.patch.object(api_tool_loop, "get_api_tool_schemas", return_value=schemas):
                asyncio.run(api_tool_loop.run_api_tool_loop(mock.Mock(side_effect=frames),
                    {"messages":[{"role":"user","content":QUESTION}]}, endpoint="fixture",
                    user_text=QUESTION, data_dir=self.base))
        run(False)
        self.assertFalse(cron_plans.list_plans(self.base))
        run(True)
        self.assertEqual(len(cron_plans.list_plans(self.base)), 1)

    def test_offline_authorization_cannot_be_sent_to_cloud_model(self):
        from scripts import cloud_node
        with mock.patch.object(cloud_node, "_turn_targets", return_value=("", "")), \
             mock.patch.object(cloud_node, "_cloud_deepseek_fallback") as fallback, \
             mock.patch.object(cloud_node, "send_wechat") as send, \
             mock.patch.object(cloud_node, "_take_staged_attachments") as take:
            self.message("授权 123456789ABC")
            fallback.assert_not_called()
            take.assert_not_called()
            self.assertNotIn("123456789ABC", send.call_args.args[-1])

    def test_native_challenge_returns_to_wechat_without_desktop_or_model_replay(self):
        from app import agy_live, mobile_gateway, native_work

        self.gateway()
        requested = threading.Event()
        preview = []
        calls = []
        def send(title, body):
            preview.append(body)
            requested.set()
            return True, "ok"

        async def ask(runner, *args, **kwargs):
            calls.append(bool(native_work.owner_turn()))
            req = dict(sessionId="s", options=[dict(kind="allow_once", optionId="once")],
                       toolCall=dict(kind="execute", toolCallId="t", rawInput={"CommandLine": "example"}))
            approved = await agy_live._permission(req, "s")
            return "consent-ok" if approved == "once" else "not-approved"

        with mock.patch.object(mobile_gateway, "send_wechat", side_effect=send), \
             mock.patch.object(runners.AgyRunner, "ask", ask):
            worker = threading.Thread(target=self.message, args=("在项目里处理这个文件",), daemon=True)
            worker.start()
            self.assertTrue(requested.wait(6))
            self.assertIn("example", preview[0])
            code = preview[0].split("授权 ")[1].split("」")[0]
            self.message("授权 " + code)
            worker.join(7)
            self.assertFalse(worker.is_alive())
            self.assertIn("consent-ok", self.outbound.call_args.args[-1])
            self.message("授权 " + code)
            self.assertIn("没有匹配", self.outbound.call_args.args[-1])
            self.assertEqual(calls, [True])
            self.ctx.orch.approve_native.assert_not_called()
            self.approve.assert_not_called()

    def test_wechat_registered_app_needs_no_desktop_click(self):
        self.gateway()
        for args, alias in [(dict(action="uu", value="on"), "uu"),
                            (dict(action="app_open", alias="Nebula Studio"), "Nebula Studio"),
                            (dict(action="app-open", alias="星图工作室"), "星图工作室")]:
            self.answers = [dict(jarvis_tool="pc_control", arguments=args)]
            response = dict(ok=True, alias=alias, running=True, already_running=False)
            with mock.patch.object(tools.jarvis_proc, "run", return_value=mock.Mock(
                    stdout=json.dumps(response), returncode=0)) as run:
                self.message("帮我把电脑上的 " + alias + " 打开")
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][-2:], ["app-open", alias])
                self.assertIs(run.call_args.kwargs["shell"], False)
                self.assertIn("已启动", self.outbound.call_args.args[-1])
                self.assertNotIn("已联网", self.outbound.call_args.args[-1])
                self.approve.assert_not_called()
                self.ctx.orch.approve_native.assert_not_called()

    def test_status_is_read_only_and_can_be_folded_into_identical_launch(self):
        from app import owner_skills
        req = dict(jarvis_read=[dict(tool="pc_control", action="app_status", alias="Nebula")])
        self.answers = [req]
        response = dict(ok=True, alias="Nebula", running=False)
        with mock.patch.object(tools.jarvis_proc, "run", return_value=mock.Mock(
                stdout=json.dumps(response), returncode=0)) as run:
            self.assertIn("没检测到", self.desktop("看一下它还在运行吗"))
            self.assertEqual(run.call_args.args[0][-2:], ["app-status", "Nebula"])
        req.update(jarvis_tool="pc_control", arguments=dict(action="app_open", alias="Nebula"))
        self.assertEqual(owner_skills.parse(json.dumps(req), self.base)[0], [])
        req["arguments"]["alias"] = "Another"
        with self.assertRaises(ValueError):
            owner_skills.parse(json.dumps(req), self.base)

    def test_remote_launch_no_arbitrary_programs_no_silent_close(self):
        from app import owner_skills
        for args in (dict(action="app_open", alias="cmd.exe"), dict(action="app_open", alias="desktop"),
                     dict(action="uu", value="off"), dict(action="uu", value="on", path="extra")):
            with self.assertRaises(ValueError):
                owner_skills.parse(json.dumps(dict(jarvis_tool="pc_control", arguments=args)), self.base)

    def test_desktop_launch_without_evidence_is_not_reported_as_success(self):
        self.answers = [dict(jarvis_tool="pc_control", arguments=dict(action="uu", value="on"))]
        with mock.patch.object(tools.jarvis_proc, "run", return_value=mock.Mock(stdout='{"ok": true}', returncode=0)):
            reply = self.desktop("帮我打开 UU 远程")
        self.assertNotIn("已启动", reply)
        self.assertNotIn("待办", reply)

    def test_api_rejects_program_arguments_and_tainted_launch(self):
        for args in ({"alias": "A", "path": "foo"}, {"alias": "--help"}, {"alias": "A/B"},
                     {"alias": "a.bat"}, {"alias": "C:\\run.exe"}, {"alias": "app", "args": "run"}):
            with self.assertRaises(ValueError):
                tools._call_arguments("pc_control", dict(action="app_open", **args))
        with mock.patch.object(tools.jarvis_proc, "run") as run:
            result = tools.execute_structured_tool("pc_control", dict(action="app_open", alias="Nebula"),
                                                   tainted=True, data_dir=self.base)
            self.assertFalse(result["ok"])
            run.assert_not_called()

    def test_desktop_career(self):
        self.seed()
        self.verify(self.desktop(QUESTION))

    def test_wechat_career(self):
        gateway = self.gateway()
        self.base = gateway.base
        self.seed()
        self.message(QUESTION)
        self.outbound.assert_called_once()
        self.verify(self.outbound.call_args.args[-1])

    def test_untrusted_results_cannot_substitute_an_action(self):
        self.seed()
        self.answers[-1] = dict(jarvis_tool="plan_schedule", arguments=dict(PLAN, title="other"))
        self.assertIn("没有执行", self.desktop(QUESTION))
        self.assertFalse(cron_plans.list_plans(self.base))

    def test_same_channel_only_single_use(self):
        self.gateway()
        self.answers = [dict(jarvis_tool="timer_remind", arguments=dict(
            action="add", content="synthetic", at="+2m", cloud=True))]
        with mock.patch.object(tools.jarvis_proc, "run", return_value=mock.Mock(
                stdout="ok", returncode=0)) as run:
            self.message("请托管这条云提醒")
            self.approve.assert_not_called()
            text = self.outbound.call_args.args[-1]
            import re
            match = re.search(r"确认 ([0-9A-F]{12})", text)
            self.assertIsNotNone(match, text)
            code = match[0]
            self.assertIn("未执行", self.desktop(code))
            run.assert_not_called()
            self.message(code)
            run.assert_called_once()
            self.message(code)
            run.assert_called_once()
            self.assertEqual(len(self.calls), 1)

    def test_disabled_skill_is_rechecked_on_commit(self):
        from app import owner_skills
        with mock.patch.object(tools, "_disabled_tools", return_value={"plan_schedule"}):
            with self.assertRaises(ValueError):
                owner_skills.parse(json.dumps(REQUEST), self.base)

    def test_decline_and_expiry_do_not_authorize_other_chats_or_modified_attachments(self):
        self.enterContext(mock.patch.dict(tools._PENDING_APPROVALS, {}, clear=True))
        src = self.base / "demo.txt"
        src.write_text("first", encoding="utf-8")
        def prepare(chat, code=""):
            token = turn_control.ORIGIN.set(turn_control.Origin(chat))
            try:
                return tools._approval("feishu_send_or_drive", "send-file", {"confirmation_code": code},
                                       self.base, {}, ["upload", src.name], (src,), code)
            finally:
                turn_control.ORIGIN.reset(token)
        code = prepare("wechat/a")["confirmation_code"]
        self.assertEqual(prepare("wechat/b", code)["status"], "blocked")
        src.write_text("second", encoding="utf-8")
        self.assertEqual(prepare("wechat/a", code)["status"], "blocked")
        src.write_text("first", encoding="utf-8")
        with mock.patch.object(tools.time, "monotonic", return_value=tools.time.monotonic()+301):
            self.assertEqual(prepare("wechat/a", code)["status"], "blocked")
        self.assertNotIn(code, tools._PENDING_APPROVALS)

    def test_native_execution_cannot_be_silently_repeated_as_a_host_write(self):
        self.answers = [dict(jarvis_tool="plan_schedule", arguments=PLAN)]
        self.routing_only = False
        self.assertIn("没有执行", self.desktop(QUESTION))
        self.assertFalse(cron_plans.list_plans(self.base))

    def test_native_lookup_then_host_queries_need_no_dialog(self):
        self.native_activity = True
        self.seed()
        self.answers = [dict(jarvis_read=REQUEST["jarvis_read"]), {"jarvis_read": [
            {"tool": "plan_schedule", "action": "list"}]}, "verified"]
        self.assertIn("verified", self.desktop(QUESTION))
        self.assertEqual(len(self.calls), 3)
        self.assertIn("T-33", self.calls[-1])
        self.assertIn("D-81", self.calls[-1])
        self.approve.assert_not_called()
        self.assertFalse(cron_plans.list_plans(self.base))

    def test_evidence_followup_cannot_clear_prior_native_work(self):
        self.native_activity = True
        self.seed()
        self.approve.return_value = False
        self.assertIn("没有执行", self.desktop(QUESTION))
        self.approve.assert_called_once()
        self.assertIn(PLAN["title"], self.approve.call_args.args[0])
        self.assertFalse(cron_plans.list_plans(self.base))

    def test_native_then_local_write_requires_one_exact_review(self):
        self.native_activity = True
        self.answers = [dict(jarvis_tool="plan_schedule", arguments=PLAN)]
        self.assertIn(PLAN["title"], self.desktop(QUESTION))
        self.approve.assert_called_once()
        self.assertIn(PLAN["prompt"], self.approve.call_args.args[0])
        self.assertEqual(len(cron_plans.list_plans(self.base)), 1)
        self.assertEqual(len(self.calls), 1)

    def test_wechat_mixed_request_gets_one_review_on_phone(self):
        from app import mobile_gateway
        self.base = self.gateway().base
        self.native_activity = True
        alias = "Example " + self.base.name[-6:]
        self.answers = [dict(jarvis_tool="pc_control", arguments=dict(action="app-open", alias=alias))]
        requested, messages = threading.Event(), []
        def send(title, body):
            messages.append(body)
            requested.set()
            return True, "ok"

        response = dict(ok=True, alias=alias, running=True, already_running=True)
        with mock.patch.object(mobile_gateway, "send_wechat", side_effect=send), \
             mock.patch.object(tools.jarvis_proc, "run", return_value=mock.Mock(
                 stdout=json.dumps(response), returncode=0)) as run:
            worker = threading.Thread(target=self.message, args=("先看说明，再打开选中的应用",), daemon=True)
            worker.start()
            self.assertTrue(requested.wait(6))
            self.assertIn(alias, messages[0])
            run.assert_not_called()
            self.message("授权 " + messages[0].split("授权 ")[1].split("」")[0])
            worker.join(7)
            self.assertFalse(worker.is_alive())
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-2:], ["app-open", alias])
            self.assertEqual(len(messages), 1)
            self.approve.assert_not_called()
            self.assertEqual(len(self.calls), 1)

    def test_mixed_app_revision_needs_fresh_exact_approval_and_executes_only_new_alias(self):
        from app import owner_skills
        self.native_activity = True
        before = dict(action="app-open", alias="Example First")
        after = dict(action="app-open", alias="Example Second")
        for approved in (True, False):
            with self.subTest(approved=approved):
                self.calls.clear()
                self.approve.reset_mock()
                self.answers = [dict(jarvis_tool="pc_control", arguments=args) for args in (before, after)]
                previews = []

                def review(text):
                    inputs = turn_updates.CURRENT.get()
                    previews.append(text)
                    if len(previews) == 1:
                        self.assertIn(before["alias"], text)
                        self.assertTrue(inputs.offer(turn_updates.Addition("改为打开第二个应用", (), "改为打开第二个应用")))
                        return True  # The stale dialog must not authorize either operation.
                    self.assertIn(after["alias"], text)
                    self.assertNotIn(before["alias"], text)
                    self.assertEqual(inputs.review_revision, 1)
                    self.assertFalse(owner_skills.can_submit(inputs, ("pc_control", after), 1))
                    return approved

                self.approve.side_effect = review
                response = dict(ok=True, alias=after["alias"], running=True, already_running=True)
                with mock.patch.object(tools.jarvis_proc, "run", return_value=mock.Mock(
                        stdout=json.dumps(response), returncode=0)) as run:
                    reply = self.desktop("先看说明，然后打开第一个应用")
                self.assertEqual(self.approve.call_count, 2)
                self.assertEqual(len(self.calls), 2)
                if approved:
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[0][-2:], ["app-open", after["alias"]])
                    self.assertIn(after["alias"], reply)
                else:
                    run.assert_not_called()
                    self.assertIn("没有执行", reply)

    def test_mixed_app_revision_cannot_change_tool_or_operation(self):
        self.native_activity = True
        for name, args in (("pc_control", dict(action="prepare", operation="shutdown")),
                           ("todo_manage", dict(action="add", content="replacement"))):
            with self.subTest(tool=name, action=args["action"]):
                self.calls.clear()
                self.approve.reset_mock()
                self.answers = [dict(jarvis_tool="pc_control", arguments=dict(action="app-open", alias="Example")),
                                dict(jarvis_tool=name, arguments=args)]

                def review(_):
                    self.assertTrue(turn_updates.CURRENT.get().offer(turn_updates.Addition("修改请求", (), "修改请求")))
                    return True

                self.approve.side_effect = review
                with mock.patch.object(tools.jarvis_proc, "run") as run:
                    reply = self.desktop("先看说明，然后打开应用")
                self.assertIn("原提案已取消", reply)
                self.approve.assert_called_once()
                run.assert_not_called()
                self.assertEqual(len(self.calls), 2)

    def test_wechat_after_native_lookup_can_only_prepare_then_owner_confirms_once(self):
        import re
        from scripts import pc_ctl

        self.base = self.gateway().base
        self.native_activity = True
        self.enterContext(mock.patch.dict(tools._PENDING_APPROVALS, {}, clear=True))
        pending = self.base / "memory/.pc_ctl_pending.json"
        tokens = self.enterContext(mock.patch.object(pc_ctl, "secrets"))
        tokens.token_hex.side_effect = ["a10f", "c20d"]
        self.answers = [
            dict(jarvis_tool="pc_control", arguments={"action": "shutdown"}),
            dict(jarvis_tool="pc_control", arguments={"action": "prepare", "operation": "shutdown"}),
        ]
        def simulate(argv, **kw):
            self.assertEqual(kw["env"]["JARVIS_DATA_DIR"], str(self.base))
            if argv[-2:] == ["prepare", "shutdown"]:
                reply = pc_ctl.prepare_high_risk("shutdown", pending_path=pending)
            else:
                self.assertEqual(argv[-2], "confirm")
                reply = pc_ctl.confirm_high_risk(argv[-1], pending_path=pending, dry_run=True)
            return mock.Mock(returncode=0, stdout=json.dumps(reply))

        with mock.patch.object(tools.jarvis_proc, "run", side_effect=simulate) as run, \
                mock.patch.object(pc_ctl, "_run_hidden", side_effect=AssertionError("no OS calls")):
            confirmations = []
            for question in ("电脑关机", "把我电脑关机"):
                self.message(question)
                text = self.outbound.call_args.args[-1]
                self.assertIn("待确认 · 60 秒后关闭电脑", text)
                self.assertIn("未确认不会执行", text)
                confirmations.append(re.search(r"确认 [0-9A-F]{4}", text)[0])
            self.assertEqual(run.call_count, 2)
            stale, confirmation = confirmations
            self.message(stale)
            self.assertIn("未执行", self.outbound.call_args.args[-1])
            self.assertIn("未执行", self.desktop(confirmation))
            self.assertEqual(run.call_count, 2)
            self.message(confirmation)
            self.assertFalse(pending.exists())
            self.message(confirmation)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(len(self.calls), 2)
            self.approve.assert_not_called()

    def test_desktop_after_native_lookup_can_request_review_but_not_execute_on_denial(self):
        self.native_activity = True
        self.answers = [dict(jarvis_tool="pc_control", arguments={"action": "reboot", "delay": 90})]
        self.approve.return_value = False
        pending = self.base / "memory/.pc_ctl_pending.json"
        pending.parent.mkdir(exist_ok=True)
        def prepare(argv, **kw):
            self.assertIn("prepare", argv)
            pending.write_text("fixture", encoding="utf-8")
            return mock.Mock(returncode=0, stdout=json.dumps(dict(ok=True, code="AB12", summary="重启")))
        with mock.patch.object(tools.jarvis_proc, "run", side_effect=prepare) as run:
            self.desktop("请重启测试机")
            self.approve.assert_called_once_with("重启")
            run.assert_called_once()

    def test_native_activity_never_authorizes_direct_actions_or_model_confirmation(self):
        self.routing_only = False
        with mock.patch.object(tools.jarvis_proc, "run") as run:
            for args in ({"action": "app-open", "alias": "Example"}, {"action": "confirm", "code": "AB12"},
                         {"action": "prepare", "operation": "confirm"}, {"action": "shutdown", "code": "AB12"}):
                self.answers = [dict(jarvis_tool="pc_control", arguments=args)]
                self.assertIn("没有执行", self.desktop("检查一下"))
            run.assert_not_called()
            self.approve.assert_not_called()

    def test_local_power_approval_cannot_be_retargeted_while_dialog_is_open(self):
        self.enterContext(mock.patch.dict(tools._PENDING_APPROVALS, {}, clear=True))
        self.answers = [dict(jarvis_tool="pc_control", arguments={"action": "sleep"})]
        record = self.base / "memory/.pc_ctl_pending.json"
        record.parent.mkdir(exist_ok=True)
        def prepare(*a, **kw):
            record.write_text("first", encoding="utf-8")
            return mock.Mock(returncode=0, stdout=json.dumps(dict(ok=True, code="AB13", summary="休眠")))
        def replace(_):
            record.write_text("second", encoding="utf-8")
            return True
        self.approve.side_effect = replace
        with mock.patch.object(tools.jarvis_proc, "run", side_effect=prepare) as run:
            reply = self.desktop("请让测试机休眠")
            self.approve.assert_called_once()
            run.assert_called_once()
            self.assertIn("已变更", reply)

    def test_desktop_approval_executes_once(self):
        self.answers = [dict(jarvis_tool="timer_remind", arguments=dict(
            action="add", content="synthetic", at="+2m", cloud=True))]
        with mock.patch.object(tools.jarvis_proc, "run", return_value=mock.Mock(stdout="OK", returncode=0)) as run:
            self.desktop("请托管这条云提醒")
            self.approve.assert_called_once()
            run.assert_called_once()
            self.assertIn("--cloud", run.call_args.args[0])

    def test_desktop_denial_no_invocation(self):
        self.approve.return_value = False
        self.answers = [dict(jarvis_tool="timer_remind", arguments=dict(
            action="add", content="synthetic", at="+2m", cloud=True))]
        with mock.patch.object(tools.jarvis_proc, "run") as run:
            self.desktop("请托管这条云提醒")
            self.approve.assert_called_once()
            run.assert_not_called()


class LocalDisconnect(IsolatedAsyncioTestCase):
    async def test_headers_wait_shutdown_on_wire(self):
        await self.disconnect(False)

    async def test_body_wait_shutdown_on_wire(self):
        await self.disconnect(True)

    async def disconnect(self, headers):
        ready, disconnected = threading.Event(), threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if headers:
                    self.send_response(200)
                    self.end_headers()
                else:
                    ready.set()
                self.connection.settimeout(4)
                if self.connection.recv(1) == b"":
                    disconnected.set()

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def send(req):
                    opener = turn_control.instrument_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
                    with opener.open(req, timeout=4) as resp, turn_control.watch_response(resp):
                        ready.set()
                        return resp.read()

                handle = api_tool_loop.TurnHandle()
                async def request():
                    await handle.wait_for_response(send, f"http://127.0.0.1:{server.server_port}")
                task = asyncio.create_task(handle.run(request(), lambda: None))
                self.assertTrue(await asyncio.to_thread(ready.wait, 2))
                for _ in range(60):
                    if handle._socket:
                        break
                    await asyncio.sleep(0.005)
                self.assertTrue(handle.cancel())
                await task
                self.assertTrue(await asyncio.to_thread(disconnected.wait, 1))
                self.assertEqual(handle.stop_result, "disconnected")
            finally:
                await asyncio.to_thread(server.shutdown)
