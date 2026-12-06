"""Identity, peer pairing and private cloud tenant administration commands."""

from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path


def _data_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", type=Path, help="Override the instance or relay data directory")


def register_peer_commands(sub) -> None:
    identity = sub.add_parser("identity", help="Show or update this butler's identity")
    _data_argument(identity)
    identity.add_argument("--set-name")
    identity.add_argument("--set-title")
    identity.set_defaults(peer_handler=_identity)

    peers = sub.add_parser("peer", help="Pair and manage trusted butlers").add_subparsers(dest="peer_action", required=True)
    for action in ("list", "pair-create", "pair-claim", "remove", "reset-relay-key"):
        parser = peers.add_parser(action)
        _data_argument(parser)
        parser.set_defaults(peer_handler=_peer)
        if action == "remove":
            parser.add_argument("instance_id")
        if action == "reset-relay-key" or action.startswith("pair-"):
            parser.add_argument("--relay-url", required=action == "reset-relay-key")
        if action.startswith("pair-"):
            parser.add_argument("--owner-alias", default="")
        if action == "pair-claim":
            parser.add_argument("code")

    tenants = sub.add_parser("tenant", help="Manage the private WeCom tenant registry").add_subparsers(dest="tenant_action", required=True)
    for action in ("add", "list", "remove"):
        parser = tenants.add_parser(action)
        _data_argument(parser)
        parser.set_defaults(peer_handler=_tenant)
        if action in {"add", "remove"}:
            parser.add_argument("--slot", required=True)
        if action == "add":
            for option in ("instance-id", "pubkey", "name", "owner-userid", "agent-id"):
                parser.add_argument(f"--{option}", required=True)
            parser.add_argument("--corp-id", "--wecom-corp-id")
            for option in ("secret", "token", "aes-key"):
                parser.add_argument(f"--{option}", help="Prompts securely if omitted")


def _print(payload) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _identity(args) -> int:
    from core.identity import ensure_agent_identity, update_agent_profile

    if args.set_name is None and args.set_title is None:
        return _print(ensure_agent_identity(args.data_dir))
    from scripts.cockpit_identity_api import notify_hud_identity_changed

    profile = update_agent_profile(agent_name=args.set_name, owner_title=args.set_title, data_dir=args.data_dir)
    notify_hud_identity_changed(args.data_dir)
    return _print(profile)


def _peer(args) -> int:
    from app.peer_bridge import PeerRelayClient, PeerRelayError
    from core.identity import list_peers, remove_peer

    if args.peer_action == "list":
        try:
            PeerRelayClient(data_dir=args.data_dir).sync_paired_cards()
        except PeerRelayError:
            pass
        return _print(list_peers(args.data_dir))
    if args.peer_action == "remove":
        return _print({"removed": remove_peer(args.instance_id, data_dir=args.data_dir)})
    if args.peer_action == "reset-relay-key":
        from core.peer_settings import reset_relay_box_pin

        return _print({"reset": reset_relay_box_pin(args.relay_url, data_dir=args.data_dir)})
    client = PeerRelayClient(args.relay_url, data_dir=args.data_dir)
    if args.peer_action == "pair-create":
        return _print(client.pair_create(args.owner_alias))
    return _print(client.pair_claim(args.code, args.owner_alias))


def _public_tenant(tenant: dict) -> dict:
    return {key: tenant[key] for key in ("slot", "instance_id", "agent_name", "wecom_agent_id", "created_at")}


def _tenant(args) -> int:
    from core.settings import get_setting
    from scripts.cloud_peer_hub import list_tenants, remove_tenant, upsert_tenant

    if args.tenant_action == "list":
        return _print([_public_tenant(tenant) for tenant in list_tenants(args.data_dir)])
    if args.tenant_action == "remove":
        return _print({"removed": remove_tenant(args.slot, data_dir=args.data_dir)})
    corp_id = args.corp_id or get_setting("WECOM_CORP_ID")
    if not corp_id:
        raise ValueError("Supply --corp-id or configure WECOM_CORP_ID on the relay")
    tenant = dict(slot=args.slot, instance_id=args.instance_id, pubkey_hex=args.pubkey, agent_name=args.name,
                  owner_userid=args.owner_userid, wecom_corp_id=corp_id, wecom_agent_id=args.agent_id,
                  wecom_secret=args.secret or getpass.getpass("WeCom application secret: "),
                  wecom_token=args.token or getpass.getpass("WeCom callback token: "),
                  wecom_aes_key=args.aes_key or getpass.getpass("WeCom callback AES key: "))
    return _print(_public_tenant(upsert_tenant(tenant, data_dir=args.data_dir)))
