"""Comprehensive tests for unified ContextLedger, colloquial new-topic parsing, orchestrator lifecycle, and cloud sync."""
from __future__ import annotations

import asyncio
from http.server import ThreadingHTTPServer
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import backends  # noqa: E402
from app.config import HudSettings  # noqa: E402
from app.context_ledger import ContextLedger  # noqa: E402
from app.router import parse_new_topic_intent  # noqa: E402
from core.identity import update_agent_profile  # noqa: E402
from scripts import cloud_node  # noqa: E402


class TestColloquialNewTopicIntent(unittest.TestCase):
    def test_positive_standalone_and_with_remainder(self) -> None:
        positives = [
            ("/new", True, ""),
            ("/reset", True, ""),
            ("/clear", True, ""),
            ("新话题", True, ""),
            ("重来", True, ""),
            ("重新开始", True, ""),
            ("从头开始吧", True, ""),
            ("翻篇", True, ""),
            ("另起炉灶", True, ""),
            ("开个新窗口", True, ""),
            ("帮我新建一个对话", True, ""),
            ("换个新话题吧", True, ""),
            ("聊点别的", True, ""),
            ("说点其他的", True, ""),
            ("清空上下文", True, ""),
            ("重置当前会话", True, ""),
            ("忘掉刚才那些", True, ""),
            ("前面说的都不算", True, ""),
            ("new topic", True, ""),
            ("start over", True, ""),
            ("Sir，帮我另起一个新窗口", True, ""),
            ("开个新窗口，帮我查下天气", True, "帮我查下天气"),
            ("翻篇了：把刚才那个报警关掉", True, "把刚才那个报警关掉"),
            ("新话题我想问明天几点开会", True, "我想问明天几点开会"),
            ("翻篇，说点别的，明天几度", True, "明天几度"),
            ("/new compare A and B", True, "compare A and B"),
        ]
        for txt, exp_ok, exp_rem in positives:
            with self.subTest(txt=txt):
                ok, rem = parse_new_topic_intent(txt)
                self.assertEqual(ok, exp_ok, f"failed match for: {txt}")
                self.assertEqual(rem, exp_rem, f"wrong remainder for: {txt}")

    def test_negative_guards_do_not_reset(self) -> None:
        negatives = [
            "先别新话题",
            "不要重置会话",
            "千万别重来",
            "怎么开新窗口？",
            "为什么不能重置会话",
            "刚才那个话题继续说",
            "帮我把刚才的代码重来一遍",
            "新话题为什么老是自己出现",
        ]
        for txt in negatives:
            with self.subTest(txt=txt):
                ok, _ = parse_new_topic_intent(txt)
                self.assertFalse(ok, f"false positive reset for: {txt}")


class TestContextLedgerCore(unittest.TestCase):
    def test_seed_and_delta_use_current_speaker_names(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": td, "JARVIS_TEST_MODE": "1"}):
            ledger = ContextLedger(Path(td) / "turns.db")
            try:
                ledger.append_turn(origin="local", channel="desktop", engine="unit", model="unit",
                                   user_text="question", assistant_text="answer")
                for name, owner in (("星桥", "Boss"), ("Nova", "Captain")):
                    update_agent_profile(agent_name=name, owner_title=owner, data_dir=td)
                    seed, _ = ledger.build_seed_context("desktop")
                    delta, _ = ledger.build_delta_context("mobile", "unit")
                    for transcript in (seed, delta):
                        self.assertIn(f"{owner}：question\n{name}：answer", transcript)
            finally:
                ledger.close()

    def test_persistence_across_reopen_and_cross_engine_delta(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "ledger.db"
            l1 = ContextLedger(db_path)
            s1, _ = l1.append_turn(
                origin="local",
                channel="mobile",
                engine="agy",
                model="Gemini 4 Hydrogen (Low)",
                user_text="公司WiFi为什么下不了东西",
                assistant_text="通常是深信服上网行为管理限制。",
                session_ref="conv-agy-111",
            )
            l1.save_session("mobile", "gemini", conversation_id="conv-agy-111", last_seq_seen=s1, est_context_tokens=3200)

            # Turn 2 falls back to Codex (different engine, empty session_ref)
            l1.append_turn(
                origin="local",
                channel="mobile",
                engine="codex",
                model="gpt-6.2-sol",
                user_text="那路由器虚拟IP是8848吗",
                assistant_text="不是8848，典型内网是192.168.1.x。",
                session_ref="",
            )
            # Desktop channel also had a turn
            l1.append_turn(
                origin="local",
                channel="desktop",
                engine="agy",
                model="Gemini 4 Neon (High)",
                user_text="帮我记个编号9527",
                assistant_text="好的，已记住编号9527。",
                session_ref="conv-desk-222",
            )
            l1.close()

            # Simulate HUD / PC reboot: open new ContextLedger instance
            l2 = ContextLedger(db_path)
            try:
                sess = l2.get_session("mobile", "gemini")
                self.assertEqual(sess["conversation_id"], "conv-agy-111")
                delta_txt, delta_tok = l2.build_delta_context("mobile", "gemini", current_session_ref="conv-agy-111", max_tokens=4000)
                self.assertGreater(delta_tok, 0)
                self.assertIn("不是8848，典型内网是192.168.1.x", delta_txt)
                self.assertIn("codex (gpt-6.2-sol)", delta_txt)
                self.assertIn("9527", delta_txt)

                # Reset mobile channel isolates seed/delta while preserving FTS search
                l2.mark_channel_reset("mobile")
                sess_after = l2.get_session("mobile", "gemini")
                self.assertEqual(sess_after["conversation_id"], "")
                seed_after, _ = l2.build_seed_context("mobile")
                self.assertEqual(seed_after, "")
                hits = l2.search_turns("8848")
                self.assertTrue(any("192.168.1.x" in h["assistant_text"] for h in hits))
            finally:
                l2.close()

    def test_whole_turn_seed_does_not_truncate_mid_sentence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "seed.db"
            ledger = ContextLedger(db_path)
            try:
                marker_a = "第一轮完整结尾CHECK_END_1。"
                marker_b = "第二轮完整结尾CHECK_END_2。"
                ledger.append_turn(origin="local", channel="mobile", engine="agy", model="Hydro", user_text="问题1 " + ("长文本" * 80), assistant_text="回答1 " + ("详情" * 80) + marker_a)
                ledger.append_turn(origin="local", channel="mobile", engine="agy", model="Hydro", user_text="问题2", assistant_text="回答2：" + marker_b)
                seed, _ = ledger.build_seed_context("mobile", max_recent_tokens=200)
                self.assertIn(marker_b, seed)
                self.assertNotIn("长文本", seed)
            finally:
                ledger.close()

    def test_seed_context_24h_window_and_min_turn_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "window.db"
            ledger = ContextLedger(db_path)
            try:
                now_ts = time.time()
                # Case A: 2 old turns (48h ago) + 5 fresh turns (within 1h) -> drops 48h turns, keeps 5 fresh turns
                for i in range(2):
                    ledger.append_turn(
                        origin="local",
                        channel="mobile",
                        engine="agy",
                        model="Hydro",
                        user_text=f"STALE_48H_U_{i}",
                        assistant_text=f"STALE_48H_A_{i}",
                        ts=now_ts - 48 * 3600 + i,
                    )
                for i in range(5):
                    ledger.append_turn(
                        origin="local",
                        channel="desktop",
                        engine="agy",
                        model="Neon",
                        user_text=f"FRESH_1H_U_{i}",
                        assistant_text=f"FRESH_1H_A_{i}",
                        ts=now_ts - 600 + i,
                    )
                seed_a, _ = ledger.build_seed_context("desktop")
                self.assertNotIn("STALE_48H_U_0", seed_a)
                self.assertIn("FRESH_1H_U_0", seed_a)
                self.assertIn("FRESH_1H_U_4", seed_a)

                # Case B: Only 2 fresh turns in 24h + 4 older turns -> fallback retains latest 5 turns across days
                db_path_b = Path(td) / "fallback.db"
                l_b = ContextLedger(db_path_b)
                try:
                    for i in range(4):
                        l_b.append_turn(
                            origin="local",
                            channel="mobile",
                            engine="agy",
                            model="Hydro",
                            user_text=f"CROSSDAY_OLD_{i}",
                            assistant_text=f"ANS_OLD_{i}",
                            ts=now_ts - 36 * 3600 + i,
                        )
                    for i in range(2):
                        l_b.append_turn(
                            origin="local",
                            channel="desktop",
                            engine="agy",
                            model="Sonnet",
                            user_text=f"TODAY_SHORT_{i}",
                            assistant_text=f"ANS_TODAY_{i}",
                            ts=now_ts - 120 + i,
                        )
                    seed_b, _ = l_b.build_seed_context("desktop")
                    self.assertNotIn("CROSSDAY_OLD_0", seed_b)  # 6th from end dropped
                    self.assertIn("CROSSDAY_OLD_1", seed_b)     # 5th..4th from end kept as cross-day fallback
                    self.assertIn("TODAY_SHORT_1", seed_b)
                finally:
                    l_b.close()
            finally:
                ledger.close()

    def test_four_fresh_turns_keep_the_prior_day_within_scope_and_budget(self) -> None:
        from datetime import datetime

        db = ContextLedger(Path(self.enterContext(tempfile.TemporaryDirectory())) / "day.db")
        self.addCleanup(db.close)
        earlier = time.time() - 36 * 3600
        for channel in ("desktop", "mobile"):
            db.mark_channel_reset("desktop")
            db.append_turn(origin="local", channel=channel, engine="agy", model="A",
                           user_text="prior-day limit 630", assistant_text="noted", ts=earlier)
            for i in range(4):
                db.append_turn(origin="local", channel="desktop", engine="codex", model="B",
                               user_text=f"change {i}", assistant_text="draft only")
            seed, _ = db.session_handoff("desktop", "gemini", None)
            self.assertEqual("630" in seed, channel == "desktop")
            self.assertEqual(datetime.fromtimestamp(earlier).strftime("%Y-%m-%d") in seed, channel == "desktop")
            self.assertEqual(seed.count("draft only"), 4)
            self.assertNotIn("630", db.build_seed_context("desktop", max_recent_tokens=1, resume_adjacent=True)[0])
            self.assertNotIn("630", db.build_seed_context("desktop", max_turns=4, resume_adjacent=True)[0])
            self.assertNotIn("630", db.build_seed_context("desktop", channel_only=True, resume_adjacent=True)[0])
            self.assertNotIn("draft only", db.build_seed_context("mobile", channel_only=True)[0])
            for i in range(10):
                db.append_turn(origin="local", channel="desktop", engine="agy", model="A",
                               user_text=f"more changes {i}", assistant_text="still a draft")
            plain, cost = db.build_seed_context("desktop")
            self.assertNotIn("630", plain)
            self.assertEqual(db.build_seed_context("desktop", max_recent_tokens=cost, resume_adjacent=True)[0], plain)
            longer, _ = db.build_seed_context("desktop", resume_adjacent=True)
            self.assertEqual("630" in longer, channel == "desktop")
            db.mark_channel_reset("desktop")
            self.assertEqual(db.build_seed_context("desktop", resume_adjacent=True), ("", 0))

        for hours in (72, 9, 8, 7, 6):
            db.append_turn(origin="local", channel="desktop", engine="agy", model="A",
                           user_text=f"old-{hours}", assistant_text="noted", ts=time.time() - hours * 3600)
        self.assertNotIn("old-72", db.session_handoff("desktop", "gemini", None)[0])

    def test_auto_isolates_default_ledger_in_test_runtime(self) -> None:
        from app.context_ledger import DEFAULT_LEDGER_PATH

        l_auto = ContextLedger()
        orch_auto = backends.SessionOrchestrator(settings=HudSettings(), startup_dream_delay_sec=3600.0)
        try:
            self.assertNotEqual(l_auto.db_path.resolve(), DEFAULT_LEDGER_PATH.resolve())
            self.assertNotEqual(orch_auto._ledger_path.resolve(), DEFAULT_LEDGER_PATH.resolve())
        finally:
            l_auto.close()
            orch_auto.shutdown()


class TestOrchestratorSessionLifecycle(unittest.TestCase):
    def test_exceeds_10_turns_and_idle_park_preserves_conversation_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "orch.db"
            maint_file = td_path / ".deferred.json"
            asked: list[tuple[str | None, str]] = []

            async def _fake_run_agy(cmd, stdin_bytes, **kw):
                conv_arg = None
                if "--conversation" in cmd:
                    conv_arg = cmd[cmd.index("--conversation") + 1]
                asked.append((conv_arg, stdin_bytes.decode("utf-8", errors="replace")))
                if len(asked) in (1, 6):
                    # The desktop reply lands while the phone is still generating.
                    orch._ensure_ledger().append_turn(
                        origin="local", channel="desktop", engine="codex", model="B",
                        user_text=f"ConcurrentEdit{len(asked)}", assistant_text="new constraint",
                    )
                return 0, json.dumps({"response": "收到Sir", "conversation_id": "persisted-conv-99"}), ""

            with (
                mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "run_memory_guard", return_value={"alerts": []}),
                mock.patch.object(backends, "_find_agy_exe", return_value="agy.exe"),
                mock.patch.object(backends, "run_agy_async", side_effect=_fake_run_agy),
                # Mobile has its own AUTO preference. Supply a CLI-only catalog so
                # a local login or API key cannot decide whether this test runs.
                mock.patch("app.router.resolve_auto_default_slots", return_value={
                    slot: {"primary": {"provider_id": "agy", "model": "Gemini Fixture (Medium)"}}
                    for slot in ("fast", "research", "research_deep", "workload", "apex")
                }),
                mock.patch.object(backends, "_find_codex_cmd", return_value=None),
                mock.patch("app.runners.compute_scope_skill_index_hash", return_value="fixture-skill-index"),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            ):
                orch = backends.SessionOrchestrator(
                    settings=HudSettings(mode="gemini", idle_timeout_sec=3600, max_turns_per_session=0, soft_context_tokens=500_000),
                    deferred_maint_file=maint_file,
                    ledger_path=db_path,
                    enable_cloud_sync=False,
                    startup_dream_delay_sec=3600.0,
                )
                try:
                    for i in range(12):
                        done = threading.Event()
                        errs: list[str] = []
                        orch.submit(f"第{i + 1}句聊天", lambda _: done.set(), lambda e: (errs.append(e), done.set()), channel="mobile")
                        self.assertTrue(done.wait(timeout=5.0))
                        self.assertEqual(errs, [])

                    # Should keep same conversation_id across all turns >= 2 (no 10-turn kill!)
                    self.assertIsNone(asked[0][0])
                    for i in range(1, 12):
                        self.assertEqual(asked[i][0], "persisted-conv-99")
                    for i in (1, 6):
                        self.assertIn(f"ConcurrentEdit{i}", asked[i][1])
                        self.assertNotIn(f"ConcurrentEdit{i}", asked[i + 1][1])

                    # Now park channel due to idle timeout -> is_alive becomes False, YET SQLite pointer remains!
                    ch = orch._channels["mobile"]
                    fut = asyncio.run_coroutine_threadsafe(orch._park_channel(ch, "idle test", sweep_done=False), orch._loop)
                    fut.result(timeout=5.0)
                    self.assertFalse(ch.any_alive())
                    self.assertEqual(orch._ensure_ledger().get_session("mobile", "gemini")["conversation_id"], "persisted-conv-99")

                    # Colloquial reset with inline prompt: resets conversation_id and runs remainder!
                    done_r = threading.Event()
                    orch.submit("开个新窗口，帮我查下天气", lambda _: done_r.set(), lambda e: done_r.set(), channel="mobile")
                    self.assertTrue(done_r.wait(timeout=5.0))
                    # Because mark_channel_reset cleared old conversation_id, next agy call started fresh (conv=None) with remainder
                    self.assertIsNone(asked[-1][0])
                    self.assertIn("帮我查下天气", asked[-1][1])
                finally:
                    orch.shutdown()

    def test_plaintext_context_sync_requires_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cache_f = td_path / ".cloud_cache.json"
            ecs_f = td_path / ".cloud_turns.json"
            db_path = td_path / "sync.db"

            ledger = ContextLedger(db_path)
            ledger.append_turn(
                origin="local",
                channel="mobile",
                engine="agy",
                model="Gemini 4 Neon",
                user_text="本地讨论了系统架构设计文档第三节",
                assistant_text="已整理第三节设计说明。",
            )
            ledger.save_working_memory("当前正在修改系统架构设计文档第三节。", covered_until_seq=1)

            with mock.patch.object(cloud_node, "_primary_vault", return_value=None):
                handler_cls = cloud_node.make_cloud_handler("sync-tok", cloud_node._RateGuard())
                srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                port = srv.server_address[1]
                t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
                t_srv.start()
                try:
                    import urllib.request

                    snap = ledger.export_cloud_snapshot()
                    snap["pull_since_ts"] = 0.0
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/context/sync",
                        data=json.dumps(snap, ensure_ascii=False).encode("utf-8"),
                        headers={"Authorization": "Bearer sync-tok", "Content-Type": "application/json"},
                        method="POST",
                    )
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with self.assertRaises(urllib.error.HTTPError) as denied:
                        opener.open(req, timeout=5.0)
                    with denied.exception as response:
                        self.assertEqual(response.status, 426)
                        self.assertIn("v2", json.loads(response.read())["error"])
                    self.assertFalse(cache_f.exists())
                finally:
                    srv.shutdown()
                    srv.server_close()
                    ledger.close()


if __name__ == "__main__":
    unittest.main()
