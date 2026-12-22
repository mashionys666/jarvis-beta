"""Bounded function calling for OpenAI Chat, Responses, and Anthropic HTTP channels."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError
from uuid import uuid4

from app.desktop_actions import CURRENT, NoAnswer
from app.turn_feedback import TURN_EVENT, Phase, ToolReturn
from app import task_path
from app.tool_budget import budget_tool_output, micro_compact_messages, model_receipt, strip_leaked_tool_markup
from app.work_manual import LOOKUP, resolve_lookup
from app.tools import execute_structured_tool, get_api_tool_schemas, get_tool_display_name
from core.failover_budget import FailoverDenied, current_budget
from core.i18n import get_lang
from core.triage_guard import extract_trusted_header

MAX_ROUNDS = 8
_TOOL_CACHE_TTL = 30 * 60
_tools_unavailable_until: dict[tuple[str, str, str, str], float] = {}
_cache_generation = 0
_cache_lock = Lock()
_COMPLETION_CLAIM = re.compile(
    r"已(?:经)?\s*(?:(?:为|帮)(?:你|您))?\s*(?:成功\s*)?"
    r"(?:添加|加入|记入|记录|设好|设置|创建|定好|登记|写入|保存|取消|完成|删除)"
    r"(?:好|了)?\s*(?:这[条个项笔])?\s*(?:待办|提醒|闹钟|计划|账目|账单|支出|收入|备忘)"
    r"|(?:待办|提醒|闹钟|计划|账目|账单|备忘)(?:已经?|已成功)\s*(?:添加|记录|设好|设置|创建|保存|取消)"
    r"|\b(?:I've|I have|I)\s+(?:added|created|set|saved|recorded|cancelled|canceled)"
    r"\s+(?:your |an? |the )?(?:to-do|todo|reminder|alarm|plan|expense|note)\b",
    re.IGNORECASE,
)
_CORRECTION = "系统核对：你刚才尚未调用任何工具，请实际调用对应工具完成落盘后再回复；若无法调用则如实说明。"
_UNVERIFIED = "这项操作还没有完成。"
_NO_REPLY = "这轮没有收到有效回复，请再试一次。"


class TurnHandle:
    """One foreground request. Only queue and provider waits can be interrupted."""

    def __init__(self):
        self.route_label = "Jarvis"
        self.mobile = False
        self._lock = Lock()
        self._task = None
        self._phase = "queued"
        self._stopped = False

    @property
    def phase(self):
        with self._lock:
            return self._phase

    @property
    def can_cancel(self):
        return self.phase in ("queued", "waiting")

    @property
    def stopped(self):
        with self._lock:
            return self._stopped

    def cancel(self) -> bool:
        # Lock the boundary against both queue admission and the transition
        # from the HTTP response into a potentially side-effecting tool call.
        with self._lock:
            if self._phase not in ("queued", "waiting"):
                return False
            if self._task is not None:
                try:
                    self._task.get_loop().call_soon_threadsafe(self._interrupt)
                except RuntimeError:
                    return False
            self._stopped = True
            self._phase = "stopping"
            return True

    def _interrupt(self):
        with self._lock:
            if self._task and self._phase == "stopping":
                self._task.cancel()

    @contextmanager
    def cli_wait(self):
        if self._task is not asyncio.current_task():
            yield
            return
        self._enter("waiting")
        try:
            yield
        finally:
            # A provider can finish before the event loop handles cancel().
            # Never let a late answer pass through the tool or history boundary.
            self.admitted()

    def _enter(self, phase):
        with self._lock:
            if self._stopped:
                self._phase = "closing"
                raise asyncio.CancelledError
            self._phase = phase

    def admitted(self):
        self._enter("running")

    async def run(self, turn, on_stopped):
        with self._lock:
            self._task = asyncio.current_task()
            already_stopped = self._stopped
        try:
            if already_stopped:
                turn.close()
            else:
                await turn
        except asyncio.CancelledError:
            if not self.stopped:
                raise
        finally:
            with self._lock:
                self._task = None
                self._phase = "done"
            if self.stopped:
                on_stopped()

    async def wait_for_response(self, send, request):
        # Only the owning coroutine can offer cancellation. Other tasks may
        # inherit its context, but must never make that coroutine interruptible.
        if self._task is not asyncio.current_task():
            return await asyncio.to_thread(send, request)

        def transmit():
            token = _TRANSMITTING.set(self)
            try:
                check_http_stop()
                return send(request)
            finally:
                _TRANSMITTING.reset(token)

        self._enter("waiting")
        try:
            return await asyncio.to_thread(transmit)
        finally:
            # A stop may win before the queued task.cancel reaches the loop.
            # Recheck synchronously before parsing, retrying, or invoking tools.
            self.admitted()


HTTP_STOP: ContextVar[TurnHandle | None] = ContextVar("http_stop", default=None)
_TRANSMITTING: ContextVar[TurnHandle | None] = ContextVar("transmitting", default=None)


def check_http_stop():
    # A blocking read can outlive the UI turn. Do not start another request
    # or read further stream events on behalf of the abandoned turn.
    stop = _TRANSMITTING.get()
    if stop is not None and stop.stopped:
        raise asyncio.CancelledError


def clear_tool_availability_cache() -> None:
    global _cache_generation
    with _cache_lock:
        _cache_generation += 1
        _tools_unavailable_until.clear()


def plain_api_reply(text: str) -> str:
    clean = strip_leaked_tool_markup(text)
    if _COMPLETION_CLAIM.search(clean):
        return _UNVERIFIED
    active = CURRENT.get()
    if not clean and active and active.supervised:
        raise NoAnswer
    return clean or _NO_REPLY


def _tools_rejected(exc: Exception) -> bool:
    message = str(exc)
    status = None
    if isinstance(exc, HTTPError):
        status = exc.code
        try:
            message += " " + exc.read(4096).decode("utf-8", errors="replace")
        except (OSError, AttributeError, ValueError):
            pass
    else:
        match = re.match(r"HTTP\s+(\d{3})\b", message)
        if match:
            status = int(match[1])
    if status in (400, 422, 501) and re.search(
        r"\b(?:tools|tool_choice|functionDeclarations|function_declarations)\b", message, re.IGNORECASE
    ):
        return True
    return False


def _extract_output_text_from_items(items: object) -> str:
    if not isinstance(items, list):
        return ""
    return "".join(
        block["text"]
        for item in items
        if isinstance(item, Mapping) and item.get("type") == "message" and isinstance(item.get("content"), list)
        for block in item["content"]
        if isinstance(block, Mapping) and block.get("type") in {"output_text", "text"}
        and isinstance(block.get("text"), str)
    ).strip()


def _assistant(response: Mapping | str, protocol: str) -> tuple[dict, list[dict], str]:
    if isinstance(response, str):
        return {"role": "assistant", "content": response}, [], response
    error = response.get("error")
    if error:
        raise RuntimeError("推理服务返回错误。")
    if protocol == "anthropic":
        blocks = response.get("content") or []
        calls = [block for block in blocks if block.get("type") == "tool_use"]
        reply = "".join(block.get("text") or "" for block in blocks if block.get("type") == "text")
        return {"role": "assistant", "content": blocks}, calls, reply

    if protocol == "gemini":
        candidates = response.get("candidates") or []
        first = candidates[0] if candidates and isinstance(candidates[0], Mapping) else {}
        content = first.get("content") if isinstance(first.get("content"), Mapping) else {}
        parts = [part for part in (content.get("parts") or []) if isinstance(part, Mapping)]
        calls = []
        for idx, part in enumerate(parts):
            fc = part.get("functionCall")
            if isinstance(fc, Mapping) and fc.get("name"):
                calls.append({"id": str(fc.get("id") or f"gem_call_{idx}"), "name": fc["name"], "args": fc.get("args") or {}})
        reply = "".join(
            str(part.get("text") or "")
            for part in parts
            if not part.get("thought") and isinstance(part.get("text"), str)
        )
        return {"role": "model", "parts": parts or ([{"text": reply}] if reply else [])}, calls, reply

    choices = response.get("choices") or []
    message = ((choices[0].get("message") or {}) if choices else {})
    if protocol == "openai_responses":
        items = [item for item in response.get("output") or [] if isinstance(item, dict)]
        calls = [item for item in items if item.get("type") == "function_call"]
        reply = response.get("output_text") or _extract_output_text_from_items(items) or message.get("content") or ""
        if not items and reply:
            items = [{"role": "assistant", "content": reply}]
        return {"output": items}, calls, str(reply)

    assistant = {
        key: message[key] for key in ("content", "reasoning_content", "tool_calls") if key in message
    }
    assistant["role"] = "assistant"
    reply = message.get("content") or response.get("output_text") or ""
    if isinstance(reply, list):
        reply = "".join(block.get("text") or "" for block in reply if isinstance(block, dict))
    return assistant, message.get("tool_calls") or [], str(reply)


def _call_details(call: dict, protocol: str) -> tuple[str, str, dict | None]:
    ident = str(call.get("id") or "")
    if protocol == "anthropic":
        name, args = call.get("name"), call.get("input")
    elif protocol == "gemini":
        name, args = call.get("name"), call.get("args")
    elif protocol == "openai_responses":
        ident = str(call.get("call_id") or "")
        name, args = call.get("name"), call.get("arguments")
    else:
        fn = call.get("function") or {}
        name, args = fn.get("name"), fn.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = None
    return ident, str(name or ""), args if isinstance(args, dict) else None


def _with_tool_results(
    messages: list[dict], results: list[tuple[str, dict]], protocol: str, *, call_names: Mapping[str, str] | None = None,
) -> None:
    if protocol == "anthropic":
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": ident, "is_error": not result.get("ok"),
             "content": json.dumps(result, ensure_ascii=False)}
            for ident, result in results
        ]})
    elif protocol == "gemini":
        names = call_names or {}
        messages.append({"role": "user", "parts": [
            {"functionResponse": {"name": names.get(ident) or ident, "response": result}}
            for ident, result in results
        ]})
    elif protocol == "openai_responses":
        messages.extend(
            {"type": "function_call_output", "call_id": ident, "output": json.dumps(result, ensure_ascii=False)}
            for ident, result in results
        )
    else:
        messages.extend(
            {"role": "tool", "tool_call_id": ident, "content": json.dumps(result, ensure_ascii=False)}
            for ident, result in results
        )


def _compact_responses_input(items: list[dict]) -> list[dict]:
    names = {item.get("call_id"): item.get("name") for item in items if item.get("type") == "function_call"}
    outputs = [i for i, item in enumerate(items) if item.get("type") == "function_call_output"]
    compacted = list(items)
    for i in outputs[:-3]:
        item = items[i]
        name = names.get(item.get("call_id")) or "工具"
        compacted[i] = {**item, "output": f"[已归档早期工具输出: {name}]"}
    return compacted


def _date_readback(base, days, snapshot, lang, *, interrupted=True):
    """Project an unchanged host result onto the local desktop only. Never display notes."""
    from core.special_dates import manage_special_dates
    from app.tools import _api_tool_names
    from core.redaction import redact_secrets

    try:
        if "special_dates" not in _api_tool_names(base):
            return ""
        data = manage_special_dates("upcoming", data_dir=base, days=days)
        if not data.get("ok") or data != snapshot:
            return ""
        items = data["items"]
        lines = [f"Local calendar · {len(items)} in the next {days} days" if lang == "en" else
                 f"本机日历 · 未来 {days} 天共 {len(items)} 项"]
        for item in items[:3]:
            title = " ".join(redact_secrets(item["title"]).split())[:60]
            lines.append(f"{item['occurrence_date']} · {title}")
        if interrupted:
            lines.append("Model reply interrupted." if lang == "en" else "模型答复中断，以上为本机查询结果。")
        return "\n".join(lines)
    except (AttributeError, KeyError, OSError, TypeError, ValueError, RuntimeError):
        return ""


async def run_api_tool_loop(
    send: Callable[[dict], Mapping | str],
    payload: dict,
    *,
    endpoint: str,
    protocol: str = "openai",
    model: str = "",
    credential_tag: str = "",
    user_text: str = "",
    tainted: bool = False,
    data_dir: Path | None = None,
    on_status: Callable[[str], None] | None = None,
    retry_round: int = 0,
    allow_tools: bool = True,
) -> str:
    """Send one HTTP request at a time, then execute only advertised structured calls."""
    key = (protocol, endpoint.rstrip("/"), (model or "").strip().lower(), credential_tag)
    with _cache_lock:
        gen_at_start = _cache_generation
        expiry = _tools_unavailable_until.get(key, 0)
        tools_available = allow_tools and expiry <= time.monotonic()
        if tools_available:
            _tools_unavailable_until.pop(key, None)
    desktop = CURRENT.get()
    lang = get_lang(data_dir)
    if desktop is not None:
        desktop.api = True
        desktop.lang = lang

    async def infer(request):
        stop = HTTP_STOP.get()
        if (stop is not None and not executed and (stop.mobile or (
                desktop and desktop.supervised and not desktop.rows and not desktop.cli_pending))):
            return await stop.wait_for_response(send, request)
        return await asyncio.to_thread(send, request)

    scope = extract_trusted_header(user_text) if tainted else user_text
    metered = current_budget() is not None
    if metered and allow_tools and not tools_available and get_api_tool_schemas(
        lang, format=protocol, data_dir=data_dir, user_text=scope, retry_round=retry_round, opened=set(), allow_guides=False,
    ):
        # A previous manual API rejection must not downgrade a takeover to plain chat.
        raise FailoverDenied("备用 API 暂不支持本轮所需工具，已暂停接管。")
    schemas = []
    allowed = set()
    opened = set()
    advertised = set()
    refresh_catalog = True
    lookups = 0
    responses = protocol == "openai_responses"
    is_gemini = protocol == "gemini"
    messages_field = "input" if responses else ("contents" if is_gemini else "messages")
    messages = list(payload[messages_field])
    compact = _compact_responses_input if responses else (lambda items: items) if is_gemini else micro_compact_messages
    usage_field = "candidatesTokenCount" if is_gemini else ("output_tokens" if responses or protocol == "anthropic" else "completion_tokens")
    corrected = False
    executed = {}
    confirmed_write = False
    latest_confirmation = ""
    last_status_at = float("-inf")
    limit_field = next(
        (key for key in ("max_completion_tokens", "max_tokens", "max_output_tokens") if key in payload), None,
    )
    remaining = payload.get(limit_field)
    for round_index in range(MAX_ROUNDS):
        if remaining is not None and remaining < 16:
            break
        if tools_available and refresh_catalog:
            schemas = get_api_tool_schemas(
                lang, format=protocol, data_dir=data_dir, user_text=scope, retry_round=retry_round,
                opened=opened, allow_guides=not tainted,
            )
            definitions = {d["name"]: d for d in (schema.get("function", schema) for schema in schemas)}
            allowed = set(definitions)
            manual = definitions.get(LOOKUP, {})
            params = manual.get("parameters") or manual.get("input_schema")
            advertised = set(params["properties"]["ids"]["items"]["enum"]) if params else set()
            refresh_catalog = False
        request = {**payload, messages_field: compact(messages)}
        if remaining is not None:
            if is_gemini and isinstance(request.get("generationConfig"), Mapping):
                request["generationConfig"] = {**request["generationConfig"], "maxOutputTokens": remaining}
            elif limit_field:
                request[limit_field] = remaining
        if schemas:
            request["tools"] = [{"functionDeclarations": schemas}] if is_gemini else schemas
        try:
            try:
                task_path.mark("model")
                response = await infer(request)
            except Exception as exc:
                if metered or round_index or not schemas or not _tools_rejected(exc):
                    raise
                task_path.mark("model", outcome="failed", force=True)
                with _cache_lock:
                    if _cache_generation == gen_at_start:
                        _tools_unavailable_until[key] = time.monotonic() + _TOOL_CACHE_TTL
                tools_available = False
                schemas = []
                allowed.clear()
                fallback_request = {key: value for key, value in request.items() if key != "tools"}
                response = await infer(fallback_request)
            assistant, calls, reply = _assistant(response, protocol)
            if remaining is not None and isinstance(response, Mapping):
                usage = response.get("usageMetadata") if is_gemini else response.get("usage")
                if isinstance(usage, Mapping):
                    used = usage.get(usage_field)
                    if type(used) is int and used > 0:
                        remaining -= used
        except Exception:
            if not executed:
                raise
            task_path.fault("unknown")
            break
        assistant_items = assistant.get("output", [assistant]) if responses else [assistant]
        clean = strip_leaked_tool_markup(reply)
        if not calls or not schemas:
            if latest_confirmation:
                return strip_leaked_tool_markup(latest_confirmation) or _UNVERIFIED
            if not confirmed_write and (_COMPLETION_CLAIM.search(clean) or (reply.strip() and not clean)):
                if not tools_available or corrected or round_index:
                    return latest_confirmation or _UNVERIFIED
                messages.extend(assistant_items)
                messages.append({"role": "user", "content": _CORRECTION})
                corrected = True
                continue
            if not clean and desktop and desktop.supervised:
                raise NoAnswer
            return clean or latest_confirmation or _NO_REPLY

        details = [_call_details(call, protocol) for call in calls]
        ids = [ident for ident, _, _ in details]
        if len(ids) > 16 or any(not ident for ident in ids) or len(set(ids)) != len(ids):
            task_path.fault("blocked")
            break
        if any(name == LOOKUP for _, name, _ in details):
            # Discovery and mutation never share a batch. A model cannot use
            # an unopened definition before the host rechecks the current set.
            if len(details) != 1 or LOOKUP not in allowed or lookups >= 2:
                task_path.fault("blocked")
                if desktop is not None:
                    desktop.hold("blocked")
                return latest_confirmation or ("Use one separate manual lookup at a time. This batch was not run."
                                               if lang == "en" else "请单独查阅工作手册。这批操作没有执行。")
            ident, _, args = details[0]
            lookups += 1
            task_path.mark("manual", force=True)
            additions, result = resolve_lookup(args, advertised, data_dir, tainted=tainted)
            task_path.receipt(result)
            opened.update(additions)
            messages.extend(assistant_items)
            _with_tool_results(messages, [(ident, result)], protocol, call_names={ident: LOOKUP})
            refresh_catalog = True
            continue
        if len(details) > 1 and any(name in {"session_ctl", "skill_forge"} for _, name, _ in details):
            task_path.fault("blocked")
            # A selection receipt terminates the turn. Never silently skip a sibling
            # call, or run its side effects before the selection can be checked.
            if desktop is not None:
                desktop.hold("blocked")
            return ("Session settings and method proposals require separate requests. This batch was not run."
                    if lang == "en" else "这批操作没有执行。切换会话和提交工作方法须单独请求。")
        messages.extend(assistant_items)
        results = []
        execute = (partial(desktop.invoke, execute_structured_tool, uuid4().hex)
                   if desktop is not None else execute_structured_tool)
        fresh = False
        for ident, name, args in details:
            fingerprint = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            if fingerprint in executed:
                result = executed[fingerprint]
            else:
                fresh = True
                task_path.tool(name, args.get("action") if isinstance(args, dict) else "")
                if name not in allowed or args is None:
                    if desktop is not None:
                        desktop.hold("blocked")
                    result = {"ok": False, "status": "blocked", "message": "这项操作当前不可用，或缺少有效信息。"}
                else:
                    now = time.monotonic()
                    tracked = TURN_EVENT.get()
                    if tracked:
                        tracked(Phase.TOOL)
                    elif on_status and now - last_status_at >= 1.2:
                        try:
                            on_status(f"正在执行 · {get_tool_display_name(name, lang)}")
                        except Exception:
                            pass
                        last_status_at = now
                    try:
                        result = await asyncio.to_thread(
                            execute, name, args, user_text=user_text,
                            tainted=tainted, data_dir=data_dir,
                        )
                    except (OSError, RuntimeError, ValueError):
                        result = {"ok": False, "message": "这项操作遇到本地执行错误。"}
                    if tracked:
                        failed = result.get("ok") is False and result.get("status") != "confirmation_required"
                        tracked(ToolReturn.FAILED if failed else ToolReturn.RECEIVED)
                    if (name == "notify_wechat" and desktop and desktop.supervised
                            and desktop.host_result is not None and len(details) == 1):
                        task_path.receipt(result)
                        return desktop.host_result
                    if desktop and desktop.supervised:
                        desktop.readback = None
                        if (isinstance(args, dict) and not executed and len(details) == 1
                                and not tainted and not result.get("tainted")
                                and result.get("ok") and name == "special_dates" and args.get("action") == "upcoming"):
                            desktop.readback = partial(_date_readback, desktop.base, args.get("days", 45),
                                                       result.get("data"), lang)
                    output = result.get("output")
                    if (desktop and desktop.supervised and name == "memory_drawer" and result.get("ok")
                            and isinstance(args, dict) and args.get("action") == "record"):
                        from app.ledger_chat import capture_receipt
                        capture_receipt(desktop, output)
                    result = model_receipt(name, args.get("action", ""), result, data_dir)
                    output = result.get("output")
                    if isinstance(output, str):
                        result = {**result, "output": budget_tool_output(name, output, data_dir=data_dir)}
                    if result.get("status") == "confirmation_required":
                        if name in {"peer_send", "session_ctl", "skill_forge"}:
                            task_path.receipt(result)
                            return result["message"]
                        latest_confirmation = str(result.get("message") or result.get("output") or "")
                    elif result.get("ok") and (
                        (name == "todo_manage" and args.get("action") != "list")
                        or (name == "memory_drawer" and args.get("action") == "record")
                        or (name == "timer_remind" and args.get("action") in {"add", "cancel"})
                        or (name == "plan_schedule" and args.get("action") != "list")
                        or (name == "special_dates" and args.get("action") not in {"list", "upcoming"})
                        or (name == "local_workspace" and args.get("action") in {"write", "edit", "export_doc"})
                        or name in {"media_craft", "notify_wechat"}
                        or (name == "persona_customize" and args.get("action") in {"set", "reset"})
                    ):
                        confirmed_write = True
                    if result.get("tainted") or (name == "pc_control" and args.get("action") in {"clipboard-get", "clipboard_get"}):
                        tainted = True
                task_path.receipt(result)
                executed[fingerprint] = result
            results.append((ident, result))
            if len(results) < len(details) and result.get("ok") is not True:
                # A single provider frame does not prove that its operations
                # are independent. Keep any earlier receipt, skip the rest.
                label = get_tool_display_name(name, lang) if name in allowed else ("Operation" if lang == "en" else "操作")
                notice = (f"{label} was not confirmed. Remaining actions were skipped."
                          if lang == "en" else f"{label}未确认完成，后续操作没有执行。")
                receipt = latest_confirmation or (desktop.summary() if desktop is not None else "")
                return (receipt + "\n" + notice).strip()
            if desktop is not None and desktop.uncertain:
                return latest_confirmation or desktop.summary()
        if not fresh:
            break
        _with_tool_results(messages, results, protocol, call_names={ident: name for ident, name, _ in details})

    if latest_confirmation:
        return strip_leaked_tool_markup(latest_confirmation) or _UNVERIFIED
    if desktop and desktop.supervised and executed:
        raise NoAnswer
    if confirmed_write:
        return "已执行相应操作，但这轮未能生成完整回复。"
    return "这项操作未能核实完成。"
