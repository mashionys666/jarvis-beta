"""Offline upgrade and outage cases for notification delivery."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import cloud_zoning
from core.identity import derive_instance_id, write_private_json
from core.personal_vault import VaultStore
from core.schedule import delivery
from core.state_sync import apply_primary_state_bundle, collect_primary_state_bundle
from scripts import cloud_vault_runtime as cloud, mail_watch as mail, notify_wechat as wechat, remind_ctl as alarms


TOKEN = {"errcode": 0, "access_token": "temporary"}
ACK = {"errcode": 0}


class DeliveryTransitionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / cloud_zoning.REMINDERS
        self.now = datetime(2026, 12, 18, 9)  # Friday
        self.enterContext(patch.dict(os.environ, dict(
            WECOM_CORP_ID="corp", WECOM_AGENT_ID="1", WECOM_SECRET="fixture", WECOM_PROXY_URL="",
            WECOM_TO_USER="owner", WECOM_ALLOW_USER="owner", PUSHPLUS_TOKEN="",
            JARVIS_DATA_DIR=str(self.root))))
        self.enterContext(patch("app.config.load_dotenv"))
        self.enterContext(patch.object(wechat, "get_relay_settings", return_value=("", False)))
        self.enterContext(patch.object(wechat, "_cloud_owner", None))
        self.http = self.enterContext(patch.object(wechat, "_http_json"))

    def make_alarm(self, when="daily@09:00"):
        return alarms.add_reminder("sample", when, self.now - timedelta(minutes=1), self.path)

    def row(self):
        return alarms.list_reminders(True, self.path)[0]

    def tick(self, **offset):
        return alarms.tick_due_reminders(self.now + timedelta(**offset), True, self.path)

    def test_personal_delivery_never_broadcasts(self):
        for target in ("", "@all", "a|b", "someone_else"):
            with self.subTest(target=target), patch.dict(os.environ, WECOM_TO_USER=target):
                for send in (wechat.send_wecom_app, wechat.send_wechat):
                    ok, detail = send("title", "body")
                    self.assertFalse(ok)
                    self.assertIn("WECOM_TO_USER", detail)
                self.assertEqual("rejected", delivery.send_once(wechat.send_wechat, "title", "body"))
        self.http.assert_not_called()

    def test_unused_channel_warning_cannot_mask_loss_of_pushplus_receipt(self):
        with patch.dict(os.environ, WECOM_TO_USER="@all", PUSHPLUS_TOKEN="temporary"):
            for reply in ({}, TimeoutError()):
                self.http.side_effect = [reply]
                self.assertEqual("unknown", delivery.send_once(wechat.send_wechat, "title", "body"))
        self.assertEqual(2, self.http.call_count)

    def test_token_outage_retries_only_when_due_and_uses_blank_proxy_default(self):
        self.make_alarm()
        self.http.side_effect = [TimeoutError("fixture")] * 4 + [TOKEN, ACK]
        for minute in (0, 1, 6, 36):
            self.assertTrue(self.tick(minutes=minute))
            self.assertEqual("not_sent", self.row()["delivery"]["reason"])
            self.assertFalse(self.tick(minutes=minute, seconds=59))
        self.assertTrue(self.tick(minutes=96))
        self.assertNotIn("delivery", self.row())
        self.assertEqual("2026-12-19T09:00", self.row()["fire_at"])
        self.assertNotIn("fixture", self.path.read_text(encoding="utf-8"))
        calls = self.http.call_args_list
        self.assertEqual(6, len(calls))
        for call in calls[:-1]:
            self.assertTrue(call.args[0].startswith(wechat.WECOM_ORIGIN + "/cgi-bin/gettoken?"))
        self.assertEqual("owner", calls[-1].kwargs["payload"]["touser"])

    def test_lost_post_receipt_holds_only_that_occurrence(self):
        first = self.make_alarm("workday@09:00")
        self.http.side_effect = [TOKEN, TimeoutError(), TOKEN, ACK]
        self.tick()
        self.assertEqual("2026-12-21T09:00", self.row()["fire_at"])
        self.assertFalse(self.row()["fired_at"])
        self.assertEqual(first["fire_at"], self.row()["last_delivery"]["fire_at"])
        self.assertFalse(self.tick(days=2))
        self.assertTrue(self.tick(days=3))
        self.assertFalse(self.tick(days=3))
        self.assertEqual("unknown", self.row()["last_delivery"]["state"])
        self.assertEqual("2026-12-22T09:00", self.row()["fire_at"])
        self.assertEqual(4, self.http.call_count)

    def test_exhausted_rejections_do_not_disable_next_week(self):
        self.make_alarm("fri@09:00")
        with patch.object(alarms, "send_wechat", side_effect=[(False, "rejected")] * 3 + [(True, "ok")]) as send:
            for minute in (0, 1, 6):
                self.tick(minutes=minute)
            self.assertEqual("rejected", self.row()["last_delivery"]["state"])
            self.assertEqual("2026-12-25T09:00", self.row()["fire_at"])
            self.assertFalse(self.tick(days=6))
            self.assertTrue(self.tick(days=7))
            self.assertEqual(4, send.call_count)

    def test_upgrade_from_stuck_cursors_and_interrupted_attempts(self):
        first = self.make_alarm()
        for state in ("unknown", "rejected", "sending", "retry"):
            with self.subTest(state=state):
                cursor = dict(state=state, token="abandoned", attempt=3,
                              at="2026-12-18T09:00", after="2026-12-19T09:30")
                write_private_json(self.path, [dict(first, delivery=cursor)])
                with patch.object(alarms, "send_wechat", return_value=(False, "rejected")) as send:
                    self.assertFalse(self.tick(minutes=30))
                    self.assertTrue(self.tick(days=1))
                    self.assertEqual(1, self.row()["delivery"]["attempt"])
                    self.assertNotIn("token", self.row()["last_delivery"])
                    self.assertTrue(self.tick(days=35))
                    self.assertEqual("2027-01-22T09:00", self.row()["fire_at"])
                    self.assertFalse(self.tick(days=35))
                    self.assertEqual(2, send.call_count)

    def test_late_claim_after_sleep_cannot_repeat_within_same_slot(self):
        first = self.make_alarm()
        write_private_json(self.path, [dict(first, delivery=dict(
            state="sending", token="abandoned", at="2026-12-21T09:01", attempt=1))])
        self.http.side_effect = [TOKEN, ACK]
        self.assertFalse(self.tick(days=3, hours=1))
        self.assertTrue(self.tick(days=4))
        self.assertEqual("unknown", self.row()["last_delivery"]["state"])
        self.assertEqual(2, self.http.call_count)

    def test_cloud_republication_preserves_unknown_and_next_occurrence(self):
        self.make_alarm()
        vault = VaultStore(self.root / "vaults", encrypted=True).for_identity(derive_instance_id(b"a"*32)).create()
        vault.policy("enable")
        _, payload = collect_primary_state_bundle(self.root)
        apply_primary_state_bundle(vault, payload)
        self.http.side_effect = [TOKEN, TimeoutError(), TOKEN, ACK]
        cloud.tick_vault_reminders(vault, now=self.now)
        apply_primary_state_bundle(vault, dict(payload, rev_ms=payload["rev_ms"] + 1))
        self.assertFalse(cloud.tick_vault_reminders(vault, now=self.now + timedelta(hours=1)))
        self.assertTrue(cloud.tick_vault_reminders(vault, now=self.now + timedelta(days=1)))
        self.assertEqual("unknown", vault.get("mirror.json")["reminder_cursor"][0]["last_delivery"]["state"])
        self.assertEqual(4, self.http.call_count)

    def test_mail_pre_send_outage_survives_rescan_without_resurrecting_old_queue(self):
        account = dict(name="demo", user="owner", host="mail.invalid")
        scope = mail._scope(account)
        self.enterContext(patch.object(mail, "STATE_FILE", self.root / "state.json"))
        self.enterContext(patch.object(mail, "_resolve_accounts", return_value=[account]))
        self.enterContext(patch.object(mail, "load_active_rules", return_value=[(("renew",), "trial")]))
        self.enterContext(patch.object(mail, "compute_topic_fingerprint", return_value="demo"))
        item = dict(account="demo", scope=scope, keywords=["renew"], subject="renew", message_id="one")
        item["from"] = "sender"
        old = dict(item, message_id="old", delivery={"state": "unknown"})
        stale = dict(outbox=[old, item], accounts={}, seen_ids=["one", "old"], pending_followups=[])
        write_private_json(mail.STATE_FILE, stale)
        self.http.side_effect = [TimeoutError(), TOKEN, ACK, TOKEN, ACK]
        self.assertEqual((0, 2), mail.dispatch_pending("all"))
        with patch.object(mail, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now() + timedelta(hours=2)
            self.assertEqual((1, 1), mail.dispatch_pending("all"))
        mail._save_state(stale, new_hits=[dict(item, message_id="two")], strict=True)
        self.assertEqual((1, 1), mail.dispatch_pending("all"))
        state = json.loads(mail.STATE_FILE.read_text(encoding="utf-8"))
        self.assertEqual([old], state["outbox"])
        self.assertEqual(["one", "two"], [r["id"] for r in state["pending_followups"]])
        self.assertEqual(5, self.http.call_count)
