"""Shared formatting and delivery watermarks for special date alerts."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from pathlib import Path

from core.file_store import file_lock, read_json, write_json
from core.i18n import get_lang, t
from core.paths import require_plain_path


def _delivery_key(alert: dict) -> str:
    return f"{alert['event_key']}@{alert['occurrence_date']}@D-{alert['delta']}"


def delivery_fingerprint(alert: dict) -> str:
    return hashlib.sha256(_delivery_key(alert).encode("utf-8")).hexdigest()


def record_special_dates_delivery(alerts: list[dict], now: datetime, *, data_dir: Path) -> list[dict]:
    """Claim each occurrence stage once across heartbeat and desktop processes."""
    if not alerts:
        return []
    path = require_plain_path(data_dir / "memory" / ".special_dates_state.json")
    with file_lock(require_plain_path(path.with_suffix(".lock"))):
        state = read_json(path, {"delivered": {}})
        cutoff = (now - timedelta(days=45)).timestamp()
        delivered = {key: stamp for key, stamp in state["delivered"].items() if stamp >= cutoff}
        fresh = [alert for alert in alerts if _delivery_key(alert) not in delivered]
        delivered.update({_delivery_key(alert): now.timestamp() for alert in fresh})
        if delivered != state["delivered"]:
            write_json(path, {"delivered": delivered})
    return fresh


def format_special_dates_alerts(alerts: list[dict], *, data_dir: Path) -> str:
    if not alerts:
        return ""
    lang = get_lang(data_dir)
    icon = "🗓️" if any(alert["kind"] == "memorial" for alert in alerts) else "🎂"
    lines = [f"{icon} {t('special_dates.heading', lang)}"]
    for alert in alerts:
        lunar_tag = t("special_dates.lunar_tag", lang) if alert["calendar"] == "lunar" else ""
        lines.append(f"• ==[D-{alert['delta']}]== **{alert['title']}**（{alert['occurrence_date']}{lunar_tag}）"
                     f"\n↳ {alert['butler_hint']}")
    return "\n".join(lines)
