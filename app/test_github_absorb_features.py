from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from app import screen_context
from app.tools import render_tool_schema
from scripts import cloud_node, dream_consolidate, memory_index, remind_ctl, skill_forge


class TestScreenContext(unittest.TestCase):
    def test_sensitive_title_redaction(self) -> None:
        self.assertEqual(screen_context.sanitize_window_title("1Password - Vault"), "[敏感窗口已脱敏]")
        self.assertEqual(screen_context.sanitize_window_title("C:\\Projects\\jarvis-beta\\.env - Notepad"), "[敏感窗口已脱敏]")
        self.assertEqual(screen_context.sanitize_window_title("密码本.txt"), "[敏感窗口已脱敏]")
        self.assertEqual(screen_context.sanitize_window_title("jarvis_hud.py - VS Code"), "jarvis_hud.py - VS Code")

    def test_snapshot_bbox_fallback(self) -> None:
        from PIL import Image

        fake_img = Image.new("RGB", (64, 64), color=(10, 20, 30))
        with tempfile.TemporaryDirectory() as tmp:
            attach_dir = Path(tmp)
            with mock.patch("PIL.ImageGrab.grab") as m_grab:
                m_grab.side_effect = [RuntimeError("bbox out of bounds"), fake_img]
                out = screen_context.capture_screen_snapshot(attach_dir, target_rect=(0, 0, 500, 400))
                self.assertTrue(out.exists())
                self.assertEqual(m_grab.call_count, 2)
                self.assertEqual(m_grab.call_args_list[0].kwargs.get("bbox"), (0, 0, 500, 400))
                self.assertEqual(m_grab.call_args_list[1].kwargs, {"all_screens": True})

            with mock.patch("PIL.ImageGrab.grab", return_value=fake_img) as m_grab2:
                out2 = screen_context.capture_screen_snapshot(attach_dir, target_rect=(0, 0, 50, 40))
                self.assertTrue(out2.exists())
                m_grab2.assert_called_once_with(all_screens=True)


class TestMemoryIndexRecall(unittest.TestCase):
    def test_cold_start_excludes_blackbox_while_recall_includes_and_redacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = root / "memory" / "vault"
            logs_dir = root / "logs"
            bb_dir = logs_dir / "blackbox"
            vault_dir.mkdir(parents=True)
            bb_dir.mkdir(parents=True)

            (vault_dir / "INDEX.md").write_text("# Index\n", encoding="utf-8")
            (vault_dir / "work.md").write_text("# Work\nKotlin Android 开发记录\n", encoding="utf-8")
            today_md = root / "dashboard" / "TODAY.md"
            today_md.parent.mkdir(parents=True)
            today_md.write_text("# TODAY\n", encoding="utf-8")
            (bb_dir / "2026-11-28.md").write_text(
                "## [14:20:00] 排错记录\n"
                "- **User**: 昨天排查 VPN 代理端口 7890 报错\n"
                "- **Detail**: Bearer abcdef1234567890xyz token=secret_token_999999\n",
                encoding="utf-8",
            )
            db_path = root / "memory" / ".memory_fts.db"

            with mock.patch.multiple(
                memory_index,
                ROOT_DIR=root,
                VAULT_DIR=vault_dir,
                TODAY_FILE=today_md,
                LOGS_DIR=logs_dir,
                DB_PATH=db_path,
            ):
                memory_index.sync_index(force=True)
                cold_hits = memory_index.search_memory("代理端口 7890")
                self.assertEqual(cold_hits, [])

                recall_hits = memory_index.recall_snippets("代理端口 7890", limit=3)
                self.assertEqual(len(recall_hits), 1)
                self.assertEqual(recall_hits[0]["scope"], "blackbox")
                self.assertIn("7890", recall_hits[0]["snippet"])
                self.assertNotIn("abcdef1234567890xyz", recall_hits[0]["snippet"])
                self.assertNotIn("secret_token_999999", recall_hits[0]["snippet"])
                self.assertIn("[REDACTED]", recall_hits[0]["snippet"])


class TestRemindCtl(unittest.TestCase):
    def test_parse_when_variants(self) -> None:
        # 2026-11-29 is Sunday
        now = datetime(2026, 11, 29, 10, 0, 0)

        dt_rel, rep_rel = remind_ctl.parse_when("+25m", now=now)
        self.assertEqual(dt_rel, datetime(2026, 11, 29, 10, 25, 0))
        self.assertEqual(rep_rel, "")

        dt_hm_future, _ = remind_ctl.parse_when("21:30", now=now)
        self.assertEqual(dt_hm_future, datetime(2026, 11, 29, 21, 30, 0))

        dt_hm_past, _ = remind_ctl.parse_when("09:00", now=now)
        self.assertEqual(dt_hm_past, datetime(2026, 11, 30, 9, 0, 0))

        dt_exact, _ = remind_ctl.parse_when("2026-12-12 14:00", now=now)
        self.assertEqual(dt_exact, datetime(2026, 12, 12, 14, 0, 0))

        dt_fri, rep_fri = remind_ctl.parse_when("fri@17:30", now=now)
        self.assertEqual(dt_fri, datetime(2026, 12, 4, 17, 30, 0))
        self.assertEqual(rep_fri, "fri@17:30")

        dt_wd, rep_wd = remind_ctl.parse_when("workday@09:00", now=now)
        self.assertEqual(dt_wd, datetime(2026, 11, 30, 9, 0, 0))
        self.assertEqual(rep_wd, "workday@09:00")

    def test_lifecycle_add_tick_rollover_and_cancel(self) -> None:
        now = datetime(2026, 11, 29, 10, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            rfile = Path(tmp) / "reminders.json"
            it1 = remind_ctl.add_reminder("喝水", "+10m", now=now, reminders_path=rfile)
            it2 = remind_ctl.add_reminder("周报", "workday@09:00", now=now, reminders_path=rfile)
            it3 = remind_ctl.add_reminder("快递", "+30m", now=now, reminders_path=rfile)

            with mock.patch("scripts.remind_ctl.send_wechat", return_value=(True, "ok")) as m_wx:
                # At 10:15, only it1 is due
                fired = remind_ctl.tick_due_reminders(now=datetime(2026, 11, 29, 10, 15, 0), notify=True, reminders_path=rfile)
                self.assertEqual([x["id"] for x in fired], [it1["id"]])
                self.assertEqual(m_wx.call_count, 1)

                # At Mon 09:05, it2 fires and rolls forward to Tue 09:00
                fired2 = remind_ctl.tick_due_reminders(now=datetime(2026, 11, 30, 9, 5, 0), notify=True, reminders_path=rfile)
                self.assertEqual({x["id"] for x in fired2}, {it2["id"], it3["id"]})

            pending = remind_ctl.list_reminders(include_done=False, reminders_path=rfile)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["id"], it2["id"])
            self.assertEqual(pending[0]["fire_at"], "2026-12-01T09:00")

            cancelled = remind_ctl.cancel_reminder("周报", reminders_path=rfile)
            self.assertEqual(cancelled, 1)
            self.assertEqual(remind_ctl.list_reminders(include_done=False, reminders_path=rfile), [])


class TestSkillForgeAndTools(unittest.TestCase):
    def test_skill_forge_validation_protection_cap_and_pitfall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sroot = Path(tmp)
            with self.assertRaises(ValueError):
                skill_forge.create_skill("Bad_Slug", "desc", "body", skills_root=sroot)

            # Protected skill overwrite guard
            prot_dir = sroot / "memory-consolidation"
            prot_dir.mkdir(parents=True)
            (prot_dir / "SKILL.md").write_text("---\nname: memory-consolidation\ndescription: x\n---\n\n# memory-consolidation\n", encoding="utf-8")
            with self.assertRaises(PermissionError):
                skill_forge.create_skill("memory-consolidation", "new desc", "new body", skills_root=sroot)

            # Line cap <= 150
            too_long = "\n".join(f"- step {i}" for i in range(155))
            with self.assertRaises(ValueError):
                skill_forge.create_skill("long-skill", "desc", too_long, skills_root=sroot)

            # Valid create + pitfall deduplication
            p = skill_forge.create_skill("my-flow", "自动化测试流", "1. 第一步\n2. 第二步", skills_root=sroot)
            self.assertTrue(p.is_file())
            added1, _ = skill_forge.patch_pitfall("my-flow", "必须使用 py -3", skills_root=sroot)
            added2, _ = skill_forge.patch_pitfall("my-flow", "必须使用 py -3！", skills_root=sroot)
            self.assertTrue(added1)
            self.assertFalse(added2)

            # Archive snapshot & rollback (archive hidden from list_skills)
            listed_slugs = [it["slug"] for it in skill_forge.list_skills(skills_root=sroot)]
            self.assertEqual(sorted(listed_slugs), ["memory-consolidation", "my-flow"])
            skill_forge.create_skill("my-flow", "新版描述", "v2 body", force=True, skills_root=sroot)
            self.assertIn("v2 body", p.read_text(encoding="utf-8"))
            skill_forge.rollback_skill("my-flow", skills_root=sroot)
            self.assertIn("必须使用 py -3", p.read_text(encoding="utf-8"))
            skill_forge.rollback_skill("my-flow", skills_root=sroot)
            restored_v1 = p.read_text(encoding="utf-8")
            self.assertIn("1. 第一步", restored_v1)
            self.assertNotIn("必须使用 py -3", restored_v1)

    def test_tools_schema_contains_new_tools(self) -> None:
        schema = render_tool_schema()
        self.assertIn("timer_remind", schema)
        self.assertIn("memory_recall", schema)
        self.assertIn("skill_forge", schema)
        self.assertIn("--rollback", schema)


class TestDreamFrictionAuditAndCloudDedup(unittest.TestCase):
    def test_scan_friction_signals_and_inbox_processing(self) -> None:
        clean_log = (
            "## [09:00:00] 正常问答\n"
            "- **User**: 帮我查一下今天天气\n"
            "- **Full Reply**:\n今天晴。\n"
        )
        sigs_clean, hashes_clean = dream_consolidate.scan_friction_signals(clean_log, "2026-11-29", set())
        self.assertEqual(sigs_clean, [])
        self.assertEqual(len(hashes_clean), 1)

        noisy_log = (
            "## [10:00:00] 问答1\n"
            "- **User**: 不对，别抢跑改代码\n"
            "- **Status**: RuntimeError: proxy timeout\n"
            "## [10:05:00] 问答2\n"
            "- **User**: 帮我查一下云端节点服务状态\n"
            "## [10:06:00] 问答3\n"
            "- **User**: 帮我查一下云端节点服务状态！\n"
            "## [10:07:00] 问答4\n"
            "- **User**: 帮我查一下云端节点服务状态？\n"
        )
        sigs, hashes = dream_consolidate.scan_friction_signals(noisy_log, "2026-11-29", set())
        joined = "\n".join(sigs)
        self.assertIn("用户纠偏", joined)
        self.assertIn("执行异常", joined)
        self.assertIn("重复追问(3次)", joined)
        self.assertEqual(len(hashes), 4)

        # Deduplicated on second pass
        sigs2, _ = dream_consolidate.scan_friction_signals(noisy_log, "2026-11-29", set(hashes))
        self.assertEqual(sigs2, [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "memory" / "inbox.md"
            vault = root / "memory" / "vault"
            vault.mkdir(parents=True)
            inbox.write_text(
                "# Inbox\n"
                "- [Dream待审→work.md] [2026-11-29 | ttl:perm] 用 Kotlin\n"
                "- [自省待审·fix] [2026-11-29] 修复代理超时\n",
                encoding="utf-8",
            )
            with (
                mock.patch.multiple(dream_consolidate, INBOX_FILE=inbox, VAULT_DIR=vault),
                mock.patch("scripts.dream_consolidate.run_memory_guard"),
                mock.patch("scripts.dream_consolidate.sync_index"),
                mock.patch("scripts.dream_consolidate.append_blackbox"),
            ):
                handled_app = dream_consolidate.process_inbox("approve")
                self.assertEqual(handled_app, 1)
                self.assertIn("用 Kotlin", (vault / "work.md").read_text(encoding="utf-8"))
                self.assertIn("自省待审·fix", inbox.read_text(encoding="utf-8"))

                handled_clr = dream_consolidate.process_inbox("clear")
                self.assertEqual(handled_clr, 1)
                self.assertNotIn("自省待审·fix", inbox.read_text(encoding="utf-8"))

    def test_cloud_desktop_tunnel_alive_probe(self) -> None:
        fake_resp = mock.MagicMock()
        fake_resp.status = 200
        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = fake_resp
        fake_cm.__exit__.return_value = False

        with mock.patch.object(cloud_node._DIRECT, "open", return_value=fake_cm):
            self.assertTrue(cloud_node._is_desktop_tunnel_alive())

        with mock.patch.object(cloud_node._DIRECT, "open", side_effect=OSError("refused")):
            self.assertFalse(cloud_node._is_desktop_tunnel_alive())


if __name__ == "__main__":
    unittest.main()
