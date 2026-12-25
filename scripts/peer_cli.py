"""Identity, peer pairing and private cloud tenant administration commands."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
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
    _register_peer_actions(peers, ("list", "stage", "confirm", "cancel", "pair-create", "pair-claim", "remove", "reset-relay-key"))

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


def _register_peer_actions(sub, actions, *, local_only=False) -> None:
    for action in actions:
        parser = sub.add_parser(action)
        _data_argument(parser)
        parser.set_defaults(peer_handler=_peer, local_only=local_only)
        if action == "remove":
            parser.add_argument("instance_id")
        if action == "stage":
            parser.add_argument("--target", required=True)
            parser.add_argument("--text", required=True)
        if action == "reset-relay-key" or action.startswith("pair-"):
            parser.add_argument("--relay-url", required=action == "reset-relay-key")
        if action.startswith("pair-"):
            parser.add_argument("--owner-alias", default="")
        if action == "pair-claim":
            parser.add_argument("code")


def _print(payload) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _identity(args) -> int:
    from app.identity_service import save_local_profile
    from core.identity import ensure_agent_identity
    from core.peer_settings import get_relay_settings, name_sync_state

    if args.set_name is None and args.set_title is None:
        profile = ensure_agent_identity(args.data_dir)
    else:
        profile = save_local_profile(agent_name=args.set_name, owner_title=args.set_title, data_dir=args.data_dir)
    relay = get_relay_settings(args.data_dir)[0]
    sync = name_sync_state(profile, relay, data_dir=args.data_dir)
    fields = ("instance_id", "short_id", "pubkey_hex", "agent_name", "owner_title", "capabilities", "capabilities_sig")
    return _print({**{key: profile[key] for key in fields}, "sync": sync})


def _peer(args) -> int:
    from app.peer_bridge import PeerRelayClient, PeerRelayError
    from core.identity import list_peers, remove_peer

    if args.peer_action == "list":
        if getattr(args, "local_only", False):
            fields = ("agent_name", "owner_alias", "short_id")
            return _print([{field: peer[field] for field in fields} for peer in list_peers(args.data_dir)])
        try:
            PeerRelayClient(data_dir=args.data_dir).sync_paired_cards()
        except PeerRelayError:
            pass
        return _print(list_peers(args.data_dir))
    if args.peer_action == "stage":
        from app.diplomat_orchestrator import build_peer_tool_proposal

        print(build_peer_tool_proposal(args.target, args.text, data_dir=args.data_dir))
        return 0
    if args.peer_action == "confirm":
        print("[PEER_CONFIRM]")
        return 0
    if args.peer_action == "cancel":
        print("[PEER_CANCEL]")
        return 0
    if args.peer_action == "remove":
        removed = remove_peer(args.instance_id, data_dir=args.data_dir)
        try:
            PeerRelayClient(data_dir=args.data_dir).pair_remove(args.instance_id)
        except PeerRelayError:
            pass
        return _print({"removed": removed})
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="List paired butlers or propose/confirm a local draft")
    commands = parser.add_subparsers(dest="peer_action", required=True)
    _register_peer_actions(commands, ("list", "stage", "confirm", "cancel"), local_only=True)
    args = parser.parse_args(argv)
    try:
        return args.peer_handler(args)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
