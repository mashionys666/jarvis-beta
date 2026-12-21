"""Only the authenticated member's prepared timers. No model, primary vault or group broadcast."""
from datetime import datetime

from core.cloud_zoning import REMINDERS, validate
from core.identity import private_json_lock
from core.render.wechat_fmt import chunk_wechat_text
from core.schedule import reminder_handoff as alarms
from scripts.cloud_peer_wecom import owner_binding, TokenUnavailable
from scripts.cloud_vault_runtime import deliver_due

RECORD = "tasks/member_alarms.json"


def _load(vault, binding):
    info = vault.info()
    if info["status"] != "active" or not info["encrypted"]:
        raise ValueError("Active encrypted member vault required")
    state = vault.get(RECORD, {})
    if state and state.get("binding") != binding:
        raise ValueError("Cannot transfer reminders between recipients")
    return state


def _reply(state, binding):
    return {"binding": binding, "offset": datetime.now().astimezone().strftime("%z"),
            "rev_ms": state.get("rev_ms", 0), **alarms.receipts(state)}


def exchange(vault, tenant, data):
    """Compare both the desktop revision and the current delivery cursor."""
    binding = owner_binding(tenant)
    if tenant["instance_id"] != vault.principal or tenant["paused"]:
        raise ValueError("Wrong recipient")
    with private_json_lock(vault.meta):
        old = _load(vault, binding)
        reply = _reply(old, binding)
        if data == {"check": True}:
            return reply
        if (set(data) != {"binding", "offset", "parent", "rev_ms", "view", "timers"}
                or data["binding"] != binding or data["offset"] != reply["offset"]
                or data["parent"] != reply["rev_ms"] or type(data["rev_ms"]) is not int
                or not reply["rev_ms"] < data["rev_ms"] < 2**63
                or data["view"] != alarms.custody_digest(reply)):
            raise ValueError("Stale member reminder snapshot")
        files = {REMINDERS: data["timers"]}
        validate(files)
        state = {"binding": binding, "rev_ms": data["rev_ms"], "files": files, "handoff": alarms.PROTOCOL}
        alarms.merge_cursors(old, state)
        vault.put(RECORD, state)
        return _reply(state, binding)


def _send(hub, tenant, item):
    try:
        chunks = chunk_wechat_text("⏰ " + item["text"])
        accepted = hub._deliver_to_tenant(tenant, chunks, [], report_preflight=True)
        return "accepted" if accepted else "unknown"
    except TokenUnavailable:
        return "not_sent"
    except Exception:
        # A lost message response must never cause a duplicate phone notification.
        return "unknown"


def tick_members(hub, *, now=None):
    """Use the shared cloud clock. Check the live recipient again immediately before push."""
    count = 0
    for tenant in hub._secondaries():
        if tenant["paused"]:
            continue
        try:
            vault = hub.vaults.for_identity(tenant["instance_id"])
            if not vault.record(RECORD).exists():
                continue
            binding = owner_binding(tenant)
            sent = deliver_due(vault, lambda: _load(vault, binding),
                               lambda state: vault.put(RECORD, state),
                               lambda item, _: _send(hub, tenant, item), now=now)
            count += len(sent)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            # Never send a failed member's task via the primary or another member.
            continue
    return count
