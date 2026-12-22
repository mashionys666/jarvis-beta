"""A single, ephemeral desktop preview. Only the validated final answer joins history."""
from __future__ import annotations

import threading
import time

from app.hud_widgets import ChatBubble
from core.turn_feedback import TurnFeedback


class ReplyStream:
    # The orchestration layer owns filtering. Bound *display* cost separately
    # from the size of the final answer, including during a long hidden session.
    LIMIT = 2400

    def __init__(self):
        self._lock = threading.Lock()
        self._pending = None
        self.preview = None
        self.hint = None
        self.pending_hint = ""
        self.handle = None
        self.question = None
        self.started = time.monotonic()
        from app.turn_updates import TurnUpdates
        self.updates = TurnUpdates()
        self.feedback = TurnFeedback()
        self.received = 0.0

    @property
    def phase(self):
        value = getattr(self.handle, "phase", None)
        return value if isinstance(value, str) else ""

    @property
    def cancellable(self):
        return getattr(self.handle, "can_cancel", False) is True

    def publish(self, text: str) -> None:
        """Worker thread. Overwrite one slot, never call Tk or enqueue per token."""
        with self._lock:
            self._pending = text if len(text) <= self.LIMIT else "…" + text[-self.LIMIT:]

    def flush(self, hud):
        """Runs in the existing UI pump. Hidden surfaces take no layout work."""
        if not hud._visible or hud._orb_mode.compact or not hud._conversation.opened:
            return
        hud._conversation._title()
        with self._lock:
            text, self._pending = self._pending, None
        hint, self.pending_hint = self.pending_hint, ""
        if text is None:
            if hint and self.preview is None and (not self.hint or self.hint.text != hint):
                self.hint = ChatBubble("thinking", hint, "")
                hud._render_bubbles(scroll_to_bottom=hud._chat_following())
            return
        previous = self.preview
        if not text:
            self.preview = None
            self.received = 0.0
        elif previous is None:
            self.received = time.monotonic()
            self.hint = None
            self.preview = ChatBubble("thinking", text, "")
        else:
            old = previous.text
            if text == old:
                return
            previous.text = text
            row = hud._chat_rows.get(id(previous))
            if row:
                # One stable, non-interactive Text. Never parse links, run
                # markdown actions or rebuild the chat for a partial answer.
                widget = row.widgets[0]
                if text.startswith(old):
                    widget.insert("end-1c", text[len(old):])
                else:
                    widget.replace("1.0", "end-1c", text)
                widget.yview_moveto(1)
                return
        if previous or self.preview:
            hud._render_bubbles(scroll_to_bottom=hud._chat_following())
        hud._conversation.activity(hud._pulse_phase)
