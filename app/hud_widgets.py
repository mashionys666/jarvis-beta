"""Localized HUD copy and reusable Tk widgets."""
from __future__ import annotations

import math
import threading
import time
import tkinter as tk
import webbrowser
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from tkinter import font as tkfont
from unicodedata import combining, east_asian_width

from app.config import load_dotenv, preview_reply, reply_blocks
from app.hud_motion import GRID, HudAnimation, mix_color
from core.bg_tasks import drain_bg_notifications
from core.i18n import format_text, get_lang, normalize_lang, t as _i18n_t
from core.paths import ROOT_DIR, get_data_dir
from core.render.links import safe_https_url
from core.render.markdown import (
    HEADING, INLINE_PATTERN, ORDERED_ITEM, UNORDERED_ITEM, inline_tokens, is_table_rule, starts_table, table_cells,
)


HUD_TEXTS: dict[str, dict[str, str]] = {
    "zh-CN": {
        "send": "发送 ↵",
        "act_new": "新话题",
        "act_deck": "总览",
        "welcome": "欢迎，{owner_title}。我还没有连接 AI 服务。\n打开总览舱，接好大脑，我们就能开始对话了。",
        "connect_brain": "⚡ 打开总览舱 · 1 分钟点亮大脑",
        "act_bb": "黑匣子",
        "act_hide": "后台挂起",
        "act_quit": "退出 ×",
        "status_default": "AUTO · 在线",
        "status_unconfigured": "待接入",
        "copy_selected": "复制选中内容",
        "copy_message": "复制整条内容",
        "busy_hint": "稍等，正在核对细节",
        "reset_bubble": "好，翻篇了。",
        "new_session": "新会话",
        "tray_tooltip": "{agent_name} · 在线",
        "tray_wake": "显示 / 隐藏 {agent_name}",
        "tray_cockpit": "打开总览舱",
        "tray_blackbox": "打开今日黑匣子",
        "tray_new_topic": "新话题（重置会话）",
        "tray_switch_lang": "切换语言",
        "tray_quit": "退出 {agent_name}",
        "lang_switch_target": "English",
        "reply_error": "抱歉，{owner_title}，刚才遇到一点小状况：{err}",
        "logged": "已留底",
        "copy_reply": "复制",
        "reply_copied": "已复制 ✓",
        "study_reader": "研读页",
        "study_reader_action": "精读视图 ↗",
        "study_reader_error": "研读页打开失败。",
        "expand_reply": "[展开完整内容 ▾]",
        "collapse_reply": "[收起 ▴]",
        "drop_video_unavailable": "视频能力暂未启用，目前支持直接拖入图片、PDF、Office 文档、代码文件或文件夹。",
        "tip_new": "清空上下文并自净记忆（Ctrl+N）",
        "tip_deck": "实时重扫并打开全息架构与能力驾驶舱（Ctrl+D）",
        "tip_bb": "查看今日黑匣子日志（Ctrl+L）",
        "tip_hide": "挂起隐藏窗口（保持后台驻留与手机直连隧道 · Esc）",
        "tip_quit": "彻底退出本机 {agent_name} 并断开手机隧道，切回云端顶班（Ctrl+Q）",
        "tip_send": "发送（Enter）· 换行（Shift+Enter）",
        "tip_voice": "点击麦克风开始或结束录音，或按住 F9 说话",
        "voice_title": "本地语音输入",
        "voice_enable": "启用本地语音输入？需一次性下载约 230 MB（离线识别，音频不出本机）",
        "voice_progress": "正在安装语音输入 {percent}% · 点击麦克风取消",
        "voice_cancelling": "正在取消安装…",
        "voice_cancelled": "已取消",
        "voice_ready": "语音输入已就绪，按住 F9 说话",
        "voice_opening": "正在打开麦克风…",
        "voice_preparing": "正在准备识别…",
        "voice_recording": "聆听中",
        "voice_speak": "请开始说话",
        "voice_decoding": "识别中…",
        "voice_empty": "没听清",
        "voice_permission": "麦克风访问被拒绝。请在「设置 > 隐私和安全性 > 麦克风」中允许桌面应用访问。",
        "voice_device": "无法使用麦克风。请检查默认输入设备。",
        "voice_model": "本地识别失败",
        "voice_install_error": "语音组件安装失败",
        "voice_fallback": "使用系统语音输入 (Win+H)？",
        "voice_system_error": "系统语音输入启动失败，请按 Win+H。",
        "tip_toggle": "点击展开/收起控制条（新话题 · 总览 · 黑匣子 · 挂起 · 退出）",
    },
    "en": {
        "send": "Send ↵",
        "act_new": "New Topic",
        "act_deck": "Cockpit",
        "welcome": "Welcome, {owner_title}. I haven’t connected to an AI provider yet.\nOpen the Cockpit to connect one, and we can begin.",
        "connect_brain": "⚡ Open Cockpit · Connect your AI in 1 minute",
        "act_bb": "Blackbox",
        "act_hide": "Hide",
        "act_quit": "Quit ×",
        "status_default": "AUTO · Online",
        "status_unconfigured": "Awaiting setup",
        "copy_selected": "Copy selection",
        "copy_message": "Copy entire message",
        "busy_hint": "One moment, checking the details",
        "reset_bubble": "Consider it wiped.",
        "new_session": "New session",
        "tray_tooltip": "{agent_name} · Online",
        "tray_wake": "Show / Hide {agent_name}",
        "tray_cockpit": "Open Cockpit",
        "tray_blackbox": "Open today's Blackbox",
        "tray_new_topic": "New topic (reset session)",
        "tray_switch_lang": "Switch language",
        "tray_quit": "Quit {agent_name}",
        "lang_switch_target": "中文",
        "reply_error": "Apologies, {owner_title} — a small hiccup just now: {err}",
        "logged": "Logged",
        "copy_reply": "Copy",
        "reply_copied": "Copied ✓",
        "study_reader": "Study reader",
        "study_reader_action": "Reader ↗",
        "study_reader_error": "The study reader could not be opened.",
        "expand_reply": "[Show full reply ▾]",
        "collapse_reply": "[Show less ▴]",
        "drop_video_unavailable": "Video parsing is not enabled yet — drop images, PDFs, Office docs, code files, or folders.",
        "tip_new": "Clear context and tidy memory (Ctrl+N)",
        "tip_deck": "Rescan and open the holographic architecture and skill cockpit (Ctrl+D)",
        "tip_bb": "View today's blackbox log (Ctrl+L)",
        "tip_hide": "Hide the window (stays resident with the phone tunnel · Esc)",
        "tip_quit": "Fully quit {agent_name} and drop the phone tunnel; the cloud takes over (Ctrl+Q)",
        "tip_send": "Send (Enter) · newline (Shift+Enter)",
        "tip_voice": "Click the microphone to start or stop, or hold F9 to talk",
        "voice_title": "Local voice input",
        "voice_enable": "Enable local voice input? A one-time download of about 230 MB is required. Recognition runs offline and audio stays on this device.",
        "voice_progress": "Installing voice input {percent}% · Click the mic to cancel",
        "voice_cancelling": "Cancelling installation…",
        "voice_cancelled": "Cancelled",
        "voice_ready": "Voice input is ready. Hold F9 to talk.",
        "voice_opening": "Opening mic…",
        "voice_preparing": "Preparing…",
        "voice_recording": "Listening",
        "voice_speak": "Start speaking",
        "voice_decoding": "Transcribing…",
        "voice_empty": "Didn't catch that",
        "voice_permission": "Microphone access was denied. Allow desktop apps under Settings > Privacy & security > Microphone.",
        "voice_device": "Microphone unavailable. Check your default input device.",
        "voice_model": "Local recognition failed",
        "voice_install_error": "Voice installation failed",
        "voice_fallback": "Use Windows voice typing (Win+H)?",
        "voice_system_error": "Couldn't start Windows voice typing. Press Win+H.",
        "tip_toggle": "Toggle the control bar (New Topic · Cockpit · Blackbox · Hide · Quit)",
    },
}


def hud_text(key: str, lang: str | None = None, **kwargs) -> str:
    """HUD 本地化文案（每次调用实时读取语言，支持热切换）；缺失回退 zh-CN。"""
    eff = normalize_lang(lang) if lang else get_lang()
    val = HUD_TEXTS.get(eff, {}).get(key, HUD_TEXTS["zh-CN"].get(key))
    if val is None:
        locale_key = f"hud.{key}"
        val = _i18n_t(locale_key, eff, **kwargs)
        return key if val == locale_key else val
    return format_text(val, kwargs)


def _tray_label(ui_key: str, hud_key: str, lang: str) -> str:
    v = _i18n_t(ui_key, lang)
    return hud_text(hud_key, lang) if v == ui_key else v


def build_tray_menu_items(lang: str | None = None, *, orb: bool = False) -> list[tuple[int, str]]:
    """构建托盘右键菜单项 ``(命令 ID, 文案)``，命令 ID 为 0 表示分隔线；每次弹出时实时取语言。"""
    eff = normalize_lang(lang) if lang else get_lang()
    switch = f"{_tray_label('tray.switch_lang', 'tray_switch_lang', eff)} -> {hud_text('lang_switch_target', eff)}"
    return [
        (1001, _tray_label("tray.wake_hud", "tray_wake", eff)),
        (1002, _tray_label("tray.open_cockpit", "tray_cockpit", eff)),
        (1003, hud_text("tray_blackbox", eff)),
        (1004, _tray_label("tray.new_topic", "tray_new_topic", eff)),
        (1006, switch),
        *([(1007, hud_text("tray_orb_recover", eff)),
           (1008, hud_text("tray_orb_toggle", eff)),
           (1009, hud_text("tray_orb_dnd", eff))] if orb else []),
        (0, ""),
        (1005, _tray_label("tray.quit", "tray_quit", eff)),
    ]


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


def _make_startup_pill(
    parent: tk.Frame, label: str, action: Callable[[], None], theme: dict, *, stretch: bool,
) -> tk.Canvas:
    pill = tk.Canvas(parent, bg=parent.cget("bg"), highlightthickness=0, bd=0, cursor="hand2")
    button = tk.Button(
        pill, text=label, command=action, bg=theme["BTN"], fg=theme["FG"],
        activebackground=theme["INPUT"], activeforeground=theme["FG"],
        bd=0, padx=0, pady=0, relief="flat", cursor="hand2", font=("Microsoft YaHei UI", 9),
    )
    pill.configure(width=1 if stretch else button.winfo_reqwidth() + 20, height=button.winfo_reqheight() + 6)
    window = pill.create_window(0, 0, window=button)

    def resize(event: tk.Event) -> None:
        w, h = event.width, event.height
        wrap = max(1, w - 20)
        if stretch and wrap != int(str(button.cget("wraplength"))):
            button.configure(wraplength=wrap)
            pill.configure(height=button.winfo_reqheight() + 6)
        pill.delete("pill_bg")
        _draw_rounded_rect(pill, 1, 1, w - 1, h - 1, r=h // 2, fill=theme["BTN"],
                           outline=theme["dim"], tags="pill_bg")
        pill.tag_lower("pill_bg")
        pill.coords(window, w // 2, h // 2)

    pill.bind("<Configure>", resize)
    pill.bind("<ButtonRelease-1>", lambda _event: action())
    return pill


class _Tooltip:
    """轻量悬停提示胶囊（零外部依赖，支持置顶悬浮窗）。"""

    def __init__(
        self,
        widget: tk.Widget,
        text: str,
        delay_ms: int = 420,
        *,
        theme: Callable[[], dict] | None = None,
    ) -> None:
        self._widget = widget
        self._text = text
        self._delay_ms = delay_ms
        self._theme = theme
        self._job: str | None = None
        self._win: tk.Toplevel | None = None
        self._label: tk.Label | None = None
        widget._hud_tooltip = self
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def set_text(self, text: str) -> None:
        self._text = text
        if self._label is not None:
            self._label.configure(text=text)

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
        from app.hud_theme import HUD_THEMES

        self._job = None
        if self._win is not None or not self._widget.winfo_exists():
            return
        try:
            x = self._widget.winfo_rootx() + self._widget.winfo_width() // 2
            y = self._widget.winfo_rooty() - 28
            win = tk.Toplevel(self._widget)
            self._win = win
            win.wm_overrideredirect(True)
            win.attributes("-topmost", True)
            lbl = tk.Label(
                win,
                text=self._text,
                font=("Microsoft YaHei UI", 8),
                padx=8,
                pady=3,
            )
            self._label = lbl
            self._apply_theme(self._theme() if self._theme is not None else HUD_THEMES["standard"])
            lbl.pack(padx=1, pady=1)
            win.update_idletasks()
            tw = win.winfo_reqwidth()
            win.wm_geometry(f"+{max(8, x - tw // 2)}+{max(8, y)}")
        except Exception:
            self._hide()

    def _apply_theme(self, theme: dict) -> None:
        if self._win is not None and self._label is not None:
            self._win.configure(bg=theme["tooltip_border"])
            self._label.configure(bg=theme["tooltip_bg"], fg=theme["tooltip_fg"])

    def _hide(self, _e: tk.Event | None = None) -> None:
        self._cancel()
        if self._win is not None:
            win = self._win
            self._win = None
            self._label = None
            try:
                win.destroy()
            except Exception:
                pass


def _bind_hover(
    widget: tk.Widget,
    normal_bg: str,
    hover_bg: str,
    normal_fg: str | None = None,
    hover_fg: str | None = None,
) -> None:
    colors = ((normal_bg, normal_fg), (hover_bg, hover_fg))
    if hasattr(widget, "_hover_animation"):
        widget._hover_animation.cancel()
        widget._hover_colors = colors
        if widget._hovered:
            _animate_hover(widget, True)
        return

    animation = widget._hover_animation = HudAnimation(widget)
    widget._hover_colors = colors
    widget._hovered = False
    widget.bind("<Enter>", lambda _e: _animate_hover(widget, True), add="+")
    widget.bind("<Leave>", lambda _e: _animate_hover(widget, False), add="+")
    widget.bind("<Destroy>", lambda _e: animation.cancel(), add="+")


def _animate_hover(widget: tk.Widget, hovered: bool) -> None:
    widget._hovered = hovered
    bg, fg = widget._hover_colors[hovered]
    target = {"bg": bg}
    if fg is not None:
        target["fg"] = fg
    original = {option: widget.cget(option) for option in target}

    def paint(progress):
        widget.configure(**{
            option: mix_color(widget, original[option], color, progress) for option, color in target.items()
        })

    widget._hover_animation.start(120, paint)


def _fade_bubble(canvas, background, text, fill, outline) -> None:
    origin = canvas.cget("bg")
    foreground = text.cget("fg")
    colors = [
        (tag, key, value)
        for tag in text.tag_names() if tag != "sel"
        for key in ("foreground", "background")
        if (value := text.tag_cget(tag, key))
    ]
    animation = HudAnimation(text)
    text.bind("<Destroy>", lambda _e: animation.cancel(), add="+")

    def paint(progress):
        background_color = mix_color(canvas, origin, fill, progress)
        canvas.itemconfigure(background, fill=background_color, outline=mix_color(canvas, origin, outline, progress))
        text.configure(bg=background_color, fg=mix_color(text, origin, foreground, progress))
        for tag, key, color in colors:
            text.tag_configure(tag, **{key: mix_color(text, origin, color, progress)})

    animation.start(120, paint)


_INLINE_MD_RE = INLINE_PATTERN


def _bind_markdown_action(txt_w: tk.Text, begin: str, action: Callable[[], object]) -> None:
    tag = f"markdown_action_{len(txt_w.tag_names())}"
    txt_w.tag_add(tag, begin, "end-1c")

    def activate(_event: tk.Event) -> str:
        action()
        return "break"

    txt_w.tag_bind(tag, "<Button-1>", activate)
    txt_w.tag_bind(tag, "<Enter>", lambda _event: txt_w.configure(cursor="hand2"))
    txt_w.tag_bind(tag, "<Leave>", lambda _event: txt_w.configure(cursor="xterm"))


def _insert_inline(txt_w: tk.Text, line: str, base_tag: str = "") -> None:
    for kind, value, target in inline_tokens(line):
        style = kind if kind in {"bold", "code", "emphasis"} else ""
        if kind == "link" and (url := safe_https_url(target)):
            _insert_link(txt_w, value, url, base_tag)
        else:
            tags = tuple(tag for tag in (base_tag, style) if tag)
            txt_w.insert("end", value, tags)


def _insert_link(txt_w: tk.Text, text: str, url: str, base_tag: str) -> None:
    begin = txt_w.index("end-1c")
    txt_w.insert("end", text, (base_tag, "link") if base_tag else "link")
    _bind_markdown_action(txt_w, begin, lambda: webbrowser.open(url))


def _cell_columns(value: str) -> int:
    return sum(0 if combining(char) else 2 if east_asian_width(char) in "WF" else 1 for char in value)


def _table_cell_parts(value: str) -> list[tuple[str, str]]:
    return [(text, (safe_https_url(target) or "") if kind == "link" else "")
            for kind, text, target in inline_tokens(value)]


def _wrap_table_cell(parts: list[tuple[str, str]], width: int) -> list[list[tuple[str, str]]]:
    rows: list[list[tuple[str, str]]] = [[]]
    columns = 0
    for text, url in parts:
        start = 0
        for index, char in enumerate(text):
            size = _cell_columns(char)
            if columns + size > width:
                if start < index:
                    rows[-1].append((text[start:index], url))
                rows.append([])
                start = index
                columns = 0
            columns += size
        if start < len(text):
            rows[-1].append((text[start:], url))
    return rows


def _table_display_lines(block: list[str], columns: int) -> Iterator[tuple[list[tuple[str, str]], str]]:
    rows = [table_cells(line) for line in block]
    rows = [[_table_cell_parts(cell) for cell in row] for row in rows if row and not is_table_rule(row)]
    if not rows:
        return
    count = max(map(len, rows))
    rows = [row + [[]] * (count - len(row)) for row in rows]
    widths = [max(2, *(sum(_cell_columns(text) for text, _ in cell) for cell in cells))
              for cells in zip(*rows)]
    excess = sum(widths) + (count - 1) * 3 - columns
    while excess > 0:
        index = widths.index(max(widths))
        if widths[index] <= 2:
            break
        widths[index] -= 1
        excess -= 1

    for index, row in enumerate(rows):
        cells = [_wrap_table_cell(value, width) for value, width in zip(row, widths)]
        tag = "table_heading" if index == 0 else "table"
        for line in range(max(map(len, cells))):
            parts: list[tuple[str, str]] = []
            for column, (cell, width) in enumerate(zip(cells, widths)):
                values = cell[line] if line < len(cell) else []
                parts.extend(values)
                if column < count - 1:
                    padding = width - sum(_cell_columns(text) for text, _ in values)
                    parts.append((" " * padding + " │ ", ""))
            yield parts, tag
        if index == 0 and len(rows) > 1:
            yield [("─┼─".join("─" * width for width in widths), "")], "table"


def _insert_markdown_text(
    txt_w: tk.Text,
    raw_text: str,
    *,
    images: tuple[Path, ...] = (),
    image_width: int = 425,
    table_columns: int = 52,
    on_reader: Callable[[], object] | None = None,
) -> None:
    """Render reply text and local images in a selectable Tk Text widget."""
    first = True

    def new_line() -> None:
        nonlocal first
        if not first:
            txt_w.insert("end", "\n")
        first = False

    for kind, block in reply_blocks(raw_text.splitlines()):
        index = 0
        while index < len(block):
            line = block[index]
            if kind == "table" or (kind != "code" and starts_table(block, index)):
                end = index + 1
                while end < len(block) and "|" in block[end]:
                    end += 1
                for parts, tag in _table_display_lines(block[index:end], table_columns):
                    new_line()
                    for text, url in parts:
                        if url:
                            _insert_link(txt_w, text, url, tag)
                        else:
                            txt_w.insert("end", text, tag)
                index = end
                continue
            new_line()
            if kind == "code":
                txt_w.insert("end", line, "code")
            elif heading := HEADING.fullmatch(line):
                tag = "heading" if len(heading[1]) <= 2 else "subheading"
                _insert_inline(txt_w, heading[2], tag)
            else:
                if numbered := ORDERED_ITEM.match(line):
                    txt_w.insert("end", numbered[1] + numbered[2] + " ", "bullet")
                    line = line[numbered.end():]
                elif bullet := UNORDERED_ITEM.match(line):
                    txt_w.insert("end", "• ", "bullet")
                    line = line[bullet.end():]
                _insert_inline(txt_w, line)
            index += 1

    if not images:
        return
    try:
        from PIL import Image, ImageTk
    except ImportError:
        return
    photos = getattr(txt_w, "_jarvis_photos", [])
    txt_w._jarvis_photos = photos
    for path in images:
        try:
            with Image.open(path) as graphic:
                graphic.thumbnail((image_width, 520), Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(graphic, master=txt_w)
            new_line()
            begin = txt_w.index("end-1c")
            txt_w.image_create("end", image=photo, align="center", pady=6)
            photos.append(photo)
            if on_reader is not None:
                _bind_markdown_action(txt_w, begin, on_reader)
        except (OSError, ValueError, tk.TclError):
            continue


@dataclass
class ChatBubble:
    role: str  # "user" | "jarvis" | "error" | "thinking"
    text: str
    meta: str
    expanded: bool = False
    raw_markdown: str | None = None
    images: tuple[Path, ...] = ()
    appeared_at: float = 0.0

    @property
    def reader_text(self) -> str:
        return self.raw_markdown or self.text

    @property
    def has_reader(self) -> bool:
        if self.role != "jarvis":
            return False
        if self.images:
            return True
        from core.render.study_reader import needs_study_reader

        return needs_study_reader(self.reader_text)

    @property
    def collapsible(self) -> bool:
        return self.role == "jarvis" and (len(self.text) > 650 or len(self.text.splitlines()) > 12)

    @property
    def display_text(self) -> str:
        return preview_reply(self.text) if self.collapsible and not self.expanded else self.text


class _HudChatWidgets:
    """Render the HUD controls and scrolling chat bubbles."""

    def _draw_ctrl_pill(self) -> None:
        c = self.ctrl_canvas
        t = self.THEME
        self._action_bar.update_idletasks()
        rw = self._action_bar.winfo_reqwidth()
        rh = self._action_bar.winfo_reqheight()
        w = max(220, rw + 2 * GRID)
        h = max(30, rh + GRID)
        c.configure(width=w, height=h)
        c.delete("pill_bg")
        _draw_rounded_rect(c, 1, 1, w - 1, h - 1, r=h // 2, fill=self.DOCK_BG, outline=t["dim"], width=1.2, tags="pill_bg")
        c.tag_lower("pill_bg")
        c.coords(self.ctrl_win_id, w // 2, h // 2)

    def _draw_ctrl_toggle(self) -> None:
        c = self.ctrl_toggle_canvas
        c.delete("all")
        t = self.THEME
        hover = self._toggle_hover_amount
        level = 1.0 if self._ctrl_expanded else hover
        fill = mix_color(c, self.DOCK_BG, t["pill_active"], level)
        bd = t["accent"] if self._ctrl_expanded else mix_color(c, t["dim"], t["primary"], hover)
        fg = mix_color(c, self.MUTED, t["bright"], level)
        _draw_rounded_rect(c, 2, 2, 32, 32, r=15, fill=fill, outline=bd, width=1.1)
        glyph = "▴" if self._ctrl_expanded else "⋯"
        c.create_text(17, 17, text=glyph, fill=fg, font=("Segoe UI Semibold", 10))

    def _set_toggle_hover(self, hovered: bool) -> None:
        if self._orb_mode.suspended is True:
            return
        initial = self._toggle_hover_amount

        def paint(progress):
            self._toggle_hover_amount = initial + (float(hovered) - initial) * progress
            self._draw_ctrl_toggle()

        self._toggle_anim.start(120, paint)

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
        if getattr(getattr(self, "_orb_mode", None), "suspended", False) is True:
            return
        c = self.status_canvas
        c.delete("all")
        t = self.THEME
        bd = t["accent"] if self._busy else t["dim"]
        _draw_rounded_rect(c, 2, 2, 224, 32, r=15, fill=self.DOCK_BG, outline=bd, width=1.1)
        dot_col = self.VOICE_ACTIVE if self.voice.listening else t["accent"]
        if self._busy and not self.voice.listening:
            from app.hud_orb import _lerp_hex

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

    def _on_progress(self, text: str) -> None:
        if self._busy:
            self._slow_hint_shown = True
            self._status_text = text
            self._draw_status_badge()
            if not self._bubbles or self._bubbles[-1].role != "thinking" or self._bubbles[-1].text != text:
                self._add_bubble("thinking", text, "")

    def _show_bg_notifications(self) -> bool:
        if not self._visible or self._busy:
            return False
        try:
            pending = drain_bg_notifications()
        except (OSError, ValueError):
            return False
        for item in pending:
            if isinstance(item, str):
                self._add_bubble("jarvis", item, self._now_hm())
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                self._add_bubble(
                    "jarvis", item["text"], self._now_hm(),
                    raw_markdown=item.get("raw_markdown"), images=item.get("images"),
                )
        return bool(pending)

    @staticmethod
    def _is_brain_lit() -> bool:
        from core.skill_registry import is_skill_lit

        return is_skill_lit("core.brain")

    def _idle_status_text(self) -> str:
        key = "status_default" if getattr(self, "_brain_lit", True) else "status_unconfigured"
        return hud_text(key, self._ui_lang)

    def _reload_hud_config(self, force: bool = False) -> None:
        data = get_data_dir(auto_bootstrap=False)
        from core.user_theme import RESET_FILENAME, THEME_FILENAME

        theme_paths = (data / THEME_FILENAME, data / RESET_FILENAME)
        candidates = (
            *theme_paths, data / ".env", ROOT_DIR / ".env", data / "brain_config.json",
            ROOT_DIR / "instance" / "brain_config.json", ROOT_DIR / "app" / ".brain_config.json",
            data / "memory" / ".agent_identity.json", data / "memory" / ".peer_settings.json",
        )
        mtimes = {}
        for path in dict.fromkeys(candidates):
            try:
                mtimes[path] = path.stat().st_mtime_ns
            except OSError:
                mtimes[path] = None
        previous = getattr(self, "_hud_config_mtimes", {})
        if not force and mtimes == previous:
            return

        load_dotenv()
        self._refresh_peer_profile()
        if getattr(self, "_peer_bridge", None) is not None:
            self._peer_bridge.notify_settings_changed()
        brain_lit = self._is_brain_lit()
        if self._brain_lit != brain_lit:
            self._brain_lit = brain_lit
            if not self._busy:
                self._status_text = self._idle_status_text()
            if self._startup_mode is not None:
                welcome = hud_text("welcome", self._ui_lang)
                self._startup_mode = "starters" if brain_lit else "welcome"
                if brain_lit and self._bubbles and self._bubbles[0].text == welcome:
                    self._bubbles.pop(0)
                    self._render_bubbles()
                elif not brain_lit and not self._bubbles:
                    self._add_bubble("jarvis", welcome, self._now_hm())
                self._render_startup_actions()
            self._sync_orb_activity()
            self._draw_status_badge()
        self._hud_config_mtimes = mtimes
        if any(mtimes[path] != previous.get(path) for path in theme_paths):
            self._retheme(self._theme_name)

    @staticmethod
    def _bind_readonly_bubble(widget: tk.Text, text: str, lang: str) -> None:
        def copy(value: str) -> None:
            widget.clipboard_clear()
            widget.clipboard_append(value)

        def copy_selected() -> str:
            if widget.tag_ranges("sel"):
                copy(widget.get("sel.first", "sel.last"))
            return "break"

        def on_key(event: tk.Event) -> str | None:
            key = event.keysym.lower()
            if event.state & 0x4:
                if key in ("c", "insert") and not event.state & 0x9:
                    return copy_selected()
                if key == "a" and not event.state & 0x9:
                    widget.tag_add("sel", "1.0", "end-1c")
                    return "break"
            if key in ("left", "right", "up", "down", "home", "end", "prior", "next"):
                return None
            return "break"

        menu = tk.Menu(widget, tearoff=False)
        menu.add_command(label=hud_text("copy_selected", lang), command=copy_selected)
        menu.add_command(label=hud_text("copy_message", lang), command=lambda: copy(text))

        def open_menu(event: tk.Event) -> str:
            menu.entryconfigure(0, state="normal" if widget.tag_ranges("sel") else "disabled")
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
            return "break"

        widget.bind("<ButtonPress-1>", lambda _event: widget.focus_set(), add="+")
        widget.bind("<Key>", on_key)
        widget.bind("<<Copy>>", lambda _event: copy_selected())
        for sequence in ("<<Paste>>", "<<Cut>>", "<<Clear>>", "<<PasteSelection>>", "<<Undo>>",
                         "<<Redo>>", "<BackSpace>", "<Delete>", "<Button-2>", "<ButtonRelease-2>"):
            widget.bind(sequence, lambda _event: "break")
        widget.bind("<Button-3>", open_menu)

    def _copy_to_clipboard(self, text: str, btn: tk.Button) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            btn.configure(text=hud_text("reply_copied", self._ui_lang), fg=self.THEME["voice"])
            self.root.after(1200, lambda: btn.winfo_exists() and btn.configure(
                text=hud_text("copy_reply", self._ui_lang), fg=self.THEME["MUTED"],
            ))
        except tk.TclError:
            pass

    def _open_bubble_reader(self, bubble: ChatBubble) -> None:
        def open_reader() -> None:
            from app.cockpit_window import open_study_reader
            from core.render.study_reader import study_reader_title

            title = study_reader_title(bubble.reader_text, hud_text("study_reader", self._ui_lang))
            try:
                open_study_reader(title, bubble.reader_text, bubble.images)
            except (OSError, ValueError):
                self._post_ui(self._add_bubble, "error", hud_text("study_reader_error", self._ui_lang), self._now_hm())

        threading.Thread(target=open_reader, name="JarvisStudyReaderOpen", daemon=True).start()

    def _toggle_bubble(self, bubble: ChatBubble) -> None:
        bubble.expanded = not bubble.expanded
        self._render_bubbles()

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
        old_top = c.canvasy(0)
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
        pad_x = 2 * GRID
        pad_y = GRID
        footer_h = 22
        table_font = tkfont.Font(root=c, family="Consolas", size=9)
        table_cell_width = max(1, table_font.measure("0" * 10) / 10)

        # 第一遍：构造只读 Text 并强制同步折行测算真实像素高度（彻底杜绝长回复截断）
        measured: list[tuple[ChatBubble, tk.Text, int, int, int, int, bool]] = []
        total_h = 12
        needs_relayout = False
        for b in self._bubbles:
            is_user = b.role == "user"
            is_err = b.role == "error"
            is_think = b.role == "thinking"

            if is_user:
                bg_fill, txt_col = t["user_bg"], t["FG"]
            else:
                bg_fill = t["danger_bg"] if is_err else t["bubble_bg"]
                txt_col = t["danger"] if is_err else (t["FG_SOFT"] if is_think else t["FG"])

            # 估算水平气泡宽（为粗体/行内代码留足横向余量）
            display_text = b.display_text
            plain_probe = display_text.replace("**", "").replace("`", "")
            tmp_id = c.create_text(0, 0, text=plain_probe, font=("Microsoft YaHei UI", 10), width=max_text_w, anchor="nw")
            bbox = c.bbox(tmp_id)
            c.delete(tmp_id)
            est_w = (bbox[2] - bbox[0]) if bbox else 120
            est_h = (bbox[3] - bbox[1]) if bbox else 24
            has_reader = b.has_reader
            tw = max_text_w if has_reader else max(110, min(max_text_w, est_w + 26))

            txt_w = tk.Text(
                c,
                bg=bg_fill,
                fg=txt_col,
                selectbackground=t["SELECT"],
                selectforeground=t["FG"],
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
                state="normal",
                insertwidth=0,
            )
            txt_w.tag_configure("bold", font=("Microsoft YaHei UI", 10, "bold"), foreground=t["FG"])
            txt_w.tag_configure("code", font=("Consolas", 9), background=t["code_bg"], foreground=t["code_fg"])
            txt_w.tag_configure("bullet", foreground=t["primary"], font=("Microsoft YaHei UI", 10, "bold"))
            txt_w.tag_configure("heading", font=("Microsoft YaHei UI", 13, "bold"), foreground=t["primary"], spacing1=7)
            txt_w.tag_configure("subheading", font=("Microsoft YaHei UI", 11, "bold"), foreground=t["primary"], spacing1=4)
            txt_w.tag_configure("emphasis", font=("Microsoft YaHei UI", 10, "italic"))
            txt_w.tag_configure("table", font=("Consolas", 9), foreground=t["FG"], wrap="none")
            txt_w.tag_configure("table_heading", font=("Consolas", 9), foreground=t["primary"], wrap="none")
            txt_w.tag_configure("link", underline=True, foreground=t["primary"], background=t["code_bg"])

            if is_user or is_err or is_think:
                txt_w.insert("1.0", display_text)
            else:
                _insert_markdown_text(
                    txt_w, display_text, images=b.images, image_width=tw - 4,
                    table_columns=max(8, int((tw - 8) / table_cell_width)),
                    on_reader=(lambda bubble=b: self._open_bubble_reader(bubble)) if has_reader else None,
                )
            self._bind_readonly_bubble(txt_w, b.reader_text, self._ui_lang)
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
            measured.append((b, txt_w, win_id, tw, th, bh, has_reader))
            total_h += bh + 12

        y = max(GRID, ch - total_h)

        # 第二遍：定位绘制圆角气泡并移动 Text 控件就位
        for b, txt_w, win_id, tw, th, bh, has_reader in measured:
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
                bw = max(tw + pad_x * 2, 320 if b.collapsible else 196)
                bx1 = 6
                bx2 = bx1 + bw
                by1 = y
                by2 = by1 + bh
                bg_fill = t["danger_bg"] if is_err else t["bubble_bg"]
                bd_col = t["danger"] if is_err else (t["accent"] if is_think else t["bubble_bd"])

            bg_id = _draw_rounded_rect(c, bx1, by1, bx2, by2, r=16, fill=bg_fill, outline=bd_col, width=1.3)
            c.tag_lower(bg_id)
            if not is_user:
                accent_bar = t["danger"] if is_err else t["accent"]
                c.create_line(bx1 + 3, by1 + 14, bx1 + 3, by2 - 14, fill=accent_bar, width=2.4)

            c.coords(win_id, bx1 + pad_x, by1 + pad_y)
            c.itemconfigure(win_id, width=tw, height=th)
            c.tag_raise(win_id)
            if is_think:
                self._thinking_widget = txt_w

            # 底部微标 + 一键复制按钮
            if is_user:
                c.create_text(bx2 - pad_x, by2 - 12, text=b.meta, fill=t["MUTED"], font=("Microsoft YaHei UI", 7), anchor="e")
            else:
                c.create_text(bx1 + pad_x, by2 - 12, text=b.meta, fill=t["MUTED"], font=("Microsoft YaHei UI", 7), anchor="w")
                if not is_think:
                    copy_btn = tk.Button(
                        c,
                        text=hud_text("copy_reply", self._ui_lang),
                        bg=bg_fill,
                        fg=t["MUTED"],
                        activebackground=bg_fill,
                        activeforeground=t["primary"],
                        relief="flat",
                        bd=0,
                        cursor="hand2",
                        font=("Microsoft YaHei UI", 7),
                        padx=5,
                        pady=0,
                    )
                    copy_btn.configure(command=lambda raw=b.reader_text, btn=copy_btn: self._copy_to_clipboard(raw, btn))
                    copy_btn.bind("<MouseWheel>", self._on_chat_wheel)
                    _bind_hover(copy_btn, bg_fill, bg_fill, t["MUTED"], t["primary"])
                    self._bubble_widgets.append(copy_btn)
                    c.create_window(bx2 - pad_x + 2, by2 - 12, window=copy_btn, anchor="e")
                    footer_offset = copy_btn.winfo_reqwidth()
                    if b.collapsible:
                        toggle_btn = tk.Button(
                            c,
                            text=hud_text("collapse_reply" if b.expanded else "expand_reply", self._ui_lang),
                            command=lambda bubble=b: self._toggle_bubble(bubble),
                            bg=bg_fill, fg=t["primary"],
                            activebackground=bg_fill, activeforeground=t["FG"],
                            relief="flat", bd=0, cursor="hand2", font=("Microsoft YaHei UI", 7),
                            padx=5, pady=0,
                        )
                        toggle_btn.bind("<MouseWheel>", self._on_chat_wheel)
                        _bind_hover(toggle_btn, bg_fill, bg_fill, t["primary"], t["bright"])
                        self._bubble_widgets.append(toggle_btn)
                        c.create_window(bx2 - pad_x - footer_offset, by2 - 12, window=toggle_btn, anchor="e")
                        footer_offset += toggle_btn.winfo_reqwidth()
                    if has_reader:
                        reader_btn = tk.Button(
                            c, text=hud_text("study_reader_action", self._ui_lang),
                            command=lambda bubble=b: self._open_bubble_reader(bubble),
                            bg=bg_fill, fg=t["primary"], activebackground=bg_fill, activeforeground=t["FG"],
                            relief="flat", bd=0, cursor="hand2", font=("Microsoft YaHei UI", 7), padx=5, pady=0,
                        )
                        reader_btn.bind("<MouseWheel>", self._on_chat_wheel)
                        _bind_hover(reader_btn, bg_fill, bg_fill, t["primary"], t["bright"])
                        self._bubble_widgets.append(reader_btn)
                        c.create_window(bx2 - pad_x - footer_offset - 2, by2 - 12, window=reader_btn, anchor="e")

            if time.monotonic() - b.appeared_at < 0.12:
                _fade_bubble(c, bg_id, txt_w, bg_fill, bd_col)
            y = by2 + 12

        content_h = max(ch, y + 10)
        self._chat_overflow = (y + 10) > ch
        c.configure(scrollregion=(0, 0, cw, content_h))
        c.yview_moveto(1.0 if scroll_to_bottom else max(0, old_top) / content_h)
        first, last = c.yview()
        self._on_chat_yscroll(str(first), str(last))
        if needs_relayout and _relayout_attempt < 1 and self._visible:
            self._bubble_relayout_job = self.root.after(
                60,
                lambda sb=scroll_to_bottom, att=_relayout_attempt + 1: (
                    self._visible and self._render_bubbles(scroll_to_bottom=sb, _relayout_attempt=att)
                ),
            )

    def _bind_chat_scrollbar(self) -> None:
        scrollbar = self.chat_scroll_canvas
        self._scroll_drag_offset = None
        scrollbar.bind("<ButtonPress-1>", self._press_chat_scrollbar)
        scrollbar.bind("<B1-Motion>", self._drag_chat_scrollbar)
        scrollbar.bind("<ButtonRelease-1>", self._release_chat_scrollbar)
        scrollbar.bind("<MouseWheel>", self._on_chat_wheel)
        scrollbar.bind("<Configure>", lambda _event: self._on_chat_yscroll(*self.chat_canvas.yview()))

    def _press_chat_scrollbar(self, event: tk.Event) -> None:
        metrics = getattr(self, "_chat_scroll_metrics", None)
        if metrics is None:
            return
        _, _, y0, y1, _ = metrics
        on_thumb = y0 - 4 <= event.y <= y1 + 4
        self._scroll_drag_offset = event.y - y0 if on_thumb else (y1 - y0) / 2
        if not on_thumb:
            self._drag_chat_scrollbar(event)

    def _drag_chat_scrollbar(self, event: tk.Event) -> None:
        metrics = getattr(self, "_chat_scroll_metrics", None)
        if metrics is None or self._scroll_drag_offset is None:
            return
        first, last, y0, y1, track_h = metrics
        travel = track_h - (y1 - y0)
        if travel > 0:
            progress = (event.y - self._scroll_drag_offset - 8) / travel
            self.chat_canvas.yview_moveto(max(0.0, min(1.0, progress)) * (1.0 - (last - first)))

    def _release_chat_scrollbar(self, _event: tk.Event) -> None:
        self._scroll_drag_offset = None

    def _on_chat_yscroll(self, first: str, last: str) -> None:
        sc = self.chat_scroll_canvas
        sc.delete("all")
        self._chat_scroll_metrics = None
        f0, f1 = float(first), float(last)
        visible = f1 - f0
        sc.configure(cursor="hand2" if visible < 0.999 else "")
        if visible >= 0.999:
            return
        track_h = max(40, sc.winfo_height()) - 16
        thumb_h = min(track_h, max(24, visible * track_h))
        y0 = 8 + f0 / (1 - visible) * (track_h - thumb_h)
        y1 = y0 + thumb_h
        self._chat_scroll_metrics = f0, f1, y0, y1, track_h
        sc.create_rectangle(0, 0, 12, sc.winfo_height(), outline="", fill=self.THEME["orb_bg"])
        sc.create_line(6, 8, 6, 8 + track_h, fill=self.THEME["halo"], width=2, capstyle="round")
        sc.create_line(6, y0, 6, y1, fill=self.THEME["scroll_thumb"], width=4, capstyle="round")

    def _on_chat_wheel(self, event: tk.Event) -> None:
        if not self._chat_overflow:
            return
        steps = int(-1 * (event.delta / 120)) * 2
        if steps:
            self.chat_canvas.yview_scroll(steps * 24, "units")
