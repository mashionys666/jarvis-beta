"""Synthetic-only metering tests with a temporary SpendLedger and an offline fake opener."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from io import BytesIO
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from app import api_tool_loop, http_providers as http
from core import failover_budget as budget
from core.watergate import SpendLedger


KEY = "fake-metered-key"
USAGE = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}


def reply(data):
    return BytesIO(json.dumps(data).encode())


class Metering(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "ledger.db"
        self.ledger = SpendLedger(self.db)
        self.opener = Mock()
        self.retry = Mock()
        openers = patch("app.brain_config.build_smart_openers", return_value=[self.opener, self.retry])
        self.addCleanup(openers.stop)
        openers.start()

    def use(self, **changes):
        options = dict(ledger=self.ledger, provider="openai", model="example", task_id="synthetic",
                       monthly_usd=5, task_usd=1, input_per_million=2, output_per_million=10,
                       credential_tag=hashlib.sha256(KEY.encode()).hexdigest()[:12])
        return budget.metered_failover(**{**options, **changes})

    def send(self, *, model="example", key=KEY, url=None, protocol="openai", stream=None):
        base = url or ("https://generativelanguage.googleapis.com/v1beta" if protocol == "gemini"
                       else "https://api.openai.com/v1")
        body = http.build_protocol_request(protocol, base, key, model, user_text="demo")
        return http.execute_protocol_call_sync(protocol=protocol, base_url=base, api_key=key, model=model,
                                               tool_request=body, on_delta=stream)[0]

    def state(self):
        with closing(self.ledger._connect()) as conn:
            return conn.execute("""SELECT input_tokens,output_tokens,est_usd,state FROM api_spend
                                   JOIN api_failover ON id=spend_id ORDER BY id""").fetchall()

    def test_unknown_or_malformed_rates_and_caps_cannot_bill(self):
        for field in ("monthly_usd", "task_usd", "input_per_million", "output_per_million"):
            for bad in (None, -1, 0, float("nan"), float("inf"), False):
                with self.subTest(field=field, bad=bad), self.assertRaises(budget.FailoverDenied):
                    with self.use(**{field: bad}):
                        self.fail("invalid budget accepted")
        self.assertIsNone(budget.current_budget())

    def test_ordinary_charges_count_against_monthly_cap(self):
        self.ledger.record_spend(provider="openai", model="other", input_tokens=1, est_usd=4.99)
        with self.use(), self.assertRaisesRegex(budget.FailoverDenied, "本月"):
            self.send()
        self.opener.open.assert_not_called()

    def test_concurrent_desktop_and_wechat_cannot_spend_last_slot_twice(self):
        workers = [SpendLedger(self.db), SpendLedger(self.db)]
        barrier = Barrier(2)

        def attempt(i):
            with self.use(task_id=f"channel-{i}", monthly_usd=0.1, ledger=workers[i]) as limit:
                barrier.wait(timeout=5)
                try:
                    return budget._reserve(limit, limit.cost(0, 6000))
                except budget.FailoverDenied:
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            held = [x for x in pool.map(attempt, (0, 1)) if x is not None]
        self.assertEqual(len(held), 1)
        self.assertEqual(self.ledger.get_month_spend_usd("openai"), 0.06)
        with self.use() as limit:
            budget._settle(limit, held[0], (10, 20))
            budget._settle(limit, held[0], (100, 200))
        self.assertEqual(self.state(), [(10, 20, 0.00022, "settled")])

    def test_same_task_after_restart_counts_earlier_tool_rounds(self):
        with self.use() as limit:
            budget._reserve(limit, limit.cost(0, 6000))
        with self.use(ledger=SpendLedger(self.db), task_usd=0.1), self.assertRaisesRegex(budget.FailoverDenied, "单任务"):
            self.send()
        self.opener.open.assert_not_called()

    def test_key_endpoint_model_binding_and_no_transparent_relay(self):
        for change in (dict(key="other"), dict(model="other"), dict(url="http://api.openai.com"),
                       dict(url="https://api.openai.com.invalid"), dict(url="https://api.openai.com@invalid"),
                       dict(protocol="gemini"), dict(url="https://api.openai.com/v1/other")):
            with self.subTest(change=change), self.use(), self.assertRaises(budget.FailoverDenied):
                self.send(**change)
        self.opener.open.assert_not_called()
        self.retry.open.assert_not_called()

    def test_openai_stream_includes_final_usage_without_changing_effort(self):
        deltas = []
        self.opener.open.return_value = BytesIO(
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":20}}\n'
            b'data: [DONE]\n')
        with self.use(effort="xhigh"):
            self.send(stream=deltas.append)
        wire = json.loads(self.opener.open.call_args.args[0].data)
        self.assertEqual(wire["reasoning_effort"], "xhigh")
        self.assertTrue(wire["stream_options"]["include_usage"])
        self.assertEqual(deltas, ["ok"])
        self.assertEqual(self.state(), [(10, 20, 0.00022, "settled")])
        self.opener.add_handler.assert_called_once()

    def test_truncated_stream_settles_terminal_usage_but_never_returns_partial_text(self):
        self.opener.open.return_value = BytesIO(
            b'data: {"choices":[{"delta":{"content":"partial"}}]}\n'
            b'data: {"choices":[{"finish_reason":"length","delta":{}}]}\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":20}}\n'
            b'data: [DONE]\n')
        with self.use(), self.assertRaisesRegex(budget.FailoverDenied, "未能完成"):
            self.send(stream=lambda _: None)
        self.assertEqual(self.state(), [(10, 20, 0.00022, "settled")])
        self.opener.open.assert_called_once()
        self.retry.open.assert_not_called()

    def test_filtered_gemini_uses_prompt_receipt_and_cannot_advance_to_tools(self):
        self.opener.open.return_value = reply({"promptFeedback": {"blockReason": "SAFETY"},
                                               "usageMetadata": {"promptTokenCount": 8, "totalTokenCount": 8}})
        with self.use(provider="gemini"), self.assertRaisesRegex(budget.FailoverDenied, "未能完成"):
            self.send(protocol="gemini")
        self.assertEqual(self.state(), [(8, 0, 0.000016, "settled")])

    def test_gemini_counts_thinking_and_tool_input(self):
        self.opener.open.return_value = reply({"usageMetadata": {
            "promptTokenCount": 5, "toolUsePromptTokenCount": 5, "thoughtsTokenCount": 13,
            "candidatesTokenCount": 7, "totalTokenCount": 30}})
        with self.use(provider="gemini", effort="high"):
            self.send(protocol="gemini")
        self.assertEqual(self.state(), [(10, 20, 0.00022, "settled")])
        wire = json.loads(self.opener.open.call_args.args[0].data)
        self.assertEqual(wire["generationConfig"]["thinkingConfig"], {"thinkingLevel": "HIGH"})

    def test_confirmed_rejection_releases_preflight_no_automatic_retry(self):
        self.opener.open.side_effect = HTTPError("https://api.openai.com", 400, "demo", {},
                                                BytesIO(b"tools stream unsupported sensitive-text"))
        with self.use(), self.assertRaises(budget.FailoverDenied) as caught:
            self.send(stream=lambda _: None)
        self.assertNotIn("sensitive-text", str(caught.exception))
        self.assertEqual(self.state(), [(0, 0, 0, "settled")])
        self.opener.open.assert_called_once()
        self.retry.open.assert_not_called()

    def test_network_unknown_inhibits_provider_across_restarts(self):
        self.opener.open.side_effect = TimeoutError()
        with self.use(), self.assertRaises(budget.FailoverDenied):
            self.send()
        with self.use(ledger=SpendLedger(self.db), task_id="another"), self.assertRaisesRegex(budget.FailoverDenied, "待核对"):
            self.send()
        self.assertGreater(self.state()[0][2], 0)
        self.assertEqual(self.state()[0][3], "unknown")
        self.opener.open.assert_called_once()
        self.retry.open.assert_not_called()

    def test_dns_failure_does_not_pause_next_turn(self):
        self.opener.open.side_effect = [URLError(socket.gaierror()), reply({"usage": USAGE})]
        with self.use(), self.assertRaisesRegex(budget.FailoverDenied, "建立连接"):
            self.send()
        with self.use(task_id="new"):
            self.send()
        self.assertEqual(self.state(), [(0, 0, 0, "settled"), (10, 20, 0.00022, "settled")])
        self.retry.open.assert_not_called()

    def test_missing_usage_keeps_answer_but_stops_new_spend(self):
        self.opener.open.return_value = reply({"output_text": "ok", "usage": {"prompt_tokens": 42}})
        with self.use():
            self.assertEqual(self.send()["output_text"], "ok")
            with self.assertRaisesRegex(budget.FailoverDenied, "待核对"):
                self.send()
        self.assertEqual(self.state()[0][3], "unknown")
        self.opener.open.assert_called_once()

    def test_cancel_after_reservation_before_http_is_zero_cost(self):
        with self.use(), patch.object(http, "check_http_stop", side_effect=[None, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                self.send()
        self.opener.open.assert_not_called()
        self.assertEqual(self.state(), [(0, 0, 0, "settled")])

    def test_cancel_after_submission_never_refunds_or_replays(self):
        self.opener.open.side_effect = asyncio.CancelledError()
        with self.use(), self.assertRaises(asyncio.CancelledError):
            self.send()
        self.assertEqual(self.state()[0][3], "unknown")
        self.retry.open.assert_not_called()

    def test_revocation_between_tool_rounds_blocks_later_requests(self):
        self.opener.open.return_value = reply({"usage": USAGE})
        with self.use(revalidate=Mock(side_effect=[True, False])):
            self.send()
            with self.assertRaisesRegex(budget.FailoverDenied, "授权已变更"):
                self.send()
        self.assertEqual(self.state(), [(10, 20, 0.00022, "settled"), (0, 0, 0, "settled")])
        self.opener.open.assert_called_once()

    def test_unreadable_authorization_stops_before_io_and_redacts_error(self):
        with self.use(revalidate=Mock(side_effect=OSError("sensitive path"))):
            with self.assertRaises(budget.FailoverDenied) as err:
                self.send()
        self.assertNotIn("sensitive", str(err.exception))
        self.assertEqual(self.state(), [(0, 0, 0, "settled")])
        self.opener.open.assert_not_called()

    def test_gemini_default_and_explicit_levels_are_distinct(self):
        self.opener.open.side_effect = [reply({"usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2}})
                                        for _ in range(2)]
        for effort in ("", "xhigh"):
            with self.use(provider="gemini", effort=effort):
                self.send(protocol="gemini")
            wire = json.loads(self.opener.open.call_args.args[0].data)
            self.assertEqual(wire["generationConfig"].get("thinkingConfig"),
                             {"thinkingLevel": "XHIGH"} if effort else None)

    def test_manual_cache_cannot_silently_drop_required_tools_from_takeover(self):
        key = ("openai", "https://api.openai.com/v1", "example", "fake-tag")
        send = Mock(return_value={"choices": [{"message": {"content": "text"}}]})

        def run():
            return asyncio.run(api_tool_loop.run_api_tool_loop(
                send, {"messages": []}, endpoint=key[1], model=key[2], credential_tag=key[3]))

        with (self.use(), patch.dict(api_tool_loop._tools_unavailable_until, {key: float("inf")}),
              patch.object(api_tool_loop, "get_lang", return_value="en"),
              patch.object(api_tool_loop, "get_api_tool_schemas", return_value=[{"type": "function"}]) as schemas):
            with self.assertRaisesRegex(budget.FailoverDenied, "工具"):
                run()
            send.assert_not_called()
            schemas.return_value = []
            self.assertEqual(run(), "text")
            send.assert_called_once()

    def test_tool_schema_rejection_never_triggers_an_extra_paid_retry(self):
        send = Mock(side_effect=RuntimeError("HTTP 400 unsupported tools"))
        with (self.use(), patch.object(api_tool_loop, "get_lang", return_value="en"),
              patch.object(api_tool_loop, "get_api_tool_schemas",
                           return_value=[{"type": "function", "function": {"name": "fake"}}])):
            with self.assertRaisesRegex(RuntimeError, "HTTP 400"):
                asyncio.run(api_tool_loop.run_api_tool_loop(
                    send, {"messages": []}, endpoint="https://api.openai.com/v1", model="example"))
        send.assert_called_once()

    def test_custom_runner_tool_rounds_and_handoff_isolation(self):
        call = {"id": "dummy", "type": "function", "function": {"name": "fake_read", "arguments": "{}"}}
        self.opener.open.side_effect = [
            reply({"choices": [{"message": {"tool_calls": [call]}}], "usage": USAGE}),
            reply({"choices": [{"message": {"content": "ok"}}], "usage": USAGE}),
        ]
        runner = http.CustomApiRunner("watergate_openai")
        runner._recent_turns = [("foreign history", "unrelated")]
        route = SimpleNamespace(model="example")
        spec = dict(name="test", protocol="openai", model=route.model, base_url="https://api.openai.com/v1",
                    api_key=KEY, use_proxy="auto")
        with (self.use(), patch.object(runner, "_resolve_runtime_spec", return_value=spec),
              patch("app.brain_config.build_cold_start_prompt", return_value=("test", "demo")),
              patch("app.api_tool_loop.get_lang", return_value="zh"),
              patch("app.api_tool_loop.get_api_tool_schemas", return_value=[{"type":"function","function":{"name":"fake_read"}}]),
              patch("app.api_tool_loop.execute_structured_tool", return_value={"ok": True, "output": "data"})):
            self.assertEqual(asyncio.run(runner.ask("demo", route, [], [])), "ok")
            with self.assertRaises(budget.FailoverDenied):
                asyncio.run(runner.ask("demo", route, [], [], attachments=[Path("dummy.png")]))
        self.assertEqual(self.state(), [(10, 20, 0.00022, "settled")] * 2)
        self.assertEqual(runner._recent_turns, [("foreign history", "unrelated")])
        for sent in self.opener.open.call_args_list:
            wire = sent.args[0].data
            self.assertNotIn(b"foreign history", wire)
            self.assertNotIn(b"reasoning_effort", wire)
