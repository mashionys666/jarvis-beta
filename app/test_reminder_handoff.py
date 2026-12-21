"""No real credentials, user records, message recipients or external connections."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase, mock

from core import cloud_zoning as zoning, state_sync
from app import plan_scheduler
from core.identity import derive_instance_id, write_private_json
from core.personal_vault import VaultStore
from core.schedule import outbox_sync
from scripts import cloud_vault_runtime, remind_ctl


class HandoffTests(TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.root = tmp / "desktop"
        self.path = self.root / zoning.REMINDERS
        self.vault = VaultStore(tmp / "vaults", encrypted=True).for_identity(derive_instance_id(b"x" * 32)).create()
        self.vault.policy("enable")
        self.enterContext(mock.patch("core.peer_settings.get_relay_settings", return_value=("sealed.test", False)))
        self.send = self.enterContext(mock.patch.object(remind_ctl, "send_reminder", return_value="accepted"))
        self.client = mock.Mock()
        self.client.post.side_effect = self.post
        self.now = datetime(2026, 12, 18, 8, 30)

    def post(self, path, data, timeout):
        self.assertEqual(state_sync._STATE_SYNC_ROUTE, path)
        if data == {"check": True}:
            return state_sync.primary_sync_status(self.vault)
        return state_sync.apply_primary_state_bundle(self.vault, data, network=True)

    def add(self, label="synthetic", daily=False, cloud=True):
        return remind_ctl.add_reminder(label, "daily@08:30" if daily else "+1m",
                                       self.now - timedelta(minutes=1), self.path, cloud=cloud)

    def sync(self):
        return state_sync.tick_primary_state_sync(data_dir=self.root, client=self.client, min_interval_sec=0)

    def rows(self):
        return remind_ctl.list_reminders(True, self.path)

    def cloud(self, now=None):
        return cloud_vault_runtime.tick_vault_reminders(self.vault, now=self.now if now is None else now,
                                                       require_handoff=True)

    def desktop(self, now=None):
        return remind_ctl.tick_due_reminders(now or self.now, True, self.path)

    def test_explicit_projection_only_and_configuration_veto(self):
        self.add("approved")
        self.add("private_alarm", cloud=False)
        write_private_json(self.root / zoning.DATES, {"items": [dict(title="private_date", month=12, day=18)]})
        veto = self.root / state_sync._LOCAL_ONLY
        veto.touch()
        self.assertFalse(self.sync())
        self.client.post.assert_not_called()
        with mock.patch("core.schedule.outbox_sync.collect_due_alerts") as collect:
            self.assertEqual(plan_scheduler.prebake_upcoming_plans(None, lambda: False, client=self.client,
                                                               data_dir=self.root, now=self.now), 0)
            collect.assert_not_called()
        veto.unlink()
        self.assertTrue(self.sync())
        payload = self.client.post.call_args.args[1]
        self.assertIn("approved", str(payload))
        self.assertNotIn("private_alarm", str(payload))
        self.assertNotIn("private_date", str(payload))
        self.assertNotIn("approved", str(state_sync.primary_sync_status(self.vault)))
        self.assertNotIn(b"approved", self.vault.record("mirror.json").read_bytes())
        self.assertEqual([r["text"] for r in self.desktop()], ["private_alarm"])
        self.assertEqual([r["text"] for r in self.cloud()], ["approved"])

    def test_legacy_device_cannot_seize_or_revoke(self):
        self.add()
        old = state_sync.collect_primary_state_bundle(self.root)[1]
        self.client.post.side_effect = None
        self.client.post.return_value = {"enabled": True, "primary": True}
        self.assertFalse(self.sync())
        self.client.post.assert_called_once()
        self.assertNotIn("handoff", self.rows()[0])
        with self.assertRaises(ValueError):
            state_sync.apply_primary_state_bundle(self.vault, old, network=True)
        state_sync.apply_primary_state_bundle(self.vault, old)
        self.assertFalse(self.cloud())
        self.client.post.side_effect = self.post
        with mock.patch("core.state_sync.time.time", return_value=2100000000):
            self.assertTrue(self.sync())
        with self.assertRaises(ValueError):
            state_sync.apply_primary_state_bundle(self.vault, {"files": {}, "rev_ms": old["rev_ms"] + 10000},
                                                  network=True)
        self.assertTrue(self.cloud())
        self.send.assert_called_once()

    def test_offline_takeover_reconnect_and_duplicate_publication(self):
        self.add()
        self.assertTrue(self.sync())
        payload = self.client.post.call_args.args[1]
        self.assertEqual(self.rows()[0]["handoff"]["state"], "held")
        self.assertTrue(self.cloud())
        state_sync.apply_primary_state_bundle(self.vault, payload, network=True)
        self.assertFalse(self.cloud())
        self.assertFalse(self.desktop())
        self.assertTrue(self.sync())
        self.assertEqual(self.rows()[0]["status"], "done")
        self.assertFalse(self.desktop())
        self.assertFalse(self.cloud())
        self.send.assert_called_once()

    def test_lost_response_after_commit_never_reopens_local_channel(self):
        self.add()
        def lose_ack(path, data, timeout):
            result = self.post(path, data, timeout)
            if "files" in data:
                raise TimeoutError()
            return result
        self.client.post.side_effect = lose_ack
        self.assertFalse(self.sync())
        self.assertEqual(self.rows()[0]["handoff"]["state"], "pending")
        self.assertFalse(self.desktop())
        self.assertTrue(self.cloud())
        self.client.post.side_effect = self.post
        with mock.patch("core.state_sync.time.time", return_value=2100000000):
            self.assertTrue(self.sync())
        self.assertEqual(self.rows()[0]["status"], "done")
        self.send.assert_called_once()

    def test_real_desktop_queue_waits_for_receipt_on_late_wake(self):
        self.add()
        self.assertTrue(self.sync())
        self.assertTrue(self.cloud())
        late = self.now + timedelta(hours=6)
        with (mock.patch.object(remind_ctl, "_reminders_file", return_value=self.path),
              mock.patch("core.bg_tasks.enqueue_bg_notification") as hud):
            remind_ctl.tick_due_reminders(late)
            self.assertTrue(self.sync())
            remind_ctl.tick_due_reminders(late + timedelta(minutes=5))
            hud.assert_not_called()
        self.send.assert_called_once()

    def test_missing_receipt_shows_one_local_fallback_per_slot_no_phone_replay(self):
        self.add(daily=True)
        self.assertTrue(self.sync())
        with (mock.patch.object(remind_ctl, "_reminders_file", return_value=self.path),
              mock.patch("core.bg_tasks.enqueue_bg_notification") as hud):
            for day in (0, 1):
                due = self.now + timedelta(days=day)
                for seconds in (0, 30, 89):
                    remind_ctl.tick_due_reminders(due + timedelta(seconds=seconds))
                self.assertEqual(hud.call_count, day)
                for seconds in (90, 120, 210):
                    remind_ctl.tick_due_reminders(due + timedelta(seconds=seconds))
                self.assertEqual(hud.call_count, day + 1)
            self.assertNotEqual(*(call.kwargs["notification_id"] for call in hud.call_args_list))
        self.send.assert_not_called()

    def test_confirmed_cloud_failure_is_visible_without_waiting(self):
        self.add()
        self.assertTrue(self.sync())
        self.send.return_value = "rejected"
        self.cloud()
        self.sync()
        with (mock.patch.object(remind_ctl, "_reminders_file", return_value=self.path),
              mock.patch("core.bg_tasks.enqueue_bg_notification") as hud):
            remind_ctl.tick_due_reminders(self.now)
            remind_ctl.tick_due_reminders(self.now)
            hud.assert_called_once()
        self.send.assert_called_once()

    def test_confirmed_release_cancel_and_reschedule(self):
        first = self.add("first")
        second = self.add("second")
        self.add("third")
        self.assertTrue(self.sync())
        self.assertTrue(remind_ctl.return_to_desktop(first["id"], self.path))
        self.assertEqual(remind_ctl.cancel_reminder(second["id"], self.path), 1)
        rows = self.rows()
        next(r for r in rows if r["text"] == "third")["fire_at"] = "2026-12-18T09:30"
        write_private_json(self.path, rows)
        self.assertFalse(self.desktop())
        self.assertTrue(self.sync())
        self.assertEqual([r["text"] for r in self.desktop()], ["first"])
        self.assertFalse(self.cloud())
        self.assertEqual([r["text"] for r in self.cloud(self.now + timedelta(hours=1))], ["third"])
        self.assertEqual(self.send.call_count, 2)

    def test_concurrent_release_cannot_clobber_inflight_send(self):
        alarm = self.add()
        self.assertTrue(self.sync())
        self.assertTrue(remind_ctl.return_to_desktop(alarm["id"], self.path))
        def race(path, data, timeout):
            if "files" in data:
                self.cloud()
            return self.post(path, data, timeout)
        self.client.post.side_effect = race
        self.assertFalse(self.sync())
        self.assertFalse(self.desktop())
        self.client.post.side_effect = self.post
        with mock.patch("core.state_sync.time.time", return_value=2100000000):
            self.assertTrue(self.sync())
        self.assertFalse(self.desktop())
        self.send.assert_called_once()

    def test_cloud_and_desktop_workers_race_one_occurrence(self):
        self.add()
        self.assertTrue(self.sync())
        barrier = Barrier(8)
        def race(n):
            barrier.wait(timeout=6)
            return self.desktop() if n % 2 else self.cloud()
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(race, range(8)))
        self.assertEqual(sum(map(len, results)), 1)
        self.send.assert_called_once()

    def test_delayed_reconnect_does_not_reset_daily_cursor(self):
        self.add(daily=True)
        self.assertTrue(self.sync())
        self.send.side_effect = ["unknown", "accepted", "accepted"]
        self.cloud()
        self.assertFalse(self.cloud(self.now + timedelta(minutes=2)))
        self.cloud(self.now + timedelta(days=1))
        self.assertFalse(self.desktop(self.now + timedelta(days=1)))
        self.assertTrue(self.sync())
        self.assertEqual(self.rows()[0]["fire_at"], "2026-12-20T08:30")
        self.assertFalse(self.cloud(self.now + timedelta(days=1)))
        self.cloud(self.now + timedelta(days=2))
        self.assertEqual(self.send.call_count, 3)

    def test_local_claim_wins_before_publication(self):
        self.add()
        def during_send(*_):
            self.assertTrue(self.sync())
            self.assertFalse(self.cloud())
            return "accepted"
        self.send.side_effect = during_send
        self.desktop()
        self.assertFalse(self.cloud())
        self.send.assert_called_once()

    def test_disconnected_before_handshake_keeps_local_sender(self):
        self.add()
        self.client.post.side_effect = TimeoutError
        self.assertFalse(self.sync())
        self.assertTrue(self.desktop())
        self.assertFalse(self.cloud())
        self.send.assert_called_once()

    def test_windows_busy_receipt_file_retries_replace_not_delivery(self):
        import os
        if os.name != "nt":
            self.skipTest("Windows file sharing")
        self.add(cloud=False)
        replace = os.replace
        denied = []

        def temporarily_busy(src, dst):
            if dst == self.path and self.send.called and not denied:
                denied.append(True)
                raise PermissionError("receipt temporarily open")
            return replace(src, dst)

        with mock.patch("core.file_store.os.replace", side_effect=temporarily_busy):
            self.assertTrue(self.desktop())
            self.assertFalse(self.desktop())
        self.assertEqual(denied, [True])
        self.send.assert_called_once()
        self.assertEqual(self.rows()[0]["status"], "done")


    def test_unknown_send_cannot_be_released_as_a_fresh_local_occurrence(self):
        row = self.add()
        self.assertTrue(self.sync())
        self.send.return_value = "unknown"
        self.cloud()
        self.assertTrue(remind_ctl.return_to_desktop(row["id"], self.path))
        self.assertTrue(self.sync())
        self.assertFalse(self.desktop())
        self.assertEqual(self.rows()[0]["delivery"]["state"], "unknown")
        self.send.assert_called_once()

    def test_confirmed_release_lost_response_is_reconciled(self):
        row = self.add()
        self.assertTrue(self.sync())
        self.assertTrue(remind_ctl.return_to_desktop(row["id"], self.path))
        def lose_ack(path, data, timeout):
            result = self.post(path, data, timeout)
            if "files" in data:
                raise TimeoutError()
            return result
        self.client.post.side_effect = lose_ack
        self.assertFalse(self.sync())
        self.assertFalse(self.desktop())
        self.assertFalse(self.cloud())
        self.client.post.side_effect = self.post
        with mock.patch("core.state_sync.time.time", return_value=2100000000):
            self.sync()
        self.assertTrue(self.desktop())
        self.send.assert_called_once()


class DateRouteTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.now = datetime(2026, 12, 18, 8, 30)
        self.client = mock.Mock()
        self.enterContext(mock.patch.object(outbox_sync, "is_skill_lit", return_value=False))
        self.enterContext(mock.patch.object(outbox_sync, "format_special_dates_alerts", return_value="synthetic"))
        self.collect = self.enterContext(mock.patch.object(outbox_sync, "collect_due_alerts", return_value=[
            {"event_key": "synthetic", "occurrence_date": "2026-12-19", "delta": 0}
        ]))

    def tick(self, relay):
        return plan_scheduler.prebake_upcoming_plans(None, lambda: False, client=relay, data_dir=self.root,
                                                  now=self.now)

    def test_known_address_without_tenant_bridge_does_not_delegate(self):
        outbox_sync._RECEIPTS_STARTED.add(self.root)
        self.addCleanup(outbox_sync._RECEIPTS_STARTED.discard, self.root)
        self.addCleanup(outbox_sync._LAST_PREBAKE.pop, self.root, None)
        with (mock.patch.dict("os.environ", JARVIS_TEST_MODE="0"),
              mock.patch("core.peer_settings.get_relay_settings", return_value=("mock", False)),
              mock.patch.object(outbox_sync, "_client", return_value=self.client) as create):
            self.assertEqual(self.tick(None), 0)
            self.collect.assert_not_called()
            create.assert_not_called()

    def test_pre_handshake_rejection_releases_legacy_hold_only(self):
        from app.peer_bridge import PeerRelayError
        self.client.post.side_effect = PeerRelayError(426, "upgrade")
        for key, retained in ((None, False), ("handshake complete", True)):
            self.client._transport_key = key
            self.assertFalse(self.tick(self.client))
            self.assertEqual(outbox_sync.has_delegated_occurrence(outbox_sync.SPECIAL_DATES_PLAN_ID,
                                                                  "2026-12-19", data_dir=self.root), retained)


class SignedHandoffTests(TestCase):
    from app.test_v090_unified_lease_routing_and_sync import LeaseAndStateTests as Fixture

    setUp = Fixture.setUp
    _make_tenant = Fixture._make_tenant
    _reject = Fixture._reject

    def test_primary_only_signed_handoff_with_desktop_absent(self):
        from core.peer_settings import save_relay_settings
        base = self.founder.data_dir
        save_relay_settings(self.founder.url, False, data_dir=base)
        self.founder.post("/api/diplomat/primary/vault", {"action": "enable"})
        target = base / zoning.REMINDERS
        now = datetime(2026, 12, 19, 10, 0)
        remind_ctl.add_reminder("private", "+1m", now, target, cloud=True)
        self.assertTrue(state_sync.tick_primary_state_sync(data_dir=base, client=self.founder, min_interval_sec=0))
        for peer in (self.member, self.second):
            self._reject(peer, state_sync._STATE_SYNC_ROUTE, {"check": True}, 403, "primary_only")
        time_due = now + timedelta(minutes=1)
        with mock.patch.object(remind_ctl, "send_reminder", return_value="accepted") as send:
            cloud_vault_runtime.tick_vault_reminders(self.hub.primary_vault(), now=time_due, require_handoff=True)
            self.assertFalse(remind_ctl.tick_due_reminders(time_due, True, target))
            self.assertTrue(state_sync.tick_primary_state_sync(data_dir=base, client=self.founder, min_interval_sec=0))
            self.assertFalse(remind_ctl.list_reminders(False, target))
            send.assert_called_once()
