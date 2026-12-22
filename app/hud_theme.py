"""Desktop HUD palettes and live widget color updates."""

from __future__ import annotations

import sys
from importlib import reload
from pathlib import Path

from app.composer_actions import COMPOSER_ACTIONS
from app.hud_widgets import _bind_hover
from core.theme import resolve_theme
from core.user_theme import get_custom_hud_overrides


HUD_THEMES = {
    "standard": {
        "primary": "#7DD3FC", "accent": "#38BDF8", "bright": "#E0F2FE",
        "mid": "#2E6FA3", "dim": "#193552", "halo": "#11263D", "orb_bg": "#091320",
        "pill_active": "#163552", "pill_hover": "#1E4970",
        "bubble_bg": "#0D1A2B", "bubble_bd": "#285078", "user_bg": "#12263F", "user_bd": "#5CAAD8",
        "code_bg": "#162E4A", "code_fg": "#A5E8FF",
        "DOCK": "#0A1524", "INPUT": "#0F1E32", "BTN": "#13263E",
        "FG": "#F0F7FF", "FG_SOFT": "#BED8F0", "MUTED": "#7697B8", "SELECT": "#214970",
        "send_bg": "#38BDF8", "send_text": "#04121F", "send_hover": "#7DD3FC",
        "voice": "#5EEAD4",
        "danger": "#FB7185", "danger_bg": "#2A1320", "danger_hover": "#FDA4AF",
        "tooltip_bg": "#0B1626", "tooltip_border": "#2A527A", "tooltip_fg": "#D8EEFF",
        "scroll_thumb": "#2E6FA3",
        "orb_hit": "#060C14", "orb_glow_bg": "#040A14", "orb_glow_voice_bg": "#040E10",
        "orb_voice_dim": "#1C4B3F", "orb_voice_bright": "#D5FFF8",
        "orb_voice_halo": "#0B2928", "orb_voice_mid": "#38B8AA",
        "orb_depth": ("#10243C", "#18395B", "#235480", "#357BB0", "#55B2E6", "#8EDBFF", "#E6F7FF"),
        "orb_voice_depth": ("#0D2928", "#13423F", "#1B635E", "#268C83", "#38B8AA", "#6EE7D8", "#D5FFF8"),
        "orb_glow_idle": ("#08162A", "#123E68", "#2C80C0", "#92E0FF", "#E0F4FF"),
        "orb_glow_busy": ("#0A1C36", "#185288", "#3EA0E4", "#B2ECFF", "#F0FAFF"),
        "orb_glow_voice": ("#082022", "#105652", "#289E92", "#82F0E0", "#DCFFF8"),
    },
    "sovereign": {
        "primary": "#F7C95C", "accent": "#E8931E", "bright": "#FFF6D6",
        "mid": "#C16D41", "dim": "#493039", "halo": "#442235", "orb_bg": "#170F12",
        "prism": "#BC9FF6", "sunset": "#FF9980",
        "pill_active": "#392534", "pill_hover": "#4D3141",
        "bubble_bg": "#15131D", "bubble_bd": "#59404A", "user_bg": "#2C232A", "user_bd": "#E5A93B",
        "code_bg": "#342938", "code_fg": "#FFD69C",
        "DOCK": "#16121B", "INPUT": "#1B1824", "BTN": "#291F29",
        "FG": "#FFF8ED", "FG_SOFT": "#EEDDD3", "MUTED": "#BEA8B2", "SELECT": "#773F41",
        "send_bg": "#E8931E", "send_text": "#21121A", "send_hover": "#FFE29E",
        "voice": "#FFD5AF",
        "danger": "#FF9083", "danger_bg": "#341721", "danger_hover": "#FFB0A6",
        "tooltip_bg": "#221C28", "tooltip_border": "#775046", "tooltip_fg": "#FFF3D1",
        "scroll_thumb": "#D68A58",
        "orb_hit": "#0A0602", "orb_glow_bg": "#100803", "orb_glow_voice_bg": "#120A04",
        "orb_voice_dim": "#52300C", "orb_voice_bright": "#FFFBF0",
        "orb_voice_halo": "#2B1908", "orb_voice_mid": "#E5A435",
        "orb_depth": ("#1A0F04", "#3D2108", "#7A430E", "#C87414", "#F5A623", "#FCE08B", "#FFF9E6"),
        "orb_voice_depth": ("#241406", "#4A290B", "#854D14", "#C97D22", "#F5B038", "#FDE69E", "#FFFBF0"),
        "orb_glow_idle": ("#1E1004", "#5A2F0B", "#B86410", "#F5A623", "#FCE69E"),
        "orb_glow_busy": ("#291506", "#7A3F0D", "#E88D14", "#FCD364", "#FFF8DF"),
        "orb_glow_voice": ("#221306", "#6B3D10", "#D68E28", "#FDE084", "#FFFBF0"),
    },
}

_THEME_ATTRIBUTES = {
    "DOCK_BG": "DOCK", "INPUT_BG": "INPUT", "BTN_BG": "BTN", "FG": "FG", "FG_SOFT": "FG_SOFT",
    "MUTED": "MUTED", "SELECT_BG": "SELECT", "VOICE_ACTIVE": "voice",
    "DANGER": "danger", "DANGER_BG": "danger_bg",
}


class _HudTheme:
    THEME = HUD_THEMES["standard"]
    DOCK_BG = THEME["DOCK"]
    INPUT_BG = THEME["INPUT"]
    BTN_BG = THEME["BTN"]
    FG = THEME["FG"]
    FG_SOFT = THEME["FG_SOFT"]
    MUTED = THEME["MUTED"]
    SELECT_BG = THEME["SELECT"]
    VOICE_ACTIVE = THEME["voice"]
    DANGER = THEME["danger"]
    DANGER_BG = THEME["danger_bg"]

    def _select_theme(self, theme: str) -> None:
        self._theme_name = theme
        if theme != "sovereign" and (paths := getattr(getattr(self, "orchestrator", None), "_task_paths", None)):
            paths.clear()
        self.THEME = dict(HUD_THEMES[theme])
        custom = get_custom_hud_overrides(theme_name=theme)
        if custom:
            self.THEME.update(custom)
            # A saved palette owns both ends of the gradient, even on a creator account.
            if theme == "sovereign":
                self.THEME.update(prism=self.THEME["accent"], sunset=self.THEME["primary"])
        for attr, key in _THEME_ATTRIBUTES.items():
            setattr(self, attr, self.THEME[key])

    def _poll_theme(self, now: float) -> None:
        if now - self._theme_poll_mono >= 2.0:
            self._theme_poll_mono = now
            resolved = resolve_theme()
            if resolved != self._theme_name:
                self._retheme(resolved)

    def _reload_theme_sources(self, force: bool) -> None:
        from core import theme

        self._reload_hud_config(force)
        for module in (theme, sys.modules[__name__]):
            # A palette edit can retain both its size and its bytecode cache timestamp.
            if cached := getattr(module, "__cached__", None):
                Path(cached).unlink(missing_ok=True)
            reload(module)
        self._retheme(theme.resolve_theme())

    def _retheme(self, theme: str) -> None:
        from app.hud_orb import _build_orb_glow_photo

        self._select_theme(theme)
        if self._orb_overlay is not None:
            self._orb_overlay.set_theme(self.THEME)
            self._draw_dormant_orb()
        else:
            self._orb_glow_photos = {
                mode: _build_orb_glow_photo(self._orb_size, mode, self.THEME, master=self.root)
                for mode in ("idle", "busy", "voice")
            }
            if self._visible:
                self._draw_neural_orb()

        self._apply_theme_widgets()
        self._render_attachments()
        self._render_bubbles()
        self._render_startup_actions()
        self._draw_input_dock()
        self._draw_status_badge()
        self._draw_ctrl_toggle()
        if self._ctrl_expanded:
            self._draw_ctrl_pill()
        self._apply_theme_icons()

    def _apply_theme_widgets(self) -> None:
        t = self.THEME
        for widget in (self.dock_inner, self.prompt_glyph, self._input_buttons):
            widget.configure(bg=self.INPUT_BG)
        self.input_text.configure(
            bg=self.INPUT_BG, fg=self.MUTED if self._placeholder_active else self.FG,
            insertbackground=t["accent"], selectbackground=self.SELECT_BG, selectforeground=self.FG,
        )
        self._action_bar.configure(bg=self.DOCK_BG)
        self._conversation.style()

        def style(widget, bg, fg, hover, hover_fg, *, pressed=None, pressed_fg=None):
            widget.configure(bg=bg, fg=fg, activebackground=pressed or hover, activeforeground=pressed_fg or hover_fg)
            _bind_hover(widget, bg, hover, fg, hover_fg)

        inputs = [getattr(self, f"btn_{action.control}") for action in COMPOSER_ACTIONS]
        for button in inputs:
            style(button, self.INPUT_BG, self.FG_SOFT, t["pill_active"], t["primary"],
                  pressed=t["pill_hover"], pressed_fg=t["bright"])
        self._voice_ui.refresh()
        mode = getattr(self, "_orb_mode", None)
        if mode is not None:
            mode.refresh_controls()
        from app.hud_controls import style_tools

        self.btn_send.configure(bg=t["send_bg"], fg=t["send_text"],
                                activebackground=t["send_hover"], activeforeground=t["send_text"])
        style_tools(self)
        for button in (self.btn_new, self.btn_bb, self.btn_hide, self.btn_deck):
            fg = t["primary"] if button is self.btn_deck else self.MUTED
            style(button, self.DOCK_BG, fg, t["pill_active"], t["bright"])
        style(self.btn_quit, self.DOCK_BG, t["danger"], t["danger_bg"], t["danger_hover"])
        for widget in (
            *inputs, self.btn_voice, self.btn_send, self.btn_new,
            self.btn_bb, self.btn_hide, self.btn_deck, self.btn_quit, self.ctrl_toggle_canvas,
        ):
            tooltip = getattr(widget, "_hud_tooltip", None)
            if tooltip is not None:
                tooltip._apply_theme(t)
