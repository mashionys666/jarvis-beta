"""Calendar fixtures and private reminder delivery across all supported entry points."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from app import plan_scheduler
from app.tools import execute_structured_tool, get_api_tool_schemas, render_tool_schema
from core import proc as jarvis_proc
from core.file_store import read_json, write_json
from core.schedule import outbox_sync
from core.special_dates import (
    _LUNAR_INFO, collect_due_alerts, leap_month_of_year, lunar_to_solar,
    manage_special_dates, nth_weekday_of_month, qingming_date,
)
from scripts import heartbeat
from scripts.export_public_repo import _skip

ROOT = Path(__file__).resolve().parents[1]
ROMANTIC = {"valentine", "day_520", "qixi"}


class SpecialDatesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        env = patch.dict(os.environ, JARVIS_TEST_MODE="1", JARVIS_LANG="zh-CN", JARVIS_DATA_DIR=str(self.base))
        env.start()
        self.addCleanup(env.stop)

    def manage(self, action, **kwargs):
        return manage_special_dates(action, data_dir=self.base, **kwargs)

    def upcoming(self, today, days=366):
        return {item["id"]: item for item in self.manage("upcoming", today=today, days=days)["items"]}

    def alerts(self, today):
        return collect_due_alerts(today, data_dir=self.base)

    def add(self, title="测试日", month=6, day=18, **kwargs):
        return self.manage("add", title=title, month=month, day=day, **kwargs)["item"]

    def test_golden_dates_and_boundaries(self):
        self.assertEqual(len(_LUNAR_INFO), 201)
        self.assertEqual(lunar_to_solar(1900, 1, 1), date(1900, 1, 31))
        self.assertEqual(lunar_to_solar(2002, 3, 13), date(2002, 4, 25))
        self.assertEqual(lunar_to_solar(2025, 6, 1, leap_month=True), date(2025, 7, 25))
        self.assertEqual(leap_month_of_year(2025), 6)
        self.assertEqual(lunar_to_solar(2025, 6, 30, leap_month=True),
                         lunar_to_solar(2025, 6, 29, leap_month=True))
        self.assertEqual(lunar_to_solar(2026, 6, 16, leap_month=True), lunar_to_solar(2026, 6, 16))
        self.assertEqual(lunar_to_solar(2025, 12, 30), lunar_to_solar(2025, 12, 29))
        self.assertEqual(date(2026, 2, 16), lunar_to_solar(2025, 12, 30))
        self.assertEqual([qingming_date(y) for y in (2026, 2027, 2028)],
                         [date(2026, 4, 5), date(2027, 4, 5), date(2028, 4, 4)])
        self.assertEqual(nth_weekday_of_month(2027, 5, 6, 2), date(2027, 5, 9))
        self.assertEqual(nth_weekday_of_month(2027, 6, 6, 3), date(2027, 6, 20))
        for args in ((1899, 1, 1), (2101, 1, 1), (2026, 13, 1), (2026, 1, 31)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                lunar_to_solar(*args)
        for year, expected in ((2026, "2026-09-25"), (2027, "2027-09-15")):
            items = self.upcoming(date(year, 1, 1))
            self.assertEqual(items["mid_autumn"]["occurrence_date"], expected)
        self.assertEqual(self.upcoming(date(2026, 1, 1))["lunar_new_year_eve"]["occurrence_date"], "2026-02-16")
        self.assertEqual(self.upcoming(date(2026, 1, 1))["spring_festival"]["occurrence_date"], "2026-02-17")
        item = self.add(month=2, day=29, today=date(2027, 1, 1))
        self.assertEqual(item["occurrence_date"], "2027-02-28")
        future = self.add(title="未来测试日期", year=2031, today=date(2027, 1, 1))
        self.assertEqual(future["occurrence_date"], "2031-06-18")

    def test_cross_year_lunar_and_ack_rearms(self):
        item = self.add(title="合成纪念日", month=12, day=16, calendar="lunar", kind="anniversary",
                        today=date(2026, 12, 9))
        self.assertEqual(item["occurrence_date"], "2027-01-23")
        solar = self.add(title="测试周年", month=1, day=3, kind="anniversary")
        first = date(2026, 12, 27)
        self.assertIn(solar["id"], {a["id"] for a in self.alerts(first) if a["delta"] == 7})
        self.assertEqual(self.manage("ack", target="测试周年", today=first)["ack_occurrence"], "2027-01-03")
        for day in (date(2026, 12, 31), date(2027, 1, 3)):
            self.assertNotIn(solar["id"], {a["id"] for a in self.alerts(day)})
        self.assertIn(solar["id"], {a["id"] for a in self.alerts(date(2027, 12, 27))})

    def test_romantic_holiday_activation_and_parent_memorial_suppression(self):
        start = date(2027, 1, 1)
        self.assertFalse(ROMANTIC & self.upcoming(start).keys())
        self.add("纪念测试日", kind="memorial", relation="partner", lead_days=[7, 3, 0])
        self.add("家人纪念测试", month=8, day=16, calendar="lunar", kind="memorial", relation="mother")
        self.assertFalse(ROMANTIC & self.upcoming(start).keys())
        self.assertNotIn("mothers_day", self.upcoming(start))
        for delta in (7, 3, 0):
            reminder = next(a for a in self.alerts(date(2027, 6, 18) - timedelta(days=delta))
                            if a["title"] == "纪念测试日")
            self.assertFalse(any(word in reminder["butler_hint"] for word in ("快乐", "祝", "庆祝", "🎂")))
        self.add("伴侣测试生日", kind="birthday", relation="partner")
        self.assertTrue(ROMANTIC <= self.upcoming(start).keys())
        for key in ROMANTIC:
            self.assertEqual(self.upcoming(start)[key]["lead_days"], [7, 3, 0])
        self.manage("mute_holiday", holiday="Father's Day")
        self.assertNotIn("fathers_day", self.upcoming(start))
        self.manage("set_prefs", couple_holidays="off")
        self.assertFalse(ROMANTIC & self.upcoming(start).keys())
        self.manage("set_prefs", couple_holidays="on")
        self.assertIn("valentine", self.upcoming(start))
        self.manage("ack", target="情人节", today=date(2027, 2, 7))
        self.assertNotIn("valentine", {a["id"] for a in self.alerts(date(2027, 2, 14))})
        self.assertIn("valentine", {a["id"] for a in self.alerts(date(2028, 2, 14))})

    def test_upsert_validation_and_redaction(self):
        self.add("Synthetic DAY", note="password=synthetic-secret", lead_days=[0, 5, 5])
        result, = self.manage("list")["items"]
        self.assertEqual(result["lead_days"], [5, 0])
        self.assertEqual(result["note"], "[REDACTED]")
        updated = self.add("Synthetic day", lead_days="5,1")
        self.assertEqual(updated["id"], result["id"])
        self.assertEqual(updated["lead_days"], [5, 1])
        for options in ({"day": 31, "calendar": "lunar"}, {"month": 4, "day": 31}, {"year": 202},
                        {"lead_days": [0, 1, 2, 3, 4, 5]}, {"lead_days": [True]}, {"lead_days": [31]}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.add(**options)

    def test_tool_and_utf8_cli_paths(self):
        exposed = {entry["function"]["name"] for entry in get_api_tool_schemas(
            user_text="查询农历生日", data_dir=self.base,
        )}
        self.assertIn("special_dates", exposed)
        from app.work_manual import cli_pages
        schema = render_tool_schema(user_text="Save a lunar birthday")
        if "special_dates" not in schema:
            self.assertIn("group.desk_schedule", schema)
            self.assertIn("special_dates", cli_pages(["group.desk_schedule"], "en"))
        result = execute_structured_tool("special_dates", {
            "action": "add", "title": "测试生日", "month": 6, "day": 18,
            "lead_days": [3, 0], "note": "token=synthetic-token",
        }, data_dir=self.base)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["item"]["note"], "[REDACTED]")
        self.assertTrue(execute_structured_tool("special_dates", {"action": "list"}, tainted=True,
                                               data_dir=self.base)["ok"])
        output = jarvis_proc.run([sys.executable, str(ROOT / "core/special_dates.py"), "list"], cwd=ROOT,
                                check=True, capture_output=True, encoding="utf-8")
        item, = json.loads(output.stdout)["items"]
        self.assertEqual((item["title"], item["note"]), ("测试生日", "[REDACTED]"))
        with patch.dict(os.environ, JARVIS_LANG="en"):
            self.assertEqual(self.upcoming(date(2027, 1, 1))["new_year"]["title"], "New Year's Day")

    def test_export_excludes_both_private_files(self):
        for name in ("special_dates.json", ".special_dates_state.json"):
            for prefix in ("memory/", "app/", ""):
                self.assertTrue(_skip(prefix + name))
        self.assertFalse(hasattr(heartbeat, "SYNC_ALLOWLIST"))

    def test_heartbeat_and_desktop_share_a_delivery_claim(self):
        now = datetime(2027, 6, 18, 8, 36)
        self.add("测试纪念", kind="memorial", relation="father", note="secret=synthetic-secret")
        orchestrator = Mock()
        orchestrator._any_busy.return_value = False
        with (
            patch.object(heartbeat, "datetime", wraps=datetime) as clock,
            patch.object(heartbeat, "scan_smart_deadlines", return_value=[]),
            patch.object(heartbeat, "_agenda_paths", return_value=()),
            patch.object(heartbeat, "get_memory_dir", return_value=self.base / "memory"),
            patch.object(heartbeat, "append_blackbox") as log,
            patch("app.plan_scheduler.is_fullscreen_or_game_active", return_value=(False, "")),
            patch("scripts.remind_ctl.tick_due_reminders"),
            patch("scripts.notify_wechat.send_wechat") as push,
            patch("app.plan_scheduler.enqueue_bg_notification") as hud,
        ):
            clock.now.return_value = now
            preview = heartbeat.build_morning_brief(now.date())
            self.assertNotIn("重要日子", preview)
            self.assertNotIn("🎂", preview)
            state_path = self.base / "memory/.special_dates_state.json"
            self.assertFalse(state_path.exists())
            self.assertNotIn("测试纪念", preview)
            self.assertTrue(heartbeat.run_heartbeat(urgent_only=True)[0])
            self.assertEqual(heartbeat.run_heartbeat(urgent_only=True), (False, []))
            plan_scheduler.tick_local_plans(orchestrator, lambda: False, now=now, data_dir=self.base)
            push.assert_not_called()
            hud.assert_not_called()
            self.assertNotIn("测试纪念", str(log.call_args))
            self.assertEqual(len(read_json(state_path, {})["delivered"]), 1)

            self.add("测试生日二", kind="birthday")
            self.assertTrue(heartbeat.run_heartbeat(stateless=True, urgent_only=True)[0])
            self.assertEqual(len(read_json(state_path, {})["delivered"]), 1)
            self.assertTrue(heartbeat.run_heartbeat(urgent_only=True)[0])
            self.assertEqual(len(read_json(state_path, {})["delivered"]), 2)
            self.assertNotIn("测试生日二", str(log.call_args))

    def test_heartbeat_ack_can_match_a_due_builtin_by_either_locale(self):
        class FixedDate(date):
            @classmethod
            def today(cls):
                return cls(2027, 5, 6)

        with (
            patch("core.special_dates.date", FixedDate),
            patch.object(heartbeat, "_tracked_files", return_value=()),
        ):
            self.assertEqual(heartbeat._update_item_tag("Mother's Day", "ack"), ["母亲节"])
        self.assertEqual(self.manage("list")["prefs"]["holiday_acks"]["mothers_day"], "2027-05-09")
        self.assertNotIn("mothers_day", {a["id"] for a in self.alerts(date(2027, 5, 9))})

    def test_desktop_catchup_merges_claims_and_respects_cloud_standby(self):
        now = datetime(2027, 6, 18, 8, 35)
        self.add("测试日一")
        self.add("测试日二")
        state_path = self.base / "memory/.special_dates_state.json"
        write_json(state_path, {"delivered": {"stale": (now - timedelta(days=46)).timestamp()}})
        with (
            patch("app.plan_scheduler.enqueue_bg_notification") as hud,
            patch("scripts.notify_wechat.send_wechat") as push,
            patch("app.plan_scheduler.is_skill_lit", return_value=False) as lit,
        ):
            plan_scheduler.tick_special_dates_local(now - timedelta(minutes=1), data_dir=self.base)
            hud.assert_not_called()
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda _: plan_scheduler.tick_special_dates_local(now, data_dir=self.base), range(2)))
            hud.assert_called_once()
            push.assert_called_once()
            self.assertIn("测试日一", push.call_args.args[1])
            self.assertIn("测试日二", push.call_args.args[1])
            self.assertNotIn("stale", read_json(state_path, {})["delivered"])
            self.add("测试日三")
            lit.return_value = True
            plan_scheduler.tick_special_dates_local(now, data_dir=self.base)
            self.assertEqual(hud.call_count, 2)
            push.assert_called_once()

    def test_relay_prebake_suppression_receipt_and_cancellation(self):
        self.add("测试记念", note="token=never-in-payload")
        relay = Mock()
        clock = datetime(2027, 6, 17, 8, 30)
        with patch("core.schedule.outbox_sync.is_skill_lit", return_value=False):
            self.assertEqual(plan_scheduler.prebake_upcoming_plans(None, lambda: False, now=clock - timedelta(minutes=1),
                                                               data_dir=self.base, client=relay), 0)
            self.assertEqual(plan_scheduler.prebake_upcoming_plans(None, lambda: False, now=clock,
                                                               data_dir=self.base, client=relay), 1)
        payload = relay.post.call_args.args[1]
        self.assertEqual((payload["plan_id"], payload["due_key"]), ("__special_dates__", "2027-06-18"))
        self.assertEqual(payload["due_ts"], datetime(2027, 6, 18, 8, 30).timestamp())
        self.assertNotIn("never-in-payload", str(payload))
        self.assertNotIn("测试记念", (self.base / "memory/.outbox_staged.json").read_text(encoding="utf-8"))
        next_day = datetime(2027, 6, 18, 8, 36)
        with patch("scripts.notify_wechat.send_wechat") as push, patch("app.plan_scheduler.enqueue_bg_notification") as hud:
            plan_scheduler.tick_special_dates_local(next_day, data_dir=self.base)
            hud.assert_not_called()
            self.manage("set_prefs", builtins_enabled=False)
            relay.post.side_effect = [{"item_ids": []}, {"receipts": [payload]}]
            outbox_sync.flush_plan_cancellations(data_dir=self.base, client=relay)
            self.assertEqual(relay.post.call_args.args[1]["plan_id"], "__special_dates__")
            with patch("core.schedule.outbox_sync.enqueue_bg_notification") as receipt_hud:
                outbox_sync.sync_outbox_receipts(data_dir=self.base, now=next_day, client=relay)
                receipt_hud.assert_called_once()
            plan_scheduler.tick_special_dates_local(next_day, data_dir=self.base)
            hud.assert_not_called()
            push.assert_not_called()

    def test_ack_cancels_current_relay_reservation(self):
        self.add("测试日期")
        relay = Mock()
        clock = datetime(2027, 6, 17, 9)
        with patch("core.schedule.outbox_sync.is_skill_lit", return_value=False):
            self.assertEqual(plan_scheduler.prebake_upcoming_plans(None, lambda: False, now=clock,
                                                               data_dir=self.base, client=relay), 1)
        payload = relay.post.call_args.args[1]
        self.manage("ack", target="测试日期", today=clock.date())
        relay.post.return_value = {"item_ids": [payload["item_id"]]}
        outbox_sync.flush_plan_cancellations(data_dir=self.base, client=relay)
        self.assertFalse(outbox_sync.has_delegated_occurrence("__special_dates__", payload["due_key"], data_dir=self.base))
        self.assertFalse(self.alerts(date(2027, 6, 18)))


if __name__ == "__main__":
    unittest.main()
