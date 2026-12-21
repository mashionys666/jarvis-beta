"""Synthetic scheduled plans, individual WeCom delivery and group chat independence."""
from datetime import datetime, timedelta
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import plan_scheduler
from app.peer_bridge import PeerRelayClient, PeerRelayError
from core import cron_plans
from core.bg_tasks import drain_bg_notifications
from core.schedule import outbox_sync
from core.schedule import fresh
from scripts import cloud_peer_wecom, notify_wechat


class ScheduledTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.base)}))
        self.now = datetime(2026, 12, 11, 9)
        self.plan = cron_plans.add_plan("Daily", "daily@08:00", "agent_prompt", "synthetic topic",
                                        start_date="2026-12-11", data_dir=self.base)
        self.orch = Mock()
        self.orch._any_busy.return_value = False
        self.orch.submit.side_effect = lambda q, done, err, **kw: done("sample\n[PLAN_PROGRESS: day one]")
        self.enterContext(patch.object(plan_scheduler, "is_skill_lit", return_value=True))
        self.enterContext(patch.object(plan_scheduler, "is_fullscreen_or_game_active", return_value=(False, "")))
        self.enterContext(patch("core.state_sync.tick_primary_state_sync"))
        self.push = self.enterContext(patch.object(notify_wechat, "send_wechat"))

    def tick(self, seconds=0):
        plan_scheduler.tick_local_plans(self.orch, lambda: False, now=self.now + timedelta(seconds=seconds),
                                        lane="model", data_dir=self.base)
        return cron_plans.list_plans(self.base)[0]

    def test_failed_before_send_retries_same_draft_without_regenerating(self):
        self.push.side_effect = [(False, "WECOM_PRE_SEND_UNAVAILABLE"), (True, "WECOM_OK")]
        self.assertEqual(self.tick()["last_run_date"], "")
        self.assertEqual(self.tick(59)["step_count"], 0)
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.tick(60)["progress"], "day one")
        self.assertEqual(self.tick(122)["step_count"], 1)
        self.assertEqual(self.push.call_args_list[0], self.push.call_args_list[1])
        self.orch.submit.assert_called_once()

    def test_daily_source_uses_desktop_and_actual_publication_times_even_after_days_offline(self):
        from email.utils import formatdate

        plan = cron_plans.set_plan_source(self.plan["id"], "ai", "robot|vision", data_dir=self.base)
        now = self.now + timedelta(days=4)
        def item(title, age, link):
            date = formatdate(now.timestamp() - age, usegmt=True)
            return f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate></item>"
        data = ("<rss>" + item("robot latest", 100, "https://arxiv.org/abs/1") +
                item("robot stale", 90000, "https://arxiv.org/abs/2") +
                item("robot future", -20, "https://arxiv.org/abs/3") +
                item("robot fake", 5, "https://arxiv.org.elsewhere.invalid/") +
                item("unrelated", 70, "https://arxiv.org/abs/4") + "</rss>").encode()
        self.push.side_effect = [(False, "WECOM_PRE_SEND_UNAVAILABLE"), (True, "accepted")]
        with patch.object(fresh, "_fetch", return_value=data) as fetch:
            self.assertIsNone(outbox_sync._next_due(plan, now))
            self.assertFalse(plan_scheduler.prebake_upcoming_plans(self.orch, lambda: False, now=self.now,
                                                               data_dir=self.base, client=Mock()))
            fetch.assert_not_called()
            self.assertNotIn("checked_at", self.tick(4 * 86400))
            current = self.tick(4 * 86400 + 70)
            fetch.assert_called_once_with(fresh.FEEDS["ai"][1])
        self.assertEqual(current["checked_at"], now.timestamp())
        self.assertEqual(current["step_count"], 1)
        self.assertEqual(current["last_run_date"], now.date().isoformat())
        self.assertEqual(self.push.call_args_list[0], self.push.call_args_list[1])
        self.orch.submit.assert_not_called()
        body = self.push.call_args.args[1]
        self.assertIn("robot latest", body)
        self.assertIn("https://arxiv.org/abs/1", body)
        for marker in ("fake", "unrelated", "stale", "future"):
            self.assertNotIn(marker, body)

    def test_bad_source_never_submits_the_filter_as_content(self):
        with self.assertRaises(ValueError):
            cron_plans.set_plan_source(self.plan["id"], "https://localhost/", "*", data_dir=self.base)
        cron_plans.set_plan_source(self.plan["id"], "tech", "*", data_dir=self.base)
        with patch.object(fresh, "_fetch", side_effect=[TimeoutError(), b"<!DOCTYPE rss>", b"<rss/>"]) as fetch:
            for seconds in (0, 60, 300, 2100, 2200):
                self.assertFalse(self.tick(seconds)["last_run_date"])
        self.assertEqual(fetch.call_count, 3)
        self.push.assert_not_called()
        self.orch.submit.assert_not_called()
        self.assertIn("无法核实", str(drain_bg_notifications(data_dir=self.base)))
        self.assertNotIn("sample", outbox_sync._path(self.base).read_text(encoding="utf-8"))

    def test_retry_cannot_move_private_text_to_a_different_account(self):
        self.push.return_value = (False, "WECOM_PRE_SEND_UNAVAILABLE")
        with patch.dict(os.environ, WECOM_TO_USER="original"):
            self.tick()
        with patch.dict(os.environ, WECOM_TO_USER="changed"):
            self.assertEqual(self.tick(70)["step_count"], 0)
        self.push.assert_called_once()
        self.assertNotIn("sample", outbox_sync._path(self.base).read_text(encoding="utf-8"))

    def test_lost_reply_does_not_resubmit_or_block_tomorrow(self):
        self.push.side_effect = [TimeoutError(), (True, "accepted")]
        self.assertEqual(self.tick()["step_count"], 0)
        self.tick(600)
        self.push.assert_called_once()
        self.assertIn("回执不完整", str(drain_bg_notifications(data_dir=self.base)))
        self.assertEqual(self.tick(86400)["step_count"], 1)
        self.assertEqual(self.push.call_count, 2)

    def test_concurrent_claim_and_cloud_delegation_cannot_double_send(self):
        plan_id = self.plan["id"]
        self.assertTrue(outbox_sync.claim_local_occurrence(plan_id, self.now, data_dir=self.base))
        self.assertFalse(outbox_sync.claim_local_occurrence(plan_id, self.now, data_dir=self.base))
        prepared = Mock(images=[], progress="progress")
        prepared.chunks_with_title.return_value = ["body"]
        self.assertIsNone(outbox_sync._reserve(self.plan, self.now, prepared, self.base, today="2026-12-11"))

    def test_deferred_draft_is_never_replayed(self):
        self.push.return_value = (False, "WECOM_PRE_SEND_UNAVAILABLE")
        self.tick()
        cron_plans.defer_plan(self.plan["id"], 1, data_dir=self.base, today=self.now.date())
        self.tick(300)
        self.push.assert_called_once()
        self.assertNotIn("sample", outbox_sync._path(self.base).read_text(encoding="utf-8"))

    def test_chat_only_does_not_sync_or_cancel_personal_plans(self):
        with patch("core.peer_settings.get_relay_settings", return_value=("https://example.invalid", False)), \
                patch.object(outbox_sync, "_client") as relay:
            outbox_sync.sync_outbox_receipts(data_dir=self.base)
            outbox_sync.cancel_plan_outbox(self.plan["id"], data_dir=self.base, client=Mock())
            relay.assert_not_called()

    def test_disconnected_before_handshake_releases_local_delivery_authority(self):
        clock = self.now - timedelta(hours=2)
        client = Mock(_transport_key=None)
        client.post.side_effect = PeerRelayError(0, "unreachable")
        self.assertEqual(plan_scheduler.prebake_upcoming_plans(self.orch, lambda: False, data_dir=self.base,
                                                          client=client, now=clock), 0)
        self.assertEqual(client.post.call_count, 1)
        self.assertTrue(outbox_sync.claim_local_occurrence(self.plan["id"], self.now, data_dir=self.base))

    def test_unrecognized_receipt_cannot_advance_a_local_plan(self):
        client = Mock()
        client.post.return_value = {"receipts": [{"plan_id": self.plan["id"], "item_id": "unknown",
                                                   "due_key": "2026-12-11", "progress": "not sent"}]}
        self.assertEqual(outbox_sync.sync_outbox_receipts(client=client, data_dir=self.base, now=self.now), [])
        self.assertEqual(cron_plans.list_plans(self.base)[0]["step_count"], 0)

    def test_fixing_unavailable_feed_can_resume_today_but_uncertain_delivery_cannot(self):
        plan_id = self.plan["id"]
        cron_plans.set_plan_source(plan_id, "tech", "*", data_dir=self.base)
        with patch.object(fresh, "_fetch", side_effect=TimeoutError()):
            self.tick()
        cron_plans.set_plan_source(plan_id, "ai", "*", data_dir=self.base)
        with patch.object(fresh, "collect", return_value="article") as check:
            self.push.side_effect = TimeoutError()
            self.tick(1)
            cron_plans.set_plan_source(plan_id, "github", "*", data_dir=self.base)
            self.tick(10)
            check.assert_called_once()
            self.push.assert_called_once()

    def test_overdue_cloud_handoff_without_receipt_warns_once_and_stays_delegated(self):
        prepared = Mock(images=[], progress="progress")
        prepared.chunks_with_title.return_value = ["body"]
        prepared.hud_notice.return_value = {"text": "local copy", "raw_markdown": "raw", "images": []}
        key, _ = outbox_sync._reserve(self.plan, self.now, prepared, self.base, today="2026-12-11")
        for offset in (660, 720):
            outbox_sync.sync_outbox_receipts(data_dir=self.base, now=self.now + timedelta(seconds=offset))
        self.assertTrue(outbox_sync.has_delegated_occurrence(self.plan["id"], "2026-12-11", data_dir=self.base))
        self.assertEqual(len(drain_bg_notifications(data_dir=self.base)), 1)
        client = Mock()
        client.post.return_value = {"receipts": [{"item_id": key, "plan_id": self.plan["id"],
                                                   "due_key": "2026-12-11", "progress": "finished"}]}
        outbox_sync.sync_outbox_receipts(data_dir=self.base, now=self.now, client=client)
        self.assertEqual(cron_plans.list_plans(self.base)[0]["progress"], "finished")
        self.assertFalse(drain_bg_notifications(data_dir=self.base))

    def test_unbound_wechat_still_receives_group_messages(self):
        c = PeerRelayClient("https://example.invalid", data_dir=self.base)
        with patch.object(c, "post", side_effect=[PeerRelayError(403, "tenant_required"),
                                                  {"envelopes": ["paired"]}]) as send:
            reply = c.poll(True)
            self.assertEqual(reply, {"envelopes": ["paired"], "wechat_unavailable": True})
            self.assertEqual([call.args[0] for call in send.call_args_list], ["/api/tenant/poll", "/api/diplomat/inbox"])
        with patch.object(c, "post", side_effect=PeerRelayError(403, "bad_signature")) as send:
            with self.assertRaises(PeerRelayError):
                c.poll(True)
            send.assert_called_once()

    def test_preflight_is_distinct_from_a_lost_relay_response(self):
        with patch.object(notify_wechat, "get_relay_settings", return_value=("https://example.invalid", True)), \
                patch("app.peer_bridge.PeerRelayClient") as client:
            client.return_value.post.side_effect = PeerRelayError(0, "timeout")
            for key, expected in [(None, "WECOM_PRE_SEND_UNAVAILABLE"), ("pinned", "UNCERTAIN")]:
                client.return_value._transport_key = key
                self.assertTrue(notify_wechat._send_tenant_push("title", "body")[1].startswith(expected))

    def test_incomplete_or_invalid_wecom_receipt_is_not_success(self):
        for value in (None, 1, False):
            adapter = Mock()
            adapter.push.return_value = value
            self.assertFalse(cloud_peer_wecom.push_delivery(adapter, {"slot": "fixture"}, ["text"], []))
        for reply in (None, {}, {"errcode": False}, {"errcode": 0, "invaliduser": "x"},
                      {"errcode": 0, "unlicenseduser": "x"}):
            with patch.object(cloud_peer_wecom, "_http_json", return_value=reply):
                self.assertFalse(cloud_peer_wecom.TenantWeCom._send("", {}, "test"))

    def test_token_timeout_never_replays_message(self):
        tenant = dict(wecom_corp_id="x", wecom_secret="y", owner_userid="z", wecom_agent_id="1")
        with patch.object(cloud_peer_wecom, "_http_json", side_effect=[
                TimeoutError(), {"errcode": 0, "access_token": "fixture"}, TimeoutError()]) as post:
            self.assertFalse(cloud_peer_wecom.push_owner(cloud_peer_wecom.TenantWeCom(), tenant, "sample"))
        self.assertEqual(sum("/message/send" in call.args[0] for call in post.call_args_list), 1)
