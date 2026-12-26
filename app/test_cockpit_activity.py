"""Synthetic desktop state and local HTTP only. Do not use the installed HUD."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
from types import SimpleNamespace
from unittest import TestCase, mock, skipUnless

from app import desktop_actions, task_path, tools
from core import proc, task_journal, todo_receipts
from core.file_store import write_json
from scripts import cockpit_activity as activity


class CockpitActivityTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.base), "JARVIS_TEST_MODE": "1", "JARVIS_AUTO_BOOTSTRAP": "0",
        }))
        self.enterContext(mock.patch.object(tools, "_PENDING_APPROVALS", {}))
        self.stream = SimpleNamespace(phase="waiting", cancellable=True, question="private prompt",
                                      updates=SimpleNamespace(accepting=True))
        self.hud = SimpleNamespace(_theme_name="standard", orchestrator=SimpleNamespace(),
                                   _reply_stream=self.stream, _status_text="private.txt")
        self.handlers = {}
        task_path.bind_hud(self.hud, SimpleNamespace(register=self.handlers.__setitem__))
        self.call = self.enterContext(mock.patch.object(activity, "IpcBusClient")).return_value.call
        self.call.side_effect = lambda method, params, timeout: self.handlers[method](params)

    def read(self):
        result = activity.public_activity(self.base)
        self.assertNotIn("private", json.dumps(result))
        return result

    def test_ordinary_hud_is_instance_scoped_and_never_activates_developer_history(self):
        self.assertIsNone(self.hud.orchestrator._task_paths.begin("desktop"))
        self.assertIsNone(self.handlers["hud.task_paths"]({"instance": task_path.instance_key(self.base), "since": ""}))
        self.assertIsNone(activity.public_activity(self.base / "other")["live"])
        self.assertEqual(self.read()["live"], {"state": "waiting", "approvals": 0, "can_stop": True, "can_add": True})
        self.stream.phase = "closing"
        self.assertEqual(self.read()["live"], {"state": "stopping", "approvals": 0, "can_stop": False, "can_add": False})
        self.stream.phase = "done"
        self.assertEqual(self.read()["live"]["state"], "idle")
        self.hud._quitting = True
        self.assertIsNone(self.read()["live"])
        self.assertEqual(list(self.base.iterdir()), [])

    def test_authenticated_local_transport_with_isolated_hud(self):
        from core.ipc_bus import IpcBusClient, IpcBusServer
        options = {"transport": "loopback", "token_path": self.base / "test-token.bin"}
        bus = IpcBusServer(**options)
        task_path.bind_hud(self.hud, bus)
        with bus:
            client = IpcBusClient(**options, loopback_port=bus.loopback_port)
            self.call.side_effect = client.call
            self.assertEqual(self.read()["live"]["state"], "waiting")
            self.assertIsNone(activity.public_activity(self.base / "other")["live"])
            self.hud._reply_stream = None
            self.assertEqual(self.read()["live"]["state"], "idle")

    def test_real_desktop_turn_waits_then_verifies_one_local_write(self):
        from app.hud_stream import ReplyStream
        from app.test_action_integration import DesktopIntegration
        from app.test_desktop_actions import calls
        from app.turn_feedback import submit_tracked

        ctx = DesktopIntegration()
        self.addCleanup(ctx.doCleanups)
        with mock.patch.object(tempfile, "tempdir", str(self.base)):
            ctx.setUp()
        self.base = ctx.base
        self.hud.orchestrator = ctx.orch
        stream = self.hud._reply_stream = ReplyStream()
        task_path.bind_hud(self.hud, SimpleNamespace(register=self.handlers.__setitem__))
        waiting, release, done = (threading.Event() for _ in range(3))
        replies = iter([calls("openai", "private-mint"), "OK"])

        def fake_provider(*args, **kwargs):
            waiting.set()
            if not release.wait(10):
                raise TimeoutError
            return next(replies)

        ctx.send.side_effect = fake_provider
        errors = []

        def receive(_reply):
            self.hud._reply_stream = None
            done.set()

        try:
            stream.handle = submit_tracked(
                ctx.orch, stream.feedback, "添加待办 private-mint", updates=stream.updates,
                on_done=receive, on_error=errors.append, on_stopped=done.set,
            )
            self.assertTrue(waiting.wait(8))
            first = self.read()
            self.assertEqual(first["live"]["state"], "waiting")
            self.assertTrue(first["live"]["can_stop"])
            self.assertFalse(first["receipts"])
        finally:
            release.set()
        self.assertTrue(done.wait(10), errors)
        result = self.read()
        self.assertEqual(result["live"]["state"], "idle")
        self.assertEqual(result["receipts"], {"verified": 1})
        self.assertEqual(ctx.send.call_count, 2)
        self.assertFalse(ctx.orch._task_paths.snapshot()["turns"])

    def test_only_live_desktop_approvals_count_no_consumption(self):
        for i, (origin, base, expires) in enumerate([
            ("desktop", self.base, 101), ("desktop", self.base, 100),
            ("wechat/private", self.base, 101), ("desktop", self.base / "other", 101),
        ]):
            tools._PENDING_APPROVALS[f"private-{i}"] = tools._Pending(
                expires, b"private", origin, base, "private", {"secret": "private"})
        with mock.patch.object(tools, "time", SimpleNamespace(monotonic=lambda: 100)):
            self.assertEqual(self.read()["live"]["approvals"], 1)
        with mock.patch.object(tools, "time", SimpleNamespace(monotonic=lambda: 101)):
            self.assertEqual(self.read()["live"]["approvals"], 0)
        self.assertEqual(len(tools._PENDING_APPROVALS), 4)

    def test_desktop_checkpoints_only_including_legacy_and_no_replay(self):
        write_json(self.base / "task_journal/latest.json", {"prompt": "private legacy"})
        for index, options in enumerate([{}, {"action_turn": "private action"},
                                         {"channel": "mobile", "owner": "private"}, {"owner": "private"}]):
            task_journal.save_task_checkpoint(
                "private request", task_id=f"private_{index}", data_dir=self.base, last_step="private step",
                attachments=[self.base / "private.txt"], project_dirs=["private project"], **options)
        def files():
            return {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()}

        before = files()
        with mock.patch.object(desktop_actions, "recall", side_effect=AssertionError):
            result = self.read()
        self.assertEqual((result["paused"], result["review"]), (2, 1))
        self.assertEqual(before, files())

    def test_last_receipts_rechecked_against_current_todo_without_rewriting_history(self):
        token = "9" * 32
        todos = self.base / "dashboard/todos.md"
        todos.parent.mkdir()
        todos.write_text("1. [ ] " + todo_receipts.marked("private todo", token), encoding="utf-8")
        path = desktop_actions._path(self.base)

        def receipt(status):
            return dict(status=status, name="todo_manage", action="add", token=token,
                        batch="private", signature="private", expected=todo_receipts.checksum("private todo"))

        write_json(path, {"version": 1, "turns": {
            "old": [receipt("reported")],
            "private": [receipt(k) for k in ("verified", "reported", "blocked", "pending", "approval")],
        }})
        before = path.read_bytes()
        self.assertEqual(self.read()["receipts"], {
            "verified": 1, "reported": 1, "blocked": 1, "unknown": 1, "requested": 1,
        })
        todos.write_text("1. [ ] " + todo_receipts.marked("changed", token), encoding="utf-8")
        changed = self.read()["receipts"]
        self.assertNotIn("verified", changed)
        self.assertEqual(changed["unknown"], 2)
        self.assertEqual(path.read_bytes(), before)

    def test_unanswered_submission_is_not_a_completed_task(self):
        turn = desktop_actions.DesktopTurn(self.base, supervised=True)
        turn.arm_cli()
        self.assertFalse(self.read()["receipts"])
        self.hud._reply_stream = None
        self.assertEqual(self.read()["receipts"], {"unknown": 1})
        turn.returned()
        self.assertFalse(self.read()["receipts"])

    def test_corrupt_journal_and_untrusted_or_missing_hud_do_not_leak(self):
        write_json(desktop_actions._path(self.base), {"turns": "private"})
        valid = self.read()["live"]
        self.call.side_effect = None
        for extra in ({"private": True}, {"state": "private"}, {"approvals": True}, {"can_stop": "private"}):
            self.call.return_value = {**valid, **extra}
            snapshot = self.read()
            self.assertIsNone(snapshot["live"])
            self.assertTrue(snapshot["unavailable"])
        self.call.side_effect = OSError("private")
        self.assertIsNone(self.read()["live"])

    def test_stalled_hud_cannot_block_the_overview_or_accumulate_requests(self):
        event = threading.Event()
        self.call.side_effect = lambda *args, **kwargs: event.wait(3)
        try:
            self.assertIsNone(self.read()["live"])
            self.assertIsNone(self.read()["live"])
            self.assertEqual(self.call.call_count, 1)
        finally:
            event.set()
            self.assertTrue(activity._reading.acquire(timeout=1))
            activity._reading.release()

    def test_local_overview_uses_existing_request_guard_and_skips_quota(self):
        from scripts import cockpit_server
        self.enterContext(mock.patch.object(cockpit_server, "build_public_overview_payload", side_effect=lambda **kw: {}))
        self.enterContext(mock.patch.object(cockpit_server, "maybe_trigger_background_radar_check"))
        server = cockpit_server.CockpitHttpServer(
            ("127.0.0.1", 0), data_dir=self.base, env_path=self.base / ".env",
            auth_manager=cockpit_server.CockpitAuthManager(self.base / "auth.json"), enable_auto_shutdown=False,
        )
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)

        def request(query, csrf=True):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                connection.request("GET", "/api/overview" + query, headers={"X-Cockpit-Req": "1"} if csrf else {})
                response = connection.getresponse()
                self.assertEqual(response.status, 200 if csrf else 403)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                return json.loads(response.read()).get("overview", {})
            finally:
                connection.close()

        request("?activity=1", csrf=False)
        self.assertNotIn("activity", request("?quota=1"))
        self.call.assert_not_called()
        for query in ("", "?activity=1"):
            data = request(query)
            self.assertEqual(data["activity"]["live"]["state"], "waiting")
            self.assertNotIn("private", json.dumps(data))

    @skipUnless(shutil.which("node"), "Node.js required for the Cockpit VM")
    def test_existing_refresh_updates_both_languages_and_clears_stale_state(self):
        from app.test_v088_cockpit_ux_and_tendril import NODE, ROOT, VM_SETUP
        fixture = {"ui": {}, "snapshot": self.read()}
        source = r"""
const list = element(), stamp = element();
elements.agendaActivity = {...element(), querySelector: key => key === 'ul' ? list : stamp};
elements.nodeAgendaMetric = element();
assert.match(evaluate("agendaDrawerContent()"), /在办事项.*wakeDesktopHud/);
evaluate("setAgendaActivity(fixture.snapshot)");
assert.match(list.innerHTML, /等待回复/);
assert.match(list.innerHTML, /补充要求或停止等待/);
assert.match(elements.nodeAgendaMetric.textContent, /等待回复/);
assert.ok(!/private/.test(list.innerHTML));
evaluate("setAgendaActivity({as_of: 1,live: null})");
assert.match(list.innerHTML, /等待回复/);
evaluate("CUR_LANG = 'en'; renderAgendaActivity()");
assert.match(list.innerHTML, /Waiting for a reply/);
assert.match(evaluate("agendaDrawerContent()"), /Desktop activity/);
evaluate("setAgendaActivity({live:{state:'idle',approvals:2}, review:1})");
assert.match(list.innerHTML, /Your decision/);
assert.match(list.innerHTML, /Check the original chat/);
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  evaluate("apiCall = async () => ({ok:true, data:{overview:{activity:{live:{state:'idle'}, paused:2, " +
    "receipts:{verified:1,reported:1,unknown:1}}}}}); refreshLiveActivity()");
  await flush();
  assert.match(list.innerHTML, /resume/);
  assert.match(list.innerHTML, /write verified/);
  assert.match(list.innerHTML, /unverified/);
  assert.match(list.innerHTML, /Outcome unconfirmed/);
  assert.doesNotMatch(list.innerHTML, /delivered|Waiting for a reply/);
  evaluate("apiCall = async () => { throw new Error('private'); }; refreshLiveActivity()");
  await flush();
  assert.match(list.innerHTML, /unavailable/);
  assert.doesNotMatch(list.innerHTML, /private|resume|verified/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = proc.run([NODE, "-e", VM_SETUP + source], cwd=ROOT, input=json.dumps(fixture),
                          encoding="utf-8", capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
