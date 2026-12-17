"""Regression cases for local delivery, relay rollout and IMAP gaps. No real user profile."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import plan_scheduler
from core import cloud_zoning, daemons
from core.identity import derive_instance_id
from core.personal_vault import VaultStore
from core.state_sync import apply_primary_state_bundle, collect_primary_state_bundle
from scripts import cloud_vault_runtime, cockpit_net_probe, mail_watch as mail, notify_wechat, remind_ctl


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.root / cloud_zoning.REMINDERS
        self.t = datetime(2026, 12, 17, 9)
        self.added = remind_ctl.add_reminder("water", "+1m", now=self.t - timedelta(minutes=1),
                                            reminders_path=self.file)
        self.push = self.enterContext(patch.object(remind_ctl, "send_wechat", return_value=(True, "ok")))

    def row(self):
        return json.loads(self.file.read_text(encoding="utf-8"))[0]

    def tick(self, minutes=0):
        return remind_ctl.tick_due_reminders(self.t + timedelta(minutes=minutes), True, self.file)

    def test_rejection_has_bounded_retries_and_no_false_success(self):
        self.push.return_value = False, "rejected"
        self.tick()
        self.assertEqual("pending", self.row()["status"])
        self.assertEqual("retry", self.row()["delivery"]["state"])
        for minute in (0, 1, 5, 6, 7, 1440):
            self.tick(minute)
        self.assertEqual(3, self.push.call_count)
        self.assertEqual("rejected", self.row()["delivery"]["state"])
        self.assertFalse(self.row()["fired_at"])

    def test_retry_completion_and_no_double_fire(self):
        self.push.side_effect = [(False, "rejected"), (True, "accepted")]
        self.tick()
        self.tick(1)
        self.tick(2)
        self.assertEqual(2, self.push.call_count)
        self.assertEqual("done", self.row()["status"])

    def test_timeout_or_restart_does_not_trigger_second_send(self):
        self.push.side_effect = TimeoutError()
        self.tick()
        self.tick(15)
        self.assertEqual("unknown", self.row()["delivery"]["state"])
        self.push.assert_called_once()

    def test_cancel_during_send_and_reentrant_tick(self):
        def slow(*args, **kwargs):
            self.assertFalse(self.tick())
            self.assertEqual(1, remind_ctl.cancel_reminder("water", self.file))
            return True, "ok"
        self.push.side_effect = slow
        self.tick()
        self.assertEqual([], remind_ctl.list_reminders(True, self.file))
        self.push.assert_called_once()

    def test_reminders_not_blocked_by_busy_model_or_game(self):
        with (patch.object(remind_ctl, "tick_due_reminders") as clock,
              patch.object(plan_scheduler, "tick_special_dates_local"),
              patch.object(plan_scheduler, "is_fullscreen_or_game_active", return_value=(True, "")),
              patch.object(plan_scheduler, "collect_due_plans", return_value=[{"mode": "agent_prompt"}]),
              patch.object(plan_scheduler, "outbox_sync") as outbox):
            for busy in (True, False):
                orch = Mock()
                orch._any_busy.return_value = busy
                plan_scheduler.tick_local_plans(orch, lambda: False, data_dir=self.root)
                orch.submit.assert_not_called()
            self.assertEqual(2, clock.call_count)
            outbox.claim_local_occurrence.assert_not_called()

    def test_cloud_ack_survives_republication(self):
        vault = VaultStore(self.root / "vaults", encrypted=True).for_identity(derive_instance_id(b"a"*32)).create()
        vault.policy("enable")
        _, payload = collect_primary_state_bundle(self.root)
        apply_primary_state_bundle(vault, payload)
        self.push.side_effect = [(False, "rejected"), (True, "ok")]
        cloud_vault_runtime.tick_vault_reminders(vault, now=self.t)
        cursor = vault.get("mirror.json")["reminder_cursor"][0]
        self.assertEqual("retry", cursor["delivery"]["state"])
        apply_primary_state_bundle(vault, dict(payload, rev_ms=payload["rev_ms"] + 1))
        for m in (0, 1, 2):
            cloud_vault_runtime.tick_vault_reminders(vault, now=self.t + timedelta(minutes=m))
        self.assertEqual(2, self.push.call_count)
        self.assertEqual("done", vault.get("mirror.json")["reminder_cursor"][0]["status"])


class RelayTests(unittest.TestCase):
    def test_legacy_health_success_does_not_hide_missing_protocol(self):
        with (patch.object(cockpit_net_probe, "get_relay_settings", return_value=("https://test.invalid", False)),
              patch.object(cockpit_net_probe, "_http_probe", side_effect=[(200, None, {}), (404, None, None)]) as probe):
            self.assertEqual("relay_version", cockpit_net_probe._peer_check(None, None)["issue"])
            self.assertEqual(b"{}", probe.call_args.kwargs["data"])

    def test_no_plaintext_push_or_wake(self):
        env = dict(WECOM_PROXY_URL="http://relay.invalid", WECOM_AGENT_ID="1", WECOM_SECRET="x",
                   WECOM_CORP_ID="x", WECOM_TO_USER="demo", JARVIS_MOBILE_TOKEN="x")
        with (patch.dict(os.environ, env), patch("app.config.load_dotenv"), patch.object(daemons, "is_skill_lit", return_value=True),
              patch.object(daemons, "get_cloud_base_url", return_value="http://relay.invalid"),
              patch.object(notify_wechat, "_http_json") as post, patch.object(notify_wechat, "send_pushplus") as alternate):
            self.assertFalse(daemons.should_start_wake_sentinel())
            self.assertFalse(notify_wechat.send_wechat("notice", "synthetic", single_recipient=True)[0])
            post.assert_not_called()
            alternate.assert_not_called()


class MailTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.account = dict(name="demo", host="mail.invalid", user="demo", secret="fake")
        self.enterContext(patch.object(mail, "STATE_FILE", root / "state.json"))
        self.enterContext(patch.object(mail, "TODAY_FILE", root / "unavailable.md"))
        self.enterContext(patch.object(mail, "_resolve_accounts", return_value=[self.account]))
        self.enterContext(patch.object(mail, "load_active_rules", return_value=[(("renew",), "renewal")]))
        self.imap = self.enterContext(patch.object(mail.imaplib, "IMAP4_SSL")).return_value
        self.imap.select.return_value = "OK", []
        self.imap.response.return_value = "UIDVALIDITY", [b"1"]
        self.imap.uid.side_effect = self.request
        self.notify = self.enterContext(patch.object(mail, "send_wechat", return_value=(True, "ok")))
        self.enterContext(patch.object(mail, "compute_topic_fingerprint", return_value="synthetic"))
        self.summary = self.enterContext(patch.object(mail, "summarize_email_isolated"))
        self.messages = {1: "renew"}
        self.criteria = []

    def request(self, command, *args):
        if command == "search":
            self.criteria.append(args[1])
            return "OK", [" ".join(map(str, self.messages)).encode()]
        uid, query = args
        self.assertIn("BODY.PEEK[HEADER.FIELDS", query)
        msg = EmailMessage()
        msg["Subject"] = self.messages[int(uid)]
        msg["From"] = "a@example.com"
        msg["Date"] = format_datetime(datetime.now(timezone.utc) - timedelta(hours=6))
        msg["Message-ID"] = "<" + uid + "@example.invalid>"
        msg.set_content("must not leave the mailbox")
        return "OK", [(b"header", msg.as_bytes())]

    def test_overnight_and_41st_message(self):
        self.messages.update({i: "normal" for i in range(2, 42)})
        status, hits = mail.check_mailbox(2)
        self.assertEqual(("OK", 1), (status, len(hits)))
        self.assertNotIn("must not leave", mail.STATE_FILE.read_text(encoding="utf-8"))
        self.assertFalse(mail.check_mailbox(2)[1])
        self.assertIn("UID 42:*", self.criteria[-1])
        self.summary.assert_not_called()
        self.imap.select.assert_called_with("INBOX", readonly=True)

    def test_changed_uidvalidity_and_new_account(self):
        mail.check_mailbox()
        self.imap.response.return_value = "UIDVALIDITY", [b"2"]
        self.messages = {1: "renew"}
        self.assertFalse(mail.check_mailbox()[1])
        self.assertIn("SINCE", self.criteria[-1])
        self.account["user"] = "different"
        self.assertEqual(1, len(mail.check_mailbox()[1]))

    def test_failed_scan_does_not_consume_uid(self):
        self.imap.uid.side_effect = [("OK", [b"1"]), ("NO", [])]
        self.assertNotEqual("OK", mail.check_mailbox()[0])
        self.imap.uid.side_effect = self.request
        self.assertEqual(1, len(mail.check_mailbox()[1]))

    def test_partial_error_healthy_mailbox_and_pending_delivery(self):
        with (patch.object(mail, "_resolve_accounts", return_value=[dict(self.account, name="down"), self.account]),
              patch.object(mail.imaplib, "IMAP4_SSL", side_effect=[OSError(), self.imap])):
            status, matches = mail.check_mailbox()
            self.assertIn("ERR_down", status)
            self.assertEqual(1, len(matches))
        self.notify.return_value = False, "rejected"
        self.assertEqual((0, 1), mail.dispatch_pending("all"))
        state = mail._load_state()
        self.assertFalse(state["pending_followups"])
        self.assertFalse(mail.check_mailbox()[1])
        self.notify.return_value = True, "ok"
        with patch.object(mail, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now() + timedelta(minutes=2)
            self.assertEqual((1, 0), mail.dispatch_pending("all"))
        self.assertEqual(1, len(mail._load_state()["pending_followups"]))
        self.assertEqual((0, 0), mail.dispatch_pending("all"))

    def test_dropped_response_is_not_automatically_retried(self):
        mail.check_mailbox()
        self.notify.side_effect = TimeoutError()
        self.assertEqual((0, 1), mail.dispatch_pending("all"))
        self.assertEqual((0, 1), mail.dispatch_pending("all"))
        self.notify.assert_called_once()
        self.assertEqual("unknown", mail._load_state()["outbox"][0]["delivery"]["state"])
        self.assertFalse(mail._load_state()["pending_followups"])

    def test_incomplete_page_continues_at_first_unprocessed_uid(self):
        self.messages = {i: ("renew" if i == 257 else "normal") for i in range(1, 258)}
        self.assertEqual([], mail.check_mailbox()[1])
        self.assertEqual(1, len(mail.check_mailbox()[1]))
        self.assertIn("UID 257:*", self.criteria[-1])

    def test_muted_rule_blocks_retry_and_followup(self):
        mail.check_mailbox()
        with patch.object(mail, "load_active_rules", return_value=[]):
            mail.dispatch_pending("all")
        self.notify.assert_not_called()
        self.assertFalse(mail._load_state()["pending_followups"])

    def test_new_message_does_not_starve_previous_followup(self):
        now = datetime(2026, 12, 17, 14)
        mail.register_hits_for_followup([{"message_id": "previous", "subject": "earlier"}],
                                        now=now-timedelta(hours=5))
        with (patch.object(mail, "datetime", wraps=datetime) as clock,
              patch.object(mail, "append_blackbox"), patch("builtins.print")):
            clock.now.return_value = now
            self.assertEqual(0, mail._scan(Mock(since_hours=2, account="all", stateless=False,
                                               notify=True, allow_model_summary=False)))
        self.assertEqual(2, self.notify.call_count)
        self.assertEqual([1, 0], [item["followup_count"] for item in mail._load_state()["pending_followups"]])


class RecoveryTests(unittest.TestCase):
    def test_stale_claim_after_process_death_needs_review(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = datetime(2026, 12, 17, 9)
        path = root / "reminders.json"
        remind_ctl.add_reminder("sample", "+1m", now=t, reminders_path=path)
        with patch.object(remind_ctl, "send_wechat", side_effect=SystemExit(2)) as push:
            with self.assertRaises(SystemExit):
                remind_ctl.tick_due_reminders(t+timedelta(minutes=1), True, path)
            self.assertFalse(remind_ctl.tick_due_reminders(t+timedelta(hours=3), True, path))
            push.assert_called_once()
        self.assertEqual("sending", remind_ctl.list_reminders(False, path)[0]["delivery"]["state"])

    def test_recurring_alarm_only_advances_after_acceptance(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = datetime(2026, 12, 17, 9)
        path = root / "reminders.json"
        first = remind_ctl.add_reminder("recurring", "daily@09:10", now=t, reminders_path=path)
        with patch.object(remind_ctl, "send_wechat", side_effect=[(False, "rejected"), (True, "ok")]):
            remind_ctl.tick_due_reminders(t+timedelta(minutes=10), True, path)
            self.assertEqual(first["fire_at"], remind_ctl.list_reminders(False, path)[0]["fire_at"])
            remind_ctl.tick_due_reminders(t+timedelta(minutes=11), True, path)
        self.assertEqual("2026-12-18T09:10", remind_ctl.list_reminders(False, path)[0]["fire_at"])

    def test_clock_and_model_have_separate_work(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (patch.object(remind_ctl, "tick_due_reminders") as clock,
              patch.object(plan_scheduler, "tick_special_dates_local"),
              patch.object(plan_scheduler, "is_fullscreen_or_game_active", return_value=(False, "")),
              patch.object(plan_scheduler, "is_skill_lit", return_value=True),
              patch.object(plan_scheduler, "collect_due_plans", return_value=[
                  dict(id="A", mode="static_remind"), dict(id="B", mode="agent_prompt")]),
              patch.object(plan_scheduler, "outbox_sync") as outbox,
              patch("core.state_sync.tick_primary_state_sync")):
            orch = Mock()
            orch._any_busy.return_value = False
            outbox.claim_local_occurrence.return_value = None
            plan_scheduler.tick_local_plans(orch, lambda: False, data_dir=root, lane="clock")
            self.assertEqual("A", outbox.claim_local_occurrence.call_args.args[0])
            outbox.sync_outbox_receipts.assert_not_called()
            plan_scheduler.tick_local_plans(orch, lambda: False, data_dir=root, lane="model")
            self.assertEqual("B", outbox.claim_local_occurrence.call_args.args[0])
            clock.assert_called_once()

    def test_wecom_unrecognized_ack_is_not_accepted(self):
        env = dict(WECOM_PROXY_URL="https://relay.invalid", WECOM_AGENT_ID="1", WECOM_SECRET="x",
                   WECOM_CORP_ID="x", WECOM_TO_USER="demo", JARVIS_MOBILE_TOKEN="x")
        with (patch.dict(os.environ, env), patch("app.config.load_dotenv"),
              patch.object(notify_wechat, "_http_json", side_effect=[{"errcode": 0, "access_token": "x"}, {}])):
            ok, detail = notify_wechat.send_wechat("notice", "synthetic", single_recipient=True)
            self.assertFalse(ok)
            self.assertIn("UNCERTAIN", detail)
