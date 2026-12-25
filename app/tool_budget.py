from __future__ import annotations

import json
import re
import time
from pathlib import Path
from uuid import uuid4

from core.paths import get_data_dir, require_plain_path

_TOOL_MARKUP = re.compile(
    r"<\s*(tool_call|function_calls)\b[^>]*>.*?(?:<\s*/\s*\1\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_TOOL_TAG = re.compile(r"<\s*/?\s*(?:tool_call|function_calls)\b[^>]*(?:>|$)", re.IGNORECASE)
_SCRIPT_COMMAND = re.compile(
    r"(?im)(?:^[ \t]*[\x60~]{3,}(?:bash|shell|sh|powershell|pwsh|cmd|text)?[ \t]*\n)?"
    r"(?<![\w-])(?:py\s+-3(?:\.\d+)?|python(?:3|\.exe)?)\s+(?:-u\s+)?"
    r"(?=[^\r\n]*(?:scripts[/\\]|-m\s+app\.))[^\r\n\x60]*"
    r"(?:\r?\n[ \t]*[\x60~]{3,}[ \t]*(?=\r?$))?"
)
_EMPTY_CODE = re.compile(r"(?m)^[ \t]*[\x60~]{3,}\w*[ \t]*\n\s*[\x60~]{3,}[ \t]*$")


def strip_leaked_tool_markup(text: str) -> str:
    """Remove internal pseudo-tool calls from visible answers."""
    clean = _TOOL_TAG.sub("", _TOOL_MARKUP.sub("", text or ""))
    stripped = _SCRIPT_COMMAND.sub("", clean)
    if stripped != text:
        stripped = _EMPTY_CODE.sub("", stripped)
    return stripped.strip()


def strip_cli_command_examples(text: str) -> str:
    return _SCRIPT_COMMAND.sub("", text)


def model_receipt(name: str, action: str, result: dict, data_dir: Path | None) -> dict:
    """Keep native absolute paths local. A delivered file must still pass attachment checks."""
    if not result.get("ok"):
        return result
    if name in {"local_workspace", "media_craft"} and isinstance(result.get("data"), dict):
        data = dict(result["data"])
        path = data.pop("path", None)
        if isinstance(path, str) and path:
            root = Path(data_dir or get_data_dir(auto_bootstrap=False)) / "workspace"
            try:
                relative = Path(path).relative_to(root)
                if not data.get("external") and ".." not in relative.parts:
                    data["path"] = relative.as_posix()
            except ValueError:
                pass
        return {**result, "data": data}
    if (name, action) == ("memory_drawer", "record"):
        try:
            receipt = json.loads(result.get("output", ""))
        except (ValueError, TypeError):
            receipt = None
        fields = ("ok", "uid", "drawer", "event_date", "direction", "currency", "amount", "category")
        brief = {k: receipt[k] for k in fields if k in receipt} if isinstance(receipt, dict) else {}
        return {**result, "output": json.dumps(brief, ensure_ascii=False, separators=(",", ":"))}
    return result


READ_RESULT = "read_tool_result"
_PAGE_CHARS = 6000


def _archive_output(tool_name: str, raw_output: str, data_dir: Path | None) -> str:
    folder = (data_dir or get_data_dir(auto_bootstrap=False)) / "tool_results"
    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", tool_name)[:64]
    path = folder / f"{time.time_ns()}_{safe_name}_{uuid4().hex[:8]}.txt"
    cutoff = time.time() - 3 * 86400
    try:
        require_plain_path(folder).mkdir(parents=True, exist_ok=True)
        for old in folder.glob("*.txt"):
            try:
                if old.is_file() and require_plain_path(old).stat().st_mtime < cutoff:
                    old.unlink()
            except (OSError, ValueError):
                continue
        path.write_text(raw_output, encoding="utf-8", newline="")
    except (OSError, ValueError):
        return ""
    return f"tool_results/{path.name}"


def budget_tool_output(
    tool_name: str, raw_output: str, *, data_dir: Path | None = None, limit: int = _PAGE_CHARS,
    pages: dict[str, str] | None = None, archive: bool = True,
) -> str:
    if len(raw_output) <= limit:
        return raw_output
    key = _archive_output(tool_name, raw_output, data_dir) if archive else ""
    if pages is not None:
        # The key identifies an immutable, already redacted result of this
        # loop. Never resolve a model-supplied path on the host filesystem.
        key = key or f"turn-{uuid4().hex}"
        pages[key] = raw_output
        offset = max(0, limit - len(key) - 100)
        return raw_output[:offset] + f'\n[{len(raw_output)} chars. {READ_RESULT} path="{key}" offset={offset}]'
    reference = f"\n[完整输出已存于 {key}]" if key else "\n[输出超长，已截取]"
    return raw_output[:max(0, limit - len(reference))] + reference


def budget_receipt(name: str, result: dict, data_dir: Path | None, pages: dict[str, str]) -> dict:
    output = result.get("output")
    if isinstance(output, str) and len(output) > _PAGE_CHARS:
        result = {**result, "output": budget_tool_output(name, output, data_dir=data_dir, pages=pages)}
    # Native tools return structured data instead of subprocess stdout. Keep
    # these records in memory only and preserve the receipt's status and taint.
    if result.get("data") is not None:
        raw = json.dumps(result["data"], ensure_ascii=False, separators=(",", ":"))
        if len(raw) > _PAGE_CHARS:
            preview = budget_tool_output(name, raw, pages=pages, archive=False)
            result = {**result, "data": {"json_preview": preview}}
    return result


def read_result_page(pages: dict[str, str], args: dict) -> dict:
    key, offset = args.get("path"), args.get("offset", 0)
    if (args.keys() - {"path", "offset"} or not isinstance(key, str) or key not in pages
            or type(offset) is not int or not 0 <= offset < len(pages[key])):
        return {"ok": False, "status": "blocked", "message": "Invalid result reference or character offset."}
    raw = pages[key]
    end = offset + _PAGE_CHARS
    return {"ok": True, "output": raw[offset:end], "total_chars": len(raw),
            "next_offset": end if end < len(raw) else None}


def micro_compact_messages(messages: list[dict], *, keep_recent_results: int = 3) -> list[dict]:
    """Preserve protocol pairing while replacing older tool-result bodies."""
    names = {}
    for message in messages:
        for call in message.get("tool_calls") or ():
            names[call.get("id")] = (call.get("function") or {}).get("name")
        content = message.get("content")
        if message.get("role") == "assistant" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    names[block.get("id")] = block.get("name")

    keep = max(0, keep_recent_results)
    result = []
    for message in reversed(messages):
        content = message.get("content")
        if message.get("role") == "tool":
            if keep:
                keep -= 1
            else:
                name = names.get(message.get("tool_call_id")) or message.get("name") or "工具"
                message = {**message, "content": f"[已归档早期工具输出: {name}]"}
        elif message.get("role") == "user" and isinstance(content, list):
            blocks = list(content)
            for i in range(len(blocks) - 1, -1, -1):
                block = blocks[i]
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                if keep:
                    keep -= 1
                else:
                    name = names.get(block.get("tool_use_id")) or "工具"
                    blocks[i] = {**block, "content": f"[已归档早期工具输出: {name}]"}
            message = {**message, "content": blocks}
        elif message.get("role") == "user" and isinstance(message.get("parts"), list):
            parts = list(message["parts"])
            for i in range(len(parts) - 1, -1, -1):
                part = parts[i]
                response = part.get("functionResponse") if isinstance(part, dict) else None
                if not isinstance(response, dict):
                    continue
                if keep:
                    keep -= 1
                else:
                    parts[i] = {**part, "functionResponse": {**response, "response": {"archived": True}}}
            message = {**message, "parts": parts}
        result.append(message)
    return list(reversed(result))
