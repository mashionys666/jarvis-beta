"""Local provisioning, sealed export to the owner, and signed founder destruction."""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path

from core.identity import canonical_json, ensure_agent_identity, identity_matches_key, private_json_lock
from core.peer_crypto import open_peer_identity_box, seal_for_peer
from core.personal_vault import VaultStore, checked, external_root


def _export_aad(principal):
    return canonical_json(["vault-export", 1, principal])


def _save_new(path, data):
    target = external_root(path)
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def export_frozen(vault, public, destination):
    if not identity_matches_key(vault.principal, public):
        raise ValueError("Recipient must own the vault")
    target = external_root(destination)
    if any(target.is_relative_to(root) for root in (vault.store.root, vault.store.keys)):
        raise ValueError("Choose separate export storage")
    with private_json_lock(vault.meta):
        info = vault.info()
        if info["status"] != "frozen" or info.get("encrypting"):
            raise ValueError("Freeze the member before export")
        records = {}
        for entry in vault.root.rglob("*"):
            if not checked(entry).is_file() or entry.name in {"policy.json", "policy.json.lock"}:
                continue
            name = entry.relative_to(vault.root).as_posix()
            raw = vault._read(name, info["encrypted"])
            records[name] = base64.b64encode(raw).decode("ascii") if name.endswith(".bin") else raw
        aad = _export_aad(vault.principal)
        box = seal_for_peer(public, canonical_json(records), aad=aad)
        _save_new(target, canonical_json({"principal": vault.principal, "box": box}))


def receive(source, destination, *, data_dir=None):
    principal = ensure_agent_identity(data_dir)["instance_id"]
    packet = json.loads(checked(source).read_bytes())
    if principal != packet["principal"]:
        raise ValueError("Wrong recipient")
    raw = open_peer_identity_box(packet["box"], aad=_export_aad(principal), data_dir=data_dir)
    _save_new(destination, raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("init", "export", "freeze", "thaw", "encrypt"):
        cmd = commands.add_parser(action)
        cmd.add_argument("principal")
        cmd.add_argument("--root", type=Path, default=os.getenv("JARVIS_VAULT_ROOT", "/var/lib/jarvis/vaults"))
        if action == "init":
            cmd.add_argument("--encrypted", action="store_true", default=None)
        if action == "export":
            cmd.add_argument("--recipient-public", required=True)
            cmd.add_argument("--output", type=Path, required=True)
    cmd = commands.add_parser("receive")
    cmd.add_argument("source", type=Path)
    cmd.add_argument("--output", type=Path, required=True)
    cmd = commands.add_parser("destroy")
    cmd.add_argument("principal")
    cmd.add_argument("--confirm", required=True)
    cmd = commands.add_parser("pin")
    cmd.add_argument("url")
    cmd.add_argument("--verified-public", required=True)
    args = parser.parse_args()
    if args.action == "pin":
        from core.peer_settings import pin_relay_box_key
        pin_relay_box_key(args.url, args.verified_public)
    elif args.action == "receive":
        receive(args.source, args.output)
    elif args.action == "destroy":
        from app.peer_bridge import PeerRelayClient
        from core.vault_control import ROUTE
        if args.confirm != "DESTROY " + args.principal:
            parser.error("Use --confirm 'DESTROY <principal>' after backup and tenant removal")
        PeerRelayClient().post(ROUTE, {"action": "destroy", "principal": args.principal, "confirm": args.confirm})
    else:
        store = VaultStore(args.root, encrypted=os.getenv("JARVIS_VAULT_ENCRYPT") == "1",
                           keys=os.getenv("JARVIS_VAULT_KEYS") or None)
        vault = store.for_identity(args.principal)
        if args.action == "init":
            vault.create(encrypted=args.encrypted)
            if args.encrypted and not vault.info()["encrypted"]:
                parser.error("Existing plaintext vault, encryption cannot be changed in place")
        elif args.action == "encrypt":
            vault.encrypt_frozen()
        elif args.action == "export":
            export_frozen(vault, args.recipient_public, args.output)
        else:
            vault.policy(args.action)


if __name__ == "__main__":
    main()
