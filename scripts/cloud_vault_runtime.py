"""Cloud service storage configuration and in-memory reminder processing."""

import json
import os
from datetime import datetime
from pathlib import Path

from core.cloud_zoning import DATES, REMINDERS
from core.identity import private_json_lock
from core.schedule.reminder_handoff import PROTOCOL, fence
from core.personal_vault import VaultStore, external_root


def _primary_record(env, *, with_card=False):
    """Read the same primary binding as the signed relay, without creating a hub."""
    import sqlite3
    from contextlib import closing
    from scripts.cloud_peer_hub import list_tenants

    if not env.get("JARVIS_CLOUD_DATA_DIR"):
        return None
    relay = external_root(env["JARVIS_CLOUD_DATA_DIR"])
    ledger = relay / "memory" / "cloud_peer.sqlite3"
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        query = ("SELECT p.id,c.card FROM primary_binding p JOIN cards c ON p.id=c.id WHERE p.singleton=1"
                 if with_card else "SELECT id FROM primary_binding WHERE singleton=1")
        row = db.execute(query).fetchone()
    if not row or env.get("JARVIS_PRIMARY_INSTANCE_ID", "").strip() not in ("", row[0]):
        return None
    if any(member["instance_id"] == row[0] for member in list_tenants(relay)):
        return None
    return relay, row


def service_display_name():
    """Standalone notifications follow the verified primary, never a tenant or host profile."""
    import sqlite3
    from core.identity import DEFAULT_AGENT_NAME, get_agent_display_name
    from core.peer_protocol import verify_peer_card
    if not os.environ.get("JARVIS_CLOUD_DATA_DIR"):
        return get_agent_display_name()
    try:
        entry = _primary_record(os.environ, with_card=True)
        if entry:
            instance_id, signed = entry[1]
            card = json.loads(signed)
            if verify_peer_card(card) and card["instance_id"] == instance_id:
                return card["agent_name"]
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        pass
    return DEFAULT_AGENT_NAME


def primary_agenda(env, today, *, urgent=False):
    from core import brief_sync
    entry = _primary_record(env)
    if not entry:
        return None
    relay, row = entry
    vault = VaultStore.configured(relay, env).for_identity(row[0])
    if not vault.meta.is_file():
        return None
    return brief_sync.current(vault, today, mirror_only=urgent)


def primary_owner(env):
    from scripts.cloud_peer_hub import _single_owner

    allowed = env.get("WECOM_ALLOW_USER", "").strip()
    target = env.get("WECOM_TO_USER", "").strip()
    owner = allowed or target
    if not _single_owner(owner) or target not in ("", "@all", owner):
        raise ValueError("Configure one matching WeCom owner and destination before enabling cloud callbacks")
    return owner


def accepts_primary_message(info, env):
    try:
        owner = primary_owner(env)
    except ValueError:
        return False
    corp = env.get("WECOM_CORP_ID", "").strip()
    agent = env.get("WECOM_AGENT_ID", "").strip()
    return bool(corp and agent and info.get("FromUserName") == owner
                and info.get("ToUserName") == corp and info.get("AgentID") == agent)


def configure_private_roots(env):
    if env.get("WECOM_AGENT_ID", "").strip() and env.get("WECOM_CORP_ID", "").strip():
        env["WECOM_TO_USER"] = primary_owner(env)
    default = Path.home() / ".local" / "share" / "jarvis" if os.name == "nt" else Path("/var/lib/jarvis")
    roots = []
    for setting, name in (("JARVIS_DATA_DIR", "runtime"), ("JARVIS_CLOUD_DATA_DIR", "relay"),
                          ("JARVIS_VAULT_ROOT", "vaults")):
        path = external_root(env.get(setting) or default / name)
        env[setting] = str(path)
        roots.append(path)
    store = VaultStore.configured(roots[1], env)
    roots.append(store.keys)
    for i, path in enumerate(roots):
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in roots[:i]):
            raise ValueError("Runtime, relay, vaults and keys must be disjoint")
    if os.name != "nt":
        os.umask(0o077)
    for path in roots:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            path.chmod(0o700)


def _due_dates(text, today):
    from core.special_dates import _next_occurrence

    for item in json.loads(text)["items"]:
        occurrence = _next_occurrence(dict(item, kind="custom", year=0), today)
        if occurrence and (occurrence - today).days in item["lead_days"]:
            yield {"text": f"{item['title']} · {occurrence.isoformat()}"}


def _rows(state, now):
    """Keep per-date acknowledgments together with the encrypted cursor across publications."""
    files = state["files"]
    if "reminder_cursor" not in state:
        state["reminder_cursor"] = json.loads(files.get(REMINDERS, "[]"))
    day = now.date().isoformat()
    cursor = state.get("date_cursor")
    if DATES in files and now.hour >= 8 and cursor != day:
        if not isinstance(cursor, dict) or cursor.get("day") != day:
            alerts = _due_dates(files[DATES], now.date())
            state["date_cursor"] = {"day": day, "items": [dict(a, fire_at=day) for a in alerts]}
        return state["reminder_cursor"] + state["date_cursor"]["items"]
    return state["reminder_cursor"]


def tick_vault_reminders(vault, *, now=None, notify=True, require_handoff=False):
    """Claim one occurrence at a time. Never hold the vault lock over a network call."""
    from scripts.remind_ctl import send_reminder
    if not vault:
        return []
    def load():
        return vault.get("mirror.json", {}) if vault.info()["enabled"] else {}
    return deliver_due(vault, load, lambda s: vault.put("mirror.json", s), send_reminder,
                       now=now, notify=notify, require_handoff=require_handoff)


def deliver_due(vault, load, save, send, *, now=None, notify=True, require_handoff=True):
    """Both storage adapters reserve under the recipient's lock and settle by token."""
    from scripts.remind_ctl import advance_reminders, finish_delivery, is_due, reserve_reminder

    now = (now or datetime.now()).replace(microsecond=0)
    due = []
    while True:
        with private_json_lock(vault.meta):
            state = load()
            if not state.get("files"):
                return due
            if require_handoff and state.get("handoff") != PROTOCOL:
                return due
            rows = _rows(state, now)
            if not notify:
                due, _, changed = advance_reminders(rows, now)
                if changed:
                    save(state)
                return due
            for row in rows:
                if is_due(row, now) and (token := reserve_reminder(row, now)):
                    break
            else:
                return due
            fence(state, row)
            save(state)
            attempt = row.copy()
        due.append(attempt)
        result = send(attempt, now)
        with private_json_lock(vault.meta):
            state = load()
            if not state.get("files"):
                return due
            for live in _rows(state, now):
                if live.get("delivery", {}).get("token") == token:
                    finish_delivery(live, result, now)
                    save(state)
                    break
