"""HTTP protocol adapters, provider runners and connectivity checks for Jarvis."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from io import BytesIO
from itertools import chain
from pathlib import Path
from typing import Any, BinaryIO

from core import proc as jarvis_proc
from core.failover_budget import FailoverDenied, current_budget, metered_request
from app.api_tool_loop import _extract_output_text_from_items, plain_api_reply, run_api_tool_loop
from app.turn_control import check_http_stop, instrument_opener, watch_response
from app.config import ENV_FILE
from app.cli_stream import PREVIEW
from app.transcript import ApiConversation


_REASONING_MODEL_PREFIXES = ("o1", "o3", "o4", "gpt-5", "gpt-6")


# Resolve compatibility hooks at call time so patches to app.brain_config
# stay visible and the re-export can load this module without a cycle.
def should_use_proxy(base_url: str, use_proxy: str = "auto") -> bool:
    import app.brain_config as _bc

    mode = (use_proxy or "auto").strip().lower()
    if mode == "direct":
        return False
    if mode == "proxy":
        return True
    try:
        host = (urllib.parse.urlsplit(base_url).hostname or "").strip().lower()
    except Exception:
        host = ""
    if not host:
        return False
    if any(k in host for k in _bc.DOMESTIC_HOST_KEYWORDS):
        return False
    if host.startswith(("10.", "192.168.", "172.")):
        return False
    return True


def build_smart_openers(base_url: str, use_proxy: str = "auto") -> list[urllib.request.OpenerDirector]:
    """根据目标域名与代理模式选择直连或本地代理的 urllib Opener 序列。"""
    import app.brain_config as _bc

    if not _bc.should_use_proxy(base_url, use_proxy):
        return [urllib.request.build_opener(urllib.request.ProxyHandler({}))]

    proxy_env = _bc.resolve_working_proxy_env(os.environ)
    px = _bc.detect_local_proxy_url(proxy_env)
    if px:
        return [
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": px, "https": px})),
            urllib.request.build_opener(urllib.request.ProxyHandler({})),
        ]
    return [urllib.request.build_opener(urllib.request.ProxyHandler({}))]


def _normalize_openai_chat_url(base_url: str) -> str:
    b = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if b.endswith("/chat/completions"):
        return b
    parsed = urllib.parse.urlsplit(b)
    if not parsed.path or parsed.path == "/":
        return f"{b}/v1/chat/completions"
    return f"{b}/chat/completions"


def _normalize_openai_responses_url(base_url: str) -> str:
    b = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if b.endswith("/responses"):
        return b
    if b.endswith("/chat/completions"):
        return b.removesuffix("/chat/completions") + "/responses"
    if not urllib.parse.urlsplit(b).path:
        return f"{b}/v1/responses"
    return f"{b}/responses"


def _normalize_openai_models_url(base_url: str) -> str:
    b = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    b = b.removesuffix("/chat/completions").removesuffix("/responses")
    if b.endswith("/models"):
        return b
    parsed = urllib.parse.urlsplit(b)
    if not parsed.path or parsed.path == "/":
        return f"{b}/v1/models"
    return f"{b}/models"


def _normalize_anthropic_messages_url(base_url: str) -> str:
    b = (base_url or "https://api.anthropic.com").strip().rstrip("/")
    if b.endswith("/v1/messages") or b.endswith("/messages"):
        return b
    if b.endswith("/v1"):
        return f"{b}/messages"
    return f"{b}/v1/messages"


def _normalize_anthropic_models_url(base_url: str) -> str:
    b = (base_url or "https://api.anthropic.com").strip().rstrip("/")
    if b.endswith("/v1/messages"):
        b = b[: -len("/messages")]
    if b.endswith("/models"):
        return b
    if b.endswith("/v1"):
        return f"{b}/models"
    return f"{b}/v1/models"


def _normalize_gemini_generate_url(base_url: str, model: str) -> str:
    b = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    clean_model = (model or "gemini-2.5-flash").strip()
    if clean_model.startswith("models/"):
        clean_model = clean_model[len("models/") :]
    if ":generateContent" in b:
        url = b
    elif re.search(r"/v1(?:beta)?$", b):
        url = f"{b}/models/{clean_model}:generateContent"
    else:
        url = f"{b}/v1beta/models/{clean_model}:generateContent"
    if "key=" in url.lower():
        raise ValueError("Security violation: Gemini API key must NEVER appear in URL")
    return url


def _normalize_gemini_models_url(base_url: str) -> str:
    b = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    if b.endswith("/models"):
        url = b
    elif re.search(r"/v1(?:beta)?$", b):
        url = f"{b}/models"
    else:
        url = f"{b}/v1beta/models"
    if "key=" in url.lower():
        raise ValueError("Security violation: Gemini API key must NEVER appear in URL")
    return url


def build_protocol_request(
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    *,
    system_prompt: str = "",
    history: Sequence[tuple[str, str]] = (),
    user_text: str = "",
    image_parts: Sequence[tuple[str, str]] = (),
    max_tokens: int = 4096,
    temperature: float = 0.3,
    effort: str = "medium",
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """构造指定协议的 `(url, headers, payload)`。"""
    import app.brain_config as _bc

    proto = (protocol or "openai").strip().lower()
    key = (api_key or "").strip()
    eff_model = (model or "").strip()

    if proto == "anthropic":
        url = _bc._normalize_anthropic_messages_url(base_url)
        headers = {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "JarvisCore/1.0",
        }
        messages: list[dict[str, Any]] = []
        for u_txt, a_txt in history:
            if u_txt:
                messages.append({"role": "user", "content": u_txt})
            if a_txt:
                messages.append({"role": "assistant", "content": a_txt})
        if image_parts:
            content_blocks: list[dict[str, Any]] = [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime, "data": b64},
                }
                for mime, b64 in image_parts
            ]
            content_blocks.append({"type": "text", "text": user_text or "请查看附带的图片。"})
            messages.append({"role": "user", "content": content_blocks})
        else:
            messages.append({"role": "user", "content": user_text})

        payload: dict[str, Any] = {
            "model": eff_model or "claude-sonnet-4-20250514",
            "max_tokens": max(16, int(max_tokens)),
            "temperature": float(temperature),
            "messages": messages,
        }
        if system_prompt.strip():
            payload["system"] = system_prompt.strip()
        return url, headers, payload

    if proto == "gemini":
        eff_gem_model = eff_model or "gemini-2.5-flash"
        url = _bc._normalize_gemini_generate_url(base_url, eff_gem_model)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": key,
            "User-Agent": "JarvisCore/1.0",
        }
        contents: list[dict[str, Any]] = []
        for u_txt, a_txt in history:
            if u_txt:
                contents.append({"role": "user", "parts": [{"text": u_txt}]})
            if a_txt:
                contents.append({"role": "model", "parts": [{"text": a_txt}]})
        user_parts: list[dict[str, Any]] = [
            {"inlineData": {"mimeType": mime, "data": b64}}
            for mime, b64 in image_parts
        ]
        user_parts.append({"text": user_text or "请查看附带的图片。"})
        contents.append({"role": "user", "parts": user_parts})

        payload = {
            "contents": contents,
            "generationConfig": {
                "maxOutputTokens": max(16, int(max_tokens)),
                "temperature": float(temperature),
            },
        }
        if system_prompt.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_prompt.strip()}]}
        return url, headers, payload

    if proto == "openai_responses":
        url = _bc._normalize_openai_responses_url(base_url)
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {key}",
            "User-Agent": "codex-cli/0.171.0",
        }
        input_items: list[dict[str, Any]] = []
        for u_txt, a_txt in history:
            if u_txt:
                input_items.append({"role": "user", "content": [{"type": "input_text", "text": u_txt}]})
            if a_txt:
                input_items.append({"role": "assistant", "content": [{"type": "output_text", "text": a_txt}]})
        u_blocks = [{"type": "input_text", "text": user_text or "请查看附带的图片。"}]
        u_blocks.extend(
            {"type": "input_image", "image_url": f"data:{mime};base64,{b64}"} for mime, b64 in image_parts
        )
        input_items.append({"role": "user", "content": u_blocks})
        eff_model = eff_model or "gpt-6.2-sol"
        payload = {
            "model": eff_model,
            "input": input_items,
            "max_output_tokens": max(64, int(max_tokens)),
            "stream": True,
        }
        if system_prompt.strip():
            payload["instructions"] = system_prompt.strip()
        if eff_model.lower().startswith(_REASONING_MODEL_PREFIXES):
            norm_effort = (effort or "").strip().lower()
            if norm_effort == "xhigh":
                norm_effort = "high"
            if norm_effort not in {"low", "medium", "high"}:
                norm_effort = "medium"
            payload["reasoning"] = {"effort": norm_effort}
        return url, headers, payload

    # Default: OpenAI-compatible /chat/completions
    url = _bc._normalize_openai_chat_url(base_url)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
        "User-Agent": "JarvisCore/1.0",
    }
    if "openrouter.ai" in (base_url or "").lower():
        headers["HTTP-Referer"] = "https://jarvis-os.local"
        headers["X-Title"] = "JarvisOS"

    oai_messages: list[dict[str, Any]] = []
    if system_prompt.strip():
        oai_messages.append({"role": "system", "content": system_prompt.strip()})
    for u_txt, a_txt in history:
        if u_txt:
            oai_messages.append({"role": "user", "content": u_txt})
        if a_txt:
            oai_messages.append({"role": "assistant", "content": a_txt})

    if image_parts:
        u_content: Any = [
            {"type": "text", "text": user_text or "请查看附带的图片。"},
            *[
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
                for mime, b64 in image_parts
            ],
        ]
    else:
        u_content = user_text
    oai_messages.append({"role": "user", "content": u_content})

    from core.api_catalog import chat_options, resolve_model
    original = eff_model
    eff_model = resolve_model(base_url, original, policy="legacy") if original.startswith("deepseek-") else original
    low_m = eff_model.lower()
    is_reasoning_model = low_m.startswith(_REASONING_MODEL_PREFIXES)
    payload = {
        "model": eff_model or "gpt-4.1-mini",
        "messages": oai_messages,
        **chat_options(base_url, eff_model, reasoning=original == "deepseek-reasoner"),
    }
    if is_reasoning_model:
        payload["max_completion_tokens"] = max(16, int(max_tokens))
    else:
        payload["max_tokens"] = max(16, int(max_tokens))
        payload["temperature"] = float(temperature)
    return url, headers, payload


def _chat_stream(open_request, request, timeout, on_delta):
    """Enable Chat SSE for a preview-eligible turn, preserving JSON fallback."""
    payload = json.loads(request.data)
    if current_budget():
        payload["stream_options"] = {"include_usage": True}
    streamed = urllib.request.Request(
        request.full_url, data=json.dumps({**payload, "stream": True}, ensure_ascii=False).encode("utf-8"),
        headers={**request.headers, "Accept": "text/event-stream"}, method="POST",
    )
    try:
        check_http_stop()
        response = open_request(streamed, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # Only an explicit, pre-inference rejection of the stream option may be
        # retried as JSON. Never replay after a 401, rate limit, or broken pipe.
        if current_budget() or exc.code not in {400, 422, 501}:
            raise
        body = exc.read(4096)
        exc.close()
        if not (re.search(rb"\bstream(?:ing)?\b", body, re.I)
                and re.search(rb"unsupported|not supported|unknown|invalid|not allowed|unrecognized", body, re.I)):
            raise urllib.error.HTTPError(exc.url, exc.code, exc.msg, exc.headers, BytesIO(body)) from exc
        check_http_stop()
        with open_request(request, timeout=timeout) as plain, watch_response(plain):
            return json.loads(plain.read().decode("utf-8", errors="replace"))
    with response, watch_response(response):
        try:
            return _parse_chat_stream(response, on_delta)
        except (OSError, ValueError) as exc:
            # A truncated generation is not a successful message or a proxy miss.
            raise RuntimeError("Chat stream interrupted") from exc


def _parse_chat_stream(response, on_delta):
    stream = response if callable(getattr(response, "readline", None)) else BytesIO(response.read())
    parts = []
    calls = {}
    finish_reason = None
    usage = None
    incomplete = False
    for raw in iter(stream.readline, b""):
        check_http_stop()
        line = raw.decode("utf-8-sig").strip()
        if not line or line.startswith((":", "event:", "id:", "retry:")):
            continue
        if not line.startswith("data:"):
            if not parts and line.startswith("{"):
                return json.loads(raw + stream.read())
            raise RuntimeError("Invalid Chat stream")
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        event = json.loads(payload)
        if event.get("error"):
            raise RuntimeError("Chat stream error")
        if event.get("usage"):
            usage = event["usage"]
        choices = event.get("choices") or []
        if not choices or incomplete:
            continue
        choice = choices[0]
        if current_budget() and choice.get("finish_reason") in ("length", "content_filter"):
            # The usage-only event follows the last choice. Drain it, but never
            # deliver a truncated answer or execute a partial tool call.
            incomplete = True
            continue
        if choice.get("finish_reason") == "length":
            raise RuntimeError("Incomplete Chat stream")
        delta = choice.get("delta") or {}
        if (choice.get("index", 0) != 0 or delta.get("role", "assistant") != "assistant"
                or delta.get("function_call")
                or choice.get("finish_reason") not in (None, "stop", "tool_calls")):
            raise RuntimeError("Unexpected non-text Chat stream")
        if "tool_calls" in delta and delta["tool_calls"] is not None:
            on_delta(None)
            fragments = delta["tool_calls"]
            if not isinstance(fragments, list) or not fragments:
                raise RuntimeError("Invalid Chat tool stream")
            for fragment in fragments:
                if not isinstance(fragment, dict):
                    raise RuntimeError("Invalid Chat tool stream")
                index = fragment.get("index")
                if type(index) is not int or not 0 <= index < 32:
                    raise RuntimeError("Invalid Chat tool stream")
                call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if fragment.get("type") not in (None, "function"):
                    raise RuntimeError("Invalid Chat tool stream")
                ident = fragment.get("id")
                if ident is not None:
                    if not isinstance(ident, str) or (call["id"] and call["id"] != ident):
                        raise RuntimeError("Invalid Chat tool stream")
                    call["id"] = ident
                function = fragment.get("function") or {}
                if not isinstance(function, dict):
                    raise RuntimeError("Invalid Chat tool stream")
                for key in ("name", "arguments"):
                    value = function.get(key)
                    if value is not None:
                        if not isinstance(value, str) or len(call["function"][key]) + len(value) > 65536:
                            raise RuntimeError("Invalid Chat tool stream")
                        call["function"][key] += value
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]
        part = delta.get("content")
        if isinstance(part, str) and part:
            parts.append(part)
            on_delta(part)
    else:
        if not current_budget() or not usage:
            raise RuntimeError("Incomplete Chat stream")
        incomplete = True
    reply = {"choices": [{"message": {"role": "assistant", "content": "".join(parts)}}]}
    if calls and not incomplete:
        if (finish_reason != "tool_calls" or sorted(calls) != list(range(len(calls)))
                or any(not c["id"] or not c["function"]["name"] or not c["function"]["arguments"] for c in calls.values())):
            raise RuntimeError("Incomplete Chat tool stream")
        reply["choices"][0]["message"]["tool_calls"] = [calls[i] for i in sorted(calls)]
        reply["choices"][0]["finish_reason"] = "tool_calls"
    elif finish_reason == "tool_calls" and not incomplete:
        raise RuntimeError("Incomplete Chat tool stream")
    if incomplete:
        reply["choices"][0]["finish_reason"] = "incomplete"
    if usage:
        reply["usage"] = usage
    return reply


def _parse_responses_sse_or_json(
    raw: bytes | BinaryIO, *, content_type: str = "", on_delta=None,
) -> dict[str, Any]:
    """Read Responses events a line at a time and retain native output items for tool calls."""
    stream = BytesIO(raw) if isinstance(raw, bytes) else raw
    readline = getattr(stream, "readline", None)
    first = readline() if readline else None
    if not isinstance(first, bytes):
        stream = BytesIO(stream.read())
        first = stream.readline()
    lines = (
        line.decode("utf-8-sig", errors="replace")
        for line in chain((first,), iter(stream.readline, b""))
    )
    first_line = next((line for line in lines if line.strip()), "")
    lines = chain((first_line,), lines)
    if "text/event-stream" not in content_type.lower() and not first_line.startswith(("event:", "data:", ":")):
        data = json.loads("".join(lines))
        if not isinstance(data, dict):
            raise RuntimeError("响应 JSON 非对象格式")
        if not data.get("output_text"):
            data["output_text"] = _extract_output_text_from_items(data.get("output"))
        return data

    deltas: list[str] = []
    output_items: list[dict] = []
    data = {}
    event_type = ""
    complete = False
    for line in lines:
        check_http_stop()
        if line.startswith("event:"):
            event_type = line[6:].strip()
        elif not line.strip():
            event_type = ""
        elif line.startswith("data:"):
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            if not payload:
                continue
            event = json.loads(payload)
            if not isinstance(event, Mapping):
                continue
            kind = event.get("type") or event_type
            if kind == "response.output_text.delta" and isinstance(event.get("delta"), str):
                deltas.append(event["delta"])
                if on_delta:
                    on_delta(event["delta"])
            elif kind == "response.output_item.done" and isinstance(event.get("item"), dict):
                output_items.append(event["item"])
                if on_delta and event["item"].get("type") not in ("message", "reasoning"):
                    on_delta(None)
            elif kind == "response.output_item.added" and on_delta:
                item = event.get("item") or {}
                if (item.get("type") not in ("message", "reasoning")
                        or item.get("role", "assistant") != "assistant"
                        or item.get("phase") == "commentary"):
                    on_delta(None)
            elif kind.startswith("response.function_call") and on_delta:
                on_delta(None)
            elif kind in {"response.failed", "error"}:
                response = event.get("response")
                error = response.get("error") if isinstance(response, Mapping) else event.get("error")
                message = error.get("message") if isinstance(error, Mapping) else error
                raise RuntimeError(message or event.get("message") or "Responses API request failed")
            elif kind == "response.completed":
                complete = True
                response = event.get("response")
                if isinstance(response, Mapping):
                    data = dict(response)
                    if on_delta and any(isinstance(item, Mapping) and item.get("type") not in ("message", "reasoning")
                                        for item in (data.get("output") or [])):
                        on_delta(None)
                break
    if on_delta and not complete:
        raise RuntimeError("Incomplete Responses stream")
    if data.get("output"):
        output_items = data["output"]
    elif output_items:
        data["output"] = output_items
    terminal_text = _extract_output_text_from_items(output_items) or data.get("output_text") or ""
    # The upstream service can revise or withhold text at completion.
    data["output_text"] = terminal_text if on_delta and terminal_text else (
        "".join(deltas).strip() if deltas else terminal_text
    )
    return data


def parse_protocol_response(protocol: str, resp_data: Mapping[str, Any]) -> str:
    """从指定协议的响应中提取纯净文本回复。"""
    proto = (protocol or "openai").strip().lower()
    if proto == "openai_responses":
        error = resp_data.get("error")
        if error:
            message = error.get("message") if isinstance(error, Mapping) else error
            raise RuntimeError(message or "Responses API request failed")
        output_text = resp_data.get("output_text")
        if isinstance(output_text, str) and output_text.strip():
            return output_text.strip()
        item_text = _extract_output_text_from_items(resp_data.get("output"))
        if item_text:
            return item_text

    if proto == "anthropic":
        blocks = resp_data.get("content")
        if isinstance(blocks, list):
            texts = [
                str(b.get("text") or "")
                for b in blocks
                if isinstance(b, Mapping) and b.get("type") == "text"
            ]
            joined = "".join(texts).strip()
            if joined:
                return joined
        err = resp_data.get("error")
        if isinstance(err, Mapping) and err.get("message"):
            raise RuntimeError(str(err["message"]))
        return ""

    if proto == "gemini":
        candidates = resp_data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            fb = resp_data.get("promptFeedback")
            reason = fb.get("blockReason") if isinstance(fb, Mapping) else "empty_candidates"
            raise RuntimeError(f"Gemini 无候选输出 ({reason})")
        first = candidates[0] if isinstance(candidates[0], Mapping) else {}
        content = first.get("content") if isinstance(first.get("content"), Mapping) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        chunks = [
            str(p.get("text") or "")
            for p in parts
            if isinstance(p, Mapping) and not p.get("thought") and isinstance(p.get("text"), str)
        ]
        return "".join(chunks).strip()

    choices = resp_data.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], Mapping) else {}
        msg = first.get("message") if isinstance(first.get("message"), Mapping) else {}
        raw_content = msg.get("content")
        if isinstance(raw_content, str) and raw_content.strip():
            return raw_content.strip()
        if isinstance(raw_content, list):
            parts_txt = [
                str(it.get("text") or "")
                for it in raw_content
                if isinstance(it, Mapping) and isinstance(it.get("text"), str)
            ]
            if "".join(parts_txt).strip():
                return "".join(parts_txt).strip()
        reasoning = msg.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning.strip():
            return reasoning.strip()
    if isinstance(resp_data.get("output_text"), str) and resp_data["output_text"].strip():
        return str(resp_data["output_text"]).strip()
    raise RuntimeError("接口未返回有效 choices 内容")


def execute_protocol_call_sync(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str = "",
    history: Sequence[tuple[str, str]] = (),
    user_text: str = "",
    image_parts: Sequence[tuple[str, str]] = (),
    use_proxy: str = "auto",
    max_tokens: int = 4096,
    temperature: float = 0.3,
    effort: str = "medium",
    timeout_sec: float = 90.0,
    tool_request: tuple[str, dict, dict] | None = None,
    on_delta=None,
) -> tuple[str | Mapping, float]:
    """同步执行通用多协议 HTTP 调用，返回 `(reply_text, latency_ms)`。"""
    import app.brain_config as _bc

    if not api_key or not api_key.strip():
        raise RuntimeError("未配置 API Key。")
    budget = current_budget()
    if budget and (image_parts or tool_request is None):
        raise FailoverDenied("自动接管仅支持已授权的文字对话。")
    protocol = (protocol or "openai").strip().lower()
    use_responses_fallback = (
        protocol == "openai" and tool_request is None
        and (model or "").strip().lower().startswith(("gpt-5", "gpt-6", "codex", "glm-"))
        and "api.openai.com" not in (base_url or "https://api.openai.com").lower()
    )
    protocols = ("openai", "openai_responses") if use_responses_fallback else (protocol,)
    openers = _bc.build_smart_openers(base_url, use_proxy)
    if budget:
        openers = openers[:1]
    t0 = time.perf_counter()
    last_err: Exception | None = None
    for active_protocol in protocols:
        url, headers, payload = tool_request or _bc.build_protocol_request(
            protocol=active_protocol,
            base_url=base_url,
            api_key=api_key,
            model=model,
            system_prompt=system_prompt,
            history=history,
            user_text=user_text,
            image_parts=image_parts,
            max_tokens=max_tokens,
            temperature=temperature,
            effort=effort,
        )
        if budget:
            output_limit = budget.prepare(active_protocol, url, headers, payload, model, api_key)
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        for idx, opener in enumerate(openers):
            check_http_stop()
            instrument_opener(opener)
            req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
            attempt_timeout = min(timeout_sec, 12.0) if (not budget and idx == 0 and len(openers) > 1) else timeout_sec
            if budget:
                # A redirect or a second proxy attempt would escape this authorization.
                opener.add_handler(_NoModelRedirect())
                charge = metered_request(budget, body_bytes, output_limit, check_http_stop)
            else:
                charge = nullcontext()
            try:
                with charge as settle:
                    if on_delta and active_protocol == "openai":
                        data = _chat_stream(opener.open, req, attempt_timeout, on_delta)
                    else:
                        with opener.open(req, timeout=attempt_timeout) as resp, watch_response(resp):
                            if active_protocol == "openai_responses":
                                response_headers = getattr(resp, "headers", None) or {}
                                content_type = str(response_headers.get("Content-Type") or "")
                                data = _parse_responses_sse_or_json(
                                    resp, content_type=content_type, on_delta=on_delta,
                                )
                            else:
                                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if settle:
                        settle(data)
                        if not isinstance(data, Mapping) or data.get("error"):
                            raise FailoverDenied("备用 API 回复异常，请检查连接。")
                        choice = (data.get("choices") or data.get("candidates") or [{}])[0]
                        if (choice.get("finish_reason") not in (None, "stop", "tool_calls")
                                or choice.get("finishReason") not in (None, "STOP")
                                or (data.get("promptFeedback") or {}).get("blockReason")):
                            raise FailoverDenied("备用 API 未能完成本次答复，未重试。")
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if not isinstance(data, Mapping):
                    raise RuntimeError("响应 JSON 非对象格式")
                reply = data if tool_request is not None else _bc.parse_protocol_response(active_protocol, data)
                return reply, elapsed_ms
            except FailoverDenied:
                raise
            except urllib.error.HTTPError as he:
                if use_responses_fallback and active_protocol == "openai" and he.code in {400, 404, 405, 502, 504}:
                    he.close()
                    break
                try:
                    err_body = he.read(4096).decode("utf-8", errors="replace")
                except Exception:
                    err_body = str(he)
                clean_err = _bc.scrub_secret(err_body, api_key)
                raise RuntimeError(f"HTTP {he.code}: {clean_err}") from he
            except (urllib.error.URLError, OSError) as net_exc:
                if on_delta:
                    on_delta(None)
                last_err = net_exc
            except Exception as exc:
                raise RuntimeError(_bc.scrub_secret(str(exc), api_key)) from exc

    raise RuntimeError(_bc.scrub_secret(f"网络不可达 ({last_err})", api_key))


def iter_configured_text_brains(prefer_tier: str = "fast") -> Iterator[dict[str, Any]]:
    from app import brain_config

    config = brain_config.get_brain_config()
    providers = {
        provider["id"]: {
            **provider, "provider_id": f"custom:{provider['id']}",
            "protocol": provider.get("protocol") or "openai", "use_proxy": provider.get("use_proxy") or "auto",
            "model": provider.get("default_model") or next(iter(provider.get("models") or ()), ""),
        }
        for provider in config.get("custom_providers", []) if provider.get("enabled", True)
    }
    for provider_id in ("watergate_gemini", "watergate_openai", "domestic"):
        providers[provider_id] = _resolve_api_credentials_for_spec(provider_id)

    slot = config.get("routing_slots", {}).get(prefer_tier, {})
    choices = {}
    for option in ("primary", "fallback_1", "fallback_2"):
        target = slot.get(option) or {}
        provider_id = target.get("provider_id", "").removeprefix("custom:")
        if provider_id in providers and provider_id not in choices:
            spec = providers[provider_id]
            target = brain_config._effective_api_target(target)
            choices[provider_id] = {**spec, "model": target.get("model") or spec["model"],
                                    "effort": target.get("effort") or "medium"}
    for provider_id in dict.fromkeys((*choices, *providers)):
        spec = choices.get(provider_id, providers[provider_id])
        if all(spec.get(key) for key in ("base_url", "api_key", "model")):
            yield spec


def call_configured_text_brain_sync(
    prompt: str, *, system_prompt: str = "", prefer_tier: str = "fast", timeout_sec: float = 90.0,
) -> str:
    from app import brain_config

    spec = next(iter_configured_text_brains(prefer_tier), None)
    if spec is None:
        return ""
    reply, _ = brain_config.execute_protocol_call_sync(
        **{key: spec[key] for key in ("protocol", "base_url", "api_key", "model", "use_proxy")},
        user_text=prompt, system_prompt=system_prompt, effort=spec.get("effort", "medium"), timeout_sec=timeout_sec,
    )
    if not isinstance(reply, str) or not reply.strip():
        raise RuntimeError("配置的 API 大脑未返回有效文本。")
    return reply.strip()


def _encode_image_attachment(path: Path) -> tuple[str, str] | None:
    import app.brain_config as _bc

    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        if size <= 0 or size > _bc.MAX_VISION_IMAGE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    mime, _ = mimetypes.guess_type(path.name)
    if not mime or not mime.startswith("image/"):
        suf = path.suffix.lower()
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".bmp": "image/bmp",
        }.get(suf, "image/jpeg")
    return mime, base64.b64encode(raw).decode("ascii")


class CustomApiRunner(ApiConversation):
    """支持多协议 HTTP、原图与文档提取的通用 API 运行器。"""

    def __init__(self, provider_id: str, *, config_path: Path | None = None) -> None:
        super().__init__()
        self.provider_id = provider_id
        self._config_path = config_path

    def _resolve_runtime_spec(self, requested_model: str | None) -> dict[str, str]:
        import app.brain_config as _bc

        pid = self.provider_id
        cfg = _bc.get_brain_config(self._config_path)
        env_map = _bc.read_dotenv_map()
        _bc.load_dotenv()

        if pid == "watergate_gemini":
            ov = (cfg.get("builtin_overrides") or {}).get("watergate_gemini") or {}
            base_url = str(ov.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").strip()
            api_key = (env_map.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()
            models = ov.get("models") if isinstance(ov.get("models"), list) else []
            default_m = models[0] if models else "gemini-2.5-flash"
            return {
                "name": "Gemini 官方 API 水闸",
                "protocol": "gemini",
                "base_url": base_url,
                "api_key": api_key,
                "model": (requested_model or default_m).strip(),
                "use_proxy": "proxy",
            }

        if pid in ("watergate_openai", "watergate"):
            ov = (cfg.get("builtin_overrides") or {}).get("watergate_openai") or {}
            base_url = str(
                ov.get("base_url")
                or env_map.get("OPENAI_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or "https://api.openai.com/v1"
            ).strip()
            api_key = (
                env_map.get("OPENAI_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or env_map.get("OPENAI_BOUNTY_API_KEY")
                or os.environ.get("OPENAI_BOUNTY_API_KEY")
                or ""
            ).strip()
            default_m = (
                env_map.get("OPENAI_API_GO_MODEL")
                or os.environ.get("OPENAI_API_GO_MODEL")
                or "gpt-4.1-mini"
            ).strip()
            return {
                "name": "OpenAI 官方 API 水闸",
                "protocol": "openai",
                "base_url": base_url,
                "api_key": api_key,
                "model": (requested_model or default_m).strip(),
                "use_proxy": "auto",
            }

        cprov = _bc.find_custom_provider(pid, config_path=self._config_path, only_enabled=True)
        if cprov is None:
            raise RuntimeError(f"自定义 API 渠道 `{pid}` 未找到或已被停用。")
        eff_model = (
            (requested_model or "").strip()
            or str(cprov.get("default_model") or "").strip()
            or (cprov["models"][0] if cprov.get("models") else "")
        )
        if not eff_model:
            raise RuntimeError(f"自定义渠道「{cprov['name']}」尚未配置模型名称。")
        return {
            "name": str(cprov["name"]),
            "protocol": str(cprov["protocol"]),
            "base_url": str(cprov["base_url"]),
            "api_key": str(cprov["api_key"]),
            "model": eff_model,
            "use_proxy": str(cprov.get("use_proxy") or "auto"),
        }

    async def ask(
        self,
        prompt: str,
        route: Any,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
        *,
        on_progress: Callable[[str], None] | None = None,
        user_text: str | None = None,
        tainted: bool = False,
        max_output_tokens: int | None = None,
        retry_round: int = 0,
        allow_tools: bool = True,
        project_mode: bool = False,
        manual_policy=None,
    ) -> str:
        import app.brain_config as _bc

        budget = current_budget()
        if budget and (attachments or self.provider_id != f"watergate_{budget.provider}"):
            raise FailoverDenied("自动接管仅支持已授权的官方文字通道，不会忽略附件。")
        spec = self._resolve_runtime_spec(getattr(route, "model", None))
        if getattr(route, "access_binding", ""):
            from app.brain_access import check_api
            check_api(route, spec)
        image_parts: list[tuple[str, str]] = []
        att_notes: list[str] = []

        for p in attachments or []:
            suf = p.suffix.lower()
            if suf in _bc.IMAGE_EXTS:
                encoded = _bc._encode_image_attachment(p)
                if encoded is not None:
                    image_parts.append(encoded)
                    att_notes.append(f"\n[已附带多模态原图：{p.name}]")
                else:
                    att_notes.append(f"\n[图片附件 {p.name} 无法读取或超出 12MB 限制]")
            else:
                snippet, status = _bc.extract_attachment_file(p, max_chars=6000)
                if status == "ok" and snippet is not None:
                    att_notes.append(f"\n--- 附件 {p.name} ---\n{snippet}")
                else:
                    att_notes.append(f"\n[附件：{p.name}（格式 {suf or 'unknown'}）]")

        identity_note = (
            f"\n[本轮真实执行引擎（代码注入，严禁虚报其他模型）："
            f"model={spec['model']} | tag={getattr(route, 'tag', spec['name'])} | 通道={spec['name']}]"
        )
        sys_prompt, user_turn_msg = _bc.build_cold_start_prompt(
            prompt + "".join(att_notes) + identity_note,
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
            recent_handoff=recent_handoff,
            split_layout=True,
            api_mode=True, project_mode=project_mode,
        )
        credential_tag = hashlib.sha256(spec["api_key"].encode("utf-8")).hexdigest()[:12]
        target = (spec["protocol"], spec["base_url"], spec["model"], credential_tag)
        history = [] if budget else self._history(recent_handoff, project_mode, target)
        inference = dict(
            protocol=spec["protocol"],
            base_url=spec["base_url"],
            api_key=spec["api_key"],
            model=spec["model"],
            system_prompt=sys_prompt,
            history=tuple(history),
            user_text=user_turn_msg,
            image_parts=image_parts,
            use_proxy=spec["use_proxy"],
            max_tokens=max_output_tokens or 4096,
            temperature=0.3,
            effort=budget.effort if budget else str(getattr(route, "effort", "medium") or "medium"),
            timeout_sec=110.0,
        )
        if spec["protocol"] in {"openai", "openai_responses", "anthropic", "gemini"}:
            async def _run_loop_for_proto(active_proto: str) -> str:
                proto_inf = {**inference, "protocol": active_proto}
                request_fields = {key: value for key, value in proto_inf.items()
                                  if key not in {"use_proxy", "timeout_sec"}}
                url, headers, payload = _bc.build_protocol_request(**request_fields)

                preview = PREVIEW.get() if active_proto in ("openai", "openai_responses") else None

                def send(request: dict) -> str | Mapping:
                    if budget is not current_budget():
                        raise FailoverDenied("自动接管授权已失效。")
                    kwargs = preview.http_options(request, spec["api_key"]) if preview else {}
                    def dispatch():
                        return _bc.execute_protocol_call_sync(**proto_inf, tool_request=(url, headers, request), **kwargs)[0]
                    if getattr(route, "access_binding", ""):
                        from app.brain_access import manual_send
                        return manual_send(route, spec, manual_policy, request, inference["max_tokens"], dispatch)
                    return dispatch()

                return await run_api_tool_loop(
                    send, payload, endpoint=url, protocol=active_proto, model=spec["model"],
                    credential_tag=credential_tag,
                    user_text=prompt if user_text is None else user_text,
                    tainted=tainted or bool(attachments), on_status=on_progress,
                    retry_round=retry_round, allow_tools=allow_tools,
                )

            try:
                clean_reply = await _run_loop_for_proto(spec["protocol"])
            except Exception as exc:
                if budget:
                    raise
                low_model = (spec["model"] or "").strip().lower()
                can_upgrade_responses = (
                    spec["protocol"] == "openai"
                    and low_model.startswith(("gpt-5", "gpt-6", "codex", "glm-"))
                    and "api.openai.com" not in (spec["base_url"] or "https://api.openai.com").lower()
                    and bool(re.search(r"\bHTTP\s+(?:400|404|405|502|504)\b", str(exc)))
                )
                if not can_upgrade_responses:
                    raise
                clean_reply = await _run_loop_for_proto("openai_responses")
        else:
            reply, _ms = await asyncio.to_thread(_bc.execute_protocol_call_sync, **inference)
            clean_reply = plain_api_reply(str(reply))
        if budget:
            return clean_reply
        self._remember(history, prompt, clean_reply)
        return clean_reply


def _resolve_api_credentials_for_spec(
    provider_spec: str | Mapping[str, Any],
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """统一解析已保存渠道 ID 或前端弹窗草稿（未填新 Key 时自动回退读取已保存 Key，实现『免重输直接测通』）。"""
    import app.brain_config as _bc

    cfg = _bc.get_brain_config(config_path)
    env_map = _bc.read_dotenv_map(env_path)
    if isinstance(provider_spec, str):
        raw: dict[str, Any] = {"provider_id": provider_spec}
    else:
        raw = dict(provider_spec)

    pid = str(raw.get("provider_id") or raw.get("id") or "").strip()
    if pid in ("agy", "codex"):
        return {"provider_id": pid}

    if pid == "domestic":
        ov = (cfg.get("builtin_overrides") or {}).get("domestic") or {}
        models = ov.get("models") if isinstance(ov.get("models"), list) else []
        raw_key = raw.get("api_key")
        key = (
            (env_map.get("DOMESTIC_API_KEY") or os.environ.get("DOMESTIC_API_KEY")
             or env_map.get("DEEPSEEK_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or "")
            if _bc.is_masked_or_keep(str(raw_key) if raw_key is not None else None)
            else str(raw_key or "").strip()
        )
        base_url = str(
            raw.get("base_url")
            or ov.get("base_url")
            or env_map.get("DOMESTIC_BASE_URL")
            or env_map.get("DOMESTIC_API_BASE")
            or os.environ.get("DOMESTIC_BASE_URL")
            or os.environ.get("DOMESTIC_API_BASE")
            or "https://api.deepseek.com/v1"
        ).strip()
        model = str(
            raw.get("model")
            or raw.get("default_model")
            or ov.get("default_model")
            or (models[0] if models else None)
            or env_map.get("DOMESTIC_MODEL")
            or os.environ.get("DOMESTIC_MODEL")
            or "deepseek-chat"
        ).strip()
        return {
            "provider_id": "domestic",
            "protocol": "openai",
            "base_url": base_url,
            "api_key": key,
            "model": model,
            "use_proxy": "direct",
        }

    if pid in ("watergate_openai", "watergate"):
        ov = (cfg.get("builtin_overrides") or {}).get("watergate_openai") or {}
        models = ov.get("models") if isinstance(ov.get("models"), list) else []
        raw_key = raw.get("api_key")
        key = (
            (
                env_map.get("OPENAI_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or env_map.get("OPENAI_BOUNTY_API_KEY")
                or os.environ.get("OPENAI_BOUNTY_API_KEY")
                or ""
            )
            if _bc.is_masked_or_keep(str(raw_key) if raw_key is not None else None)
            else str(raw_key or "").strip()
        )
        base_url = str(
            raw.get("base_url")
            or ov.get("base_url")
            or env_map.get("OPENAI_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.openai.com/v1"
        ).strip()
        model = str(
            raw.get("model")
            or ov.get("default_model")
            or (models[0] if models else None)
            or env_map.get("OPENAI_API_GO_MODEL")
            or os.environ.get("OPENAI_API_GO_MODEL")
            or "gpt-4.1-mini"
        ).strip()
        return {
            "provider_id": "watergate_openai",
            "protocol": "openai",
            "base_url": base_url,
            "api_key": key,
            "model": model,
            "use_proxy": "auto",
        }

    if pid == "watergate_gemini":
        ov = (cfg.get("builtin_overrides") or {}).get("watergate_gemini") or {}
        raw_key = raw.get("api_key")
        key = (
            (env_map.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "")
            if _bc.is_masked_or_keep(str(raw_key) if raw_key is not None else None)
            else str(raw_key or "").strip()
        )
        base_url = str(
            raw.get("base_url")
            or ov.get("base_url")
            or "https://generativelanguage.googleapis.com/v1beta"
        ).strip()
        models = ov.get("models") if isinstance(ov.get("models"), list) else []
        model = str(raw.get("model") or ov.get("default_model") or (models[0] if models else "gemini-2.5-flash")).strip()
        return {
            "provider_id": "watergate_gemini",
            "protocol": "gemini",
            "base_url": base_url,
            "api_key": key,
            "model": model,
            "use_proxy": "proxy",
        }

    # Custom provider (either saved or unsaved draft)
    saved = _bc.find_custom_provider(pid, config_path=config_path, only_enabled=False) if pid else None
    raw_key = raw.get("api_key")
    if _bc.is_masked_or_keep(str(raw_key) if raw_key is not None else None):
        key = str(saved.get("api_key") or "") if saved else ""
    else:
        key = str(raw_key or "").strip()

    protocol = str(raw.get("protocol") or (saved.get("protocol") if saved else "openai")).strip().lower()
    if protocol not in _bc.VALID_PROTOCOLS:
        protocol = "openai"
    base_url = str(raw.get("base_url") or (saved.get("base_url") if saved else "")).strip()
    use_proxy = str(raw.get("use_proxy") or (saved.get("use_proxy") if saved else "auto")).strip().lower()

    raw_models = raw.get("models")
    parsed_models: list[str] = []
    if isinstance(raw_models, str):
        parsed_models = [x.strip() for x in re.split(r"[,，\n;]+", raw_models) if x.strip()]
    elif isinstance(raw_models, Sequence):
        parsed_models = [str(x).strip() for x in raw_models if str(x).strip()]
    elif saved and saved.get("models"):
        parsed_models = list(saved["models"])

    model = (
        str(raw.get("model") or "").strip()
        or str(raw.get("default_model") or "").strip()
        or (parsed_models[0] if parsed_models else "")
        or (str(saved.get("default_model") or "") if saved else "")
    )
    return {
        "provider_id": pid or "draft",
        "protocol": protocol,
        "base_url": base_url,
        "api_key": key,
        "model": model,
        "use_proxy": use_proxy,
    }


def test_provider_connectivity(
    provider_spec: str | Mapping[str, Any],
    model: str | None = None,
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """一键实测任意订阅账号或 API 渠道（含弹窗中尚未保存的草稿凭据）。"""
    import app.brain_config as _bc

    spec = _bc._resolve_api_credentials_for_spec(provider_spec, config_path=config_path, env_path=env_path)
    pid = spec["provider_id"]

    if pid == "agy":
        exe = _bc._find_agy_exe()
        if not exe:
            return {"ok": False, "latency_ms": 0, "model": "agy", "detail": "", "error": "本机未找到 agy.exe"}
        t0 = time.perf_counter()
        try:
            rc, out, err = _bc.run_agy_sync([exe, "models"], timeout=12.0)
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            if rc != 0:
                return {
                    "ok": False,
                    "latency_ms": elapsed_ms,
                    "model": "agy",
                    "detail": "",
                    "error": (err or out or f"exit={rc}")[:200],
                }
            models: list[str] = []
            for ln in out.splitlines():
                s = ln.strip()
                if not s:
                    continue
                parts = s.split("\t")
                models.append(parts[-1].strip() if len(parts) >= 2 else s)
            if not models:
                raise ValueError("未读取到模型目录")
            _bc.clear_agy_auth_breaker()
            return {
                "ok": True,
                "latency_ms": elapsed_ms,
                "model": model or (models[0] if models else "Gemini 4"),
                "reply_preview": f"在线 · 可用模型 {len(models)} 个",
                "detail": f"在线 · 可用模型 {len(models)} 个",
                "sample_models": models[:10],
                "error": "",
            }
        except Exception as exc:
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            return {"ok": False, "latency_ms": elapsed_ms, "model": "agy", "detail": "", "error": str(exc)[:220]}

    if pid == "codex":
        cmd = _bc._find_codex_cmd()
        if not cmd:
            return {"ok": False, "latency_ms": 0, "model": "codex", "detail": "", "error": "本机未安装 codex CLI"}
        t0 = time.perf_counter()
        try:
            child_env = _bc.resolve_working_proxy_env(os.environ)
            proc = jarvis_proc.run(
                [*cmd, "login", "status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8.0,
                env=child_env,
                **_bc.win_subprocess_kwargs(),
            )
            status_txt = ((proc.stdout or "") + " " + (proc.stderr or "")).strip()
            c_info = _bc.inspect_codex_auth_status()
            if proc.returncode != 0 or ("not logged in" in status_txt.lower() and not c_info["logged_in"]):
                elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
                return {
                    "ok": False,
                    "latency_ms": elapsed_ms,
                    "model": "codex",
                    "detail": "",
                    "error": status_txt[:180] or "Codex 尚未登录，请点击「换号/重登」完成授权",
                }
            # 进一步验证代理至 OpenAI 端点网络连通
            px = _bc.detect_local_proxy_url(child_env)
            net_note = "直连/TUN"
            if px:
                ep = urllib.parse.urlsplit(px)
                with socket.create_connection((ep.hostname or "127.0.0.1", ep.port or 7890), timeout=2.5):
                    net_note = f"代理 {ep.hostname}:{ep.port}"
            else:
                with socket.create_connection(("api.openai.com", 443), timeout=2.5):
                    pass
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            models = c_info["models"]
            detail = f"已检查登录状态和网络路径 ({net_note}) · 未请求模型回答"
            return {
                "ok": True,
                "latency_ms": elapsed_ms,
                "model": model or (models[0] if models else "gpt-6.2-sol"),
                "reply_preview": detail,
                "detail": detail,
                "sample_models": models[:10],
                "error": "",
            }
        except Exception as exc:
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            return {
                "ok": False,
                "latency_ms": elapsed_ms,
                "model": "codex",
                "detail": "",
                "error": f"Codex 网络或认证检测异常：{exc}"[:220],
            }

    from app.provider_center import check_draft
    from core.api_catalog import remember_test
    if isinstance(provider_spec, Mapping):
        error = check_draft(provider_spec, spec, config_path, env_path)
        if error:
            return {"ok": False, "latency_ms": 0, "detail": "", "error": error}
    eff_model = (model or spec.get("model") or "").strip()
    api_key = str(spec.get("api_key") or "").strip()
    base_url = str(spec.get("base_url") or "").strip()
    protocol = str(spec.get("protocol") or "openai").strip().lower()
    use_proxy = str(spec.get("use_proxy") or "auto").strip().lower()

    if not api_key:
        return {"ok": False, "latency_ms": 0, "model": eff_model, "reply_preview": "", "detail": "", "error": "未填写 API Key"}
    if not base_url or base_url == "https://":
        return {"ok": False, "latency_ms": 0, "model": eff_model, "reply_preview": "", "detail": "", "error": "未填写接口 Base URL"}
    if not eff_model:
        return {
            "ok": False,
            "latency_ms": 0,
            "model": "",
            "reply_preview": "",
            "detail": "",
            "error": "请先填写或拉取至少一个测试模型名称",
        }

    t0 = time.perf_counter()
    try:
        # OpenAI 官方默认地址的 gpt-6.2-* / responses 专属模型优先兼容 Responses API
        if (
            pid == "watergate_openai"
            and base_url.rstrip("/") in ("https://api.openai.com", "https://api.openai.com/v1")
            and ("6.2" in eff_model.lower() or "5." in eff_model.lower())
        ):
            from core.watergate import OpenAIResponsesTransport

            tr = OpenAIResponsesTransport(proxy_url=_bc.detect_local_proxy_url() or None)
            wg_res = tr.call(
                model=eff_model,
                user_message="Reply with OK only.",
                api_key=api_key,
                prefer_bounty_key=False,
                effort="low",
                max_output_tokens=64,
                timeout_sec=20.0,
            )
            ms = int(round(wg_res.latency_ms))
            prev = _bc.scrub_secret((wg_res.text or "").strip()[:60], api_key)
            if not prev:
                raise ValueError("接口未返回有效文本，请检查模型或额度。")
            remember_test(spec, eff_model, True)
            return {
                "ok": True,
                "latency_ms": ms,
                "model": wg_res.model or eff_model,
                "reply_preview": prev,
                "detail": f"连通正常 ({ms} ms) · 回复: {prev}",
                "error": "",
            }

        reply, elapsed_ms = _bc.execute_protocol_call_sync(
            protocol=protocol,
            base_url=base_url,
            api_key=api_key,
            model=eff_model,
            user_text="Reply with OK only.",
            use_proxy=use_proxy,
            max_tokens=128 if protocol == "openai_responses" or eff_model.lower().startswith(_REASONING_MODEL_PREFIXES) else 16,
            temperature=0.0,
            effort="low",
            timeout_sec=35.0,
        )
        ms = int(round(elapsed_ms))
        prev = _bc.scrub_secret((reply or "").strip()[:60], api_key)
        if not prev:
            raise ValueError("接口未返回有效文本，请检查模型或额度。")
        remember_test(spec, eff_model, True)
        return {
            "ok": True,
            "latency_ms": ms,
            "model": eff_model,
            "reply_preview": prev,
            "detail": f"连通正常 ({ms} ms) · 回复: {prev}",
            "error": "",
        }
    except Exception as exc:
        ms = int(round((time.perf_counter() - t0) * 1000))
        remember_test(spec, eff_model, False)
        clean_err = _bc.scrub_secret(str(exc), api_key)[:240]
        return {
            "ok": False,
            "latency_ms": ms,
            "model": eff_model,
            "reply_preview": "",
            "detail": "",
            "error": clean_err,
        }


def fetch_provider_models(
    provider_spec: str | Mapping[str, Any],
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """请求目录元数据，草稿与已保存渠道分开处理。"""
    from app.provider_center import check_draft, refresh_saved
    if isinstance(provider_spec, Mapping) and provider_spec.get("refresh_saved") is True:
        return refresh_saved(provider_spec, config_path=config_path, env_path=env_path)
    import app.brain_config as _bc

    spec = _bc._resolve_api_credentials_for_spec(provider_spec, config_path=config_path, env_path=env_path)
    pid = spec["provider_id"]
    if pid == "agy":
        st = _bc.inspect_agy_status()
        return {"ok": True, "models": st["models"], "error": ""}
    if pid == "codex":
        st = _bc.inspect_codex_auth_status()
        return {"ok": True, "models": st["models"], "error": ""}

    if isinstance(provider_spec, Mapping):
        error = check_draft(provider_spec, spec, config_path, env_path)
        if error:
            return {"ok": False, "models": [], "error": error}
    return query_model_list(spec)


class _NoModelRedirect(urllib.request.HTTPRedirectHandler):
    handler_order = 100

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Model endpoint redirected", headers, fp)


def query_model_list(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Only list metadata at the credential's configured endpoint."""
    import app.brain_config as _bc
    from core.api_catalog import _safe_ids

    api_key = str(spec.get("api_key") or "").strip()
    base_url = str(spec.get("base_url") or "").strip()
    protocol = str(spec.get("protocol") or "openai").strip().lower()
    use_proxy = str(spec.get("use_proxy") or "auto").strip().lower()
    if not api_key:
        return {"ok": False, "models": [], "error": "请先填写 API Key 再拉取模型列表"}
    try:
        target = urllib.parse.urlsplit(base_url)
        local = target.hostname in ("localhost", "127.0.0.1", "::1")
        if (not target.hostname or target.username is not None or target.query or target.fragment
                or target.scheme != "https" and not (local and target.scheme == "http")):
            raise ValueError()
    except ValueError:
        return {"ok": False, "models": [], "error": "请使用 HTTPS 或本机接口地址"}
    if not base_url or base_url == "https://":
        return {"ok": False, "models": [], "error": "请先填写接口 Base URL"}

    if protocol == "gemini":
        url = _bc._normalize_gemini_models_url(base_url)
        headers = {"x-goog-api-key": api_key, "User-Agent": "JarvisCore/1.0"}
    elif protocol == "anthropic":
        url = _bc._normalize_anthropic_models_url(base_url)
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "JarvisCore/1.0",
        }
    else:
        url = _bc._normalize_openai_models_url(base_url)
        headers = {"Authorization": f"Bearer {api_key}", "User-Agent": "JarvisCore/1.0"}

    openers = _bc.build_smart_openers(base_url, use_proxy)
    last_err: Exception | None = None
    for idx, opener in enumerate(openers):
        if isinstance(opener, urllib.request.OpenerDirector):
            opener.add_handler(_NoModelRedirect())
        req = urllib.request.Request(url, headers=headers, method="GET")
        t_out = 10.0 if (idx == 0 and len(openers) > 1) else 15.0
        try:
            with opener.open(req, timeout=t_out) as resp:
                raw = resp.read(2097153)
                if len(raw) > 2097152:
                    raise ValueError("Model list too large")
                raw_text = raw.decode("utf-8", errors="replace")
            data = json.loads(raw_text)
            models: list[str] = []
            if isinstance(data, Mapping):
                if isinstance(data.get("data"), list):
                    for it in data["data"]:
                        if (isinstance(it, Mapping) and isinstance(it.get("id"), str)
                                and it.get("deprecated") is not True and it.get("status") not in ("retired", "disabled")):
                            models.append(str(it["id"]).strip())
                elif isinstance(data.get("models"), list):
                    for it in data["models"]:
                        if isinstance(it, Mapping):
                            methods = it.get("supportedGenerationMethods")
                            if methods is not None and "generateContent" not in methods:
                                continue
                            mid = str(it.get("name") or it.get("id") or "").strip()
                            if mid.startswith("models/"):
                                mid = mid[len("models/") :]
                            if mid:
                                models.append(mid)
            deduped = _safe_ids(name for name in models if api_key != name and (len(api_key) < 8 or api_key not in name))
            if not deduped:
                return {"ok": False, "status": "empty", "models": [], "error": "接口返回成功但未解析到模型列表，请手动添加模型名"}
            return {"ok": True, "models": deduped, "error": ""}
        except urllib.error.HTTPError as he:
            try:
                body = he.read(4096).decode("utf-8", errors="replace")[:200]
            except Exception:
                body = str(he)
            status = {401: "auth", 403: "forbidden", 404: "unsupported", 405: "unsupported", 429: "limited"}
            return {"ok": False, "models": [], "status": status.get(he.code, "failed"),
                    "error": _bc.scrub_secret(f"HTTP {he.code}: {body}", api_key)}
        except Exception as exc:
            last_err = exc
            continue

    return {"ok": False, "models": [], "status": "network" if isinstance(last_err, OSError) else "failed",
            "error": _bc.scrub_secret(f"拉取失败: {last_err}", api_key)}
