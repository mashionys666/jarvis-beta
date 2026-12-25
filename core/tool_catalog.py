"""Tool discovery, shared by the work manual, transports and service inventory.

These are visibility rules only. The host still validates each requested action.
Service-to-tool grants belong to SkillNode.exposed_tools.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Iterable


@dataclass(frozen=True)
class Binding:
    domain: str
    source: str
    cli: str = "page"  # page, quick (daily only), inline (host protocol)
    api_starter: bool = False
    owner_direct: bool = False


# No default access. New tools must choose an existing source or implement one.
CATALOG = MappingProxyType({
    "todo_manage": Binding("desk_schedule", "local", "quick", True),
    "timer_remind": Binding("desk_schedule", "local", "quick", True),
    "plan_schedule": Binding("desk_schedule", "brain", owner_direct=True),
    "special_dates": Binding("desk_schedule", "local", owner_direct=True),
    "memory_drawer": Binding("memory_vault", "local", api_starter=True),
    "memory_recall": Binding("memory_vault", "local", "quick"),
    "memory_sync": Binding("memory_vault", "service"),
    "local_workspace": Binding("workspace_media", "local"),
    "media_craft": Binding("workspace_media", "local"),
    "notify_wechat": Binding("channels_push", "service", "inline"),
    "feishu_doc": Binding("channels_push", "service"),
    "feishu_send_or_drive": Binding("channels_push", "service"),
    "peer_send": Binding("peer_diplomat", "paired"),
    "peer_ping": Binding("peer_diplomat", "paired"),
    "pc_control": Binding("system_worker", "local", owner_direct=True),
    "worker_ctl": Binding("system_worker", "service"),
    "theme_customize": Binding("system_worker", "local"),
    "persona_customize": Binding("system_worker", "local"),
    "butler_name": Binding("system_worker", "local", "inline", True),
    "cloud_standby_ctl": Binding("system_worker", "primary"),
    "session_ctl": Binding("system_worker", "local", "inline", True),
    "capability_scout": Binding("evolve_scout", "local"),
    "skill_forge": Binding("evolve_scout", "local"),
})


def _source(name: str) -> frozenset[str]:
    return frozenset(key for key, spec in CATALOG.items() if spec.source == name)


BASE_LOCAL_TOOLS = _source("local")
PERIPHERAL_TOOLS = _source("service")
_BRAIN = _source("brain")
_PAIRED = _source("paired")
_PRIMARY = _source("primary")
CLI_QUICK = frozenset(k for k, v in CATALOG.items() if v.cli == "quick")
CLI_INLINE = frozenset(k for k, v in CATALOG.items() if v.cli == "inline")
API_STARTERS = frozenset(k for k, v in CATALOG.items() if v.api_starter)
OWNER_DIRECT = CLI_QUICK | API_STARTERS | frozenset(k for k, v in CATALOG.items() if v.owner_direct)
# Session changes are cross-cutting proposals, outside domain prefetch.
TOOL_DOMAINS = {
    domain: frozenset(k for k, v in CATALOG.items() if v.domain == domain and k != "session_ctl")
    for domain in dict.fromkeys(v.domain for v in CATALOG.values())
}


def available_tools(service_tools: Iterable[str], *, brain: bool, paired: bool,
                    primary: bool, owner_route: bool) -> set[str]:
    """Resolve an already observed instance. No I/O, credentials or probes."""
    names = set(BASE_LOCAL_TOOLS)
    names.update(PERIPHERAL_TOOLS.intersection(service_tools))
    if brain:
        names.update(_BRAIN)
    if paired:
        names.update(_PAIRED)
    if primary:
        names.update(_PRIMARY)
    if owner_route:
        names.add("notify_wechat")
    return names
