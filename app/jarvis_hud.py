#!/usr/bin/env python3
"""Jarvis OS 悬浮全息前端，包含粒子星核、聊天、输入舱和桌面托盘。"""

from __future__ import annotations

import argparse
import math
import os
import queue
import subprocess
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

from app.backends import IMAGE_EXTS, SessionOrchestrator  # noqa: E402
from app.config import (  # noqa: E402
    ATTACH_DIR, IPC_HOST as IPC_HOST, IPC_PORT as IPC_PORT, VALID_MODES, HudSettings,
)
from app.context_ledger import _is_test_runtime  # noqa: E402
from app.eq import build_eq_greeting  # noqa: E402
from app.hud_attachments import DROP_FILE_EXTS, VIDEO_EXTS, prune_attachment_cache, stage_directory_drop  # noqa: E402
from app.hud_orb import (  # noqa: E402
    ORB_PAL as ORB_PAL,
    NeuralSphereModel, _ClickGesture, _HudOrbAnimation, _LayeredParticleOrb, _build_orb_glow_photo,
    _lerp_hex as _lerp_hex,
    _make_gaussian_kernel as _make_gaussian_kernel,
    dx_dy_kern as dx_dy_kern,
)
from app.hud_theme import _HudTheme  # noqa: E402
from app.hud_voice import HudVoice  # noqa: E402
from app.hud_widgets import (  # noqa: E402
    HUD_TEXTS, ChatBubble, _HudChatWidgets,
    _INLINE_MD_RE as _INLINE_MD_RE,
    _Tooltip, _bind_hover, _draw_rounded_rect,
    _insert_markdown_text as _insert_markdown_text,
    _make_startup_pill,
    _tray_label as _tray_label,
    build_tray_menu_items as build_tray_menu_items,
    hud_text,
)
from app import hud_win32  # noqa: E402
from app.hud_win32 import (  # noqa: E402
    DRAG_PX as DRAG_PX,
    ERROR_ALREADY_EXISTS as ERROR_ALREADY_EXISTS,
    LocalWakeServer, SingleInstanceGuard, SW_SHOWMINNOACTIVE, SW_SHOWNOACTIVATE,
    Win32DropTarget, Win32SysCmdHook, create_taskbar_proxy, set_hud_window_owner,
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
from app.snip_capture import SnipController  # noqa: E402
from app.voice import VoiceController  # noqa: E402
from app.wake_jarvis import try_wake_running  # noqa: E402
from core.bootstrap import is_onboarding_needed  # noqa: E402
from core.daemons import should_start_memory_sync, should_start_mobile_gateway  # noqa: E402
from core.i18n import (  # noqa: E402
    get_lang, normalize_lang, set_lang,
    t as _i18n_t,  # noqa: F401
)
from core.ipc_bus import IpcBusServer, get_default_pipe_name  # noqa: E402
from core.paths import get_blackbox_dir  # noqa: E402
from core.theme import resolve_theme  # noqa: E402
from core.upstream_radar import maybe_trigger_background_radar_check  # noqa: E402

CHROMA_KEY = "#010203"
DOCK_INSET = 18

# Preserve the legacy patch point for callers that replace the tray API.
_Win32TrayIcon._menu_user32 = staticmethod(lambda: _USER32)


def __getattr__(name: str):
    if name == "_WIN32_READY":
        return hud_win32._WIN32_READY
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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
        self._angle_y = 0.0
        self._angle_x = 0.35
        self._pulse_phase = 0.0
        self._frame_count = 0
        self._anim_job: str | None = None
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
        self._fade_job: str | None = None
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
        self._load_peer_profile()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", CHROMA_KEY)
        self.root.attributes("-alpha", 0.96)
        self.root.configure(bg=CHROMA_KEY)
        self.root.protocol("WM_DELETE_WINDOW", self.quit_app)

        ico_path = Path(__file__).with_name("jarvis.ico") if self._theme_name == "standard" else None
        icon_image = self._apply_theme_icons()

        self._width = 1160
        self._height = 660
        self._position_floating()
        self._orb_size = min(368, max(290, self._height - 290))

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
                self._orb_glow_photos[_mode] = _build_orb_glow_photo(self._orb_size, _mode, self.THEME)

        self._build_ui()
        self._apply_theme_widgets()
        self._drop_target = Win32DropTarget(self.root, self._on_file_drop)
        self.root.update_idletasks()
        self._attach_file_drop_targets()
        self._init_taskbar_host(ico_path)
        self.root.bind("<Configure>", lambda e: self._sync_orb_position() if e.widget is self.root else None)
        self.root.bind_all("<KeyPress>", lambda _e: self._mark_interact(), add="+")
        self.root.bind_all("<ButtonPress-1>", lambda _e: self._mark_interact(), add="+")

        self.orchestrator = SessionOrchestrator(
            settings=settings,
            on_status=lambda s: self._post_ui(self._set_status, s),
            on_busy_change=lambda busy: self._post_ui(self._set_busy, busy),
            on_progress=lambda hint: self._post_ui(self._on_progress, hint),
        )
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
        self._show_bg_notifications()
        self.ipc_bus: IpcBusServer | None = None
        self._init_ipc_bus()

        self.wake_server = LocalWakeServer(on_command=self._handle_ipc_command)
        self.wake_server.start()

        self.mobile_gateway: MobileGatewayServer | None = None
        try:
            if should_start_mobile_gateway():
                self.mobile_gateway = MobileGatewayServer(
                    orchestrator=self.orchestrator,
                    on_mobile_exchange=lambda q, a: self._post_ui(self._mirror_mobile_bubbles, q, a),
                )
                self.mobile_gateway.start()
        except Exception:
            self.mobile_gateway = None
        try:
            if should_start_memory_sync():
                threading.Thread(target=self._silent_cloud_pull, name="JarvisCloudPull", daemon=True).start()
        except Exception:
            pass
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
            on_toggle=self._on_tray_toggle,
            on_cockpit=lambda: self._post_ui(self.open_cockpit),
            on_blackbox=lambda: self._post_ui(self.open_blackbox),
            on_reset=lambda: self._post_ui(self.trigger_reset),
            on_quit=lambda: self._post_ui(self.quit_app),
            on_switch_lang=lambda: self._post_ui(self._toggle_language),
        )
        self._tray.start()
        self._reload_hud_config()
        self._start_peer_bridge()
        self._ui_pump_job = self.root.after(80, self._drain_ui_queue)
        maybe_trigger_background_radar_check()

        if start_hidden:
            self.root.withdraw()
            self._set_taskbar_minimized(True, hide=True)
            self.root.after(220, _trim_working_set)
        else:
            self.root.after(60, self.show_window)
    @staticmethod
    def _silent_cloud_pull() -> None:
        """后台静默同步 GitHub 云端待办变更（防云地漂移，全屏游戏期间不拉起 git 子进程）。"""
        if is_fullscreen_or_game_active()[0]:
            return
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            r = subprocess.run(
                ["git", "-c", "http.proxy=", "-c", "https.proxy=", "pull", "--rebase", "--autostash", "origin", "main"],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
                timeout=20,
                creationflags=0x08000000 | 0x00004000,
                startupinfo=si,
            )
            if r.returncode != 0:
                subprocess.run(
                    ["git", "rebase", "--abort"],
                    cwd=str(ROOT_DIR),
                    capture_output=True,
                    timeout=5,
                    creationflags=0x08000000,
                    startupinfo=si,
                )
        except Exception:
            pass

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
        while True:
            try:
                fn, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except Exception:
                pass
        self._poll_language_change()
        if not self._quitting:
            final_pending = getattr(self, "_voice_ui", None) and self._voice_ui.pending
            self._ui_pump_job = self.root.after(12 if final_pending else 80, self._drain_ui_queue)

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
        if getattr(self, "_startup_mode", None):
            if self._startup_mode == "welcome" and self._bubbles and self._bubbles[0].text == hud_text("welcome", old):
                self._bubbles[0].text = hud_text("welcome", eff)
                self._render_bubbles()
            self._render_startup_actions()
        for attr, key in (
            ("btn_send", "send"),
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
        ):
            tip = getattr(self, attr, None)
            if tip is not None:
                tip._text = hud_text(key, eff)
        if hasattr(self, "_voice_ui"):
            self._voice_ui.refresh()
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
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w = min(self._width, max(860, sw - 40))
        h = min(self._height, max(540, sh - 72))
        self._width, self._height = w, h
        x = max(24, sw - w - 36)
        y = max(32, sh - h - 68)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _build_ui(self) -> None:
        def tooltip(widget, text):
            return _Tooltip(widget, text, theme=lambda: self.THEME)

        t = self.THEME
        stage = tk.Frame(self.root, bg=CHROMA_KEY)
        stage.pack(fill="both", expand=True)

        # 同轴几何：440x440 真透明粒子星核中心 X == 底部输入舱中心 X，回复流紧邻星核右侧
        dock_left = 16
        self._dock_width = min(680, max(500, int(self._width * 0.59)))
        orb_col_w = self._orb_size + 8
        dock_cx = dock_left + self._dock_width // 2
        left_spacer_w = max(8, dock_cx - orb_col_w // 2)

        # === 底部区域优先 pack（side="bottom"）：按 _dock_width 锁定宽度，星核居中其正上方 ===
        bottom_area = tk.Frame(stage, bg=CHROMA_KEY)
        bottom_area.pack(side="bottom", fill="x", pady=(4, 14))

        dock_holder = tk.Frame(bottom_area, bg=CHROMA_KEY, width=self._dock_width)
        dock_holder.pack(side="left", padx=(dock_left, 0))
        self._startup_bar = tk.Frame(dock_holder, bg=CHROMA_KEY)

        # 附件胶囊条（有粘贴图片或选文件时动态显示在输入舱上方）
        self.attach_bar = tk.Frame(dock_holder, bg=CHROMA_KEY)

        # 输入舱支持 1～4 行自适应，以及剪贴板或拖入的附件。
        self.dock_canvas = tk.Canvas(
            dock_holder, width=self._dock_width, height=self._dock_height, bg=CHROMA_KEY, highlightthickness=0, bd=0
        )
        self.dock_canvas.pack(fill="x")
        self.dock_canvas.bind("<Configure>", lambda _e: self._draw_input_dock())

        self.dock_inner = tk.Frame(self.dock_canvas, bg=self.INPUT_BG)
        self.dock_win_id = self.dock_canvas.create_window(DOCK_INSET, self._dock_height // 2, window=self.dock_inner, anchor="w")

        self.prompt_glyph = tk.Label(
            self.dock_inner, text="✦", bg=self.INPUT_BG, fg=t["primary"], font=("Segoe UI", 11)
        )
        self.prompt_glyph.pack(side="left", anchor="center", padx=(0, 10))

        self.input_text = tk.Text(
            self.dock_inner,
            height=1,
            bg=self.INPUT_BG,
            fg=self.FG,
            insertbackground=t["accent"],
            insertwidth=2,
            selectbackground=self.SELECT_BG,
            selectforeground=self.FG,
            relief="flat",
            bd=0,
            highlightthickness=0,
            wrap="none",
            spacing1=2,
            spacing3=2,
            font=("Microsoft YaHei UI", 10),
            undo=True,
        )
        self.input_text.bind("<Return>", self._on_return_key)
        self.input_text.bind("<Shift-Return>", self._on_shift_return)
        self.input_text.bind("<<Modified>>", self._on_input_modified)
        self.input_text.bind("<Configure>", lambda _e: self._sync_input_height())
        self.input_text.bind("<<Paste>>", self._on_paste)
        self.input_text.bind("<Control-V>", self._on_paste)
        self.input_text.bind("<Control-Shift-S>", lambda _e: self.capture_active_screen())
        self.input_text.bind("<Control-Shift-s>", lambda _e: self.capture_active_screen())
        self.input_text.bind("<Escape>", self._on_escape)
        self.input_text.bind("<FocusIn>", self._on_entry_focus_in)
        self.input_text.bind("<FocusOut>", self._on_entry_focus_out)

        # 输入舱右侧按钮列：📷 抓屏 | 📎 附件 | 🎙 语音 | 发送 ↵
        btn_group = tk.Frame(self.dock_inner, bg=self.INPUT_BG)
        self._input_buttons = btn_group
        # Reserve space for the controls before the text field fills the remaining width.
        btn_group.pack(side="right", anchor="center", padx=(10, 0))
        self.input_text.pack(side="left", anchor="center", fill="x", expand=True, pady=2)

        self.btn_snap = tk.Button(
            btn_group,
            text="📷",
            command=self.capture_active_screen,
            bg=self.BTN_BG,
            fg=self.MUTED,
            activebackground=t["pill_hover"],
            activeforeground=t["bright"],
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Segoe UI Emoji", 9),
            padx=8,
            pady=4,
        )
        self.btn_snap.pack(side="left", padx=(0, 5))
        tooltip(self.btn_snap, "抓取当前窗口/屏幕上下文（Ctrl+Shift+S）")

        self.btn_attach = tk.Button(
            btn_group,
            text="📎",
            command=self.pick_files,
            bg=self.BTN_BG,
            fg=self.MUTED,
            activebackground=t["pill_hover"],
            activeforeground=t["bright"],
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Segoe UI Emoji", 9),
            padx=8,
            pady=4,
        )
        self.btn_attach.pack(side="left", padx=(0, 5))
        tooltip(self.btn_attach, "选择图片或文件（支持 Ctrl+V 直接粘图）")

        self._voice_ui = HudVoice(self, btn_group)

        self.btn_send = tk.Button(
            btn_group,
            text=hud_text("send"),
            command=self._submit_from_input,
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=12,
            pady=5,
        )
        self.btn_send.pack(side="left")
        self._tip_send = tooltip(self.btn_send, hud_text("tip_send"))

        # === 上部主舞台：左侧透明垫片 + 居中大尺寸 3D 粒子星核 + 右侧全高回复气泡流 ===
        top_area = tk.Frame(stage, bg=CHROMA_KEY)
        top_area.pack(side="top", fill="both", expand=True, padx=(0, 14), pady=(10, 4))

        # 左侧透明占位垫片：使星核中心 X 严格对齐底部输入舱中心 X
        left_spacer = tk.Frame(top_area, bg=CHROMA_KEY, width=left_spacer_w)
        left_spacer.pack(side="left", fill="y")
        left_spacer.pack_propagate(False)

        # 视觉中心列：顶部折叠控制槽位 -> 居中大号 3D 粒子星核 (368x368) -> 状态铭牌 + 展开开关
        left_col = tk.Frame(top_area, bg=CHROMA_KEY, width=orb_col_w)
        left_col.pack(side="left", fill="y", padx=(0, 14))
        left_col.pack_propagate(False)
        self._left_col = left_col

        # 1. 星核正上方预留固定 34px 透明槽位：默认隐藏，点击下方「⋯」或右键星核才展开，零跳动
        ctrl_slot = tk.Frame(left_col, bg=CHROMA_KEY, height=34)
        ctrl_slot.pack(side="top", fill="x", pady=(2, 2))
        ctrl_slot.pack_propagate(False)

        self.ctrl_canvas = tk.Canvas(ctrl_slot, width=280, height=30, bg=CHROMA_KEY, highlightthickness=0, bd=0)

        action_bar = tk.Frame(self.ctrl_canvas, bg=self.DOCK_BG)
        self.ctrl_win_id = self.ctrl_canvas.create_window(140, 15, window=action_bar, anchor="center")

        act_cfg = dict(
            bg=self.DOCK_BG,
            fg=self.MUTED,
            activebackground=t["pill_active"],
            activeforeground=t["bright"],
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
            padx=5,
            pady=2,
        )
        btn_new = tk.Button(
            action_bar,
            text=hud_text("act_new"),
            command=lambda: (self._set_ctrl_expanded(False), self.trigger_reset()),
            **act_cfg,
        )
        self.btn_new = btn_new
        btn_new.pack(side="left")
        self._tip_new = tooltip(btn_new, hud_text("tip_new"))

        btn_deck = tk.Button(
            action_bar,
            text=hud_text("act_deck"),
            command=lambda: (self._set_ctrl_expanded(False), self.open_cockpit()),
            **{**act_cfg, "fg": t["primary"]},
        )
        self.btn_deck = btn_deck
        btn_deck.pack(side="left")
        self._tip_deck = tooltip(btn_deck, hud_text("tip_deck"))

        btn_bb = tk.Button(
            action_bar,
            text=hud_text("act_bb"),
            command=lambda: (self._set_ctrl_expanded(False), self.open_blackbox()),
            **act_cfg,
        )
        self.btn_bb = btn_bb
        btn_bb.pack(side="left")
        self._tip_bb = tooltip(btn_bb, hud_text("tip_bb"))

        btn_hide = tk.Button(action_bar, text=hud_text("act_hide"), command=self.withdraw_hud, **act_cfg)
        self.btn_hide = btn_hide
        btn_hide.pack(side="left")
        self._tip_hide = tooltip(btn_hide, hud_text("tip_hide"))

        btn_quit = tk.Button(
            action_bar,
            text=hud_text("act_quit"),
            command=self.quit_app,
            **{**act_cfg, "fg": t["danger"], "activebackground": t["danger_bg"], "activeforeground": t["danger_hover"], "padx": 6},
        )
        self.btn_quit = btn_quit
        btn_quit.pack(side="left")
        self._tip_quit = tooltip(btn_quit, hud_text("tip_quit"))

        self._action_bar = action_bar

        # 3. 星核正下方（优先锚定底部防提示栏挤压）：精简单行状态铭牌 + 折叠控制条开关胶囊「⋯」
        title_bar = tk.Frame(left_col, bg=CHROMA_KEY)
        title_bar.pack(side="bottom", pady=(2, 6))
        self._bind_drag_surface(title_bar, double_click=True)

        self.status_canvas = tk.Canvas(
            title_bar, width=226, height=34, bg=CHROMA_KEY, highlightthickness=0, bd=0, cursor="fleur"
        )
        self.status_canvas.pack(side="left", padx=(0, 6))
        self._bind_drag_surface(self.status_canvas, double_click=True)

        self._toggle_hover = False
        self.ctrl_toggle_canvas = tk.Canvas(
            title_bar, width=34, height=34, bg=CHROMA_KEY, highlightthickness=0, bd=0, cursor="hand2"
        )
        self.ctrl_toggle_canvas.pack(side="left")
        self.ctrl_toggle_canvas.bind("<ButtonPress-1>", lambda _e: self._toggle_ctrl_bar())
        self.ctrl_toggle_canvas.bind("<Enter>", lambda _e: self._set_toggle_hover(True))
        self.ctrl_toggle_canvas.bind("<Leave>", lambda _e: self._set_toggle_hover(False))
        self._tip_toggle = tooltip(self.ctrl_toggle_canvas, hud_text("tip_toggle"))

        # 2. 大尺寸 3D 粒子星核锚点（真透明分层窗精确贴合此区域；降级时在此直接绘制）
        self.orb_canvas = tk.Canvas(
            left_col, width=self._orb_size, height=self._orb_size, bg=CHROMA_KEY, highlightthickness=0, bd=0, cursor="fleur"
        )
        self.orb_canvas.pack(expand=True, pady=(0, 2))
        self._bind_drag_surface(self.orb_canvas, double_click=True)
        self.orb_canvas.bind("<ButtonPress-3>", lambda _e: self._toggle_ctrl_bar())
        self.orb_canvas.bind("<Configure>", lambda _e: self._draw_dormant_orb())

        # 右侧列：全高悬浮圆角聊天气泡流 + 极细冰蓝滚动指示轨
        right_col = tk.Frame(top_area, bg=CHROMA_KEY)
        right_col.pack(side="left", fill="both", expand=True)

        self.chat_scroll_canvas = tk.Canvas(
            right_col, width=12, bg=CHROMA_KEY, highlightthickness=0, bd=0
        )
        self.chat_scroll_canvas.pack(side="right", fill="y", padx=(4, 0))
        self._bind_chat_scrollbar()

        self.chat_canvas = tk.Canvas(
            right_col,
            bg=CHROMA_KEY,
            highlightthickness=0,
            bd=0,
            yscrollincrement=1,
            yscrollcommand=self._on_chat_yscroll,
        )
        self.chat_canvas.pack(side="left", fill="both", expand=True)
        self.chat_canvas.bind("<Configure>", self._on_chat_configure)
        self.chat_canvas.bind("<MouseWheel>", self._on_chat_wheel)
        self._bind_drag_surface(self.chat_canvas)

        self._set_placeholder()
        if self._orb_overlay is None:
            self._draw_neural_orb()
        self._draw_status_badge()
        self._draw_ctrl_toggle()
        self.root.after(20, self._sync_input_height, True)

        self.root.bind("<Escape>", self._on_escape)
        self.root.bind("<Control-n>", lambda _e: self.trigger_reset())
        self.root.bind("<Control-N>", lambda _e: self.trigger_reset())
        self.root.bind("<Control-l>", lambda _e: self.open_blackbox())
        self.root.bind("<Control-L>", lambda _e: self.open_blackbox())
        self.root.bind("<Control-d>", lambda _e: self.open_cockpit())
        self.root.bind("<Control-D>", lambda _e: self.open_cockpit())
        self.root.bind("<Control-q>", lambda _e: self.quit_app())
        self.root.bind("<Control-Q>", lambda _e: self.quit_app())

    # === 3D 神经网络大脑与全息组件渲染 ===

    def _draw_ctrl_pill(self) -> None:
        c = self.ctrl_canvas
        t = self.THEME
        self._action_bar.update_idletasks()
        rw = self._action_bar.winfo_reqwidth()
        rh = self._action_bar.winfo_reqheight()
        w = max(220, rw + 16)
        h = max(30, rh + 8)
        c.configure(width=w, height=h)
        c.delete("pill_bg")
        _draw_rounded_rect(c, 1, 1, w - 1, h - 1, r=h // 2, fill=self.DOCK_BG, outline=t["dim"], width=1.2, tags="pill_bg")
        c.tag_lower("pill_bg")
        c.coords(self.ctrl_win_id, w // 2, h // 2)

    def _draw_ctrl_toggle(self) -> None:
        c = self.ctrl_toggle_canvas
        c.delete("all")
        t = self.THEME
        active = self._ctrl_expanded or self._toggle_hover
        fill = t["pill_active"] if active else self.DOCK_BG
        bd = t["accent"] if self._ctrl_expanded else (t["primary"] if self._toggle_hover else t["dim"])
        fg = t["bright"] if active else self.MUTED
        _draw_rounded_rect(c, 2, 2, 32, 32, r=15, fill=fill, outline=bd, width=1.1)
        glyph = "▴" if self._ctrl_expanded else "⋯"
        c.create_text(17, 17, text=glyph, fill=fg, font=("Segoe UI Semibold", 10))

    def _set_toggle_hover(self, hovered: bool) -> None:
        self._toggle_hover = hovered
        self._draw_ctrl_toggle()

    def _set_ctrl_expanded(self, expanded: bool) -> None:
        self._ctrl_expanded = expanded
        if expanded:
            self.ctrl_canvas.pack(expand=True)
            self._draw_ctrl_pill()
        else:
            self.ctrl_canvas.pack_forget()
        self._draw_ctrl_toggle()

    def _toggle_ctrl_bar(self) -> None:
        self._set_ctrl_expanded(not self._ctrl_expanded)

    def _draw_status_badge(self) -> None:
        c = self.status_canvas
        c.delete("all")
        t = self.THEME
        bd = t["accent"] if self._busy else t["dim"]
        _draw_rounded_rect(c, 2, 2, 224, 32, r=15, fill=self.DOCK_BG, outline=bd, width=1.1)
        dot_col = self.VOICE_ACTIVE if self.voice.listening else t["accent"]
        if self._busy and not self.voice.listening:
            dot_col = _lerp_hex(t["accent"], t["primary"], (1 + math.sin(self._pulse_phase * 2.5)) * 0.5)
        c.create_oval(14, 14, 20, 20, fill=dot_col, outline="")
        name_font = ("Segoe UI Semibold", 8)
        title = c.create_text(27, 17, text=self._badge_agent_name(c, name_font), fill=t["primary"], font=name_font, anchor="w")
        separator = c.bbox(title)[2] + 4
        font = ("Microsoft YaHei UI", 7)
        idle = self._idle_status_text() if not getattr(self, "_brain_lit", True) and not self._busy else self._status_text
        status = getattr(getattr(self, "_voice_ui", None), "status", "") or idle
        available = 207 - separator
        if c.tk.call("font", "measure", font, status) > available:
            while status and c.tk.call("font", "measure", font, status + "…") > available:
                status = status[:-1]
            status = status + "…" if status else ""
        c.create_text(separator, 17, text=f"· {status}", fill=self.MUTED, font=font, anchor="w")

    def _on_input_modified(self, _event: tk.Event) -> None:
        if self.input_text.edit_modified():
            self.input_text.edit_modified(False)
            self._sync_input_height()

    def _sync_input_height(self, force: bool = False) -> None:
        display_lines = None if self._placeholder_active else self.input_text.count("1.0", "end", "displaylines")
        target_lines = max(1, min(4, display_lines[0] if display_lines else 1))

        if force or target_lines != self._input_lines:
            self._input_lines = target_lines
            self.input_text.configure(height=target_lines)
            self.dock_inner.update_idletasks()
            self._dock_height = max(58, self.dock_inner.winfo_reqheight() + 22)
            self.dock_canvas.configure(height=self._dock_height)
            self._draw_input_dock()
        if not self._placeholder_active:
            self.input_text.see("insert")

    def _draw_input_dock(self) -> None:
        c = self.dock_canvas
        c.delete("dock_bg")
        w = c.winfo_width() if c.winfo_ismapped() else int(c.cget("width"))
        h = max(56, self._dock_height, int(c.cget("height")))
        t = self.THEME
        outer_bd = t["dim"] if self._entry_focused else t["halo"]
        inner_bd = t["accent"] if self._entry_focused else t["bubble_bd"]
        self.prompt_glyph.configure(fg=t["bright"] if self._entry_focused else t["primary"])
        _draw_rounded_rect(c, 1, 1, w - 1, h - 1, r=20, fill=CHROMA_KEY, outline=outer_bd, width=1.2, tags="dock_bg")
        _draw_rounded_rect(c, 3, 3, w - 3, h - 3, r=18, fill=self.INPUT_BG, outline=inner_bd, width=1.5, tags="dock_bg")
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
        attached = video_rejected = False
        for path in paths:
            try:
                suffix = path.suffix.lower()
                if path.is_dir():
                    self._add_attachment(*stage_directory_drop(path, ATTACH_DIR))
                elif suffix in VIDEO_EXTS:
                    video_rejected = True
                    continue
                elif suffix in DROP_FILE_EXTS and path.is_file():
                    self._add_attachment(path)
                else:
                    continue
                attached = True
            except (OSError, ValueError):
                continue
        if attached:
            self._clear_placeholder()
            self.input_text.focus_force()
        if video_rejected:
            self._add_bubble("jarvis", hud_text("drop_video_unavailable", self._ui_lang), self._now_hm())

    def _add_attachment(self, path: Path, project_dir: Path | None = None) -> None:
        if path.exists() and path not in self._attachments:
            self._attachments[path] = project_dir
            self._render_attachments()

    def _remove_attachment(self, path: Path) -> None:
        if path in self._attachments:
            del self._attachments[path]
            self._render_attachments()

    def _render_attachments(self) -> None:
        for w in self.attach_bar.winfo_children():
            w.destroy()
        if not self._attachments:
            self.attach_bar.pack_forget()
            return
        self.attach_bar.pack(fill="x", before=self.dock_canvas, pady=(0, 6))
        t = self.THEME
        for p in self._attachments:
            icon = "🖼" if p.suffix.lower() in IMAGE_EXTS else "📄"
            label = p.name if len(p.name) <= 22 else p.name[:19] + "…"
            chip_cv = tk.Canvas(self.attach_bar, height=26, bg=CHROMA_KEY, highlightthickness=0, bd=0)
            chip_cv.pack(side="left", padx=(0, 6))
            inner = tk.Frame(chip_cv, bg=t["pill_active"])
            tk.Label(
                inner, text=f"{icon} {label}", bg=t["pill_active"], fg=t["bright"], font=("Microsoft YaHei UI", 8)
            ).pack(side="left")
            rm_btn = tk.Button(
                inner,
                text=" ×",
                command=lambda target=p: self._remove_attachment(target),
                bg=t["pill_active"],
                fg=self.MUTED,
                activebackground=t["pill_active"],
                activeforeground=self.DANGER,
                relief="flat",
                bd=0,
                cursor="hand2",
                font=("Segoe UI Bold", 8),
            )
            rm_btn.pack(side="left")
            _bind_hover(rm_btn, t["pill_active"], t["pill_active"], self.MUTED, self.DANGER)
            inner.update_idletasks()
            cw = inner.winfo_reqwidth() + 18
            ch = max(26, inner.winfo_reqheight() + 6)
            chip_cv.configure(width=cw, height=ch)
            _draw_rounded_rect(chip_cv, 1, 1, cw - 1, ch - 1, r=ch // 2, fill=t["pill_active"], outline=t["mid"], width=1.1)
            chip_cv.create_window(cw // 2, ch // 2, window=inner, anchor="center")

    def _on_paste(self, _event: tk.Event):
        """智能粘贴：支持直接粘贴系统截图（Win+Shift+S / 微信截图）与资源管理器复制的文件；否则正常粘文字。"""
        try:
            from PIL import Image, ImageGrab

            clip = ImageGrab.grabclipboard()
            if isinstance(clip, Image.Image):
                ATTACH_DIR.mkdir(parents=True, exist_ok=True)
                fname = f"clip_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                save_path = ATTACH_DIR / fname
                clip.save(save_path, format="PNG")
                prune_attachment_cache(ATTACH_DIR, protected_paths=(*self._attachments, save_path))
                self._clear_placeholder()
                self._add_attachment(save_path)
                return "break"
            if isinstance(clip, list):
                added = False
                for item in clip:
                    p = Path(str(item))
                    if p.is_file():
                        self._add_attachment(p)
                        added = True
                if added:
                    self._clear_placeholder()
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
                ("文档/报告", "*.pdf *.docx *.doc *.md *.txt *.tex *.bib *.csv *.xlsx *.pptx"),
                ("压缩包", "*.zip"),
                ("代码", "*.py *.kt *.java *.json *.xml *.yaml *.log"),
            ],
        )
        for p in paths:
            self._add_attachment(Path(p))
        self.input_text.focus_force()

    def capture_active_screen(self) -> str | None:
        """抓取唤醒前焦点窗口（或全屏）截图并附带窗口标题上下文。"""
        try:
            rect = self._prior_window_ctx.get("rect") if isinstance(self._prior_window_ctx, dict) else None
            snap_path = capture_screen_snapshot(
                ATTACH_DIR,
                target_rect=rect,
                hud_root=self.root if self._visible else None,
            )
            prune_attachment_cache(ATTACH_DIR, protected_paths=(*self._attachments, snap_path))
            exe = str(self._prior_window_ctx.get("exe") or "").strip() if isinstance(self._prior_window_ctx, dict) else ""
            title = str(self._prior_window_ctx.get("title") or "").strip() if isinstance(self._prior_window_ctx, dict) else ""
            if exe or title:
                self._snap_ctx_map[snap_path] = f"[唤醒前焦点窗口：{exe or 'unknown'} | {title or 'untitled'}]"
            self._clear_placeholder()
            self._add_attachment(snap_path)
            self.input_text.focus_force()
            return "break"
        except Exception as exc:
            self._add_bubble("error", f"抓屏失败：{exc}", f"{self._now_hm()} · 本地错误")
            return "break"

    # === 可选中 & 可一键复制的悬浮圆角气泡流（精准像素测高 + 轻 Markdown）===

    def _render_startup_actions(self) -> None:
        bar = self._startup_bar
        for child in bar.winfo_children():
            child.destroy()
        if self._startup_mode is None:
            bar.pack_forget()
            return
        starters = self._startup_mode == "starters"
        gap = 3 if starters else 0
        bar.pack(fill="x", before=self.dock_canvas, padx=DOCK_INSET - gap, pady=(0, 6))
        if not starters:
            pill = _make_startup_pill(bar, hud_text("connect_brain", self._ui_lang), self.open_cockpit, self.THEME, stretch=False)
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
            self._startup_mode = None
            self._render_startup_actions()

    def _add_bubble(
        self, role: str, text: str, meta: str, *, raw_markdown: str | None = None,
        images: list[Path | str] | tuple[Path | str, ...] | None = None,
    ) -> None:
        if role == "user":
            self._dismiss_startup_actions()
        self._bubbles = [b for b in self._bubbles if b.role != "thinking"]
        image_paths = tuple(
            Path(path) for path in (images or ()) if isinstance(path, (Path, str)) and path
        ) if isinstance(images, (list, tuple)) else ()
        raw = raw_markdown if isinstance(raw_markdown, str) else None
        self._bubbles.append(ChatBubble(role=role, text=text, meta=meta, raw_markdown=raw, images=image_paths))
        if len(self._bubbles) > 12:
            self._bubbles = self._bubbles[-12:]
        self._render_bubbles(scroll_to_bottom=True)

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
                self._handle_ipc_command(act, reload_theme=act == "RELOAD_CONFIG" and (params or {}).get("reload_theme") is True)
                return {"ok": True, "action": act}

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
        self._clear_placeholder()

    def trigger_voice(self) -> None:
        self._voice_ui.toggle()

    def trigger_snip(self) -> None:
        self._snipper.start_snip()

    def _handle_ipc_command(self, cmd: str, *, reload_theme: bool = False) -> None:
        if cmd in ("WAKE", "WAKE_ONBOARDING"):
            self._post_ui(self._wake_with_onboarding_greeting if cmd == "WAKE_ONBOARDING" else self.activate_window)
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
        self._pending_taskbar_restore = False
        if not self._visible or self._minimizing:
            self.show_window()
            return
        self._mark_interact()
        self.root.attributes("-topmost", False)
        self._show_bg_notifications()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self._sync_orb_position()
        if self._orb_overlay is not None:
            self._orb_overlay.lift()
        force_foreground(self._get_hwnd())
        self.input_text.focus_force()

    def show_window(self) -> None:
        self._last_shown_mono = time.monotonic()
        self._mark_interact()
        self._cancel_withdraw()
        self.root.attributes("-alpha", 0.96)
        try:
            if _USER32.GetForegroundWindow() != self._taskbar_hwnd:
                ctx = capture_foreground_context(exclude_hwnd=self._get_hwnd())
                if ctx:
                    self._prior_window_ctx = ctx
        except Exception:
            pass
        self._visible = True
        self._set_taskbar_minimized(False)
        if self._floating_position is not None:
            x, y = self._floating_position
            self.root.geometry(f"+{x}+{y}")
        self.root.deiconify()
        self.root.update_idletasks()
        self._attach_file_drop_targets()
        if self._ctrl_expanded:
            self._draw_ctrl_pill()
        self._draw_ctrl_toggle()
        self._sync_input_height(force=True)
        self._render_bubbles(scroll_to_bottom=True)
        if self._orb_overlay is not None:
            ox = self.orb_canvas.winfo_rootx()
            oy = self.orb_canvas.winfo_rooty()
            self._orb_overlay.show(ox, oy)
        self.activate_window()
        self._draw_dormant_orb()
        self._start_anim()

    def hide_window(self) -> None:
        self._last_hidden_mono = time.monotonic()
        self._visible = False
        self._drag_origin = None
        self._surface_click.reset()
        self._stop_anim()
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
        if not self._visible or self._minimizing or self._quitting:
            return
        self._withdraw_to_tray, self._minimizing = to_tray, True
        self._voice_ui.finish_on_hide()
        self._drag_origin = None
        self._surface_click.reset()
        self._stop_anim()
        if self._orb_overlay is not None:
            self._orb_overlay.hide_and_release()
        self._fade(0.96, 0.0, steps=6, ms=18, done=self._finish_withdraw)

    def _fade(self, start: float, end: float, *, steps: int, ms: int, done) -> None:
        def frame(step: int) -> None:
            self._fade_job = None
            if not self._minimizing or self._quitting:
                return
            self.root.attributes("-alpha", start + (end - start) * step / steps)
            if step == steps:
                done()
            else:
                self._fade_job = self.root.after(ms, frame, step + 1)

        frame(0)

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
        if self._fade_job is not None:
            self.root.after_cancel(self._fade_job)
            self._fade_job = None

    def toggle_visibility(self) -> None:
        if self._visible and not self._minimizing:
            self.withdraw_hud()
        else:
            self.show_window()

    def _submit_from_input(self) -> None:
        if self._voice_ui.preview.active:
            return
        prompt = "" if self._placeholder_active else self.input_text.get("1.0", "end-1c").strip()
        attachments = list(self._attachments)
        if not prompt and not attachments:
            return
        if not self._placeholder_active:
            self.input_text.delete("1.0", "end")
        project_dirs = tuple(path for path in self._attachments.values() if path is not None)
        self._attachments.clear()
        self._render_attachments()
        self._sync_input_height()
        self._submit_text(prompt, attachments, project_dirs=project_dirs)

    def _submit_text(self, prompt: str, attachments: list[Path], *, project_dirs: tuple[Path, ...] = ()) -> None:
        att_tags = " ".join(f"[{'🖼' if p.suffix.lower() in IMAGE_EXTS else '📄'}{p.name}]" for p in attachments)
        bubble_show = f"{prompt}\n{att_tags}".strip() if att_tags else prompt
        self._add_bubble("user", bubble_show, f"{self._now_hm()} · {self.owner_title}")
        self._busy_since_mono = time.monotonic()
        self._slow_hint_shown = False
        ctx_hints = [self._snap_ctx_map.pop(p) for p in attachments if p in self._snap_ctx_map]
        full_prompt = "\n".join([*ctx_hints, prompt]).strip() if ctx_hints else prompt
        self.orchestrator.submit(
            full_prompt,
            on_done=lambda txt: self._post_ui(self._on_reply_done, txt),
            on_error=lambda err: self._post_ui(self._on_reply_error, err),
            attachments=attachments,
            project_dirs=project_dirs,
            scope_prompt=prompt,
        )

    def _on_reply_done(self, text: str) -> None:
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._add_bubble(
            "jarvis", text, f"{self._now_hm()} · {self.agent_name} · {self._last_route_tag}",
            raw_markdown=getattr(text, "raw_markdown", None), images=getattr(text, "images", None),
        )

    def _on_reply_error(self, err: str) -> None:
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._add_bubble("error", hud_text("reply_error", err=err), f"{self._now_hm()} · {hud_text('logged')}")

    def _mirror_mobile_bubbles(self, q: str, a: str) -> None:
        """iPhone 快捷指令发来的对话自动同步到桌面气泡（仅在窗口可见时刷新渲染）。"""
        self._dismiss_startup_actions()
        self._bubbles.append(ChatBubble(role="user", text=q, meta=f"{self._now_hm()} · {self.owner_title}"))
        self._bubbles.append(ChatBubble(role="jarvis", text=a, meta=f"{self._now_hm()} · {self.agent_name} · {self._last_route_tag}"))
        if len(self._bubbles) > 12:
            self._bubbles = self._bubbles[-12:]
        if self._visible:
            self._render_bubbles(scroll_to_bottom=True)

    def trigger_reset(self) -> None:
        self._bubbles.clear()
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._add_bubble("jarvis", hud_text("reset_bubble"), f"{self._now_hm()} · {hud_text('new_session')}")
        self.orchestrator.reset_now(
            reason="快捷键/按钮触发新话题",
            on_done=None,
        )

    def open_cockpit(self) -> None:
        """直接调用原生感桌面总览窗口启动壳打开总览页。"""
        def _bg_open() -> None:
            try:
                from app.cockpit_window import open_cockpit

                open_cockpit()
            except Exception as exc:
                self._post_ui(self._add_bubble, "error", f"总览窗打开失败：{exc}", f"{self._now_hm()} · 本地错误")

        threading.Thread(target=_bg_open, name="JarvisCockpitOpen", daemon=True).start()

    def open_blackbox(self) -> None:
        bb_dir = get_blackbox_dir()
        bb_dir.mkdir(parents=True, exist_ok=True)
        today_file = bb_dir / f"{datetime.now().strftime('%Y-%m-%d')}.md"
        target = today_file if today_file.exists() else bb_dir
        try:
            os.startfile(str(target))
        except OSError as exc:
            self._add_bubble("error", f"黑匣子没打开：{exc}", f"{self._now_hm()} · 本地错误")

    def _shutdown_services(self) -> None:
        if self._quitting:
            return
        self._quitting = True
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
        self._cancel_bubble_relayout()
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
        hud.run()
        quit_requested = hud._quit_requested
        return 0
    finally:
        guard.release()
        if quit_requested:
            os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
