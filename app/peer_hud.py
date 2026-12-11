"""Refresh the desktop persona and present diplomatic cards outside chat execution."""

from __future__ import annotations

from uuid import uuid4

from app.hud_widgets import hud_text
from app.peer_bridge import PeerBridge
from core.bg_tasks import enqueue_bg_notification
from core.identity import DEFAULT_AGENT_NAME, DEFAULT_OWNER_TITLE, get_agent_profile


class PeerHud:
    @property
    def agent_name(self) -> str:
        return getattr(self, "_agent_profile", {}).get("agent_name", DEFAULT_AGENT_NAME)

    @property
    def owner_title(self) -> str:
        return getattr(self, "_agent_profile", {}).get("owner_title", DEFAULT_OWNER_TITLE)

    def _load_peer_profile(self) -> None:
        self._agent_profile = get_agent_profile()
        self.root.title(self.agent_name)

    def _show_onboarding_greeting(self) -> None:
        self._refresh_peer_profile()
        greeting = hud_text("onboarding_greeting", self._ui_lang, agent_name=self.agent_name, owner_title=self.owner_title)
        self._add_bubble("jarvis", greeting, self._now_hm())

    def _wake_with_onboarding_greeting(self) -> None:
        self._show_onboarding_greeting()
        self.activate_window()

    def _peer_tooltip(self) -> str:
        return hud_text("tray_tooltip", self._ui_lang, agent_name=self.agent_name)

    def _refresh_peer_profile(self) -> None:
        profile = get_agent_profile()
        if profile == getattr(self, "_agent_profile", None):
            return
        self._agent_profile = profile
        self.root.title(self.agent_name)
        if getattr(self, "_taskbar_win", None) is not None:
            self._taskbar_win.title(self.agent_name)
        if getattr(self, "_tray", None) is not None:
            self._tray.set_tooltip(self._peer_tooltip())
        if getattr(self, "_tip_quit", None) is not None:
            self._tip_quit._text = hud_text("tip_quit", self._ui_lang, agent_name=self.agent_name)
        if self._placeholder_active:
            self._set_placeholder()
        self._draw_status_badge()

    def _badge_agent_name(self, canvas, font) -> str:
        name = self.agent_name
        if canvas.tk.call("font", "measure", font, name) <= 112:
            return name
        while name and canvas.tk.call("font", "measure", font, name + "…") > 112:
            name = name[:-1]
        return name + "…"

    def _present_peer_card(self, text: str) -> None:
        # The inbox has already verified and deduplicated the signed envelope.
        mode = getattr(self, "_orb_mode", None)
        event_id = "peer:" + uuid4().hex
        if mode is not None:
            mode.note_message(event_id)
        if getattr(self, "_visible", False) and not getattr(self, "_minimizing", False) and not (mode and mode.compact):
            self._add_bubble("peer", text, self._now_hm())
        else:
            enqueue_bg_notification(text)

    def _start_peer_bridge(self) -> None:
        self._peer_bridge = PeerBridge(
            self.orchestrator, on_card=lambda text: self._post_ui(self._present_peer_card, text),
            on_exchange=lambda question, answer: self._post_ui(self._mirror_mobile_bubbles, question, answer),
        )
        self._peer_bridge.start()

    def _stop_peer_bridge(self) -> None:
        if getattr(self, "_peer_bridge", None) is not None:
            self._peer_bridge.stop()
