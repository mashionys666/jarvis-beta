"""Read-only presentation of signed diplomatic mail and its private receipts."""

from __future__ import annotations

import os
import stat
import tempfile
import time
from pathlib import Path

from core.file_store import sha256_file
from core.identity import (
    AmbiguousPeerError, ensure_agent_identity, get_identity_data_dir, list_peers, peer_disambiguation,
    private_json_lock, read_private_json, resolve_peer_by_name, write_private_json,
)
from core.paths import require_plain_path
from core.peer_protocol import ENVELOPE_TTL, diplomatic_badge, validate_envelope, verify_envelope_signature


def _save_attachment(directory: Path, envelope: dict, raw: bytes) -> Path:
    directory = require_plain_path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    attachment = envelope["attachment"]
    original = Path(attachment["filename"])
    for tag in ("", "-" + envelope["msg_id"]):
        target = require_plain_path(directory / (original.stem + tag + original.suffix))
        if target.exists():
            info = target.stat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == len(raw):
                if sha256_file(target).hex() == attachment["sha256"]:
                    return target
            continue
        fd, temp = tempfile.mkstemp(prefix=".incoming-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temp, target)
            return target
        except FileExistsError:
            continue
        finally:
            Path(temp).unlink(missing_ok=True)
    raise OSError("Inbox filename already in use")


def _consults_path(data_dir) -> Path:
    return get_identity_data_dir(data_dir) / "memory" / "diplomat_inbox.json"


def _consults(state: dict) -> dict:
    now = time.time()
    return {key: entry for key, entry in state.get("consults", {}).items() if entry["expires_at"] > now}


def _save_consults(path: Path, consults: dict) -> None:
    pending = (item for item in consults.values() if not item.get("closed"))
    latest = max(pending, key=lambda item: (item["ts"], item["msg_id"]), default=None)
    write_private_json(path, {"consults": consults, "last_open_consult": latest})


def _record_consult(envelope: dict, data_dir) -> None:
    path = _consults_path(data_dir)
    with private_json_lock(path):
        consults = _consults(read_private_json(path, {}))
        if envelope["msg_id"] not in consults:
            entry = {field: envelope[field] for field in ("msg_id", "from_id", "from_name", "ts")}
            consults[envelope["msg_id"]] = {**entry, "expires_at": envelope["ts"] + ENVELOPE_TTL}
            _save_consults(path, consults)


def find_open_consult(target: str | None, *, data_dir=None) -> dict | None:
    consults = _consults(read_private_json(_consults_path(data_dir), {}))
    pending = [entry for entry in consults.values() if not entry.get("closed")]
    if target is None:
        peers = {peer["instance_id"]: peer for peer in list_peers(data_dir)}
    else:
        # Resolve against all contacts before narrowing to open threads. A
        # namesake without a pending consultation is still a possible target.
        names: dict[str, list[str]] = {}
        for entry in pending:
            names.setdefault(entry["from_id"], []).append(entry["from_name"])
        try:
            peer = resolve_peer_by_name(target, data_dir=data_dir, consult_names=names)
        except AmbiguousPeerError as exc:
            raise ValueError(peer_disambiguation(exc.peers)) from exc
        peers = {peer["instance_id"]: peer} if peer else {}
    matches = (entry for entry in pending if entry["from_id"] in peers)
    latest = max(matches, key=lambda item: (item["ts"], item["msg_id"]), default=None)
    return {**latest, "from_name": peers[latest["from_id"]]["agent_name"]} if latest else None


def close_consult(msg_id: str, *, data_dir=None) -> None:
    path = _consults_path(data_dir)
    with private_json_lock(path):
        consults = _consults(read_private_json(path, {}))
        if msg_id in consults:
            consults[msg_id]["closed"] = True
            _save_consults(path, consults)


def accept_envelope_status(envelope: dict, *, data_dir=None, on_card=None) -> str:
    """Verify and persist diplomatic mail before displaying it."""
    try:
        data = get_identity_data_dir(data_dir)
        recipient = ensure_agent_identity(data)["instance_id"]
        if not isinstance(envelope, dict) or envelope.get("to_id") != recipient:
            return "rejected"
        try:
            raw = validate_envelope(envelope)
        except (ValueError, TypeError):
            return "rejected"
        peer = next((peer for peer in list_peers(data) if peer["instance_id"] == envelope["from_id"]), None)
        if peer is None:
            return "retry"
        if not verify_envelope_signature(envelope, peer["pubkey_hex"]):
            return "rejected"

        path = data / "inbox" / ".receipts.json"
        receipt = f"{peer['instance_id']}:{envelope['msg_id']}"
        with private_json_lock(path):
            now = time.time()
            seen = {key: expiry for key, expiry in read_private_json(path, {}).items() if expiry > now}
            if receipt in seen:
                return "accepted"
            text = f"{diplomatic_badge(envelope)}\n{envelope['text']}".strip()
            if raw is not None:
                attachment = _save_attachment(data / "inbox" / f"from_{peer['short_id']}", envelope, raw)
                text += f"\n[已存至收件箱 {attachment.name}]"
            if envelope["kind"] == "CONSULT":
                _record_consult(envelope, data)
                text += "\n直接回复「回他：…」即可转达。"
            seen[receipt] = envelope["ts"] + ENVELOPE_TTL
            write_private_json(path, seen)
    except OSError:
        return "retry"
    if on_card is not None:
        on_card(text)
    return "accepted"


def accept_envelope(envelope: dict, *, data_dir=None, on_card=None) -> bool:
    return accept_envelope_status(envelope, data_dir=data_dir, on_card=on_card) == "accepted"
