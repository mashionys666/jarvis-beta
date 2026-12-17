"""Founder-only cloud standby controls for the unlocked local cockpit."""

from __future__ import annotations

from app.peer_bridge import PeerRelayError
from core.peer_protocol import valid_tenant_slot

VAULT_ROUTE = "/api/identity/vault"


def _public_status(state: dict) -> dict:
    """Only metadata crosses into the browser, even if the relay adds fields."""
    enabled, days = state["enabled"], state["retention_days"]
    if type(enabled) is not bool or type(days) is not int or days < 1 or not isinstance(state["vaults"], list):
        raise ValueError("invalid_vault_state")
    vaults = []
    for entry in state["vaults"]:
        slot, status = entry["slot"], entry["status"]
        size, updated = entry["bytes"], entry["updated_at"]
        if (not valid_tenant_slot(slot) or status not in ("active", "frozen")
                or type(size) is not int or size < 0
                or type(updated) not in (int, float) or not 0 <= updated <= 8_640_000_000_000):
            raise ValueError("invalid_vault_metadata")
        vaults.append({"slot": slot, "status": status, "bytes": size, "updated_at": updated})
    return {"ok": True, "enabled": enabled, "retention_days": days, "vaults": vaults}


def vault_request(body: dict, data_dir) -> tuple[int, dict]:
    action = body.get("action")
    if action == "clear":
        valid = body.keys() == {"action", "confirm"} and body["confirm"] is True
    else:
        valid = body.keys() == {"action"} and action in ("status", "enable", "disable")
    if not valid:
        return 400, {"ok": False, "error": "invalid_vault_request"}

    # The signed control channel authorizes every action, including reads.
    from core.vault_control import manage_vault_remote
    from core.state_sync import _local_only

    try:
        result = _public_status(manage_vault_remote(action, data_dir=data_dir))
        if _local_only(data_dir):
            result["local_only"] = True
        return 200, result
    except PeerRelayError as exc:
        if exc.status == 403:
            return 403, {"ok": False, "error": "founder_required"}
        if exc.status in (404, 426):
            return 426, {"ok": False, "error": "vault_upgrade_required"}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return 502, {"ok": False, "error": "vault_unavailable"}
