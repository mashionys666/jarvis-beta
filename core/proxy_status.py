"""Only observe endpoints selected by Windows or by the user's proxy settings."""
from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from core.settings import get_proxy_url


def wininet_proxy() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            if int(winreg.QueryValueEx(key, "ProxyEnable")[0] or 0):
                return str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
    except (OSError, ValueError, ImportError):
        pass
    return ""


def local_client(path: Path | None) -> bool:
    """Only explicitly configured local executable files may be started."""
    return bool(path and path.is_absolute() and not path.drive.startswith("\\\\")
                and path.suffix.lower() == ".exe" and path.is_file())


def _local_endpoints(raw: str):
    # WinINet allows one server or a separate server for each protocol.
    for item in raw.split(";"):
        prefix, separator, address = item.strip().partition("=")
        if not separator or not prefix.isalpha():
            address = item.strip()
        try:
            url = urlsplit(address.strip() if "://" in address else "//" + address.strip())
            port = url.port
            host = url.hostname
        except ValueError:
            continue
        if not port:
            continue
        if host in ("127.0.0.1", "localhost"):
            yield "127.0.0.1", port
        if host in ("::1", "localhost"):
            yield "::1", port


def pc_proxy_environment() -> dict[str, str]:
    """Only forward designated local overrides to PC status and proxy commands."""
    overrides = {}
    if client := os.environ.get("JARVIS_PROXY_CLIENT_EXE"):
        overrides["JARVIS_PROXY_CLIENT_EXE"] = client
    targets = _local_endpoints(os.environ.get("JARVIS_PROXY_URL", ""))
    local = ";".join(f"[{host}]:{port}" if ":" in host else f"{host}:{port}" for host, port in targets)
    if local:
        overrides["JARVIS_PROXY_URL"] = local
    return overrides


def local_program_environment() -> dict[str, str]:
    from core.isolation_guard import build_sanitized_agent_env

    return {k: v for k, v in build_sanitized_agent_env().items() if not k.upper().endswith("_PROXY")}


@dataclass(frozen=True)
class ProxyObservation:
    system_enabled: bool
    url_configured: bool
    endpoints: tuple[tuple[str, int], ...]
    listeners: tuple[tuple[str, int], ...]

    def evidence(self) -> dict:
        if self.listeners:
            state = "local_listener_detected"
        elif self.endpoints:
            state = "configured_local_listener_not_detected"
        elif self.system_enabled or self.url_configured:
            state = "configured_endpoint_unverified"
        else:
            state = "unknown"
        return {
            "state": state,
            "windows_proxy_enabled": self.system_enabled,
            "proxy_url_configured": self.url_configured,
            "local_listening_ports": sorted({port for _, port in self.listeners}),
            "external_connectivity_tested": False,
        }


def observe_proxy(check: Callable[[str, int], bool]) -> ProxyObservation:
    system, configured = wininet_proxy(), get_proxy_url()
    endpoints = tuple(dict.fromkeys(ep for value in (system, configured) for ep in _local_endpoints(value)))
    listeners = tuple(ep for ep in endpoints if check(*ep))
    return ProxyObservation(bool(system), bool(configured), endpoints, listeners)
