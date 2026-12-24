"""Desktop previews with synthetic providers. No external network or real credentials."""
import asyncio
from io import BytesIO
import json
import threading
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, mock
from urllib.error import HTTPError

from app import agy_warm_pool, http_providers, runners
from app import test_action_integration as fixtures
from app.cli_stream import PREVIEW, CliResult, ReplyPreview, preview_allowed
from app.test_v0811_wechat_progress_and_responses_api import sse_event


def chat_delta(**fields):
    chunk = {"choices": [{"index": 0, "delta": fields}]}
    return b"data: " + json.dumps(chunk).encode() + b"\n\n"


def step(name, part):
    return {"step_type": name, "text_delta": part}


class ProtocolTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.snapshots = []
        self.preview = ReplyPreview(self.snapshots.append)
        self.addCleanup(self.preview.close)

    async def test_cold_cli_never_displays_user_or_thinking_frames_or_late_tool_text(self):
        result = CliResult("agy")
        token = PREVIEW.set(self.preview)
        try:
            for name, text in [("user_input", "私密输入。"), ("thinking", "私密推理。"),
                               ("agent_response", "雨滴"), ("agent_response", "折射阳光。"),
                               ("tool_call", "私密指令。"), ("agent_response", "工具输出。")]:
                line = json.dumps({"event": "step_update", "step_update": step(name, text)}).encode()
                result.feed(line[:17])
                result.feed(line[17:] + b"\n")
            self.assertEqual(self.snapshots, ["雨滴折射阳光。", ""])
            result.feed(b'{"event":"result","status":"OK","response":"authoritative"}\n')
            self.assertEqual(result.finish(), "authoritative")
        finally:
            PREVIEW.reset(token)

    async def test_reused_agy_pipe_only_streams_public_message_for_this_turn(self):
        session = agy_warm_pool.AgyWarmSession(("m", (), "folder", "persona"), 1, mock.Mock())
        session._proc = SimpleNamespace(stdin=mock.Mock(drain=mock.AsyncMock()))
        frames = [("step_update", step("thinking", "不显示。")),
                  ("step_update", step("agent_response", "甲。")),
                  ("step_update", step("agent_response", "乙。")),
                  ("result", {"status": "SUCCESS", "response": "甲。乙。"})]
        session._read_frame = mock.AsyncMock(side_effect=frames * 2)
        token = PREVIEW.set(self.preview)
        try:
            self.assertEqual(await session._send("sample", 3), "甲。乙。")
            await asyncio.sleep(0.08)
            self.assertEqual(self.snapshots, ["甲。", "甲。乙。"])
        finally:
            PREVIEW.reset(token)
        await session._send("next", 3)
        self.assertEqual(len(self.snapshots), 2)

    async def test_split_controls_and_private_material_remain_hidden(self):
        for segments in (("[ESCA", "LATE:deep]。"), ("[SESSION", "_CTL:reset]。"), ("<th", "ink>秘密。"),
                         ("<tool", "_call>秘密。"), ("sk-", "synthetic123。"), ("本机路径 D:", "\\fixture。"),
                         ("已设置", "提醒。"), ("I have ", "added a note.\n"), ("API_", "KEY=fixture。"),
                         ("账号 a", "@example.invalid。"), ("python ", "-m app.sample\n")):
            observer = ReplyPreview(self.snapshots.append)
            for part in segments:
                observer.feed(part)
            observer.close()
            self.assertFalse(self.snapshots, segments)
        self.assertTrue(preview_allowed("为什么天空是蓝色的？"))
        for prompt in ("重启电脑", "为什么没收到提醒", "Explain token=synthetic", "发给他"):
            self.assertFalse(preview_allowed(prompt))

    async def test_responses_sse_ignores_reasoning_and_blocks_tool_turns_and_truncation(self):
        delta = sse_event("response.output_text.delta", delta="阳光会折射。")
        full = (sse_event("response.reasoning_text.delta", delta="hidden") + delta
                + sse_event("response.completed", response={"output": []}))
        parse = http_providers._parse_responses_sse_or_json
        data = await asyncio.to_thread(parse, full, on_delta=self.preview.http_delta)
        self.assertEqual(self.snapshots, ["阳光会折射。"])
        self.assertEqual(data["output_text"], self.snapshots[0])
        await asyncio.to_thread(parse, sse_event("response.output_item.added", item={"type": "function_call"}) + full,
                                on_delta=self.preview.http_delta)
        self.assertEqual(self.snapshots, ["阳光会折射。", ""])
        with self.assertRaises(RuntimeError):
            parse(delta, on_delta=self.preview.http_delta)

    async def test_nonstandard_gateway_key_and_later_round_never_reach_the_preview(self):
        key = "random-fixture"
        delta = self.preview.http_options({}, key)["on_delta"]
        for value in ("random-", "fixture。"):
            await asyncio.to_thread(delta, value)
        self.assertFalse(self.snapshots)
        observer = ReplyPreview(self.snapshots.append)
        self.assertEqual(observer.http_options({"tools": [{}]}, key), {})
        self.assertEqual(observer.http_options({}, key), {})

    async def test_final_responses_text_takes_precedence_over_a_revised_delta(self):
        body = (sse_event("response.output_text.delta", delta="前一句。")
                + sse_event("response.completed", response={"output_text": "最终答复。"}))
        result = await asyncio.to_thread(http_providers._parse_responses_sse_or_json,
                                         body, on_delta=self.preview.http_delta)
        self.preview.close(result["output_text"])
        self.assertEqual(self.snapshots, ["前一句。", ""])
        self.assertEqual(result["output_text"], "最终答复。")

    async def test_responses_terminal_tool_retracts_even_without_added_event(self):
        body = (sse_event("response.output_text.delta", delta="先查一下。")
                + sse_event("response.completed", response={"output": [
                    {"type": "function_call", "name": "work_manual", "arguments": "{}", "call_id": "1"}]}))
        result = await asyncio.to_thread(http_providers._parse_responses_sse_or_json,
                                         body, on_delta=self.preview.http_delta)
        self.assertEqual(self.snapshots, ["先查一下。", ""])
        self.assertEqual(result["output"][0]["name"], "work_manual")

    def test_done_after_a_length_limit_does_not_promote_the_partial_answer(self):
        stream = BytesIO(chat_delta(content="A prefix.") +
                         b'data: {"choices":[{"finish_reason":"length","delta":{}}]}\n\ndata: [DONE]\n')
        with self.assertRaisesRegex(RuntimeError, "Incomplete"):
            http_providers._parse_chat_stream(stream, self.snapshots.append)

    async def test_manual_stream_retracts_and_assembles_fragmented_call(self):
        request = {"tools": [{"type": "function", "function": {"name": "work_manual"}}]}
        observe = self.preview.http_options(request, "fixture-key")["on_delta"]
        data = (chat_delta(content="先查一下。")
                + chat_delta(tool_calls=[{"index": 0, "id": "call_1", "type": "function",
                                          "function": {"name": "work_", "arguments": '{"ids":['}}])
                + chat_delta(tool_calls=[{"index": 0, "function": {"name": "manual", "arguments": '"pc_control"]}'}}])
                + b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
                + b'data: [DONE]\n\n')
        result = await asyncio.to_thread(http_providers._parse_chat_stream, BytesIO(data), observe)
        self.assertEqual(self.snapshots, ["先查一下。", ""])
        call = result["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(call["function"], {"name": "work_manual", "arguments": '{"ids":["pc_control"]}'})
        self.assertEqual(self.preview.http_options({}, "fixture-key"), {})

    def test_partial_tool_call_never_becomes_a_response(self):
        fragment = chat_delta(tool_calls=[{"index": 0, "id": "call_1", "function":
                                           {"name": "work_manual", "arguments": "{"}}])
        for suffix in (b'data: [DONE]\n\n', b''):
            with self.subTest(suffix=suffix), self.assertRaises(RuntimeError):
                http_providers._parse_chat_stream(BytesIO(fragment + suffix), self.snapshots.append)

    async def test_no_preview_after_cancellation_even_if_worker_survives(self):
        self.preview.feed("先显示。")
        self.preview.close()
        await asyncio.to_thread(self.preview.http_delta, "过期内容。")
        self.assertEqual(self.snapshots, ["先显示。", ""])


class DesktopTests(TestCase):
    def setUp(self):
        self.native_http = runners.DomesticOpenAIRunner._call_sync
        self.ctx = fixtures.DesktopIntegration()
        self.addCleanup(self.ctx.doCleanups)
        self.ctx.setUp()
        # This fixture simulates an activated HTTP provider, even on clean installations.
        self.enterContext(mock.patch("app.backends.is_skill_lit", return_value=True))
        self.ctx.send.side_effect = lambda *a, **kw: self.native_http(None, *a, **kw)
        self.request = self.enterContext(mock.patch.object(runners.urllib.request, "urlopen"))
        self.previewed = threading.Event()
        self.events = []

    def submit(self, text="为什么天空呈现蓝色？", *, expected="done"):
        finished = threading.Event()

        def preview(text):
            self.events.append(("preview", text))
            self.previewed.set()

        with mock.patch.object(self.ctx.orch, "_on_busy_change", lambda busy: None if busy else finished.set()):
            self.ctx.orch.submit(text, lambda t: self.events.append(("done", t)),
                                 lambda e: self.events.append(("error", e)), on_partial=preview)
            self.assertTrue(finished.wait(10))
        self.assertEqual(self.events[-1][0], expected, self.events)

    def test_real_chat_parser_streams_before_done_and_only_final_is_kept(self):
        reached = self.previewed

        class PausedStream(BytesIO):
            def readline(self):
                line = super().readline()
                if line == b"data: [DONE]\n" and not reached.wait(2):
                    raise TimeoutError("desktop did not see an early response")
                return line

        self.request.return_value = PausedStream(chat_delta(reasoning_content="不显示。")
            + chat_delta(content="短波散射更强。") + chat_delta(content="后续解释") + b"data: [DONE]\n")
        self.submit()
        self.assertTrue(json.loads(self.request.call_args.args[0].data)["stream"])
        self.assertEqual(self.events[0], ("preview", "短波散射更强。"))
        self.assertIn("短波散射更强。后续解释", self.events[-1][1])
        self.assertEqual(self.ctx.orch._get_channel("desktop").recent_dialogue[-1][1], "短波散射更强。后续解释")
        self.request.assert_called_once()

    def test_manual_tool_event_retracts_preview_and_followup_is_not_streamed(self):
        reached = self.previewed

        class PausedStream(BytesIO):
            def readline(self):
                line = super().readline()
                if b'"tool_calls"' in line and not reached.wait(2):
                    raise TimeoutError("desktop did not see an early response")
                return line

        first = PausedStream(chat_delta(content="先查看。")
            + chat_delta(tool_calls=[{"index": 0, "id": "call_1", "type": "function",
                                      "function": {"name": "work_manual", "arguments": '{"ids":["pc_control"]}'}}])
            + b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
            + b'data: [DONE]\n\n')
        final = BytesIO(b'{"choices":[{"message":{"role":"assistant","content":"final answer"}}]}')
        self.request.side_effect = [first, final]
        self.submit()
        self.assertEqual(self.events[:2], [("preview", "先查看。"), ("preview", "")])
        self.assertEqual(self.events[-1], ("done", "final answer"))
        requests = [json.loads(call.args[0].data) for call in self.request.call_args_list]
        self.assertTrue(requests[0]["stream"])
        self.assertNotIn("stream", requests[1])
        self.assertIn("pc_control", [item["function"]["name"] for item in requests[1]["tools"]])

    def test_broken_stream_retracts_preview_and_never_enters_history(self):
        self.request.return_value = BytesIO(chat_delta(content="不完整答复。"))
        self.submit(expected="error")
        self.assertIn("Incomplete", self.events[-1][1])
        self.assertEqual(self.events[:2], [("preview", "不完整答复。"), ("preview", "")])
        self.assertNotIn("不完整答复", self.events[-1][1])
        self.assertFalse(self.ctx.orch._get_channel("desktop").recent_dialogue)

    def test_explicit_rejection_can_return_plain_json_but_auth_failure_never_replays(self):
        def fail(code):
            return HTTPError("https://example.invalid", code, "rejection", {}, BytesIO(b"unsupported stream"))
        self.request.side_effect = [fail(400), BytesIO(b'{"choices":[{"message":{"content":"visible"}}]}')]
        self.submit()
        self.assertIn("visible", self.events[-1][1])
        self.assertEqual(len(self.events), 1)
        self.assertNotIn("stream", json.loads(self.request.call_args.args[0].data))
        self.request.reset_mock()
        self.request.side_effect = fail(401)
        self.submit(expected="error")
        self.assertIn("401", self.events[-1][1])
        self.request.assert_called_once()

    def test_operation_keeps_original_nonstreaming_transport(self):
        self.request.return_value = BytesIO(b'{"choices":[{"message":{"content":"plain"}}]}')
        self.submit("添加待办 Fixture")
        self.assertNotIn("stream", json.loads(self.request.call_args.args[0].data))
        self.assertEqual(len(self.events), 1)

    def test_fallback_route_cannot_append_to_previous_snapshot(self):
        async def ask(*args, **kwargs):
            preview = PREVIEW.get()
            if not self.events:
                preview.feed("暂时答案。")
                raise RuntimeError("synthetic route failure")
            preview.feed("其他模型。")
            return "其他模型。"

        self.ctx.orch._build_execution_chain = lambda primary, **kw: (primary, primary)
        with mock.patch.object(runners.DomesticOpenAIRunner, "ask", new=ask):
            self.submit()
        self.assertEqual(self.events[:-1], [("preview", "暂时答案。"), ("preview", ""), ("preview", "其他模型。")])
