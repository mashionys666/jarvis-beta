"""Presentation-only model data shared by the cockpit and its architecture diagram."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from core.identity import DEFAULT_AGENT_NAME, get_agent_display_name

_PROVIDERS = {"agy", "codex", "domestic", "watergate", "watergate_openai", "watergate_gemini"}
_MODEL_LABEL = re.compile(r"[\w .()+-]{1,100}")
_SENSITIVE_LABEL = re.compile(r"\b(?:sk|pk)-[\w-]{6,}|\b\d{1,3}(?:\.\d{1,3}){3}\b", re.IGNORECASE)


def cockpit_brand_name(*, live_server: bool, data_dir=None) -> str:
    return get_agent_display_name(data_dir) if live_server else DEFAULT_AGENT_NAME


def _provider_id(value: str) -> str:
    return value if value in _PROVIDERS else "custom"


def _model_label(value: Any) -> str:
    label = str(value or "").strip()
    if _MODEL_LABEL.fullmatch(label) and not _SENSITIVE_LABEL.search(label):
        return label
    # Model IDs may have a vendor namespace. Present the name without it.
    vendor, slash, model = label.partition("/")
    if slash and _MODEL_LABEL.fullmatch(vendor) and _MODEL_LABEL.fullmatch(model) and not _SENSITIVE_LABEL.search(label):
        return model
    return ""


def _public_target(target: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not target:
        return None
    provider = _provider_id(str(target.get("provider_id") or ""))
    model = _model_label(target.get("model"))
    display = model or "Custom"
    short = display[:28]
    label = "Custom"
    if provider != "custom":
        label = _model_label(target.get("provider_label")) or provider
        display = _model_label(target.get("display_label")) or model or label
        short = str(target.get("short_tag") or provider)
    return {
        "provider_id": provider, "provider_label": label, "model": model,
        "display_label": display, "short_tag": short, "unconnected": bool(target.get("unconnected")),
    }


def public_slots_overview(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Keep model labels, routing states and counts in the unauthenticated overview."""
    slots = [
        {**{key: row[key] for key in ("slot", "title", "is_custom")},
         **{key: _public_target(row.get(key)) for key in ("primary", "fallback_1", "fallback_2")}}
        for row in summary["slots"]
    ]
    connected = list(dict.fromkeys(_provider_id(pid) for pid in summary["connected_providers"]))
    model_short = next((row["primary"]["short_tag"] for row in slots
                        if row["primary"] and not row["primary"]["unconnected"]
                        and row["primary"]["provider_id"] in connected), "")
    preset = summary["active_preset"]
    if preset not in {"system_default", "default_dual_oauth", "dec08_post_gpt", "pure_api", "custom"}:
        preset = "custom"
    return {
        "active_preset": preset, "has_custom_routing": summary["has_custom_routing"],
        "any_provider_connected": summary["any_provider_connected"], "connected_providers": connected,
        "custom_provider_count": summary["custom_provider_count"], "custom_aliases": [],
        "slots": slots, "model_short": model_short,
    }
