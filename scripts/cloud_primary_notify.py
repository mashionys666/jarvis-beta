"""Immediate replies for a signed primary desktop, bound to one cloud-side owner."""
from __future__ import annotations

import sqlite3
import time

from core.tenant_media import decode_images, validate_chunks
from core.wecom_recipient import recipient_error
from scripts.cloud_peer_hub import PeerHub, _AGENT, _Rejected, list_tenants
from scripts.cloud_peer_wecom import TokenUnavailable, push_delivery
from scripts.cloud_vault_runtime import primary_owner


def _target(hub: PeerHub, instance_id: str, key: str) -> dict | None:
    if (hub._primary() != instance_id or (hub._card(instance_id) or {}).get("pubkey_hex") != key
            or any(t["instance_id"] == instance_id for t in list_tenants(hub.data_dir))):
        return None
    # The normal outbox binding can probe WeCom for a visible member. Live chat
    # requires the same explicit owner as the authenticated callback instead.
    env = hub.env
    owner = primary_owner(env)
    agent = env.get("WECOM_AGENT_ID", "").strip()
    corp = env.get("WECOM_CORP_ID", "").strip()
    secret = env.get("WECOM_SECRET", "").strip()
    if recipient_error(owner) or not _AGENT.fullmatch(agent) or not corp or not secret:
        raise ValueError("invalid_primary_owner")
    return {"slot": "primary", "primary": True, "instance_id": instance_id, "owner_userid": owner,
            "wecom_agent_id": agent, "wecom_corp_id": corp, "wecom_secret": secret}


def notify_primary(hub: PeerHub, instance_id: str, key: str, data: dict) -> dict:
    """Handle an authenticated V2 envelope once, without a queue or recipient override."""
    target = _target(hub, instance_id, key)
    if not target:
        raise _Rejected(403, "primary_only")
    if data.keys() - {"chunks", "images"}:
        raise ValueError("invalid_primary_notification")
    images = decode_images(data.get("images", []))
    chunks = validate_chunks(data.get("chunks"), maximum=16, allow_empty=bool(images))
    # Match the per-minute outbox burst limit, independent of tenant push quotas.
    with hub._push_lock:
        now = time.monotonic()
        recent = [t for t in hub._push_times.get(instance_id, ()) if now - t < 60]
        if len(recent) >= 16:
            raise _Rejected(429, "primary_notify_rate_limited")
        hub._push_times[instance_id] = [*recent, now]

    def current():
        try:
            return target if _target(hub, instance_id, key) == target else None
        except (ValueError, OSError, sqlite3.Error):
            return None

    try:
        return {"pushed": push_delivery(hub.wecom, target, chunks, images, check=current, report_preflight=True)}
    except TokenUnavailable:
        # push_delivery raises this only before submitting the first text chunk.
        return {"pushed": False, "not_submitted": True}
