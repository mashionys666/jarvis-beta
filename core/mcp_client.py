"""Bounded MCP client. Only discovery negotiates versions. Operations never retry."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import re

from core.contracts import SchemaContract
from core.mcp_wire import WireError

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
KINDS = {"tools": "tools/call", "resources": "resources/read", "prompts": "prompts/get"}
INFO = {"name": "jarvis", "version": "1.0"}
MAX_WIRE_TEXT = 6000


class ProtocolError(ValueError):
    """Never expose server diagnostics, paths or authentication data."""


class Rejected(ProtocolError):
    def __init__(self, code):
        super().__init__("MCP request rejected")
        self.code = code


def _require(value):
    if not value:
        raise ProtocolError("Unsupported MCP response")


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def _header(value):
    if re.fullmatch("[!-~]+", value) and not value.startswith("=?base64?"):
        return value
    return "=?base64?" + base64.b64encode(value.encode()).decode("ascii") + "?="


def _schema(spec, depth=0):
    """Only expose JSON Schema constraints supported by the existing gate.
    Network-provided regular expressions and remote references are never evaluated.
    """
    _require(depth <= 8 and isinstance(spec, dict) and not spec.keys() - {
        "$schema", "$id", "title", "description", "type", "default", "examples", "properties",
        "additionalProperties", "required", "enum", "const", "minimum", "maximum", "minLength",
        "maxLength", "items", "minItems", "maxItems", "exclusiveMinimum", "exclusiveMaximum",
        "anyOf", "oneOf", "allOf", "format", "deprecated", "readOnly", "writeOnly",
    })
    props = spec.get("properties", {})
    _require(isinstance(props, dict) and isinstance(spec.get("required", []), list))
    _require(type(spec.get("additionalProperties", False)) is bool)
    for sub in props.values():
        _schema(sub, depth + 1)
    if "items" in spec:
        _schema(spec["items"], depth + 1)
    for field in ("oneOf", "anyOf", "allOf"):
        if field in spec:
            _require(isinstance(spec[field], list) and 0 < len(spec[field]) <= 12)
            for sub in spec[field]:
                _schema(sub, depth + 1)


@dataclass(frozen=True)
class Entry:
    kind: str
    name: str
    schema: dict
    description: str
    output: dict | None = None

    @classmethod
    def parse(cls, kind, row):
        name = row.get("uri" if kind == "resources" else "name")
        _require(isinstance(name, str) and 0 < len(name) <= 512 and name.isprintable())
        if kind == "tools":
            schema = row.get("inputSchema")
            _require(isinstance(schema, dict) and schema.get("type") == "object")
            if row.get("execution", {}).get("taskSupport") == "required":
                raise ProtocolError("Async task extension unsupported")
        else:
            schema = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
            for arg in row.get("arguments", []) if kind == "prompts" else ():
                key = arg.get("name")
                _require(isinstance(key, str) and key and key not in schema["properties"])
                schema["properties"][key] = {"type": "string"}
                if arg.get("required"):
                    schema["required"].append(key)
        _require(len(encode(schema)) <= 8192)
        _schema(schema)
        output = row.get("outputSchema") if kind == "tools" else None
        if output is not None:
            _schema(output)
        return cls(kind, name, schema, str(row.get("description") or "")[:180], output)

    def parameters(self, args):
        _require(isinstance(args, dict) and len(encode(args).encode()) <= 1024)
        if not self.schema.get("additionalProperties"):
            _require(not args.keys() - self.schema.get("properties", {}).keys())
        SchemaContract(self.name, self.schema).validate(args)
        if self.kind == "resources":
            return {"uri": self.name}
        return {"name": self.name, "arguments": args}

    def evidence(self, result):
        _require(result.get("resultType", "complete") == "complete")
        if result.get("isError"):
            return {"ok": False, "status": "reported_error"}
        if self.output is not None:
            structured = result.get("structuredContent")
            _require(isinstance(structured, dict))
            SchemaContract(self.name, self.output).validate(structured)
        if self.kind == "prompts":
            blocks = [m["content"] for m in result["messages"]]
        elif self.kind == "resources":
            blocks = result["contents"]
            _require(all(block["uri"] == self.name for block in blocks))
        elif isinstance(result.get("structuredContent"), dict):
            blocks = [{"text": encode(result["structuredContent"])}]
        else:
            blocks = result["content"]
        _require(isinstance(blocks, list) and len(blocks) <= 128)
        texts = [b["text"] for b in blocks if b.get("type", "text") == "text" and isinstance(b.get("text"), str)]
        text = "\n".join(texts)
        clipped = len(text) > MAX_WIRE_TEXT or len(texts) != len(blocks)
        return {"ok": True, "status": "partial" if clipped else "returned",
                "text": text[:MAX_WIRE_TEXT], "incomplete": clipped}


class Client:
    def __init__(self, wire, live=lambda: True):
        self.wire = wire
        self.version = MODERN
        self.live = live
        self.counter = 0
        self.kinds = ()

    async def _rpc(self, method, params, *, note=False, timeout=12):
        self.counter += 1
        headers = {}
        frame = {"jsonrpc": "2.0", "method": method, "params": dict(params)}
        if not note:
            frame["id"] = self.counter
        if method != "initialize":
            headers["MCP-Protocol-Version"] = self.version
        if self.version == MODERN:
            headers["Mcp-Method"] = method
            if method in KINDS.values():
                headers["Mcp-Name"] = _header(params.get("name") or params["uri"])
            frame["params"]["_meta"] = {
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": INFO,
            }
        if not self.live():
            raise PermissionError
        reply = await self.wire.exchange(frame, headers=headers, timeout=timeout)
        if not self.live():
            raise PermissionError
        if note:
            return {}
        _require(isinstance(reply, dict) and reply.get("jsonrpc") == "2.0"
                 and type(reply.get("id")) is int and reply["id"] == self.counter)
        if "error" in reply:
            _require("result" not in reply and isinstance(reply["error"], dict))
            raise Rejected(reply["error"].get("code"))
        result = reply.get("result")
        _require(isinstance(result, dict) and result.get("resultType", "complete") == "complete")
        return result

    async def start(self, *, legacy=False):
        try:
            if legacy:
                raise Rejected(-32601)
            result = await self._rpc("server/discover", {}, timeout=5)
        except (Rejected, WireError) as exc:
            if isinstance(exc, WireError) and exc.status not in (400, 404, 405):
                raise
            if isinstance(exc, Rejected) and exc.code not in (-32600, -32601, -32602):
                raise
            self.version = LEGACY[0]
            result = await self._rpc("initialize", dict(protocolVersion=self.version,
                                                       capabilities={}, clientInfo=INFO))
            _require(result.get("protocolVersion") in LEGACY)
            self.version = result["protocolVersion"]
            await self._rpc("notifications/initialized", {}, note=True)
        else:
            _require(isinstance(result.get("supportedVersions"), list)
                     and MODERN in result["supportedVersions"])
        caps = result.get("capabilities")
        _require(isinstance(caps, dict))
        self.kinds = tuple(k for k in KINDS if isinstance(caps.get(k), dict))
        return self.kinds

    async def catalog(self, kind, allowed):
        _require(kind in self.kinds)
        args, found, seen = {}, {}, set()
        for _ in range(8):
            result = await self._rpc(kind + "/list", args)
            rows = result.get(kind)
            _require(isinstance(rows, list) and len(rows) <= 512)
            for row in rows:
                _require(isinstance(row, dict))
                name = row.get("uri" if kind == "resources" else "name")
                if name not in allowed:
                    continue
                _require(name not in found)
                found[name] = Entry.parse(kind, row)
            cursor = result.get("nextCursor")
            if cursor is None or cursor == "":
                return found
            _require(isinstance(cursor, str) and len(cursor) <= 1024 and cursor not in seen)
            seen.add(cursor)
            args = {"cursor": cursor}
        raise ProtocolError("MCP list exceeded page limit")

    async def invoke(self, entry, args):
        _require(entry.kind in self.kinds)
        result = await self._rpc(KINDS[entry.kind], entry.parameters(args), timeout=25)
        return entry.evidence(result)
