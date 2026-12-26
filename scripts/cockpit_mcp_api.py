"""Authenticated Cockpit access to the local MCP registry."""

from __future__ import annotations

import asyncio
from pathlib import Path

from core.mcp_wire import WireError

_FIELDS = {
    "list": {"action"},
    "probe": {"action", "server"},
    "set": {"action", "server", "revision", "enabled", "mobile", "proxy"},
}
_ROW_KEYS = (
    "server", "label", "transport", "enabled", "mobile", "proxy", "ready", "detail", "revision",
    "credential", "stored",
)


def _valid(body: dict) -> bool:
    action = body.get("action")
    if not isinstance(action, str):
        return False
    fields = body.keys() - {"token"} if action == "set" else body.keys()
    if fields != _FIELDS.get(action):
        return False
    if action == "list":
        return True
    if not isinstance(body["server"], str) or not body["server"].strip():
        return False
    if action == "probe":
        return True
    return (
        isinstance(body["revision"], str)
        and len(body["revision"]) == 16
        and isinstance(body.get("token", ""), str)
        and all(type(body[key]) is bool for key in ("enabled", "mobile", "proxy"))
        and (body["enabled"] or not (body["mobile"] or body["proxy"]))
    )


def _public_rows(rows: list[dict]) -> list[dict]:
    return [{key: row[key] for key in _ROW_KEYS} for row in rows]


def handle_mcp(data_dir: Path, body: dict) -> tuple[int, dict]:
    if not _valid(body):
        return 400, {"ok": False, "error": "MCP 请求参数无效"}
    try:
        from core.mcp_registry import Registry

        registry = Registry(data_dir)
        rows = registry.rows()
        action = body["action"]
        if action == "list":
            return 200, {"ok": True, "servers": _public_rows(rows)}
        server = body["server"]
        row = next((item for item in rows if item["server"] == server), None)
        if row is None:
            return 404, {"ok": False, "error": "MCP 服务不存在，请重新打开列表"}
        if action == "probe":
            if not (row["enabled"] and row["ready"]):
                return 409, {"ok": False, "error": "请先启用并配置 MCP 服务"}
            result = asyncio.run(registry.probe(server))
            counts = {
                key: result[key] for key in ("tools", "resources", "prompts")
                if type(result.get(key)) is int and result[key] >= 0
            }
            if not counts:
                raise ValueError("Invalid probe result")
            return 200, {"ok": True, "counts": counts}
        if body["revision"] != row["revision"]:
            return 409, {"ok": False, "error": "MCP 配置已变更，请重新打开列表"}
        if body["proxy"] and row["transport"] != "https":
            return 400, {"ok": False, "error": "仅 HTTPS 服务支持回环代理"}
        token = body.get("token", "")
        if "token" in body and not (row["credential"] and row["transport"] == "https" and body["enabled"]):
            return 400, {"ok": False, "error": "该服务当前不接受凭据"}
        registry.set(
            server, body["revision"], enabled=body["enabled"], mobile=body["mobile"], proxy=body["proxy"],
            token=token,
        )
        return 200, {"ok": True, "servers": _public_rows(registry.rows())}
    except WireError as exc:
        if exc.status in (401, 403):
            return 403, {"ok": False, "reason": "service_auth", "error": "服务拒绝授权"}
        return 503, {"ok": False, "error": "MCP 服务连接失败"}
    except Exception:
        # Registry exceptions can include local paths, server replies and credentials.
        return 503, {"ok": False, "error": "MCP 操作失败，请检查服务配置后重试"}
