"""Build the desktop HUD input dock, orb stage, and control capsule."""
from __future__ import annotations

import tkinter as tk

from app.hud_motion import GRID
from app.hud_voice import HudVoice
from app.hud_widgets import _Tooltip, hud_text

CHROMA_KEY = "#010203"
DOCK_INSET = 18


def build_hud_layout(self) -> None:
    def tooltip(widget, text):
        return _Tooltip(widget, text, theme=lambda: self.THEME)

    t = self.THEME
    stage = tk.Frame(self.root, bg=CHROMA_KEY)
    stage.pack(fill="both", expand=True)

    # 同轴几何：440x440 真透明粒子星核中心 X == 底部输入舱中心 X，回复流紧邻星核右侧
    dock_left = 2 * GRID
    self._dock_width = min(680, max(500, int(self._width * 0.59)))
    orb_col_w = self._orb_size + GRID
    dock_cx = dock_left + self._dock_width // 2
    left_spacer_w = max(GRID, dock_cx - orb_col_w // 2)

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
    self.prompt_glyph.pack(side="left", anchor="center", padx=(0, GRID))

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
    btn_group.pack(side="right", anchor="center", padx=(GRID, 0))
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
    self.btn_snap.pack(side="left", padx=(0, GRID))
    self._tip_snap = tooltip(self.btn_snap, hud_text("tip_snapshot"))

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
    self._tip_attach = tooltip(self.btn_attach, hud_text("tip_attachments"))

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
    self._orb_mode.add_controls(action_bar, act_cfg, tooltip)

    # 3. 星核正下方（优先锚定底部防提示栏挤压）：精简单行状态铭牌 + 折叠控制条开关胶囊「⋯」
    title_bar = tk.Frame(left_col, bg=CHROMA_KEY)
    title_bar.pack(side="bottom", pady=(2, 6))
    self._bind_drag_surface(title_bar, double_click=True)

    self.status_canvas = tk.Canvas(
        title_bar, width=226, height=34, bg=CHROMA_KEY, highlightthickness=0, bd=0, cursor="fleur"
    )
    self.status_canvas.pack(side="left", padx=(0, 6))
    self._bind_drag_surface(self.status_canvas, double_click=True)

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
