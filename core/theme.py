"""Resolve the presentation theme from the current lineage session."""

from __future__ import annotations

import os
import threading

_activation_lock = threading.Lock()
_activation_checked = False


def is_creator_active() -> bool:
    """Attempt local activation once and consult the live session on every call."""
    global _activation_checked
    try:
        from core import lineage

        with _activation_lock:
            if not _activation_checked and os.environ.get("JARVIS_TEST_MODE") != "1":
                _activation_checked = True
                try:
                    lineage.auto_activate_local_sovereign()
                except Exception:
                    pass
        return bool(lineage.get_lineage_status(creator_only=True).get("creator_verified"))
    except Exception:
        return False


def resolve_theme() -> str:
    return "sovereign" if is_creator_active() else "standard"
