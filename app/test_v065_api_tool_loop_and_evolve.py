from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import api_tool_loop
from app.config import build_cold_start_prompt
from app.runners import DomesticOpenAIRunner
from app.self_evolve_bridge import EvolutionBridge, EvolutionCodingBackendMissingError, _read_intent
from app.tool_budget import budget_tool_output, micro_compact_messages, strip_leaked_tool_markup
from app.tools import execute_structured_tool, get_api_tool_schemas, render_tool_schema
from core import toolchain


def _reply(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def _call(name, args, ident="a"):
    return {"choices": [{"message": {
        "role": "assistant", "content": None, "reasoning_content": "private reasoning",
        "tool_calls": [{"id": ident, "type": "function", "function": {
            "name": name, "arguments": json.dumps(args, ensure_ascii=False),
        }}],
    }}]}


class ApiToolLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.env = mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": directory.name, "JARVIS_TEST_MODE": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        api_tool_loop._tools_unavailable_until.clear()
        self.addCleanup(api_tool_loop._tools_unavailable_until.clear)

    async def test_deepseek_runner_sends_and_executes_two_calls(self):
        runner = DomesticOpenAIRunner()
        route = SimpleNamespace(model="deepseek-chat", tag="DeepSeek")
        todo = {"action": "add", "content": "交报告"}
        record = {"action": "record", "drawer": "notes", "text": "已复核"}
        send = mock.Mock(side_effect=[
            _call("todo_manage", todo),
            _call("memory_drawer", record, "b"),
            _reply("待办和备忘已经记好。<tool_call>py -3 scripts/heartbeat.py</tool_call>"),
        ])
        progress = mock.Mock()
        with (
            mock.patch("app.runners.get_setting", side_effect=["test-key", "https://example.test/v1"]),
            mock.patch("app.backends._runtime_identity_note", return_value=""),
            mock.patch.object(runner, "_call_sync", send),
            mock.patch("app.api_tool_loop.execute_structured_tool", return_value={"ok": True, "output": "完成"}) as run,
        ):
            answer = await runner.ask("记待办和备忘", route, [], [], on_progress=progress)
        self.assertEqual(answer, "待办和备忘已经记好。")
        self.assertEqual([call.args for call in run.call_args_list], [("todo_manage", todo), ("memory_drawer", record)])
        self.assertEqual(send.call_args_list[1].args[3][-1]["tool_call_id"], "a")
        self.assertEqual(send.call_args_list[1].args[3][-2]["reasoning_content"], "private reasoning")
        self.assertNotIn("py -3", send.call_args_list[0].args[3][0]["content"])
        self.assertTrue(send.call_args_list[0].kwargs["tools"])
        progress.assert_called_once()
        self.assertIn("待办", progress.call_args.args[0])

    async def test_one_observation_per_executed_call_and_no_raw_output(self):
        from app.turn_feedback import TURN_EVENT, Phase, ToolReturn
        events = []
        token = TURN_EVENT.set(events.append)
        args = {"action": "list"}
        payload = {"messages": [{"role": "user", "content": "列出待办"}]}
        send = mock.Mock(side_effect=[_call("todo_manage", args), _reply("没有拿到结果。")])
        try:
            with mock.patch("app.api_tool_loop.execute_structured_tool",
                            return_value={"ok": False, "message": "private"}) as execute:
                await api_tool_loop.run_api_tool_loop(send, payload, endpoint="stop", data_dir=self.data_dir)
            execute.assert_called_once()
            self.assertEqual(events, [Phase.TOOL, ToolReturn.FAILED])
        finally:
            TURN_EVENT.reset(token)

    async def test_stop_checks_claim_before_reporting_success(self):
        payload = {"messages": [{"role": "user", "content": "加一条待办"}]}
        send = mock.Mock(side_effect=[
            _reply("已添加待办"), _call("todo_manage", {"action": "add", "content": "交报告"}),
            _reply("已添加待办，交报告。"),
        ])
        with mock.patch("app.api_tool_loop.execute_structured_tool", return_value={"ok": True}) as run:
            answer = await api_tool_loop.run_api_tool_loop(send, payload, endpoint="stop", data_dir=self.data_dir)
        run.assert_called_once()
        self.assertIn("系统核对", send.call_args_list[1].args[0]["messages"][-1]["content"])
        self.assertEqual(answer, "已添加待办，交报告。")

        send = mock.Mock(side_effect=[_reply("已添加待办"), _reply("已添加待办")])
        answer = await api_tool_loop.run_api_tool_loop(send, payload, endpoint="stop", data_dir=self.data_dir)
        self.assertIn("还没有完成", answer)
        self.assertEqual(send.call_count, 2)

    async def test_unsupported_endpoint_retries_once_and_is_cached(self):
        payload = {"messages": [{"role": "user", "content": "你好"}]}
        error = urllib.error.HTTPError("https://example.test", 400, "Bad Request", None,
                                       io.BytesIO(b'{"error":"tools are unsupported"}'))
        send = mock.Mock(side_effect=[error, _reply("你好。"), _reply("仍然在线。")])
        for expected in ("你好。", "仍然在线。"):
            actual = await api_tool_loop.run_api_tool_loop(send, payload, endpoint="relay", data_dir=self.data_dir)
            self.assertEqual(actual, expected)
        self.assertEqual(["tools" in call.args[0] for call in send.call_args_list], [True, False, False])

    async def test_anthropic_pairs_tool_results_and_avoids_duplicate_writes(self):
        payload = {"messages": [{"role": "user", "content": "提醒我"}]}
        first = {"content": [
            {"type": "tool_use", "id": "t1", "name": "timer_remind",
             "input": {"action": "add", "content": "开会", "at": "2030-01-01 09:00"}},
        ]}
        send = mock.Mock(side_effect=[first, first])
        with mock.patch("app.api_tool_loop.execute_structured_tool", return_value={"ok": True}) as run:
            reply = await api_tool_loop.run_api_tool_loop(
                send, payload, endpoint="anthropic", protocol="anthropic", data_dir=self.data_dir,
            )
        run.assert_called_once()
        result = send.call_args.args[0]["messages"][-1]
        self.assertEqual(result["role"], "user")
        self.assertEqual(result["content"][0]["tool_use_id"], "t1")
        self.assertFalse(result["content"][0]["is_error"])
        self.assertIn("已执行", reply)

    async def test_theme_wish_and_missing_local_account(self):
        for wish in ("给我把主题改成粉色系的，桌面端、总览仓等等", "把桌面端和总览舱改成粉色主题",
                     "把聊天窗的皮肤换成浅色", "切换成暖色主题"):
            self.assertEqual(_read_intent(wish)[0], "wish")
        edit = mock.AsyncMock(side_effect=EvolutionCodingBackendMissingError("internal detail"))
        bridge = EvolutionBridge(edit)
        draft = SimpleNamespace(session_id="local-draft", worktree_path=str(self.data_dir))
        session = SimpleNamespace(name="desktop", pending_evolution=None)
        with (
            mock.patch("core.self_evolve.create_evolution_session", return_value=draft),
            mock.patch("core.self_evolve.discard_evolution_session") as discard,
        ):
            reply = await bridge.handle(session, wish)
        discard.assert_called_once()
        self.assertIn("设置 → 账号与 API 渠道", reply)
        self.assertIn("ChatGPT Codex", reply)
        self.assertIn("Google Antigravity", reply)
        self.assertNotIn("internal detail", reply)


class ToolBudgetTests(unittest.TestCase):
    def test_markup_and_api_schema(self):
        self.assertEqual(strip_leaked_tool_markup(
            "你好。<tool_call>py -3 scripts/heartbeat.py</tool_call>"
            "<function_calls>private</function_calls>\npy -3 \"scripts/remind_ctl.py\" list"
        ), "你好。")
        self.assertNotIn("py -3", render_tool_schema(api_mode=True))
        from core.paths import find_python_cli
        self.assertIn(find_python_cli(), render_tool_schema())
        system, _ = build_cold_start_prompt("你好", include_agents=False, split_layout=True, api_mode=True)
        self.assertNotIn("py -3", system)
        names = [item["function"]["name"] for item in get_api_tool_schemas(format="openai")]
        self.assertEqual(names, sorted(names))
        self.assertFalse({"bash", "write_file", "self_evolve"} & set(names))

    def test_dispatch_treats_todo_text_as_data_and_blocks_tainted_writes(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch("app.tools.subprocess.run") as launch:
            launch.return_value = subprocess.CompletedProcess([], 0, "已添加", "")
            args = {"action": "add", "content": '汇报"; whoami'}
            self.assertFalse(execute_structured_tool("todo_manage", args, tainted=True, data_dir=Path(tmp))["ok"])
            launch.assert_not_called()
            self.assertTrue(execute_structured_tool("todo_manage", args, data_dir=Path(tmp))["ok"])
            argv = launch.call_args.args[0]
            self.assertIn('--add-todo=汇报"; whoami', argv)
            self.assertIn("--local-todos", argv)
            self.assertFalse(launch.call_args.kwargs["shell"])
            self.assertEqual(launch.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(launch.call_args.kwargs["timeout"], 30)

    def test_budget_spills_and_compaction_preserves_tool_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = "长" * 6001
            preview = budget_tool_output("todo_manage", raw, data_dir=root)
            result, = (root / "tool_results").glob("*.txt")
            self.assertEqual(result.read_text(encoding="utf-8"), raw)
            self.assertIn(result.name, preview)
            self.assertLessEqual(len(preview), 6000)
        messages = [{"role": "tool", "content": str(i), "name": "todo_manage"} for i in range(5)]
        compact = micro_compact_messages(messages)
        self.assertIn("已归档早期工具输出", compact[1]["content"])
        self.assertEqual(compact[2:], messages[2:])
        self.assertEqual(messages[1]["content"], "1")


class MinGitTests(unittest.TestCase):
    def test_verified_archive_and_managed_resolution(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("cmd/git.exe", b"git-fixture")
        content = archive.getvalue()
        digest = hashlib.sha256(content).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                mock.patch.object(toolchain, "find_git_exe", return_value=None),
                mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "0", "PROCESSOR_ARCHITECTURE": "AMD64"}),
                mock.patch.object(toolchain, "_MINGIT_SHA256", digest),
                mock.patch.object(toolchain.urllib.request, "urlopen", side_effect=[
                    io.BytesIO(b"wrong mirror content"), io.BytesIO(content),
                ]) as download,
            ):
                if os.name != "nt":
                    self.skipTest("MinGit provisioning requires Windows")
                git = toolchain.ensure_portable_git(root)
            self.assertEqual(download.call_count, 2)
            self.assertEqual(Path(git).read_bytes(), b"git-fixture")
            with mock.patch.object(toolchain.shutil, "which", return_value=None), mock.patch.dict(
                os.environ, {key: "" for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")},
            ):
                self.assertEqual(toolchain.find_git_exe(root), git)
            manifest = json.loads((root / "toolchain" / "manifest.json").read_text(encoding="utf-8"))
            self.assertIn("mingit", manifest["tools"])

    def test_traversal_in_archive_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "bad.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("../escape.exe", b"invalid")
            with self.assertRaises(ValueError):
                toolchain._extract_mingit_archive(archive, root / "staged")
            self.assertFalse((root / "escape.exe").exists())
