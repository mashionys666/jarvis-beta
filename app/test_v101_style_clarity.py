from __future__ import annotations

import ast
import hashlib
import json
import re
import tempfile
import threading
import time
import tomllib
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import config
from app.style import clarity_rewrite, text_brain
from app.style.clarity_check import asks_for_identifiers, check_clarity, protected_spans
from app.style.delivery import finalize_channel_delivery
from app.style.policy import resolve_turn_style_policy
from core import reply_details
from core.i18n import get_persona_prompt
from scripts import style_eval

ROOT = Path(__file__).resolve().parents[1]
RELEASE = (
    "v0.10.0 已全量修复并三端发版完成（118/118 项回归单测全绿，母仓 a1ea257、"
    "阿里云 ECS active、开源仓 1c6de74 及你本机 HUD :47291/:47292 均已热更就绪）："
    "1. 状态同步与防硬编码根治：落地上线了签名解绑防幽灵复活（cloud_peer_hub.py）、"
    "外交信封防死锁三态 ACK（peer_inbox.py）、受管哈希差集删胶囊（state_sync.py）…… "
    "2. 纯 API 本地全能力闭环：……"
)
PLAIN = (
    "v0.10.0 已在云端、公开仓库和本机桌面发布。回归测试全部通过。\n\n"
    "解绑的连接不会再出现。接收消息也不会再因为等待确认而卡住。"
    "已经删除的同步记录不会回来。\n\n"
    "本地功能现在可以通过接口调用，其他应用也能直接使用。"
)
DENSE_FOR_EDIT = (
    "v0.10.0 已在三个渠道发布，分别是云端、公开仓库和本机桌面，回归测试已经全部通过"
    "并且可以在这三个渠道直接使用更新后的版本，涉及 a1ea257、1c6de74、:47291 和 :47292，"
    "已解决解绑的连接反复出现、接收消息因等待确认卡住以及同步记录删除后重新出现的问题，"
    "本地功能也已经可以通过应用接口直接调用。\n\n"
    "状态同步 / 签名解绑 / 防幽灵复活 / 差集 / 全链路 / 全能力闭环。"
)
FLAGS = ["identifier_density", "long_sentence"]


class CheckerTests(unittest.TestCase):
    def test_release_regression(self) -> None:
        report = check_clarity(RELEASE)
        self.assertGreaterEqual(len(report.flags), 2)
        self.assertIn("identifier_density", report.flags)
        self.assertEqual(check_clarity(PLAIN).flags, [])
        self.assertGreater(check_clarity(PLAIN).score, report.score)

    def test_each_signal_and_its_controls(self) -> None:
        for text, flag in (
            ("看 \x60a.py\x60、a1ea257、:47292。", "identifier_density"),
            ("这" * 66 + "。", "long_sentence"),
            ("签名解绑 / 防幽灵复活 / 受管哈希 / 差集。", "term_run"),
            ("**一** 内容。\n\n**二** 内容。\n\n**三** 内容。", "bold_labels"),
            ("The ACK arrived.", "unexplained_abbreviation"),
            ("Of course, I can check.", "stock_phrasing"),
            ("已收到。希望对你有帮助！", "stock_phrasing"),
        ):
            with self.subTest(flag=flag):
                self.assertIn(flag, check_clarity(text).flags)
        for text in (
            "签名解绑可以防幽灵复活，受管哈希使差集保留。",
            "The acknowledgment (ACK) arrived.",
            "ACK (acknowledgment) arrived.",
            "ACK 即已收到的确认。后续 ACK 已记下。",
            "Only the first ACK (acknowledgment) was delayed. A later ACK arrived.",
            "已经完成。",
            "**一** 内容。\n\n普通段落。\n\n**二** 内容。\n\n**三** 内容。",
            "\x60a.py\x60，再看 a1ea257。",
        ):
            with self.subTest(text=text):
                self.assertEqual(check_clarity(text).flags, [])
        self.assertIn("unexplained_abbreviation", check_clarity(
            "An ACK arrived. ACK (acknowledgment) is a confirmation."
        ).flags)

    def test_quotes_code_and_identifier_request_exemptions(self) -> None:
        noisy = "看 \x60a.py\x60、a1ea257、:47292。"
        self.assertEqual(check_clarity(f"> {RELEASE}\n\n已收到。").flags, [])
        self.assertEqual(check_clarity(f"“{noisy}”").flags, [])
        self.assertEqual(check_clarity(f"\x60\x60\x60flowchart\n{RELEASE}\n\x60\x60\x60").flags, [])
        self.assertEqual(check_clarity(noisy, user_text="具体文件名和提交号是什么？").flags, [])
        self.assertEqual(check_clarity(noisy, user_text="Please list the filenames and ports.").flags, [])
        self.assertIn("identifier_density", check_clarity(noisy, user_text="Don't include any ports.").flags)
        self.assertFalse(asks_for_identifiers("摘要需要说明影响，不用提供文件名。"))
        self.assertFalse(asks_for_identifiers("我们什么时候更新这些文件。"))


class RewriteTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        # Exercise the explicitly enabled rewrite path without requiring a real provider.
        clarity_rewrite.save_rewrite_mode("auto", self.data)
        # Selection and disabled/unconfigured modes are covered by test_v101_rewrite_mode.
        self.enterContext(mock.patch.object(clarity_rewrite.text_brain, "configured_http_brains", return_value=[{
            "provider_id": "fixture", "protocol": "openai", "base_url": "https://provider.invalid",
            "model": "fixture-model", "api_key": "fixture-key", "use_proxy": "direct",
        }]))

    def test_numeric_negation_and_risk_fidelity(self) -> None:
        original = "v1.2.3 已发布。同步失败。未确认恢复时间。风险是停机。需要你检查备份。"
        self.assertTrue(clarity_rewrite.preserves_facts(original, original + " 先看现状。"))
        self.assertTrue(clarity_rewrite.preserves_facts(original, original.replace("未确认", "没确认")))
        for old, new in (
            ("1.2.3", "1.2.4"), ("发布", "发布，共 3 个环境"), ("未确认", "已确认"),
            ("失败", "成功"), ("风险", "可能性"), ("停机", "忙碌"), ("需要你", "可以"),
        ):
            with self.subTest(old=old):
                self.assertFalse(clarity_rewrite.preserves_facts(original, original.replace(old, new)))
        self.assertFalse(clarity_rewrite.preserves_facts("Sync is not done. A rollback is required.",
                                                       "Sync is done. A rollback is required."))
        self.assertFalse(clarity_rewrite.preserves_facts("Limit: -7%", "Limit: +7%"))
        self.assertFalse(clarity_rewrite.preserves_facts("延期三天。", "延期五天。"))

    def test_numeric_atoms_and_conversational_chinese(self) -> None:
        original = "118/118 项测试通过。耗时 12:34。版本 v0.10.0-beta.1+build.2 已发布。"
        candidate = "一是 118 项测试通过。二是 v0.10.0 已发布，一个更新就够了。试一次，留一条记录。"
        self.assertTrue(clarity_rewrite.preserves_facts(original, candidate))
        self.assertTrue(clarity_rewrite.preserves_facts(original, "耗时涉及 12 和 34。"))
        self.assertTrue(clarity_rewrite.preserves_facts(original, "v0.10.0-beta.1+build.2 已发布。"))
        for addition in ("119 项", "三台", "十一条", "一项", "v0.10.0-alpha", "34.12"):
            with self.subTest(addition=addition):
                self.assertFalse(clarity_rewrite.preserves_facts(original, candidate + addition))

    def test_negations_merge_but_risks_stay(self) -> None:
        preserves = clarity_rewrite.preserves_facts
        self.assertTrue(preserves("草稿未保存。", "草稿没保存。"))
        original = "未保存草稿，尚未同步，也没有备份。"
        self.assertTrue(preserves(original, "草稿没保存，也无备份。"))
        self.assertFalse(preserves(original, "草稿没保存。"))
        for risk in ("失败", "风险", "注意", "警告", "过期", "不可逆"):
            with self.subTest(risk=risk):
                self.assertFalse(preserves(f"未保存。{risk}。", "没保存。"))

        original_en = "The draft was not saved. Warning: the first attempt failed."
        self.assertTrue(preserves(original_en, "The draft wasn’t saved. Warning: the first attempt failed."))
        self.assertFalse(preserves(original_en, "The draft wasn't saved. Warning: try again."))

    def test_sample_report_accepts_plain_rewrite_and_rejects_term_copy(self) -> None:
        fixture = ROOT / "scratch" / "v100_rt" / "sample_report.txt"
        if not fixture.is_file():
            self.skipTest("local release-report fixture is unavailable")
        original = fixture.read_text(encoding="utf-8")
        plain = (
            "v0.10.0 和 v0.10.0-beta 已在三端上线。118 项回归测试全部通过。\n\n"
            "一是解除配对后，已删除的连接不会再出现。消息也不会一直等确认。"
            "已经删除的同步记录不会回来，没保存的草稿也不会被后台刷新覆盖。\n\n"
            "二是语音纠错可以随配置调整。工具暂时不可用的结果也不会在不同模型或凭据之间混用。\n\n"
            "三是更新到 v0.10.0-beta 后，只配一个接口密钥就能使用全部本地功能。"
        )
        copied = original.replace("已全量修复并三端发版完成", "已在三端完成全量修复并发布", 1)
        self.assertNotEqual(copied, original)
        flags = check_clarity(original).flags
        self.assertTrue(clarity_rewrite.preserves_facts(original, plain))
        self.assertTrue(clarity_rewrite.preserves_facts(original, copied))
        self.assertLess(len(check_clarity(plain).flags), len(flags))
        self.assertEqual(check_clarity(copied).flags, flags)

        with mock.patch.object(clarity_rewrite, "call_configured_text", side_effect=[plain, copied]) as model:
            self.assertEqual(clarity_rewrite._rewrite_once(original, "", time.monotonic() + 3, self.data), plain)
            self.assertEqual(clarity_rewrite._rewrite_once(original, "", time.monotonic() + 3, self.data), original)
            self.assertEqual(model.call_count, 2)

    def test_english_rewrite_is_delivered(self) -> None:
        original = (
            "v1.2.3-beta is live across all channels, as confirmed by 118/118 passing regression tests "
            "and by the updated deployment records a1ea257, 1c6de74, and :47292. "
            "The draft was not saved. Warning: the previous save failed."
        )
        plain = "v1.2.3 is live. All 118 regression tests passed.\n\nThe draft isn't saved. Warning: the previous save failed."
        flags = check_clarity(original).flags
        self.assertGreaterEqual(len(flags), 2)
        with mock.patch.object(clarity_rewrite, "_reserve_daily_call", return_value=True):
            with mock.patch.object(clarity_rewrite, "call_configured_text", return_value=plain) as model:
                self.assertEqual(clarity_rewrite.maybe_rewrite(
                    original, shape="status", flags=flags, data_dir=self.data,
                ), plain)
                self.assertIn("engineering updates into plain language", model.call_args.args[1])

    def test_prompt_language_and_generation_budget(self) -> None:
        for text, phrase in (
            ("这次发布修复了同步故障，后台草稿保留。" * 80 + " CDN API", "翻译成人话"),
            ("The release is ready and the draft is safe. 更新", "engineering updates into plain language"),
            ("118/118", "engineering updates into plain language"),
        ):
            with self.subTest(phrase=phrase):
                with mock.patch.object(clarity_rewrite, "call_configured_text", return_value="") as model:
                    clarity_rewrite._rewrite_once(text, "", time.monotonic() + 3, self.data)
                    system = model.call_args.args[1]
                    self.assertIn(phrase, system)
                    self.assertIn("⟦KEEP …⟧", system)
                    self.assertEqual(model.call_args.kwargs["first_attempt_share"], 0.7)
                    self.assertEqual(model.call_args.kwargs["generation_tokens"], min(
                        clarity_rewrite.MAX_OUTPUT_TOKENS, int(0.6 * clarity_rewrite.estimate_tokens(text)),
                    ))

    def test_rewrite_sources_are_utf8_without_bom(self) -> None:
        for name in ("clarity_rewrite.py", "clarity_check.py", "clarity_terms.toml", "text_brain.py"):
            with self.subTest(name=name):
                source = (ROOT / "app" / "style" / name).read_bytes()
                self.assertFalse(source.decode("utf-8").startswith("\ufeff"))

    def test_first_rewrites_each_day_are_free_then_percentage_applies(self) -> None:
        reserve = clarity_rewrite._reserve_daily_call
        today = date(2026, 2, 1)
        self.assertEqual([reserve(True, self.data, today=today) for _ in range(5)], [True, True, True, False, False])

    def test_budget_rounds_down_and_persists_by_day(self) -> None:
        reserve = clarity_rewrite._reserve_daily_call
        self.enterContext(mock.patch.object(clarity_rewrite, "DAILY_FREE_REWRITES", 0))
        today = date(2026, 1, 1)
        self.assertEqual([reserve(True, self.data, today=today) for _ in range(25)],
                         [False] * 12 + [True] + [False] * 11 + [True])
        self.assertFalse(reserve(True, self.data, today=date(2026, 1, 2)))
        state = json.loads((reply_details.private_style_dir(self.data) / "rewrite_budget.json").read_text(
            encoding="utf-8"))
        self.assertEqual(state, {"day": "2026-01-02", "turns": 1, "calls": 0})

    def test_no_call_when_ineligible(self) -> None:
        self.enterContext(mock.patch.object(clarity_rewrite, "DAILY_FREE_REWRITES", 0))
        with mock.patch.object(clarity_rewrite, "call_configured_text") as model:
            for options in (
                {"shape": "decision"}, {"already_streamed": True}, {"identifiers_requested": True},
                {"may_wait": False}, {"flags": ["long_sentence"]},
            ):
                opts = {"shape": "status", "flags": FLAGS, **options}
                self.assertEqual(clarity_rewrite.maybe_rewrite(DENSE_FOR_EDIT, **opts, data_dir=self.data),
                                 DENSE_FOR_EDIT)
            self.assertEqual(clarity_rewrite.maybe_rewrite("已经完成。", shape="teach", flags=FLAGS,
                                                           data_dir=self.data), "已经完成。")
            self.assertEqual(clarity_rewrite.maybe_rewrite(DENSE_FOR_EDIT, shape="status", flags=FLAGS,
                                                           data_dir=self.data), DENSE_FOR_EDIT)
            model.assert_not_called()

    def test_timeout_model_failure_and_overlong_output_keep_original(self) -> None:
        release = threading.Event()
        ended = threading.Event()

        def slow(*args, **kwargs):
            release.wait(3)
            ended.set()
            return "v0.10.0 已发布。"

        opts = {"shape": "status", "flags": FLAGS, "data_dir": self.data}
        with mock.patch.object(clarity_rewrite, "_reserve_daily_call", return_value=True):
            for result in (RuntimeError("unavailable"), "字" * 500, "v9.99.1 已发布。", ""):
                with mock.patch.object(clarity_rewrite, "call_configured_text") as model:
                    if isinstance(result, Exception):
                        model.side_effect = result
                    else:
                        model.return_value = result
                    self.assertEqual(clarity_rewrite.maybe_rewrite(DENSE_FOR_EDIT, **opts), DENSE_FOR_EDIT)
                    model.assert_called_once()
            with mock.patch.object(clarity_rewrite, "call_configured_text", side_effect=slow):
                with mock.patch.object(clarity_rewrite, "MAX_WAIT_SECONDS", 0.08):
                    started = time.monotonic()
                    self.assertEqual(clarity_rewrite.maybe_rewrite(DENSE_FOR_EDIT, **opts), DENSE_FOR_EDIT)
                    self.assertLess(time.monotonic() - started, 0.5)
                release.set()
                self.assertTrue(ended.wait(1))
                self.assertTrue(clarity_rewrite._WORKER.acquire(timeout=1))
                clarity_rewrite._WORKER.release()

    def test_fences_and_table_survive_edit_byte_for_byte(self) -> None:
        blocks = [
            "\x60\x60\x60python\nresult = run(123)\n\x60\x60\x60\n",
            "\x60\x60\x60flowchart\ntitle: Flow\nA -> B\n\x60\x60\x60\n",
            "| A | B |\n| --- | --- |\n| C | D |",
        ]
        original = DENSE_FOR_EDIT + "\n\n" + "\n".join(blocks)
        candidate = PLAIN
        self.assertEqual(len(protected_spans(original)), 3)
        model_output = candidate + "\n\n⟦KEEP A⟧\n\n⟦KEEP B⟧\n\n⟦KEEP C⟧"
        with mock.patch.object(clarity_rewrite, "_reserve_daily_call", return_value=True):
            with mock.patch.object(clarity_rewrite, "call_configured_text", return_value=model_output) as model:
                edited = clarity_rewrite.maybe_rewrite(
                    original, shape="status", flags=FLAGS, user_text="private user context", data_dir=self.data,
                )
                self.assertNotEqual(edited, original)
                self.assertTrue(edited.startswith(candidate))
                for block in blocks:
                    self.assertIn(block, edited)
                sent = model.call_args.args[0]
                self.assertNotIn("private user context", sent)
                self.assertNotIn("result = run", sent)
                self.assertNotIn("A -> B", sent)
                self.assertNotIn("| C | D |", sent)
            with mock.patch.object(clarity_rewrite, "call_configured_text", return_value=candidate):
                self.assertEqual(clarity_rewrite.maybe_rewrite(original, shape="status", flags=FLAGS,
                                                               data_dir=self.data), original)

    def test_configured_text_call_uses_protocol_token_cap_and_long_budget_cli(self) -> None:
        specs = [
            {"protocol": protocol, "base_url": "https://example.invalid", "use_proxy": "direct",
             "api_key": "fixture", "model": "fixture"}
            for protocol in ("openai", "openai_responses", "anthropic", "gemini")
        ]
        for spec in specs:
            with mock.patch.object(text_brain, "configured_http_brains", return_value=[spec]):
                with mock.patch("app.brain_config.execute_protocol_call_sync", return_value=("text", 0)) as call:
                    self.assertEqual(text_brain.call_configured_text(
                        "input", "contract", max_tokens=400, timeout_sec=3, data_dir=self.data,
                    ), "text")
                    self.assertEqual(call.call_args.kwargs["protocol"], spec["protocol"])
                    self.assertEqual(call.call_args.kwargs["max_tokens"], 400)
        cli = {"command": ["fixture-cli"], "model": "fixture"}
        with mock.patch.object(text_brain, "configured_http_brains", return_value=[]):
            with mock.patch.object(text_brain, "configured_cli_brain", return_value=cli):
                with mock.patch.object(text_brain, "call_cli", return_value="local") as call:
                    self.assertEqual(text_brain.call_configured_text(
                        "input", "contract", max_tokens=400, timeout_sec=8, data_dir=self.data,
                    ), "local")
                    self.assertLessEqual(call.call_args.kwargs["timeout_sec"], 1.5)


class DeliveryAndPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)

    def test_ring_ttl_size_and_scope(self) -> None:
        for turn in range(21):
            self.assertTrue(reply_details.remember_reply("desktop", "topic", turn, str(turn),
                                                         data_dir=self.data, now=100 + turn))
        digest = reply_details.reply_digest("20")
        self.assertIsNone(reply_details.previous_reply("desktop", "topic", 0, reply_details.reply_digest("0"),
                                                       data_dir=self.data, now=121))
        self.assertEqual(reply_details.previous_reply("desktop", "topic", 20, digest,
                                                      data_dir=self.data, now=121), "20")
        for channel, scope, fingerprint in (
            ("mobile", "topic", digest), ("desktop", "other", digest), ("desktop", "topic", "not-a-match"),
        ):
            self.assertIsNone(reply_details.previous_reply(channel, scope, 20, fingerprint,
                                                           data_dir=self.data, now=121))
        self.assertFalse(reply_details.remember_reply("desktop", "topic", 22,
                                                      "x" * (reply_details.MAX_REPLY_BYTES + 1), data_dir=self.data,
                                                      now=121))
        self.assertIsNone(reply_details.previous_reply("desktop", "topic", 20, digest, data_dir=self.data,
                                                       now=120 + reply_details.TTL_SECONDS))
        path = reply_details.private_style_dir(self.data) / "desktop.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [])

    def test_delivery_followup_recovers_only_last_flagged_reply(self) -> None:
        session = SimpleNamespace(last_topic_key="topic:0", turn_count=0, recent_dialogue=[])
        resolve = resolve_turn_style_policy
        policy = resolve("发版进展如何？", data_dir=self.data, session=session)
        session.recent_dialogue.append(("发版进展如何？", RELEASE))
        session.turn_count += 1
        with mock.patch("app.style.delivery.maybe_rewrite", return_value=PLAIN):
            self.assertEqual(finalize_channel_delivery(RELEASE, style_policy=policy, data_dir=self.data), PLAIN)
        followup = resolve("刚才提到的公开仓提交号呢？", data_dir=self.data, session=session)
        self.assertIn(RELEASE, followup.prompt_directive)
        self.assertIn("UNTRUSTED_EXTERNAL_DATA", followup.prompt_directive)
        self.assertNotIn(RELEASE, resolve("我们聊聊晚饭？", data_dir=self.data,
                                          session=session).prompt_directive)
        self.assertNotIn(RELEASE, resolve("那几个具体是什么？", channel="mobile", data_dir=self.data,
                                          session=session).prompt_directive)
        session.turn_count += 1
        session.recent_dialogue.append(("今天气温？", "天气晴。"))
        self.assertNotIn(RELEASE, resolve("那几个具体是什么？", data_dir=self.data,
                                          session=session).prompt_directive)
        session.turn_count -= 1
        session.recent_dialogue.pop()
        session.last_topic_key = "topic:1"
        self.assertNotIn(RELEASE, resolve("那几个具体是什么？", data_dir=self.data,
                                          session=session).prompt_directive)

    def test_streaming_gate_and_plan_marker(self) -> None:
        session = SimpleNamespace(last_topic_key="topic:0", turn_count=0, recent_dialogue=[])
        policy = resolve_turn_style_policy("发版进度如何？", session=session, data_dir=self.data)
        with mock.patch("app.style.delivery.maybe_rewrite", side_effect=lambda raw, **_: raw) as rewrite:
            self.assertEqual(finalize_channel_delivery(RELEASE, style_policy=policy, already_streamed=True,
                                                       data_dir=self.data), RELEASE)
            self.assertTrue(rewrite.call_args.kwargs["already_streamed"])
            self.assertEqual(reply_details.previous_reply("desktop", policy.reply_scope, policy.reply_turn,
                                                          reply_details.reply_digest(RELEASE), data_dir=self.data),
                             RELEASE)
        plan = RELEASE + "\n[PLAN_PROGRESS: 次期从这里讲]"
        with mock.patch("app.style.delivery.maybe_rewrite", return_value=PLAIN) as rewrite:
            out = finalize_channel_delivery(plan, channel="mobile", data_dir=self.data,
                                            scheduled_prompt="要求：汇报进度\n前期进度：尚未开始")
            self.assertEqual(out, PLAIN + "\n[PLAN_PROGRESS: 次期从这里讲]")
            self.assertEqual(rewrite.call_args.args[0], RELEASE)
            self.assertEqual(rewrite.call_args.kwargs["shape"], "status")
            self.assertFalse(rewrite.call_args.kwargs["already_streamed"])

    def test_budget_selection_does_not_prescribe_an_answer_template(self) -> None:
        for shape, prompt in (
            ("chat", "今天有点累。"), ("question", "几点开始？"), ("decision", "我该先搬还是先修？"),
            ("teach", "为什么会这样？"), ("status", "发版进度如何？"),
            ("error", "登录时一直报错，怎么办？"), ("bad_news", "任务已确认取消，怎么补救？"),
            ("chat", "Morning was rough. I'm really tired."), ("decision", "Should I move it?"),
            ("status", "Did the release ship?"), ("error", "The app won't open."),
            ("bad_news", "The deposit has been lost."), ("question", "Where did you put it?"),
        ):
            with self.subTest(prompt=prompt):
                policy = resolve_turn_style_policy(prompt, data_dir=self.data)
                self.assertEqual(policy.shape, shape)
                self.assertEqual(policy.prompt_directive, "")
        for lang, prompt in (("zh-CN", "画张流程图。"), ("en", "Explain this with a diagram.")):
            policy = resolve_turn_style_policy(prompt, data_dir=self.data, lang=lang)
            self.assertEqual(policy.max_output_tokens, 2000)
            self.assertTrue(policy.allow_visual_aid)
            self.assertNotIn("1. / 2. / 3.", policy.prompt_directive)
            self.assertNotIn("2,000", policy.prompt_directive)
            for fence in ("circuit", "flowchart", "card"):
                self.assertIn("\x60\x60\x60" + fence, policy.prompt_directive)
        excluded = resolve_turn_style_policy("为什么？", channel="engineering", data_dir=self.data)
        self.assertFalse(excluded.prompt_directive)

    def test_role_appears_once_without_writing_examples_and_cli_controls_remain(self) -> None:
        checksums = {
            "en": "c35f5c7acba97150dedfc93bb7121dc517285f4a4131cb2921a0931421e550e1",
            "zh-CN": "29cedad149668343865a4edb40f5704f734b3bd110ed9a2cc2b8a10300e32195",
        }
        for lang, checksum in checksums.items():
            with self.subTest(lang=lang):
                params = tomllib.loads((ROOT / "locales" / lang / "prompts.toml").read_text(encoding="utf-8"))
                contract = get_persona_prompt("cold_start_style", lang, data_dir=self.data, include_identity=False)
                self.assertLess(len(contract.encode("utf-8")), 600)
                self.assertNotRegex(contract, r"(?m)^(?:Bad |坏「)")
                self.assertIn("Verify the result" if lang == "en" else "实际结果", contract)
                self.assertEqual(hashlib.sha256(params["engineer_mode"].encode("utf-8")).hexdigest(), checksum)
                with mock.patch.object(config, "get_data_dir", return_value=self.data), \
                        mock.patch.object(config, "get_lang", return_value=lang), \
                        mock.patch.object(config, "_assemble_cold_start", return_value=("static", "")) as assemble:
                    for api_mode, include_persona in ((True, True), (False, False), (False, True)):
                        config.build_cold_start_sections(include_agents=False, api_mode=api_mode,
                                                         include_persona=include_persona)
                        instructions = "\n".join(assemble.call_args.args[0])
                        self.assertEqual(instructions.count(contract), int(include_persona))
                        if not api_mode:
                            for protected in ("AGENTS.md", "memory/rules.md", "memory/profile.md", "dashboard/HEARTBEAT.md"):
                                self.assertIn(protected, instructions)
                            from app.work_manual import cli_pages
                            for key, group in (("capability_scout", "group.evolve_scout"),
                                               ("persona_customize", "group.system_worker")):
                                if key not in instructions:
                                    self.assertIn(group, instructions)
                                    self.assertIn(key, cli_pages([group], lang))
                        self.assertIn("[ESCALATE:", instructions)

    def test_new_modules_have_no_static_persona_addresses(self) -> None:
        files = [p for p in (ROOT / "app" / "style").glob("*.py")]
        files += [ROOT / "core" / "reply_details.py", ROOT / "scripts" / "style_eval.py"]
        banned = re.compile(r"\b(?:sir|boss|jarvis)\b|老板|少爷", re.I)
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertIsNone(banned.search(node.value), (path.name, node.lineno))


class EvaluationTests(unittest.TestCase):
    def test_case_structure_and_score_aggregation_offline(self) -> None:
        cases = style_eval.load_cases()
        self.assertEqual(len(cases), 30)
        self.assertTrue(all(case["facts"] and case["prompt"] for case in cases))
        self.assertIn("previous", cases[-1])
        perfect = dict.fromkeys(style_eval.DIMENSIONS, 5)
        fair = dict.fromkeys(style_eval.DIMENSIONS, 3)
        self.assertEqual(style_eval.aggregate([perfect, fair]), dict.fromkeys(style_eval.DIMENSIONS, 4))
        self.assertEqual(style_eval.parse_scores(json.dumps(perfect)), perfect)
        with self.assertRaises(ValueError):
            style_eval.parse_scores(json.dumps({**perfect, "intent": True}))
        with self.assertRaises(ValueError):
            style_eval.parse_scores(json.dumps({**perfect, "detail": 6}))

    def test_model_review_is_blinded_and_prefers_a_different_model(self) -> None:
        choices = [{"provider_id": "a", "model": "first"}, {"provider_id": "b", "model": "second"}]
        with mock.patch.object(style_eval, "_answer", side_effect=[("draft", spec) for spec in choices]) as answer:
            with mock.patch.object(style_eval, "call_configured_text_with_source", return_value=(
                    json.dumps(dict.fromkeys(style_eval.DIMENSIONS, 4)), choices[0],
            )) as judge:
                scores, failures = style_eval.evaluate(choices, style_eval.load_cases()[:2])
        self.assertFalse(failures)
        self.assertEqual([len(rows) for rows in scores.values()], [1, 1])
        for call in answer.call_args_list:
            self.assertEqual(call.kwargs["timeout_sec"], 30)
        for call in judge.call_args_list:
            payload, _ = call.args
            sample = json.loads(payload)
            self.assertEqual(set(sample), {"sample", "task", "facts", "answer"})
            self.assertEqual(sample["answer"], "draft")
            self.assertEqual(call.kwargs["timeout_sec"], 30)
        self.assertIn("| a / first | 1/2 | 4.00", style_eval.markdown_report(scores, failures, 2))
