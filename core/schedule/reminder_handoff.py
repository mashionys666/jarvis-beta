"""One sender per delegated alarm. Both peers persist their side before doing I/O."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

from core import cloud_zoning as zoning
from core.identity import canonical_json, private_json_lock, read_private_json, write_private_json

PROTOCOL = 1
MAX_ALARMS = 256


def _hash(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _spec(row):
    return {k: row.get(k, "") for k in ("id", "text", "fire_at", "repeat")}


def _alarms(files):
    return json.loads(files.get(zoning.REMINDERS, "[]"))


def _validate(rows):
    from scripts.remind_ctl import _next_recurring

    if len(rows) > MAX_ALARMS or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Too many alarms or duplicate ID")
    for row in rows:
        if not re.fullmatch(r"[\w-]{1,64}", row["id"]) or len(row["text"]) > 2000:
            raise ValueError("Invalid alarm")
        due = datetime.fromisoformat(row["fire_at"])
        if due.tzinfo or due.isoformat(timespec="minutes") != row["fire_at"] or due.year > 2099:
            raise ValueError("Invalid alarm time")
        if row["repeat"]:
            _next_recurring(row["repeat"], due)


def receipts(state):
    """No alert body, transport error text or channel credential in a receipt."""
    if state.get("handoff") != PROTOCOL:
        return {"handoff": PROTOCOL, "custody": {}}
    cursors = {r["id"]: r for r in state.get("reminder_cursor", [])}
    result = {}
    for spec in _alarms(state.get("files", {})):
        cursor = cursors.get(spec["id"], spec)
        attempt = cursor.get("delivery", {})
        result[spec["id"]] = {
            "stamp": _hash(spec), "slot": cursor["fire_at"],
            "outcome": "accepted" if cursor.get("status") == "done" else attempt.get("state", "held"),
            "fired_at": cursor.get("fired_at", ""),
        }
    return {"handoff": PROTOCOL, "custody": result}


def custody_digest(status):
    """A sender can claim a slot without changing the desktop's snapshot revision."""
    return _hash(status["custody"])


def merge_cursors(current, state):
    """Caller holds the vault lock. Compare the original definition, not its advanced cursor."""
    incoming = _alarms(state["files"])
    _validate(incoming)
    old = {r["id"]: r for r in _alarms(current.get("files", {}))}
    cursors = {r["id"]: r for r in current.get("reminder_cursor", [])}
    fences = state["alarm_fences"] = current.get("alarm_fences", {})
    merged = state["reminder_cursor"] = []
    for row in incoming:
        ident = row["id"]
        prior = cursors.get(ident)
        if prior and (old.get(ident) == row or _spec(prior) == row):
            merged.append(prior)
        elif (prior and ident in old and old[ident]["fire_at"] == row["fire_at"]
              and old[ident]["repeat"] == row["repeat"]):
            merged.append({**prior, "text": row["text"]})
        elif prior and prior["fire_at"] == row["fire_at"] and (prior.get("delivery") or prior.get("status") == "done"):
            # A title change cannot reset an in-flight or completed occurrence.
            merged.append({**prior, **row})
        elif ident in fences and row["fire_at"] <= fences[ident]:
            raise ValueError("Cannot replay a previously claimed occurrence")
        else:
            merged.append(row)


def fence(state, row):
    """A deletion or stale backup cannot resurrect an attempted slot for a given id."""
    if state.get("handoff") == PROTOCOL and row.get("id"):
        fences = state.setdefault("alarm_fences", {})
        fences[row["id"]] = max(fences.get(row["id"], ""), row["fire_at"])


def _reconcile(rows, reply, relay):
    rev = reply.get("rev_ms", 0)
    if type(rev) is not int or type(reply.get("handoff")) is not int or reply["handoff"] != PROTOCOL:
        raise ValueError("Missing alarm receipt protocol")
    remote = reply["custody"]
    if not isinstance(remote, dict):
        raise ValueError("Invalid alarm receipt")
    for row in rows:
        marker = row.get("handoff")
        if not marker:
            continue
        if marker["relay"] != _hash(relay):
            raise ValueError("Release the prior relay before changing alarm ownership")
        if rev < marker["rev_ms"]:
            continue
        receipt = remote.get(row["id"])
        if not receipt:
            if row.get("cloud") is not True or row.get("status") == "cancelled":
                row.pop("handoff")
                if (row.get("status") == "pending" and marker.get("state") in {"sending", "unknown"}):
                    # Releasing an uncertain send does not grant permission to resend it.
                    row["delivery"] = {"state": "unknown", "attempt": 1, "at": row["fire_at"]}
            continue
        if row.get("status") != "pending":
            continue
        if receipt["stamp"] != _hash(_spec(row)):
            if row.get("cloud") is not True and receipt["slot"] == row["fire_at"]:
                marker.update(state="unknown")
            continue
        outcome = receipt["outcome"]
        marker.update(state=outcome, rev_ms=rev)
        if outcome == "accepted":
            row.update(status="done", fired_at=receipt["fired_at"])
            row.pop("handoff")
        elif receipt["slot"] > row["fire_at"] and row["repeat"]:
            row.update(fire_at=receipt["slot"], fired_at=receipt["fired_at"])


def _subset(rows, member):
    return [r for r in rows if r.get("member_route") == member]


def reconcile(base, reply, relay, *, member=None):
    path = base / zoning.REMINDERS
    with private_json_lock(path):
        rows = read_private_json(path, [])
        before = _hash(rows)
        _reconcile(_subset(rows, member), reply, relay)
        if _hash(rows) != before:
            write_private_json(path, rows)


def stage(base, files, auth, relay, rev, *, member=None):
    """Write the local fence before publishing. A missing response is not a rejection."""
    path = base / zoning.REMINDERS
    with private_json_lock(path):
        all_rows = read_private_json(path, [])
        rows = _subset(all_rows, member)
        before = _hash(rows)
        _reconcile(rows, auth, relay)
        selected = [r for r in rows if r.get("cloud") is True and r.get("status") == "pending"
                    and not r.get("delivery")]
        if selected:
            specs = [_spec(r) for r in selected]
            _validate(specs)
            files[zoning.REMINDERS] = canonical_json(specs).decode("utf-8")
        zoning.validate(files)
        for row in selected:
            marker = row.get("handoff", {})
            if marker.get("rev_ms", 0) > rev:
                raise ValueError("Stale desktop alarm transfer")
            if auth["custody"].get(row["id"], {}).get("stamp") != _hash(_spec(row)):
                row["handoff"] = {"state": "pending", "rev_ms": rev, "relay": _hash(relay)}
            elif not marker:
                row["handoff"] = {"state": "held", "rev_ms": auth["rev_ms"], "relay": _hash(relay)}
        if before != _hash(rows):
            write_private_json(path, all_rows)
        return any(r.get("handoff") and (r not in selected or r["handoff"]["state"] == "pending") for r in rows)
