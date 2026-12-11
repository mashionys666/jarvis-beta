"""Local alert preferences, text and per-category Windows notification batching."""
from __future__ import annotations

from dataclasses import dataclass

from core.i18n import t
from core.identity import get_agent_display_name

MERGE_SECONDS = 20
BODY_LIMIT = 60


def migrate_alerts(state) -> bool:
    if "status_voice" not in state:
        return False
    legacy = state.pop("status_voice")
    state.setdefault("alerts_enabled", legacy is True)
    # An explicit opt-in to the old switch also enabled TTS.
    if legacy is True:
        state.setdefault("tts_enabled", True)
    return True


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


@dataclass
class _Batch:
    until: float
    name: str = ""
    count: int = 0


class BackgroundAlerts:
    def __init__(self):
        self._batches: dict[str, _Batch] = {}

    def clear(self) -> bool:
        had_notifications = bool(self._batches)
        self._batches.clear()
        return had_notifications

    def note(self, kind, name, now, lang, notify):
        self.flush(now, lang, notify)
        if kind in self._batches:
            batch = self._batches[kind]
            if not batch.count:
                batch.name = name
            batch.count += 1
        elif self._send(kind, name, 0, lang, notify):
            self._batches[kind] = _Batch(now + MERGE_SECONDS)

    def flush(self, now, lang, notify):
        for kind, batch in list(self._batches.items()):
            if now < batch.until:
                continue
            del self._batches[kind]
            if batch.count and self._send(kind, batch.name, batch.count - 1, lang, notify):
                self._batches[kind] = _Batch(now + MERGE_SECONDS)

    @staticmethod
    def _send(kind, name, count, lang, notify):
        if notify is None:
            return False
        suffix = t("hud_alerts.more", lang, count=count) if count else ""
        clean = _clip(" ".join(name.split()), 24)
        key = kind + ("_named" if clean else "")
        body = t("hud_alerts." + key, lang, name=clean)
        notify(get_agent_display_name(), _clip(body, BODY_LIMIT - len(suffix)) + suffix)
        return True


def peer_card_source(card: str) -> str:
    # The peer inbox supplies the rendered diplomatic badge as the first line.
    header = card.partition("\n")[0]
    if header.startswith("📨【来自 ") and header.endswith("】"):
        return header[5:-1].rpartition(" · ")[0]
    if header.startswith("📨【") and header.endswith(" 转达回信】"):
        return header[2:-6]
    return ""
