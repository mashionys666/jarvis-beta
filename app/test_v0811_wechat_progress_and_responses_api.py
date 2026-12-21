"""Regression tests for WeChat progress notices and the Responses relay protocol."""

from __future__ import annotations

import asyncio
import io
import json
import os
import queue
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.error
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import api_tool_loop, brain_config, http_providers, mobile_gateway, peer_owner_tasks
from scripts.notify_wechat import read_desktop_wechat_reply


ROOT = Path(__file__).resolve().parents[1]
SLOW_NOTICE = "Sir，这次等得有点久，您不用重发。有结果我就告诉您。"
FINAL_REPLY = "完整答复。"
RELAY_URL = "https://zhende.ai"
MODEL = "gpt-6.2-sol"


def start_server(test: unittest.TestCase, handler: type[BaseHTTPRequestHandler]) -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    test.addCleanup(server.server_close)
    test.addCleanup(thread.join, 2)
    test.addCleanup(server.shutdown)
    return server.server_address[1]


class DeferredOrchestrator:
    def __init__(self) -> None:
        self.callback = queue.Queue()
        self.finished_at = None
        self.phase = None
        self.finishing = False

    def submit(self, prompt, on_done, on_error, **kwargs) -> None:
        if self.phase:
            from app.turn_feedback import CURRENT
            CURRENT.get().observe(self.phase)
            if self.finishing:
                CURRENT.get().finishing()
        self.callback.put(on_done)

    def finish(self) -> None:
        done = self.callback.get(timeout=3)
        self.finished_at = time.monotonic()
        done(FINAL_REPLY)

    def finish_after(self, test: unittest.TestCase, delay: float) -> None:
        timer = threading.Timer(delay, self.finish)
        timer.daemon = True
        timer.start()
        test.addCleanup(timer.join, 4)


class WeChatProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.object(mobile_gateway, "ensure_mobile_token", return_value="test-token"))
        self.enterContext(mock.patch.object(mobile_gateway, "append_blackbox"))
        self.enterContext(mock.patch.object(mobile_gateway, "get_agent_display_name", return_value="Jarvis"))
        self.owner_title = self.enterContext(mock.patch.object(mobile_gateway, "get_owner_title", return_value="Sir"))
        self.lang = self.enterContext(mock.patch.object(mobile_gateway, "get_lang", return_value="zh-CN"))
        self.pushes = queue.Queue()
        self.send_wechat = self.enterContext(mock.patch.object(
            mobile_gateway, "send_wechat", side_effect=self._record_push,
        ))
        self.orchestrator = DeferredOrchestrator()

    def _record_push(self, title: str, text: str) -> tuple[bool, str]:
        self.pushes.put((title, text, time.monotonic()))
        return True, "ok"

    def _mobile_request(self, slow_sec: float | str, *, source: str = "wechat", wait_limit: float = 2) -> dict:
        with (
            mock.patch.dict(os.environ, {"JARVIS_WECHAT_SLOW_NOTICE_SEC": str(slow_sec)}),
            mock.patch.object(mobile_gateway, "WECHAT_SYNC_WAIT_SEC", wait_limit),
            mock.patch.object(mobile_gateway, "MOBILE_SYNC_WAIT_SEC", wait_limit),
        ):
            gateway = mobile_gateway.MobileGatewayServer(self.orchestrator, port=0)
            port = start_server(self, gateway._make_handler())
            conn = HTTPConnection("127.0.0.1", port, timeout=4)
            try:
                self.started_at = time.monotonic()
                conn.request(
                    "POST", "/ask", json.dumps({"source": source, "text": "Review this question"}),
                    {"Authorization": "Bearer test-token", "Content-Type": "application/json"},
                )
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    return json.loads(response.read().decode("utf-8"))
            finally:
                conn.close()

    def test_turn_started_alone_stays_quiet_on_both_paths(self) -> None:
        from core.turn_feedback import Phase
        self.orchestrator.phase = Phase.PROCESSING
        with mock.patch.multiple(mobile_gateway, WECHAT_ACTIVITY_NOTICE_SEC=0.06, WECHAT_SLOW_NOTICE_SEC=0.6):
            self.orchestrator.finish_after(self, 0.20)
            self.assertEqual(self._mobile_request(""), {"ok": True, "reply": FINAL_REPLY})
            self.send_wechat.assert_not_called()
            client, posts, _, _ = self._start_paired_turn("", 0.20)
            self.assertEqual(posts.get(timeout=2)[0], "/api/tenant/reply")
            client.post.assert_called_once()

    def test_quiet_turn_uses_the_later_deadline_once(self) -> None:
        with mock.patch.multiple(mobile_gateway, WECHAT_ACTIVITY_NOTICE_SEC=0.04, WECHAT_SLOW_NOTICE_SEC=0.16):
            self.orchestrator.finish_after(self, 0.45)
            self.assertEqual(self._mobile_request(""), {"ok": True, "reply": FINAL_REPLY})
            self.assertGreaterEqual(self.pushes.get(timeout=2)[2] - self.started_at, 0.15)
            self.send_wechat.assert_called_once()

    def test_active_search_can_report_at_first_check_without_a_second_notice(self) -> None:
        from core.turn_feedback import Phase
        self.orchestrator.phase = Phase.SEARCH
        with mock.patch.multiple(mobile_gateway, WECHAT_ACTIVITY_NOTICE_SEC=0.05, WECHAT_SLOW_NOTICE_SEC=0.5):
            self.orchestrator.finish_after(self, 0.25)
            self.assertEqual(self._mobile_request(""), {"ok": True, "reply": FINAL_REPLY})
            self.assertEqual(self.pushes.get(timeout=2)[:2], ("Jarvis", "Sir，" + Phase.SEARCH.text()))
            self.send_wechat.assert_called_once()
            client, posts, _, _ = self._start_paired_turn("", 0.7)
            self.assertEqual(posts.get(timeout=2)[0], "/api/tenant/push")
            self.assertEqual(posts.get(timeout=2)[0], "/api/tenant/reply")
            self.assertEqual(client.post.call_count, 2)

    def test_fast_owner_turn_returns_only_the_final_reply(self) -> None:
        self.orchestrator.finish_after(self, 0.05)
        self.assertEqual(self._mobile_request(0.2), {"ok": True, "reply": FINAL_REPLY})
        self.send_wechat.assert_not_called()

    def test_local_and_paired_finalization_beat_the_notice_without_delaying_delivery(self) -> None:
        from core.turn_feedback import Phase
        self.orchestrator.phase = Phase.COMPOSE
        self.orchestrator.finishing = True
        self.orchestrator.finish_after(self, 0.24)
        self.assertEqual(self._mobile_request(0.06), {"ok": True, "reply": FINAL_REPLY})
        self.send_wechat.assert_not_called()
        client, posts, _, _ = self._start_paired_turn(0.06, 0.24)
        self.assertEqual(posts.get(timeout=2)[0], "/api/tenant/reply")
        client.post.assert_called_once()

    def test_slow_owner_turn_pushes_once_and_returns_final_reply(self) -> None:
        self.orchestrator.finish_after(self, 0.35)
        self.assertEqual(self._mobile_request(0.12), {"ok": True, "reply": FINAL_REPLY})
        title, text, pushed_at = self.pushes.get(timeout=2)
        self.assertEqual((title, text), ("Jarvis", SLOW_NOTICE))
        self.assertGreaterEqual(pushed_at - self.started_at, 0.11)
        self.assertLess(pushed_at, self.orchestrator.finished_at)
        self.send_wechat.assert_called_once()

    def test_progress_uses_this_turn_and_drops_a_notice_if_answer_won(self) -> None:
        from core.turn_feedback import Phase

        self.orchestrator.phase = Phase.SEARCH
        self.orchestrator.finish_after(self, 0.35)
        self.assertEqual(self._mobile_request(0.07), {"ok": True, "reply": FINAL_REPLY})
        self.assertEqual(self.pushes.get(timeout=2)[:2], ("Jarvis", "Sir，" + Phase.SEARCH.text()))
        self.send_wechat.reset_mock()
        worker = []

        def finish_during_format(**kwargs):
            worker.append(threading.current_thread())
            self.orchestrator.finish()
            return "Stale notice"

        with mock.patch.object(mobile_gateway, "build_wechat_slow_notice", side_effect=finish_during_format):
            self.assertEqual(self._mobile_request(0.04), {"ok": True, "reply": FINAL_REPLY})
        worker[0].join(2)
        self.send_wechat.assert_not_called()

    def test_handed_off_turn_sends_one_final_even_with_repeated_callbacks(self) -> None:
        self.assertTrue(self._mobile_request(0.02, wait_limit=0.16)["async_handoff"])
        self.assertEqual(self.pushes.get(timeout=2)[:2], ("Jarvis", SLOW_NOTICE))
        done = self.orchestrator.callback.get(timeout=2)
        done(FINAL_REPLY)
        done("Duplicate")
        self.assertEqual(self.pushes.get(timeout=2)[:2], ("Jarvis", FINAL_REPLY))
        self.assertEqual(self.send_wechat.call_count, 2)

    def test_late_owner_reply_suppresses_duplicate_handoff_notice(self) -> None:
        result = self._mobile_request(0.04, wait_limit=0.16)
        self.assertEqual(result, {"ok": True, "async_handoff": True, "reply": ""})
        self.assertEqual(read_desktop_wechat_reply(result), "")
        self.assertEqual(self.pushes.get(timeout=2)[:2], ("Jarvis", SLOW_NOTICE))
        self.orchestrator.finish()
        self.assertEqual(self.pushes.get(timeout=2)[:2], ("Jarvis", FINAL_REPLY))
        self.assertEqual(self.send_wechat.call_count, 2)

    def test_disabled_notice_keeps_wechat_handoff_text(self) -> None:
        result = self._mobile_request(0, wait_limit=0.05)
        self.assertEqual(result, {"ok": True, "async_handoff": True, "reply": "还在整理细节，弄完直接发给您。"})
        self.send_wechat.assert_not_called()

    def test_shortcut_keeps_its_handoff_text(self) -> None:
        result = self._mobile_request(0.02, source="shortcut", wait_limit=0.05)
        self.assertEqual(result, {"ok": True, "async_handoff": True, "reply": "收到，Sir，正在后台深算，算完直接发到您微信。"})
        self.send_wechat.assert_not_called()

    def test_notice_uses_owner_locale_and_finite_threshold(self) -> None:
        self.owner_title.return_value = "Boss"
        self.lang.return_value = "en"
        data_dir = Path("test-instance")
        self.assertEqual(
            mobile_gateway.build_wechat_slow_notice(data_dir),
            "Boss, I'm still waiting for the result. No need to resend.",
        )
        self.owner_title.assert_called_once_with(data_dir)
        self.lang.assert_called_once_with(data_dir)
        for raw, expected in (("", (30, 60)), ("bad", (30, 60)), ("NaN", (30, 60)),
                              ("-1", (-1, -1)), ("0.12", (0.12, 0.12)), ("95", (95, 95))):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"JARVIS_WECHAT_SLOW_NOTICE_SEC": raw}):
                self.assertEqual(mobile_gateway.wechat_notice_schedule(), expected)

    def _start_paired_turn(self, slow_sec: float | str, delay: float) -> tuple[mock.Mock, queue.Queue, mock.Mock, Path]:
        data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.owner_title.return_value = "姐姐"
        posts = queue.Queue()
        client = mock.Mock(url="https://tenant.example")
        client.post.side_effect = lambda endpoint, body, timeout: posts.put((endpoint, body, timeout))
        tasks = peer_owner_tasks.OwnerTasks(self.orchestrator, data_dir)
        task = {"task_id": "paired-turn-1", "text": "Review this question", "expires_at": int(time.time()) + 60}
        real_timer = threading.Timer
        timer_created = mock.Mock()

        def track_timer(interval, callback):
            timer = real_timer(interval, callback)
            timer.cancel = mock.Mock(wraps=timer.cancel)
            timer_created(timer)
            return timer

        self.orchestrator.finish_after(self, delay)
        with (
            mock.patch.object(tasks, "_verify", return_value=True),
            mock.patch.object(threading, "Timer", side_effect=track_timer),
            mock.patch.dict(os.environ, {"JARVIS_WECHAT_SLOW_NOTICE_SEC": str(slow_sec)}),
        ):
            tasks.handle(client, {}, task, tenant_bridge=True)
        timer = timer_created.call_args.args[0]
        self.addCleanup(timer.join, 2)
        return client, posts, timer.cancel, data_dir

    def test_paired_fast_turn_cancels_timer_and_posts_only_reply(self) -> None:
        client, posts, cancel, _ = self._start_paired_turn(0.2, 0.05)
        self.assertEqual(posts.get(timeout=3), (
            "/api/tenant/reply", {"task_id": "paired-turn-1", "text": FINAL_REPLY}, 20,
        ))
        cancel.assert_called_once()
        client.post.assert_called_once()

    def test_paired_slow_turn_pushes_localized_notice_then_reply(self) -> None:
        client, posts, _, data_dir = self._start_paired_turn(0.12, 0.35)
        self.assertEqual(posts.get(timeout=3), (
            "/api/tenant/push", {"body": SLOW_NOTICE.replace("Sir", "姐姐")}, 10,
        ))
        self.assertEqual(posts.get(timeout=3), (
            "/api/tenant/reply", {"task_id": "paired-turn-1", "text": FINAL_REPLY}, 20,
        ))
        self.assertEqual(client.post.call_count, 2)
        self.owner_title.assert_called_once_with(data_dir)
        self.lang.assert_called_once_with(data_dir)

    def test_paired_completion_during_format_suppresses_late_notice(self) -> None:
        with mock.patch.object(peer_owner_tasks, "build_wechat_slow_notice",
                               side_effect=lambda *a, **kw: self.orchestrator.finish() or "Stale notice"), \
             mock.patch.object(self.orchestrator, "finish_after"):
            client, posts, cancel, _ = self._start_paired_turn(0.1, 1)
            self.assertEqual(posts.get(timeout=3)[0], "/api/tenant/reply")
            cancel.assert_called_once()
        client.post.assert_called_once()


def sse_event(kind: str, **fields) -> bytes:
    message = json.dumps({"type": kind, **fields}, ensure_ascii=False)
    return f"event: {kind}\r\ndata: {message}\r\n\r\n".encode("utf-8")


def sse_text(*deltas: str) -> bytes:
    return (
        b": keepalive\r\n\r\n"
        + sse_event("response.created", response={"id": "resp_1"})
        + b"".join(sse_event("response.output_text.delta", delta=delta) for delta in deltas)
        + sse_event("response.completed", response={"output": [], "usage": {"output_tokens": 18}})
        + b"data: [DONE]\r\n\r\n"
    )


class SseBody(io.BytesIO):
    headers = {"Content-Type": "text/event-stream; charset=utf-8"}


class ResponsesRelayTests(unittest.TestCase):
    def _call(self, **overrides):
        return http_providers.execute_protocol_call_sync(**{
            "protocol": "openai_responses", "base_url": RELAY_URL, "api_key": "test-key",
            "model": MODEL, "user_text": "Review this question", "use_proxy": "direct", **overrides,
        })

    def test_responses_and_models_url_normalization(self) -> None:
        for suffix in ("", "/", "/v1", "/v1/chat/completions", "/v1/responses", "/v1/responses/"):
            with self.subTest(suffix=suffix):
                url = RELAY_URL + suffix
                self.assertEqual(http_providers._normalize_openai_responses_url(url), RELAY_URL + "/v1/responses")
                self.assertEqual(http_providers._normalize_openai_models_url(url), RELAY_URL + "/v1/models")
        self.assertEqual(
            http_providers._normalize_openai_responses_url(RELAY_URL + "/relay/v2"),
            RELAY_URL + "/relay/v2/responses",
        )

    def test_builds_native_multimodal_request(self) -> None:
        url, headers, payload = http_providers.build_protocol_request(
            "openai_responses", RELAY_URL, "test-key", MODEL, system_prompt="  Respond accurately. ",
            history=[("Question", "Answer"), ("", "Additional answer")], user_text="Look at the image.",
            image_parts=[("image/png", "aGVsbG8=")], max_tokens=16, effort="xhigh",
        )
        self.assertEqual(url, RELAY_URL + "/v1/responses")
        self.assertEqual(headers, {
            "Content-Type": "application/json", "Accept": "text/event-stream",
            "Authorization": "Bearer test-key", "User-Agent": "codex-cli/0.171.0",
        })
        self.assertEqual(payload, {
            "model": MODEL, "instructions": "Respond accurately.", "stream": True,
            "max_output_tokens": 64, "reasoning": {"effort": "high"},
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "Question"}]},
                {"role": "assistant", "content": [{"type": "output_text", "text": "Answer"}]},
                {"role": "assistant", "content": [{"type": "output_text", "text": "Additional answer"}]},
                {"role": "user", "content": [
                    {"type": "input_text", "text": "Look at the image."},
                    {"type": "input_image", "image_url": "data:image/png;base64,aGVsbG8="},
                ]},
            ],
        })

    def test_reasoning_default_and_non_reasoning_model(self) -> None:
        for model, effort, expected in (("", "unknown", {"effort": "medium"}), (MODEL, "low", {"effort": "low"}),
                                        ("glm-5.3", "high", None)):
            with self.subTest(model=model, effort=effort):
                _, _, payload = http_providers.build_protocol_request(
                    "openai_responses", RELAY_URL, "test-key", model, effort=effort,
                )
                self.assertEqual(payload["model"], model or MODEL)
                self.assertEqual(payload.get("reasoning"), expected)

    def test_execute_reads_chunked_sse_from_http(self) -> None:
        requests = queue.Queue()
        body = sse_text("深度", "核对完毕。")

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
                requests.put((self.path, self.headers["Accept"], payload))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                chunks = (body[i:i + 13] for i in range(0, len(body), 13))
                wire = b"".join(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n" for chunk in chunks)
                self.wfile.write(wire + b"0\r\n\r\n")

            def log_message(self, format, *args):
                pass

        port = start_server(self, Handler)
        text, latency = self._call(base_url=f"http://127.0.0.1:{port}", timeout_sec=3)
        request_path, accept, payload = requests.get(timeout=2)
        self.assertEqual(text, "深度核对完毕。")
        self.assertGreater(latency, 0)
        self.assertEqual((request_path, accept), ("/v1/responses", "text/event-stream"))
        self.assertIs(payload["stream"], True)

    def test_response_formats_and_terminal_failure(self) -> None:
        output = [{"type": "message", "content": [{"type": "output_text", "text": "Answer from items."}]}]
        variants = (
            (json.dumps({"output": output}).encode("utf-8"), "Answer from items."),
            (sse_event("response.completed", response={"output": output}), "Answer from items."),
            (b": heartbeat\n\n" + sse_event("response.output_item.done", item=output[0]), "Answer from items."),
            (b'event: response.output_text.delta\ndata: {"delta": "From event name."}\n\n', "From event name."),
            (b'{"choices": [{"message": {"content": "Compatible JSON."}}]}', "Compatible JSON."),
        )
        for body, expected in variants:
            with self.subTest(expected=expected):
                data = http_providers._parse_responses_sse_or_json(body)
                self.assertEqual(http_providers.parse_protocol_response("openai_responses", data), expected)
        response = SseBody(sse_event("response.failed", response={"error": {"message": "Upstream failed."}}))
        opener = mock.Mock()
        opener.open.return_value = response
        with (
            mock.patch.object(brain_config, "build_smart_openers", return_value=[opener]),
            self.assertRaisesRegex(RuntimeError, "Upstream failed"),
        ):
            self._call()

    def test_custom_runner_executes_native_tool_loop(self) -> None:
        data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config_path = data_dir / "brain.json"
        provider = {
            "id": "custom_responses_relay", "name": "Test relay", "protocol": "openai_responses",
            "base_url": RELAY_URL, "api_key": "test-key", "models": [MODEL], "use_proxy": "direct",
        }
        brain_config.save_brain_config({"custom_providers": [provider]}, config_path=config_path)
        runner = brain_config.CustomApiRunner("custom:custom_responses_relay", config_path=config_path)
        function_call = {
            "id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "todo_manage",
            "arguments": '{"action":"list"}', "status": "completed",
        }
        opener = mock.Mock()
        opener.open.side_effect = [
            SseBody(sse_event("response.output_item.done", item=function_call)
                    + sse_event("response.completed", response={"usage": {"output_tokens": 30}})),
            SseBody(sse_text("待办列表", "为空。")),
        ]
        user_text = "列出待办事项"
        with (
            mock.patch.object(brain_config, "build_cold_start_prompt", return_value=("System", user_text)),
            mock.patch.object(brain_config, "build_smart_openers", return_value=[opener]),
            mock.patch.object(api_tool_loop, "execute_structured_tool", return_value={"ok": True, "output": "没有待办"}) as tool,
        ):
            route = SimpleNamespace(model=MODEL, effort="low", tag="Test relay")
            result = asyncio.run(runner.ask(user_text, route, [], [], max_output_tokens=128))

        self.assertEqual(result, "待办列表为空。")
        self.assertEqual(opener.open.call_count, 2)
        tool.assert_called_once_with("todo_manage", {"action": "list"}, user_text=user_text, tainted=False, data_dir=None)
        first, second = [json.loads(call.args[0].data.decode("utf-8")) for call in opener.open.call_args_list]
        todo_schema = next(schema for schema in first["tools"] if schema.get("name") == "todo_manage")
        self.assertEqual(todo_schema["type"], "function")
        self.assertIn("parameters", todo_schema)
        self.assertEqual(second["input"][:-2], first["input"])
        self.assertEqual(second["input"][-2], function_call)
        tool_result = second["input"][-1]
        self.assertEqual((tool_result["type"], tool_result["call_id"]), ("function_call_output", "call_1"))
        self.assertEqual(json.loads(tool_result["output"]), {"ok": True, "output": "没有待办"})
        self.assertEqual(second["max_output_tokens"], 98)

    def test_legacy_custom_relay_retries_with_responses(self) -> None:
        for failure in (TimeoutError("chat timed out"), urllib.error.URLError("unreachable"),
                        *(self._http_error(code) for code in (400, 404, 405, 502, 504))):
            with self.subTest(failure=failure):
                opener = mock.Mock()
                opener.open.side_effect = [failure, SseBody(sse_text("Fallback answer."))]
                with mock.patch.object(brain_config, "build_smart_openers", return_value=[opener]):
                    text, _ = self._call(protocol="openai", base_url=RELAY_URL + "/v1/chat/completions")
                self.assertEqual(text, "Fallback answer.")
                first, second = [call.args[0] for call in opener.open.call_args_list]
                self.assertEqual(first.full_url, RELAY_URL + "/v1/chat/completions")
                self.assertEqual(second.full_url, RELAY_URL + "/v1/responses")
                self.assertIs(json.loads(second.data.decode("utf-8"))["stream"], True)

    @staticmethod
    def _http_error(status: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(RELAY_URL, status, "error", {}, io.BytesIO(b"upstream error"))

    def test_fallback_excludes_official_endpoint_tools_other_models_and_auth_errors(self) -> None:
        for overrides, failure in (
            ({"base_url": "https://api.openai.com/v1"}, TimeoutError("timeout")),
            ({"model": "gpt-4.1-mini"}, TimeoutError("timeout")),
            ({"tool_request": (RELAY_URL + "/v1/chat/completions", {}, {})}, TimeoutError("timeout")),
            ({}, self._http_error(401)),
        ):
            with self.subTest(overrides=overrides):
                opener = mock.Mock()
                opener.open.side_effect = failure
                with (
                    mock.patch.object(brain_config, "build_smart_openers", return_value=[opener]),
                    self.assertRaises(RuntimeError),
                ):
                    self._call(protocol="openai", **overrides)
                opener.open.assert_called_once()

    def test_connectivity_checks_use_reasoning_safe_limits(self) -> None:
        for protocol, model, expected in (
            ("openai_responses", MODEL, 128), ("openai_responses", "glm-5.3", 128),
            ("openai", MODEL, 128), ("openai", "gpt-4.1-mini", 16),
        ):
            with self.subTest(protocol=protocol, model=model), mock.patch.object(
                brain_config, "execute_protocol_call_sync", return_value=("OK", 21),
            ) as execute:
                result = http_providers.test_provider_connectivity({
                    "protocol": protocol, "model": model, "base_url": RELAY_URL, "api_key": "test-key",
                })
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["reply_preview"], "OK")
                self.assertEqual(execute.call_args.kwargs["protocol"], protocol)
                self.assertEqual(execute.call_args.kwargs["max_tokens"], expected)
                self.assertEqual(execute.call_args.kwargs["effort"], "low")
                self.assertEqual(execute.call_args.kwargs["timeout_sec"], 35.0)


class CockpitResponsesTests(unittest.TestCase):
    def test_relay_template_and_bilingual_option_are_in_sync(self) -> None:
        template = next(t for t in brain_config.PROVIDER_TEMPLATES if t["template_id"] == "openai_responses_relay")
        self.assertEqual(template["protocol"], "openai_responses")
        self.assertEqual(template["models"], [MODEL, "gpt-6.2-astra"])
        self.assertIn(template["protocol"], brain_config.VALID_PROTOCOLS)
        html = (ROOT / "dashboard" / "jarvis_cockpit.html").read_text(encoding="utf-8")
        self.assertIn('<option value="openai_responses"', html)
        config_line = next(line for line in html.splitlines() if line.startswith("const DATA = "))
        ui_strings = json.loads(config_line.removeprefix("const DATA = ").removesuffix(";"))["uiStrings"]
        for lang in ("en", "zh-CN"):
            with self.subTest(lang=lang):
                source = (ROOT / "locales" / lang / "ui.toml").read_text(encoding="utf-8")
                expected = tomllib.loads(source)["cockpit"]["providers"]["openai_responses"]
                self.assertIn("/v1/responses", expected)
                self.assertEqual(ui_strings[lang]["providers"]["openai_responses"], expected)


if __name__ == "__main__":
    unittest.main()
