"""Desktop input, first-run entry and connection flow with synthetic data only."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import proc as jarvis_proc
from core.paths import ROOT_DIR


@unittest.skipUnless(sys.platform == "win32", "Windows desktop")
class ComposerTests(unittest.TestCase):
    def setUp(self):
        from app.test_product_ux_v03 import Win32HudTests

        fixture = Win32HudTests()
        self.addCleanup(fixture.doCleanups)
        self.hud = hud = fixture._make_hud(fallback=True)
        hud.show_window()
        hud.root.update()
        self.entry = hud.input_text
        self.entry.event_generate("<FocusIn>")
        self.entry.focus_force()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(hud, "_post_ui", side_effect=lambda fn, *args: fn(*args)))

    def test_failure_returns_the_exact_draft_only_on_request(self):
        hud = self.hud
        image = self.folder / "picture.png"
        image.touch()
        hud._add_attachment(image)
        hud._snap_ctx_map[image] = "window"
        self.entry.insert("1.0", "first\nsecond")
        hud._submit_from_input()
        hud.orchestrator.submit.call_args.kwargs["on_error"]("offline")
        self.assertEqual(self.entry.get("1.0", "end-1c"), "")
        self.assertEqual(hud._startup_mode, "recover")
        hud._startup_bar.winfo_children()[0].winfo_children()[0].invoke()
        self.assertEqual(self.entry.get("1.0", "end-1c"), "first\nsecond")
        self.assertEqual(hud._attachments, {image: None})
        self.assertEqual(hud._snap_ctx_map[image], "window")
        self.assertEqual(hud.orchestrator.submit.call_count, 1)
        hud._remove_attachment(image)
        self.assertNotIn(image, hud._snap_ctx_map)

    def test_unconfigured_user_can_connect_while_recovering(self):
        hud = self.hud
        hud._brain_lit = False
        hud._startup_mode = "welcome"
        self.entry.insert("1.0", "first")
        hud._submit_from_input()
        hud.orchestrator.submit.call_args.kwargs["on_error"]("offline")
        buttons = hud._startup_bar.winfo_children()
        self.assertEqual(len(buttons), 2)
        with patch.object(hud, "open_cockpit") as connect:
            buttons[1].winfo_children()[0].invoke()
            connect.assert_called_once_with(connect=True)
        buttons[0].winfo_children()[0].invoke()
        self.assertEqual(hud._startup_mode, "welcome")
        self.assertEqual(self.entry.get("1.0", "end-1c"), "first")

    def test_late_error_never_overwrites_another_turn(self):
        from app.hud_composer import restore

        hud = self.hud
        self.entry.insert("1.0", "first")
        hud._submit_from_input()
        first = hud.orchestrator.submit.call_args.kwargs["on_error"]
        self.entry.insert("1.0", "second")
        hud._submit_from_input()
        first("offline")
        self.assertNotEqual(hud._startup_mode, "recover")
        self.entry.insert("1.0", "unsent")
        restore(hud)
        self.assertEqual(self.entry.get("1.0", "end-1c"), "unsent")
        self.entry.delete("1.0", "end")
        restore(hud)
        self.assertEqual(self.entry.get("1.0", "end-1c"), "second")
        hud.trigger_reset()
        self.assertIsNone(hud._last_draft)

    def test_draft_can_rearm_expired_handshake_without_transmitting_input(self):
        hud = self.hud
        hud._brain_lit = True
        launch = hud.orchestrator.prewarm_desktop
        launch.reset_mock()
        self.entry.insert("1.0", "private draft")
        hud.root.update()
        self.entry.insert("end", " still editing")
        image = self.folder / "unused.png"
        image.touch()
        hud._add_attachment(image)
        hud.root.update()
        launch.assert_called_once_with()
        hud._last_draft_prime -= 91
        self.entry.delete("1.0", "end")
        hud.root.update()
        launch.assert_called_once_with()
        launch.reset_mock()
        self.entry.insert("1.0", "next draft")
        hud.root.update()
        launch.assert_called_once_with()
        hud.orchestrator.submit.assert_not_called()

    def test_attachment_only_handshake_skips_projects_and_inactive_desktop(self):
        hud = self.hud
        hud._brain_lit = True
        launch = hud.orchestrator.prewarm_desktop
        launch.reset_mock()
        file = self.folder / "placeholder.pdf"
        file.touch()
        hud._add_attachment(file, project_dir=self.folder)
        hud._remove_attachment(file)
        for state in ({"_busy": True}, {"_brain_lit": False}, {"_visible": False}):
            with patch.multiple(hud, **state):
                hud._prepare_draft()
        launch.assert_not_called()
        hud._add_attachment(file)
        launch.assert_called_once_with()
        hud.orchestrator.submit.assert_not_called()

    def test_long_paste_keeps_input_usable_and_does_not_send(self):
        text = "test" * 3000 + "\nend"
        self.entry.insert("1.0", text)
        self.hud.root.update()
        self.assertEqual(self.entry.get("1.0", "end-1c"), text)
        self.assertEqual(int(self.entry.cget("height")), 4)
        self.hud.orchestrator.submit.assert_not_called()

    def test_multiple_attachments_fit_and_keep_every_file(self):
        import tkinter as tk
        hud = self.hud
        for i in range(8):
            path = self.folder / ("long-report-%d-with-repeated-text.pdf" % i)
            path.touch()
            hud._add_attachment(path)
        hud.root.update()
        self.assertEqual(len(hud._attachments), 8)
        last = hud.attach_bar.winfo_children()[-1]
        self.assertIsInstance(last, tk.Button)
        self.assertIn("8", last["text"])
        self.assertLessEqual(last.winfo_x() + last.winfo_width(), hud._dock_width)
        self.assertGreaterEqual(last.winfo_width(), last.winfo_reqwidth())

    def test_selection_button_stages_without_using_whole_screen_capture(self):
        with patch.object(self.hud._snipper, "start_snip") as snip, \
                patch("app.jarvis_hud.capture_screen_snapshot") as entire:
            self.hud.btn_snap.invoke()
            snip.assert_called_once_with()
            entire.assert_not_called()
            self.hud.orchestrator.submit.assert_not_called()

    def test_rejected_folder_is_explained_without_echoing_its_name(self):
        path = self.folder / "private-name"
        path.mkdir()
        with patch("app.jarvis_hud.stage_directory_drop", side_effect=ValueError(str(path))):
            self.hud._on_file_drop([path])
        self.assertEqual(self.hud._bubbles[-1].role, "error")
        self.assertNotIn(path.name, self.hud._bubbles[-1].text)
        self.assertFalse(self.hud._attachments)


class FirstUseTests(unittest.TestCase):
    def test_failed_cockpit_launch_returns_specific_error(self):
        import jarvis_ctl

        with patch("core.bootstrap.is_onboarding_needed", return_value=True), \
                patch("app.cockpit_window.open_cockpit", return_value={"ok": False}), \
                patch("sys.stderr"):
            self.assertEqual(jarvis_ctl.main(["hud"]), 11)

    @unittest.skipUnless(shutil.which("node"), "Node required")
    def test_only_requested_login_can_advance_automatically(self):
        code = r"""
const vm = require('node:vm'), assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(process.argv[2], 'utf8');
const actions = [];
const context = vm.createContext({
  DATA: {}, CUR_LANG: 'en', document: {getElementById: () => null},
  closeCfgModal: () => actions.push('closed'), actions, uiT: key=>key,
  window:{addEventListener(){}}
});
vm.runInContext(source + `
  tourStarted=true; tourPage="brain"; tourIcebreaker = () => actions.push("next");
  const ov={any_provider_connected:true, connected_providers:["domestic","agy"]};
  tourWaiting="api";tourOverview(ov);
  tourWaiting="codex";tourOverview(ov);
  actions.push("before");
  tourOverview({...ov, connected_providers:["codex"]});
`, context);
assert.deepEqual(actions, ['before','closed','next']);
// Selecting a subscription isn't consent to install missing software.
const calls = [];
const button = {scrollIntoView(){}, focus(){ calls.push('focused') }};
context.document.querySelector = () => button;
Object.assign(context, {
  closeDrawer(){}, ensureUnlockedThen: fn=>fn(), loadConfigStateAndOpen: async()=>true,
  clearInterval(){}, triggerOauthAction: async id=>calls.push(id),
  CFG_STATE:{cli_installed:{codex:false}}, calls
});
vm.runInContext("guideLogin=()=>{}; tourConnect('codex')", context).then(async () => {
  assert.deepEqual(calls,['focused']);
  context.CFG_STATE.cli_installed.codex = true;
  await vm.runInContext("tourConnect('codex')", context);
  assert.deepEqual(calls,['focused','codex']);
}).catch(e=>{console.error(e); process.exitCode=1;});
"""
        result = jarvis_proc.run([shutil.which("node"), "-", str(ROOT_DIR / "scripts/cockpit_tour.js")],
                                input=code, cwd=ROOT_DIR, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
