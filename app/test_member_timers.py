"""Real signed member exchange, simulated clock, no external messages."""
from datetime import datetime, timedelta
from unittest import TestCase, mock

from core import peer_settings
from core.cloud_zoning import REMINDERS
from core.peer_crypto import load_relay_box_key
from core.schedule import member_timers as timers
from scripts import cloud_member_alarms as cloud, remind_ctl


class MemberTimerTests(TestCase):
    from app.test_v090_unified_lease_routing_and_sync import LeaseAndStateTests as Fixture
    _make_tenant = Fixture._make_tenant
    _reject = Fixture._reject

    def setUp(self):
        self.Fixture.setUp(self)
        self.start = datetime.now().replace(second=0, microsecond=0)
        self.due = self.start + timedelta(minutes=10)
        self.root = self.member.data_dir
        for client, tenant in [(self.member, self.tenant), (self.second, self.second_tenant)]:
            vault = self.hub.vaults.for_identity(tenant["instance_id"])
            if not vault.info()["encrypted"]:
                vault.policy("freeze")
                vault.encrypt_frozen()
                vault.policy("thaw")
            base = client.data_dir
            peer_settings.pin_relay_box_key(client.url, load_relay_box_key(self.hub.data_dir)[1], data_dir=base)
            peer_settings.save_relay_settings(client.url, True, data_dir=base, timers=True)
            self.addCleanup(timers._retry.pop, (base, timers.scope(base)), None)

    def add(self, client, text, when="+10m", **flags):
        base = client.data_dir
        with mock.patch.object(remind_ctl, "get_data_dir", return_value=base):
            return remind_ctl.add_reminder(text, when, self.start, **flags)

    def sync(self, client, now=None, force=True):
        with mock.patch.object(timers, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now or self.start
            return timers.tick(client.data_dir, client=client, force=force)

    def test_two_owners_offline_and_no_desktop_replay(self):
        for i, client in enumerate([self.member, self.second]):
            self.add(client, "private-"+str(i))
            self.assertTrue(self.sync(client))
            calls = len(client.calls)
            self.assertFalse(self.sync(client))
            self.assertEqual(len(client.calls), calls)
        self.assertFalse(cloud.tick_members(self.hub, now=self.start))
        self.assertEqual(cloud.tick_members(self.hub, now=self.due), 2)
        self.assertEqual({(c.args[0]["owner_userid"], c.args[1]) for c in self.wecom.push.call_args_list},
                         {("member", "⏰ private-0"), ("second", "⏰ private-1")})
        self.assertFalse(cloud.tick_members(self.hub, now=self.due))
        with mock.patch.object(remind_ctl, "send_reminder", side_effect=AssertionError):
            self.assertFalse(remind_ctl.tick_due_reminders(self.due, True, self.root / REMINDERS))
        self.assertTrue(self.sync(self.member, self.due))
        self.assertFalse(remind_ctl.list_reminders(False, self.root / REMINDERS))
        self._reject(self.founder, timers.ROUTE, {"check": True}, 403, "tenant_required")
        self._reject(self.second, timers.ROUTE, {"instance_id": self.tenant["instance_id"], "check": True},
                     403, "forbidden")

    def test_recurrence_runs_without_desktop_or_model(self):
        self.add(self.member, "water", self.due.strftime("daily@%H:%M"))
        self.assertTrue(self.sync(self.member))
        for days in (0, 1, 2):
            now = self.due + timedelta(days=days)
            self.assertEqual(cloud.tick_members(self.hub, now=now), 1)
            self.assertFalse(cloud.tick_members(self.hub, now=now))
        self.assertEqual(self.wecom.push.call_count, 3)
        self.assertTrue(self.sync(self.member, now))
        row, = remind_ctl.list_reminders(False, self.root / REMINDERS)
        self.assertEqual(row["fire_at"], (now+timedelta(days=1)).isoformat(timespec="minutes"))
        self.assertEqual(remind_ctl._location(row), "cloud_held")

    def test_cancel_and_reclaim(self):
        first = self.add(self.member, "remove-this")
        second = self.add(self.member, "release-this")
        self.assertTrue(self.sync(self.member))
        path = self.root / REMINDERS
        self.assertEqual(remind_ctl.cancel_reminder(first["id"], path), 1)
        self.assertTrue(remind_ctl.return_to_desktop(second["id"], path))
        self.assertTrue(self.sync(self.member))
        self.assertEqual(cloud.tick_members(self.hub, now=self.due), 0)
        with mock.patch.object(remind_ctl, "send_reminder", return_value="accepted") as local:
            self.assertEqual(len(remind_ctl.tick_due_reminders(self.due, True, path)), 1)
            self.assertEqual(local.call_args.args[0]["text"], "release-this")
        self.wecom.push.assert_not_called()

    def test_privacy_and_single_item_grant(self):
        peer_settings.save_relay_settings(self.member.url, True, data_dir=self.root, timers=False)
        self.add(self.member, "local-default")
        self.assertFalse(self.sync(self.member))
        self.add(self.member, "approved", cloud=True)
        self.assertTrue(self.sync(self.member))
        peer_settings.save_relay_settings(self.member.url, True, data_dir=self.root, timers=True)
        self.add(self.member, "local-override", local_only=True)
        self.assertNotIn("local-default", str(self.member.calls))
        self.assertNotIn("local-override", str(self.member.calls))
        vault = self.hub.vaults.for_identity(self.tenant["instance_id"])
        self.assertNotIn(b"approved", vault.record(cloud.RECORD).read_bytes())
        self.assertFalse(vault.record("mirror.json").exists())
        self.assertFalse(self.hub.primary_vault().record(cloud.RECORD).exists())
        self.assertEqual(cloud.tick_members(self.hub, now=self.due), 1)
        self.assertEqual(self.wecom.push.call_args.args[1], "⏰ approved")

    def test_changed_owner_and_timeout(self):
        self.add(self.member, "fixture")
        original = self.member.post
        def lost(route, payload, **kwargs):
            result = original(route, payload, **kwargs)
            if "timers" in payload:
                raise TimeoutError
            return result
        with mock.patch.object(self.member, "post", side_effect=lost):
            with self.assertRaises(TimeoutError):
                self.sync(self.member)
        path = self.root / REMINDERS
        self.assertEqual(remind_ctl._location(remind_ctl.list_reminders(False, path)[0]), "cloud_pending")
        self.assertTrue(self.sync(self.member))
        self.assertEqual(remind_ctl._location(remind_ctl.list_reminders(False, path)[0]), "cloud_held")
        with mock.patch.object(self.hub, "_secondaries", return_value=[dict(self.tenant, owner_userid="changed")]):
            self.assertEqual(cloud.tick_members(self.hub, now=self.due), 0)
        self.wecom.push.assert_not_called()

    def test_member_setup_cli_http_and_offline_delivery(self):
        import contextlib
        import io
        import os
        import sys
        import threading
        from http.server import ThreadingHTTPServer
        from scripts.cloud_node import make_cloud_handler, _RateGuard
        from scripts import cockpit_identity_api as settings

        handler = make_cloud_handler("local-test", _RateGuard(), peer_hub=self.hub)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                peer_settings.save_relay_settings(url, True, data_dir=self.root)
                peer_settings.pin_relay_box_key(url, load_relay_box_key(self.hub.data_dir)[1], data_dir=self.root)
                self.assertFalse(peer_settings.member_timer_grant(self.root, url))
                with mock.patch.object(settings, "ensure_hud_for_bridge", return_value=True):
                    saved = settings._save_identity({"member_timers": True}, self.root, self.root/".env")
                    self.assertTrue(saved["state"]["member_timers"])
                self.addCleanup(timers._retry.pop, (self.root, timers.scope(self.root)), None)
                argv = ["remind_ctl.py", "--add", "meet", "--at", self.due.strftime("%Y-%m-%d %H:%M")]
                with (mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, JARVIS_TEST_MODE="0"),
                      mock.patch.object(remind_ctl, "get_data_dir", return_value=self.root),
                      contextlib.redirect_stdout(io.StringIO()) as out):
                    self.assertEqual(remind_ctl.main(), 0)
                self.assertIn("delivery=cloud_held", out.getvalue())
            finally:
                server.shutdown()
        self.assertEqual(cloud.tick_members(self.hub, now=self.due), 1)
        self.assertEqual(self.wecom.push.call_args.args[0]["owner_userid"], "member")

    def test_retry_preflight_but_do_not_repeat_uncertain_push(self):
        from scripts.cloud_peer_wecom import TokenUnavailable
        self.add(self.member, "token")
        self.assertTrue(self.sync(self.member))
        self.wecom.push.side_effect = [TokenUnavailable(), TimeoutError()]
        self.assertEqual(cloud.tick_members(self.hub, now=self.due), 1)
        self.assertFalse(cloud.tick_members(self.hub, now=self.due + timedelta(seconds=30)))
        self.assertEqual(cloud.tick_members(self.hub, now=self.due + timedelta(minutes=1)), 1)
        self.assertFalse(cloud.tick_members(self.hub, now=self.due + timedelta(hours=2)))
        self.assertEqual(self.wecom.push.call_count, 2)
