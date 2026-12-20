"""Interactive subscription → HTTP → subscription, using only synthetic traffic."""
from __future__ import annotations

from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app import backends, brain_config, desktop_actions, router
from app import subscription_fallback as fallback
from app import subscription_settings as settings
from app.config import HudSettings
from app.policy import ButlerPolicy
from app.semantic_router import SemanticIntent
from app.subscription_signals import FailureSignal, SubscriptionRejected


class InteractiveHandoff(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, JARVIS_DATA_DIR=str(self.root)))
        self.policy = ButlerPolicy(ledger_path=self.root / "spend.db", env={})
        self.now = 0
        self.health = fallback.SubscriptionHealth(lambda: self.now)
        self.identity = self.enterContext(patch.object(fallback, "_identity", return_value=10))
        self.auth = self.enterContext(patch.object(brain_config, "inspect_codex_auth_status",
                                      return_value=dict(auth_mode="chatgpt", logged_in=True, installed=True)))
        self.settings = {}
        self.specs = {}
        for vendor in ("gemini", "openai"):
            spec = dict(protocol=vendor, api_key="fake-key", use_proxy="direct",
                        base_url=settings._BASES[vendor], model="synthetic-" + vendor, name="test")
            self.specs[vendor] = spec
            self.settings[vendor] = dict(enabled=True, accepted_model=spec["model"],
                                         monthly_usd=5, task_usd=1, input_per_million=1, output_per_million=2,
                                         binding=settings._binding(vendor, spec))
        cfg = dict(brain_config._default_config_dict(), subscription_fallback=self.settings)
        for module in (brain_config, router):
            self.enterContext(patch.object(module, "get_brain_config", return_value=cfg))
        self.enterContext(patch.object(fallback.api_catalog, "available", return_value=[]))
        self.enterContext(patch.object(brain_config, "read_dotenv_map",
                         return_value={"OPENAI_API_KEY": "fake-key", "GEMINI_API_KEY": "fake-key"}))
        self.enterContext(patch.object(backends.CustomApiRunner, "_resolve_runtime_spec",
                         lambda runner, m: self.specs[runner.provider_id.removeprefix("watergate_")]))
        self.enterContext(patch.object(brain_config, "build_cold_start_prompt",
                         side_effect=lambda text, **kw: ("fixture", kw["recent_handoff"] + text)))
        self.wire = Mock()
        self.wire.open.side_effect = self.respond
        self.requests = []
        self.enterContext(patch.object(brain_config, "build_smart_openers", return_value=[self.wire]))
        for name, result in (("is_fullscreen_or_game_active", (False, "")), ("is_agy_auth_tripped", (False, "")),
                             ("append_blackbox", None), ("is_skill_lit", True), ("_active_creator_prompt_block", ""),
                             ("match_vault_cards", []), ("_prefetch_memory_drawer_context", "")):
            self.enterContext(patch.object(backends, name, return_value=result))
        self.intent = self.enterContext(patch.object(backends, "classify_turn_intent",
                                        return_value=SemanticIntent("route", "fast")))
        self.route = self.enterContext(patch.object(backends, "decide_route"))
        self.orch = backends.SessionOrchestrator(HudSettings(mode="auto"), policy=self.policy,
                            ledger_path=self.root / "context.db", enable_cloud_sync=False,
                            startup_dream_delay_sec=3600)
        self.addCleanup(self.orch.shutdown)
        self.orch._subscription_health = self.health
        self.orch._safe_memory_guard = AsyncMock(return_value={"alerts": []})
        self.cli = AsyncMock()
        for channel in self.orch._channels.values():
            for provider in ("agy", "codex"):
                channel.runners[provider].ask = self.cli
        self.select("gemini")

    def select(self, vendor):
        provider = "codex" if vendor == "openai" else "agy"
        model = "Gemini Fixture" if vendor == "gemini" else "gpt-fixture"
        self.primary = router.RouteDecision(provider, model, "high", model, "synthetic")
        self.route.return_value = self.primary

    def respond(self, req, **_):
        self.requests.append((req.full_url, req.data.decode()))
        answer = "answer-" + str(len(self.requests))
        if req.full_url.startswith(settings._BASES["gemini"]):
            data = {"candidates": [{"content": {"parts": [{"text": answer}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 4}}
        else:
            data = {"choices": [{"message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 4}}
        return BytesIO(json.dumps(data).encode())

    def ask(self, text, channel="desktop", *, fails=False):
        done, replies, errors = threading.Event(), [], []
        self.orch.submit(text, lambda x: (replies.append(x), done.set()),
                         lambda x: (errors.append(x), done.set()), channel=channel)
        self.assertTrue(done.wait(10))
        if fails:
            self.assertTrue(errors, replies)
            return errors[0]
        self.assertFalse(errors, errors)
        return str(replies[0])

    def test_dialogue_profile_follows_the_actual_cli_even_across_channels(self):
        from app.style.policy import resolve_turn_style_policy
        self.cli.return_value = "收到。"
        for channel, vendor in (("desktop", "openai"), ("mobile", "gemini")):
            self.select(vendor)
            prompt = "今晚终于能早点休息了。"
            self.ask(prompt, channel=channel)
            args, options = self.cli.await_args
            self.assertEqual(options["dialogue_family"], vendor)
            self.assertIn(prompt, args[0])
            self.assertNotIn(resolve_turn_style_policy(prompt, data_dir=self.root).prompt_directive, args[0])

    def test_mobile_interruption_after_progress_never_becomes_a_receipt(self):
        for outcome in ("", desktop_actions.NoAnswer()):
            self.cli.side_effect = [outcome]
            self.assertIn("完整答复", self.ask("继续核对", channel="mobile"))
            self.assertTrue(self.orch._channels["mobile"].last_turn_interrupted)
            self.assertFalse(self.requests)

    def test_gemini_remembers_correction_across_both_switches(self):
        self.cli.side_effect = ["prior-blue", SubscriptionRejected(FailureSignal("quota", 60)), "recovered"]
        self.assertIn("prior-blue", self.ask("初版怎么安排"))
        self.ask("更正为 amber-42")
        self.assertIn("prior-blue", self.requests[0][1])
        self.assertIn("API", self.orch._channels["desktop"].last_actual_tag)
        self.assertEqual(self.orch._channels["desktop"].last_route.provider, "agy")
        self.intent.return_value = SemanticIntent("continue_prev", "fast")
        self.ask("接着安排")
        self.assertEqual(self.cli.await_count, 2)
        self.assertIn("amber-42", self.requests[1][1])
        self.assertEqual(self.requests[1][1].count("answer-1"), 1)
        self.now = 61
        self.assertIn("recovered", self.ask("按我修改后的方案继续"))
        new_context = self.cli.await_args.kwargs["warm_handoff"](None)
        self.assertIn("amber-42", new_context)
        self.assertIn("answer-2", new_context)
        self.assertEqual(len(self.requests), 2)
        self.assertFalse(self.health.cooling(self.primary))

    def test_restored_warm_session_has_only_intervening_turns(self):
        seen = []
        async def answer(*args, **kwargs):
            if self.cli.await_count == 1:
                runner = self.orch._channels["desktop"].runners["agy"]
                runner._conversation_id = "warm-id"
                return "old-already-seen"
            if self.cli.await_count == 2:
                raise SubscriptionRejected(FailureSignal("rate_limit", 5))
            seen.append(kwargs["warm_handoff"]("warm-id"))
            return "updated"
        self.cli.side_effect = answer
        self.ask("旧的要求")
        self.ask("把时间改成 15:35")
        self.now += 6
        self.ask("沿用上次时间")
        self.assertNotIn("old-already-seen", seen[0])
        self.assertEqual(seen[0].count("15:35"), 1)
        self.assertIn("answer-1", seen[0])

    def test_codex_day_boundary_does_not_expand_the_paid_handoff(self):
        import time
        self.select("openai")
        ledger = self.orch._ensure_ledger()
        for hours in (72, 38, 36, 12, 9, 6, 5, 4, 2):
            ledger.append_turn(origin="local", channel="desktop", engine="agy", model="A",
                               user_text=f"constraint-{hours}h", assistant_text="noted",
                               ts=time.time() - 3600 * hours)
        self.cli.side_effect = SubscriptionRejected(FailureSignal("auth"))
        self.ask("请核对一下昨天谈过的要求")
        cli_seed = self.cli.await_args.kwargs["recent_handoff"]
        self.assertIn("constraint-36h", cli_seed)
        self.assertNotIn("constraint-38h", cli_seed)
        self.assertEqual(len(self.requests), 1)
        self.assertIn("constraint-12h", self.requests[0][1])
        self.assertNotIn("constraint-36h", self.requests[0][1])

    def test_cli_exit_wait_is_quiet_and_old_attempt_cannot_silence_a_retry(self):
        from app import turn_feedback
        from app.cli_stream import CliResult

        self.select("openai")
        clock = [0.]
        slot = turn_feedback.TurnFeedback(lambda: clock[0])
        observed = []
        stale = []

        async def slow_exit(*args, **kwargs):
            result = CliResult("codex")
            stale.append(turn_feedback.TURN_EVENT.get())
            result.feed(b'{"type":"turn.started"}\n')
            clock[0] = 7.2
            result.feed(b'{"type":"item.completed","item":{"type":"agent_message","text":"ready"}}\n')
            result.feed(b'{"type":"turn.completed"}\n')
            clock[0] = 8.1
            observed.append(slot.desktop())
            return result.finish()

        self.cli.side_effect = slow_exit
        token = turn_feedback.CURRENT.set(slot)
        try:
            self.assertEqual(self.ask("给我一个结论"), "ready")
        finally:
            turn_feedback.CURRENT.reset(token)
        self.assertEqual(observed, [""])
        slot.observe(turn_feedback.Phase.SEARCH)
        stale[0](turn_feedback.FINAL_FRAME)
        import asyncio
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), self.orch._loop).result(2)
        self.assertIn("查找资料", slot.desktop())
        self.assertEqual(self.cli.await_count, 1)
        self.assertEqual(self.requests, [])

    def test_gpt_uses_only_openai_and_returns_on_relogin(self):
        self.select("openai")
        self.cli.side_effect = [SubscriptionRejected(FailureSignal("auth")), "subscription-resumed"]
        self.ask("请按版本 rose-57 继续")
        self.assertIn("api.openai.com/", self.requests[0][0])
        self.assertEqual(json.loads(self.requests[0][1])["reasoning_effort"], "high")
        self.identity.return_value = 12
        self.ask("再说一遍")
        self.assertIn("rose-57", self.cli.await_args.kwargs["recent_handoff"])
        self.assertEqual(self.cli.await_count, 2)
        with closing(self.policy.ledger._connect()) as db:
            rows = db.execute("SELECT provider, input_tokens, output_tokens FROM api_spend").fetchall()
            self.assertEqual([tuple(r) for r in rows], [("openai", 30, 4)])

    def test_phone_shares_cooldown_but_not_desktop_history(self):
        self.cli.side_effect = SubscriptionRejected(FailureSignal("rate_limit", 30))
        self.ask("桌面 task-cobalt")
        self.assertIn("answer-2", self.ask("手机的新请求", "mobile"))
        self.assertNotIn("task-cobalt", self.requests[1][1])
        self.assertEqual(self.cli.await_count, 1)
        self.assertTrue(all(url.startswith(settings._BASES["gemini"]) for url, _ in self.requests))

    def test_ambiguous_429_and_api_key_mode_never_authorize_another_key(self):
        err = RuntimeError("429")
        err.status_code = 429
        self.cli.side_effect = err
        self.ask("未知限流", fails=True)
        self.assertFalse(self.health.cooling(self.primary))
        self.select("openai")
        self.auth.return_value["auth_mode"] = "apikey"
        self.cli.side_effect = SubscriptionRejected(FailureSignal("quota"))
        self.ask("已经是 API", fails=True)
        self.wire.open.assert_not_called()

    def test_uncertain_operation_is_not_replayed(self):
        async def submit(*args, **kwargs):
            desktop_actions.CURRENT.get().arm_cli()
            raise SubscriptionRejected(FailureSignal("auth"))
        self.cli.side_effect = submit
        self.ask("本轮需要写入")
        self.wire.open.assert_not_called()
        self.assertTrue(self.orch._channels["desktop"].last_turn_interrupted)

    def test_budget_and_changed_key_stop_before_wire(self):
        self.cli.side_effect = SubscriptionRejected(FailureSignal("quota"))
        self.settings["gemini"]["task_usd"] = 0.000001
        self.assertIn("单任务费用上限", self.ask("试算第一条", fails=True))
        self.settings["gemini"]["task_usd"] = 1
        self.specs["gemini"]["api_key"] = "replacement"
        self.assertIn("授权", self.ask("试算第二条", fails=True))
        self.wire.open.assert_not_called()

    def test_no_implicit_api_with_saved_key_and_no_quota_shift_when_enabled(self):
        self.assertEqual(self.orch._build_execution_chain(self.primary), (self.primary,))
        with patch.object(router.agy_quota, "get_cached_agy_quota") as read:
            self.assertIs(router._apply_agy_quota_shift(self.primary, "research", None), self.primary)
            read.assert_not_called()
        self.settings["gemini"]["enabled"] = False
        self.cli.side_effect = SubscriptionRejected(FailureSignal("quota"))
        self.ask("不接受付费接管", fails=True)
        self.wire.open.assert_not_called()

    def test_single_recovery_probe_and_independent_buckets(self):
        key = ("gemini", 10, "fixture")
        self.health.fail(key, FailureSignal("quota", 2))
        self.assertEqual(self.health.begin(("gemini", 10, "other")), ("", None))
        self.now = 3
        self.assertEqual(self.health.begin(key, peek=True), ("", None))
        _, lease = self.health.begin(key)
        self.assertIsNotNone(lease)
        self.assertEqual(self.health.begin(key), ("quota", None))
        self.health.finish(lease, success=True)
        self.assertEqual(self.health.begin(key), ("", None))

    def test_status_query_spends_nothing_and_leaves_probe_available(self):
        self.health.fail(("gemini", 10, self.primary.model), FailureSignal("quota", 5))
        self.intent.return_value = SemanticIntent("query_status", "fast")
        status = self.ask("/status")
        self.assertIn("synthetic-gemini", status)
        self.assertIn("预计剩余", status)
        self.now = 6
        self.assertNotIn("synthetic-gemini", self.ask("/status"))
        self.wire.open.assert_not_called()
        self.cli.assert_not_awaited()

    def test_verified_zero_skips_cli_without_overriding_later_refresh(self):
        self.cli.return_value = "quota-restored"
        with patch.object(fallback, "confirmed_exhaustion", return_value=FailureSignal("quota", 30)):
            self.ask("额度刚用完")
            self.cli.assert_not_awaited()
        self.assertIn("quota-restored", self.ask("额度已恢复"))
        self.assertEqual(len(self.requests), 1)

    def test_removed_api_model_stops_without_downgrading(self):
        self.cli.side_effect = SubscriptionRejected(FailureSignal("quota"))
        with patch.object(fallback.api_catalog, "available", return_value=["different-model"]):
            self.assertIn("型号", self.ask("回答第一个问题", fails=True))
        self.wire.open.assert_not_called()

    def test_policy_cannot_be_reentered_via_explicit_unmetered_backup(self):
        backup = router.RouteDecision("watergate_openai", "unapproved", "low", "legacy", "saved")
        from dataclasses import replace
        route = replace(self.primary, fallbacks=(backup,))
        self.assertEqual(self.orch._build_execution_chain(route), (route,))

    def test_no_second_api_call_on_lost_response(self):
        self.cli.side_effect = SubscriptionRejected(FailureSignal("auth"))
        self.wire.open.side_effect = TimeoutError("uncertain")
        self.assertIn("已保留预估费用", self.ask("将要发出请求", fails=True))
        self.assertIn("暂停", self.ask("另一个请求", fails=True))
        self.assertEqual(self.wire.open.call_count, 1)

    def test_local_only_context_prevents_paid_transfer(self):
        self.cli.side_effect = SubscriptionRejected(FailureSignal("auth"))
        self.assertIn("留在本机", self.ask("access_token=example1\nclient_secret=example2", fails=True))
        self.wire.open.assert_not_called()
