"""Comprehensive unit tests for hybrid MemoryTreeEngine, natural Chinese date drill-down, rollup, and guard/index integration."""

from __future__ import annotations

from datetime import date
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import memory_tree  # noqa: E402
from app.memory_tree import (  # noqa: E402
    DEFAULT_DRAWERS_DIR,
    DEFAULT_TREE_DB_PATH,
    RAM_POINTER_MAX_LINES,
    SUMMARY_MAX_LINES,
    MemoryTreeEngine,
    _is_test_runtime,
    main as memory_tree_cli_main,
    normalize_drawer_name,
    record_entry,
    query_drawer,
    compact_and_rollup,
    render_ram_pointer_block,
    reset_default_engine_for_tests,
    resolve_date_range,
    resolve_event_date,
)
from scripts import memory_guard, memory_index  # noqa: E402


class TestMemoryTreeCore(unittest.TestCase):
    def setUp(self) -> None:
        reset_default_engine_for_tests()
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="jarvis_ut_memtree_"))
        self.db_path = self.tmp_dir / "memory_tree.db"
        self.drawers_dir = self.tmp_dir / "drawers"
        self.engine = MemoryTreeEngine(db_path=self.db_path, drawers_dir=self.drawers_dir)
        # 2026-12-02 is Wednesday
        self.ref_date = date(2026, 12, 2)

    def tearDown(self) -> None:
        self.engine.close()
        reset_default_engine_for_tests()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_test_runtime_zero_pollution_isolation(self) -> None:
        """测试态未显式传路径时必须自动隔离至临时目录，绝不污染正式 memory/ 目录。"""
        self.assertTrue(_is_test_runtime())
        had_real_db = DEFAULT_TREE_DB_PATH.exists()
        had_real_drawers = DEFAULT_DRAWERS_DIR.exists()

        res = record_entry("ledger", "前天早饭包子 12.5", reference_date=self.ref_date)
        self.assertTrue(res["ok"])
        default_eng = memory_tree.get_default_engine()
        self.assertNotEqual(default_eng.db_path.resolve(), DEFAULT_TREE_DB_PATH.resolve())
        self.assertNotEqual(default_eng.drawers_dir.resolve(), DEFAULT_DRAWERS_DIR.resolve())

        q_res = query_drawer("前天我的账", reference_date=self.ref_date)
        self.assertEqual(q_res["count"], 1)
        self.assertAlmostEqual(q_res["total_expense"], 12.5)

        if not had_real_db:
            self.assertFalse(DEFAULT_TREE_DB_PATH.exists(), "Real memory_tree.db must NOT be created in test mode!")
        if not had_real_drawers:
            self.assertFalse(DEFAULT_DRAWERS_DIR.exists(), "Real memory/drawers/ must NOT be created in test mode!")

    def test_dynamic_drawers_and_alias_normalization(self) -> None:
        """支持中英文语义归并与动态创建任意安全抽屉名（防路径穿越）。"""
        self.assertEqual(normalize_drawer_name("记账"), "ledger")
        self.assertEqual(normalize_drawer_name("日常账本"), "ledger")
        self.assertEqual(normalize_drawer_name("随手备忘"), "notes")
        self.assertEqual(normalize_drawer_name("脑洞"), "ideas")
        self.assertEqual(normalize_drawer_name("../../etc/passwd"), "etc_passwd")
        self.assertEqual(normalize_drawer_name("读书笔记-2026"), "读书笔记-2026")

        r1 = self.engine.record_entry("读书笔记", "《Designing Data-Intensive Applications》第3章 LSM-Tree 摘要", reference_date=self.ref_date)
        r2 = self.engine.record_entry("fitness_log", "昨天夜跑 5km 配速 5分20秒", reference_date=self.ref_date)
        self.assertEqual(r1["drawer"], "读书笔记")
        self.assertEqual(r2["drawer"], "fitness_log")
        self.assertEqual(r2["event_date"], "2026-12-01")
        self.assertTrue((self.drawers_dir / "读书笔记" / "2026-12.md").exists())
        self.assertTrue((self.drawers_dir / "读书笔记" / "SUMMARY.md").exists())
        self.assertTrue((self.drawers_dir / "fitness_log" / "2026-12.md").exists())

        q_custom = self.engine.query_drawer("读书笔记 LSM", reference_date=self.ref_date)
        self.assertEqual(q_custom["drawer"], "读书笔记")
        self.assertEqual(q_custom["count"], 1)
        self.assertIn("LSM-Tree", q_custom["items"][0]["content"])

    def test_relative_chinese_dates_and_t_minus_2_ledger_drilldown(self) -> None:
        """覆盖今天/昨天/前天/大前天/上周三/月日多笔收支，并精确下钻『前天的账』与月度账单。"""
        # 校验单日解析准确性（基准 2026-12-02 周三）
        self.assertEqual(resolve_event_date("今天午饭", reference_date=self.ref_date)[0], "2026-12-02")
        self.assertEqual(resolve_event_date("昨天买水", reference_date=self.ref_date)[0], "2026-12-01")
        self.assertEqual(resolve_event_date("前天打车", reference_date=self.ref_date)[0], "2026-11-30")
        self.assertEqual(resolve_event_date("大前天超支", reference_date=self.ref_date)[0], "2026-11-29")
        self.assertEqual(resolve_event_date("上周三聚餐", reference_date=self.ref_date)[0], "2026-11-25")
        self.assertEqual(resolve_event_date("11月28号买书", reference_date=self.ref_date)[0], "2026-11-28")
        # 12.5 是金额而非 12月5号！
        self.assertEqual(resolve_event_date("早饭包子 12.5", reference_date=self.ref_date)[0], "2026-12-02")

        # 写入跨月份、跨日期的多笔收支流水
        self.engine.record_entry("ledger", "上周三团队聚餐 AA 88", reference_date=self.ref_date)          # 2026-11-25 支 88
        self.engine.record_entry("ledger", "11月28号买专业书 45.5", reference_date=self.ref_date)        # 2026-11-28 支 45.5
        self.engine.record_entry("ledger", "前天早饭2个包子 12.5", reference_date=self.ref_date)         # 2026-11-30 支 12.5
        self.engine.record_entry("ledger", "前天晚饭牛肉火锅 128元", reference_date=self.ref_date)       # 2026-11-30 支 128.0
        self.engine.record_entry("ledger", "前天自由项目结算 +99", reference_date=self.ref_date)         # 2026-11-30 收 99.0
        self.engine.record_entry("ledger", "昨天买美式咖啡 18.5", reference_date=self.ref_date)          # 2026-12-01 支 18.5
        self.engine.record_entry("ledger", "今天地铁与打车 32", reference_date=self.ref_date)            # 2026-12-02 支 32.0
        self.engine.record_entry("ledger", "今天技术咨询进账 +29.9", reference_date=self.ref_date)       # 2026-12-02 收 29.9

        # 1) 查询「前天的账」/「前天我的账」 -> 精确锁定 T-2 (2026-11-30)
        q_t2 = self.engine.query_drawer("前天我的账", reference_date=self.ref_date)
        self.assertEqual(q_t2["drawer"], "ledger")
        self.assertEqual(q_t2["start_date"], "2026-11-30")
        self.assertEqual(q_t2["end_date"], "2026-11-30")
        self.assertEqual(q_t2["count"], 3)
        self.assertAlmostEqual(q_t2["total_expense"], 140.50, places=2)
        self.assertAlmostEqual(q_t2["total_income"], 99.00, places=2)
        self.assertAlmostEqual(q_t2["net_amount"], -41.50, places=2)
        self.assertTrue(all(it["event_date"] == "2026-11-30" for it in q_t2["items"]))

        # 2) 时间 + 关键词联合过滤：「前天火锅花了多少」
        q_t2_kw = self.engine.query_drawer("前天火锅花了多少", reference_date=self.ref_date)
        self.assertEqual(q_t2_kw["count"], 1)
        self.assertAlmostEqual(q_t2_kw["total_expense"], 128.00, places=2)

        # 3) 查询「本月花了多少」 -> 2026-12 (18.5 + 32 = 50.5 支, 29.9 收)
        q_cur_month = self.engine.query_drawer("本月花了多少", reference_date=self.ref_date)
        self.assertEqual(q_cur_month["start_date"], "2026-12-01")
        self.assertEqual(q_cur_month["end_date"], "2026-12-31")
        self.assertEqual(q_cur_month["count"], 3)
        self.assertAlmostEqual(q_cur_month["total_expense"], 50.50, places=2)
        self.assertAlmostEqual(q_cur_month["total_income"], 29.90, places=2)

        # 4) 查询「上个月账单」 -> 2026-11 (88 + 45.5 + 12.5 + 128 = 274.0 支, 99.0 收)
        q_prev_month = self.engine.query_drawer("上个月账单", reference_date=self.ref_date)
        self.assertEqual(q_prev_month["start_date"], "2026-11-01")
        self.assertEqual(q_prev_month["end_date"], "2026-11-30")
        self.assertEqual(q_prev_month["count"], 5)
        self.assertAlmostEqual(q_prev_month["total_expense"], 274.00, places=2)
        self.assertAlmostEqual(q_prev_month["total_income"], 99.00, places=2)

    def test_notes_and_secret_redaction(self) -> None:
        """随手备忘写入、按自然日期检索及敏感凭据自动脱敏。"""
        self.engine.record_entry(
            "随手备忘",
            "昨天排查云端网关超时调至 15s，测试 key 为 sk-1234567890abcdefSECRET",
            reference_date=self.ref_date,
        )
        self.engine.record_entry(
            "notes",
            "今天确认六级准考证下周打印",
            reference_date=self.ref_date,
        )

        q_yest = self.engine.query_drawer("昨天记了什么备忘", reference_date=self.ref_date)
        self.assertEqual(q_yest["drawer"], "notes")
        self.assertEqual(q_yest["start_date"], "2026-12-01")
        self.assertEqual(q_yest["count"], 1)
        self.assertIn("15s", q_yest["items"][0]["content"])
        self.assertNotIn("sk-1234567890abcdefSECRET", q_yest["items"][0]["content"])
        self.assertIn("[REDACTED]", q_yest["items"][0]["content"])

        md_text = (self.drawers_dir / "notes" / "2026-12.md").read_text(encoding="utf-8")
        self.assertNotIn("sk-1234567890abcdefSECRET", md_text)

    def test_compact_rollup_and_line_caps_under_heavy_history(self) -> None:
        """跨 16 个历史月份 + 15 个动态抽屉压测：SUMMARY.md 严守 <= 30 行，指针树严守 <= 12 行。"""
        for m_idx in range(16):
            year = 2025 + (m_idx // 12)
            month = (m_idx % 12) + 1
            ev_iso = f"{year:04d}-{month:02d}-15"
            self.engine.record_entry(
                "ledger",
                f"{ev_iso} 月度固定服务器开销 {30 + m_idx}",
                event_date=ev_iso,
                reference_date=self.ref_date,
            )

        for d_idx in range(14):
            self.engine.record_entry(
                f"topic_{d_idx:02d}",
                f"专题抽屉 {d_idx} 的阶段记录",
                reference_date=self.ref_date,
            )

        stats = self.engine.compact_and_rollup(reference_date=self.ref_date)
        self.assertEqual(stats["drawers_count"], 15)
        self.assertEqual(stats["total_entries"], 30)

        ledger_summary = (self.drawers_dir / "ledger" / "SUMMARY.md").read_text(encoding="utf-8")
        summary_lines = ledger_summary.splitlines()
        self.assertLessEqual(len(summary_lines), SUMMARY_MAX_LINES)
        self.assertIn("更早", ledger_summary)

        ptr_block = self.engine.render_ram_pointer_block(reference_date=self.ref_date)
        ptr_lines = ptr_block.splitlines()
        self.assertLessEqual(len(ptr_lines), RAM_POINTER_MAX_LINES)
        self.assertIn("其余", ptr_block)

    def test_cli_entrypoints(self) -> None:
        """验证 `python -m app.memory_tree` CLI 子命令可零耦合调用。"""
        base_args = [
            "--db-path",
            str(self.db_path),
            "--drawers-dir",
            str(self.drawers_dir),
            "--ref-date",
            "2026-12-02",
        ]
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = memory_tree_cli_main([*base_args, "record", "-d", "ledger", "前天买牛奶 16.8", "--json"])
        self.assertEqual(rc, 0)
        rec_payload = json.loads(buf.getvalue().strip())
        self.assertEqual(rec_payload["event_date"], "2026-11-30")
        self.assertAlmostEqual(rec_payload["amount"], 16.8)

        buf_q = io.StringIO()
        with mock.patch("sys.stdout", buf_q):
            rc_q = memory_tree_cli_main([*base_args, "query", "前天的账", "--json"])
        self.assertEqual(rc_q, 0)
        q_payload = json.loads(buf_q.getvalue().strip())
        self.assertEqual(q_payload["count"], 1)
        self.assertAlmostEqual(q_payload["total_expense"], 16.8)

        buf_p = io.StringIO()
        with mock.patch("sys.stdout", buf_p):
            rc_p = memory_tree_cli_main([*base_args, "pointers"])
        self.assertEqual(rc_p, 0)
        self.assertIn("ledger", buf_p.getvalue())


class TestGuardAndIndexIntegration(unittest.TestCase):
    def test_real_workspace_capabilities_and_budget_compliance(self) -> None:
        """Verify capsule format and the four cold-start files' line budgets."""
        cap_file = ROOT / "memory" / "vault" / "capabilities.md"
        idx_file = ROOT / "memory" / "vault" / "INDEX.md"
        cap_text = cap_file.read_text(encoding="utf-8")
        entries = [line for line in cap_text.splitlines() if line.startswith("- ")]
        self.assertTrue(entries, "Capabilities capsule has no entries")
        self.assertLessEqual(len(cap_text.splitlines()), 60)
        for line in entries:
            self.assertRegex(line[:40], r"^- \[\d{4}-\d{2}-\d{2} \| ttl:(?:perm|\d{4}-\d{2}-\d{2})\]")

        idx_lines = idx_file.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(idx_lines), 25, f"INDEX.md exceeded 25 lines: {len(idx_lines)}")

        today_n = len((ROOT / "dashboard" / "TODAY.md").read_text(encoding="utf-8").splitlines())
        core_n = len((ROOT / "memory" / "profile.md").read_text(encoding="utf-8").splitlines()) + len(
            (ROOT / "memory" / "rules.md").read_text(encoding="utf-8").splitlines()
        )
        self.assertLessEqual(today_n, 100)
        self.assertLessEqual(core_n, 120)
        cold_total = today_n + core_n + len(idx_lines)
        self.assertLessEqual(cold_total, 245, f"Cold start exceeded 245 lines: {cold_total}")

    def test_sandbox_memory_guard_and_memory_index_recall_integration(self) -> None:
        """在独立沙箱中验证 memory_guard 指针注入控容（≤25行）与 memory_index --recall 前天账单联动。"""
        with tempfile.TemporaryDirectory(prefix="jarvis_ut_guard_idx_") as td:
            root = Path(td)
            (root / "dashboard").mkdir(parents=True)
            vault_dir = root / "memory" / "vault"
            drawers_dir = root / "memory" / "drawers"
            logs_dir = root / "logs"
            vault_dir.mkdir(parents=True)
            logs_dir.mkdir(parents=True)

            today_md = root / "dashboard" / "TODAY.md"
            profile_md = root / "memory" / "profile.md"
            rules_md = root / "memory" / "rules.md"
            persona_md = root / "memory" / "persona_model.md"
            inbox_md = root / "memory" / "inbox.md"
            index_md = vault_dir / "INDEX.md"

            today_md.write_text("# TODAY\n- [ ] 待办 A\n", encoding="utf-8")
            profile_md.write_text("# Profile\n- 工程师\n", encoding="utf-8")
            rules_md.write_text("# Rules\n- 极简视图\n", encoding="utf-8")
            persona_md.write_text("# Persona\n", encoding="utf-8")
            inbox_md.write_text("", encoding="utf-8")

            # 复制真实 INDEX.md 与各胶囊至沙箱，检验多抽屉下 INDEX.md 依然严守 <= 25 行
            for src_card in (ROOT / "memory" / "vault").glob("*.md"):
                shutil.copy2(src_card, vault_dir / src_card.name)

            tree_db = root / "memory" / "memory_tree.db"
            fts_db = root / "memory" / ".memory_fts.db"
            ref = date(2026, 12, 2)

            with MemoryTreeEngine(db_path=tree_db, drawers_dir=drawers_dir) as eng:
                eng.record_entry("ledger", "前天早饭豆浆油条 9.5", reference_date=ref)
                eng.record_entry("ledger", "前天买U盘 59", reference_date=ref)
                eng.record_entry("notes", "昨天记录：Docker 镜像源切换完毕", reference_date=ref)
                for i in range(12):
                    eng.record_entry(f"extra_drawer_{i}", f"扩展抽屉测试项 {i}", reference_date=ref)

                with mock.patch.multiple(
                    memory_guard,
                    ROOT_DIR=root,
                    TODAY_FILE=today_md,
                    PROFILE_FILE=profile_md,
                    RULES_FILE=rules_md,
                    PERSONA_FILE=persona_md,
                    INBOX_FILE=inbox_md,
                    VAULT_DIR=vault_dir,
                    VAULT_INDEX=index_md,
                    LOGS_DIR=logs_dir,
                    trim_blackbox=lambda: {"trimmed": 0},
                ), mock.patch.multiple(
                    memory_index,
                    ROOT_DIR=root,
                    VAULT_DIR=vault_dir,
                    DRAWERS_DIR=drawers_dir,
                    TODAY_FILE=today_md,
                    LOGS_DIR=logs_dir,
                    DB_PATH=fts_db,
                ):
                    guard_res = memory_guard.run_memory_guard(
                        sweep_done_today=False,
                        tree_engine=eng,
                        reference_date=ref,
                    )
                    self.assertEqual(guard_res["alerts"], [])
                    self.assertLessEqual(guard_res["breakdown"]["vault_index"], 25)
                    self.assertLessEqual(guard_res["cold_start_lines"], 245)
                    self.assertEqual(guard_res["memory_tree"]["drawers_count"], 14)

                    refreshed_idx = index_md.read_text(encoding="utf-8")
                    self.assertLessEqual(len(refreshed_idx.splitlines()), 25)
                    self.assertIn("硬盘动态抽屉指针", refreshed_idx)
                    self.assertIn("ledger", refreshed_idx)

                    # 验证 memory_index 既能按自然日期回溯「前天我的账」，又能检索抽屉 Markdown 内容
                    sync_stats = memory_index.sync_index(force=True)
                    self.assertGreater(sync_stats["total"], 6)

                    recall_t2 = memory_index.recall_snippets(
                        "前天我的账",
                        limit=3,
                        tree_engine=eng,
                        reference_date=ref,
                    )
                    self.assertGreaterEqual(len(recall_t2), 1)
                    self.assertEqual(recall_t2[0]["scope"], "drawer")
                    self.assertIn("2026-11-30", recall_t2[0]["snippet"])
                    self.assertIn("68.50", recall_t2[0]["snippet"])

                    recall_note = memory_index.recall_snippets(
                        "昨天记了什么备忘",
                        limit=3,
                        tree_engine=eng,
                        reference_date=ref,
                    )
                    self.assertGreaterEqual(len(recall_note), 1)
                    self.assertIn("Docker 镜像源切换完毕", recall_note[0]["snippet"])


if __name__ == "__main__":
    unittest.main()
