"""Headless coverage for Windows tray callbacks, alert routing, and HUD idle."""
from __future__ import annotations

import ctypes
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from app import hud_win32 as native
from app.hud_alerts import BackgroundAlerts, migrate_alerts, peer_card_source
from app.hud_idle_collapse import IdleCollapse
from app.hud_orb_mode import HudOrbMode, OrbFrame
from app.hud_orb_surface import OrbSurface
from app.hud_tray_log import ensure_console_streams


class TrayTests(unittest.TestCase):
    def setUp(self):
        self.log = self.enterContext(patch.object(native, "tray_logger")).return_value
        self.api = self.enterContext(patch.object(native, "_USER32"))
        self.shell = self.enterContext(patch.object(native, "_SHELL32"))
        self.tray = native._Win32TrayIcon(
            ico_path=None, on_toggle=Mock(), on_quit=Mock(), on_alerts=Mock(),
            on_recover_orb=Mock(), on_alert_click=Mock(), on_expand_orb=Mock(),
        )
        self.enterContext(patch.object(self.tray, "_menu_user32", return_value=self.api))
        self.api.TrackPopupMenu.return_value = 0
        self.tray._hwnd = 81
        self.tray._nid = native._NOTIFYICONDATAW(
            cbSize=ctypes.sizeof(native._NOTIFYICONDATAW), hWnd=81, uID=1, uFlags=7,
            uCallbackMessage=native._WM_TRAY,
        )

    def test_mouse_and_menu_key_use_native_popup(self):
        for msg, param in ((native._WM_TRAY, 0x0205), (native._WM_TRAY, 0x007B), (0x007B, -1)):
            with self.subTest(msg=msg, param=param):
                self.api.TrackPopupMenu.reset_mock()
                self.assertEqual(self.tray._wndproc(81, msg, 1, param), 0)
                self.api.TrackPopupMenu.assert_called_once()
        self.api.SetForegroundWindow.assert_called_with(81)
        self.api.PostMessageW.assert_any_call(81, 0, 0, 0)

    def test_bad_item_keeps_next_item_and_bad_labels_fall_back(self):
        self.tray._menu_items = Mock(return_value=[(1018, "Alerts"), (1005, "Quit")])
        self.api.AppendMenuW.side_effect = [OSError("item failed"), True]
        self.api.TrackPopupMenu.return_value = 1005
        self.tray._show_menu(81, point=(6, 10))
        self.log.exception.assert_called_with("Menu item failed command=%s", 1018)
        self.tray._callbacks[1005].assert_called_once()
        self.api.AppendMenuW.reset_mock(side_effect=True)
        self.tray._menu_items.side_effect = RuntimeError("labels failed")
        self.tray._show_menu(81, point=(6, 10))
        self.log.exception.assert_called_with("Could not build menu labels")
        self.assertEqual([args.args[2:] for args in self.api.AppendMenuW.call_args_list],
                         [(1001, "Open"), (1005, "Exit")])
        self.api.DestroyMenu.assert_called()

    def test_dispatch_failures_are_logged(self):
        self.tray._callbacks[1001].side_effect = RuntimeError("UI callback failed")
        self.tray._wndproc(81, native._WM_TRAY, 1, 0x0202)
        self.log.exception.assert_called_with("Command failed command=%s", 1001)

    def test_get_rect_failure_reregisters_and_taskbar_created_readds(self):
        self.shell.Shell_NotifyIconGetRect.return_value = -2147467259
        self.tray._wndproc(81, 0x0113, native._TRAY_TIMER, 0)
        self.assertEqual([args.args[0] for args in self.shell.Shell_NotifyIconW.call_args_list], [2, 0, 4])
        self.assertEqual(self.tray._nid.uTimeoutOrVersion, 3)
        identifier = self.shell.Shell_NotifyIconGetRect.call_args.args[0]._obj
        self.assertEqual((identifier.hWnd, identifier.uID), (81, 1))
        self.api.SetTimer.assert_called_with(81, native._TRAY_TIMER, 20_000, None)

        self.shell.Shell_NotifyIconW.reset_mock()
        self.shell.Shell_NotifyIconGetRect.return_value = 0
        self.tray._check_registration()
        self.shell.Shell_NotifyIconW.assert_not_called()
        self.tray._taskbar_created = 0xC020
        self.tray._wndproc(81, 0xC020, 0, 0)
        self.assertEqual([args.args[0] for args in self.shell.Shell_NotifyIconW.call_args_list], [2, 0, 4])

    def test_startup_failure_retries_with_backoff(self):
        add_replies = iter([False, False, True])
        self.shell.Shell_NotifyIconW.side_effect = lambda op, _nid: next(add_replies) if op == 0 else True
        self.tray._check_registration(readd=True)
        self.shell.Shell_NotifyIconGetRect.return_value = -1
        for _ in range(2):
            self.tray._wndproc(81, 0x0113, native._TRAY_TIMER, 0)
        self.assertEqual([args.args[2] for args in self.api.SetTimer.call_args_list], [1000, 2000, 20000])
        self.assertEqual(self.tray._retry, 0)

    def test_notification_modifies_only_info_and_click_wakes(self):
        with patch.object(native, "fullscreen_busy", return_value=False):
            self.tray.notify("Current identity", "A task finished")
            self.tray._wndproc(81, native._WM_TRAY_WORK, 0, 0)
        operation, ref = self.shell.Shell_NotifyIconW.call_args.args
        data = ref._obj
        self.assertEqual((operation, data.uFlags, data.szInfoTitle, data.szInfo),
                         (1, 0x10, "Current identity", "A task finished"))
        self.assertEqual((self.tray._nid.uFlags, self.tray._nid.uCallbackMessage), (7, native._WM_TRAY))
        self.tray._wndproc(81, native._WM_TRAY, 1, native._NIN_BALLOONUSERCLICK)
        self.tray._callbacks[1020].assert_called_once()

    def test_none_streams_are_writable_and_existing_streams_survive(self):
        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            ensure_console_streams()
            output, error = sys.stdout, sys.stderr
            try:
                ensure_console_streams()
                self.assertIs(sys.stdout, output)
                self.assertIs(sys.stderr, error)
                print("output", flush=True)
                sys.stderr.write("error")
                sys.stderr.flush()
            finally:
                output.close()
                error.close()


class HudAlertTests(unittest.TestCase):
    def setUp(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("app.hud_orb_mode.get_data_dir", return_value=data))
        self.fullscreen = self.enterContext(patch("app.hud_orb_mode.win32.fullscreen_busy", return_value=False))
        self.enterContext(patch("app.hud_orb_mode.win32.foreground_is", return_value=False))
        self.enterContext(patch("app.hud_alerts.get_agent_display_name", return_value="Current identity"))
        self.hud = Mock(_ui_lang="zh-CN", _visible=False, _minimizing=False, _last_interact_mono=0.0,
                        _drag_origin=None, _busy=True, _reply_stream=None)
        self.hud.voice.listening = self.hud.voice.tts_enabled = self.hud._voice_ui.preview.active = False
        self.hud._peer_tooltip.return_value = "Ready"
        self.mode = HudOrbMode(self.hud)
        self.mode.low_power.enabled = False

    def test_migration_preserves_opt_out_explicit_tts_and_current_preferences(self):
        for legacy in (True, False):
            state = {"status_voice": legacy, "orb_size": "l"}
            self.assertTrue(migrate_alerts(state))
            self.assertEqual(state["alerts_enabled"], legacy)
            self.assertEqual(state.get("tts_enabled", False), legacy)
            self.assertNotIn("status_voice", state)
            self.assertEqual(state["orb_size"], "l")
        state = {"alerts_enabled": False, "tts_enabled": False, "status_voice": True}
        migrate_alerts(state)
        self.assertEqual(state, {"alerts_enabled": False, "tts_enabled": False})
        self.assertTrue(self.mode.status_voice.enabled)
        self.assertFalse(self.hud.voice.tts_enabled)

    def test_hidden_completion_and_mobile_deliver_once_and_click_reads(self):
        event = self.mode.request_started("Weekly report")
        handler = Mock()
        self.mode.finish_request(event, handler, "result")
        self.mode.finish_request(event, handler, "duplicate")
        self.mode.note_mobile_message()
        self.assertEqual(self.hud._tray.notify.call_args_list, [
            call("Current identity", "「Weekly report」已完成，有空请审核。"),
            call("Current identity", "收到手机的消息。"),
        ])
        handler.assert_called_once_with("result")
        self.assertEqual(self.mode._badge.count, 2)
        self.mode.open_alert()
        self.hud.show_window.assert_called_once()
        self.assertEqual(self.mode._badge.count, 0)

    def test_group_task_uses_completion_copy(self):
        self.mode.note_group_task("Group report\nLong request")
        self.hud._tray.notify.assert_called_once_with("Current identity", "「Group report」已完成，有空请审核。")

    def test_suspended_alert_and_group_source(self):
        self.mode.low_power.suspend()
        self.mode.note_message("group:100", name=peer_card_source("📨【来自 New Name · shortid 转交】\nMessage"))
        self.hud._tray.notify.assert_called_once_with("Current identity", "收到New Name的消息。")
        self.assertEqual(peer_card_source("📨【New Name 转达回信】\nMessage"), "New Name")
        self.hud.show_window.assert_not_called()
        self.mode.open_alert()
        self.assertFalse(self.mode.suspended)
        self.hud.show_window.assert_called()
        self.assertEqual(self.mode._badge.count, 0)

    def test_dnd_and_fullscreen_hold_new_bubbles_until_allowed(self):
        self.mode._transition.state = "orb"
        self.mode.note_message("peer:1")
        self.assertEqual(self.mode._display_unread, 1)
        self.assertGreater(self.mode._badge.pulse, 0)
        self.mode.toggle_dnd()
        self.mode.note_message("peer:2")
        self.assertEqual((self.mode._display_unread, self.mode._badge.count, self.mode._badge.pulse), (1, 2, 0))
        self.fullscreen.return_value = True
        self.mode.toggle_dnd()
        self.mode.note_message("peer:3", watching=True)
        self.assertEqual((self.mode._display_unread, self.mode._badge.count), (1, 3))
        self.fullscreen.return_value = False
        self.mode._sync_alert_visibility(animate=True)
        self.assertEqual(self.mode._display_unread, 3)
        self.hud._tray.notify.assert_not_called()
        self.mode.toggle_alerts()
        self.assertEqual(self.mode._display_unread, 0)

    def test_burst_is_bounded_and_aggregated_by_kind(self):
        alerts, send = BackgroundAlerts(), Mock()
        for now in (0, 1, 2, 3):
            alerts.note("task", "A" * 80, now, "zh-CN", send)
        alerts.note("message", "source", 5, "zh-CN", send)
        alerts.flush(19, "zh-CN", send)
        self.assertEqual(send.call_count, 2)
        alerts.flush(20, "zh-CN", send)
        self.assertEqual(send.call_count, 3)
        body = send.call_args.args[1]
        self.assertLessEqual(len(body), 60)
        self.assertTrue(body.endswith("还有 2 条"))

    def test_long_desktop_turn_stays_open_then_resumes_idle_after_answer(self):
        self.hud._visible = True
        self.hud._reply_stream = object()
        self.mode.toggle = Mock()
        with (patch("app.hud_orb_mode.win32.left_button_down", return_value=False),
              patch("app.hud_orb_mode.win32.cursor_in_window", return_value=False),
              patch("app.hud_orb_mode.win32.cockpit_foreground", return_value=False)):
            self.mode._poll_idle(31, False)
            self.mode._poll_idle(70, False)
            self.hud._reply_stream = None
            self.mode._poll_idle(99, False)
            self.mode.toggle.assert_not_called()
            self.mode._poll_idle(100, False)
            self.mode.toggle.assert_called_once()

    def test_busy_does_not_block_idle_but_cursor_voice_and_cockpit_do(self):
        self.hud._visible = True
        self.mode.toggle = Mock()
        with (patch("app.hud_orb_mode.win32.left_button_down", return_value=False),
              patch("app.hud_orb_mode.win32.cursor_in_window", return_value=True) as cursor,
              patch("app.hud_orb_mode.win32.cockpit_foreground", return_value=False) as cockpit):
            self.mode._poll_idle(30, False)
            cursor.return_value = False
            cockpit.return_value = True
            self.mode._poll_idle(60, False)
            cockpit.return_value = False
            self.hud._voice_ui.preview.active = True
            self.mode._poll_idle(90, False)
            self.hud._voice_ui.preview.active = False
            self.mode._poll_idle(119.99, False)
            self.mode.toggle.assert_not_called()
            self.mode._poll_idle(120, False)
            self.mode.toggle.assert_called_once()
        idle = IdleCollapse({"idle_collapse_seconds": 4})
        self.assertFalse(idle.due(3.9, 0, blocked=False))
        self.assertTrue(idle.due(4, 0, blocked=False))

    def test_orb_right_button_queues_native_popup(self):
        overlay = Mock(_hwnd=81, size=260)
        overlay._top.winfo_id.return_value = 81
        controls = Mock()
        with patch.object(ctypes.windll, "comctl32", controls):
            surface = OrbSurface(overlay, self.mode._pointer, Mock())
        self.mode._surface = surface
        self.mode._transition.state = "orb"
        self.mode._transition.frame = OrbFrame(0, 0, 260, 0)
        surface.visible, surface._frame = True, (0, 0, 260)
        callback = controls.SetWindowSubclass.call_args.args[1]
        with (patch("app.hud_orb_surface.win32.cursor_position", return_value=(130, 130)),
              patch("app.hud_orb_surface.tray_logger")):
            self.assertEqual(callback(81, 0x0205, 0, 0, 1, 0), 0)
        self.hud._post_ui.assert_called_once_with(self.mode._show_menu, (130, 130))
        fn, point = self.hud._post_ui.call_args.args
        fn(point)
        self.hud._tray.show_orb_menu.assert_called_once_with((130, 130))


if __name__ == "__main__":
    unittest.main()
