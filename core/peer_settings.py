"""Instance-scoped relay settings, with the deployment environment as fallback."""

from __future__ import annotations

import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

from core.identity import get_identity_data_dir, private_json_lock, read_private_json, write_private_json
from core.settings import get_cloud_host, get_cloud_port, get_setting

RELAY_URL = "JARVIS_PEER_RELAY_URL"
TENANT_BRIDGE = "JARVIS_TENANT_BRIDGE"


def normalize_relay_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected a relay URL")
    value = value.strip()
    if not value:
        return ""
    if any(ch.isspace() or not ch.isprintable() or ch in "\\%" for ch in value):
        raise ValueError("Invalid relay URL")
    url = urlsplit(value)
    if (not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment
            or url.path not in {"", "/"} or url.port == 0):
        raise ValueError("Use a relay origin without a path or credentials")
    if url.scheme not in {"http", "https"}:
        raise ValueError("The relay URL scheme must be http or https")
    return f"{url.scheme}://{url.netloc.lower()}"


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
            try:
                is_ip = bool(ipaddress.ip_address(host.strip("[]")))
            except ValueError:
                is_ip = False
            scheme = "http" if is_ip else "https"
            host = f"[{host}]" if ":" in host and not host.startswith("[") else host
            relay_url = f"{scheme}://{host}:{get_cloud_port(env_file=env_path)}"
    bridge_enabled = saved.get(TENANT_BRIDGE)
    if bridge_enabled is None:
        bridge_enabled = get_setting(TENANT_BRIDGE, env_file=env_path) == "1"
    try:
        return normalize_relay_url(relay_url), bridge_enabled is True
    except ValueError:
        return "", bridge_enabled is True


def save_relay_settings(relay_url: str, tenant_bridge_enabled: bool, *, data_dir=None) -> None:
    relay_url = normalize_relay_url(relay_url)
    if type(tenant_bridge_enabled) is not bool:
        raise ValueError("Tenant bridge setting must be a boolean")
    path = _settings_path(data_dir)
    with private_json_lock(path):
        write_private_json(path, {RELAY_URL: relay_url, TENANT_BRIDGE: tenant_bridge_enabled})
