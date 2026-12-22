"""Exercise real desktop storage and the signed cloud dispatch with synthetic data."""
import contextlib
from datetime import date, timedelta
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import TestCase, mock

from app import tools
from core import agenda, brief_sync, daily_brief, peer_settings, state_sync
from core.peer_crypto import load_relay_box_key
from scripts import heartbeat, cloud_vault_runtime


class DailyBrief(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.new, self.old = agenda.sources(self.root)
        self.new.parent.mkdir()
        self.enterContext(mock.patch.object(heartbeat, "_local_todo_file", return_value=self.new))
        self.enterContext(mock.patch.object(heartbeat, "_today_file", return_value=self.old))
        self.enterContext(mock.patch.object(heartbeat, "append_blackbox"))
        self.enterContext(mock.patch.object(heartbeat, "send_wechat", side_effect=AssertionError))

    def test_window_is_inclusive_without_cadence_or_extras(self):
        self.old.write_text(
            "1. [ ] 2027-01-05 体检 — 长备注\n2. [ ] 2026-12-21 交稿 [cloud]\n"
            "- [ ] 2026-12-20 past\n- [ ] 2027-01-06 later\n- [ ] someday\n"
            "- [ ] mail [mail:trap] 2026-12-21\n- [x] hidden 2026-12-21\n", encoding="utf-8")
        self.new.write_text(
            "- [ ] 交稿 2026-12-21 [tier:hard]\n- [ ] 2026-12-22 领奖 [snooze:2026-12-20]\n"
            + "".join(f"- [ ] hidden 2026-12-22 [{tag}]\n"
                      for tag in ("mute", "done", "ack", "nodue", "snooze:2026-12-22")), encoding="utf-8")
        with (mock.patch.object(heartbeat, "scan_smart_deadlines", side_effect=AssertionError),
              mock.patch.object(heartbeat, "collect_due_alerts", side_effect=AssertionError)):
            self.assertEqual(heartbeat.build_morning_brief(date(2026, 12, 21)),
                             "今天\n· 交稿\n未来 15 天\n· 12/22 领奖\n· 1/5 体检")

    def test_nearest_before_limit_and_rollover(self):
        today = date(2026, 12, 21)
        self.old.write_text("".join(f"- [ ] item{i} {today+timedelta(days=i)}\n" for i in range(16, -1, -1)),
                            encoding="utf-8")
        view = heartbeat.build_morning_brief(today)
        self.assertEqual(view, "今天\n· item0\n未来 15 天（另有 12 项）\n· 12/22 item1\n· 12/23 item2\n· 12/24 item3")
        self.assertIn("今天\n· item1\n", heartbeat.build_morning_brief(today+timedelta(days=1)))

    def test_long_notes_end_at_the_heading_instead_of_mid_sentence(self):
        today = date(2026, 12, 22)
        self.new.write_text(
            "- [ ] 元旦海边两日游（往返车次、住宿、景点和就餐计划；另有长备注） 2027-01-01 [tier:soft]\n"
            "- [ ] 复查（空腹） 2026-12-22\n"
            "- [ ] 交样品 (batch A)，" + "补充说明" * 10 + " 2026-12-23\n", encoding="utf-8")
        self.assertEqual(heartbeat.build_morning_brief(today),
                         "今天\n· 复查（空腹）\n未来 15 天\n· 12/23 交样品 (batch A)\n· 1/1 元旦海边两日游")

    def test_never_guess_a_cut_point_or_merge_distinct_headings(self):
        today = date(2026, 12, 22)
        exact = "齐" * daily_brief.TITLE_LIMIT
        rows = [exact, exact + "尾", "送样（" + "甲" * 40 + "）", "送样（" + "乙" * 40 + "）"]
        self.new.write_text("".join(f"- [ ] {s} {today}\n" for s in rows), encoding="utf-8")
        self.old.write_text(f"- [ ] {rows[-1]} {today}\n", encoding="utf-8")
        tasks = daily_brief.local((self.new, self.old), today)
        self.assertCountEqual([t.title for t in tasks], [exact, "长待办（详情见本机）", "送样（2 项）"])
        self.assertTrue(all(len(t.title) <= daily_brief.TITLE_LIMIT for t in tasks))

    def test_keep_short_qualifiers_and_numeric_punctuation(self):
        today = date(2026, 12, 22)
        for label in ("复诊（空腹，带报告）", "09:30 核对 1,500 份样本", "签收（样本（冷藏））",
                      "题" * daily_brief.TITLE_LIMIT):
            for notes in ("", "（" + "详情" * 24 + "）"):
                with self.subTest(label=label, long=bool(notes)):
                    row = agenda.entries(f"- [ ] {label}{notes} {today}", today)[0]
                    self.assertEqual(daily_brief.short_title(row), label)
                    self.assertEqual(daily_brief.select([row], today), [daily_brief.Task(today, label)])

    def run_cli(self, *args):
        argv = ["heartbeat.py", "--local-todos", *args]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()) as out:
            rc = heartbeat.main()
        return subprocess.CompletedProcess([], rc, out.getvalue(), "")

    def test_unique_mutation_and_private_list(self):
        self.old.write_text("- [ ] shared old 2027-01-01\n", encoding="utf-8")
        self.assertEqual(self.run_cli("--add-todo", "shared private", "--due", "2027-01-02").returncode, 0)
        self.assertNotIn("private", self.run_cli("--list-todos").stdout)
        originals = [p.read_bytes() for p in (self.new, self.old)]
        for keyword, msg in (("shared", "AMBIGUOUS"), ("absent", "NO_MATCH")):
            completed = self.run_cli("--mute", keyword)
            self.assertEqual(completed.stdout.strip(), msg)
            self.assertFalse(tools._process_output("todo_manage", "mute", completed, False)["ok"])
            self.assertEqual(originals, [p.read_bytes() for p in (self.new, self.old)])
        self.assertEqual(self.run_cli("--mute", "old").returncode, 0)
        self.assertIn("[mute]", self.old.read_text(encoding="utf-8"))
        self.assertEqual(self.run_cli("--defer", "private", "2027-02-02").returncode, 0)
        self.assertEqual(heartbeat.build_morning_brief(date(2027, 1, 1)), "今天和未来 15 天没有到期的待办。")

    def test_no_fallback_to_runtime_even_if_mirror_absent(self):
        self.old.write_text(f"- [ ] stale {date.today()} [tier:hard]", encoding="utf-8")
        for action in ("--brief", "--urgent-only"):
            with (mock.patch.object(sys, "argv", ["heartbeat.py", action, "--stateless", "--notify"]),
                  mock.patch.object(heartbeat, "load_dotenv"), mock.patch.dict(os.environ, JARVIS_CLOUD_DATA_DIR=""),
                  contextlib.redirect_stdout(io.StringIO()) as out):
                self.assertEqual(heartbeat.main(), 0)
            self.assertEqual(out.getvalue().strip(), "AGENDA_UNAVAILABLE")


class StandbyBrief(TestCase):
    from app.test_v090_unified_lease_routing_and_sync import LeaseAndStateTests as Fixture
    _make_tenant = Fixture._make_tenant
    _reject = Fixture._reject

    def setUp(self):
        self.Fixture.setUp(self)
        self.hub.vaults.encrypted = True
        self.vault = self.hub.primary_vault()
        if not self.vault.info()["encrypted"]:
            self.vault.policy("freeze")
            self.vault.encrypt_frozen()
            self.vault.policy("thaw")
        self.root = self.founder.data_dir
        url = self.founder.url
        peer_settings.save_relay_settings(url, False, data_dir=self.root)
        peer_settings.pin_relay_box_key(url, load_relay_box_key(self.hub.data_dir)[1], data_dir=self.root)
        self.env = dict(JARVIS_CLOUD_DATA_DIR=str(self.relay), JARVIS_VAULT_ROOT=str(self.hub.vaults.root),
                        JARVIS_VAULT_KEYS=str(self.hub.vaults.keys), JARVIS_PRIMARY_INSTANCE_ID=self.vault.principal,
                        WECOM_ALLOW_USER="Demo", WECOM_TO_USER="Demo",
                        WECOM_CORP_ID="demo", WECOM_AGENT_ID="101", WECOM_SECRET="fixture")
        self.today = date.today()
        self.path = agenda.sources(self.root)[0]
        self.path.parent.mkdir(exist_ok=True)
        self.addCleanup(brief_sync._last.pop, (self.root, url), None)

    def tick(self):
        return brief_sync.tick(self.root, self.founder)

    def read(self):
        return cloud_vault_runtime.primary_agenda(self.env, self.today)

    def test_short_heading_before_sync_and_legacy_snapshot_at_dispatch(self):
        peer_settings.set_brief(self.root, self.founder.url, True)
        heading = "周末出行"
        original = heading + "（去程和返程（两地时间）、住宿、景点、集合地点、订票凭据；详细说明）"
        old = original[:31] + "…"
        self.assertEqual(len(old), 32)
        brief_sync.receive(self.vault, {"parent": None, "rows": [[str(self.today), old]]})
        self.path.write_text(f"- [ ] {original} {self.today}\n", encoding="utf-8")
        for phase in ("legacy", "fresh"):
            if phase == "fresh":
                self.assertTrue(self.tick())
                self.assertEqual(self.read(), [daily_brief.Task(self.today, heading)])
                self.assertNotIn("集合地点", str(self.founder.calls))
                self.assertIn(original, self.path.read_text(encoding="utf-8"))
            with (self.subTest(phase=phase), mock.patch.dict(os.environ, self.env),
                  mock.patch.object(heartbeat, "load_dotenv"),
                  mock.patch.object(heartbeat, "send_wechat", return_value=(True, "")) as send):
                self.assertEqual(heartbeat._cloud_dispatch(self.today, urgent=False, notify=True), 0)
                send.assert_called_once()
                self.assertEqual(send.call_args.args[1], "今天\n· " + heading)
                self.assertTrue(send.call_args.kwargs["single_recipient"])

    def test_opt_in_minimum_restart_and_clear(self):
        flag = self.root / state_sync._LOCAL_ONLY
        flag.touch()
        self.path.write_text(f"- [ ] return books {self.today} — private notes\n"
                             f"- [ ] later {self.today + timedelta(days=16)}\n", encoding="utf-8")
        with mock.patch.object(brief_sync, "_projection", side_effect=AssertionError):
            self.assertFalse(self.tick())
        peer_settings.set_brief(self.root, self.founder.url, True)
        self.assertTrue(self.tick())
        self.assertEqual(self.read(), [daily_brief.Task(self.today, "return books")])
        calls = len(self.founder.calls)
        for _ in range(5):
            self.assertFalse(self.tick())
        self.assertEqual(len(self.founder.calls), calls)
        self.assertTrue(flag.exists())
        self.assertFalse(self.vault.info()["enabled"])
        self.assertFalse(self.vault.record("mirror.json").exists())
        self.assertNotIn(b"return books", self.vault.record(brief_sync.RECORD).read_bytes())
        self.assertNotIn("private notes", str(self.founder.calls))
        with (mock.patch.dict(os.environ, self.env), mock.patch.object(heartbeat, "load_dotenv"),
              mock.patch.object(heartbeat, "send_wechat", return_value=(True, "")) as send,
              mock.patch.object(sys, "argv", ["heartbeat.py", "--brief", "--stateless", "--notify"])):
            self.assertEqual(heartbeat.main(), 0)
            self.assertEqual(send.call_args.args[1], "今天\n· return books")
            self.assertEqual(send.call_args.kwargs, {"single_recipient": True})
        self.path.write_text("", encoding="utf-8")
        self.assertTrue(self.tick())
        self.assertEqual(len(self.founder.calls), calls + 1)
        self.assertEqual(self.read(), [])
        self._reject(self.founder, state_sync._STATE_SYNC_ROUTE, {"daily_brief": {"parent": None, "rows": []}},
                     400, "invalid_request")
        self.assertEqual(self.read(), [])

    def test_only_verified_primary_and_fresh_encrypted_view(self):
        for peer in (self.member, self.second):
            self._reject(peer, state_sync._STATE_SYNC_ROUTE, {"daily_brief": "check"}, 403, "primary_only")
        peer_settings.set_brief(self.root, self.founder.url, True)
        self.assertTrue(self.tick())
        self.env["JARVIS_PRIMARY_INSTANCE_ID"] = "wrong"
        self.assertIsNone(self.read())
        self.env.pop("JARVIS_PRIMARY_INSTANCE_ID")
        saved = self.vault.get(brief_sync.RECORD)["saved"]
        with mock.patch("core.brief_sync.time.time", return_value=saved + brief_sync.MAX_AGE + 1):
            self.assertIsNone(self.read())
        peer_settings.reset_relay_box_pin(self.founder.url, data_dir=self.root)
        self.assertFalse(self.tick())

    def test_offline_backoff_and_revocation_before_publish(self):
        peer_settings.set_brief(self.root, self.founder.url, True)
        with mock.patch.object(self.founder, "post", side_effect=TimeoutError) as post:
            with self.assertRaises(TimeoutError):
                self.tick()
            self.assertFalse(self.tick())
            post.assert_called_once()
        def revoke(*args, **kwargs):
            peer_settings.set_brief(self.root, self.founder.url, False)
            return dict(brief=1, parent=None)
        with mock.patch.object(self.founder, "post", side_effect=revoke) as post:
            self.assertFalse(brief_sync.tick(self.root, self.founder, force=True))
            post.assert_called_once()
        self.assertIsNone(self.read())

    def test_local_choice_overrides_the_brief_grant(self):
        self.path.write_text(f"- [ ] secret {self.today}\n", encoding="utf-8")
        agenda.update(self.root, agenda.read(self.root, self.today)[0].code, "private")
        peer_settings.set_brief(self.root, self.founder.url, True)
        self.assertTrue(self.tick())
        self.assertEqual(self.read(), [])
        self.assertNotIn("secret", str(self.founder.calls))
        self.assertEqual(len(daily_brief.local(agenda.sources(self.root), self.today)), 1)

    def test_revocation_clears_offline_brief_without_opening_memory(self):
        self.path.write_text(f"- [ ] fixture {self.today}\n", encoding="utf-8")
        self.assertTrue(brief_sync.configure(self.root, True))
        self.assertTrue(self.tick())
        self.assertEqual(len(self.read()), 1)
        self.assertTrue(brief_sync.configure(self.root, False, client=self.founder))
        self.assertEqual(self.read(), [])
        self.assertFalse(self.tick())
        self.assertFalse(self.vault.info()["enabled"])

    def test_standard_mirror_respects_explicit_grants_and_removals(self):
        self.vault.policy("enable")
        board = agenda.sources(self.root)[1]
        board.write_text(f"- [ ] visible {self.today} [cloud]\n- [ ] private {self.today}", encoding="utf-8")
        def sync():
            return state_sync.tick_primary_state_sync(data_dir=self.root, client=self.founder, min_interval_sec=0)
        self.assertTrue(sync())
        self.assertEqual(self.read(), [daily_brief.Task(self.today, "visible")])
        self.vault.policy("disable")
        self.vault.policy("enable")
        self.assertIsNone(self.read())
        board.write_text("", encoding="utf-8")
        self.assertTrue(sync())
        self.assertEqual(self.read(), [])
