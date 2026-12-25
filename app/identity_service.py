"""Local identity changes with deferred registration by the existing desktop bridge."""

from __future__ import annotations

import os

from core.identity import (
    get_agent_profile, get_identity_data_dir, update_agent_profile, validate_display_text,
)
from core.peer_settings import get_relay_settings, name_sync_state


def notify_hud_identity_changed(data_dir=None, *, action: str = "RELOAD_IDENTITY", reload_theme: bool = False) -> bool:
    if os.environ.get("JARVIS_TEST_MODE") == "1" or get_identity_data_dir(data_dir) != get_identity_data_dir():
        return False
    try:
        from core.ipc_bus import IpcBusClient

        request = {"action": action, "reload_theme": True} if reload_theme else {"action": action}
        reply = IpcBusClient().call("hud.control", request, timeout=0.4)
        return bool(reply and reply.get("ok"))
    except Exception:
        return False


def identity_status(*, data_dir=None, env_path=None) -> dict:
    """Read the current local name and its registration receipt without creating an identity."""
    profile = get_agent_profile(data_dir)
    try:
        relay = get_relay_settings(data_dir, env_path=env_path)[0]
        sync = name_sync_state(profile, relay, data_dir=data_dir)
    except (OSError, ValueError):
        # A broken relay configuration must not obscure an already saved local rename.
        sync = "unavailable"
    return {"agent_name": profile["agent_name"], "previous_names": profile.get("previous_names", []),
            "sync": sync}


def save_local_profile(*, agent_name=None, owner_title=None, data_dir=None, defer_notify=False,
                       expected_name_revision=None) -> dict:
    """Cockpit defers the wake-up until it has saved any relay settings too."""
    profile = update_agent_profile(agent_name=agent_name, owner_title=owner_title, data_dir=data_dir,
                                   expected_name_revision=expected_name_revision)
    if not defer_notify:
        notify_hud_identity_changed(data_dir)
    return profile


def rename_self(name: str, *, data_dir=None, env_path=None) -> dict:
    save_local_profile(agent_name=validate_display_text(name, 24), data_dir=data_dir)
    return identity_status(data_dir=data_dir, env_path=env_path)
