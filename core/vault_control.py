"""Founder-facing controls. No caller-supplied paths or content in status responses."""

from __future__ import annotations

from core.identity import private_json_lock

ROUTE = "/api/diplomat/primary/vault"


def manage_vault_remote(action, *, data_dir=None):
    from app.peer_bridge import PeerRelayClient

    if action not in ("status", "enable", "disable", "clear"):
        raise ValueError("Invalid vault action")
    return PeerRelayClient(data_dir=data_dir).post(ROUTE, {"action": action}, timeout=12)


def sync_status(vault):
    with private_json_lock(vault.meta):
        info = vault.info()
        enabled = info["enabled"] and info["status"] == "active"
        mirror = vault.get("mirror.json", {}) if enabled else {}
        return {"primary": True, "enabled": enabled, "digest": mirror.get("digest"),
                "rev_ms": mirror.get("rev_ms", 0), "synced_at": info.get("synced_at") or 0}


def control(vault, data, members):
    action = data.get("action")
    store = vault.store
    if action == "destroy":
        if set(data) != {"action", "principal", "confirm"}:
            raise ValueError("Invalid destruction request")
        principal = data["principal"]
        if principal == vault.principal or any(t["instance_id"] == principal for t in members):
            raise ValueError("Remove tenant before destruction")
        store.for_identity(principal).destroy(confirmation=data["confirm"])
        return {"destroyed": True}
    if set(data) != {"action"} or action not in ("status", "enable", "disable", "clear"):
        raise ValueError("Invalid control request")
    if action != "status":
        vault.policy(action)
    slots = {m["instance_id"]: m["slot"] for m in members}
    rows = []
    for member in store.existing():
        if member.principal != vault.principal:
            rows.append({"slot": slots.get(member.principal, member.principal), **member.inventory()})
    return {"enabled": vault.info()["enabled"], "retention_days": store.days, "vaults": rows}


def turns(vault, *, since=0, append=None, reset=False):
    if not vault:
        return []
    with private_json_lock(vault.meta):
        if not vault.info()["enabled"]:
            return []
        items = vault.get("turns.json", [])
        if reset:
            items = []
        if append:
            items = (items + [append])[-40:]
        if append or reset:
            vault.put("turns.json", items)
        return [item for item in items if item["ts"] > since]


def standby_context(vault, *, allow_memory=False):
    from core.cloud_zoning import BRIEF, CAPSULE, TODAY

    if not vault:
        return ""
    with private_json_lock(vault.meta):
        if not vault.info()["enabled"]:
            return ""
        files = vault.get("mirror.json", {}).get("files", {})
        visible = [files.get(BRIEF, ""), files.get(TODAY, "")]
        if allow_memory:
            visible.extend(value for name, value in files.items() if CAPSULE.fullmatch(name))
        return "\n".join(visible).strip()[:16000]
