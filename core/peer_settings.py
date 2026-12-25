"""Instance-scoped relay settings, with the deployment environment as fallback."""

from __future__ import annotations

import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

from core.identity import get_agent_profile, get_identity_data_dir, private_json_lock, read_private_json, write_private_json
from core.settings import get_cloud_host, get_cloud_port, get_setting

_BOX_PINS = "relay_box_pubkeys"
_NAME_RECEIPT = "name_registration"

RELAY_URL = "JARVIS_PEER_RELAY_URL"
TENANT_BRIDGE = "JARVIS_TENANT_BRIDGE"


_RELAY_ADDRESS_HINT = "中继地址请只填根地址（如 http://<服务器IP>:18443），不要带路径或参数。"


def normalize_relay_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError(_RELAY_ADDRESS_HINT)
    value = value.strip()
    if not value:
        return ""
    if any(ch.isspace() or not ch.isprintable() or ch in "\\%?#" for ch in value):
        raise ValueError(_RELAY_ADDRESS_HINT)

    value = value.rstrip("/")
    has_scheme = "://" in value
    if not has_scheme and value.count(":") > 1 and not value.startswith("["):
        value = f"[{value}]"
    try:
        url = urlsplit(value if has_scheme else f"//{value}")
        host = url.hostname
        port = url.port
    except ValueError as exc:
        raise ValueError(_RELAY_ADDRESS_HINT) from exc
    if (not host or url.username is not None or url.password is not None or url.path
            or url.netloc.endswith(":") or port == 0):
        raise ValueError(_RELAY_ADDRESS_HINT)

    if has_scheme:
        scheme = url.scheme
        if scheme not in {"http", "https"}:
            raise ValueError(_RELAY_ADDRESS_HINT)
    else:
        try:
            address = ipaddress.ip_address(host)
            is_local = address.version == 4 or address.is_loopback
        except ValueError:
            is_local = host.rstrip(".") == "localhost"
        scheme = "http" if is_local or port == 18443 else "https"
    return f"{scheme}://{url.netloc.lower()}"


def _settings_path(data_dir) -> Path:
    return get_identity_data_dir(data_dir) / "memory" / ".peer_settings.json"


def get_relay_settings(data_dir=None, *, env_path: Path | None = None) -> tuple[str, bool]:
    saved = read_private_json(_settings_path(data_dir), {})
    if env_path is None and data_dir is not None and get_identity_data_dir(data_dir) != get_identity_data_dir():
        env_path = get_identity_data_dir(data_dir) / ".env"
    relay_url = saved.get(RELAY_URL)
    if relay_url is None:
        relay_url = get_setting(RELAY_URL, env_file=env_path)
        if not relay_url and (host := get_cloud_host(env_file=env_path)):
            host = f"[{host}]" if ":" in host and not host.startswith("[") else host
            relay_url = f"{host}:{get_cloud_port(env_file=env_path)}"
    bridge_enabled = saved.get(TENANT_BRIDGE)
    if bridge_enabled is None:
        bridge_enabled = get_setting(TENANT_BRIDGE, env_file=env_path) == "1"
    try:
        return normalize_relay_url(relay_url), bridge_enabled is True
    except ValueError:
        return "", bridge_enabled is True


def save_relay_settings(relay_url: str, tenant_bridge_enabled: bool, *, data_dir=None, timers=None) -> None:
    relay_url = normalize_relay_url(relay_url)
    if type(tenant_bridge_enabled) is not bool:
        raise ValueError("Tenant bridge setting must be a boolean")
    path = _settings_path(data_dir)
    with private_json_lock(path):
        saved = read_private_json(path, {})
        if saved.get(RELAY_URL) != relay_url:
            saved.pop(_NAME_RECEIPT, None)
            saved.pop("host_handoff", None)
            saved.pop("daily_brief", None)
            saved.pop("member_timers", None)
        if timers is not None and type(timers) is not bool:
            raise ValueError("Invalid timer consent")
        if not tenant_bridge_enabled or timers is False:
            saved.pop("member_timers", None)
        elif timers:
            pin = saved.get(_BOX_PINS, {}).get(relay_url)
            if not pin:
                raise ValueError("请先验证当前中继公钥，再启用定时提醒托管。")
            saved["member_timers"] = [relay_url, pin]
        saved.update({RELAY_URL: relay_url, TENANT_BRIDGE: tenant_bridge_enabled})
        write_private_json(path, saved)


def _name_receipt(profile, relay_url, pin):
    return [relay_url, pin, profile.get("instance_id"), profile.get("name_revision", "")]


def name_sync_state(profile: dict, relay_url: str, *, data_dir=None) -> str:
    if not relay_url:
        return "local_only"
    saved = read_private_json(_settings_path(data_dir), {})
    pin = saved.get(_BOX_PINS, {}).get(relay_url)
    if pin and profile.get("instance_id") and saved.get(_NAME_RECEIPT) == _name_receipt(profile, relay_url, pin):
        return "registered"
    return "pending"


def remember_name_registration(profile: dict, relay_url: str, pin: str | None, *, data_dir=None, env_path=None) -> None:
    """A late response must never replace the receipt for a newer rename or relay."""
    if not pin:
        return
    path = _settings_path(data_dir)
    with private_json_lock(path):
        saved = read_private_json(path, {})
        if saved.get(_BOX_PINS, {}).get(relay_url) != pin:
            return
        receipt = _name_receipt(profile, relay_url, pin)
        if saved.get(_NAME_RECEIPT) == receipt or get_relay_settings(data_dir, env_path=env_path)[0] != relay_url:
            return
        if receipt == _name_receipt(get_agent_profile(data_dir), relay_url, pin):
            saved[_NAME_RECEIPT] = receipt
            write_private_json(path, saved)


def member_timer_grant(data_dir, relay_url):
    saved = read_private_json(_settings_path(data_dir), {})
    pin = saved.get(_BOX_PINS, {}).get(relay_url)
    return bool(pin and saved.get("member_timers") == [relay_url, pin])


def host_handoff_enabled(data_dir, relay_url: str) -> bool:
    if not relay_url:
        return False
    saved = read_private_json(_settings_path(data_dir), {})
    pin = saved.get(_BOX_PINS, {}).get(relay_url)
    return bool(pin and saved.get("host_handoff") == [relay_url, pin])


def brief_enabled(data_dir, relay_url):
    saved = read_private_json(_settings_path(data_dir), {})
    pin = saved.get(_BOX_PINS, {}).get(relay_url)
    return bool(pin and saved.get("daily_brief") == [relay_url, pin])


def set_brief(data_dir, relay_url, enabled):
    """Separate consent, bound to the current primary relay and its verified key."""
    path = _settings_path(data_dir)
    with private_json_lock(path):
        saved = read_private_json(path, {})
        if type(enabled) is not bool or get_relay_settings(data_dir)[0] != relay_url:
            raise ValueError("Relay changed")
        if enabled:
            pin = saved.get(_BOX_PINS, {}).get(relay_url)
            if not pin:
                raise ValueError("Unpinned relay")
            saved["daily_brief"] = [relay_url, pin]
        else:
            saved.pop("daily_brief", None)
        write_private_json(path, saved)


def set_host_handoff(data_dir, relay_url: str, enabled: bool, *, env_path=None) -> None:
    path = _settings_path(data_dir)
    with private_json_lock(path):
        saved = read_private_json(path, {})
        if type(enabled) is not bool or get_relay_settings(data_dir, env_path=env_path)[0] != relay_url:
            raise ValueError("请重新确认当前中继。")
        pin = saved.get(_BOX_PINS, {}).get(relay_url)
        if enabled and not pin:
            raise ValueError("请先验证当前中继公钥。")
        if enabled:
            saved["host_handoff"] = [relay_url, pin]
        else:
            saved.pop("host_handoff", None)
        write_private_json(path, saved)


def pin_relay_box_key(relay_url: str, pubkey_hex: str, *, data_dir=None,
                      require_current: bool = False, env_path: Path | None = None) -> str:
    from core.peer_crypto import normalize_relay_box_public_key

    relay_url = normalize_relay_url(relay_url)
    pubkey_hex = normalize_relay_box_public_key(pubkey_hex)
    if not relay_url:
        raise ValueError("请先配置中继地址。")
    path = _settings_path(data_dir)
    with private_json_lock(path):
        # The cockpit may still show the previous address while a different
        # window saves a new one. Check under the same lock as save_relay_settings.
        if require_current and get_relay_settings(data_dir, env_path=env_path)[0] != relay_url:
            raise ValueError("Relay address changed")
        saved = read_private_json(path, {})
        pins = saved.setdefault(_BOX_PINS, {})
        pinned = pins.get(relay_url)
        if pinned is None:
            pins[relay_url] = pubkey_hex
            write_private_json(path, saved)
        elif pinned != pubkey_hex:
            raise ValueError("中继加密公钥已变更。请核实云端公钥，确认后再手动重置固定公钥。")
    return pubkey_hex


def reset_relay_box_pin(relay_url: str, *, data_dir=None) -> bool:
    relay_url = normalize_relay_url(relay_url)
    path = _settings_path(data_dir)
    with private_json_lock(path):
        saved = read_private_json(path, {})
        pins = saved.get(_BOX_PINS, {})
        if relay_url not in pins:
            return False
        del pins[relay_url]
        receipt = saved.get(_NAME_RECEIPT)
        if isinstance(receipt, list) and receipt[:1] == [relay_url]:
            saved.pop(_NAME_RECEIPT)
        if saved.get("member_timers") and saved["member_timers"][0] == relay_url:
            saved.pop("member_timers")
        if saved.get("daily_brief") and saved["daily_brief"][0] == relay_url:
            saved.pop("daily_brief")
        if saved.get("host_handoff") and saved["host_handoff"][0] == relay_url:
            saved.pop("host_handoff", None)
        write_private_json(path, saved)
    return True
