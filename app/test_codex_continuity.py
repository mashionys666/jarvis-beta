"""Cold Codex continuity stays bounded and inside its execution boundary."""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import backends, runners, turn_updates
from app.router import RouteDecision


class CodexContinuityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.runner = runners.CodexRunner()
        self.route = RouteDecision("codex", "fixture", "medium", "fixture", "test")
        self.payloads = []

        async def execute(cmd, payload, cwd, env, route):
            self.payloads.append(payload)
            return f"answer-{len(self.payloads)}"

        patches = [
            mock.patch.object(backends, "_find_codex_cmd", return_value=["codex"]),
            mock.patch.object(backends, "_resolve_active_ring0_guard", return_value=None),
            mock.patch.object(backends, "_runtime_identity_note", return_value=""),
            mock.patch.object(backends, "_format_attachment_prompt", return_value=""),
            mock.patch.object(backends, "build_cold_start_prompt", side_effect=lambda text, **kw: text + kw["recent_handoff"]),
            mock.patch.object(backends, "resolve_working_proxy_env", return_value={}),
            mock.patch.object(backends, "build_sanitized_agent_env", return_value={}),
            mock.patch.object(runners, "_reconcile_route_with_catalog", side_effect=lambda route: route),
            mock.patch.object(runners, "_codex_persona_args", return_value=[]),
            mock.patch.object(runners, "refresh_windows_path_env"),
            mock.patch.object(runners, "ensure_butler_runtime_isolated", return_value=Path("D:/fixture")),
            mock.patch.object(runners, "get_data_dir", return_value=Path("D:/fixture")),
            mock.patch.object(runners, "_prepend_python_dir_to_env"),
            mock.patch.object(runners, "_work_dirs", return_value=[]),
            mock.patch.object(self.runner, "_run_exec", side_effect=execute),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    async def ask(self, prompt, **kwargs):
        return await self.runner.ask(prompt, self.route, [], [], game_checked=True, **kwargs)

    async def test_history_and_boundary_seed(self):
        first = "start-" + "x" * 250 + "-end"
        await self.ask(first)
        await self.ask("second")
        self.assertIn(first, self.payloads[-1])
        self.assertIn("不要重做已完成的操作", self.payloads[-1])
        self.assertNotIn(first, backends.build_cold_start_prompt.call_args.args[0])
        self.assertIn(first, backends.build_cold_start_prompt.call_args.kwargs["recent_handoff"])
        seed = json.dumps({"original": "second", "draft": "answer-2"}, ensure_ascii=False)
        await self.ask("addition", recent_handoff=seed)
        self.assertNotIn(first, self.payloads[-1])
        self.assertEqual(self.payloads[-1].count("answer-2"), 1)
        await self.ask("later")
        self.assertNotIn(first, self.payloads[-1])

    async def test_history_budget(self):
        for number in range(3):
            await self.ask(str(number) + "x" * 10000)
        await self.ask("current")
        self.assertLess(len(self.payloads[-1]), 6000)
        self.assertIn("中间内容已截断", self.payloads[-1])

    async def test_scoped_file_pointer_survives_style_change_but_not_replacement(self):
        import tempfile
        from app.hud_attachments import sha256_regular_file
        from app.turn_control import ORIGIN, Origin
        from app.attachment_prompt import _format_attachment_prompt

        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        document = folder / "details.csv"
        document.write_text("id,price\nfoo,17", encoding="utf-8")
        rec = {"staged_path": document, "sha256": sha256_regular_file(document)}
        receipt = {"accepted": [rec], "status": "accepted"}
        channel = SimpleNamespace(last_attachment_outcome=receipt)
        updates = SimpleNamespace(inspecting=False, accepting=True, history=[], handle=None, channel=channel,
                                  prepared=SimpleNamespace(accepted_records=(rec,)))
        input_token = turn_updates.CURRENT.set(updates)
        origin_token = ORIGIN.set(Origin("wechat/me"))
        try:
            async def inspect(runner, state, base, configs, payload, *args):
                self.payloads.append(payload)
                return "ok"
            with mock.patch("app.codex_live.ask", side_effect=inspect), \
                 mock.patch("app.native_work.owner_turn", return_value=updates):
                opts = dict(attach_scope_dir=folder, staging_enforced=True)
                self.assertIn("foo,17", _format_attachment_prompt([document]))
                await self.ask("first", attachments=[document], **opts)
                updates.prepared.accepted_records = ()
                await self.ask("change quantity", adjacent_history=True, dialogue_family="openai", **opts)
                self.assertIn("details.csv", self.payloads[-1])
                self.assertNotIn("foo,17", self.payloads[-1])
                document.write_text("changed", encoding="utf-8")
                await self.ask("again", adjacent_history=True, **opts)
                self.assertNotIn("details.csv", self.payloads[-1])
                document.write_text("id,price\nfoo,17", encoding="utf-8")
                ORIGIN.set(Origin("wechat/another"))
                await self.ask("different user", adjacent_history=True, **opts)
                self.assertNotIn("details.csv", self.payloads[-1])
        finally:
            turn_updates.CURRENT.reset(input_token)
            ORIGIN.reset(origin_token)

    async def test_config_and_project_boundaries(self):
        await self.ask("private-first")
        with mock.patch.object(runners, "_codex_persona_args", return_value=["-c", "changed"]):
            await self.ask("next")
        self.assertNotIn("private-first", self.payloads[-1])
        with mock.patch.object(runners, "safe_project_workspace_dirs", return_value=["D:/other"]):
            await self.ask("project")
        self.assertNotIn("next", self.payloads[-1])

    async def test_updates_and_reset(self):
        updates = SimpleNamespace(inspecting=False, accepting=False, history=[])
        token = turn_updates.CURRENT.set(updates)
        try:
            async def execute(cmd, payload, cwd, env, route):
                self.payloads.append(payload)
                updates.history.append("late detail")
                return "done"
            with mock.patch.object(self.runner, "_run_exec", side_effect=execute):
                await self.ask("initial")
            await self.ask("follow up")
            self.assertIn("late detail", self.payloads[-1])
            with mock.patch.object(backends, "append_blackbox"):
                await self.runner.destroy("test")
            await self.ask("fresh")
            self.assertNotIn("initial", self.payloads[-1])
        finally:
            turn_updates.CURRENT.reset(token)

    async def test_failed_turn_not_recorded(self):
        await self.ask("completed")
        with mock.patch.object(self.runner, "_run_exec", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                await self.ask("failed request")
        await self.ask("next")
        self.assertIn("completed", self.payloads[-1])
        self.assertNotIn("failed request", self.payloads[-1])

    async def test_read_only_and_approval_boundaries(self):
        from app.desktop_actions import NoAnswer
        updates = SimpleNamespace(inspecting=False, accepting=False, history=[])
        token = turn_updates.CURRENT.set(updates)
        try:
            await self.ask("ordinary")
            updates.inspecting = True
            with self.assertRaises(NoAnswer):
                await self.ask("inspection")
            self.assertEqual(len(self.payloads), 1)
            updates.accepting = True
            async def inspect(runner, state, base, configs, payload, *args):
                self.payloads.append(payload)
                return "inspection result"
            with mock.patch("app.codex_live.ask", side_effect=inspect):
                await self.ask("inspection")
            self.assertNotIn("ordinary", self.payloads[-1])
            updates.inspecting = updates.accepting = False
            with mock.patch("app.native_work.owner_turn", return_value=updates):
                await self.ask("approved scope")
            self.assertNotIn("inspection", self.payloads[-1])
        finally:
            turn_updates.CURRENT.reset(token)

    async def test_different_owners_cannot_share_fallback(self):
        from app.turn_control import ORIGIN, Origin
        token = ORIGIN.set(Origin("wechat/alice"))
        try:
            await self.ask("private context")
            ORIGIN.set(Origin("wechat/bob"))
            await self.ask("independent request")
            self.assertNotIn("private context", self.payloads[-1])
        finally:
            ORIGIN.reset(token)

    async def test_reset_during_turn_does_not_restore_history(self):
        async def execute(cmd, payload, cwd, env, route):
            with mock.patch.object(backends, "append_blackbox"):
                await self.runner.destroy("test")
            return "late answer"

        with mock.patch.object(self.runner, "_run_exec", side_effect=execute):
            await self.ask("old request")
        await self.ask("fresh")
        self.assertNotIn("old request", self.payloads[-1])


if __name__ == "__main__":
    unittest.main()
