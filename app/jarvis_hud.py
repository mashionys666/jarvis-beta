#!/usr/bin/env python3
"""Jarvis OS 悬浮全息前端，包含粒子星核、聊天、输入舱和桌面托盘。"""

from __future__ import annotations

import argparse
import math
import os
import queue
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.hud_tray_log import ensure_console_streams, tray_logger  # noqa: E402

ensure_console_streams()

from app.backends import IMAGE_EXTS, SessionOrchestrator  # noqa: E402
from app.composer_actions import COMPOSER_ACTIONS  # noqa: E402
from app.config import (  # noqa: E402
    ATTACH_DIR, IPC_HOST as IPC_HOST, IPC_PORT as IPC_PORT, VALID_MODES, HudSettings,
)
from app.context_ledger import _is_test_runtime  # noqa: E402
from app.eq import build_eq_greeting  # noqa: E402
from app.hud_attachments import AUDIO_EXTS, select_files, prune_attachment_cache, stage_directory_drop  # noqa: E402
from app.hud_orb import (  # noqa: E402
    ORB_PAL as ORB_PAL,
    NeuralSphereModel, _ClickGesture, _HudOrbAnimation, _LayeredParticleOrb, _build_orb_glow_photo,
    _lerp_hex as _lerp_hex,
    _make_gaussian_kernel as _make_gaussian_kernel,
    dx_dy_kern as dx_dy_kern,
)
from app.hud_theme import _HudTheme  # noqa: E402
from app.hud_layout import CHROMA_KEY, DOCK_INSET, build_hud_layout  # noqa: E402
from app.hud_motion import HudAnimation  # noqa: E402
from app.hud_orb_mode import FULL_ALPHA, HudOrbMode  # noqa: E402
from app.hud_widgets import (  # noqa: E402
    HUD_TEXTS, ChatBubble, _HudChatWidgets,
    _INLINE_MD_RE as _INLINE_MD_RE,
    _draw_rounded_rect,
    _insert_markdown_text as _insert_markdown_text,
    _make_startup_pill,
    _tray_label as _tray_label,
    hud_text,
)
from app import hud_win32  # noqa: E402
from app.hud_win32 import (  # noqa: E402
    DRAG_PX as DRAG_PX,
    ERROR_ALREADY_EXISTS as ERROR_ALREADY_EXISTS,
    LocalWakeServer, SingleInstanceGuard, SW_SHOWMINNOACTIVE, SW_SHOWNOACTIVATE,
    Win32DropTarget, Win32SysCmdHook, create_taskbar_proxy, set_hud_window_owner,
    build_tray_menu_items as build_tray_menu_items,
    _BITMAPINFO as _BITMAPINFO,
    _BITMAPINFOHEADER as _BITMAPINFOHEADER,
    _BLENDFUNCTION as _BLENDFUNCTION,
    _GDI32 as _GDI32,
    _KERNEL32 as _KERNEL32,
    _NOTIFYICONDATAW as _NOTIFYICONDATAW,
    _POINT as _POINT,
    _SHELL32 as _SHELL32,
    _SIZE as _SIZE,
    _USER32, _Win32TrayIcon, _enable_dpi_awareness, _ensure_win32_sigs,
    _setup_taskbar_window as _setup_taskbar_window,
    _trim_working_set,
)
from app.game_guard import is_fullscreen_or_game_active  # noqa: E402
from app.hotkey import GlobalHotkeyListener, SnipHotkeyManager, force_foreground  # noqa: E402
from app.mobile_gateway import MobileGatewayServer  # noqa: E402
from app.peer_hud import PeerHud  # noqa: E402
from app.screen_context import capture_foreground_context, capture_screen_snapshot  # noqa: E402
from app import hud_composer  # noqa: E402
from app.snip_capture import SnipController  # noqa: E402
from app.style.brain_probe import start_background_probe  # noqa: E402
from app.voice import VoiceController  # noqa: E402
from app.wake_jarvis import try_wake_running  # noqa: E402
from core import proc  # noqa: E402
from core.bootstrap import is_onboarding_needed  # noqa: E402
from core.daemons import should_start_mobile_gateway  # noqa: E402
from core.i18n import (  # noqa: E402
    get_lang, normalize_lang, set_lang,
    t as _i18n_t,  # noqa: F401
)
from core.ipc_bus import IpcBusServer, get_default_pipe_name  # noqa: E402
from core.paths import get_blackbox_dir, get_data_dir  # noqa: E402
from core.theme import resolve_theme  # noqa: E402
from core.upstream_radar import maybe_trigger_background_radar_check  # noqa: E402

# Preserve the legacy patch point for callers that replace the tray API.
_Win32TrayIcon._menu_user32 = staticmethod(lambda: _USER32)


def __getattr__(name: str):
    if name == "_WIN32_READY":
        return hud_win32._WIN32_READY
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _accept_files(hud, paths, *, folders=False):
    """All desktop file inputs share validation and user-visible feedback."""
    ordinary = []
    attached = rejected = False
    for path in paths:
        try:
            if folders and path.is_dir():
                hud._add_attachment(*stage_directory_drop(path, ATTACH_DIR))
                attached = True
            else:
                ordinary.append(path)
        except (OSError, ValueError):
            rejected = True
    selection = select_files(ordinary)
    for path in selection.files:
        hud._add_attachment(path)
    if attached or selection.files:
        hud._clear_placeholder()
        hud.input_text.focus_force()
    if rejected or selection.rejected:
        hud._add_bubble("error", hud_text("drop_unavailable", hud._ui_lang), hud._now_hm())
    if selection.video:
        hud._add_bubble("jarvis", hud_text("drop_video_unavailable", hud._ui_lang), hud._now_hm())


class JarvisHUD(_HudTheme, _HudOrbAnimation, _HudChatWidgets, PeerHud):
    def __init__(self, settings: HudSettings, start_hidden: bool = False) -> None:
        self.settings = settings
        self._select_theme(resolve_theme())
        self._visible = not start_hidden
        self._drag_offset = (0, 0)
        self._drag_origin: tuple[int, int] | None = None
        self._drag_moved = False
        self._surface_click = _ClickGesture()
        self._floating_position: tuple[int, int] | None = None
        self._busy = False
        self._reply_stream = None
        self._pending_streams = []
        self._topic_epoch = 0
        self._reply_flash = 0.0
        self._angle_y = 0.0
        self._angle_x = 0.35
        self._pulse_phase = 0.0
        self._frame_count = 0
        self._anim_job: str | None = None
        self._last_draft = None
        self._placeholder_active = False
        self._entry_focused = False
        self._bubbles: list[ChatBubble] = []
        self._bubble_widgets: list[tk.Widget] = []
        self._rendering_bubbles = False
        self._bubble_relayout_job: str | None = None
        self._last_chat_size: tuple[int, int] = (0, 0)
        self._thinking_widget: tk.Text | None = None
        self._thinking_base_text = ""
        self._chat_overflow = False
        self._attachments: dict[Path, Path | None] = {}
        self._prior_window_ctx: dict = {}
        self._snap_ctx_map: dict[Path, str] = {}
        self._snipper = SnipController(self, ATTACH_DIR)
        self.snip_hotkey: SnipHotkeyManager | None = None
        self._last_route_tag = "AUTO"
        self._ui_lang = get_lang()
        self._lang_poll_mono = 0.0
        self._theme_poll_mono = time.monotonic()
        self._brain_lit = self._is_brain_lit()
        self._orb_dormant = not self._brain_lit
        self._status_text = self._idle_status_text()
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._input_lines = 1
        self._dock_height = 60
        self._quitting = False
        self._quit_requested = False
        self._minimizing = False
        self._pending_taskbar_restore = False
        self._syncing_taskbar = False
        self._last_shown_mono = self._theme_poll_mono if self._visible else float("-inf")
        self._last_hidden_mono = float("-inf")
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._ui_pump_job: str | None = None
        self._taskbar_win: tk.Toplevel | None = None
        self._taskbar_hwnd = 0
        self._owned_hud_hwnd = 0
        self._syscmd_hook: Win32SysCmdHook | None = None
        self._last_interact_mono = time.monotonic()
        self._ctrl_expanded = False
        self._orb_size = 368
        self._dock_width = 680
        self._orb_tightness = 1.0
        self._voice_blend = 0.0
        self._orb_glow_photos: dict[str, object] = {}
        self._orb_overlay: _LayeredParticleOrb | None = None
        self._sphere = NeuralSphereModel(n_nodes=32)
        for particles in (self._sphere.stardust, self._sphere.core_particles, self._sphere.sparks):
            particles[:] = [p for index, p in enumerate(particles) if index % 5 < 2]

        self.voice = VoiceController()

        self.root = tk.Tk()
        # Tk can map the root during a child's update_idletasks (even on --hidden).
        # Don't expose an unfinished panel while the orb and services initialize.
        self.root.withdraw()
        self._load_peer_profile()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", CHROMA_KEY)
        self.root.attributes("-alpha", 0.0)
        self.root.configure(bg=CHROMA_KEY)
        self.root.protocol("WM_DELETE_WINDOW", self.quit_app)

        ico_path = Path(__file__).with_name("jarvis.ico") if self._theme_name == "standard" else None
        icon_image = self._apply_theme_icons()

        self._position_floating()
        self._orb_size = min(418, self._stage_layout.dock, max(192, self._height - 224))

        try:
            self._orb_overlay = _LayeredParticleOrb(
                parent_root=self.root,
                size=self._orb_size,
                on_drag_start=lambda event: self._on_drag_start(event, detect_taps=False),
                on_drag_move=self._on_drag_move,
                on_drag_end=self._on_drag_end,
                on_right_click=self._toggle_ctrl_bar,
                on_escape=self._on_escape,
                on_double_click=self._collapse_on_double_click,
                theme=self.THEME,
            )
        except Exception:
            self._orb_overlay = None
            for _mode in ("idle", "busy", "voice"):
                self._orb_glow_photos[_mode] = _build_orb_glow_photo(self._orb_size, _mode, self.THEME, master=self.root)

        self._pending_full_activation = None
        self._orb_mode = HudOrbMode(self)
        self._toggle_anim = HudAnimation(self.root)
        self._toggle_hover_amount = 0.0
        self._build_ui()
        self.orb_canvas.bind("<Map>", self._on_orb_anchor_mapped, add="+")
        self._apply_theme_widgets()
        self._drop_target = Win32DropTarget(self.root, self._on_file_drop)
        self.root.update_idletasks()
        self._attach_file_drop_targets()
        self._init_taskbar_host(ico_path)
        self.root.bind("<Configure>", lambda e: self._sync_orb_position() if e.widget is self.root else None)
        for event in ("<KeyPress>", "<ButtonPress>", "<MouseWheel>", "<Motion>", "<Enter>"):
            self.root.bind_all(event, lambda _e: self._mark_interact(), add="+")
        self.input_text.bind("<KeyPress>", lambda _e: self._mark_interact(), add="+")

        self.orchestrator = SessionOrchestrator(
            settings=settings,
            on_status=lambda s: self._post_ui(self._set_status, s),
            on_busy_change=lambda busy: self._post_ui(self._set_busy, busy),
            on_progress=lambda hint: self._post_ui(self._on_progress, hint),
        )
        from app.owner_wechat import confirm_on_desktop
        self.orchestrator.approve_native = lambda preview: confirm_on_desktop(
            self, preview, title="Gemini · Allow once" if self._ui_lang == "en" else "Gemini · 单次操作授权")
        self.orchestrator.approve_action = lambda preview: confirm_on_desktop(
            self, preview, title="Allow once" if self._ui_lang == "en" else "单次操作授权")
        self.orchestrator.approve_owner_push = lambda preview: confirm_on_desktop(self, preview)
        self.orchestrator.approve_model_selection = lambda title, preview: confirm_on_desktop(
            self, preview, title=title)
        self._startup_mode = None
        if not self._bubbles and not _is_test_runtime():
            self._startup_mode = "starters" if self._brain_lit else "welcome"
            if os.environ.pop("JARVIS_ONBOARDING_GREETING", "") == "1":
                self._show_onboarding_greeting()
            elif self._startup_mode == "welcome":
                self._add_bubble("jarvis", hud_text("welcome", self._ui_lang), self._now_hm())
            self._render_startup_actions()
        elif not self._bubbles:
            greet_txt, greet_meta = build_eq_greeting()
            self._add_bubble("jarvis", greet_txt, greet_meta)
        self.ipc_bus: IpcBusServer | None = None
        self._init_ipc_bus()

        self.wake_server = LocalWakeServer(on_command=self._handle_ipc_command)
        self.wake_server.start()

        self.mobile_gateway: MobileGatewayServer | None = None
        try:
            if should_start_mobile_gateway():
                self.mobile_gateway = MobileGatewayServer(
                    orchestrator=self.orchestrator,
                    on_mobile_exchange=lambda q, a: self._post_ui(self._mirror_mobile_bubbles, q, a, True),
                )
                self.mobile_gateway.start()
        except Exception:
            self.mobile_gateway = None
        if not _is_test_runtime():
            threading.Thread(target=self._local_reminder_ticker, name="JarvisLocalScheduler", daemon=True).start()

        self.hotkey: GlobalHotkeyListener | None = None
        if settings.hotkey:
            self.hotkey = GlobalHotkeyListener(
                callback=lambda: self._post_ui(self.toggle_visibility), candidates=(settings.hotkey,),
            )
            self.hotkey.start()
        if settings.snip_hotkey and not _is_test_runtime():
            self.snip_hotkey = SnipHotkeyManager(
                callback=lambda: self._post_ui(self.trigger_snip),
                primary=settings.snip_hotkey, fallback=settings.snip_fallback_hotkey or "",
            )
            self.snip_hotkey.start()

        self._tray = _Win32TrayIcon(
            ico_path=ico_path,
            image=icon_image,
            tooltip=self._peer_tooltip(),
            on_toggle=lambda: self._post_ui(self.toggle_visibility),
            on_cockpit=lambda: self._post_ui(self.open_cockpit),
            on_blackbox=lambda: self._post_ui(self.open_blackbox),
            on_reset=lambda: self._post_ui(self.trigger_reset),
            on_quit=lambda: self._post_ui(self.quit_app),
            on_switch_lang=lambda: self._post_ui(self._toggle_language),
            on_recover_orb=lambda: self._post_ui(self._orb_mode.recover),
            on_toggle_orb=lambda: self._post_ui(self._orb_mode.toggle),
            on_dnd=lambda: self._post_ui(self._orb_mode.toggle_dnd),
            on_display_change=lambda: self._post_ui(self._orb_mode.display_changed),
            on_low_power=lambda: self._post_ui(self._orb_mode.toggle_low_power),
            on_suspend=lambda: self._post_ui(self._orb_mode.low_power.suspend),
            on_orb_size=lambda size: self._post_ui(self._orb_mode.set_size, size),
            on_expand_orb=lambda: self._post_ui(self._orb_mode.expand_from_menu),
            on_unpin_orb=lambda: self._post_ui(self._orb_mode.expand_from_menu),
            on_alerts=lambda: self._post_ui(self._orb_mode.toggle_alerts),
            on_idle_collapse=lambda: self._post_ui(self._orb_mode.toggle_idle_collapse),
            on_alert_click=lambda: self._post_ui(self._orb_mode.open_alert),
        )
        self._orb_mode.refresh_controls()
        self._tray.start()
        self._reload_hud_config()
        self._start_peer_bridge()
        self._ui_pump_job = self.root.after(80, self._drain_ui_queue)
        maybe_trigger_background_radar_check()

        if self._orb_mode.pinned:
            self.root.after(0, self._restore_pinned_orb, start_hidden)
            if not start_hidden and self._brain_lit:
                self.orchestrator.prewarm_desktop()
        elif start_hidden:
            self._set_taskbar_minimized(True, hide=True)
            self.root.after(220, _trim_working_set)
        else:
            self.root.after(60, self.show_window)

    def _restore_pinned_orb(self, start_hidden: bool) -> None:
        if not self._orb_mode.start():
            if start_hidden:
                self.hide_window()
                self._set_taskbar_minimized(True, hide=True)
            else:
                self.show_window()

    def _local_reminder_ticker(self) -> None:
        from app.plan_scheduler import run_local_scheduler

        run_local_scheduler(self.orchestrator, lambda: self._quitting)

    @staticmethod
    def _now_hm() -> str:
        return datetime.now().strftime("%H:%M")

    def _get_hwnd(self) -> int:
        wid = self.root.winfo_id()
        try:
            _ensure_win32_sigs()
            anc = _USER32.GetAncestor(wid, 2)  # GA_ROOT
            if anc:
                return int(anc)
        except Exception:
            pass
        return _USER32.GetParent(wid) or wid

    def _post_ui(self, fn, *args) -> None:
        if self._quitting:
            return
        self._ui_queue.put((fn, args))

    def _drain_ui_queue(self) -> None:
        if self._quitting:
            return
        # Give input and painting a turn between bursts of background callbacks.
        until = time.monotonic() + 0.008
        while True:
            try:
                fn, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except Exception:
                tray_logger().exception("HUD callback failed: %s", fn)
            if self._quitting:
                return
            if time.monotonic() >= until:
                break
        if not self._orb_mode.suspended:
            self._poll_language_change()
            if self._reply_stream:
                try:
                    self._reply_stream.flush(self)
                except tk.TclError:
                    tray_logger().exception("HUD preview failed")
        try:
            self._orb_mode.tick()
            self._orb_poll_failed = False
        except Exception:
            # Never let a failed desktop poll strand all future replies in the queue.
            if not getattr(self, "_orb_poll_failed", False):
                tray_logger().exception("HUD desktop poll failed")
            self._orb_poll_failed = True
        if not self._quitting:
            final_pending = getattr(self, "_voice_ui", None) and self._voice_ui.pending
            if self._orb_mode.suspended:
                delay = 250
            elif final_pending or not self._ui_queue.empty():
                delay = 12
            else:
                delay = 32 if self._busy and self._visible and not self._orb_mode.compact else 80
            self._ui_pump_job = self.root.after(delay, self._drain_ui_queue)

    def _poll_language_change(self) -> None:
        """轻量检测语言和实例配置变化。"""
        now = time.monotonic()
        self._poll_theme(now)
        if now - self._lang_poll_mono < 0.5:
            return
        self._lang_poll_mono = now
        try:
            cur = get_lang()
            if cur != self._ui_lang:
                self.apply_language(cur)
            self._reload_hud_config()
        except Exception:
            pass

    def _toggle_language(self) -> None:
        """托盘菜单：中英一键互切并立即应用。"""
        new_lang = "en" if get_lang() != "en" else "zh-CN"
        try:
            set_lang(new_lang)
        except Exception:
            pass
        if os.environ.get("JARVIS_LANG", "").strip():
            os.environ["JARVIS_LANG"] = new_lang
        self.apply_language(new_lang)

    def apply_language(self, lang: str | None = None) -> None:
        """热切换界面语言：占位符 / 发送钮 / 控制条 / 状态徽标 / 慢响应提示 / 托盘提示全部即时刷新。"""
        eff = normalize_lang(lang) if lang else get_lang()
        old = getattr(self, "_ui_lang", eff)
        self._ui_lang = eff
        if panel := getattr(self, "_conversation", None):
            panel.labels()
        if getattr(self, "_startup_mode", None):
            if self._startup_mode == "welcome" and self._bubbles and self._bubbles[0].text == hud_text("welcome", old):
                self._bubbles[0].text = hud_text("welcome", eff)
                self._render_bubbles()
            self._render_startup_actions()
        if getattr(self, "_attachments", None):
            self._render_attachments()
        if hasattr(self, "_orb_mode"):
            self._orb_mode.refresh_controls()
        for attr, key in (
            ("btn_send", "send"),
            *((f"btn_{action.control}", action.label) for action in COMPOSER_ACTIONS),
            ("btn_new", "act_new"),
            ("btn_deck", "act_deck"),
            ("btn_bb", "act_bb"),
            ("btn_hide", "act_hide"),
            ("btn_quit", "act_quit"),
        ):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.configure(text=hud_text(key, eff))
                except Exception:
                    pass
        for attr, key in (
            ("_tip_new", "tip_new"),
            ("_tip_deck", "tip_deck"),
            ("_tip_bb", "tip_bb"),
            ("_tip_hide", "tip_hide"),
            ("_tip_quit", "tip_quit"),
            ("_tip_send", "tip_send"),
            ("_tip_toggle", "tip_toggle"),
            *((f"_tip_{action.control}", action.tooltip) for action in COMPOSER_ACTIONS),
        ):
            tip = getattr(self, attr, None)
            if tip is not None:
                tip._text = hud_text(key, eff)
        if hasattr(self, "_voice_ui"):
            self._voice_ui.refresh()
        if hasattr(self, "_send_cap"):
            from app.hud_controls import draw_send_cap

            draw_send_cap(self)
            self._schedule_input_height()
        known_status = {hud_text(k, lg) for lg in HUD_TEXTS for k in ("status_default", "status_unconfigured", "busy_hint")}
        if self._status_text in known_status:
            self._status_text = hud_text("busy_hint", eff) if self._slow_hint_shown and self._busy else self._idle_status_text()
        if self._placeholder_active:
            try:
                self._set_placeholder()
            except tk.TclError:
                pass
        tray = getattr(self, "_tray", None)
        if tray is not None:
            try:
                tray.set_tooltip(self._peer_tooltip())
            except Exception:
                pass
        try:
            self._draw_status_badge()
        except Exception:
            pass

    def _create_tray_image(self):
        from PIL import Image, ImageDraw
        if self._theme_name == "standard":
            try:
                with Image.open(Path(__file__).with_name("jarvis.ico")) as image:
                    return image.convert("RGBA")
            except OSError:
                pass
        t = self.THEME
        image = Image.new("RGBA", (64, 64))
        draw = ImageDraw.Draw(image)
        draw.ellipse((3, 3, 60, 60), fill=t["orb_bg"], outline=t["accent"], width=4)
        draw.ellipse((12, 12, 51, 51), outline=t["mid"], width=2)
        draw.ellipse((20, 20, 43, 43), fill=t["primary"])
        return image

    def _apply_theme_icons(self):
        from PIL import ImageTk
        image = self._create_tray_image()
        try:
            photo = ImageTk.PhotoImage(image, master=self.root)
            self.root.iconphoto(True, photo)
            if self._taskbar_win is not None:
                self._taskbar_win.iconphoto(False, photo)
        except tk.TclError:
            pass
        if getattr(self, "_tray", None) is not None:
            self._tray.set_image(image)
        return image

    def _on_tray_toggle(self, _icon=None, _item=None) -> None:
        if self._quitting:
            return
        try:
            self.root.after(0, self.toggle_visibility)
        except (RuntimeError, tk.TclError):
            self._post_ui(self.toggle_visibility)

    def _init_taskbar_host(self, ico_path: Path | None) -> None:
        self._syncing_taskbar = True
        try:
            self._taskbar_win, self._taskbar_hwnd = create_taskbar_proxy(self.root, ico_path, self.quit_app)
            self._taskbar_win.title(self.agent_name)
            self._syscmd_hook = Win32SysCmdHook(
                lambda: self._post_ui(lambda: self.withdraw_hud(to_tray=False)),
                self._queue_taskbar_restore,
                lambda: self._syncing_taskbar or self._minimizing,
                is_visible=lambda: self._visible,
                last_shown_mono=lambda: self._last_shown_mono,
                last_hidden_mono=lambda: self._last_hidden_mono,
            )
            if not self._syscmd_hook.attach(self._taskbar_hwnd, owner=True):
                raise RuntimeError("Cannot attach taskbar window procedure")
            self._attach_hud_syscmd(self._get_hwnd())
            _USER32.ShowWindow(self._taskbar_hwnd, 0)
            if self._visible and not self._orb_mode.pinned:
                _USER32.ShowWindow(self._taskbar_hwnd, SW_SHOWNOACTIVATE)
        except Exception:
            if self._syscmd_hook is not None:
                self._syscmd_hook.detach()
                self._syscmd_hook = None
            if self._taskbar_win is not None:
                self._taskbar_win.destroy()
            self._taskbar_win = None
            self._taskbar_hwnd = 0
        finally:
            self._syncing_taskbar = False

    def _set_taskbar_minimized(self, minimized: bool, *, hide: bool = False) -> None:
        if not self._taskbar_hwnd:
            return
        self._syncing_taskbar = True
        try:
            _USER32.ShowWindow(self._taskbar_hwnd, 0 if hide else (SW_SHOWMINNOACTIVE if minimized else SW_SHOWNOACTIVATE))
        finally:
            self._syncing_taskbar = False

    def _queue_taskbar_restore(self) -> None:
        self._pending_taskbar_restore = True
        self._post_ui(self.activate_window)

    def _mark_interact(self) -> None:
        self._last_interact_mono = time.monotonic()

    def _position_floating(self) -> None:
        from app.hud_stage import initial_stage

        frame = self._stage_layout = initial_stage(self.root)
        self._width, self._height = frame.width, frame.height
        self.root.geometry(f"{frame.width}x{frame.height}+{frame.x}+{frame.y}")

    def _build_ui(self) -> None:
        build_hud_layout(self)

    # === 3D 神经网络大脑与全息组件渲染 ===

    def _draw_input_dock(self) -> None:
        c = self.dock_canvas
        c.delete("dock_bg")
        w = c.winfo_width() if c.winfo_ismapped() else int(c.cget("width"))
        h = max(56, self._dock_height, int(c.cget("height")))
        t = self.THEME
        border = t["mid"] if self._entry_focused else t["bubble_bd"]
        self.prompt_glyph.configure(fg=t["bright"] if self._entry_focused else t["primary"])
        _draw_rounded_rect(c, 1, 1, w - 2, h - 2, r=34, fill=self.INPUT_BG, outline=border,
                           width=1, tags="dock_bg")
        from app.hud_controls import light_rail

        light_rail(c, t, w-44, 22, 1, "dock_bg", active=self._entry_focused)
        c.tag_lower("dock_bg")
        c.coords(self.dock_win_id, DOCK_INSET, h // 2)
        c.itemconfigure(self.dock_win_id, width=max(1, w - 2 * DOCK_INSET))

    # === 粘贴截图/文件 & 文件选择器 ===

    def _attach_file_drop_targets(self) -> None:
        hwnd = self._get_hwnd()
        self._drop_target.attach(hwnd)
        self._attach_hud_syscmd(hwnd)
        if self._orb_overlay is not None:
            self._drop_target.attach(self._orb_overlay._hwnd)

    def _attach_hud_syscmd(self, hwnd: int) -> None:
        if self._syscmd_hook is not None and hwnd != self._owned_hud_hwnd:
            set_hud_window_owner(hwnd, self._taskbar_hwnd)
            if self._syscmd_hook.attach(hwnd):
                self._owned_hud_hwnd = hwnd

    def _on_file_drop(self, paths: list[Path]) -> None:
        if self._quitting:
            return
        if not self._visible:
            self.show_window()
        self._mark_interact()
        _accept_files(self, paths, folders=True)

    def _add_attachment(self, path: Path, project_dir: Path | None = None) -> None:
        if path.exists() and path not in self._attachments:
            if self._startup_mode in {"starters", "recover"}:
                self._dismiss_startup_actions()
            self._attachments[path] = project_dir
            self._render_attachments()
            self._prepare_draft()

    def _remove_attachment(self, path: Path) -> None:
        if path in self._attachments:
            del self._attachments[path]
            self._snap_ctx_map.pop(path, None)
            self._render_attachments()

    def _render_attachments(self) -> None:
        hud_composer.render_attachments(self)

    def _on_paste(self, _event: tk.Event):
        """智能粘贴：支持直接粘贴系统截图（Win+Shift+S / 微信截图）与资源管理器复制的文件；否则正常粘文字。"""
        self._mark_interact()
        try:
            from PIL import Image, ImageGrab

            clip = ImageGrab.grabclipboard()
            if isinstance(clip, Image.Image):
                ATTACH_DIR.mkdir(parents=True, exist_ok=True)
                fname = f"clip_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.png"
                save_path = ATTACH_DIR / fname
                clip.save(save_path, format="PNG")
                prune_attachment_cache(ATTACH_DIR, protected_paths=(*self._attachments, save_path))
                self._clear_placeholder()
                self._add_attachment(save_path)
                return "break"
            if isinstance(clip, list) and clip:
                _accept_files(self, [Path(item) for item in clip])
                return "break"
        except Exception:
            pass
        # 文本由 Tk 的默认粘贴处理插入，<<Modified>> 随后同步高度。
        self._clear_placeholder()
        return None

    def pick_files(self) -> None:
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title=f"选择图片或文件发送给 {self.agent_name}",
            filetypes=[
                ("所有文件", "*.*"),
                ("图片", "*.png *.jpg *.jpeg *.webp *.gif *.bmp"),
                ("Audio" if getattr(self, "_ui_lang", "") == "en" else "录音与音频", " ".join("*" + ext for ext in sorted(AUDIO_EXTS))),
                ("文档/报告", "*.pdf *.docx *.doc *.md *.txt *.tex *.bib *.csv *.xlsx *.pptx"),
                ("压缩包", "*.zip"),
                ("代码", "*.py *.kt *.java *.json *.xml *.yaml *.log"),
            ],
        )
        _accept_files(self, [Path(p) for p in paths])

    def capture_active_screen(self) -> str | None:
        """Capture only the previously focused window, never the desktop."""
        try:
            snap_path = capture_screen_snapshot(ATTACH_DIR, window=self._prior_window_ctx)
            prune_attachment_cache(ATTACH_DIR, protected_paths=(*self._attachments, snap_path))
            exe = str(self._prior_window_ctx.get("exe") or "").strip() if isinstance(self._prior_window_ctx, dict) else ""
            title = str(self._prior_window_ctx.get("title") or "").strip() if isinstance(self._prior_window_ctx, dict) else ""
            if exe or title:
                self._snap_ctx_map[snap_path] = f"[唤醒前焦点窗口：{exe or 'unknown'} | {title or 'untitled'}]"
            self._clear_placeholder()
            self._add_attachment(snap_path)
            self.input_text.focus_force()
            return "break"
        except Exception:
            self._add_bubble("error", hud_text("snapshot_unavailable", self._ui_lang), self._now_hm())
            return "break"

    # === 可选中 & 可一键复制的悬浮圆角气泡流（精准像素测高 + 轻 Markdown）===

    def _render_startup_actions(self) -> None:
        bar = self._startup_bar
        for child in bar.winfo_children():
            child.destroy()
        if self._startup_mode is None:
            bar.pack_forget()
            return
        if self._startup_mode == "recover":
            bar.pack(fill="x", before=self.dock_canvas, padx=DOCK_INSET, pady=(0, 6))
            pill = _make_startup_pill(bar, hud_text("restore_draft", self._ui_lang),
                                      lambda: hud_composer.restore(self), self.THEME, stretch=False)
            pill.grid(row=0, column=0, sticky="w")
            if not self._brain_lit:
                connect = _make_startup_pill(bar, hud_text("connect_brain", self._ui_lang),
                                             lambda: self.open_cockpit(connect=True), self.THEME, stretch=False)
                if pill.winfo_reqwidth() + connect.winfo_reqwidth() + 48 <= self._dock_width:
                    connect.grid(row=0, column=1, sticky="w", padx=6)
                else:
                    connect.grid(row=1, column=0, sticky="w", pady=(4, 0))
            return
        starters = self._startup_mode == "starters"
        gap = 3 if starters else 0
        bar.pack(fill="x", before=self.dock_canvas, padx=DOCK_INSET - gap, pady=(0, 6))
        if not starters:
            pill = _make_startup_pill(bar, hud_text("connect_brain", self._ui_lang),
                                      lambda: self.open_cockpit(connect=True), self.THEME, stretch=False)
            pill.grid(row=0, column=0, sticky="w")
            return
        veteran = self._theme_name == "sovereign" or not is_onboarding_needed()
        third = ("📅", "starter_deadlines") if veteran else ("👋", "starter_habits")
        for column, (icon, key) in enumerate((("📋", "starter_priorities"), ("💰", "starter_expense"), third)):
            text = hud_text(key, self._ui_lang)
            pill = _make_startup_pill(
                bar, f"{icon} {text}", lambda prompt=text: self._submit_text(prompt, []), self.THEME, stretch=True,
            )
            bar.grid_columnconfigure(column, weight=1, uniform="starter")
            pill.grid(row=0, column=column, sticky="nsew", padx=gap)

    def _dismiss_startup_actions(self) -> None:
        if self._startup_mode:
            self._startup_mode = None if self._brain_lit else "welcome"
            self._render_startup_actions()

    def _add_bubble(
        self, role: str, text: str, meta: str, *, raw_markdown: str | None = None,
        images: list[Path | str] | tuple[Path | str, ...] | None = None,
        before: ChatBubble | None = None,
    ) -> None:
        if role == "user":
            self._dismiss_startup_actions()
        self._bubbles = [b for b in self._bubbles if b.role != "thinking"]
        image_paths = tuple(
            Path(path) for path in (images or ()) if isinstance(path, (Path, str)) and path
        ) if isinstance(images, (list, tuple)) else ()
        raw = raw_markdown if isinstance(raw_markdown, str) else None
        index = next((i for i, b in enumerate(self._bubbles) if b is before), len(self._bubbles))
        self._bubbles.insert(index, ChatBubble(role=role, text=text, meta=meta, raw_markdown=raw, images=image_paths,
                                               appeared_at=time.monotonic()))
        if len(self._bubbles) > 12:
            self._bubbles = self._bubbles[-12:]
        if self._visible and not self._orb_mode.compact:
            self._render_bubbles(scroll_to_bottom=role == "user" or self._chat_following())
            if panel := getattr(self, "_conversation", None):
                panel.incoming(role)
        elif role in ("jarvis", "error") and (panel := getattr(self, "_conversation", None)) and panel.dismissed:
            panel.incoming(role, animate=False)

    def _init_ipc_bus(self) -> None:
        """启动 Win32 命名管道 + DPAPI 令牌鉴权本地控制总线（兼容测试态沙箱隔离）。"""
        try:
            if _is_test_runtime():
                import tempfile

                tmp_tok = Path(tempfile.gettempdir()) / f".jarvis_hud_test_ipc_{os.getpid()}.bin"
                bus = IpcBusServer(
                    pipe_name=get_default_pipe_name(f"hud-test-{os.getpid()}"), token_path=tmp_tok,
                )
            else:
                bus = IpcBusServer()

            def _on_bus_control(params: dict) -> dict:
                act = str((params or {}).get("action") or "WAKE").strip().upper()
                if act == "PREPARE_UPDATE":
                    if self._busy or self.orchestrator._any_busy():
                        return {"ok": False, "action": act}
                    self._handle_ipc_command("QUIT")
                    return {"ok": True, "action": act}
                self._handle_ipc_command(act, reload_theme=act == "RELOAD_CONFIG" and (params or {}).get("reload_theme") is True)
                return {"ok": True, "action": act}

            def _open_blackbox(params: dict) -> dict:
                # Authenticated IPC may show the local viewer, never select a path or read logs.
                if params or getattr(self, "_quitting", False):
                    return {"ok": False}
                self._post_ui(self.open_blackbox)
                return {"ok": True}

            bus.register("hud.blackbox", _open_blackbox)
            from app.task_path import bind_hud
            bind_hud(self, bus)
            bus.register("hud.wake", lambda _p: _on_bus_control({"action": "WAKE"}))
            bus.register("hud.snip", lambda _p: _on_bus_control({"action": "SNIP"}))
            bus.register("hud.control", _on_bus_control)
            bus.register(
                "hud.set_lang",
                lambda p: _on_bus_control({"action": f"LANG:{str((p or {}).get('lang') or '').strip()}".rstrip(":")}),
            )
            bus.register(
                "hud.status",
                lambda _p: {
                    "ok": True,
                    "visible": self._visible,
                    "busy": self._busy,
                    "status": self._status_text,
                },
            )
            bus.start()
            self.ipc_bus = bus
        except Exception:
            self.ipc_bus = None

    def _refresh_busy_hint(self, now_mono: float | None = None) -> bool:
        """无字管家节奏：0~8s 仅星核呼吸不弹废话；超过 8s 仍在运行时底栏温和提示。"""
        if not self._busy or self._busy_since_mono <= 0.0:
            return False
        cur = time.monotonic() if now_mono is None else float(now_mono)
        stream = getattr(self, "_reply_stream", None)
        if stream is not None and hasattr(stream, "feedback"):
            if stream.preview is not None:
                return False
            message = stream.feedback.desktop(english=getattr(self, "_ui_lang", "") == "en")
            if message:
                self._on_progress(message)
            return bool(message)
        if (cur - self._busy_since_mono) >= 8.0 and not self._slow_hint_shown:
            self._slow_hint_shown = True
            self._status_text = hud_text("busy_hint")
            self._draw_status_badge()
            return True
        return False

    # === 输入交互 ===

    def _set_busy(self, busy: bool) -> None:
        if busy and not self._busy:
            if self._busy_since_mono <= 0.0:
                self._busy_since_mono = time.monotonic()
            self._slow_hint_shown = False
        elif not busy:
            self._busy_since_mono = 0.0
            self._slow_hint_shown = False
        self._busy = busy
        if not busy and (panel := getattr(self, "_conversation", None)):
            panel.activity()
        self._sync_orb_activity()
        self._draw_status_badge()

    def _set_placeholder(self) -> None:
        if hasattr(self, "_voice_ui") and self._voice_ui.preview.active:
            return
        if self._placeholder_active or not self.input_text.get("1.0", "end-1c").strip():
            self._placeholder_active = True
            self.input_text.delete("1.0", "end")
            self.input_text.configure(fg=self.MUTED, wrap="none", height=1)
            self.input_text.insert("1.0", hud_text("placeholder", self._ui_lang, owner_title=self.owner_title))
            self._sync_input_height()

    def _clear_placeholder(self) -> None:
        if self._placeholder_active:
            self._placeholder_active = False
            self.input_text.delete("1.0", "end")
            self.input_text.edit_reset()
            self.input_text.configure(fg=self.FG, wrap="word")

    def _on_entry_focus_in(self, _e: tk.Event) -> None:
        self._entry_focused = True
        self._clear_placeholder()
        self._draw_input_dock()

    def _on_entry_focus_out(self, _e: tk.Event) -> None:
        self._entry_focused = False
        self._set_placeholder()
        self._draw_input_dock()

    def _on_return_key(self, _e: tk.Event) -> str:
        self._submit_from_input()
        return "break"

    def _on_shift_return(self, _e: tk.Event) -> None:
        self._mark_interact()
        self._clear_placeholder()

    def trigger_voice(self) -> None:
        self._mark_interact()
        self._voice_ui.toggle()

    def trigger_snip(self) -> None:
        self._snipper.start_snip()

    def _handle_ipc_command(self, cmd: str, *, reload_theme: bool = False) -> None:
        if cmd in ("WAKE", "WAKE_ONBOARDING"):
            wake = self._wake_with_onboarding_greeting if cmd == "WAKE_ONBOARDING" else self.activate_window
            self._post_ui(self._orb_mode.wake_or, wake)
        elif cmd == "SNIP":
            self._post_ui(self.trigger_snip)
        elif cmd == "DECK":
            self._post_ui(self.open_cockpit)
        elif cmd == "RESET":
            self._post_ui(self.trigger_reset)
        elif cmd == "QUIT":
            self._post_ui(self.quit_app)
        elif cmd in ("RELOAD_IDENTITY", "RELOAD_CONFIG"):
            self._post_ui(self._reload_theme_sources if reload_theme else self._reload_hud_config, True)
        elif cmd == "LANG" or cmd.startswith("LANG:"):
            # LANG（重读 .jarvis_lang）/ LANG:EN / LANG:ZH-CN（唤醒套接字已大写化）
            arg = cmd.split(":", 1)[1].strip() if ":" in cmd else ""
            self._post_ui(self.apply_language, arg or None)

    def _bind_drag_surface(self, widget: tk.Widget, *, double_click: bool = False) -> None:
        press = self._on_drag_start if double_click else lambda event: self._on_drag_start(event, detect_taps=False)
        release = self._on_drag_end if double_click else lambda event: self._on_drag_end(event, focus_on_tap=True)
        widget.bind("<ButtonPress-1>", press, add="+")
        widget.bind("<B1-Motion>", self._on_drag_move, add="+")
        widget.bind("<ButtonRelease-1>", release, add="+")
        if double_click:
            widget.bind("<Double-Button-1>", self._on_double_click, add="+")

    def _on_drag_start(self, event: tk.Event, *, detect_taps: bool = True) -> None:
        if not self._visible or self._minimizing or self._quitting:
            return
        self._drag_origin = (event.x_root, event.y_root)
        self._drag_moved = False
        self._drag_offset = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())
        if detect_taps:
            self._surface_click.press(event.x_root, event.y_root)
        else:
            self._surface_click.reset()

    def _on_drag_move(self, event: tk.Event) -> None:
        if self._drag_origin is None:
            return
        if not self._drag_moved:
            dx, dy = event.x_root - self._drag_origin[0], event.y_root - self._drag_origin[1]
            if math.hypot(dx, dy) <= DRAG_PX:
                return
            self._drag_moved = True
            self._surface_click.reset()
        x = event.x_root - self._drag_offset[0]
        y = event.y_root - self._drag_offset[1]
        self._floating_position = x, y
        self.root.geometry(f"+{x}+{y}")
        self._sync_orb_position()

    def _on_drag_end(self, event: tk.Event | None = None, *, focus_on_tap: bool = False) -> None:
        if self._drag_origin is None:
            return
        self._drag_origin = None
        if not self._drag_moved and event is not None and self._surface_click.release(event.x_root, event.y_root):
            self._collapse_on_double_click()
        elif not self._drag_moved and focus_on_tap and self._visible and not self._minimizing:
            self.activate_window()
        if self._drag_moved:
            self._conversation.reflow()
            self._orb_mode.position = None
        self._drag_moved = False

    def _on_double_click(self, event: tk.Event) -> None:
        # Tk can dispatch this in place of the normal second ButtonPress.
        self._on_drag_start(event)

    def _collapse_on_double_click(self) -> None:
        if self._visible and not self._minimizing and not self._quitting:
            self.withdraw_hud()

    def _on_escape(self, _event: tk.Event | None = None) -> str:
        if not self._voice_ui.cancel():
            self.withdraw_hud()
        return "break"

    def _set_status(self, text: str) -> None:
        clean = (text or "").strip()
        if " · " in clean:
            self._last_route_tag = clean.split(" · ", 1)[1].strip()
        elif clean and clean not in (
            hud_text("busy_hint", "zh-CN"),
            hud_text("busy_hint", "en"),
            "执行异常",
            "Execution error",
        ):
            self._last_route_tag = clean
        if (
            self._busy
            and self._slow_hint_shown
            and not any(k in clean for k in ("在线", "异常", "Online", "error", "Error"))
        ):
            self._status_text = hud_text("busy_hint")
        else:
            self._status_text = clean
        self._draw_status_badge()

    def activate_window(self) -> None:
        if self._orb_mode.suspended is True:
            return
        self._pending_taskbar_restore = False
        if self._orb_mode.expand(activate=True):
            return
        if not self._visible or self._minimizing:
            self.show_window()
            return
        self._mark_interact()
        self.root.attributes("-topmost", False)
        self.root.lift()
        self.root.attributes("-topmost", True)
        self._sync_orb_position()
        if self._orb_overlay is not None:
            self._orb_overlay.lift()
        force_foreground(self._get_hwnd())
        self.input_text.focus_force()

    def show_window(self) -> None:
        if self._orb_mode.suspended is True:
            return
        if self._orb_mode.expand(activate=True):
            return
        self._prepare_full_window(activate=True, alpha=FULL_ALPHA)
        self._finish_full_window(activate=True)

    def _prepare_full_window(self, *, activate: bool, alpha: float) -> None:
        if self._brain_lit:
            self.orchestrator.prewarm_desktop()
        self._last_shown_mono = time.monotonic()
        self._mark_interact()
        self._cancel_withdraw()
        # Map a withdrawn panel transparently and reveal only after layout.
        first_frame = self.root.state() == "withdrawn"
        self.root.attributes("-alpha", 0.0 if first_frame else alpha)
        try:
            if _USER32.GetForegroundWindow() != self._taskbar_hwnd:
                self._prior_window_ctx = capture_foreground_context(exclude_hwnd=self._get_hwnd())
            else:
                self._prior_window_ctx = {}
        except Exception:
            self._prior_window_ctx = {}
        self._visible = True
        self._set_taskbar_minimized(False)
        if self._floating_position is not None:
            x, y = self._floating_position
            self.root.geometry(f"+{x}+{y}")
        if activate or first_frame:
            self.root.deiconify()
        else:
            _USER32.ShowWindow(self._get_hwnd(), SW_SHOWNOACTIVATE)
        self.root.update_idletasks()
        self._attach_file_drop_targets()
        if self._ctrl_expanded:
            self._draw_ctrl_pill()
        self._draw_ctrl_toggle()
        self._sync_input_height(force=True)
        self._render_bubbles(scroll_to_bottom=self._chat_following())
        if self._bubbles and not self._conversation.dismissed:
            self._conversation.incoming("restore", animate=activate)

    def _on_orb_anchor_mapped(self, _event) -> None:
        if self._pending_full_activation is not None:
            self.root.after_idle(self._reveal_mapped_window)

    def _reveal_mapped_window(self) -> None:
        activate, self._pending_full_activation = self._pending_full_activation, None
        if activate is not None and self._visible and not (
            self._quitting or self._minimizing or self._orb_mode.compact or self._orb_mode.suspended
        ):
            self._finish_full_window(activate=activate)

    def _finish_full_window(self, *, activate: bool) -> None:
        # A withdrawn Tk child reports screen origin (0, 0) before its first Map.
        # Wait for the real anchor instead of guessing a delay or pumping Tk recursively.
        if self._orb_overlay is not None and not self.orb_canvas.winfo_ismapped():
            self._orb_overlay.prepare_buffers()
            self._pending_full_activation = activate
            return
        self._pending_full_activation = None
        self.root.attributes("-alpha", FULL_ALPHA)
        if self._orb_overlay is not None:
            ox = self.orb_canvas.winfo_rootx()
            oy = self.orb_canvas.winfo_rooty()
            self._orb_overlay.show(ox, oy, activate=activate)
        if activate:
            self.activate_window()
        self._draw_dormant_orb()
        self._start_anim()

    def hide_window(self) -> None:
        self._pending_full_activation = None
        self._last_hidden_mono = time.monotonic()
        self._visible = False
        self._drag_origin = None
        self._surface_click.reset()
        self._stop_anim()
        self._conversation.settle()
        self._cancel_bubble_relayout()
        self._set_ctrl_expanded(False)
        self._syncing_taskbar = True
        try:
            if self._orb_overlay is not None:
                self._orb_overlay.hide_and_release()
            self.root.withdraw()
        finally:
            self._syncing_taskbar = False
        _trim_working_set()

    def withdraw_hud(self, *, to_tray: bool = True) -> None:
        if self._orb_mode.compact or not self._visible or self._minimizing or self._quitting:
            return
        self._withdraw_to_tray, self._minimizing = to_tray, True
        self._voice_ui.finish_on_hide()
        self._drag_origin = None
        self._surface_click.reset()
        self._stop_anim()
        if self._orb_overlay is not None:
            self._orb_overlay.hide_and_release()
        if self._pending_full_activation is not None:
            self._pending_full_activation = None
            self._finish_withdraw()
        else:
            self._orb_mode.fade_out(self._finish_withdraw)

    def _finish_withdraw(self) -> None:
        if not self._minimizing:
            return
        if self._pending_taskbar_restore:
            self.show_window()
            return
        try:
            self._set_taskbar_minimized(True, hide=getattr(self, "_withdraw_to_tray", True))
            self.hide_window()
            self.root.attributes("-alpha", 0.96)
        finally:
            self._minimizing = False

    def _cancel_withdraw(self) -> None:
        self._minimizing = False
        self._orb_mode.cancel_fade()

    def toggle_visibility(self) -> None:
        if self._orb_mode.low_power.wake():
            return
        if self._orb_mode.expand(activate=True):
            return
        if self._visible and not self._minimizing:
            self.withdraw_hud()
        else:
            self.show_window()

    def _submit_from_input(self, *, supplement=None) -> None:
        self._mark_interact()
        if self._voice_ui.preview.active:
            return
        prompt = "" if self._placeholder_active else self.input_text.get("1.0", "end-1c").strip()
        attachments = list(self._attachments)
        if not prompt and not attachments:
            if supplement is not None:
                self.input_text.focus_set()
            return
        draft = hud_composer.Draft.capture(self, prompt, attachments)
        if supplement is not None and not hud_composer.offer_input(self, supplement, draft):
            return
        if not self._placeholder_active:
            self.input_text.delete("1.0", "end")
            self.input_text.edit_reset()
        project_dirs = tuple(path for path in self._attachments.values() if path is not None)
        self._attachments.clear()
        self._render_attachments()
        self._sync_input_height()
        if supplement is None:
            self._submit_text(prompt, attachments, project_dirs=project_dirs, draft=draft)

    def _submit_text(self, prompt: str, attachments: list[Path], *, project_dirs: tuple[Path, ...] = (),
                     draft: hud_composer.Draft | None = None) -> None:
        from app.hud_stream import ReplyStream

        epoch = getattr(self, "_topic_epoch", 0)
        stream = ReplyStream()
        self._pending_streams.append(stream)
        self._reply_stream = self._pending_streams[0]
        draft = self._last_draft = draft or hud_composer.Draft.capture(self, prompt, attachments)
        att_tags = " ".join(f"[{'🖼' if p.suffix.lower() in IMAGE_EXTS else '📄'}{p.name}]" for p in attachments)
        bubble_show = f"{prompt}\n{att_tags}".strip() if att_tags else prompt
        self._add_bubble("user", bubble_show, f"{self._now_hm()} · {self.owner_title}")
        stream.question = self._bubbles[-1]
        self._busy_since_mono = time.monotonic()
        self._slow_hint_shown = False
        if panel := getattr(self, "_conversation", None):
            panel.activity()
        ctx_hints = [self._snap_ctx_map.pop(p) for p in attachments if p in self._snap_ctx_map]
        full_prompt = "\n".join([*ctx_hints, prompt]).strip() if ctx_hints else prompt
        event_id = self._orb_mode.request_started(prompt.partition("\n")[0])
        # A late error must never offer the wrong turn (or cross a topic reset).
        def failed(err, before):
            self._on_reply_error(err, before=before)
            if (draft is self._last_draft and not self._attachments
                    and (self._placeholder_active or not self.input_text.get("1.0", "end-1c"))):
                self._startup_mode = "recover"
                self._render_startup_actions()

        def finish(result, error=False, stopped=False):
            if epoch != self._topic_epoch or stream not in self._pending_streams:
                self._orb_mode.discard_request(event_id)
                return
            index = self._pending_streams.index(stream)
            self._pending_streams.pop(index)
            before = self._pending_streams[index].question if index < len(self._pending_streams) else None
            self._reply_stream = self._pending_streams[0] if self._pending_streams else None
            self._conversation.activity()
            if stopped:
                self._orb_mode.discard_request(event_id)
                from app.turn_updates import stopped_message
                message = stopped_message(self._ui_lang, getattr(stream, "handle", None))
                self._add_bubble("jarvis", message, self._now_hm(), before=before)
                return
            if not error and self._visible:
                self._reply_flash = time.monotonic()
            handler = (lambda err: failed(err, before)) if error else (
                lambda text: self._on_reply_done(text, before=before))
            self._orb_mode.finish_request(event_id, handler, result, error)

        from app.turn_feedback import submit_tracked
        stream.handle = submit_tracked(self.orchestrator, stream.feedback,
            full_prompt,
            on_stopped=lambda: self._post_ui(finish, None, False, True),
            on_partial=stream.publish, updates=stream.updates,
            on_done=lambda txt: self._post_ui(finish, txt),
            on_error=lambda err: self._post_ui(finish, err, True),
            attachments=attachments,
            project_dirs=project_dirs,
            scope_prompt=prompt,
        )

    def _on_reply_done(self, text: str, *, before=None) -> None:
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        receipt = getattr(text, "action_summary", None)
        badge = getattr(text, "turn_badge", self._last_route_tag)
        meta = f"{self._now_hm()} · {self.agent_name} · {badge}"
        if receipt == "":
            meta += " · " + ("No write receipt" if self._ui_lang == "en" else "无写入回执")
        label = "Action receipts" if getattr(self, "_ui_lang", "") == "en" else "操作回执"
        self._add_bubble(
            "jarvis", text, label if receipt and receipt == text else meta,
            raw_markdown=getattr(text, "raw_markdown", None), images=getattr(text, "images", None), before=before,
        )
        if receipt and receipt != text:
            self._add_bubble("jarvis", receipt, label, before=before)

    def _on_reply_error(self, err: str, *, before=None) -> None:
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._add_bubble("error", hud_text("reply_error", err=err),
                         f"{self._now_hm()} · {hud_text('logged')}", before=before)

    def _present_peer_card(self, text: str) -> None:
        self._orb_mode.present_peer_card(text)

    def _mirror_mobile_bubbles(self, q: str, a: str, from_phone=False) -> None:
        if from_phone:
            self._orb_mode.note_mobile_message()
        else:
            self._orb_mode.note_group_task(q)
        self._dismiss_startup_actions()
        self._bubbles.append(ChatBubble(role="user", text=q, meta=f"{self._now_hm()} · {self.owner_title}"))
        badge = getattr(a, "turn_badge", "Mobile" if from_phone else self._last_route_tag)
        self._bubbles.append(ChatBubble(role="jarvis", text=a, meta=f"{self._now_hm()} · {self.agent_name} · {badge}",
                                        appeared_at=time.monotonic()))
        if len(self._bubbles) > 12:
            self._bubbles = self._bubbles[-12:]
        if self._visible:
            self._render_bubbles(scroll_to_bottom=self._chat_following())
            if panel := getattr(self, "_conversation", None):
                panel.incoming("jarvis")

    def trigger_reset(self) -> None:
        self._topic_epoch = getattr(self, "_topic_epoch", 0) + 1
        self._reply_stream = None
        self._pending_streams = []
        self._bubbles.clear()
        if panel := getattr(self, "_conversation", None):
            panel.dismissed = False
            panel.activity()
        self._last_draft = None
        if getattr(self, "_startup_mode", "") == "recover":
            self._dismiss_startup_actions()
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._add_bubble("jarvis", hud_text("reset_bubble"), f"{self._now_hm()} · {hud_text('new_session')}")
        self.orchestrator.reset_now(
            reason="快捷键/按钮触发新话题",
            on_done=None,
        )

    def open_cockpit(self, *, connect=False) -> None:
        """直接调用原生感桌面总览窗口启动壳打开总览页。"""
        def _bg_open() -> None:
            try:
                from app.cockpit_window import open_cockpit

                result = open_cockpit(connect=True) if connect else open_cockpit()
                if result.get("ok") is False:
                    raise RuntimeError(result.get("error") or hud_text("act_deck", self._ui_lang))
            except Exception as exc:
                self._post_ui(self._add_bubble, "error", f"总览窗打开失败：{exc}", f"{self._now_hm()} · 本地错误")

        threading.Thread(target=_bg_open, name="JarvisCockpitOpen", daemon=True).start()

    def open_blackbox(self) -> None:
        try:
            from app.blackbox_viewer import show_blackbox

            folder = get_blackbox_dir(get_data_dir(auto_bootstrap=False))
            show_blackbox(self.root, folder, self.THEME, self._ui_lang)
        except (tk.TclError, OSError, ValueError):
            self._add_bubble("error", hud_text("bb_error", self._ui_lang), self._now_hm())

    def _shutdown_services(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        # Native teardown can pump pending Tk geometry and delayed transcript events.
        self._visible = False
        self._cancel_bubble_relayout()
        self._voice_ui.close()
        if self.snip_hotkey:
            self.snip_hotkey.stop()
        self._snipper.close()
        if getattr(self, "_ui_pump_job", None) is not None:
            try:
                self.root.after_cancel(self._ui_pump_job)
            except Exception:
                pass
            self._ui_pump_job = None
        self._stop_anim()
        self._cancel_withdraw()
        self._orb_mode.close()
        self._toggle_anim.cancel()
        self._conversation.settle()
        if self._syscmd_hook is not None:
            self._syscmd_hook.detach()
        if getattr(self, "_drop_target", None) is not None:
            self._drop_target.detach()
        if getattr(self, "_tray", None) is not None:
            self._tray.stop()
        if getattr(self, "_taskbar_win", None) is not None:
            try:
                self._taskbar_win.destroy()
            except Exception:
                pass
            self._taskbar_win = None
        if self._orb_overlay is not None:
            self._orb_overlay.destroy()
        self._stop_peer_bridge()
        if getattr(self, "mobile_gateway", None) is not None:
            self.mobile_gateway.stop()
        if getattr(self, "ipc_bus", None) is not None:
            try:
                self.ipc_bus.stop()
            except Exception:
                pass
            self.ipc_bus = None
        self.wake_server.stop()
        if self.hotkey:
            self.hotkey.stop()
        self.orchestrator.shutdown()

    def quit_app(self) -> None:
        self._quit_requested = True
        self._shutdown_services()
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            self._shutdown_services()


def main() -> int:
    _enable_dpi_awareness()

    parser = argparse.ArgumentParser(description="Jarvis OS 电影级悬浮 3D 神经网络全息前端")
    parser.add_argument("--hidden", action="store_true", help="静默启动至后台，Win+R 输入 jarvis 唤醒")
    parser.add_argument("--mode", choices=VALID_MODES, default=None, help="覆盖默认路由模式")
    parser.add_argument("--hotkey", default=None, help="可选全局热键（默认不注册）")
    parser.add_argument("--idle-minutes", type=float, default=None, help="闲置自动销毁分钟数（默认 30）")
    args = parser.parse_args()

    guard = SingleInstanceGuard()
    if guard.already_running:
        if not args.hidden:
            try_wake_running("WAKE")
        return 0

    quit_requested = False
    try:
        settings = HudSettings.from_env()
        if args.mode:
            settings.mode = args.mode
        if args.hotkey:
            settings.hotkey = args.hotkey.lower()
        if args.idle_minutes is not None:
            settings.idle_timeout_sec = max(60, int(args.idle_minutes * 60))

        hud = JarvisHUD(settings=settings, start_hidden=args.hidden)
        start_background_probe()
        hud.run()
        quit_requested = hud._quit_requested
        return 0
    finally:
        guard.release()
        if quit_requested:
            os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
