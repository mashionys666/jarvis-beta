"""Track uninterrupted idle time while the full HUD can collapse."""
from __future__ import annotations

IDLE_COLLAPSE_SECONDS = 30


class IdleCollapse:
    def __init__(self, state):
        self.enabled = state.get("idle_collapse_enabled") is not False
        value = state.get("idle_collapse_seconds")
        self.seconds = value if type(value) in (int, float) and 0 < value <= 3600 else IDLE_COLLAPSE_SECONDS
        self._last_blocked = float("-inf")

    def due(self, now, last_interaction, *, blocked) -> bool:
        if blocked or not self.enabled:
            self._last_blocked = now
            return False
        if now - max(last_interaction, self._last_blocked) < self.seconds:
            return False
        self._last_blocked = now
        return True
