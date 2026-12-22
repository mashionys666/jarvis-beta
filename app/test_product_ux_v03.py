"""Offline acceptance coverage for the v0.3 cockpit and desktop HUD."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta
import gc
import json
import os
from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest import mock

from app.hud_theme import HUD_THEMES
from core import proc as jarvis_proc
from core import lineage, theme
from core.i18n import LOCALES_DIR
from core.settings import tomllib
from scripts import build_cockpit as builder, cockpit_inbox_api as overview_api


ROOT = Path(__file__).resolve().parent.parent


class CockpitMarkup(HTMLParser):
    VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self, page: str):
        super().__init__()
        self.tags = []
        self.stack = []
        self.feed(page)

    def handle_starttag(self, tag, pairs):
        attrs = dict(pairs)
        self.tags.append((tag, attrs, tuple(parent for _, parent in self.stack)))
        if tag not in self.VOID:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()

    def element(self, element_id):
        matches = [(attrs, parents) for _, attrs, parents in self.tags if attrs.get("id") == element_id]
        if len(matches) != 1:
            raise AssertionError(f"Expected one #{element_id}, found {len(matches)}")
        return matches[0]


class ThemeTests(unittest.TestCase):
    def test_resolve_theme_reads_verified_state_and_fails_soft(self):
        with (
            mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "1"}),
            mock.patch.object(lineage, "auto_activate_local_sovereign") as activate,
            mock.patch.object(lineage, "get_lineage_status", side_effect=[
                {"creator_verified": True}, {"creator_verified": False}, RuntimeError("unavailable"),
            ]),
        ):
            self.assertEqual(theme.resolve_theme(), "sovereign")
            self.assertEqual(theme.resolve_theme(), "standard")
            self.assertEqual(theme.resolve_theme(), "standard")
            activate.assert_not_called()

    def test_production_activation_is_attempted_once_even_if_it_fails(self):
        with (
            mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "0"}),
            mock.patch.object(theme, "_activation_checked", False),
            mock.patch.object(lineage, "auto_activate_local_sovereign", side_effect=OSError) as activate,
            mock.patch.object(lineage, "get_lineage_status", return_value={"creator_verified": True}) as status,
        ):
            self.assertEqual(theme.resolve_theme(), "sovereign")
            status.return_value = {"creator_verified": False}
            self.assertEqual(theme.resolve_theme(), "standard")
            activate.assert_called_once_with()

    def test_lineage_creator_query_reads_only_session_state(self):
        with mock.patch.object(lineage, "_load_seal_record_unlocked", side_effect=AssertionError):
            self.assertIn("creator_verified", lineage.get_lineage_status(creator_only=True))

    def test_hud_palette_and_theme_source(self):
        self.assertEqual(HUD_THEMES["standard"]["accent"], "#38BDF8")
        self.assertEqual(HUD_THEMES["sovereign"]["accent"], "#E8931E")
        banned = (
            "'" + "." + "env", '"' + "." + "env", "." + "privacy_rules.local.json",
            "AGENTS." + "local.md", "." + "brain_config.json", "." + "lineage_seal.bin",
            "context_ledger" + ".db", "." + "jarvis_sovereign",
        )
        for rel in ("core/theme.py", "core/cockpit_overview.py", "app/hud_theme.py"):
            with self.subTest(file=rel):
                source = (ROOT / rel).read_text(encoding="utf-8")
                for token in banned:
                    self.assertNotIn(token, source)


class CockpitTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1",
            "JARVIS_DATA_DIR": str(self.data),
            "JARVIS_ENV_FILE": str(self.data / "test-settings"),
            "JARVIS_WORKER_ROOT": str(self.data / "worker"),
        }))
        self.routing = {
            "active_preset": "system_default", "has_custom_routing": False,
            "any_provider_connected": True, "connected_providers": ["codex", "custom:private-route"],
            "custom_provider_count": 1, "custom_aliases": [{"alias": "PrivateRouteAlias"}],
            "slots": [
                {"slot": "fast", "title": "Fast", "is_custom": False, "primary": {
                    "provider_id": "codex", "short_tag": "DemoModel", "model": "demo-model",
                }},
                {"slot": "workload", "title": "Workload", "is_custom": True, "primary": {
                    "provider_id": "custom:private-route", "provider_label": "PrivateRouteAlias",
                    "short_tag": "PrivateRouteAlias", "display_label": "PrivateRouteAlias",
                    "model": "DemoWorkerModel", "effort": "medium",
                }},
            ],
        }
        self.flags = {"is_owner_repo": False, "onboarded": False, "needs_onboarding": True}
        self.enterContext(mock.patch.object(overview_api, "_instance_flags", return_value=self.flags))
        self.enterContext(mock.patch("app.brain_config.resolve_effective_slots_summary", return_value=self.routing))
        self.enterContext(mock.patch.multiple(
            builder, ENV_FILE=self.data / "test-settings", BUTLER_LEDGER_DB=self.data / "spend.sqlite",
            load_dotenv=mock.Mock(return_value={}),
            resolve_effective_slots_summary=mock.Mock(return_value=self.routing),
            get_cloud_host=mock.Mock(return_value="private-machine.example.test"),
            _probe_local_port=mock.Mock(return_value=False),
            get_cached_agy_quota=mock.Mock(return_value=None),
            _read_safe_memory_tree_snapshot=mock.Mock(return_value=None),
        ))

    def test_live_sovereign_and_static_standard(self):
        with mock.patch.object(theme, "is_creator_active", return_value=True) as creator:
            live = builder.build_cockpit_html(live_server=True, lang="en")
            live_dom = CockpitMarkup(live)
            self.assertEqual(live_dom.tags[0][1], {"lang": "en", "data-theme": "sovereign"})
            self.assertIn("hidden", live_dom.element("tour-guide")[0])
            creator.reset_mock()
            static = builder.build_cockpit_html(live_server=False, lang="en")
            static_dom = CockpitMarkup(static)
            self.assertEqual(static_dom.tags[0][1], {"lang": "en", "data-theme": "standard"})
            self.assertNotIn("hidden", static_dom.element("tour-guide")[0])
            creator.assert_not_called()

    def test_overview_theme_and_veteran_states(self):
        for creator, lit, needs, veteran in (
            (True, False, True, True), (False, True, False, True),
            (False, True, True, False), (False, False, False, False),
        ):
            with (
                self.subTest(creator=creator, lit=lit, needs=needs),
                mock.patch.object(theme, "is_creator_active", return_value=creator),
                mock.patch.multiple(
                    overview_api, resolve_effective_slots_summary=mock.Mock(return_value=self.routing),
                    verify_release_manifest=mock.Mock(return_value={}),
                    read_memory_tree_overview=mock.Mock(return_value=None),
                    get_cached_agy_quota=mock.Mock(return_value=None),
                ),
            ):
                self.routing["any_provider_connected"] = lit
                self.flags.update(onboarded=not needs, needs_onboarding=needs)
                page = builder.build_cockpit_html(live_server=True, lang="en")
                self.assertEqual("hidden" in CockpitMarkup(page).element("tour-guide")[0], veteran)
                payload = overview_api.build_public_overview_payload(data_dir=self.data)
                self.assertEqual(payload["theme"], "sovereign" if creator else "standard")
                self.assertIs(payload["onboarding"]["veteran"], veteran)
                encoded = json.dumps(payload)
                for value in ("PrivateRouteAlias", "private-route"):
                    self.assertNotIn(value, encoded)

    def test_decluttered_page_and_config_footer_in_both_languages(self):
        for lang in ("zh-CN", "en"):
            with self.subTest(lang=lang):
                page = builder.build_cockpit_html(lang=lang)
                dom = CockpitMarkup(page)
                header = [attrs.get("id") for _, attrs, parents in dom.tags
                          if parents and "kpi-strip" in (parents[-1].get("class") or "").split()]
                self.assertCountEqual(header, [
                    "brainPill", "todoPill", "methodBookBtn", "radarBellBtn", "langToggleBtn", "cfgLaunchBtn", "tour-guide",
                ])
                self.assertNotEqual("hidden" in dom.element("methodBookBtn")[0],
                                    "hidden" in dom.element("radarBellBtn")[0])
                self.assertTrue(dom.element("cfgLaunchBtn")[0].get("aria-label"))
                dom.element("kpiTodosVal")
                nodes = [attrs.get("data-node") for _, attrs, _ in dom.tags
                         if "node-card" in (attrs.get("class") or "").split()]
                self.assertCountEqual(nodes, ["brain", "agenda", "links", "kit"])
                for element_id in ("archLaunchBtn", "wakeHudBtn", "brandTimeVal"):
                    parents = dom.element(element_id)[1]
                    self.assertTrue(any("stage-foot" in (a.get("class") or "").split() for a in parents))
                for element_id in ("tour-update", "tourReplayBtn"):
                    parents = dom.element(element_id)[1]
                    self.assertTrue(any("cfg-foot" in (a.get("class") or "").split() for a in parents))
                    self.assertTrue(any("cfg-panel" in (a.get("class") or "").split() for a in parents))
                for forbidden in ("负责", "赋能", "全方位", "一站式", "启动加载", "胶囊",
                                  "PrivateRouteAlias", "private-route", "private-machine.example.test"):
                    self.assertEqual(page.count(forbidden), 0, f"Unexpected cockpit copy: {forbidden}")

    def test_cockpit_labels_exist_in_both_locales(self):
        expected = {
            "brain": ("大脑", "Brain"), "agenda": ("待办", "Agenda"),
            "links": ("连接", "Links"), "toolkit": ("能力", "Toolkit"),
            "online": ("2/6 在线", "2/6 online"), "memories": ("记忆 3 条", "3 memories"),
            "worker_idle": ("副机 空闲", "Worker idle"), "worker_queue": ("副机 排队 3", "Worker 3 queued"),
            "brief_on": ("晨报 07:30 · 已开", "Brief 07:30 · on"), "enabled": ("已启用 3/12", "3/12 on"),
            "settings": ("设置", "Settings"), "open_hud": ("打开助手", "Open HUD"),
            "guide": ("引导", "Guide"), "replay_guide": ("重新查看引导", "Replay guide"),
            "no_model": ("未连接模型 · 连接", "No model · Connect"),
        }
        tables = []
        for index, lang in enumerate(("zh-CN", "en")):
            locale = tomllib.loads((LOCALES_DIR / lang / "ui.toml").read_text(encoding="utf-8"))
            ui = locale["cockpit"]["overview"]
            tables.append(ui)
            with self.subTest(lang=lang):
                for key, labels in expected.items():
                    self.assertEqual(ui[key].format(on=2, total=6, count=3), labels[index])
        self.assertEqual(tables[0].keys(), tables[1].keys())

    def test_agenda_shows_earliest_pending_reminder_time_only(self):
        tomorrow = datetime.now().replace(hour=7, minute=30, second=0, microsecond=0) + timedelta(days=1)
        reminders = self.data / "memory" / "reminders.json"
        reminders.parent.mkdir(exist_ok=True)
        reminders.write_text(json.dumps([
            {"status": "done", "fire_at": (tomorrow - timedelta(minutes=30)).isoformat()},
            {"status": "pending", "fire_at": (tomorrow + timedelta(hours=1)).isoformat()},
            {"status": "pending", "fire_at": tomorrow.isoformat(), "text": "PrivateReminderBody"},
        ]), encoding="utf-8")
        page = builder.build_cockpit_html(lang="en")
        self.assertTrue("Next reminder 07:30" in page, "The next reminder time is missing")
        self.assertEqual(page.count("PrivateReminderBody"), 0)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to render the Agenda drawer")
    def test_agenda_renders_separate_groups_dates_and_counts_in_both_languages(self):
        year = datetime.now().year
        today = self.data / "dashboard" / "TODAY.md"
        today.parent.mkdir()
        today.write_text(
            f"## 置顶死线\n- **{year}-12-08**：Review `PAPER-42`\n"
            "- **12-05**：Check **proofs**\n"
            f"## 近期待办\n1. [ ] Review `demo-release` (15:00-17:25) {year + 1}-02-13 [tier:soft]\n"
            "2. [ ] Draft **notes** 12-09\n3. [x] File 10-12 pages\n",
            encoding="utf-8",
        )
        vault = self.data / "memory" / "vault"
        vault.mkdir(parents=True)
        for name in ("INDEX", "work", "life"):
            (vault / f"{name}.md").write_text("# Example\n", encoding="utf-8")
        builder._read_safe_memory_tree_snapshot.return_value = {"total_entries": 0, "drawers": []}
        checks = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const page = fs.readFileSync(0, 'utf8');
const ids = 'drawer drawerMask drawerTitle drawerSub drawerBody memoryTreeExtraBox archViewport ' +
  'radarModal radarBellBtn radarScanBtn radarRetryBtn radarUnlockBtn';
const noop = () => {};
const elements = new Map(ids.split(' ').map(id => [id, {
  addEventListener: noop, setAttribute: noop, querySelectorAll: () => [],
  classList: { add: noop, remove: noop, toggle: noop },
}]));
const context = vm.createContext({
  console, location: { protocol: 'file:' }, requestAnimationFrame: noop,
  window: { addEventListener: noop },
  document: {
    documentElement: { dataset: {} }, addEventListener: noop, querySelectorAll: () => [],
    getElementById: id => elements.get(id) || null,
  },
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(page.split('<script>')[1].split('</script>')[0] + `
  openDrawer('agenda');
  const memoryBox = document.getElementById('memoryTreeExtraBox');
  const result = { subtitle: drawerSub.textContent, body: drawerBody.innerHTML, memory: memoryBox.innerHTML };
  applyOverviewSnapshot({ ...DATA.overview, memory_tree: { total_entries: 4, drawers: [] } });
  result.updatedSubtitle = drawerSub.textContent;
  result.updatedMemory = memoryBox.innerHTML;
  console.log(JSON.stringify(result));
`, context);
"""
        for lang, subtitle, memory, records, headings in (
            ("zh-CN", "2 项待办 · 2 个节点", "已归档 2 个主题记忆库", "4 条记录", ("近期关键节点", "待办清单")),
            ("en", "2 tasks · 2 milestones", "Archived 2 memory collections", "4 records", ("Upcoming milestones", "Tasks")),
        ):
            with self.subTest(lang=lang), mock.patch.object(theme, "is_creator_active", return_value=True):
                page = builder.build_cockpit_html(live_server=True, lang=lang)
                run = jarvis_proc.run(
                    [shutil.which("node"), "-e", checks], input=page, capture_output=True, encoding="utf-8", timeout=15,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                agenda = json.loads(run.stdout)
                self.assertEqual(agenda["subtitle"], subtitle)
                self.assertEqual(agenda["updatedSubtitle"], subtitle)
                self.assertIn(memory, agenda["memory"])
                self.assertIn(f"{memory} · {records}", agenda["updatedMemory"])
                body = agenda["body"]
                self.assertNotIn("`", body)
                self.assertNotIn("**", body)
                for label in (
                    *headings, "Review PAPER-42", "Check proofs", "Review demo-release (15:00-17:25)",
                    "Draft notes", "File 10-12 pages",
                ):
                    self.assertIn(label, body)
                rows = [(attrs, parents) for tag, attrs, parents in CockpitMarkup(body).tags
                        if tag == "li" and "todo-row" in attrs.get("class", "").split()]
                self.assertEqual(len(rows), 5)
                for (attrs, parents), milestone in zip(rows, (True, True, False, False, False), strict=True):
                    self.assertIn("todo-list", parents[-1].get("class", "").split())
                    self.assertEqual("milestone" in attrs["class"].split(), milestone)
                self.assertEqual(
                    re.findall(r'class="todo-date"[^>]*>([^<]+)</(?:time|span)>', body),
                    ["12-08", "12-05", f"{year + 1}-02-13", "12-09"],
                )
                self.assertIn(f'datetime="{year}-12-08"', body)

    def test_agenda_spacing_and_sovereign_control_colors(self):
        with mock.patch.object(theme, "is_creator_active", return_value=True):
            page = builder.build_cockpit_html(live_server=True)
        self.assertEqual(CockpitMarkup(page).tags[0][1]["data-theme"], "sovereign")
        css = page.split("<style>", 1)[1].split("</style>", 1)[0]
        self.assertRegex(css, r"\.todo-date\s*\{[^}]*white-space:\s*nowrap\b")
        self.assertRegex(css, r"\.todo-date\s*\{[^}]*flex-shrink:\s*0\b")
        self.assertRegex(css, r"\.todo-row\s*\{[^}]*display:\s*flex\b")
        self.assertRegex(css, r"\.todo-row\s*\{[^}]*border-bottom:\s*1px\s+solid\b")
        self.assertRegex(css, r"\.todo-row:last-child\s*\{[^}]*border-bottom:\s*none\b")
        shared_css = re.sub(r":root\s*\{[^}]*\}", "", css, count=1)
        color_literals = re.compile(r"#([\da-f]{8}|[\da-f]{6}|[\da-f]{4}|[\da-f]{3})\b"
                                    r"|rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", re.I)
        for match in color_literals.finditer(shared_css):
            value = match[1]
            if value:
                if len(value) < 6:
                    value = "".join(char * 2 for char in value)
                red, green, blue = (int(value[i:i + 2], 16) for i in (0, 2, 4))
            else:
                red, green, blue = map(int, match.groups()[1:])
            self.assertFalse(blue > red and blue >= green >= red, f"Shared blue CSS color: {match[0]}")


class TourScriptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to exercise the tour script")
    def test_only_new_install_autostarts_and_connected_user_gets_icebreaker(self):
        checks = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[2], 'utf8');
for (const [veteran, lit, expected] of [
  [true, true, []], [false, true, ['icebreaker']], [false, false, ['#cfgLaunchBtn']],
]) {
  const guide = {hidden: false}, events = [];
  const onboarding = {veteran, needs_onboarding: true, brain_lit: lit};
  const context = vm.createContext({
    CUR_LANG: 'en',
    DATA: {onboarding, overview: {any_provider_connected: lit}},
    document: {getElementById: id => id === 'tour-guide' ? guide : null},
    window: {addEventListener() {}},
    uiT: key => ({'overview.guide': 'Guide', 'overview.replay_guide': 'Replay guide'})[key],
    events,
    overview: {any_provider_connected: lit, onboarding},
  });
  vm.runInContext(source + `
    spotlight = target => events.push(target);
    tourIcebreaker = () => events.push('icebreaker');
    tourLabels();
    tourOverview(overview);
    tourOverview(overview);
  `, context);
  assert.equal(guide.hidden, veteran);
  assert.equal(guide.textContent, 'Guide');
  assert.deepEqual(events, expected);
}
"""
        run = jarvis_proc.run(
            [shutil.which("node"), "-", str(ROOT / "scripts/cockpit_tour.js")], input=checks,
            capture_output=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(run.returncode, 0, run.stderr)


class HudMinimizeTests(unittest.TestCase):
    def test_taskbar_style_enables_proxy_and_clears_toolwindow(self):
        from app.hud_win32 import with_taskbar_bits

        self.assertEqual(with_taskbar_bits(0x80000000, 0x80), (0x800A0000, 0x40000))

    def test_proxy_minimize_is_consumed_restore_is_chained_and_repeats_are_debounced(self):
        from app import hud_win32

        api = mock.Mock()
        api.SetWindowLongPtrW.return_value = 31
        api.GetWindowLongW.side_effect = [0x80000000, 0x80]
        api.CallWindowProcW.return_value = 123
        minimize, restore = mock.Mock(), mock.Mock()
        syncing, visible = mock.Mock(return_value=False), mock.Mock(return_value=True)
        hook = hud_win32.Win32SysCmdHook(minimize, restore, syncing, is_visible=visible, user32=api)
        self.assertTrue(hook.attach(17, owner=True))
        with mock.patch.object(hud_win32.time, "monotonic", return_value=1.0):
            self.assertEqual(hook._wndproc(17, hud_win32.WM_SYSCOMMAND, 0xF022, 0), 0)
            self.assertEqual(hook._wndproc(17, hud_win32.WM_SYSCOMMAND, 0xF023, 0), 0)
            minimize.assert_called_once_with()
            api.ShowWindow.assert_called_once_with(17, 7)
            api.CallWindowProcW.assert_not_called()

            visible.return_value = False
            self.assertEqual(hook._wndproc(17, hud_win32.WM_SYSCOMMAND, 0xF120, 9), 123)
            restore.assert_called_once_with()
            api.CallWindowProcW.assert_called_once_with(31, 17, hud_win32.WM_SYSCOMMAND, 0xF120, 9)
            hook._wndproc(17, hud_win32.WM_ACTIVATE, 1, 0)
            syncing.return_value = True
            hook._wndproc(17, hud_win32.WM_ACTIVATE, 1, 0)
            restore.assert_called_once_with()

    def test_root_minimize_never_goes_iconic(self):
        from app import hud_win32

        api = mock.Mock()
        api.SetWindowLongPtrW.return_value = 31
        minimize = mock.Mock()
        hook = hud_win32.Win32SysCmdHook(minimize, mock.Mock(), user32=api)
        self.assertTrue(hook.attach(25))
        self.assertEqual(hook._wndproc(25, hud_win32.WM_SYSCOMMAND, 0xF022, 0), 0)
        minimize.assert_called_once_with()
        api.ShowWindow.assert_not_called()
        api.CallWindowProcW.assert_not_called()


class HudReplacementTests(unittest.TestCase):
    def test_force_terminates_only_the_remaining_old_process_after_quit(self):
        import jarvis_ctl
        from app import jarvis_hud

        exited, stuck = mock.Mock(), mock.Mock()
        exited.is_running.return_value = False
        stuck.is_running.side_effect = lambda: not stuck.terminate.called
        order = mock.Mock()
        order.attach_mock(stuck.terminate, "terminate")
        with (
            mock.patch.object(jarvis_ctl, "try_ipc_control_hud", order.quit),
            mock.patch.object(jarvis_ctl, "_find_hud_processes", return_value=[exited, stuck]),
            mock.patch.object(jarvis_ctl, "_hud_instance_exists", return_value=False),
            mock.patch.object(jarvis_ctl, "HUD_REPLACE_GRACE_SEC", 0.05),
            mock.patch.object(jarvis_hud, "main", order.launch),
        ):
            order.launch.return_value = 0
            self.assertEqual(jarvis_ctl.main(["hud", "--force-hud", "--foreground"]), 0)
        self.assertEqual(order.mock_calls, [mock.call.quit("QUIT"), mock.call.terminate(), mock.call.launch()])
        exited.terminate.assert_not_called()
        for process in (exited, stuck):
            process.close.assert_called_once_with()


@unittest.skipUnless(sys.platform == "win32", "Desktop HUD requires Windows Tk")
class Win32HudTests(unittest.TestCase):
    def _make_hud(self, *, fallback=False, taskbar=False, ipc=False):
        from app import jarvis_hud
        from app.config import HudSettings

        self.addCleanup(gc.collect)
        self.enterContext(mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "1"}))
        self.enterContext(mock.patch.object(lineage, "get_lineage_status", return_value={"creator_verified": True}))
        self.enterContext(mock.patch.multiple(
            jarvis_hud, SessionOrchestrator=mock.Mock(), LocalWakeServer=mock.Mock(), _Win32TrayIcon=mock.Mock(),
            should_start_mobile_gateway=mock.Mock(return_value=False),
            capture_foreground_context=mock.Mock(),
            _is_test_runtime=mock.Mock(return_value=True), build_eq_greeting=mock.Mock(return_value=("Hello", "")),
            get_lang=mock.Mock(return_value="en"), force_foreground=mock.Mock(), _trim_working_set=mock.Mock(),
        ))
        self.enterContext(mock.patch.object(jarvis_hud.JarvisHUD, "_local_reminder_ticker"))
        if not ipc:
            self.enterContext(mock.patch.object(jarvis_hud.JarvisHUD, "_init_ipc_bus"))
        if not taskbar:
            self.enterContext(mock.patch.object(jarvis_hud.JarvisHUD, "_init_taskbar_host"))
        if fallback:
            self.enterContext(mock.patch.object(jarvis_hud, "_LayeredParticleOrb", side_effect=RuntimeError))

        settings = HudSettings(mode="auto", hotkey="", idle_timeout_sec=1800)
        try:
            hud = jarvis_hud.JarvisHUD(settings=settings, start_hidden=True)
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        root = hud.root
        destroy = root.destroy

        def destroy_root():
            for timer in root.tk.splitlist(root.tk.call("after", "info")):
                root.after_cancel(timer)
            del root.destroy
            destroy()

        root.destroy = destroy_root
        self.addCleanup(hud.quit_app)
        hud._floating_position = (32000, 32000)
        return hud

    def _pump_until(self, hud, predicate):
        deadline = time.monotonic() + 5

        def check():
            if predicate() or time.monotonic() >= deadline:
                hud.root.quit()
            else:
                hud.root.after(10, check)

        hud.root.after(0, check)
        hud.root.mainloop()
        self.assertTrue(predicate(), f"HUD visible={hud._visible}, minimizing={hud._minimizing}")

    def _assert_tap_gesture(self, hud, surface, *, native_binding=False):
        from app import hud_orb

        hud.show_window()
        hud.root.update()
        original_position = hud._floating_position
        self.assertTrue(surface.winfo_ismapped())
        self.assertTrue(surface.bind("<Double-Button-1>"))
        if not native_binding:
            surface.unbind("<Double-Button-1>")

        def event(sequence, x=100, y=100):
            surface.event_generate(sequence, x=20, y=20, rootx=x, rooty=y, when="now")

        def tap(x=100, y=100):
            event("<ButtonPress-1>", x, y)
            event("<ButtonRelease-1>", x, y)

        with (
            mock.patch.object(hud_orb.time, "monotonic", return_value=10.0) as clock,
            mock.patch.object(hud_orb, "_double_click_seconds", return_value=0.45),
        ):
            tap()
            self.assertTrue(hud._visible)
            self.assertFalse(hud._minimizing)

            clock.return_value = 10.1
            event("<ButtonPress-1>")
            event("<B1-Motion>", x=106)
            event("<ButtonRelease-1>", x=106)
            self.assertNotEqual(hud._floating_position, original_position)
            clock.return_value = 10.2
            tap(106)
            self.assertTrue(hud._visible)
            self.assertFalse(hud._minimizing)

            clock.return_value = 10.48
            tap(112)
            self.assertTrue(hud._minimizing)
        self._pump_until(hud, lambda: not hud._visible)

    def test_layered_brain_collapses_on_two_taps(self):
        hud = self._make_hud()
        self.assertIsNotNone(hud._orb_overlay)
        self._assert_tap_gesture(hud, hud._orb_overlay._top)

    def test_canvas_brain_collapses_on_two_taps(self):
        hud = self._make_hud(fallback=True)
        self.assertIsNone(hud._orb_overlay)
        self._assert_tap_gesture(hud, hud.orb_canvas)

    def test_title_bar_collapses_on_two_taps(self):
        hud = self._make_hud(fallback=True)
        self._assert_tap_gesture(hud, hud.status_canvas.master, native_binding=True)

    def test_placeholder_language_wrap_and_real_input_height(self):
        hud = self._make_hud(fallback=True)
        hud.show_window()
        hud.root.update()
        entry = hud.input_text
        for lang, placeholder in (
            ("zh-CN", "请讲，Sir…（支持粘贴或拖入文件）"),
            ("en", "How may I help, Sir… (paste or drop files)"),
        ):
            with self.subTest(lang=lang):
                entry.event_generate("<FocusOut>")
                hud.apply_language(lang)
                hud.root.update_idletasks()
                single_line_dock = hud.dock_canvas.winfo_height()
                self.assertTrue(hud._placeholder_active)
                self.assertEqual(entry.get("1.0", "end-1c"), placeholder)
                self.assertEqual(entry.cget("wrap"), "none")
                self.assertEqual(entry.cget("height"), 1)
                def center(widget):
                    return widget.winfo_rooty() + widget.winfo_height() / 2

                self.assertAlmostEqual(center(hud.prompt_glyph), center(entry), delta=1)
                self.assertGreater(hud.btn_send.winfo_rooty(), entry.winfo_rooty() + entry.winfo_height())
                self.assertAlmostEqual(center(hud.btn_send), center(hud.btn_attach), delta=1)
                self.assertLess(hud.btn_send.winfo_rooty() + hud.btn_send.winfo_height(),
                                hud.dock_canvas.winfo_rooty() + single_line_dock)

                entry.event_generate("<FocusIn>")
                self.assertFalse(hud._placeholder_active)
                self.assertEqual(entry.cget("wrap"), "word")
                self.assertEqual(entry.get("1.0", "end-1c"), "")
                entry.insert("1.0", "First line\nSecond line\n")
                hud.root.update()
                self.assertEqual(entry.cget("height"), 3)
                self.assertGreater(hud.dock_canvas.winfo_height(), single_line_dock)

                entry.insert("end-1c", "word " * 80)
                hud.root.update()
                self.assertEqual(entry.cget("height"), 4)
                entry.delete("1.0", "end")
                hud.root.update()
                self.assertEqual(entry.cget("height"), 1)
                self.assertEqual(hud.dock_canvas.winfo_height(), single_line_dock)

    def test_hidden_start_never_maps_unfinished_hud_and_can_reopen(self):
        mapped = []
        init = tk.Tk.__init__

        def trace_init(root, *args, **kwargs):
            init(root, *args, **kwargs)
            root.bind("<Map>", lambda e: mapped.append(1) if e.widget is root else None, add="+")

        with mock.patch.object(tk.Tk, "__init__", trace_init):
            hud = self._make_hud(taskbar=True)
        hud.root.update()
        self.assertFalse(mapped)
        self.assertFalse(hud.root.winfo_ismapped())
        orb = hud._orb_overlay
        self.assertIsNotNone(orb)
        show = self.enterContext(mock.patch.object(orb, "show", wraps=orb.show))
        for _ in range(2):
            show.reset_mock()
            hud.show_window()
            hud.root.update()
            self.assertTrue(hud.root.winfo_ismapped())
            self.assertEqual(show.call_args_list[0].args,
                             (hud.orb_canvas.winfo_rootx(), hud.orb_canvas.winfo_rooty()))
            self.assertGreater(float(hud.root.attributes("-alpha")), 0.9)
            hud.hide_window()
            hud.root.update()
        self.assertEqual(len(mapped), 2)

    def test_immediate_tray_hide_cancels_pending_first_frame(self):
        hud = self._make_hud()
        hud.show_window()
        hud.withdraw_hud()
        self._pump_until(hud, lambda: not hud._visible and not hud._minimizing)
        hud.root.update()
        self.assertFalse(hud.root.winfo_viewable())
        self.assertFalse(hud._orb_overlay._shown)

    def test_startup_chips_align_with_dock_and_match_onboarding(self):
        from app import hud_theme, jarvis_hud

        hud = self._make_hud(fallback=True)
        hud._startup_mode = "starters"
        hud.show_window()
        for lang, theme_name, needs_onboarding, expected in (
            ("zh-CN", "sovereign", True, "查一下近期安排与死线"),
            ("en", "standard", False, "Check upcoming deadlines"),
            ("zh-CN", "standard", True, "认识一下我的工作习惯"),
            ("en", "standard", True, "Learn my work habits"),
        ):
            with (
                self.subTest(lang=lang, theme=theme_name, needs_onboarding=needs_onboarding),
                mock.patch.object(jarvis_hud, "is_onboarding_needed", return_value=needs_onboarding),
                mock.patch.object(jarvis_hud, "get_lang", return_value=lang),
                mock.patch.object(hud_theme, "resolve_theme", return_value=theme_name),
                mock.patch.object(hud, "_submit_text") as submit,
            ):
                hud._retheme(theme_name)
                hud.apply_language(lang)
                hud.root.update()
                first, _, last = hud._startup_bar.winfo_children()
                self.assertEqual(first.winfo_rootx(), hud.dock_inner.winfo_rootx())
                self.assertEqual(last.winfo_rootx() + last.winfo_width(),
                                 hud.dock_inner.winfo_rootx() + hud.dock_inner.winfo_width())
                button, = last.winfo_children()
                self.assertEqual(button.cget("text").split(" ", 1)[1], expected)
                button.invoke()
                submit.assert_called_once_with(expected, [])

    def _assert_warm_tk_colors(self, widget, colors):
        for color in {str(color).upper() for color in colors} - {"", "#010203"}:
            with self.subTest(color=color):
                red, green, blue = widget.winfo_rgb(color)
                # Ink-violet surfaces are intentional. Only these specific
                # backgrounds may be cool, never the standard blue palette.
                if color in {"#15131D", "#16121B", "#1B1824"}:
                    self.assertLess(max(red, green, blue), 40 * 257)
                else:
                    self.assertGreaterEqual(red, max(green, blue))

    def _canvas_colors(self, canvas):
        return [canvas.cget("background")] + [
            canvas.itemcget(item, option)
            for item in canvas.find_all()
            for option in ("fill", "outline")
            if option in canvas.itemconfigure(item)
        ]

    def test_sovereign_chat_attachments_and_fallback_orb_colors(self):
        from PIL import ImageTk

        from app.hud_widgets import ChatBubble, hud_text

        hud = self._make_hud(fallback=True)
        self.assertEqual(hud._theme_name, "sovereign")
        self.assertEqual(hud.btn_send.cget("bg"), "#E8931E")
        self.assertEqual(hud.prompt_glyph.cget("fg"), "#F7C95C")
        hud.show_window()
        hud.root.update()
        reply = ChatBubble("jarvis", "```py\nprint('amber')\n```\n" + "Line\n" * 14, "12:34")
        hud._bubbles = [reply, ChatBubble("user", "Run it", "12:35"),
                        ChatBubble("thinking", "Thinking", "12:36")]
        hud._attachments = [Path("notes.txt")]
        hud._render_attachments()
        hud._render_bubbles()
        hud._on_chat_yscroll("0.1", "0.8")

        assistant, user, thinking = [w for w in hud._bubble_widgets if isinstance(w, tk.Text)]
        self.assertTrue(assistant.tag_ranges("code"))
        self.assertEqual(assistant.tag_cget("code", "background"), hud.THEME["code_bg"])
        self.assertEqual(assistant.tag_cget("code", "foreground"), hud.THEME["code_fg"])
        self.assertEqual(user.cget("bg"), hud.THEME["user_bg"])
        self.assertEqual(thinking.cget("fg"), hud.THEME["FG_SOFT"])
        buttons = {w.cget("text"): w for w in hud._bubble_widgets if isinstance(w, tk.Button)}
        copy = buttons[hud_text("copy_reply", "en")]
        expand = buttons[hud_text("expand_reply", "en")]
        self.assertEqual(copy.cget("activeforeground"), "#F7C95C")
        self.assertEqual(expand.cget("fg"), "#F7C95C")
        with mock.patch.multiple(hud.root, clipboard_clear=mock.Mock(), clipboard_append=mock.Mock()):
            copy.invoke()
        self.assertEqual(copy.cget("fg"), hud.THEME["voice"])

        chip = hud.attach_bar.winfo_children()[0]
        canvases = (hud.chat_canvas, hud.chat_scroll_canvas, chip, hud.orb_canvas, hud.status_canvas, hud.dock_canvas)
        self.assertTrue(hud.chat_scroll_canvas.find_all())
        for canvas in canvases:
            self._assert_warm_tk_colors(canvas, self._canvas_colors(canvas))
        for blend in (0.0, 1.0):
            hud._voice_blend = blend
            hud._draw_neural_orb()
            self._assert_warm_tk_colors(hud.orb_canvas, self._canvas_colors(hud.orb_canvas))
        for photo in hud._orb_glow_photos.values():
            glow = ImageTk.getimage(photo).convert("RGBA")
            pixels = {(red, green, blue) for _, (red, green, blue, alpha) in
                      glow.getcolors(glow.width * glow.height) if alpha}
            self.assertTrue(pixels)
            self.assertTrue(all(red >= max(green, blue) for red, green, blue in pixels))

        hud._retheme("standard")
        self.assertEqual(hud.btn_send.cget("bg"), "#38BDF8")
        hud._poll_theme(hud._theme_poll_mono + 3.0)
        self.assertEqual(hud.btn_send.cget("bg"), "#E8931E")
        assistant = next(w for w in hud._bubble_widgets if isinstance(w, tk.Text))
        self.assertEqual(assistant.tag_cget("code", "background"), HUD_THEMES["sovereign"]["code_bg"])

    def test_sovereign_layered_orb_pixels_and_transparent_hit_disk(self):
        import numpy as np

        hud = self._make_hud()
        orb = hud._orb_overlay
        self.assertIsNotNone(orb)
        y, x = np.ogrid[:orb.size, :orb.size]
        disk = np.hypot(x - orb.size / 2, y - orb.size / 2) <= orb.size * 0.43
        with mock.patch.object(hud, "_start_anim"):
            hud.show_window()
        self.assertTrue(np.all(orb._out_bgra[..., 3][disk] >= 2))
        for blend in (0.0, 0.5, 1.0):
            orb.render_and_blit(0.1, 0.3, 0.6, True, blend, 1.0)
            blue, green, red, alpha = np.moveaxis(orb._out_bgra, -1, 0)
            self.assertTrue(np.all(alpha[disk] >= 2))
            lit = (alpha > 60) & (np.maximum(red, blue) > 70)
            self.assertTrue(lit.any())
            self.assertGreater(np.mean(red[lit] >= np.maximum(green[lit], blue[lit])), .80)
            # Voice keeps the original warm palette. The desktop mesh can
            # have lilac highlights but must never pick up standard cyan.
            self.assertFalse(np.any(lit & (green > red) & (blue > red)))
            if blend == 1.0:
                self.assertTrue(np.all(red >= np.maximum(green, blue)))
            self.assertGreater(int(red.max()), 100)

    def test_sovereign_tray_icon_and_default_item_toggle(self):
        from app.hud_win32 import _Win32TrayIcon

        hud = self._make_hud(fallback=True)
        image = hud._create_tray_image().convert("RGBA")
        visible = {(r, g, b) for _, (r, g, b, alpha) in image.getcolors(image.width * image.height) if alpha}
        self.assertTrue({(232, 147, 30), (247, 201, 92)} <= visible)
        self.assertTrue(all(red >= max(green, blue) for red, green, blue in visible))

        menu_item = mock.Mock(side_effect=lambda text, action, **kw: SimpleNamespace(text=text, action=action, **kw))
        pystray = SimpleNamespace(MenuItem=menu_item, Menu=mock.Mock(), Icon=mock.Mock())
        tray = _Win32TrayIcon(ico_path=ROOT / "app/jarvis.ico", image=image, on_toggle=hud._on_tray_toggle)
        self.addCleanup(tray.stop)
        with mock.patch.dict(sys.modules, {"pystray": pystray}):
            self.assertTrue(tray._start_pystray())
            items = list(pystray.Menu.call_args.args[0]())
        default, = [item for item in items if isinstance(item, SimpleNamespace) and item.default]
        hud.show_window()
        icon = pystray.Icon.return_value
        with mock.patch.object(hud.root, "after", wraps=hud.root.after) as after:
            default.action(icon, default)
            after.assert_called_once_with(0, hud.toggle_visibility)
        self._pump_until(hud, lambda: not hud._visible)
        default.action(icon, default)
        self._pump_until(hud, lambda: hud._visible)

    def test_native_tray_left_click_toggles_hud(self):
        from app import hud_win32

        hud = self._make_hud(fallback=True)
        tray = hud_win32._Win32TrayIcon(ico_path=ROOT / "app/jarvis.ico", image=hud._create_tray_image(),
                                       on_toggle=hud._on_tray_toggle)
        shell = SimpleNamespace(Shell_NotifyIconW=mock.Mock(return_value=True))
        self.enterContext(mock.patch.object(hud_win32, "_SHELL32", shell))
        with mock.patch.object(tray, "_start_pystray", return_value=False):
            tray.start()

        def stop_tray():
            tray.stop()
            tray._thread.join(timeout=3)

        self.addCleanup(stop_tray)
        self._pump_until(hud, lambda: tray._nid is not None)
        self.assertTrue(tray._hicon)
        self.assertTrue(tray._owns_hicon)
        post = ctypes.WinDLL("user32").PostMessageW
        post.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        post.restype = wintypes.BOOL
        hud.show_window()
        for visible in (False, True):
            self.assertTrue(post(tray._hwnd, 0x0414, 0, 0x0202))  # Tray callback carrying WM_LBUTTONUP.
            self._pump_until(hud, lambda: hud._visible == visible)

    def test_taskbar_activation_toggles_and_system_restore_opens_hud(self):
        from app import hud_win32

        hud = self._make_hud(fallback=True, taskbar=True)
        self.assertTrue(hud._taskbar_hwnd)
        user32 = ctypes.WinDLL("user32")
        send = user32.SendMessageW
        send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        send.restype = wintypes.LPARAM

        hud.show_window()
        send(hud._taskbar_hwnd, hud_win32.WM_ACTIVATE, 2, 0)
        hud.root.update()
        self.assertTrue(hud._visible)
        self.assertFalse(hud._minimizing)

        hud._last_shown_mono -= 0.31
        send(hud._taskbar_hwnd, hud_win32.WM_ACTIVATE, 2, 0)
        self._pump_until(hud, lambda: not hud._visible)
        self.assertTrue(user32.IsIconic(hud._taskbar_hwnd))

        # The next click happens after the window activation suppression interval.
        hud._last_hidden_mono -= 0.41
        send(hud._taskbar_hwnd, hud_win32.WM_ACTIVATE, (1 << 16) | 2, 0)
        self._pump_until(hud, lambda: hud._visible)
        self.assertFalse(user32.IsIconic(hud._taskbar_hwnd))

        send(hud._taskbar_hwnd, hud_win32.WM_SYSCOMMAND, hud_win32.SC_MINIMIZE, 0)
        self._pump_until(hud, lambda: not hud._visible)
        send(hud._taskbar_hwnd, hud_win32.WM_SYSCOMMAND, hud_win32.SC_RESTORE, 0)
        self._pump_until(hud, lambda: hud._visible)

        # Clicking "后台挂起" (withdraw_hud default to_tray=True) removes taskbar icon completely into system tray.
        hud.withdraw_hud()
        self._pump_until(hud, lambda: not hud._visible and not hud._minimizing)
        self.assertFalse(user32.IsWindowVisible(hud._taskbar_hwnd))
        hud.show_window()
        self.assertTrue(user32.IsWindowVisible(hud._taskbar_hwnd))
        self.assertFalse(user32.IsIconic(hud._taskbar_hwnd))

    def test_authenticated_quit_exits_hud_loop(self):
        from jarvis_ctl import try_ipc_control_hud

        hud = self._make_hud(fallback=True, ipc=True)
        bus = hud.ipc_bus
        self.assertIsNotNone(bus)
        reply = try_ipc_control_hud("QUIT", pipe_name=bus.pipe_name, token_path=bus.token_path,
                                    allow_legacy_fallback=False)
        self.assertEqual(reply, {"ok": True, "via": "named_pipe", "result": {"ok": True, "action": "QUIT"}})
        hud.root.after(2000, hud.root.quit)
        hud.run()
        self.assertTrue(hud._quit_requested)
        self.assertIsNone(hud.ipc_bus)
        self.assertFalse(bus.token_path.exists())

    def test_force_hud_replaces_old_process_after_real_quit(self):
        import jarvis_ctl
        from app import jarvis_hud
        from app.hud_win32 import SingleInstanceGuard
        from core.ipc_bus import get_default_pipe_name

        data = Path(self.enterContext(TemporaryDirectory()))
        pipe = get_default_pipe_name(f"test-hud-replace-{os.getpid()}")
        token, ready = data / "token", data / "ready"
        mutex = f"Local\\JarvisOS_TestHudReplace_{os.getpid()}"
        old_entry = data / "jarvis_ctl.py"
        old_entry.write_text('''
from pathlib import Path
import sys
from threading import Event
from app.hud_win32 import SingleInstanceGuard
from core.ipc_bus import IpcBusServer

pipe, token, ready, mutex = sys.argv[3:]
guard = SingleInstanceGuard(mutex)
assert not guard.already_running
finished = Event()
bus = IpcBusServer(pipe_name=pipe, token_path=token)

def control(params):
    action = params["action"]
    assert action == "QUIT"
    finished.set()
    return {"ok": True, "action": action}

bus.register("hud.control", control)
bus.start()
try:
    Path(ready).touch()
    if not finished.wait(15):
        sys.exit(3)
finally:
    bus.stop()
    guard.release()
''', encoding="utf-8")
        old = jarvis_proc.popen(
            [sys.executable, str(old_entry), "hud", "--foreground", pipe, str(token), str(ready), mutex],
            cwd=data, env=dict(os.environ, PYTHONPATH=str(ROOT), JARVIS_TEST_MODE="1", JARVIS_DATA_DIR=str(data),
                               JARVIS_ENV_FILE=""),
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        def stop_old():
            if old.poll() is None:
                old.terminate()
                old.wait(timeout=3)

        self.addCleanup(stop_old)
        deadline = time.monotonic() + 5
        while not ready.exists() and old.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready.exists())
        request = jarvis_ctl.try_ipc_control_hud

        def start_replacement():
            self.assertEqual(old.wait(timeout=1), 0)
            self.assertEqual(sys.argv[1:], ["--hidden"])
            guard = SingleInstanceGuard(mutex)
            try:
                self.assertFalse(guard.already_running)
            finally:
                guard.release()
            return 0

        with (
            mock.patch.object(jarvis_ctl, "ROOT_DIR", data),
            mock.patch.object(jarvis_ctl, "HUD_MUTEX_NAME", mutex),
            mock.patch.object(jarvis_ctl, "try_ipc_control_hud", side_effect=lambda action: request(
                action, pipe_name=pipe, token_path=token, allow_legacy_fallback=False,
            )) as ipc,
            mock.patch.object(jarvis_hud, "main", side_effect=start_replacement) as launch,
        ):
            self.assertEqual(jarvis_ctl.main(["hud", "--force-hud", "--foreground", "--hidden"]), 0)
            ipc.assert_called_once_with("QUIT")
            launch.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
