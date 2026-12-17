"""Headless tests for v0.8.9 hotkey arbitration and desktop snipping."""

from __future__ import annotations

import ctypes
import io
import os
import queue
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from app import hotkey, snip_capture as snip
from app.config import HudSettings


class HotkeyTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.login = False
        self.primary_available = True
        self.fallback_available = True
        self.callback = mock.Mock()
        self.u32 = mock.Mock()
        self.u32.RegisterHotKey.side_effect = self.register
        self.manager = hotkey.SnipHotkeyManager(
            self.callback, user32_api=self.u32, login_detector=lambda: self.login, clock=lambda: self.now,
        )
        self.primary = self.manager.HOTKEY_ID_PRIMARY
        self.fallback = self.manager.HOTKEY_ID_FALLBACK

    def register(self, _window, hotkey_id, _modifiers, _key):
        return self.primary_available if hotkey_id == self.primary else self.fallback_available

    def test_primary_available_registers_only_primary(self):
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+A")
        self.assertTrue(self.manager.holding_primary)
        self.assertFalse(self.manager.holding_fallback)
        self.u32.RegisterHotKey.assert_called_once_with(None, self.primary, *hotkey.parse_hotkey("ctrl+alt+a"))
        self.u32.UnregisterHotKey.assert_not_called()

    def test_conflict_falls_back_then_reclaims_and_releases_fallback(self):
        self.primary_available = False
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+X")
        self.assertFalse(self.manager.holding_primary)
        self.assertTrue(self.manager.holding_fallback)
        self.assertEqual(self.u32.RegisterHotKey.call_args_list, [
            mock.call(None, self.primary, *hotkey.parse_hotkey("ctrl+alt+a")),
            mock.call(None, self.fallback, *hotkey.parse_hotkey("ctrl+alt+x")),
        ])
        self.primary_available = True
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+A")
        self.u32.UnregisterHotKey.assert_called_once_with(None, self.fallback)
        self.assertFalse(self.manager.holding_fallback)

    def enter_wechat_yield(self):
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+A")
        self.login, self.now = True, 3
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+X")
        self.u32.UnregisterHotKey.assert_called_once_with(None, self.primary)
        self.assertFalse(self.manager.holding_primary)
        self.now = 8
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+X")  # Extend grace through t=20.
        self.login, self.now = False, 19.99
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+X")
        self.assertEqual(self.u32.RegisterHotKey.call_count, 2)
        self.now = 20

    def test_completed_wechat_login_holds_fallback_after_grace(self):
        self.enter_wechat_yield()
        self.primary_available = False
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+X")
        self.assertEqual(self.u32.RegisterHotKey.call_count, 3)
        self.u32.UnregisterHotKey.assert_called_once_with(None, self.primary)

    def test_closed_wechat_login_reclaims_primary_after_grace(self):
        self.enter_wechat_yield()
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+A")
        self.assertEqual(self.u32.UnregisterHotKey.call_args_list, [
            mock.call(None, self.primary), mock.call(None, self.fallback),
        ])

    def test_both_hotkeys_contested_retry_without_holding_either(self):
        self.primary_available = self.fallback_available = False
        self.assertIsNone(self.manager.reconcile_once())
        self.assertFalse(self.manager.holding_primary or self.manager.holding_fallback)
        self.fallback_available = True
        self.assertEqual(self.manager.reconcile_once(), "CTRL+ALT+X")

    def test_disabled_primary_and_disabled_or_invalid_fallback(self):
        for token in ("", "NONE", " off ", "0", "false"):
            with self.subTest(token=token):
                manager = hotkey.SnipHotkeyManager(self.callback, primary=token, user32_api=self.u32)
                self.assertIsNone(manager.reconcile_once())
                self.assertIsNone(manager.start())
        self.u32.RegisterHotKey.assert_not_called()
        self.primary_available = False
        for token in ("off", "ctrl+unsupported"):
            with self.subTest(token=token):
                manager = hotkey.SnipHotkeyManager(
                    self.callback, fallback=token, user32_api=self.u32, login_detector=lambda: False,
                )
                self.assertIsNone(manager.reconcile_once())
        self.assertEqual([call.args[1] for call in self.u32.RegisterHotKey.call_args_list], [self.primary] * 2)

    def test_env_defaults_disable_and_normalize(self):
        with mock.patch("app.config.load_dotenv"), mock.patch.dict(os.environ, {}, clear=True):
            defaults = HudSettings.from_env()
            self.assertEqual((defaults.snip_hotkey, defaults.snip_fallback_hotkey), ("ctrl+alt+a", "ctrl+alt+x"))
            os.environ.update(JARVIS_SNIP_HOTKEY=" OFF ", JARVIS_SNIP_FALLBACK_HOTKEY=" Ctrl+Alt+PrtSc ")
            settings = HudSettings.from_env()
            self.assertIsNone(settings.snip_hotkey)
            self.assertEqual(settings.snip_fallback_hotkey, "ctrl+alt+prtsc")
            os.environ["JARVIS_SNIP_FALLBACK_HOTKEY"] = "false"
            self.assertIsNone(HudSettings.from_env().snip_fallback_hotkey)

    def test_parser_expanded_keys(self):
        keys = {"esc": 0x1B, "escape": 0x1B, "printscreen": 0x2C, "prtsc": 0x2C}
        keys.update({f"f{i}": 0x6F + i for i in range(3, 12)})
        for key, vk in keys.items():
            with self.subTest(key=key):
                self.assertEqual(hotkey.parse_hotkey("ctrl+" + key), (0x4002, vk))

    def test_thread_timer_reconciles_debounces_and_releases_on_stop(self):
        timer = 0x10000 + self.manager.TIMER_ID
        messages = queue.Queue()
        reached = queue.Queue()
        kernel = mock.Mock()
        kernel.GetCurrentThreadId.return_value = 42
        self.u32.SetTimer.return_value = timer

        def get_message(ptr, *_args):
            message, key, now = messages.get(timeout=3)
            self.now = now
            ptr._obj.message, ptr._obj.wParam = message, key
            if message == 0x0401:  # FIFO barrier used to observe all earlier messages.
                reached.put(True)
            return 0 if message == hotkey.WM_QUIT else 1

        self.u32.GetMessageW.side_effect = get_message
        self.u32.PostThreadMessageW.side_effect = lambda _thread, msg, key, _: messages.put((msg, key, 1))
        manager = hotkey.SnipHotkeyManager(
            self.callback, user32_api=self.u32, kernel32_api=kernel,
            login_detector=lambda: self.login, clock=lambda: self.now,
        )
        self.addCleanup(manager.stop)
        self.assertEqual(manager.start(), "CTRL+ALT+A")
        self.assertTrue(manager._thread.daemon)
        self.u32.SetTimer.assert_called_once_with(None, manager.TIMER_ID, 1500, None)
        messages.put((hotkey.WM_HOTKEY, self.primary, 0.0))
        messages.put((hotkey.WM_HOTKEY, self.primary, 0.10))
        self.login = True
        messages.put((hotkey.WM_TIMER, timer, 0.15))
        messages.put((hotkey.WM_HOTKEY, self.primary, 0.20))  # Queued before release.
        messages.put((hotkey.WM_HOTKEY, self.fallback, 0.21))
        messages.put((0x0401, 0, 0.30))
        reached.get(timeout=3)
        self.assertEqual(self.callback.call_count, 2)
        self.assertEqual(manager.active_hotkey, "CTRL+ALT+X")
        manager.stop()
        self.u32.PostThreadMessageW.assert_called_once_with(42, hotkey.WM_QUIT, 0, 0)
        self.u32.KillTimer.assert_called_once_with(None, timer)
        self.assertEqual(self.u32.UnregisterHotKey.call_args_list, [
            mock.call(None, self.primary), mock.call(None, self.fallback),
        ])
        self.assertIsNone(manager.active_hotkey)
        self.assertFalse(manager._thread.is_alive())


class WeChatClassifierTests(unittest.TestCase):
    def setUp(self):
        self.u32 = mock.Mock()
        self.k32 = mock.Mock()
        self.u32.GetForegroundWindow.return_value = 0x100000123
        self.u32.IsWindowVisible.return_value = True
        self.u32.IsIconic.return_value = False
        self.u32.GetClassNameW.side_effect = self.get_class
        self.u32.GetWindowThreadProcessId.side_effect = self.get_pid
        self.u32.GetWindowRect.side_effect = self.get_rect
        self.k32.OpenProcess.return_value = 0x100000456
        self.k32.QueryFullProcessImageNameW.side_effect = self.get_image
        self.name = "QtWindow"
        self.exe = "Weixin.exe"
        self.size = 380, 520

    def get_class(self, _hwnd, buffer, _length):
        buffer.value = self.name
        return len(self.name)

    @staticmethod
    def get_pid(_hwnd, ptr):
        ptr._obj.value = 73
        return 1

    def get_rect(self, _hwnd, ptr):
        rect = ptr._obj
        rect.left, rect.top = -900, -100
        rect.right, rect.bottom = rect.left + self.size[0], rect.top + self.size[1]
        return True

    def get_image(self, _handle, _flags, buffer, _size):
        buffer.value = "C:\\Program Files\\Tencent\\" + self.exe
        return True

    def detect(self):
        return hotkey.is_wechat_login_active(user32_api=self.u32, kernel32_api=self.k32)

    def test_known_classes_short_circuit_process_lookup(self):
        for self.name, expected in (
            ("WeChatLoginWndForPC", True), ("WeixinLoginWndForPC", True), ("WeChatMainWndForPC", False),
        ):
            self.assertEqual(self.detect(), expected)
        self.k32.OpenProcess.assert_not_called()

    def test_process_fallback_dimensions_and_executable(self):
        for exe, size, expected in (
            ("Weixin.exe", (380, 520), True),
            ("Weixin.exe", (1050, 760), False),
            ("WECHAT.EXE", (180, 720), True),
            ("WeChat.exe", (560, 220), True),
            ("WeChat.exe", (561, 220), False),
            ("WeChat.exe", (180, 219), False),
            ("chrome.exe", (400, 500), False),
        ):
            with self.subTest(exe=exe, size=size):
                self.exe, self.size = exe, size
                self.k32.reset_mock()
                self.assertEqual(self.detect(), expected)
                self.k32.OpenProcess.assert_called_once_with(0x1000, False, 73)
                self.k32.CloseHandle.assert_called_once_with(0x100000456)

    def test_unavailable_or_invalid_foreground_and_failed_process_query(self):
        with mock.patch.object(hotkey, "_load_win32", return_value=None):
            self.assertFalse(hotkey.is_wechat_login_active())
        self.u32.GetForegroundWindow.return_value = 0
        self.assertFalse(self.detect())
        self.u32.GetForegroundWindow.return_value = 1
        self.u32.IsWindowVisible.return_value = False
        self.assertFalse(self.detect())
        self.u32.IsWindowVisible.return_value = self.u32.IsIconic.return_value = True
        self.assertFalse(self.detect())
        self.u32.IsIconic.return_value = False
        self.k32.QueryFullProcessImageNameW.side_effect = OSError("foreground exited")
        self.assertFalse(self.detect())
        self.k32.CloseHandle.assert_called_once_with(0x100000456)


class GeometryTests(unittest.TestCase):
    bounds = (-1920, -200, 3840, 1280)

    def test_negative_virtual_geometry_and_monitor_coordinates(self):
        u32 = mock.Mock()
        metrics = dict(zip((76, 77, 78, 79, 0, 1), (*self.bounds, 1920, 1080)))
        u32.GetSystemMetrics.side_effect = metrics.__getitem__
        self.assertEqual(snip.get_virtual_screen_bounds(u32), self.bounds)
        metrics[78] = 0
        self.assertEqual(snip.get_virtual_screen_bounds(u32), (0, 0, 1920, 1080))
        u32.MonitorFromPoint.return_value = 21

        def monitor_info(hmon, ptr):
            self.assertEqual(hmon, 21)
            ptr._obj.rcMonitor = snip.wt.RECT(-1920, -200, 0, 880)
            return True

        u32.GetMonitorInfoW.side_effect = monitor_info
        self.assertEqual(snip.get_monitor_local_rect(200, 250, self.bounds, u32), (0, 0, 1920, 1080))
        point, flag = u32.MonitorFromPoint.call_args.args
        self.assertEqual((point.x, point.y, flag), (-1720, 50, 2))
        u32.GetMonitorInfoW.side_effect = None
        u32.GetMonitorInfoW.return_value = False
        self.assertEqual(snip.get_monitor_local_rect(200, 250, self.bounds, u32), (0, 0, 3840, 1280))

    def test_snap_windows_clip_and_preserve_z_order(self):
        u32, dwm = mock.Mock(), mock.Mock()
        handles = list(range(1, 13))
        u32.EnumWindows.side_effect = lambda visit, param: all(visit(hwnd, param) for hwnd in handles)
        u32.IsWindowVisible.side_effect = lambda hwnd: hwnd != 3
        u32.IsIconic.side_effect = lambda hwnd: hwnd == 4
        u32.GetWindowLongW.side_effect = lambda hwnd, _: 0x80 if hwnd in (5, 10) else 0
        u32.GetWindowTextLengthW.side_effect = lambda hwnd: 0 if hwnd == 5 else 3

        def get_class(hwnd, buffer, _size):
            buffer.value = {11: "Progman", 12: "WorkerW"}.get(hwnd, "App")
            return len(buffer.value)

        u32.GetClassNameW.side_effect = get_class

        def dwm_attribute(hwnd, prop, ptr, _size):
            if prop == 14:
                ptr._obj.value = 1 if hwnd in (6, 10) else 0
                return -1 if hwnd == 10 else 0
            if hwnd in (7, 10):
                return -1
            rects = {1: (-2000, -230, -1300, 220), 2: (-1500, -100, 200, 200),
                     8: (-5, -5, 5, 5), 9: (3000, 20, 3400, 200)}
            set_rect(ptr, rects[hwnd])
            return 0

        def set_rect(ptr, rect):
            ptr._obj.left, ptr._obj.top, ptr._obj.right, ptr._obj.bottom = rect

        def window_rect(hwnd, ptr):
            self.assertIn(hwnd, (7, 10))
            set_rect(ptr, (1600, 900, 2030, 1300))
            return hwnd == 7

        dwm.DwmGetWindowAttribute.side_effect = dwm_attribute
        u32.GetWindowRect.side_effect = window_rect
        with mock.patch.object(snip, "_load_win32", side_effect={"user32": u32, "dwmapi": dwm}.__getitem__):
            rects = snip.enumerate_snap_windows(self.bounds)
            self.assertEqual(snip.enumerate_snap_windows(self.bounds, exclude_hwnds=[2]), [rects[0], rects[2]])
        self.assertEqual(rects, [(0, 0, 620, 420), (420, 100, 2120, 400), (3520, 1100, 3840, 1280)])
        self.assertEqual(snip.pick_hover_window(500, 200, rects), rects[0])
        self.assertEqual(snip.pick_hover_window(620, 200, rects), rects[1])
        self.assertIsNone(snip.pick_hover_window(3839, 0, rects))

    def test_selection_clipping_and_toolbar_on_offset_monitor(self):
        self.assertEqual(snip.normalize_selection_rect(120, 80, -5, 10, 100, 60), (0, 10, 100, 60))
        monitor = (1920, 200, 3840, 1280)
        self.assertEqual(snip.clamp_toolbar_position((2000, 350, 2440, 560), 200, 30, monitor), (2240, 568))
        self.assertEqual(snip.clamp_toolbar_position((2000, 850, 3840, 1270), 200, 30, monitor), (3634, 812))
        self.assertEqual(snip.clamp_toolbar_position(monitor, 200, 30, monitor), (3634, 1240))
        self.assertEqual(snip.clamp_toolbar_position((0, 0, 1950, 1280), 200, 30, monitor), (1926, 1240))

    def test_scaled_crop_and_each_ink_shape_at_150_and_200_percent(self):
        selection = (200, 100, 260, 150)
        ink = [
            {"kind": "rect", "points": [(203, 103), (218, 117)]},
            {"kind": "arrow", "points": [(224, 110), (254, 110)]},
            {"kind": "pen", "points": [(230, 130), (238, 135), (251, 142)]},
        ]
        for scale in (1.5, 2):
            with self.subTest(scale=scale):
                img = Image.new("RGB", (int(1920 * scale), int(1080 * scale)), (5, 20, 40))
                origin = tuple(round(n * scale) for n in selection[:2])
                img.putpixel(origin, (25, 230, 80))
                cropped = snip.render_annotated_crop(img, selection, (1920, 1080), [])
                self.assertEqual(cropped.size, (round(60 * scale), round(50 * scale)))
                self.assertEqual(cropped.getpixel((0, 0)), (25, 230, 80))
                rendered = snip.render_annotated_crop(img, selection, (1920, 1080), ink)
                for x, y in ((211, 104), (235, 110), (249, 110), (238, 135)):
                    r, g, b = rendered.getpixel((round((x - 200) * scale), round((y - 100) * scale)))
                    self.assertGreater(r, 220)
                    self.assertLess(g, 95)
                    self.assertLess(b, 90)
                self.assertEqual(rendered.getpixel((0, 0)), (25, 230, 80))
                self.assertEqual(img.getpixel((round(211 * scale), round(104 * scale))), (5, 20, 40))
                self.assertEqual(snip.render_annotated_crop(img, (1920, 1080, 1920, 1080),
                                                           (1920, 1080), []).size, (1, 1))


class ClipboardTests(unittest.TestCase):
    def setUp(self):
        self.u32, self.k32 = mock.Mock(), mock.Mock()
        self.buffers = {}
        self.u32.RegisterClipboardFormatW.return_value = 0xC321
        self.k32.GlobalAlloc.side_effect = self.allocate
        self.k32.GlobalLock.side_effect = lambda handle: ctypes.addressof(self.buffers[handle])
        self.u32.SetClipboardData.side_effect = lambda _format, handle: handle
        self.img = Image.new("RGBA", (3, 2), (55, 100, 155, 170))

    def allocate(self, flags, size):
        self.assertEqual(flags, 0x0002)
        handle = 0x100000000 + len(self.buffers)
        self.buffers[handle] = ctypes.create_string_buffer(size)
        return handle

    def copy(self):
        return snip.copy_image_to_clipboard(self.img, user32_api=self.u32, kernel32_api=self.k32)

    def test_dib_and_png_payloads_retry_and_system_ownership(self):
        self.u32.OpenClipboard.side_effect = [False, False, True]
        with mock.patch.object(snip.time, "sleep") as sleep:
            self.assertTrue(self.copy())
        self.assertEqual(sleep.call_args_list, [mock.call(0.015)] * 2)
        self.assertEqual(self.u32.OpenClipboard.call_args_list, [mock.call(None)] * 3)
        self.u32.EmptyClipboard.assert_called_once_with()
        self.u32.RegisterClipboardFormatW.assert_called_once_with("PNG")
        self.u32.CloseClipboard.assert_called_once_with()
        dib_handle, png_handle = self.buffers
        self.assertEqual(self.u32.SetClipboardData.call_args_list, [
            mock.call(8, dib_handle), mock.call(0xC321, png_handle),
        ])
        bmp = io.BytesIO()
        self.img.convert("RGB").save(bmp, format="BMP")
        self.assertEqual(self.buffers[dib_handle].raw, bmp.getvalue()[14:])
        with Image.open(io.BytesIO(self.buffers[png_handle].raw)) as png:
            self.assertEqual(png.getpixel((2, 1)), (55, 100, 155, 170))
        self.assertEqual(self.k32.GlobalUnlock.call_args_list, [mock.call(dib_handle), mock.call(png_handle)])
        self.k32.GlobalFree.assert_not_called()

    def test_native_clipboard_uses_and_destroys_a_message_only_owner(self):
        self.u32.__class__ = ctypes.CDLL
        self.k32.GetModuleHandleW.return_value = 123
        owner = 0x100000023
        self.u32.CreateWindowExW.return_value = owner
        self.assertTrue(self.copy())
        self.assertEqual(self.u32.CreateWindowExW.call_args.args[8], -3)
        self.u32.OpenClipboard.assert_called_once_with(owner)
        self.assertEqual(self.u32.method_calls[-2:], [mock.call.CloseClipboard(), mock.call.DestroyWindow(owner)])

    def test_failed_dib_is_freed_png_remains_owned_by_clipboard(self):
        self.u32.SetClipboardData.side_effect = [0, 0x100000001]
        self.assertFalse(self.copy())
        self.k32.GlobalFree.assert_called_once_with(0x100000000)
        self.u32.CloseClipboard.assert_called_once_with()

    def test_dib_success_with_failed_png_lock(self):
        self.k32.GlobalLock.side_effect = lambda handle: ctypes.addressof(self.buffers[handle]) if handle % 2 == 0 else 0
        self.assertTrue(self.copy())
        self.u32.SetClipboardData.assert_called_once_with(8, 0x100000000)
        self.k32.GlobalFree.assert_called_once_with(0x100000001)
        self.u32.CloseClipboard.assert_called_once_with()

    def test_exhausted_open_and_failed_empty(self):
        self.u32.OpenClipboard.return_value = False
        with mock.patch.object(snip.time, "sleep") as sleep:
            self.assertFalse(self.copy())
        self.assertEqual(self.u32.OpenClipboard.call_count, 5)
        self.assertEqual(sleep.call_count, 4)
        self.u32.CloseClipboard.assert_not_called()
        self.u32.EmptyClipboard.assert_not_called()
        self.u32.OpenClipboard.return_value = True
        self.u32.EmptyClipboard.return_value = False
        self.assertFalse(self.copy())
        self.u32.CloseClipboard.assert_called_once_with()
        self.k32.GlobalAlloc.assert_not_called()


class HeadlessOverlay(snip.SnipOverlay):
    def open(self):
        self.top = mock.Mock()
        self.canvas = mock.Mock()
        self.last_drawn = None
        self.activate = mock.Mock()

    def _draw(self, rect, *, refresh=False):
        self.last_drawn = self._shown_rect = rect

    def _draw_draft(self):
        pass


class HudCaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.attach_dir = Path(tmp) / "attachments"
        self.hud = SimpleNamespace(
            _visible=False, _minimizing=False, _quitting=False,
            _get_hwnd=mock.Mock(return_value=101), _taskbar_hwnd=102,
            _orb_overlay=mock.Mock(_hwnd=103), orb_canvas=mock.Mock(),
            root=mock.Mock(), _prior_window_ctx={"exe": "editor.exe", "title": "Draft"},
            _snap_ctx_map={}, _attachments={}, input_text=mock.Mock(),
            activate_window=mock.Mock(), show_window=mock.Mock(), _clear_placeholder=mock.Mock(),
        )
        self.hud.root.attributes.side_effect = lambda _attr, *values: None if values else 0.87
        self.hud._add_attachment = mock.Mock(side_effect=lambda path: self.hud._attachments.update({path: None}))
        self.controller = snip.SnipController(self.hud, self.attach_dir)
        self.enterContext(mock.patch.object(snip, "SnipOverlay", HeadlessOverlay))
        self.enterContext(mock.patch.object(snip, "_per_monitor_dpi", side_effect=nullcontext))
        self.foreground = self.enterContext(mock.patch.object(snip, "_foreground_hwnd", return_value=104))
        self.restore = self.enterContext(mock.patch.object(snip, "_restore_foreground"))
        self.context = self.enterContext(mock.patch.object(snip, "capture_foreground_context",
                                                           return_value={"exe": "browser.exe", "title": "Page"}))
        self.enterContext(mock.patch.object(snip, "get_virtual_screen_bounds", return_value=(-100, -50, 100, 80)))
        self.windows = self.enterContext(mock.patch.object(snip, "enumerate_snap_windows",
                                                           return_value=[(10, 10, 60, 60)]))
        self.trim = self.enterContext(mock.patch.object(snip, "_trim_working_set"))
        self.enterContext(mock.patch.object(snip.time, "sleep"))
        self.grab = self.enterContext(mock.patch.object(snip.ImageGrab, "grab",
                                                      side_effect=lambda **kwargs: Image.new("RGB", (200, 160), "navy")))
        self.copies = []
        self.enterContext(mock.patch.object(snip, "copy_image_to_clipboard",
                                            side_effect=lambda img: self.copies.append(img.copy()) or True))
        self.addCleanup(self.controller.close)

    @staticmethod
    def point(x, y):
        return SimpleNamespace(x=x, y=y)

    def lock_window(self):
        self.controller.start_snip()
        overlay = self.controller.overlay
        click = self.point(35, 35)
        overlay._on_motion(click)
        self.assertEqual(overlay.last_drawn, (10, 10, 60, 60))
        overlay._on_press(click)
        overlay._on_release(click)
        self.assertEqual(overlay.selection, (10, 10, 60, 60))
        return overlay

    def assert_attachment(self, expected_context):
        (path,) = self.hud._attachments
        self.assertEqual(path.parent, self.attach_dir)
        self.assertRegex(path.name, r"^snip_\d{8}_\d{6}_\d{6}\.png$")
        with Image.open(path) as img:
            self.assertEqual(img.size, (100, 100))
            self.assertEqual(img.getpixel((0, 0)), (0, 0, 128))
        self.assertEqual(self.hud._snap_ctx_map[path], expected_context)
        self.hud._clear_placeholder.assert_called_once_with()
        self.hud.input_text.focus_force.assert_called_once_with()

    def test_hidden_enter_and_double_click_copy_silently(self):
        for action in ("enter", "double_click"):
            with self.subTest(action=action):
                overlay = self.lock_window()
                if action == "enter":
                    overlay._confirm()
                else:
                    self.assertEqual(overlay._on_double_click(self.point(35, 35)), "break")
                self.assertFalse(self.controller.is_active)
                self.assertIsNone(overlay.full_img)
        self.assertEqual([img.size for img in self.copies], [(100, 100)] * 2)
        self.hud.show_window.assert_not_called()
        self.hud.activate_window.assert_not_called()
        self.hud.root.attributes.assert_not_called()
        self.assertEqual(self.restore.call_args_list, [mock.call(104)] * 2)
        self.assertFalse(self.attach_dir.exists())
        self.assertEqual(self.trim.call_count, 2)

    def test_hidden_explicit_send_wakes_and_stages_attachment(self):
        self.lock_window()._send()
        self.assertEqual(self.copies, [])
        self.hud.show_window.assert_called_once_with()
        self.hud.activate_window.assert_not_called()
        self.trim.assert_not_called()
        self.assert_attachment("[截图来源：browser.exe | Page]")

    def test_visible_hud_ducks_before_grab_restores_and_stages(self):
        self.hud._visible = True
        self.foreground.return_value = 101

        def grab(**kwargs):
            self.assertEqual(kwargs, {"all_screens": True})
            self.hud._orb_overlay._top.withdraw.assert_called_once_with()
            self.hud.root.attributes.assert_called_with("-alpha", 0.0)
            self.hud.root.update_idletasks.assert_called_once_with()
            return Image.new("RGB", (200, 160), "navy")

        self.grab.side_effect = grab
        self.lock_window()._confirm()
        self.context.assert_called_once_with(exclude_hwnd=101)
        self.windows.assert_called_once_with((-100, -50, 100, 80), {101, 102, 103})
        self.hud.root.attributes.assert_called_with("-alpha", 0.87)
        self.hud._orb_overlay.show.assert_called_once()
        self.hud.activate_window.assert_called_once_with()
        self.hud.show_window.assert_not_called()
        self.assert_attachment("[截图来源：editor.exe | Draft]")
        self.assertEqual(self.copies, [])

    def test_locked_desktop_and_empty_image_restore_alpha(self):
        self.hud._visible = True
        for failure in (OSError("secure desktop"), Image.new("RGB", (0, 0))):
            with self.subTest(failure=failure):
                self.grab.side_effect = [failure]
                self.controller.start_snip()
                self.assertFalse(self.controller.is_active)
                self.assertIsNone(self.controller.overlay)
                self.hud.root.attributes.assert_called_with("-alpha", 0.87)
        self.assertEqual(self.hud._orb_overlay.show.call_count, 2)
        self.assertEqual(self.copies, [])

    def test_reentry_monitor_fallback_resize_move_annotation_undo_and_two_step_cancel(self):
        self.controller.start_snip()
        overlay = self.controller.overlay
        self.controller.start_snip()
        self.grab.assert_called_once()
        overlay.activate.assert_called_once_with()
        with mock.patch.object(snip, "get_monitor_local_rect", return_value=(60, 0, 100, 80)):
            overlay._on_press(self.point(80, 30))
            overlay._on_release(self.point(80, 30))
        self.assertEqual(overlay.selection, (60, 0, 100, 80))
        overlay._on_press(self.point(60, 40))
        overlay._on_release(self.point(72, 40))
        self.assertEqual(overlay.selection, (72, 0, 100, 80))
        overlay._on_right_click(self.point(30, 30))
        self.assertEqual(overlay.last_drawn, (10, 10, 60, 60))
        overlay._on_press(self.point(15, 15))
        overlay._on_drag(self.point(65, 65))
        overlay._on_release(self.point(65, 65))
        self.assertEqual(overlay.selection, (15, 15, 65, 65))
        overlay._select_tool("pen")
        overlay._on_press(self.point(30, 30))
        overlay._on_drag(self.point(45, 35))
        overlay._on_release(self.point(45, 38))
        self.assertEqual(overlay.annotations[0]["points"], [(30, 30), (45, 35), (45, 38)])
        overlay._select_tool("pen")
        overlay._on_press(self.point(35, 42))
        overlay._on_release(self.point(42, 46))
        self.assertEqual(overlay.selection, (22, 19, 72, 69))
        self.assertEqual(overlay.annotations[0]["points"][0], (37, 34))
        overlay._undo()
        self.assertEqual(overlay.annotations, [])
        overlay._on_right_click(self.point(30, 30))
        self.assertTrue(self.controller.is_active)
        self.assertIsNone(overlay.selection)
        overlay._on_right_click(self.point(30, 30))
        self.assertFalse(self.controller.is_active)
        self.assertEqual(self.copies, [])
        self.trim.assert_called_once_with()

    def test_save_dialog_and_escape_preserve_clipboard_and_cancel_keeps_selection(self):
        self.hud._visible = True
        for choose_path in (True, False):
            overlay = self.lock_window()
            target = self.attach_dir.parent / "saved.png"
            with mock.patch.object(snip.filedialog, "asksaveasfilename",
                                   return_value=str(target) if choose_path else "") as dialog:
                overlay._key(self.controller.save_as)
            self.assertEqual(dialog.call_args.kwargs["defaultextension"], ".png")
            self.assertEqual(dialog.call_args.kwargs["filetypes"], [("PNG", "*.png")])
            self.assertEqual(self.controller.is_active, not choose_path)
            if not choose_path:
                self.assertIsNotNone(overlay.selection)
                overlay._key(self.controller.close)
        with Image.open(target) as img:
            self.assertEqual(img.size, (100, 100))
        self.assertEqual(len(self.copies), 0)
        self.lock_window()._key(self.controller.close)
        self.assertEqual(len(self.copies), 0)
        self.assertFalse(self.attach_dir.exists())
        self.assertEqual(self.hud.activate_window.call_count, 3)

    def test_actual_overlay_registers_toolbar_and_keyboard_routes(self):
        top, canvas, toolbar = mock.Mock(), mock.Mock(), mock.Mock()
        canvas.winfo_pointerx.return_value, canvas.winfo_pointery.return_value = -65, -15
        canvas.bbox.return_value = (20, 15, 40, 25)
        toolbar.layout.return_value = (60, 25)
        with (
            mock.patch.object(snip, "SnipOverlay", HeadlessOverlay.__base__),
            mock.patch.object(snip, "_load_win32", return_value=None),
            mock.patch.object(snip.tk, "Toplevel", return_value=top),
            mock.patch.object(snip.tk, "Canvas", return_value=canvas),
            mock.patch.object(snip, "SnipToolbar", return_value=toolbar) as create_toolbar,
            mock.patch.object(snip, "monitor_dpi", return_value=120) as dpi,
            mock.patch.object(snip.ImageTk, "PhotoImage"),
        ):
            self.controller.start_snip()
            top.geometry.assert_called_once_with("100x80+-100+-50")
            keymap = {call.args[0]: call.args[1] for call in top.bind.call_args_list}
            mouse = {call.args[0]: call.args[1] for call in canvas.bind.call_args_list}
            click = self.point(35, 35)
            mouse["<ButtonPress-1>"](click)
            mouse["<ButtonRelease-1>"](click)
            self.assertEqual(self.controller.overlay.selection, (10, 10, 60, 60))
            self.assertEqual(set(create_toolbar.call_args.args[-1]),
                             {"rect", "arrow", "pen", "undo", "save", "cancel", "attach", "copy"})
            self.assertTrue({"<Escape>", "<Return>", "<Control-Return>", "<Control-s>", "<Control-S>",
                             "<Control-z>", "<Control-c>", "<r>", "<a>", "<p>"} <= set(keymap))
            dpi.assert_called_once_with(-41, 9)
            toolbar.layout.assert_called_once_with((0, 0, 100, 80), 120)
            self.assertEqual(keymap["<r>"](None), "break")
            self.assertEqual(self.controller.overlay.tool, "rect")
            self.assertEqual(keymap["<Control-Return>"](None), "break")
        self.assert_attachment("[截图来源：browser.exe | Page]")

    def test_copy_busy_or_save_error_keep_selection_and_annotations_for_retry(self):
        overlay = self.lock_window()
        overlay.annotations.append({"kind": "pen", "points": [(21, 21), (25, 25)]})
        with mock.patch.object(snip, "copy_image_to_clipboard", return_value=False), mock.patch.object(overlay, "report") as report:
            overlay._confirm()
            report.assert_called_once_with("copy_error")
            self.assertTrue(self.controller.is_active)
            self.assertFalse(self.controller._finishing)
            with mock.patch.object(snip.filedialog, "asksaveasfilename", return_value=str(self.attach_dir.parent)):
                self.controller.save_as()
            report.assert_called_with("save_error")
        self.assertEqual(len(overlay.annotations), 1)
        overlay._confirm()
        self.assertEqual(len(self.copies), 1)
        self.assertFalse(self.controller.is_active)

    def test_tiny_selection_can_still_be_dragged_and_annotated(self):
        overlay = self.lock_window()
        overlay.selection = (11, 12, 17, 19)
        overlay._on_press(self.point(14, 15))
        overlay._on_release(self.point(24, 20))
        self.assertEqual(overlay.selection, (21, 17, 27, 24))
        overlay._select_tool("pen")
        overlay._on_press(self.point(21, 17))
        overlay._on_release(self.point(25, 22))
        self.assertEqual(overlay.annotations[0]["points"], [(21, 17), (25, 22)])

    def test_constructor_error_restores_visible_hud(self):
        self.hud._visible = True
        with mock.patch.object(HeadlessOverlay, "open", side_effect=snip.tk.TclError("window gone")):
            self.controller.start_snip()
        self.assertIsNone(self.controller.overlay)
        self.assertFalse(self.controller.is_active)
        self.hud.root.attributes.assert_called_with("-alpha", 0.87)
        self.hud._orb_overlay.show.assert_called_once()


class HudWiringTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows HUD IPC")
    def test_snip_ipc_routes_through_main_ui_queue(self):
        from app import jarvis_hud

        hud = jarvis_hud.JarvisHUD.__new__(jarvis_hud.JarvisHUD)
        hud._post_ui = mock.Mock()
        hud._snipper = mock.Mock()
        with mock.patch.object(jarvis_hud, "IpcBusServer") as server:
            hud._init_ipc_bus()
            bus = server.return_value
            routes = {call.args[0]: call.args[1] for call in bus.register.call_args_list}
            self.assertEqual(routes["hud.snip"]({}), {"ok": True, "action": "SNIP"})
        hud._post_ui.assert_called_once_with(hud.trigger_snip)
        hud._snipper.start_snip.assert_not_called()
        hud._post_ui.call_args.args[0]()
        hud._snipper.start_snip.assert_called_once_with()

    def test_python_line_budgets(self):
        root = Path(__file__).resolve().parents[1]
        files = list(root.glob("*.py"))
        for directory in ("app", "core", "scripts", "worker"):
            files.extend((root / directory).rglob("*.py"))
        for path in files:
            limit = 1642 if path == root / "app" / "jarvis_hud.py" else 1650
            with path.open(encoding="utf-8") as source:
                count = sum(1 for _ in source)
            self.assertLessEqual(count, limit, str(path.relative_to(root)))


if __name__ == "__main__":
    unittest.main()
