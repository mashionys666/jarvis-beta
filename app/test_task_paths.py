"""Task history from real local dispatch. No real provider, destination or user files."""
import asyncio
import json
import os
import sys
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from app import task_path as path, turn_feedback
from app.test_desktop_actions import calls
from app.test_work_manual import _call
from core.ipc_bus import IpcBusClient, IpcBusServer, get_default_pipe_name
from scripts import cockpit_paths


class ActivityTests(TestCase):
    def setUp(self):
        self.ns = 0
        self.book = path.TaskPaths(lambda: self.ns)

    def advance(self, ms):
        self.ns += ms * 1_000_000

    def test_exclusive_monotonic_durations_and_no_private_strings(self):
        trace = self.book.begin("private-channel")
        self.addCleanup(path.CURRENT.reset, path.CURRENT.set(trace))
        self.advance(4)
        path.mark("model", provider="private-url")
        self.advance(110)
        path.tool("memory_drawer", "private-action")
        self.advance(5)
        path.receipt(dict(status="unknown", message="private content"))
        self.advance(8)
        row = self.book.snapshot()["turns"][0]
        self.assertEqual(row["ms"], 127)
        self.assertEqual([s["ms"] for s in row["steps"]], [4,110,5,8])
        self.assertEqual(row["steps"][2]["state"], "unknown")
        self.assertNotIn("private", json.dumps(row))
        self.assertEqual(trace.callback(lambda arg: arg, "replied")("private"), "private")
        self.advance(900)
        path.mark("model")
        snapshot = self.book.snapshot()
        self.assertEqual(snapshot["turns"][0]["ms"], 127)
        self.assertTrue(self.book.snapshot(snapshot["rev"])["unchanged"])
        self.assertNotIn("private", json.dumps(snapshot))

    def test_no_cross_talk_between_tasks_worker_threads_and_late_events(self):
        async def work(key):
            await asyncio.sleep(0)
            await asyncio.to_thread(path.tool, key, "list")
            await asyncio.sleep(0)
            path.receipt(dict(ok=True))
            path.CURRENT.get().finish("replied")
        async def run():
            await asyncio.gather(self.book.begin("desktop").follow(work("todo_manage")),
                                 self.book.begin("mobile").follow(work("timer_remind")))
            self.assertIsNone(path.CURRENT.get())
        asyncio.run(run())
        turns = self.book.snapshot()["turns"]
        self.assertEqual({t["channel"]: [s["tool"] for s in t["steps"] if "tool" in s] for t in turns},
                         {"desktop": ["todo_manage"], "mobile": ["timer_remind"]})

    def test_history_bounded_under_load_and_cancelled(self):
        current = self.book.begin("desktop")
        for _ in range(30):
            self.book.begin("plan").finish("replied")
        for _ in range(100):
            current.mark("model", force=True)
        current.finish("cancelled")
        rows = self.book.snapshot()["turns"]
        self.assertEqual(len(rows), path.MAX_TASKS)
        self.assertEqual(len(rows[-1]["steps"]), path.MAX_STEPS)
        self.assertEqual(rows[-1]["dropped"], 101 - path.MAX_STEPS)
        self.assertEqual(rows[-1]["state"], "cancelled")
        self.book.clear()
        self.assertFalse(self.book.snapshot()["turns"])

    def test_compact_tick_and_reject_invalid_ipc(self):
        t = self.book.begin("desktop")
        t.mark("model", provider="agy")
        snap = self.book.snapshot()
        self.assertTrue(path.valid_snapshot(snap, ""))
        self.advance(1050)
        tick = self.book.snapshot(snap["rev"])
        self.assertEqual(tick, {"rev": snap["rev"], "elapsed": [[1, 1050]]})
        self.assertTrue(path.valid_snapshot(tick, snap["rev"]))
        self.assertFalse(path.valid_snapshot(tick, ""))
        t.cli(turn_feedback.ToolReturn.FAILED)
        steps = self.book.snapshot()["turns"][0]["steps"]
        self.assertEqual([(s["phase"],s["ms"],s["state"]) for s in steps[1:3]],
                         [("model",1050,"returned"),("native",0,"failed")])
        for invalid in (dict(body="private"),dict(action="private"),dict(tool="private"),
                        dict(ms="private"),dict(phase="private"),dict(provider="private")):
            response = self.book.snapshot()
            response["turns"][0]["steps"][-1].update(invalid)
            with mock.patch.object(cockpit_paths, "IpcBusClient") as ipc:
                ipc.return_value.call.return_value = response
                self.assertIsNone(cockpit_paths.read_paths(Path.cwd()))

    def test_cli_frames_are_observations_not_guessed_tool_names(self):
        turn = self.book.begin("desktop")
        token = turn_feedback.TURN_EVENT.set(turn.cli)
        try:
            turn.mark("model", provider="codex")
            for state in ("started","completed"):
                turn_feedback.observe_event("codex", {"type": "item."+state, "item": {
                    "type":"command_execution", "command":"private", "exit_code":1}})
            turn_feedback.observe_event("agy", {"event":"step_update","step_type":"tool_call",
                "state":"ACTIVE", "tool_info":{"name":"read_file","args":{"path":"private.png"}}})
        finally:
            turn_feedback.TURN_EVENT.reset(token)
        steps = self.book.snapshot()["turns"][0]["steps"]
        self.assertIn(("command","failed"), [(s["phase"],s["state"]) for s in steps])
        self.assertEqual(steps[-1]["phase"], "attachment")
        self.assertNotIn("private", json.dumps(steps))
        self.assertFalse(any("tool" in s for s in steps))

    def test_subscription_rejection_and_mobile_handoff_are_distinct(self):
        from app.test_subscription_fallback import InteractiveHandoff
        from app.subscription_signals import FailureSignal, SubscriptionRejected
        ctx = InteractiveHandoff()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        ctx.orch._task_paths = self.book
        ctx.cli.side_effect = SubscriptionRejected(FailureSignal("rate_limit", 30))
        ctx.ask("private desktop")
        ctx.ask("private mobile", "mobile")
        mobile, desktop = self.book.snapshot()["turns"]
        self.assertEqual((mobile["channel"], desktop["channel"]), ("mobile", "desktop"))
        self.assertEqual([(s["provider"],s["state"]) for s in desktop["steps"] if "provider" in s],
                         [("agy","failed"), ("gemini_api","returned")])
        self.assertEqual([s["provider"] for s in mobile["steps"] if "provider" in s], ["gemini_api"])
        self.assertNotIn("private", json.dumps(self.book.snapshot()))


class PathIntegration(TestCase):
    def setUp(self):
        from app.test_action_integration import DesktopIntegration
        self.ctx = DesktopIntegration()
        self.addCleanup(self.ctx.doCleanups)
        self.ctx.setUp()
        self.book = self.ctx.orch._task_paths = path.TaskPaths()

    def wait_for_idle(self):
        event = threading.Event()
        self.ctx.orch._loop.call_soon_threadsafe(event.set)
        self.assertTrue(event.wait(3))

    def test_real_workflow_and_disabled_call(self):
        self.ctx.send.side_effect = [calls("openai","private-mint"), "OK"]
        self.ctx.submit("添加待办 private-mint")
        self.wait_for_idle()
        row, = self.book.snapshot()["turns"]
        self.assertEqual(row["state"], "replied")
        self.assertEqual([s.get("tool") for s in row["steps"] if s.get("tool")], ["todo_manage"])
        self.assertEqual([s["phase"] for s in row["steps"]].count("model"), 2)
        self.assertEqual(sum(s["ms"] for s in row["steps"]), row["ms"])
        self.assertNotIn("private-mint", json.dumps(row))
        self.ctx.send.side_effect = [_call("openai", "local_workspace", {
            "action": "read", "path":"private-file.txt"})]
        self.ctx.submit("添加待办 private-mint")
        self.wait_for_idle()
        recent = self.book.snapshot()["turns"][0]
        self.assertNotIn("private",json.dumps(recent))
        self.assertIn("blocked", [s["state"] for s in recent["steps"]])

    def test_no_model_local_route(self):
        self.ctx.submit("/receipts")
        self.wait_for_idle()
        row, = self.book.snapshot()["turns"]
        self.assertEqual([s["phase"] for s in row["steps"]],["queue","prepare","receipts","reply"])
        self.ctx.send.assert_not_called()

    def use_local_bus(self):
        base = self.ctx.base
        token = base / "test-token.bin"
        transport = "pipe" if sys.platform == "win32" else "loopback"
        opts = dict(token_path=token, transport=transport, pipe_name=get_default_pipe_name(f"paths-{os.getpid()}"))
        bus = IpcBusServer(**opts)
        hud = SimpleNamespace(orchestrator=self.ctx.orch, _theme_name="sovereign")
        path.bind_hud(hud,bus)
        bus.start()
        self.addCleanup(bus.stop)
        client = IpcBusClient(**opts, loopback_port=bus.loopback_port)
        self.enterContext(mock.patch.object(cockpit_paths, "IpcBusClient", return_value=client))
        return hud

    def test_real_bus_creator_scope_and_revoke(self):
        hud = self.use_local_bus()
        base = self.ctx.base
        with mock.patch("core.theme.is_creator_active", return_value=True) as creator:
            self.ctx.submit("/receipts")
            self.wait_for_idle()
            snap = cockpit_paths.read_paths(base)
            self.assertEqual(len(snap["turns"]),1)
            self.assertEqual(cockpit_paths.read_paths(base, snap["rev"]), {"rev":snap["rev"], "unchanged":True})
            self.assertIsNone(cockpit_paths.read_paths(base/"another-instance"))
            creator.return_value=False
            self.assertIsNone(cockpit_paths.read_paths(base))
            self.assertFalse(self.ctx.orch._task_paths.snapshot()["turns"])
            hud._theme_name = "standard"
            self.assertIsNone(self.ctx.orch._task_paths.begin("desktop"))

    def test_active_to_finished_through_cockpit_and_authenticated_bus(self):
        from scripts import cockpit_server
        self.use_local_bus()
        self.enterContext(mock.patch("core.theme.is_creator_active", return_value=True))
        with mock.patch.object(cockpit_server, "maybe_trigger_background_radar_check"):
            server = cockpit_server.CockpitHttpServer(
                ("127.0.0.1", 0), data_dir=self.ctx.base, env_path=self.ctx.base/".env",
                auth_manager=cockpit_server.CockpitAuthManager(self.ctx.base/"auth.json"),
                enable_auto_shutdown=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        url = f"http://127.0.0.1:{server.server_port}/api/architecture/tasks?since="

        def read(since=""):
            req = urllib.request.Request(url+since, headers={"X-Cockpit-Req":"1"})
            with opener.open(req, timeout=3) as resp:
                self.assertEqual(resp.headers["Cache-Control"], "no-store")
                return json.load(resp)["snapshot"]

        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        responses = iter([calls("openai", "private-mint"), "OK"])

        def model(*args, **kwargs):
            started.set()
            if not release.wait(10):
                raise TimeoutError
            return next(responses)

        self.ctx.send.side_effect = model
        errors = []
        try:
            self.ctx.orch.submit("添加待办 private-mint", lambda _:finished.set(), errors.append)
            self.assertTrue(started.wait(8))
            snap = read()
            self.assertEqual(snap["turns"][0]["steps"][-1]["phase"], "model")
            self.assertIn("elapsed", read(snap["rev"]))
        finally:
            release.set()
        self.assertTrue(finished.wait(10))
        self.wait_for_idle()
        self.assertFalse(errors)
        done = read(snap["rev"])
        self.assertEqual(done["turns"][0]["state"], "replied")
        self.assertIn("todo_manage", json.dumps(done))
        self.assertNotIn("private", json.dumps(done))
        self.assertTrue(read(done["rev"])["unchanged"])
