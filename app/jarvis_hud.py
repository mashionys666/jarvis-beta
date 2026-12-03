#!/usr/bin/env python3
"""
Jarvis OS — 电影级悬浮 3D 神经网络全息前端（v0.9.5 淡蓝精修版）

v0.9.5 核心升级：
- 全息淡蓝视觉体系：冰蓝渐变光球、全圆角微控胶囊与附件芯片、全按钮 Hover 过渡与快捷键 Tooltip。
- 布局重构与输入舱修复：左侧 3D 光球 + 右侧气泡回复流 + 底部全宽自适应输入舱（置于光球正下方），彻底修复高 DPI 下输入舱下半部分被裁切问题。
- 气泡精排与轻 Markdown：基于 Text 真实像素高度精准测高（零裁切），支持粗体/行内代码高亮、平滑滚轮与思考态动态反馈。
- 零拖累开销：收起即停帧 0 FPS + EmptyWorkingSet 裁剪（~4 MB / 0.00% CPU）。
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import gc
import math
import os
import queue
import random
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import filedialog

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.backends import IMAGE_EXTS, SessionOrchestrator  # noqa: E402
from app.config import ATTACH_DIR, IPC_HOST, IPC_PORT, VALID_MODES, HudSettings  # noqa: E402
from app.context_ledger import _is_test_runtime  # noqa: E402
from app.eq import build_eq_greeting  # noqa: E402
from app.game_guard import is_fullscreen_or_game_active  # noqa: E402
from app.hotkey import GlobalHotkeyListener, force_foreground  # noqa: E402
from app.mobile_gateway import MobileGatewayServer  # noqa: E402
from app.screen_context import capture_foreground_context, capture_screen_snapshot  # noqa: E402
from app.voice import VoiceController  # noqa: E402
from app.wake_jarvis import try_wake_running  # noqa: E402
from core.daemons import (  # noqa: E402
    should_push_notifications,
    should_start_memory_sync,
    should_start_mobile_gateway,
)
from core.i18n import get_lang, normalize_lang, set_lang, t as _i18n_t  # noqa: E402
from core.ipc_bus import IpcBusServer, get_default_pipe_name  # noqa: E402
from core.paths import get_blackbox_dir  # noqa: E402
from core.skill_registry import is_skill_lit  # noqa: E402

ERROR_ALREADY_EXISTS = 183
CHROMA_KEY = "#010203"

HUD_TEXTS: dict[str, dict[str, str]] = {
    "zh-CN": {
        "placeholder": "请讲，Sir…（Ctrl+V 粘图/文件 · Shift+Enter 换行）",
        "send": "发送 ↵",
        "act_new": "新话题",
        "act_deck": "总览",
        "welcome": "欢迎，Sir。我还没有连接 AI 服务。\n打开总览舱，接好大脑，我们就能开始对话了。",
        "connect_brain": "⚡ 打开总览舱 · 1 分钟点亮大脑",
        "act_bb": "黑匣子",
        "act_hide": "后台挂起",
        "act_quit": "退出 ×",
        "status_default": "AUTO · 在线",
        "busy_hint": "稍等，正在核对细节",
        "reset_bubble": "好，翻篇了。",
        "new_session": "新会话",
        "tray_tooltip": "Jarvis OS · 在线",
        "tray_wake": "显示 / 隐藏 Jarvis",
        "tray_cockpit": "打开总览舱",
        "tray_blackbox": "打开今日黑匣子",
        "tray_new_topic": "新话题（重置会话）",
        "tray_switch_lang": "切换语言",
        "tray_quit": "退出 Jarvis",
        "lang_switch_target": "English",
        "reply_error": "抱歉，Sir，刚才遇到一点小状况：{err}",
        "logged": "已留底",
        "tip_new": "清空上下文并自净记忆（Ctrl+N）",
        "tip_deck": "实时重扫并打开全息架构与能力驾驶舱（Ctrl+D）",
        "tip_bb": "查看今日黑匣子日志（Ctrl+L）",
        "tip_hide": "挂起隐藏窗口（保持后台驻留与手机直连隧道 · Esc）",
        "tip_quit": "彻底退出本机 Jarvis 并断开手机隧道，切回云端顶班（Ctrl+Q）",
        "tip_send": "发送（Enter）· 换行（Shift+Enter）",
        "tip_toggle": "点击展开/收起控制条（新话题 · 总览 · 黑匣子 · 挂起 · 退出）",
    },
    "en": {
        "placeholder": "At your service, Sir… (Ctrl+V paste · Shift+Enter newline)",
        "send": "Send ↵",
        "act_new": "New Topic",
        "act_deck": "Cockpit",
        "welcome": "Welcome, Sir. I haven’t connected to an AI provider yet.\nOpen the Cockpit to connect one, and we can begin.",
        "connect_brain": "⚡ Open Cockpit · Connect your AI in 1 minute",
        "act_bb": "Blackbox",
        "act_hide": "Hide",
        "act_quit": "Quit ×",
        "status_default": "AUTO · Online",
        "busy_hint": "One moment, checking the details",
        "reset_bubble": "Consider it wiped.",
        "new_session": "New session",
        "tray_tooltip": "Jarvis OS · Online",
        "tray_wake": "Show / Hide Jarvis",
        "tray_cockpit": "Open Cockpit",
        "tray_blackbox": "Open today's Blackbox",
        "tray_new_topic": "New topic (reset session)",
        "tray_switch_lang": "Switch language",
        "tray_quit": "Quit Jarvis",
        "lang_switch_target": "中文",
        "reply_error": "Apologies, Sir — a small hiccup just now: {err}",
        "logged": "Logged",
        "tip_new": "Clear context and tidy memory (Ctrl+N)",
        "tip_deck": "Rescan and open the holographic architecture and skill cockpit (Ctrl+D)",
        "tip_bb": "View today's blackbox log (Ctrl+L)",
        "tip_hide": "Hide the window (stays resident with the phone tunnel · Esc)",
        "tip_quit": "Fully quit Jarvis and drop the phone tunnel; the cloud takes over (Ctrl+Q)",
        "tip_send": "Send (Enter) · newline (Shift+Enter)",
        "tip_toggle": "Toggle the control bar (New Topic · Cockpit · Blackbox · Hide · Quit)",
    },
}


def hud_text(key: str, lang: str | None = None, **kwargs) -> str:
    """HUD 本地化文案（每次调用实时读取语言，支持热切换）；缺失回退 zh-CN。"""
    eff = normalize_lang(lang) if lang else get_lang()
    val = HUD_TEXTS.get(eff, {}).get(key)
    if val is None:
        val = HUD_TEXTS["zh-CN"].get(key, key)
    if kwargs:
        try:
            return val.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return val
    return val


def _tray_label(ui_key: str, hud_key: str, lang: str) -> str:
    v = _i18n_t(ui_key, lang)
    return hud_text(hud_key, lang) if v == ui_key else v


def build_tray_menu_items(lang: str | None = None) -> list[tuple[int, str]]:
    """构建托盘右键菜单项 ``(命令 ID, 文案)``，命令 ID 为 0 表示分隔线；每次弹出时实时取语言。"""
    eff = normalize_lang(lang) if lang else get_lang()
    switch = f"{_tray_label('tray.switch_lang', 'tray_switch_lang', eff)} -> {hud_text('lang_switch_target', eff)}"
    return [
        (1001, _tray_label("tray.wake_hud", "tray_wake", eff)),
        (1002, _tray_label("tray.open_cockpit", "tray_cockpit", eff)),
        (1003, hud_text("tray_blackbox", eff)),
        (1004, _tray_label("tray.new_topic", "tray_new_topic", eff)),
        (1006, switch),
        (0, ""),
        (1005, _tray_label("tray.quit", "tray_quit", eff)),
    ]


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _trim_working_set() -> None:
    try:
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.EmptyWorkingSet.argtypes = [ctypes.c_void_p]
        psapi.EmptyWorkingSet.restype = ctypes.c_int
        psapi.EmptyWorkingSet(k32.GetCurrentProcess())
    except Exception:
        pass


def _trim_temp_attachments(max_files: int = 20) -> None:
    """保持临时粘贴截图目录不超过 max_files 张，避免占盘。"""
    if not ATTACH_DIR.exists():
        return
    files = sorted((p for p in ATTACH_DIR.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)
    for old in files[:-max_files]:
        old.unlink(missing_ok=True)


def _draw_rounded_rect(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    r: float = 15,
    **kwargs,
) -> int:
    r = min(r, max(1.0, (x2 - x1) / 2), max(1.0, (y2 - y1) / 2))
    pts = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=24, **kwargs)


def _lerp_hex(c1: str, c2: str, t: float) -> str:
    """在两个 #RRGGBB 色值间线性插值，t 限定在 [0.0, 1.0]。"""
    t = max(0.0, min(1.0, t))
    if t <= 0.0:
        return c1
    if t >= 1.0:
        return c2
    r1, g1, b1 = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
    r2, g2, b2 = int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16)
    return f"#{int(r1 + (r2 - r1) * t):02X}{int(g1 + (g2 - g1) * t):02X}{int(b1 + (b2 - b1) * t):02X}"


def _build_orb_glow_photo(size: int, mode: str):
    """启动时预渲染多层径向冷光晕底图（CHROMA_KEY 精确圆罩防锯齿，零每帧 GC）。"""
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageTk

        palettes = {
            "idle": ((8, 22, 42), (18, 62, 104), (44, 128, 192), (146, 224, 255), (224, 244, 255)),
            "busy": ((10, 28, 54), (24, 82, 136), (62, 160, 228), (178, 236, 255), (240, 250, 255)),
            "voice": ((8, 32, 34), (16, 86, 82), (40, 158, 146), (130, 240, 224), (220, 255, 248)),
        }
        c_outer, c_mid, c_inner, c_core, c_hot = palettes.get(mode, palettes["idle"])

        cx = cy = size / 2.0
        s = size / 246.0
        base = Image.new("RGB", (size, size), (1, 2, 3))
        glow = Image.new("RGB", (size, size), (4, 10, 20) if mode != "voice" else (4, 14, 16))
        draw = ImageDraw.Draw(glow)

        rings = (
            (84.0 * s, c_outer),
            (64.0 * s, c_mid),
            (40.0 * s, c_inner),
            (21.0 * s, c_core),
            (10.0 * s, c_hot),
        )
        for rad, col in rings:
            draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=col)

        glow = glow.filter(ImageFilter.GaussianBlur(radius=max(10, int(round(12 * s)))))

        mask = Image.new("L", (size, size), 0)
        m_draw = ImageDraw.Draw(mask)
        mask_r = 85.0 * s
        m_draw.ellipse((cx - mask_r, cy - mask_r, cx + mask_r, cy + mask_r), fill=255)

        # 防止内部暗像素恰好落到 CHROMA_KEY (1, 2, 3) 被抠穿
        px = glow.load()
        mpx = mask.load()
        for y in range(size):
            for x in range(size):
                if mpx[x, y]:
                    r, g, b = px[x, y]
                    if r <= 2 and g <= 3 and b <= 4:
                        px[x, y] = (3, 6, 12)

        base.paste(glow, (0, 0), mask)
        return ImageTk.PhotoImage(base)
    except Exception:
        return None


class _Tooltip:
    """轻量悬停提示胶囊（零外部依赖，支持置顶悬浮窗）。"""

    def __init__(self, widget: tk.Widget, text: str, delay_ms: int = 420) -> None:
        self._widget = widget
        self._text = text
        self._delay_ms = delay_ms
        self._job: str | None = None
        self._win: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _schedule(self, _e: tk.Event | None = None) -> None:
        self._cancel()
        self._job = self._widget.after(self._delay_ms, self._show)

    def _cancel(self) -> None:
        if self._job is not None:
            try:
                self._widget.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    def _show(self) -> None:
        self._job = None
        if self._win is not None or not self._widget.winfo_exists():
            return
        try:
            x = self._widget.winfo_rootx() + self._widget.winfo_width() // 2
            y = self._widget.winfo_rooty() - 28
            win = tk.Toplevel(self._widget)
            win.wm_overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg="#2A527A")
            lbl = tk.Label(
                win,
                text=self._text,
                bg="#0B1626",
                fg="#D8EEFF",
                font=("Microsoft YaHei UI", 8),
                padx=8,
                pady=3,
            )
            lbl.pack(padx=1, pady=1)
            win.update_idletasks()
            tw = win.winfo_reqwidth()
            win.wm_geometry(f"+{max(8, x - tw // 2)}+{max(8, y)}")
            self._win = win
        except Exception:
            self._hide()

    def _hide(self, _e: tk.Event | None = None) -> None:
        self._cancel()
        if self._win is not None:
            try:
                self._win.destroy()
            except Exception:
                pass
            self._win = None


def _bind_hover(
    widget: tk.Widget,
    normal_bg: str,
    hover_bg: str,
    normal_fg: str | None = None,
    hover_fg: str | None = None,
) -> None:
    def _on_enter(_e: tk.Event) -> None:
        cfg: dict[str, str] = {"bg": hover_bg}
        if hover_fg is not None:
            cfg["fg"] = hover_fg
        try:
            widget.configure(**cfg)
        except Exception:
            pass

    def _on_leave(_e: tk.Event) -> None:
        cfg: dict[str, str] = {"bg": normal_bg}
        if normal_fg is not None:
            cfg["fg"] = normal_fg
        try:
            widget.configure(**cfg)
        except Exception:
            pass

    widget.bind("<Enter>", _on_enter, add="+")
    widget.bind("<Leave>", _on_leave, add="+")


_INLINE_MD_RE = re.compile(r"(\*\*[^*\n]+?\*\*|`[^`\n]+?`)")


def _insert_markdown_text(txt_w: tk.Text, raw_text: str) -> None:
    """将轻量 Markdown（**粗体**、`行内代码`、列表点）优雅渲染进只读 Text。"""
    lines = raw_text.splitlines()
    for li, line in enumerate(lines):
        if li > 0:
            txt_w.insert("end", "\n")
        if line.startswith("- ") or line.startswith("* "):
            txt_w.insert("end", "• ", "bullet")
            line = line[2:]
        pos = 0
        for m in _INLINE_MD_RE.finditer(line):
            if m.start() > pos:
                txt_w.insert("end", line[pos:m.start()])
            tok = m.group(0)
            if tok.startswith("**") and tok.endswith("**"):
                txt_w.insert("end", tok[2:-2], "bold")
            elif tok.startswith("`") and tok.endswith("`"):
                txt_w.insert("end", f" {tok[1:-1]} ", "code")
            pos = m.end()
        if pos < len(line):
            txt_w.insert("end", line[pos:])


@dataclass
class ChatBubble:
    role: str  # "user" | "jarvis" | "error" | "thinking"
    text: str
    meta: str


class NeuralSphereModel:
    """三层 3D 体积粒子拓扑：内核高频粒子 + 中层神经网 + 外层三倾角星尘粒子环。"""

    def __init__(self, n_nodes: int = 52) -> None:
        self.nodes: list[tuple[float, float, float]] = []
        phi = math.pi * (3.0 - math.sqrt(5.0))
        for i in range(n_nodes):
            y = 1.0 - (i / float(n_nodes - 1)) * 2.0
            radius = math.sqrt(max(0.0, 1.0 - y * y))
            theta = phi * i
            self.nodes.append((math.cos(theta) * radius, y, math.sin(theta) * radius))

        self.edges: list[tuple[int, int]] = []
        for i in range(n_nodes):
            x1, y1, z1 = self.nodes[i]
            dists: list[tuple[float, int]] = []
            for j in range(i + 1, n_nodes):
                x2, y2, z2 = self.nodes[j]
                d = math.dist((x1, y1, z1), (x2, y2, z2))
                if d < 0.78:
                    dists.append((d, j))
            dists.sort()
            for _d, j in dists[:3]:
                self.edges.append((i, j))

        rng = random.Random(42)
        self.sparks: list[list[float]] = [
            [float(rng.randrange(len(self.edges))), rng.random(), rng.uniform(0.032, 0.072)]
            for _ in range(12)
        ]

        # 内核 28 颗高频环绕微粒子：[theta, radius, inc_x, inc_z, speed, size_bias]
        self.core_particles: list[list[float]] = [
            [
                rng.uniform(0.0, math.tau),
                rng.uniform(0.16, 0.34),
                rng.uniform(-1.15, 1.15),
                rng.uniform(-0.95, 0.95),
                rng.choice((-1.0, 1.0)) * rng.uniform(0.045, 0.095),
                rng.uniform(0.75, 1.35),
            ]
            for _ in range(28)
        ]

        # 外层 136 颗星尘粒子分布在 3 个倾角轨道面：[theta, radius, tilt_x, tilt_z, speed, size_bias, phase]
        self.stardust: list[list[float]] = []
        ring_specs = (
            (58, 0.42, -0.26, 1.16, 1.44, 1.0),   # 主星环
            (46, -0.56, 0.34, 1.20, 1.48, -0.82), # 反向副星环
            (32, 1.08, 0.16, 1.22, 1.46, 0.65),   # 高倾角极轨环
        )
        for count, tx, tz, r_min, r_max, dir_mul in ring_specs:
            for _ in range(count):
                self.stardust.append([
                    rng.uniform(0.0, math.tau),
                    rng.uniform(r_min, r_max),
                    tx + rng.uniform(-0.08, 0.08),
                    tz + rng.uniform(-0.08, 0.08),
                    dir_mul * rng.uniform(0.008, 0.019),
                    rng.uniform(0.7, 1.55),
                    rng.uniform(0.0, math.tau),
                ])

    def project(
        self,
        angle_y: float,
        angle_x: float,
        cx: float,
        cy: float,
        scale: float,
    ) -> list[tuple[float, float, float]]:
        cos_y, sin_y = math.cos(angle_y), math.sin(angle_y)
        cos_x, sin_x = math.cos(angle_x), math.sin(angle_x)
        projected: list[tuple[float, float, float]] = []
        for x, y, z in self.nodes:
            x1 = x * cos_y + z * sin_y
            z1 = -x * sin_y + z * cos_y
            y2 = y * cos_x - z1 * sin_x
            z2 = y * sin_x + z1 * cos_x
            persp = 2.6 / (2.6 - z2 * 0.72)
            px = cx + x1 * scale * persp
            py = cy + y2 * scale * persp
            projected.append((px, py, z2))
        return projected

    def project_core(
        self,
        angle_y: float,
        angle_x: float,
        cx: float,
        cy: float,
        scale: float,
    ) -> list[tuple[float, float, float, float]]:
        cos_y, sin_y = math.cos(angle_y * 0.6), math.sin(angle_y * 0.6)
        cos_x, sin_x = math.cos(angle_x), math.sin(angle_x)
        out: list[tuple[float, float, float, float]] = []
        for theta, rad, ix, iz, _spd, sb in self.core_particles:
            lx = math.cos(theta) * rad
            lz = math.sin(theta) * rad
            ly = 0.0
            cix, six = math.cos(ix), math.sin(ix)
            y_r = ly * cix - lz * six
            z_r = ly * six + lz * cix
            ciz, siz = math.cos(iz), math.sin(iz)
            x_r = lx * ciz - y_r * siz
            y_r2 = lx * siz + y_r * ciz
            x1 = x_r * cos_y + z_r * sin_y
            z1 = -x_r * sin_y + z_r * cos_y
            y2 = y_r2 * cos_x - z1 * sin_x
            z2 = y_r2 * sin_x + z1 * cos_x
            persp = 2.6 / (2.6 - z2 * 0.72)
            out.append((cx + x1 * scale * persp, cy + y2 * scale * persp, z2, sb))
        return out

    def project_stardust(
        self,
        angle_y: float,
        angle_x: float,
        cx: float,
        cy: float,
        scale: float,
        tightness: float = 1.0,
    ) -> tuple[list[tuple[float, float, float, float, float]], list[tuple[float, float, float, float, float]]]:
        cos_y, sin_y = math.cos(angle_y * 0.35), math.sin(angle_y * 0.35)
        cos_x, sin_x = math.cos(angle_x * 0.65), math.sin(angle_x * 0.65)
        back: list[tuple[float, float, float, float, float]] = []
        front: list[tuple[float, float, float, float, float]] = []
        for theta, rad, tx, tz, _spd, sb, phase in self.stardust:
            r_eff = rad * tightness
            lx = math.cos(theta) * r_eff
            lz = math.sin(theta) * r_eff
            ly = 0.0
            ctx, stx = math.cos(tx), math.sin(tx)
            y_r = ly * ctx - lz * stx
            z_r = ly * stx + lz * ctx
            ctz, stz = math.cos(tz), math.sin(tz)
            x_r = lx * ctz - y_r * stz
            y_r2 = lx * stz + y_r * ctz
            x1 = x_r * cos_y + z_r * sin_y
            z1 = -x_r * sin_y + z_r * cos_y
            y2 = y_r2 * cos_x - z1 * sin_x
            z2 = y_r2 * sin_x + z1 * cos_x
            persp = 2.8 / (2.8 - z2 * 0.58)
            item = (cx + x1 * scale * persp, cy + y2 * scale * persp, z2, sb, phase)
            if z2 < 0.0:
                back.append(item)
            else:
                front.append(item)
        return back, front

    def step_sparks(self, speed_mult: float = 1.0) -> None:
        n_edges = len(self.edges)
        if not n_edges:
            return
        for sp in self.sparks:
            sp[1] += sp[2] * speed_mult
            if sp[1] >= 1.0:
                sp[1] -= 1.0
                sp[0] = float((int(sp[0]) + random.randint(1, 7)) % n_edges)

    def step_all(self, spark_mult: float = 1.0, core_mult: float = 1.0, dust_mult: float = 1.0) -> None:
        self.step_sparks(speed_mult=spark_mult)
        for cp in self.core_particles:
            cp[0] = (cp[0] + cp[4] * core_mult) % math.tau
        for sd in self.stardust:
            sd[0] = (sd[0] + sd[4] * dust_mult) % math.tau


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_byte),
        ("BlendFlags", ctypes.c_byte),
        ("SourceConstantAlpha", ctypes.c_byte),
        ("AlphaFormat", ctypes.c_byte),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


_WIN32_READY = False
_USER32 = ctypes.windll.user32
_GDI32 = ctypes.windll.gdi32
_SHELL32 = ctypes.windll.shell32
_KERNEL32 = ctypes.windll.kernel32


def _ensure_win32_sigs() -> None:
    global _WIN32_READY
    if _WIN32_READY:
        return
    _USER32.GetDC.argtypes = [ctypes.c_void_p]
    _USER32.GetDC.restype = ctypes.c_void_p
    _USER32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _USER32.ReleaseDC.restype = ctypes.c_int
    _USER32.GetParent.argtypes = [ctypes.c_void_p]
    _USER32.GetParent.restype = ctypes.c_void_p
    _USER32.GetAncestor.argtypes = [ctypes.c_void_p, wintypes.UINT]
    _USER32.GetAncestor.restype = ctypes.c_void_p
    _USER32.GetForegroundWindow.restype = ctypes.c_void_p
    _USER32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _USER32.GetWindowLongW.restype = ctypes.c_long
    _USER32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
    _USER32.SetWindowLongW.restype = ctypes.c_long
    _USER32.SetWindowPos.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _USER32.SetWindowPos.restype = wintypes.BOOL
    _USER32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _USER32.ShowWindow.restype = wintypes.BOOL
    _USER32.IsIconic.argtypes = [ctypes.c_void_p]
    _USER32.IsIconic.restype = wintypes.BOOL
    _USER32.UpdateLayeredWindow.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(_POINT),
        ctypes.POINTER(_SIZE),
        ctypes.c_void_p,
        ctypes.POINTER(_POINT),
        wintypes.DWORD,
        ctypes.POINTER(_BLENDFUNCTION),
        wintypes.DWORD,
    ]
    _USER32.UpdateLayeredWindow.restype = wintypes.BOOL
    _GDI32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _GDI32.CreateCompatibleDC.restype = ctypes.c_void_p
    _GDI32.CreateDIBSection.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _GDI32.CreateDIBSection.restype = ctypes.c_void_p
    _GDI32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _GDI32.SelectObject.restype = ctypes.c_void_p
    _GDI32.DeleteObject.argtypes = [ctypes.c_void_p]
    _GDI32.DeleteObject.restype = wintypes.BOOL
    _GDI32.DeleteDC.argtypes = [ctypes.c_void_p]
    _GDI32.DeleteDC.restype = wintypes.BOOL
    _WIN32_READY = True


def _setup_taskbar_window(hwnd: int) -> None:
    """为指定顶层 HWND 清除 Owner 并强制注册 Windows 任务栏应用占位与系统右键菜单。"""
    if not hwnd or sys.platform != "win32":
        return
    try:
        _ensure_win32_sigs()
        gwl_style = -16
        gwl_exstyle = -20
        gwlp_hwndparent = -8
        ws_minimizebox = 0x00020000
        ws_sysmenu = 0x00080000
        ws_ex_toolwindow = 0x00000080
        ws_ex_appwindow = 0x00040000
        if hasattr(_USER32, "SetWindowLongPtrW"):
            _USER32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            _USER32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
            _USER32.SetWindowLongPtrW(hwnd, gwlp_hwndparent, 0)
        else:
            _USER32.SetWindowLongW(hwnd, gwlp_hwndparent, 0)
        style = _USER32.GetWindowLongW(hwnd, gwl_style)
        _USER32.SetWindowLongW(hwnd, gwl_style, style | ws_minimizebox | ws_sysmenu)
        ex = _USER32.GetWindowLongW(hwnd, gwl_exstyle)
        _USER32.SetWindowLongW(hwnd, gwl_exstyle, (ex & ~ws_ex_toolwindow) | ws_ex_appwindow)
        _USER32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
    except Exception:
        pass


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class _Win32TrayIcon:
    """纯 ctypes 系统托盘常驻图标（左键唤起/隐藏，右键打开操作菜单），0 额外依赖。"""

    def __init__(
        self,
        *,
        ico_path: Path,
        tooltip: str = "Jarvis OS · 在线",
        on_toggle=None,
        on_cockpit=None,
        on_blackbox=None,
        on_reset=None,
        on_quit=None,
        on_switch_lang=None,
    ) -> None:
        self._ico_path = ico_path
        self._tooltip = tooltip[:120]
        self._callbacks = {
            1001: on_toggle,
            1002: on_cockpit,
            1003: on_blackbox,
            1004: on_reset,
            1005: on_quit,
            1006: on_switch_lang,
        }
        self._hwnd: int | None = None
        self._nid: _NOTIFYICONDATAW | None = None
        self._hicon = None
        self._wndproc_ref = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="JarvisTrayIcon", daemon=True)
        self._thread.start()

    def set_tooltip(self, text: str) -> None:
        """热更新托盘提示文案（NIM_MODIFY），语言切换后即时生效。"""
        self._tooltip = (text or "")[:120]
        nid = self._nid
        if nid is None or sys.platform != "win32":
            return
        try:
            nid.szTip = self._tooltip
            _SHELL32.Shell_NotifyIconW(0x01, ctypes.byref(nid))  # NIM_MODIFY
        except Exception:
            pass

    def stop(self) -> None:
        self._stop.set()
        hwnd = self._hwnd
        if hwnd and sys.platform == "win32":
            try:
                _USER32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass

    def _show_menu(self, hwnd: int) -> None:
        hmenu = _USER32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            mf_string = 0x0000
            mf_sep = 0x0800
            # 每次右键都实时读取当前语言，实现免重启热切换
            for cmd_id, label in build_tray_menu_items(get_lang()):
                if cmd_id == 0:
                    _USER32.AppendMenuW(hmenu, mf_sep, 0, None)
                else:
                    _USER32.AppendMenuW(hmenu, mf_string, cmd_id, label)
            pt = _POINT()
            _USER32.GetCursorPos(ctypes.byref(pt))
            _USER32.SetForegroundWindow(hwnd)
            cmd = _USER32.TrackPopupMenu(hmenu, 0x0100 | 0x0002, pt.x, pt.y, 0, hwnd, None)
            _USER32.PostMessageW(hwnd, 0x0000, 0, 0)
            cb = self._callbacks.get(int(cmd))
            if cb is not None:
                cb()
        finally:
            _USER32.DestroyMenu(hmenu)

    def _run(self) -> None:
        wm_tray = 0x0400 + 20
        wm_destroy = 0x0002
        wm_close = 0x0010
        wm_lbuttonup = 0x0202
        wm_rbuttonup = 0x0205
        wm_contextmenu = 0x007B

        wndproc_t = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        class _WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", wndproc_t),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        _USER32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        _USER32.DefWindowProcW.restype = ctypes.c_ssize_t
        _USER32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
        _USER32.RegisterClassW.restype = wintypes.ATOM
        _USER32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
        ]
        _USER32.CreateWindowExW.restype = wintypes.HWND
        _USER32.DestroyWindow.argtypes = [wintypes.HWND]
        _USER32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        _USER32.PostQuitMessage.argtypes = [ctypes.c_int]
        _USER32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        _USER32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        _USER32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        _USER32.CreatePopupMenu.restype = wintypes.HMENU
        _USER32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        _USER32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
        _USER32.DestroyMenu.argtypes = [wintypes.HMENU]
        _USER32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        _USER32.SetForegroundWindow.argtypes = [wintypes.HWND]
        _USER32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        _USER32.LoadImageW.restype = wintypes.HICON
        _USER32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        _USER32.LoadIconW.restype = wintypes.HICON
        _USER32.DestroyIcon.argtypes = [wintypes.HICON]
        _USER32.DestroyIcon.restype = wintypes.BOOL
        _USER32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        _USER32.RegisterWindowMessageW.restype = wintypes.UINT
        _SHELL32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        _SHELL32.Shell_NotifyIconW.restype = wintypes.BOOL
        _KERNEL32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        _KERNEL32.GetModuleHandleW.restype = wintypes.HMODULE

        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        try:
            wm_taskbar_created = _USER32.RegisterWindowMessageW("TaskbarCreated")

            def _wndproc(hwnd, msg, wparam, lparam):
                try:
                    if msg == wm_tray:
                        ev = int(lparam) & 0xFFFF
                        if ev == wm_lbuttonup:
                            cb = self._callbacks.get(1001)
                            if cb is not None:
                                cb()
                            return 0
                        if ev in (wm_rbuttonup, wm_contextmenu):
                            self._show_menu(hwnd)
                            return 0
                    elif wm_taskbar_created and msg == wm_taskbar_created:
                        if self._nid is not None:
                            _SHELL32.Shell_NotifyIconW(0x00, ctypes.byref(self._nid))
                        return 0
                    elif msg == wm_close:
                        _USER32.DestroyWindow(hwnd)
                        return 0
                    elif msg == wm_destroy:
                        if self._nid is not None:
                            _SHELL32.Shell_NotifyIconW(0x02, ctypes.byref(self._nid))  # NIM_DELETE
                        _USER32.PostQuitMessage(0)
                        return 0
                except Exception:
                    return 0
                return _USER32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc_ref = wndproc_t(_wndproc)
            hinst = _KERNEL32.GetModuleHandleW(None)
            cls_name = f"JarvisOSTrayCls_{os.getpid()}_{id(self)}"
            wc = _WNDCLASSW()
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            _USER32.RegisterClassW(ctypes.byref(wc))

            hwnd = _USER32.CreateWindowExW(0, cls_name, "JarvisTrayMsg", 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                return
            self._hwnd = hwnd

            hicon = None
            custom_ico = False
            if self._ico_path.exists():
                hicon = _USER32.LoadImageW(None, str(self._ico_path), 1, 16, 16, 0x0010)
                custom_ico = bool(hicon)
            if not hicon:
                hicon = _USER32.LoadIconW(None, ctypes.c_void_p(32512))
            self._hicon = hicon

            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = 0x01 | 0x02 | 0x04  # NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = wm_tray
            nid.hIcon = hicon
            nid.szTip = self._tooltip
            self._nid = nid
            added = bool(_SHELL32.Shell_NotifyIconW(0x00, ctypes.byref(nid)))  # NIM_ADD
            if not added:
                _USER32.DestroyWindow(hwnd)
                return

            msg = wintypes.MSG()
            while not self._stop.is_set():
                ret = _USER32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                _USER32.TranslateMessage(ctypes.byref(msg))
                _USER32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._nid is not None:
                try:
                    _SHELL32.Shell_NotifyIconW(0x02, ctypes.byref(self._nid))
                except Exception:
                    pass
            if self._hicon and "custom_ico" in locals() and custom_ico:
                try:
                    _USER32.DestroyIcon(self._hicon)
                except Exception:
                    pass
            self._hwnd = None
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def _make_gaussian_kernel(radius: int, sigma: float):
    import numpy as np

    ax = np.arange(-radius, radius + 1, dtype=np.float32)
    ky, kx = np.meshgrid(ax, ax, indexing="ij")
    kern = np.exp(-(kx * kx + ky * ky) / (2.0 * sigma * sigma)).astype(np.float32)
    return dx_dy_kern(kx, ky, kern)


def dx_dy_kern(kx, ky, kern):
    import numpy as np

    return (
        kx.astype(np.int32).ravel(),
        ky.astype(np.int32).ravel(),
        kern.ravel(),
    )


class _LayeredParticleOrb:
    """真透明 Win32 UpdateLayeredWindow 粒子星核渲染引擎（内部半分辨率双线性超采 + 零 Tk 重绘闪烁）."""

    def __init__(
        self,
        parent_root: tk.Tk,
        size: int,
        on_drag_start,
        on_drag_move,
        on_drag_end,
        on_right_click,
        on_escape,
        on_double_click=None,  # Compatibility with older keyword callers.
    ) -> None:
        import numpy as np  # noqa: F401
        from PIL import Image, ImageDraw  # noqa: F401

        _ensure_win32_sigs()
        self.size = int(size)
        self._rsize = self.size
        self._parent = parent_root
        self._on_drag_start = on_drag_start
        self._on_drag_move = on_drag_move
        self._on_drag_end = on_drag_end

        self._top = tk.Toplevel(parent_root)
        self._top.overrideredirect(True)
        self._top.attributes("-topmost", True)
        self._top.geometry(f"{self.size}x{self.size}+0+0")
        self._top.withdraw()
        self._top.update_idletasks()

        self._hwnd = _USER32.GetParent(self._top.winfo_id()) or self._top.winfo_id()
        gwl_exstyle = -20
        ws_ex_layered = 0x00080000
        ws_ex_toolwindow = 0x00000080
        style = _USER32.GetWindowLongW(self._hwnd, gwl_exstyle)
        _USER32.SetWindowLongW(self._hwnd, gwl_exstyle, style | ws_ex_layered | ws_ex_toolwindow)

        self._top.bind("<ButtonPress-1>", self._handle_press)
        self._top.bind("<B1-Motion>", self._handle_motion_drag)
        self._top.bind("<ButtonRelease-1>", self._handle_release)
        self._top.bind("<ButtonPress-3>", lambda _e: on_right_click())
        self._top.bind("<Motion>", self._handle_hover)
        self._top.bind("<Leave>", self._handle_leave)
        self._top.bind("<Escape>", lambda _e: on_escape())

        self.pointer_active = False
        self.pointer_x = -9999.0
        self.pointer_y = -9999.0
        self.pointer_nx = 0.0
        self.pointer_ny = 0.0
        self._para_x = 0.0
        self._para_y = 0.0
        self._screen_x = 0
        self._screen_y = 0
        self._shown = False

        # 按需分配的缓冲与 GDI 句柄（隐藏即释放）
        self._buf = None
        self._bg_cached = None
        self._bg_cache_key: tuple[int, bool] | None = None
        self._out_bgra = None
        self._tmp_a = None
        self._tmp_m = None
        self._base_glow = None
        self._core_bloom = None
        self._hit_alpha = None
        self._kerns = None
        self._wire_img = None
        self._wire_draw = None
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_bmp = None
        self._bits = None

        self._init_topology()

    def _init_topology(self) -> None:
        import numpy as np

        rng = np.random.default_rng(1337)

        # 1. 内核 90 颗高频聚能粒子
        n_core = 90
        self._core_theta = rng.uniform(0.0, math.tau, n_core).astype(np.float32)
        self._core_r = rng.uniform(0.14, 0.30, n_core).astype(np.float32)
        self._core_ix = rng.uniform(-1.1, 1.1, n_core).astype(np.float32)
        self._core_iz = rng.uniform(-1.0, 1.0, n_core).astype(np.float32)
        self._core_spd = (rng.choice([-1.0, 1.0], n_core) * rng.uniform(0.015, 0.028, n_core)).astype(np.float32)
        self._core_sz = rng.uniform(0.85, 1.45, n_core).astype(np.float32)
        self._core_ox = np.zeros(n_core, dtype=np.float32)
        self._core_oy = np.zeros(n_core, dtype=np.float32)

        # 2. 中层 120 颗斐波那契球面神经网 + 近邻边 + 10 道突触脉冲火花
        n_net = 120
        phi = math.pi * (3.0 - math.sqrt(5.0))
        idx = np.arange(n_net, dtype=np.float32)
        ny = 1.0 - (idx / float(n_net - 1)) * 2.0
        nr = np.sqrt(np.maximum(0.0, 1.0 - ny * ny))
        nth = phi * idx
        self._net_xyz = np.stack([np.cos(nth) * nr, ny, np.sin(nth) * nr], axis=1).astype(np.float32)
        self._net_ox = np.zeros(n_net, dtype=np.float32)
        self._net_oy = np.zeros(n_net, dtype=np.float32)

        edges: list[tuple[int, int]] = []
        for i in range(n_net):
            ax, ay, az = self._net_xyz[i]
            near: list[tuple[float, int]] = []
            for j in range(i + 1, n_net):
                bx, by, bz = self._net_xyz[j]
                d = math.sqrt((ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2)
                if d < 0.48:
                    near.append((d, j))
            near.sort()
            for _d, j in near[:2]:
                edges.append((i, j))
        self._edge_a = np.array([e[0] for e in edges], dtype=np.int32)
        self._edge_b = np.array([e[1] for e in edges], dtype=np.int32)

        py_rng = random.Random(42)
        self._sparks: list[list[float]] = [
            [float(py_rng.randrange(len(edges))), py_rng.random(), py_rng.uniform(0.032, 0.068)]
            for _ in range(10)
        ]

        # 3. 外层 270 颗三倾角星尘粒子环
        rings = (
            (120, 0.42, -0.26, 1.14, 1.54, 1.0),
            (90, -0.58, 0.34, 1.20, 1.58, -0.82),
            (60, 1.05, 0.16, 1.22, 1.56, 0.64),
        )
        thetas, rs, txs, tzs, spds, szs, phases = [], [], [], [], [], [], []
        for cnt, tx, tz, r_min, r_max, dmul in rings:
            thetas.append(rng.uniform(0.0, math.tau, cnt))
            rs.append(rng.uniform(r_min, r_max, cnt))
            txs.append(tx + rng.uniform(-0.07, 0.07, cnt))
            tzs.append(tz + rng.uniform(-0.07, 0.07, cnt))
            spds.append(dmul * rng.uniform(0.0045, 0.0095, cnt))
            szs.append(rng.uniform(0.75, 1.45, cnt))
            phases.append(rng.uniform(0.0, math.tau, cnt))
        n_dust = 270
        self._dust_theta = np.concatenate(thetas).astype(np.float32)
        self._dust_r = np.concatenate(rs).astype(np.float32)
        self._dust_tx = np.concatenate(txs).astype(np.float32)
        self._dust_tz = np.concatenate(tzs).astype(np.float32)
        self._dust_spd = np.concatenate(spds).astype(np.float32)
        self._dust_sz = np.concatenate(szs).astype(np.float32)
        self._dust_phase = np.concatenate(phases).astype(np.float32)
        self._dust_ox = np.zeros(n_dust, dtype=np.float32)
        self._dust_oy = np.zeros(n_dust, dtype=np.float32)

    def _ensure_buffers(self) -> None:
        if self._buf is not None and self._hdc_mem is not None:
            return
        import numpy as np
        from PIL import Image, ImageDraw

        s = self.size
        self._buf = np.zeros((s, s, 4), dtype=np.float32)
        self._bg_cached = np.zeros((s, s, 4), dtype=np.float32)
        self._bg_cache_key = None
        self._out_bgra = np.zeros((s, s, 4), dtype=np.uint8)
        self._tmp_a = np.zeros((s, s), dtype=np.float32)
        self._tmp_m = np.zeros((s, s), dtype=np.float32)

        yy, xx = np.mgrid[0:s, 0:s].astype(np.float32)
        cx = cy = s * 0.5
        dist = np.hypot(xx - cx, yy - cy)
        scale_r = s * 0.255
        self._base_glow = np.exp(-((dist / (scale_r * 1.15)) ** 2)).astype(np.float32)
        self._core_bloom = np.exp(-((dist / (scale_r * 0.42)) ** 2)).astype(np.float32)
        self._hit_alpha = np.where(dist <= s * 0.44, np.float32(8 / 255), np.float32(0.0))

        self._kerns = (
            _make_gaussian_kernel(1, 0.80),  # 3x3 锐利细星尘
            _make_gaussian_kernel(2, 1.12),  # 5x5 清晰主粒子
            _make_gaussian_kernel(3, 1.50),  # 7x7 高亮火花
        )
        self._wire_img = Image.new("L", (s, s), 0)
        self._wire_draw = ImageDraw.Draw(self._wire_img)

        self._hdc_screen = _USER32.GetDC(0)
        self._hdc_mem = _GDI32.CreateCompatibleDC(self._hdc_screen)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = s
        bmi.bmiHeader.biHeight = -s
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        bits = ctypes.c_void_p()
        self._hbmp = _GDI32.CreateDIBSection(self._hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        self._bits = bits
        self._old_bmp = _GDI32.SelectObject(self._hdc_mem, self._hbmp)

    def release_buffers(self) -> None:
        if self._hdc_mem is not None:
            try:
                if self._old_bmp is not None:
                    _GDI32.SelectObject(self._hdc_mem, self._old_bmp)
                if self._hbmp is not None:
                    _GDI32.DeleteObject(self._hbmp)
                _GDI32.DeleteDC(self._hdc_mem)
            except Exception:
                pass
        if self._hdc_screen is not None:
            try:
                _USER32.ReleaseDC(0, self._hdc_screen)
            except Exception:
                pass
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_bmp = None
        self._bits = None
        self._buf = None
        self._bg_cached = None
        self._bg_cache_key = None
        self._out_bgra = None
        self._tmp_a = None
        self._tmp_m = None
        self._base_glow = None
        self._core_bloom = None
        self._hit_alpha = None
        self._kerns = None
        self._wire_img = None
        self._wire_draw = None

    def _handle_press(self, event: tk.Event) -> None:
        self._on_drag_start(event)

    def _handle_motion_drag(self, event: tk.Event) -> None:
        self._on_drag_move(event)

    def _handle_release(self, _event: tk.Event) -> None:
        self._on_drag_end()

    def _handle_hover(self, event: tk.Event) -> None:
        self.pointer_x = float(event.x)
        self.pointer_y = float(event.y)
        half = self.size * 0.5
        self.pointer_nx = max(-1.0, min(1.0, (event.x - half) / half))
        self.pointer_ny = max(-1.0, min(1.0, (event.y - half) / half))
        self.pointer_active = True

    def _handle_leave(self, _event: tk.Event) -> None:
        self.pointer_active = False
        self.pointer_nx = 0.0
        self.pointer_ny = 0.0

    def show(self, x: int, y: int) -> None:
        self._ensure_buffers()
        self._screen_x = int(x)
        self._screen_y = int(y)
        if self._hwnd:
            gwl_exstyle = -20
            ws_ex_layered = 0x00080000
            ws_ex_toolwindow = 0x00000080
            style = _USER32.GetWindowLongW(self._hwnd, gwl_exstyle)
            if (style & (ws_ex_layered | ws_ex_toolwindow)) != (ws_ex_layered | ws_ex_toolwindow):
                _USER32.SetWindowLongW(self._hwnd, gwl_exstyle, style | ws_ex_layered | ws_ex_toolwindow)
            # 先将透明 DIB 贴入分层窗再 deiconify，防止从后台恢复时闪现 Tk 空白底框
            ctypes.memmove(self._bits, self._out_bgra.ctypes.data, self._out_bgra.nbytes)
            pt_dst = _POINT(self._screen_x, self._screen_y)
            pt_src = _POINT(0, 0)
            sz = _SIZE(self.size, self.size)
            bf = _BLENDFUNCTION(0, 0, 255, 1)
            _USER32.UpdateLayeredWindow(
                self._hwnd,
                self._hdc_screen,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                self._hdc_mem,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(bf),
                2,
            )
        self._top.geometry(f"{self.size}x{self.size}+{self._screen_x}+{self._screen_y}")
        self._top.deiconify()
        self._shown = True
        self._top.lift()
        self._top.attributes("-topmost", True)

    def set_position(self, x: int, y: int) -> None:
        ix, iy = int(x), int(y)
        if ix == self._screen_x and iy == self._screen_y:
            return
        self._screen_x = ix
        self._screen_y = iy
        if self._shown and self._hwnd:
            # 仅移动分层窗口位置，绝不调用 Tk geometry() 以免每帧触发重绘闪烁
            _USER32.SetWindowPos(self._hwnd, None, ix, iy, 0, 0, 0x0001 | 0x0004 | 0x0010)

    def lift(self) -> None:
        if self._shown:
            self._top.lift()
            self._top.attributes("-topmost", True)

    def hide_and_release(self) -> None:
        self._shown = False
        self.pointer_active = False
        self.pointer_nx = 0.0
        self.pointer_ny = 0.0
        try:
            self._top.withdraw()
        except Exception:
            pass
        self.release_buffers()

    def destroy(self) -> None:
        self.release_buffers()
        try:
            self._top.destroy()
        except Exception:
            pass

    @staticmethod
    def _proj_vec(x, y, z, ay: float, ax: float, cx: float, cy: float, scale: float):
        import numpy as np

        cyv, syv = math.cos(ay), math.sin(ay)
        cxv, sxv = math.cos(ax), math.sin(ax)
        x1 = x * cyv + z * syv
        z1 = -x * syv + z * cyv
        y2 = y * cxv - z1 * sxv
        z2 = y * sxv + z1 * cxv
        persp = 2.9 / (2.9 - z2 * 0.62)
        return (
            (cx + x1 * scale * persp).astype(np.float32),
            (cy + y2 * scale * persp).astype(np.float32),
            z2.astype(np.float32),
        )

    def _apply_repel_vec(self, px, py, ox, oy):
        import numpy as np

        if self.pointer_active:
            dx = px - self.pointer_x
            dy = py - self.pointer_y
            dist = np.hypot(dx, dy)
            hit = (dist > 1.0) & (dist < 88.0)
            if np.any(hit):
                force = (1.0 - dist[hit] / 88.0) * 15.0
                ox[hit] += ((dx[hit] / dist[hit]) * force - ox[hit]) * 0.24
                oy[hit] += ((dy[hit] / dist[hit]) * force - oy[hit]) * 0.24
            miss = ~hit
            if np.any(miss):
                ox[miss] *= 0.86
                oy[miss] *= 0.86
        else:
            ox *= 0.86
            oy *= 0.86
        return px + ox, py + oy

    def _splat(self, buf, px, py, bgr_a, kern_idx: int) -> None:
        import numpy as np

        dx, dy, kflat = self._kerns[kern_idx]
        s = self._rsize
        pad = 3 if kern_idx == 2 else (2 if kern_idx == 1 else 1)
        xi = np.rint(px).astype(np.int32)
        yi = np.rint(py).astype(np.int32)
        ok = (xi >= pad) & (xi < s - pad) & (yi >= pad) & (yi < s - pad)
        if not np.any(ok):
            return
        xs = xi[ok, None] + dx[None, :]
        ys = yi[ok, None] + dy[None, :]
        w = bgr_a[ok, None, :] * kflat[None, :, None]
        np.add.at(buf, (ys.ravel(), xs.ravel()), w.reshape(-1, 4))

    def step_particles(self, active: bool) -> None:
        sp_m = 2.1 if active else 0.9
        n_edges = len(self._edge_a)
        if n_edges:
            for sp in self._sparks:
                sp[1] += sp[2] * sp_m
                if sp[1] >= 1.0:
                    sp[1] -= 1.0
                    sp[0] = float((int(sp[0]) + random.randint(1, 9)) % n_edges)
        cm = 1.85 if active else 0.85
        dm = 1.65 if active else 0.85
        self._core_theta = (self._core_theta + self._core_spd * cm) % math.tau
        self._dust_theta = (self._dust_theta + self._dust_spd * dm) % math.tau

    def render_and_blit(
        self,
        angle_y: float,
        angle_x: float,
        pulse_phase: float,
        busy: bool,
        voice_blend: float,
        tightness: float,
    ) -> None:
        import numpy as np

        self._ensure_buffers()
        buf = self._buf
        s = self.size
        cx = cy = s * 0.5

        self._para_x += (self.pointer_nx * 0.24 - self._para_x) * 0.10
        self._para_y += (self.pointer_ny * 0.18 - self._para_y) * 0.10
        ay = angle_y + self._para_x
        ax = angle_x + self._para_y
        vb = max(0.0, min(1.0, voice_blend))

        # 主色调（BGR 空间：冰蓝系 <-> 语音青绿系）
        c_mid = np.array([0.96 * (1 - vb) + 0.80 * vb, 0.72 * (1 - vb) + 0.90 * vb, 0.22 * (1 - vb) + 0.34 * vb], dtype=np.float32)
        c_hot = np.array([1.0, 0.95 + 0.04 * vb, 0.86 + 0.08 * vb], dtype=np.float32)
        c_deep = np.array([0.58 * (1 - vb) + 0.52 * vb, 0.34 * (1 - vb) + 0.54 * vb, 0.08 * (1 - vb) + 0.14 * vb], dtype=np.float32)

        breath = 1.0 + math.sin(pulse_phase * 1.15) * (0.085 if busy else 0.04)
        scale = s * 0.245 * (0.93 + 0.07 * tightness) * breath

        # 1. 径向冷光雾底晕（缓存计算结果，每帧零浮点乘法仅 O(1) memcpy）
        cache_key = (int(round(vb * 20.0)), bool(busy))
        if self._bg_cache_key != cache_key:
            glow_boost = 1.25 if busy else 1.0
            bg = self._bg_cached
            bg.fill(0.0)
            np.multiply(self._base_glow[..., None], c_mid * (0.28 * glow_boost), out=bg[..., :3])
            bg[..., :3] += self._core_bloom[..., None] * (c_hot * (0.34 * glow_boost))
            np.multiply(self._base_glow, 0.34 * glow_boost, out=bg[..., 3])
            bg[..., 3] += self._core_bloom * 0.42
            # Premultiplied BGRA backing for the continuous #060B14 hit disc.
            extra_alpha = self._hit_alpha * (1.0 - np.clip(bg[..., 3], 0.0, 1.0))
            bg[..., :3] += extra_alpha[..., None] * np.array([20, 11, 6], dtype=np.float32) / 255.0
            bg[..., 3] += extra_alpha
            self._bg_cache_key = cache_key
        np.copyto(buf, self._bg_cached)

        # 2. 投影中层神经网节点 + 排斥波动
        nx, ny, nz = self._proj_vec(self._net_xyz[:, 0], self._net_xyz[:, 1], self._net_xyz[:, 2], ay, ax, cx, cy, scale * 0.88)
        nx, ny = self._apply_repel_vec(nx, ny, self._net_ox, self._net_oy)

        # 原生 1:1 分辨率绘制 1px 清晰神经连线、外全息细弧与脉冲波（仅叠加非零稀疏像素）
        wimg = self._wire_img
        wdraw = self._wire_draw
        wimg.paste(0, (0, 0, s, s))

        ea, eb = self._edge_a, self._edge_b
        mz_edges = 0.5 * (nz[ea] + nz[eb])
        nx_l = nx.tolist()
        ny_l = ny.tolist()
        alphas_l = np.clip(22.0 + (mz_edges + 1.0) * 34.0, 12.0, 95.0).astype(np.int32).tolist()
        for k_idx, (ia, ib) in enumerate(zip(ea.tolist(), eb.tolist())):
            wdraw.line((nx_l[ia], ny_l[ia], nx_l[ib], ny_l[ib]), fill=alphas_l[k_idx], width=1)

        # 外全息极细旋转弧
        deg1 = (math.degrees(ay) * 1.15) % 360
        deg2 = (-math.degrees(ay) * 1.65) % 360
        ro1 = scale * 1.17
        ro2 = scale * 1.05
        wdraw.arc((cx - ro1, cy - ro1, cx + ro1, cy + ro1), start=deg1, end=deg1 + 92, fill=76, width=1)
        wdraw.arc((cx - ro1, cy - ro1, cx + ro1, cy + ro1), start=deg1 + 165, end=deg1 + 245, fill=54, width=1)
        wdraw.arc((cx - ro2, cy - ro2, cx + ro2, cy + ro2), start=deg2, end=deg2 + 120, fill=68, width=1)

        if busy or vb > 0.15:
            for off in (0.0, 0.5):
                prog = (pulse_phase * 0.48 + off) % 1.0
                wr = scale * (0.98 + prog * 0.52)
                wa = int(max(0, (1.0 - prog) * 72))
                wdraw.ellipse((cx - wr, cy - wr, cx + wr, cy + wr), outline=wa, width=1)

        w_u8 = np.frombuffer(wimg.tobytes(), dtype=np.uint8).reshape(s, s)
        nz_y, nz_x = np.nonzero(w_u8)
        if nz_y.size:
            wv = w_u8[nz_y, nz_x].astype(np.float32) * (1.0 / 255.0)
            buf[nz_y, nz_x, 0] += wv * c_mid[0]
            buf[nz_y, nz_x, 1] += wv * c_mid[1]
            buf[nz_y, nz_x, 2] += wv * c_mid[2]
            buf[nz_y, nz_x, 3] += wv * 0.85

        # 3. 贴入中层神经网粒子（区分前/后景尺寸与冰蓝→青白渐变）
        net_z = np.clip((nz + 1.0) * 0.5, 0.0, 1.0)
        net_col = np.empty((len(nx), 4), dtype=np.float32)
        net_col[:, :3] = c_deep[None, :] * (1.0 - net_z[:, None]) + c_hot[None, :] * net_z[:, None]
        net_col[:, 3] = 0.20 + net_z * 0.72
        back_m = net_z < 0.62
        front_m = ~back_m
        if np.any(back_m):
            self._splat(buf, nx[back_m], ny[back_m], net_col[back_m] * 0.75, 0)
        if np.any(front_m):
            self._splat(buf, nx[front_m], ny[front_m], net_col[front_m] * 1.10, 1)

        # 4. 贴入 10 道突触火花（思考态加亮）
        sp_px, sp_py, sp_col = [], [], []
        for edge_idx_f, prog, _spd in self._sparks:
            ei = int(edge_idx_f)
            ia, ib = int(ea[ei]), int(eb[ei])
            sx = float(nx[ia] + (nx[ib] - nx[ia]) * prog)
            sy = float(ny[ia] + (ny[ib] - ny[ia]) * prog)
            sp_px.append(sx)
            sp_py.append(sy)
            sp_col.append((c_hot[0], c_hot[1], c_hot[2], 1.15 if busy else 0.82))
        if sp_px:
            self._splat(buf, np.array(sp_px, dtype=np.float32), np.array(sp_py, dtype=np.float32), np.array(sp_col, dtype=np.float32), 2 if busy else 1)

        # 5. 内核 110 颗高频聚能粒子
        cix, six = np.cos(self._core_ix), np.sin(self._core_ix)
        ciz, siz = np.cos(self._core_iz), np.sin(self._core_iz)
        clx = np.cos(self._core_theta) * self._core_r
        clz = np.sin(self._core_theta) * self._core_r
        cyr = -clz * six
        czr = clz * cix
        cxr = clx * ciz - cyr * siz
        cyr2 = clx * siz + cyr * ciz
        cpx, cpy, cpz = self._proj_vec(cxr, cyr2, czr, ay * 0.72, ax, cx, cy, scale * 0.92)
        cpx, cpy = self._apply_repel_vec(cpx, cpy, self._core_ox, self._core_oy)
        ca = np.clip(0.38 + np.maximum(0.0, cpz + 0.4) * 0.55, 0.25, 0.95)
        core_col = np.empty((len(cpx), 4), dtype=np.float32)
        core_col[:, :3] = c_hot[None, :]
        core_col[:, 3] = ca * self._core_sz
        self._splat(buf, cpx, cpy, core_col * 0.62, 0)

        # 6. 外层 480 颗三倾角星尘粒子环
        dtx, stx = np.cos(self._dust_tx), np.sin(self._dust_tx)
        dtz, stz = np.cos(self._dust_tz), np.sin(self._dust_tz)
        dlx = np.cos(self._dust_theta) * self._dust_r
        dlz = np.sin(self._dust_theta) * self._dust_r
        dyr = -dlz * stx
        dzr = dlz * dtx
        dxr = dlx * dtz - dyr * stz
        dyr2 = dlx * stz + dyr * dtz
        dpx, dpy, dpz = self._proj_vec(dxr, dyr2, dzr, ay * 0.42, ax * 0.70, cx, cy, scale)
        dpx, dpy = self._apply_repel_vec(dpx, dpy, self._dust_ox, self._dust_oy)
        dnz = np.clip((dpz + 1.6) / 3.2, 0.0, 1.0)
        tw = 0.78 + 0.22 * np.sin(pulse_phase * 1.45 + self._dust_phase)
        da = (0.14 + dnz * 0.68) * tw
        dust_col = np.empty((len(dpx), 4), dtype=np.float32)
        dust_col[:, :3] = c_mid[None, :] * (1.0 - dnz[:, None]) + c_hot[None, :] * dnz[:, None]
        dust_col[:, 3] = da * self._dust_sz
        d_near = dnz > 0.68
        d_far = ~d_near
        if np.any(d_far):
            self._splat(buf, dpx[d_far], dpy[d_far], dust_col[d_far] * 0.56, 0)
        if np.any(d_near):
            self._splat(buf, dpx[d_near], dpy[d_near], dust_col[d_near] * 0.74, 1)

        # 7. 原生 1:1 预乘 BGRA32 原位转换并提交 Win32 DWM 合成（无缩放模糊）
        np.clip(buf, 0.0, 1.0, out=buf)
        np.max(buf[..., :3], axis=-1, out=self._tmp_m)
        self._tmp_m *= 0.94
        np.maximum(buf[..., 3], self._tmp_m, out=self._tmp_a)
        np.minimum(buf[..., :3], self._tmp_a[..., None], out=buf[..., :3])
        buf[..., 3] = self._tmp_a
        buf *= 255.0
        np.copyto(self._out_bgra, buf, casting="unsafe")

        ctypes.memmove(self._bits, self._out_bgra.ctypes.data, self._out_bgra.nbytes)
        pt_dst = _POINT(self._screen_x, self._screen_y)
        pt_src = _POINT(0, 0)
        sz = _SIZE(s, s)
        bf = _BLENDFUNCTION(0, 0, 255, 1)
        _USER32.UpdateLayeredWindow(
            self._hwnd,
            self._hdc_screen,
            ctypes.byref(pt_dst),
            ctypes.byref(sz),
            self._hdc_mem,
            ctypes.byref(pt_src),
            0,
            ctypes.byref(bf),
            2,
        )


class SingleInstanceGuard:
    def __init__(self, name: str = "Local\\JarvisOS_DesktopHUD_Mutex") -> None:
        self._handle = ctypes.windll.kernel32.CreateMutexW(None, False, name)
        self.already_running = ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS

    def release(self) -> None:
        if self._handle:
            ctypes.windll.kernel32.CloseHandle(self._handle)
            self._handle = None


class LocalWakeServer:
    """纯阻塞式本机回环监听（闲置 0.00% CPU、0 定时唤醒）。"""

    def __init__(self, on_command) -> None:
        self._on_command = on_command
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((IPC_HOST, IPC_PORT))
            sock.listen(5)
            self._sock = sock
        except OSError:
            return False

        self._thread = threading.Thread(target=self._serve, name="JarvisWakeIPC", daemon=True)
        self._thread.start()
        return True

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(1.0)
                    data = conn.recv(128).decode("utf-8", errors="ignore").strip().upper()
                    if data:
                        self._on_command(data)
                    conn.sendall(b"OK\n")
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)


class JarvisHUD:
    THEME = {
        "primary": "#7DD3FC",      # 全息淡冰蓝（主视觉）
        "accent": "#38BDF8",       # 澄澈天蓝（聚焦/指示条）
        "bright": "#E0F2FE",       # 冰白高光（火花/核心）
        "mid": "#2E6FA3",          # 柔和钢蓝（次级轨道/连线）
        "dim": "#193552",          # 深海雾蓝（背面连线/暗环）
        "halo": "#11263D",         # 外层柔光晕
        "orb_bg": "#091320",       # 深邃冰蓝底
        "pill_active": "#163552",  # 淡蓝胶囊填充
        "pill_hover": "#1E4970",   # 悬停高亮填充
        "bubble_bg": "#0D1A2B",    # Jarvis 气泡底
        "bubble_bd": "#285078",    # Jarvis 气泡描边
        "user_bg": "#12263F",      # 用户气泡底
        "user_bd": "#5CAAD8",      # 用户气泡描边
        "code_bg": "#162E4A",      # 行内代码底
        "code_fg": "#A5E8FF",      # 行内代码字
    }

    DOCK_BG = "#0A1524"
    INPUT_BG = "#0F1E32"
    BTN_BG = "#13263E"
    FG = "#F0F7FF"
    FG_SOFT = "#BED8F0"
    MUTED = "#7697B8"
    DANGER = "#FB7185"
    DANGER_BG = "#2A1320"
    VOICE_ACTIVE = "#5EEAD4"
    SELECT_BG = "#214970"

    def __init__(self, settings: HudSettings, start_hidden: bool = False) -> None:
        self.settings = settings
        self._visible = not start_hidden
        self._drag_offset = (0, 0)
        self._drag_origin = (0, 0)
        self._drag_moved = False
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
        self._attachments: list[Path] = []
        self._prior_window_ctx: dict = {}
        self._snap_ctx_map: dict[Path, str] = {}
        self._last_route_tag = "AUTO"
        self._ui_lang = get_lang()
        self._lang_poll_mono = 0.0
        self._status_text = hud_text("status_default", self._ui_lang)
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._input_lines = 1
        self._dock_height = 60
        self._quitting = False
        self._quit_requested = False
        self._minimizing = False
        self._syncing_taskbar = False
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._ui_pump_job: str | None = None
        self._taskbar_win: tk.Toplevel | None = None
        self._last_interact_mono = time.monotonic()
        self._ctrl_expanded = False
        self._orb_size = 440
        self._dock_width = 680
        self._orb_tightness = 1.0
        self._voice_blend = 0.0
        self._orb_glow_photos: dict[str, object] = {}
        self._orb_overlay: _LayeredParticleOrb | None = None
        # The Tk fallback creates a canvas item per particle on every frame.
        self._sphere = NeuralSphereModel(n_nodes=32)
        for particles in (self._sphere.stardust, self._sphere.core_particles, self._sphere.sparks):
            particles[:] = [p for index, p in enumerate(particles) if index % 5 < 2]

        self.voice = VoiceController()

        self.root = tk.Tk()
        self.root.title("Jarvis")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", CHROMA_KEY)
        self.root.attributes("-alpha", 0.96)
        self.root.configure(bg=CHROMA_KEY)
        self.root.protocol("WM_DELETE_WINDOW", self.quit_app)

        ico_path = Path(__file__).resolve().parent / "jarvis.ico"
        if ico_path.exists():
            try:
                self.root.iconbitmap(str(ico_path))
            except tk.TclError:
                pass

        self._width = 1160
        self._height = 660
        self._position_floating()
        self._orb_size = min(440, max(340, self._height - 210))

        try:
            self._orb_overlay = _LayeredParticleOrb(
                parent_root=self.root,
                size=self._orb_size,
                on_drag_start=self._on_drag_start,
                on_drag_move=self._on_drag_move,
                on_drag_end=self._on_drag_end,
                on_right_click=self._toggle_ctrl_bar,
                on_escape=self.hide_window,
            )
        except Exception:
            self._orb_overlay = None
            for _mode in ("idle", "busy", "voice"):
                self._orb_glow_photos[_mode] = _build_orb_glow_photo(self._orb_size, _mode)

        self._build_ui()
        self._init_taskbar_host(ico_path)
        self.root.bind("<Configure>", lambda e: self._sync_orb_position() if e.widget is self.root else None)
        self.root.bind_all("<KeyPress>", lambda _e: self._mark_interact(), add="+")
        self.root.bind_all("<ButtonPress-1>", lambda _e: self._mark_interact(), add="+")

        self.orchestrator = SessionOrchestrator(
            settings=settings,
            on_status=lambda s: self._post_ui(self._set_status, s),
            on_busy_change=lambda busy: self._post_ui(self._set_busy, busy),
        )

        self._startup_mode = None
        if not self._bubbles and not _is_test_runtime():
            self._startup_mode = "starters" if is_skill_lit("core.brain") else "welcome"
            if self._startup_mode == "welcome":
                self._add_bubble("jarvis", hud_text("welcome", self._ui_lang), self._now_hm())
            self._render_startup_actions()
        elif not self._bubbles:
            greet_txt, greet_meta = build_eq_greeting()
            self._add_bubble("jarvis", greet_txt, greet_meta)

        self.ipc_bus: IpcBusServer | None = None
        self._init_ipc_bus()

        self.wake_server = LocalWakeServer(on_command=self._handle_ipc_command)
        self.wake_server.start()

        # 启动仅绑定 127.0.0.1 + Tailscale 私网 IP 的 iPhone 快捷指令直连网关（零公网暴露）；
        # 手机网关技能未点亮（无令牌）时零空转，绝不拉起监听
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

        # 开机静默异步拉取云端最新记忆/待办（承接电脑关机期间手机触发的云端变更，不阻塞启动、不闪黑框）；记忆同步未点亮则不空转
        try:
            if should_start_memory_sync():
                threading.Thread(target=self._silent_cloud_pull, name="JarvisCloudPull", daemon=True).start()
        except Exception:
            pass
        threading.Thread(target=self._local_reminder_ticker, name="JarvisLocalRemindTicker", daemon=True).start()

        self.hotkey: GlobalHotkeyListener | None = None
        if settings.hotkey:
            self.hotkey = GlobalHotkeyListener(
                callback=lambda: self._post_ui(self.toggle_visibility),
                candidates=(settings.hotkey,),
            )
            self.hotkey.start()

        self._tray = _Win32TrayIcon(
            ico_path=ico_path,
            tooltip=hud_text("tray_tooltip", self._ui_lang),
            on_toggle=lambda: self._post_ui(self.toggle_visibility),
            on_cockpit=lambda: self._post_ui(self.open_cockpit),
            on_blackbox=lambda: self._post_ui(self.open_blackbox),
            on_reset=lambda: self._post_ui(self.trigger_reset),
            on_quit=lambda: self._post_ui(self.quit_app),
            on_switch_lang=lambda: self._post_ui(self._toggle_language),
        )
        self._tray.start()
        self._ui_pump_job = self.root.after(80, self._drain_ui_queue)

        if start_hidden:
            self.root.withdraw()
            self._set_taskbar_minimized(True)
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
        """每 25 秒静默扫描定点提醒并推微信（绝不抢焦点或打断全屏游戏）。"""
        import time as _time
        from scripts.remind_ctl import tick_due_reminders

        while not self._quitting:
            try:
                tick_due_reminders(notify=should_push_notifications())
            except Exception:
                pass
            for _ in range(25):
                if self._quitting:
                    return
                _time.sleep(1)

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
            self._ui_pump_job = self.root.after(80, self._drain_ui_queue)

    def _poll_language_change(self) -> None:
        """约每 1 秒轻量检测 .jarvis_lang / config.toml 语言变化（驾驶舱 Web 端切换后 HUD 免重启即时跟随）。"""
        now = time.monotonic()
        if now - self._lang_poll_mono < 1.0:
            return
        self._lang_poll_mono = now
        try:
            cur = get_lang()
            if cur != self._ui_lang:
                self.apply_language(cur)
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
        # 状态徽标：仅替换内置默认/慢响应文案，保留实时路由状态
        known_status = {hud_text(k, lg) for lg in HUD_TEXTS for k in ("status_default", "busy_hint")}
        if self._status_text in known_status:
            self._status_text = hud_text("busy_hint", eff) if self._slow_hint_shown and self._busy else hud_text("status_default", eff)
        if self._placeholder_active:
            try:
                self.input_text.delete("1.0", "end")
                self._placeholder_active = False
                self._set_placeholder()
            except Exception:
                pass
        tray = getattr(self, "_tray", None)
        if tray is not None:
            try:
                tray.set_tooltip(hud_text("tray_tooltip", eff))
            except Exception:
                pass
        try:
            self._draw_status_badge()
        except Exception:
            pass
        _ = old

    def _init_taskbar_host(self, ico_path: Path) -> None:
        """创建标准无边框外置宿主窗，保证在 Windows 任务栏应用区与 Alt+Tab 永久占位。"""
        try:
            tb = tk.Toplevel(self.root)
            tb.withdraw()
            tb.title("Jarvis")
            if ico_path.exists():
                try:
                    tb.iconbitmap(str(ico_path))
                except tk.TclError:
                    pass
            tb.geometry("1x1+-32000+-32000")
            try:
                tb.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            tb.protocol("WM_DELETE_WINDOW", self.quit_app)
            tb.update_idletasks()
            tb_hwnd = _USER32.GetAncestor(tb.winfo_id(), 2) or _USER32.GetParent(tb.winfo_id()) or tb.winfo_id()
            _setup_taskbar_window(int(tb_hwnd))
            tb.bind("<Map>", self._on_taskbar_map)
            tb.bind("<FocusIn>", self._on_taskbar_map)
            tb.bind("<Unmap>", self._on_taskbar_unmap)
            tb.deiconify()
            self._taskbar_win = tb
        except Exception:
            self._taskbar_win = None

    def _set_taskbar_minimized(self, minimized: bool) -> None:
        tb = self._taskbar_win
        if tb is None:
            return
        self._syncing_taskbar = True
        try:
            if minimized:
                tb.iconify()
            else:
                tb.deiconify()
        except Exception:
            pass
        self.root.after(180, lambda: setattr(self, "_syncing_taskbar", False))

    def _mark_interact(self) -> None:
        self._last_interact_mono = time.monotonic()

    def _on_taskbar_map(self, _event: tk.Event) -> None:
        if _event.widget is not self._taskbar_win or self._syncing_taskbar or self._quitting:
            return
        if self._taskbar_win.state() == "normal":
            self.root.after_idle(self.activate_window)

    def _on_taskbar_unmap(self, _event: tk.Event) -> None:
        if _event.widget is not self._taskbar_win or self._syncing_taskbar or not self._visible or self._quitting:
            return
        try:
            if self._taskbar_win is not None and self._taskbar_win.state() == "iconic":
                foreground = _USER32.GetForegroundWindow()
                hud_windows = {self._get_hwnd()}
                if self._orb_overlay is not None:
                    hud_windows.add(self._orb_overlay._hwnd)
                if foreground in hud_windows:
                    self.root.after_idle(self.hide_window)
                else:
                    self._set_taskbar_minimized(False)
                    self.root.after_idle(self.activate_window)
        except Exception:
            pass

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

        # 多行自适应圆角输入舱（1～5 行自动扩展 + Ctrl+V 粘图/文件 + 📎 选文件）
        self.dock_canvas = tk.Canvas(
            dock_holder, width=self._dock_width, height=self._dock_height, bg=CHROMA_KEY, highlightthickness=0, bd=0
        )
        self.dock_canvas.pack(fill="x")
        self.dock_canvas.bind("<Configure>", lambda _e: self._draw_input_dock())

        self.dock_inner = tk.Frame(self.dock_canvas, bg=self.INPUT_BG)
        self.dock_win_id = self.dock_canvas.create_window(18, self._dock_height // 2, window=self.dock_inner, anchor="w")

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
            wrap="char",
            spacing1=2,
            spacing3=2,
            font=("Microsoft YaHei UI", 10),
            undo=True,
        )
        self.input_text.pack(side="left", fill="both", expand=True, pady=2)
        self.input_text.bind("<Return>", self._on_return_key)
        self.input_text.bind("<Shift-Return>", self._on_shift_return)
        self.input_text.bind("<KeyRelease>", lambda _e: self._sync_input_height())
        self.input_text.bind("<Control-v>", self._on_paste)
        self.input_text.bind("<Control-V>", self._on_paste)
        self.input_text.bind("<Control-Shift-S>", lambda _e: self.capture_active_screen())
        self.input_text.bind("<Control-Shift-s>", lambda _e: self.capture_active_screen())
        self.input_text.bind("<Escape>", lambda _e: self.hide_window())
        self.input_text.bind("<FocusIn>", self._on_entry_focus_in)
        self.input_text.bind("<FocusOut>", self._on_entry_focus_out)

        # 输入舱右侧按钮列：📷 抓屏 | 📎 附件 | 🎙 语音 | 发送 ↵
        btn_group = tk.Frame(self.dock_inner, bg=self.INPUT_BG)
        btn_group.pack(side="right", anchor="center", padx=(10, 0))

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
        _bind_hover(self.btn_snap, self.BTN_BG, t["pill_active"], self.MUTED, t["primary"])
        _Tooltip(self.btn_snap, "抓取当前窗口/屏幕上下文（Ctrl+Shift+S）")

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
        _bind_hover(self.btn_attach, self.BTN_BG, t["pill_active"], self.MUTED, t["primary"])
        _Tooltip(self.btn_attach, "选择图片或文件（支持 Ctrl+V 直接粘图）")

        self.btn_voice = tk.Button(
            btn_group,
            text="🎙",
            command=self.trigger_voice,
            bg=self.BTN_BG,
            fg=self.MUTED,
            activebackground=t["pill_hover"],
            activeforeground=self.VOICE_ACTIVE,
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Segoe UI Emoji", 9),
            padx=8,
            pady=4,
        )
        self.btn_voice.pack(side="left", padx=(0, 6))
        _bind_hover(self.btn_voice, self.BTN_BG, t["pill_active"], self.MUTED, self.VOICE_ACTIVE)
        _Tooltip(self.btn_voice, "语音输入（Ctrl+M）")

        self.btn_send = tk.Button(
            btn_group,
            text=hud_text("send"),
            command=self._submit_from_input,
            bg=t["pill_active"],
            fg=t["bright"],
            activebackground=t["pill_hover"],
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=12,
            pady=5,
        )
        self.btn_send.pack(side="left")
        _bind_hover(self.btn_send, t["pill_active"], t["pill_hover"], t["bright"], "#FFFFFF")
        self._tip_send = _Tooltip(self.btn_send, hud_text("tip_send"))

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
        _bind_hover(btn_new, self.DOCK_BG, t["pill_active"], self.MUTED, t["bright"])
        self._tip_new = _Tooltip(btn_new, hud_text("tip_new"))

        btn_deck = tk.Button(
            action_bar,
            text=hud_text("act_deck"),
            command=lambda: (self._set_ctrl_expanded(False), self.open_cockpit()),
            **{**act_cfg, "fg": t["primary"]},
        )
        self.btn_deck = btn_deck
        btn_deck.pack(side="left")
        _bind_hover(btn_deck, self.DOCK_BG, t["pill_active"], t["primary"], t["bright"])
        self._tip_deck = _Tooltip(btn_deck, hud_text("tip_deck"))

        btn_bb = tk.Button(
            action_bar,
            text=hud_text("act_bb"),
            command=lambda: (self._set_ctrl_expanded(False), self.open_blackbox()),
            **act_cfg,
        )
        self.btn_bb = btn_bb
        btn_bb.pack(side="left")
        _bind_hover(btn_bb, self.DOCK_BG, t["pill_active"], self.MUTED, t["bright"])
        self._tip_bb = _Tooltip(btn_bb, hud_text("tip_bb"))

        btn_hide = tk.Button(action_bar, text=hud_text("act_hide"), command=self.hide_window, **act_cfg)
        self.btn_hide = btn_hide
        btn_hide.pack(side="left")
        _bind_hover(btn_hide, self.DOCK_BG, t["pill_active"], self.MUTED, t["bright"])
        self._tip_hide = _Tooltip(btn_hide, hud_text("tip_hide"))

        btn_quit = tk.Button(
            action_bar,
            text=hud_text("act_quit"),
            command=self.quit_app,
            **{**act_cfg, "fg": self.DANGER, "activebackground": self.DANGER_BG, "activeforeground": "#FDA4AF", "padx": 6},
        )
        self.btn_quit = btn_quit
        btn_quit.pack(side="left")
        _bind_hover(btn_quit, self.DOCK_BG, self.DANGER_BG, self.DANGER, "#FDA4AF")
        self._tip_quit = _Tooltip(btn_quit, hud_text("tip_quit"))

        self._action_bar = action_bar

        tk.Frame(left_col, bg=CHROMA_KEY).pack(fill="both", expand=True)

        # 2. 大尺寸 3D 粒子星核锚点（真透明分层窗精确贴合此区域；降级时在此直接绘制）
        self.orb_canvas = tk.Canvas(
            left_col, width=self._orb_size, height=self._orb_size, bg=CHROMA_KEY, highlightthickness=0, bd=0, cursor="fleur"
        )
        self.orb_canvas.pack(pady=(0, 2))
        self.orb_canvas.bind("<ButtonPress-1>", self._on_drag_start)
        self.orb_canvas.bind("<B1-Motion>", self._on_drag_move)
        self.orb_canvas.bind("<ButtonRelease-1>", lambda _e: self._on_drag_end())
        self.orb_canvas.bind("<ButtonPress-3>", lambda _e: self._toggle_ctrl_bar())

        # 3. 星核正下方：精简单行状态铭牌 + 折叠控制条开关胶囊「⋯」
        status_row = tk.Frame(left_col, bg=CHROMA_KEY)
        status_row.pack(pady=(0, 4))

        self.status_canvas = tk.Canvas(
            status_row, width=226, height=34, bg=CHROMA_KEY, highlightthickness=0, bd=0, cursor="fleur"
        )
        self.status_canvas.pack(side="left", padx=(0, 6))
        self.status_canvas.bind("<ButtonPress-1>", self._on_drag_start)
        self.status_canvas.bind("<B1-Motion>", self._on_drag_move)

        self._toggle_hover = False
        self.ctrl_toggle_canvas = tk.Canvas(
            status_row, width=34, height=34, bg=CHROMA_KEY, highlightthickness=0, bd=0, cursor="hand2"
        )
        self.ctrl_toggle_canvas.pack(side="left")
        self.ctrl_toggle_canvas.bind("<ButtonPress-1>", lambda _e: self._toggle_ctrl_bar())
        self.ctrl_toggle_canvas.bind("<Enter>", lambda _e: self._set_toggle_hover(True))
        self.ctrl_toggle_canvas.bind("<Leave>", lambda _e: self._set_toggle_hover(False))
        self._tip_toggle = _Tooltip(self.ctrl_toggle_canvas, hud_text("tip_toggle"))

        tk.Frame(left_col, bg=CHROMA_KEY).pack(fill="both", expand=True)

        # 右侧列：全高悬浮圆角聊天气泡流 + 极细冰蓝滚动指示轨
        right_col = tk.Frame(top_area, bg=CHROMA_KEY)
        right_col.pack(side="left", fill="both", expand=True)

        self.chat_scroll_canvas = tk.Canvas(
            right_col, width=8, bg=CHROMA_KEY, highlightthickness=0, bd=0
        )
        self.chat_scroll_canvas.pack(side="right", fill="y", padx=(4, 0))

        self.chat_canvas = tk.Canvas(
            right_col,
            bg=CHROMA_KEY,
            highlightthickness=0,
            bd=0,
            yscrollincrement=24,
            yscrollcommand=self._on_chat_yscroll,
        )
        self.chat_canvas.pack(side="left", fill="both", expand=True)
        self.chat_canvas.bind("<Configure>", self._on_chat_configure)
        self.chat_canvas.bind("<MouseWheel>", self._on_chat_wheel)
        self.chat_canvas.bind("<ButtonPress-1>", self._on_drag_start)
        self.chat_canvas.bind("<B1-Motion>", self._on_drag_move)

        self._set_placeholder()
        if self._orb_overlay is None:
            self._draw_neural_orb()
        self._draw_status_badge()
        self._draw_ctrl_toggle()
        self.root.after(20, self._sync_input_height, True)

        self.root.bind("<Escape>", lambda _e: self.hide_window())
        self.root.bind("<Control-n>", lambda _e: self.trigger_reset())
        self.root.bind("<Control-N>", lambda _e: self.trigger_reset())
        self.root.bind("<Control-m>", lambda _e: self.trigger_voice())
        self.root.bind("<Control-M>", lambda _e: self.trigger_voice())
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

    _ICE_DEPTH_PALETTE = ("#10243C", "#18395B", "#235480", "#357BB0", "#55B2E6", "#8EDBFF", "#E6F7FF")
    _VOICE_DEPTH_PALETTE = ("#0D2928", "#13423F", "#1B635E", "#268C83", "#38B8AA", "#6EE7D8", "#D5FFF8")

    def _draw_neural_orb(self) -> None:
        c = self.orb_canvas
        c.delete("all")
        t = self.THEME
        vb = self._voice_blend
        primary = _lerp_hex(t["primary"], self.VOICE_ACTIVE, vb)
        accent = _lerp_hex(t["accent"], self.VOICE_ACTIVE, vb)
        bright = _lerp_hex(t["bright"], "#CCFBF1", vb)
        mid = _lerp_hex(t["mid"], "#1F7A70", vb)
        dim = _lerp_hex(t["dim"], "#103D3A", vb)
        halo = _lerp_hex(t["halo"], "#0B2928", vb)
        palette = tuple(_lerp_hex(a, b, vb) for a, b in zip(self._ICE_DEPTH_PALETTE, self._VOICE_DEPTH_PALETTE))

        s = self._orb_size / 246.0
        ps = 0.85 + 0.15 * s
        cx = cy = self._orb_size / 2.0
        breath = 2.6 * math.sin(self._pulse_phase * 1.35)
        tight = self._orb_tightness
        base_r = (74.0 * s + (breath * s if self._busy else breath * 0.45 * s)) * (0.94 + 0.06 * tight)
        hit_radius = base_r * 1.18
        c.create_oval(cx - hit_radius, cy - hit_radius, cx + hit_radius, cy + hit_radius, fill="#060B14", outline="")

        # 1. 预计算远景/前景星尘粒子（3 倾角轨道环）
        dust_scale = 77.0 * s
        back_dust, front_dust = self._sphere.project_stardust(
            self._angle_y, self._angle_x, cx, cy, dust_scale, tightness=tight
        )

        # 远景背面星尘（位于核心后方，在辉光罩外缘自然露出）
        mask_r2 = (84.0 * s) ** 2
        for px, py, pz, sb, phase in back_dust:
            if (px - cx) ** 2 + (py - cy) ** 2 < mask_r2:
                continue
            nz = max(0.0, min(1.0, (pz + 1.45) / 2.9))
            tw = 0.85 + 0.15 * math.sin(self._pulse_phase * 1.6 + phase)
            pr = (0.85 + nz * 0.95) * sb * tw * ps
            idx = min(6, max(0, int(nz * 4.5)))
            c.create_oval(px - pr, py - pr, px + pr, py + pr, fill=palette[idx], outline="")

        # 2. 预渲染柔光辉光底图（零每帧 GC；异常降级为多层同心底圆）
        glow_mode = "voice" if vb > 0.45 else ("busy" if self._busy else "idle")
        glow_photo = self._orb_glow_photos.get(glow_mode)
        if glow_photo is not None:
            c.create_image(cx, cy, image=glow_photo)
        else:
            c.create_oval(cx - 84.0 * s, cy - 84.0 * s, cx + 84.0 * s, cy + 84.0 * s, fill=t["orb_bg"], outline=dim, width=1.4)
            c.create_oval(cx - 72.0 * s, cy - 72.0 * s, cx + 72.0 * s, cy + 72.0 * s, outline=halo, width=1.2)

        # 3. 思考/语音态双波纹衰减扩散脉冲波
        if self._busy or self.voice.listening:
            for off in (0.0, 0.5):
                prog = (self._pulse_phase * 0.52 + off) % 1.0
                wave_r = 78.0 * s + prog * 36.0 * s
                w_idx = max(0, min(6, int((1.0 - prog) * 5.5)))
                c.create_oval(cx - wave_r, cy - wave_r, cx + wave_r, cy + wave_r, outline=palette[w_idx], width=1.4)

        # 4. 外环精密刻度（24 道）+ 双层反向旋转能量弧
        deg1 = (math.degrees(self._angle_y) * 1.25) % 360
        deg2 = (-math.degrees(self._angle_y) * 1.85) % 360
        r_tick_in, r_tick_out = 107.0 * s, 112.0 * s
        tick_base = self._angle_y * 0.30
        for k in range(24):
            ang = tick_base + k * (math.tau / 24.0)
            ca, sa = math.cos(ang), math.sin(ang)
            major = (k % 6 == 0)
            c.create_line(
                cx + ca * r_tick_in, cy + sa * r_tick_in,
                cx + ca * (r_tick_out + (2.0 if major else 0.0)),
                cy + sa * (r_tick_out + (2.0 if major else 0.0)),
                fill=mid if major else dim,
                width=1.5 if major else 1.0,
            )

        r_outer = 103.0 * s
        c.create_arc(cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer, start=deg1, extent=92, style="arc", outline=primary, width=2.2)
        c.create_arc(cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer, start=deg1 + 138, extent=58, style="arc", outline=dim, width=1.4)
        c.create_arc(cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer, start=deg1 + 236, extent=74, style="arc", outline=mid, width=1.6)

        r_mid = 92.0 * s
        c.create_arc(cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid, start=deg2, extent=122, style="arc", outline=bright, width=1.4)
        c.create_arc(cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid, start=deg2 + 185, extent=94, style="arc", outline=dim, width=1.2)

        # 5. 中层 3D 神经网络（边分 4 档亮度，节点分 7 档深度渐变）
        pts = self._sphere.project(self._angle_y, self._angle_x, cx, cy, base_r * 0.88)
        edge_bins: tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]] = ([], [], [], [])
        for i, j in self._sphere.edges:
            mz = (pts[i][2] + pts[j][2]) * 0.5
            b_idx = min(3, max(0, int((mz + 1.0) * 2.0)))
            edge_bins[b_idx].append((i, j))

        edge_styles = ((palette[0], 1.0), (palette[1], 1.15), (palette[2], 1.3), (palette[4], 1.5))
        for b_idx, bucket in enumerate(edge_bins):
            e_col, e_w = edge_styles[b_idx]
            for i, j in bucket:
                c.create_line(pts[i][0], pts[i][1], pts[j][0], pts[j][1], fill=e_col, width=e_w)

        for edge_idx_f, prog, _spd in self._sphere.sparks:
            i, j = self._sphere.edges[int(edge_idx_f)]
            x1, y1, z1 = pts[i]
            x2, y2, z2 = pts[j]
            sx = x1 + (x2 - x1) * prog
            sy = y1 + (y2 - y1) * prog
            sr = (2.9 if (z1 + z2) > 0 else 1.7) * ps
            if self._busy:
                c.create_line(x1, y1, x2, y2, fill=accent, width=1.7)
                tx = x1 + (x2 - x1) * max(0.0, prog - 0.14)
                ty = y1 + (y2 - y1) * max(0.0, prog - 0.14)
                c.create_line(tx, ty, sx, sy, fill=bright, width=1.9)
            c.create_oval(sx - sr, sy - sr, sx + sr, sy + sr, fill=bright, outline="")

        order = sorted(range(len(pts)), key=lambda idx: pts[idx][2])
        for idx in order:
            px, py, pz = pts[idx]
            norm_z = max(0.0, min(1.0, (pz + 1.0) * 0.5))
            nr = (1.45 + norm_z * 2.9) * ps
            p_idx = min(6, int(norm_z * 6.99))
            c.create_oval(px - nr, py - nr, px + nr, py + nr, fill=palette[p_idx], outline="")
            if norm_z > 0.80:
                hr = nr * 0.44
                c.create_oval(px - hr, py - hr, px + hr, py + hr, fill="#FFFFFF", outline="")

        # 6. 内核：聚能呼吸光核 + 28 颗高频环绕微粒子
        core_pts = self._sphere.project_core(self._angle_y, self._angle_x, cx, cy, base_r * 0.92)
        for px, py, pz, sb in core_pts:
            cnz = max(0.0, min(1.0, (pz + 0.4) / 0.8))
            cr = (1.0 + cnz * 1.1) * sb * ps
            c.create_oval(px - cr, py - cr, px + cr, py + cr, fill=palette[4 if cnz < 0.45 else 6], outline="")

        ic_r = (7.8 + (2.8 * abs(math.sin(self._pulse_phase * 2.1)) if self._busy else 0.7 * math.sin(self._pulse_phase))) * ps
        c.create_oval(cx - ic_r - 7 * ps, cy - ic_r - 7 * ps, cx + ic_r + 7 * ps, cy + ic_r + 7 * ps, outline=palette[2], width=1.1)
        c.create_oval(cx - ic_r - 2.8 * ps, cy - ic_r - 2.8 * ps, cx + ic_r + 2.8 * ps, cy + ic_r + 2.8 * ps, outline=primary, width=1.4)
        c.create_oval(cx - ic_r * 0.62, cy - ic_r * 0.62, cx + ic_r * 0.62, cy + ic_r * 0.62, fill=bright, outline="")
        c.create_oval(cx - ic_r * 0.28, cy - ic_r * 0.28, cx + ic_r * 0.28, cy + ic_r * 0.28, fill="#FFFFFF", outline="")

        # 7. 前景星尘粒子环（从核心前方掠过，按 z 缩放半径与渐变）
        for px, py, pz, sb, phase in front_dust:
            nz = max(0.0, min(1.0, (pz + 1.45) / 2.9))
            tw = 0.86 + 0.14 * math.sin(self._pulse_phase * 1.8 + phase)
            pr = (1.05 + nz * 1.25) * sb * tw * ps
            idx = min(6, max(2, int(nz * 6.99)))
            c.create_oval(px - pr, py - pr, px + pr, py + pr, fill=palette[idx], outline="")

    def _draw_status_badge(self) -> None:
        c = self.status_canvas
        c.delete("all")
        t = self.THEME
        bd = t["accent"] if self._busy else t["dim"]
        _draw_rounded_rect(c, 2, 2, 224, 32, r=15, fill=self.DOCK_BG, outline=bd, width=1.1)
        dot_col = self.VOICE_ACTIVE if self.voice.listening else (
            t["bright"] if (self._busy and math.sin(self._pulse_phase * 2.5) > 0) else t["accent"]
        )
        c.create_oval(14, 14, 20, 20, fill=dot_col, outline="")
        c.create_text(27, 17, text="J.A.R.V.I.S.", fill=t["primary"], font=("Segoe UI Semibold", 8), anchor="w")
        c.create_text(101, 17, text=f"· {self._status_text[:(24 if self._ui_lang == 'en' else 17)]}", fill=self.MUTED, font=("Microsoft YaHei UI", 7), anchor="w")

    # === 多行输入舱自适应高度（按真实像素包裹，杜绝高 DPI 下半截被裁切）===

    def _sync_input_height(self, force: bool = False) -> None:
        if self._placeholder_active:
            target_lines = 1
        else:
            try:
                self.input_text.update_idletasks()
                disp = self.input_text.count("1.0", "end", "displaylines")
                n = int(disp[0]) if disp else 1
            except Exception:
                n = len(self.input_text.get("1.0", "end-1c").splitlines()) or 1
            target_lines = max(1, min(5, n))

        if force or target_lines != self._input_lines:
            self._input_lines = target_lines
            self.input_text.configure(height=target_lines)
            self.dock_inner.update_idletasks()
            req_h = self.dock_inner.winfo_reqheight()
            dock_h = max(58, req_h + 22)
            self._dock_height = dock_h
            self.dock_canvas.configure(height=dock_h)
            self._draw_input_dock()

    def _draw_input_dock(self) -> None:
        c = self.dock_canvas
        c.delete("dock_bg")
        w = max(400, c.winfo_width() if c.winfo_width() > 10 else self._dock_width)
        h = max(56, self._dock_height, int(c.cget("height")))
        t = self.THEME
        outer_bd = t["dim"] if self._entry_focused else t["halo"]
        inner_bd = t["accent"] if self._entry_focused else t["bubble_bd"]
        self.prompt_glyph.configure(fg=t["bright"] if self._entry_focused else t["primary"])
        _draw_rounded_rect(c, 1, 1, w - 1, h - 1, r=20, fill=CHROMA_KEY, outline=outer_bd, width=1.2, tags="dock_bg")
        _draw_rounded_rect(c, 3, 3, w - 3, h - 3, r=18, fill=self.INPUT_BG, outline=inner_bd, width=1.5, tags="dock_bg")
        c.tag_lower("dock_bg")
        c.coords(self.dock_win_id, 18, h // 2)
        c.itemconfigure(self.dock_win_id, width=max(260, w - 36))

    # === 粘贴截图/文件 & 文件选择器 ===

    def _add_attachment(self, path: Path) -> None:
        if path.exists() and path not in self._attachments:
            self._attachments.append(path)
            self._render_attachments()

    def _remove_attachment(self, path: Path) -> None:
        if path in self._attachments:
            self._attachments.remove(path)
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
                _trim_temp_attachments(max_files=20)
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
        # 普通文本粘贴：粘贴后异步同步高度
        self._clear_placeholder()
        self.root.after(10, self._sync_input_height)
        return None

    def pick_files(self) -> None:
        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="选择图片或文件发送给 Jarvis",
            filetypes=[
                ("所有文件", "*.*"),
                ("图片", "*.png *.jpg *.jpeg *.webp *.gif *.bmp"),
                ("文档/报告", "*.pdf *.docx *.doc *.md *.txt *.tex *.bib *.csv *.xlsx"),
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
            _trim_temp_attachments(max_files=20)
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

    def _copy_to_clipboard(self, text: str, btn: tk.Button) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            btn.configure(text="已复制 ✓", fg=self.VOICE_ACTIVE)
            self.root.after(1200, lambda: btn.winfo_exists() and btn.configure(text="复制", fg=self.MUTED))
        except tk.TclError:
            pass

    def _render_startup_actions(self) -> None:
        bar = self._startup_bar
        for child in bar.winfo_children():
            child.destroy()
        if self._startup_mode is None:
            bar.pack_forget()
            return
        bar.pack(fill="x", before=self.dock_canvas, pady=(0, 6))
        english = self._ui_lang == "en"
        if self._startup_mode == "welcome":
            actions = [(hud_text("connect_brain", self._ui_lang), self.open_cockpit)]
        else:
            prompts = (
                ("📋 Plan my priorities today", "💰 Log an expense or note", "👋 Learn my work habits")
                if english else ("📋 帮我规划今天重点", "💰 记一笔开销或备忘", "👋 认识一下我的工作习惯")
            )
            actions = [(label, lambda text=label.split(" ", 1)[1]: self._submit_text(text, [])) for label in prompts]
        for label, action in actions:
            pill = tk.Canvas(bar, bg=CHROMA_KEY, highlightthickness=0, bd=0, cursor="hand2")
            pill.pack(side="left", padx=(0, 4))
            button = tk.Button(
                pill, text=label, command=action, bg=self.BTN_BG, fg=self.FG,
                activebackground=self.INPUT_BG, activeforeground=self.FG,
                bd=0, padx=0, pady=0, relief="flat", cursor="hand2", font=("Microsoft YaHei UI", 9),
            )
            w, h = button.winfo_reqwidth() + 20, button.winfo_reqheight() + 6
            pill.configure(width=w, height=h)
            _draw_rounded_rect(pill, 1, 1, w - 1, h - 1, r=h // 2, fill=self.BTN_BG, outline=self.THEME["dim"])
            pill.create_window(w // 2, h // 2, window=button)
            pill.bind("<ButtonRelease-1>", lambda _event, callback=action: callback())

    def _dismiss_startup_actions(self) -> None:
        if self._startup_mode:
            self._startup_mode = None
            self._render_startup_actions()

    def _add_bubble(self, role: str, text: str, meta: str) -> None:
        if role == "user":
            self._dismiss_startup_actions()
        self._bubbles = [b for b in self._bubbles if b.role != "thinking"]
        self._bubbles.append(ChatBubble(role=role, text=text, meta=meta))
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
                    pipe_name=get_default_pipe_name(f"hud-test-{os.getpid()}"),
                    token_path=tmp_tok,
                )
            else:
                bus = IpcBusServer()

            def _on_bus_control(params: dict) -> dict:
                act = str((params or {}).get("action") or "WAKE").strip().upper()
                self._handle_ipc_command(act)
                return {"ok": True, "action": act}

            bus.register("hud.wake", lambda _p: _on_bus_control({"action": "WAKE"}))
            bus.register("hud.control", _on_bus_control)
            bus.register(
                "hud.set_lang",
                lambda p: _on_bus_control(
                    {"action": f"LANG:{str((p or {}).get('lang') or '').strip()}".rstrip(":")}
                ),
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

    def _cancel_bubble_relayout(self) -> None:
        if self._bubble_relayout_job is not None:
            try:
                self.root.after_cancel(self._bubble_relayout_job)
            except Exception:
                pass
            self._bubble_relayout_job = None

    def _on_chat_configure(self, event: tk.Event) -> None:
        if not self._visible or event.widget is not self.chat_canvas:
            return
        if event.width < 100:
            return
        size = (int(event.width), int(event.height))
        if size != self._last_chat_size:
            self._render_bubbles()

    def _render_bubbles(self, scroll_to_bottom: bool = False, _relayout_attempt: int = 0) -> None:
        if self._rendering_bubbles:
            return
        self._rendering_bubbles = True
        try:
            self._render_bubbles_impl(scroll_to_bottom=scroll_to_bottom, _relayout_attempt=_relayout_attempt)
        finally:
            self._rendering_bubbles = False

    def _render_bubbles_impl(self, scroll_to_bottom: bool = False, _relayout_attempt: int = 0) -> None:
        self._cancel_bubble_relayout()
        c = self.chat_canvas
        for w in self._bubble_widgets:
            try:
                w.destroy()
            except Exception:
                pass
        self._bubble_widgets.clear()
        self._thinking_widget = None
        c.delete("all")

        # 窗口尚未完成首次映射时先延后到映射后重排，避免 1px 宽度导致逐字折行撑爆气泡
        if not c.winfo_ismapped() or c.winfo_width() < 100:
            if _relayout_attempt < 5 and self._visible:
                self._bubble_relayout_job = self.root.after(
                    50,
                    lambda sb=scroll_to_bottom, att=_relayout_attempt + 1: (
                        self._visible and self._render_bubbles(scroll_to_bottom=sb, _relayout_attempt=att)
                    ),
                )
            return

        t = self.THEME
        cw = max(380, c.winfo_width())
        ch = max(220, c.winfo_height())
        self._last_chat_size = (int(c.winfo_width()), int(c.winfo_height()))
        # 将临时测高窗口放在当前可见视口顶部，防止长对话滚动后 (0, 0) 离屏导致 winfo_width()==1 反复重排
        vis_y = max(0, int(c.canvasy(0)))

        max_text_w = int(cw * 0.84)
        pad_x = 15
        pad_y = 11
        footer_h = 22

        # 第一遍：构造只读 Text 并强制同步折行测算真实像素高度（彻底杜绝长回复截断）
        measured: list[tuple[ChatBubble, tk.Text, int, int, int, int]] = []
        total_h = 12
        needs_relayout = False
        for b in self._bubbles:
            is_user = b.role == "user"
            is_err = b.role == "error"
            is_think = b.role == "thinking"

            if is_user:
                bg_fill, txt_col = t["user_bg"], self.FG
            else:
                bg_fill = self.DANGER_BG if is_err else t["bubble_bg"]
                txt_col = self.DANGER if is_err else (self.FG_SOFT if is_think else self.FG)

            # 估算水平气泡宽（为粗体/行内代码留足横向余量）
            plain_probe = b.text.replace("**", "").replace("`", "")
            tmp_id = c.create_text(0, 0, text=plain_probe, font=("Microsoft YaHei UI", 10), width=max_text_w, anchor="nw")
            bbox = c.bbox(tmp_id)
            c.delete(tmp_id)
            est_w = (bbox[2] - bbox[0]) if bbox else 120
            est_h = (bbox[3] - bbox[1]) if bbox else 24
            tw = max(110, min(max_text_w, est_w + 26))

            txt_w = tk.Text(
                c,
                bg=bg_fill,
                fg=txt_col,
                selectbackground=self.SELECT_BG,
                selectforeground=self.FG,
                relief="flat",
                bd=0,
                highlightthickness=0,
                wrap="char",
                spacing1=2,
                spacing2=3,
                spacing3=2,
                font=("Microsoft YaHei UI", 10),
                cursor="xterm",
                exportselection=True,
            )
            txt_w.tag_configure("bold", font=("Microsoft YaHei UI", 10, "bold"), foreground="#FFFFFF")
            txt_w.tag_configure("code", font=("Consolas", 9), background=t["code_bg"], foreground=t["code_fg"])
            txt_w.tag_configure("bullet", foreground=t["primary"])

            if is_user or is_err or is_think:
                txt_w.insert("1.0", b.text)
            else:
                _insert_markdown_text(txt_w, b.text)
            txt_w.configure(state="disabled")
            txt_w.bind("<MouseWheel>", self._on_chat_wheel)
            self._bubble_widgets.append(txt_w)

            # 放在可见区 (0, vis_y) 以使 Canvas 立即下发真实像素宽度，再用 -update 同步测高
            win_id = c.create_window(0, vis_y, window=txt_w, width=tw, anchor="nw")
            c.update_idletasks()
            actual_w = txt_w.winfo_width()
            if actual_w >= tw - 12:
                try:
                    ypix_raw = txt_w.tk.call(txt_w._w, "count", "-update", "-ypixels", "1.0", "end")
                    dlines_raw = txt_w.tk.call(txt_w._w, "count", "-update", "-displaylines", "1.0", "end")
                    ypix_val = int(ypix_raw) if ypix_raw else 0
                    dlines_val = int(dlines_raw) if dlines_raw else 1
                    th = max(26, ypix_val + 8, dlines_val * 22 + 6, est_h + 10)
                except Exception:
                    th = max(26, int(est_h * 1.25) + 14)
            else:
                # 兜底：若子控件尚未拿到真实像素宽，直接按 canvas 测高估算并延后精确重排一次
                th = max(26, int(est_h * 1.25) + 14)
                needs_relayout = True

            bh = th + pad_y * 2 + footer_h
            measured.append((b, txt_w, win_id, tw, th, bh))
            total_h += bh + 12

        y = max(8, ch - total_h)

        # 第二遍：定位绘制圆角气泡并移动 Text 控件就位
        for b, txt_w, win_id, tw, th, bh in measured:
            is_user = b.role == "user"
            is_err = b.role == "error"
            is_think = b.role == "thinking"

            if is_user:
                bw = tw + pad_x * 2
                bx2 = cw - 6
                bx1 = bx2 - bw
                by1 = y
                by2 = by1 + bh
                bg_fill, bd_col = t["user_bg"], t["user_bd"]
            else:
                bw = max(tw + pad_x * 2, 196)
                bx1 = 6
                bx2 = bx1 + bw
                by1 = y
                by2 = by1 + bh
                bg_fill = self.DANGER_BG if is_err else t["bubble_bg"]
                bd_col = self.DANGER if is_err else (t["accent"] if is_think else t["bubble_bd"])

            bg_id = _draw_rounded_rect(c, bx1, by1, bx2, by2, r=16, fill=bg_fill, outline=bd_col, width=1.3)
            c.tag_lower(bg_id)
            if not is_user:
                accent_bar = self.DANGER if is_err else t["accent"]
                c.create_line(bx1 + 3, by1 + 14, bx1 + 3, by2 - 14, fill=accent_bar, width=2.4)

            c.coords(win_id, bx1 + pad_x, by1 + pad_y)
            c.itemconfigure(win_id, width=tw, height=th)
            c.tag_raise(win_id)
            if is_think:
                self._thinking_widget = txt_w

            # 底部微标 + 一键复制按钮
            if is_user:
                c.create_text(bx2 - pad_x, by2 - 12, text=b.meta, fill=self.MUTED, font=("Microsoft YaHei UI", 7), anchor="e")
            else:
                c.create_text(bx1 + pad_x, by2 - 12, text=b.meta, fill=self.MUTED, font=("Microsoft YaHei UI", 7), anchor="w")
                if not is_think:
                    copy_btn = tk.Button(
                        c,
                        text="复制",
                        bg=bg_fill,
                        fg=self.MUTED,
                        activebackground=bg_fill,
                        activeforeground=t["primary"],
                        relief="flat",
                        bd=0,
                        cursor="hand2",
                        font=("Microsoft YaHei UI", 7),
                        padx=5,
                        pady=0,
                    )
                    copy_btn.configure(command=lambda raw=b.text, btn=copy_btn: self._copy_to_clipboard(raw, btn))
                    copy_btn.bind("<MouseWheel>", self._on_chat_wheel)
                    _bind_hover(copy_btn, bg_fill, bg_fill, self.MUTED, t["primary"])
                    self._bubble_widgets.append(copy_btn)
                    c.create_window(bx2 - pad_x + 2, by2 - 12, window=copy_btn, anchor="e")

            y = by2 + 12

        content_h = max(ch, y + 10)
        self._chat_overflow = (y + 10) > ch
        c.configure(scrollregion=(0, 0, cw, content_h))
        if scroll_to_bottom:
            c.yview_moveto(1.0)
        first, last = c.yview()
        self._on_chat_yscroll(str(first), str(last))
        if needs_relayout and _relayout_attempt < 1 and self._visible:
            self._bubble_relayout_job = self.root.after(
                60,
                lambda sb=scroll_to_bottom, att=_relayout_attempt + 1: (
                    self._visible and self._render_bubbles(scroll_to_bottom=sb, _relayout_attempt=att)
                ),
            )

    def _on_chat_yscroll(self, first: str, last: str) -> None:
        sc = self.chat_scroll_canvas
        sc.delete("all")
        try:
            f0, f1 = float(first), float(last)
        except ValueError:
            return
        if f0 <= 0.001 and f1 >= 0.999:
            return
        sh = max(40, sc.winfo_height() or 300)
        t = self.THEME
        sc.create_line(4, 8, 4, sh - 8, fill=t["halo"], width=2, capstyle="round")
        y0 = 8 + f0 * (sh - 16)
        y1 = max(y0 + 24, 8 + f1 * (sh - 16))
        y1 = min(sh - 8, y1)
        sc.create_line(4, y0, 4, y1, fill=t["mid"], width=4, capstyle="round")

    def _on_chat_wheel(self, event: tk.Event) -> None:
        if not self._chat_overflow:
            return
        steps = int(-1 * (event.delta / 120)) * 2
        if steps:
            self.chat_canvas.yview_scroll(steps, "units")

    # === 动画循环（隐藏时彻底停帧 0 FPS）===

    def _start_anim(self) -> None:
        if self._anim_job is not None or not self._visible:
            return
        self._tick_anim()

    def _stop_anim(self) -> None:
        if self._anim_job is not None:
            try:
                self.root.after_cancel(self._anim_job)
            except Exception:
                pass
            self._anim_job = None

    def _sync_orb_position(self) -> None:
        if self._orb_overlay is not None and self._visible:
            try:
                ox = self.orb_canvas.winfo_rootx()
                oy = self.orb_canvas.winfo_rooty()
                self._orb_overlay.set_position(ox, oy)
            except Exception:
                pass

    def _tick_anim(self) -> None:
        if not self._visible:
            self._anim_job = None
            return

        hovering = self._orb_overlay is not None and self._orb_overlay.pointer_active
        active = self._busy or self.voice.listening
        target_tight = 0.86 if self._busy else 1.0
        target_voice = 1.0 if self.voice.listening else 0.0
        self._orb_tightness += (target_tight - self._orb_tightness) * 0.16
        self._voice_blend += (target_voice - self._voice_blend) * 0.22

        self._angle_y += 0.044 if active else 0.015
        self._angle_x = 0.34 + 0.12 * math.sin(self._pulse_phase * 0.38)
        self._pulse_phase += 0.14 if active else 0.048
        self._frame_count += 1

        t_render0 = time.perf_counter()
        if self._orb_overlay is not None:
            self._orb_overlay.step_particles(active=active)
            try:
                ox = self.orb_canvas.winfo_rootx()
                oy = self.orb_canvas.winfo_rooty()
                if ox != self._orb_overlay._screen_x or oy != self._orb_overlay._screen_y:
                    self._orb_overlay.set_position(ox, oy)
                self._orb_overlay.render_and_blit(
                    angle_y=self._angle_y,
                    angle_x=self._angle_x,
                    pulse_phase=self._pulse_phase,
                    busy=self._busy,
                    voice_blend=self._voice_blend,
                    tightness=self._orb_tightness,
                )
            except Exception:
                self._orb_overlay.destroy()
                self._orb_overlay = None
        else:
            self._sphere.step_all(
                spark_mult=2.2 if active else 0.9,
                core_mult=1.9 if active else 0.85,
                dust_mult=1.75 if active else 0.85,
            )
            self._draw_neural_orb()
        render_ms = (time.perf_counter() - t_render0) * 1000.0

        # 思考态时每 8 帧轻量刷新状态指示点，并在超过 8 秒时温和提示
        if active and self._frame_count % 8 == 0:
            self._refresh_busy_hint()
            self._draw_status_badge()

        idle_sec = time.monotonic() - self._last_interact_mono
        if self._orb_overlay is None:
            target_ms = 60
        elif active or hovering:
            target_ms = 34
        elif idle_sec < 25.0:
            target_ms = 42
        else:
            target_ms = 85
        delay_ms = max(target_ms, int(render_ms * 2.0) + 8)
        self._anim_job = self.root.after(delay_ms, self._tick_anim)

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
        self._draw_status_badge()

    def _set_placeholder(self) -> None:
        if not self.input_text.get("1.0", "end-1c").strip():
            self._placeholder_active = True
            self.input_text.delete("1.0", "end")
            self.input_text.configure(fg=self.MUTED)
            self.input_text.insert("1.0", hud_text("placeholder"))
            self._sync_input_height()

    def _clear_placeholder(self) -> None:
        if self._placeholder_active:
            self._placeholder_active = False
            self.input_text.delete("1.0", "end")
            self.input_text.configure(fg=self.FG)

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

    def _on_shift_return(self, _e: tk.Event):
        self._clear_placeholder()
        self.root.after(10, self._sync_input_height)
        return None

    def trigger_voice(self) -> None:
        active = self.voice.toggle_listen(
            on_level=lambda _lvl: None,
            on_transcript=lambda txt: self._post_ui(self._submit_text, txt, []),
            on_notice=lambda _msg: self._post_ui(
                self._add_bubble,
                "jarvis",
                "语音接口与声纹脉冲均已预留就绪，Sir。待您决定接入离线语音时告知即可。",
                f"{self._now_hm()} · 语音预留",
            ),
        )
        self.btn_voice.configure(fg=self.VOICE_ACTIVE if active else self.MUTED)

    def _handle_ipc_command(self, cmd: str) -> None:
        if cmd == "WAKE":
            self._post_ui(self.activate_window)
        elif cmd == "DECK":
            self._post_ui(self.open_cockpit)
        elif cmd == "RESET":
            self._post_ui(self.trigger_reset)
        elif cmd == "QUIT":
            self._post_ui(self.quit_app)
        elif cmd == "LANG" or cmd.startswith("LANG:"):
            # LANG（重读 .jarvis_lang）/ LANG:EN / LANG:ZH-CN（唤醒套接字已大写化）
            arg = cmd.split(":", 1)[1].strip() if ":" in cmd else ""
            self._post_ui(self.apply_language, arg or None)

    def _on_drag_start(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root, event.y_root)
        self._drag_moved = False
        self._drag_offset = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_drag_move(self, event: tk.Event) -> None:
        if not self._drag_moved and math.hypot(event.x_root - self._drag_origin[0], event.y_root - self._drag_origin[1]) < 5:
            return
        self._drag_moved = True
        x = event.x_root - self._drag_offset[0]
        y = event.y_root - self._drag_offset[1]
        self.root.geometry(f"+{x}+{y}")
        self._sync_orb_position()

    def _on_drag_end(self) -> None:
        if not self._drag_moved:
            self.activate_window()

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
        if not self._visible:
            self.show_window()
            return
        self._mark_interact()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self._sync_orb_position()
        if self._orb_overlay is not None:
            self._orb_overlay.lift()
        force_foreground(self._get_hwnd())
        self.input_text.focus_force()

    def show_window(self) -> None:
        self._mark_interact()
        self._minimizing = False
        try:
            ctx = capture_foreground_context(exclude_hwnd=self._get_hwnd())
            if ctx:
                self._prior_window_ctx = ctx
        except Exception:
            pass
        self._visible = True
        self._set_taskbar_minimized(False)
        self.root.deiconify()
        self.root.update_idletasks()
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
        self._start_anim()

    def hide_window(self) -> None:
        self._visible = False
        self._stop_anim()
        self._cancel_bubble_relayout()
        self._set_ctrl_expanded(False)
        if self._orb_overlay is not None:
            self._orb_overlay.hide_and_release()
        self.root.withdraw()
        self._set_taskbar_minimized(True)
        _trim_working_set()

    def toggle_visibility(self) -> None:
        if self._visible:
            self.hide_window()
        else:
            self.show_window()

    def _submit_from_input(self) -> None:
        prompt = "" if self._placeholder_active else self.input_text.get("1.0", "end-1c").strip()
        attachments = list(self._attachments)
        if not prompt and not attachments:
            return
        self.input_text.delete("1.0", "end")
        self._attachments.clear()
        self._render_attachments()
        self._sync_input_height()
        self._submit_text(prompt, attachments)

    def _submit_text(self, prompt: str, attachments: list[Path]) -> None:
        att_tags = " ".join(f"[{'🖼' if p.suffix.lower() in IMAGE_EXTS else '📄'}{p.name}]" for p in attachments)
        bubble_show = f"{prompt}\n{att_tags}".strip() if att_tags else prompt
        self._add_bubble("user", bubble_show, f"{self._now_hm()} · Sir")
        self._busy_since_mono = time.monotonic()
        self._slow_hint_shown = False
        ctx_hints = [self._snap_ctx_map.pop(p) for p in attachments if p in self._snap_ctx_map]
        full_prompt = "\n".join([*ctx_hints, prompt]).strip() if ctx_hints else prompt
        self.orchestrator.submit(
            full_prompt,
            on_done=lambda txt: self._post_ui(self._on_reply_done, txt),
            on_error=lambda err: self._post_ui(self._on_reply_error, err),
            attachments=attachments,
        )

    def _on_reply_done(self, text: str) -> None:
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._add_bubble("jarvis", text, f"{self._now_hm()} · {self._last_route_tag}")
        self.voice.speak_if_enabled(text)

    def _on_reply_error(self, err: str) -> None:
        self._busy_since_mono = 0.0
        self._slow_hint_shown = False
        self._add_bubble("error", hud_text("reply_error", err=err), f"{self._now_hm()} · {hud_text('logged')}")

    def _mirror_mobile_bubbles(self, q: str, a: str) -> None:
        """iPhone 快捷指令发来的对话自动同步到桌面气泡（仅在窗口可见时刷新渲染）。"""
        self._dismiss_startup_actions()
        self._bubbles.append(ChatBubble(role="user", text=q, meta=f"{self._now_hm()} · iPhone"))
        self._bubbles.append(ChatBubble(role="jarvis", text=a, meta=f"{self._now_hm()} · {self._last_route_tag}"))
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
        if getattr(self, "_ui_pump_job", None) is not None:
            try:
                self.root.after_cancel(self._ui_pump_job)
            except Exception:
                pass
            self._ui_pump_job = None
        self._stop_anim()
        self._cancel_bubble_relayout()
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
        # 优先同步强杀 SSH 反向隧道 (ssh.exe -R :47292)，让云端节点 0ms 感知本机下线并切回 DeepSeek 顶班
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
