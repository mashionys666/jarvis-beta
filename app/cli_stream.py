"""Drain subprocess pipes while retaining only the CLI's final public answer."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar


def routing_frame(kind, frame):
    """Only known, non-acting agy events can participate in a routing handoff."""
    if not isinstance(frame, dict) or any(frame.get(k) for k in ("tool_calls", "tool_call", "function_call")):
        return False
    if kind == "step_update":
        return frame.get("step_type") in ("user_input", "thinking", "agent_response")
    return kind == "init" or (kind == "result" and frame.get("status") in ("SUCCESS", "OK"))


# A task-local observer spans both the reusable agy pipe and the one-shot CLI.
# It is set only for one runner invocation, never on a shared session or runner.
PREVIEW: ContextVar[ReplyPreview | None] = ContextVar("reply_preview", default=None)
# Emit complete prose clauses only. Avoid showing a prefix of a split control
# frame, credential, command, tool payload, or unverified action receipt.
_BOUNDARY = re.compile(r"[。？！；\n]|[.!?](?=\s)")
_PRIVATE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f\[\]<>＠@{}【】\x60\\]|"
    r"\b(?:python(?:3|\.exe)?|powershell|tool_calls?|function_call|session_ctl|escalate|"
    r"bearer|authorization|password|secret|token|api[_ -]?key|system|assistant|developer|reasoning|"
    r"thinking|done|completed|sent|saved|updated|created|deleted|scheduled|booked|added|cancelled)\b|"
    r"已|成功|完成|设好|办妥|搞定|发出|写入|密码|密钥|令牌|凭据|验证码|手机号|身份证|系统提示|内部指令|思考过程|"
    r"(?<!\w)sk-|[A-Za-z0-9_/-]{32}|(?:\d[ -]?){8}",
    re.IGNORECASE,
)


def preview_allowed(prompt: str) -> bool:
    """Reuse the existing positive classification for tool-free explanations."""
    from core.tool_tree import TOOL_DOMAINS, prune_api_tools_for_turn
    from core.triage_guard import redact_secrets

    return bool(prompt and len(prompt) <= 4096 and not _PRIVATE.search(prompt)
                and "<REDACTED>" not in redact_secrets(prompt)
                and not prune_api_tools_for_turn(prompt, set().union(*TOOL_DOMAINS.values())))


class ReplyPreview:
    """Disposable, display-only projection. Never used to produce the actual answer."""

    def __init__(self, callback: Callable[[str], None]):
        from core.triage_guard import redact_secrets
        from app.api_tool_loop import plain_api_reply

        self._redact = redact_secrets
        self._plain = plain_api_reply
        self._loop = asyncio.get_running_loop()
        self._callback = callback
        self._text = self._visible = ""
        self._last = float("-inf")
        self._pending = None
        self._http_started = False

    def _show(self, text: str):
        if self._callback and text != self._visible:
            self._visible = text
            with suppress(Exception):
                self._callback(text)

    def close(self, final: str = ""):
        # On abort, retry, authoritative text substitution, or a tool event,
        # retract the provisional text. Discard late events from HTTP workers.
        if self._visible and not final.strip().startswith(self._visible):
            self._show("")
        if self._pending:
            self._pending.cancel()
            self._pending = None
        self._callback = None
        self._text = self._visible = ""

    def feed(self, part: str):
        if not self._callback or not part:
            return
        if len(self._text) + len(part) > 8192:
            return self.close()
        boundary = _BOUNDARY.search(self._text[-1:] + part)
        self._text += part
        if _PRIVATE.search(part) or self._text.lstrip().startswith("{"):
            return self.close()
        if self._pending or not boundary:
            return
        delay = self._last + 0.05 - self._loop.time()
        if delay <= 0:
            self._flush()
        else:
            self._pending = self._loop.call_later(delay, self._flush)

    def _flush(self):
        self._pending = None
        end = max(m.end() for m in _BOUNDARY.finditer(self._text))
        candidate = self._text[:end].strip()
        if not candidate:
            return
        try:
            clean = self._redact(candidate)
            if "<REDACTED>" in clean or _PRIVATE.search(clean) or self._plain(candidate) != candidate:
                return self.close()
        except Exception:
            return self.close()
        self._last = self._loop.time()
        self._show(candidate)

    def http_options(self, request: dict, key: str) -> dict:
        # This method runs inside the serial tool loop. Never project a tool
        # request, its results, or the followup round after a correction.
        if self._http_started or request.get("tools"):
            self._http_started = True
            self.http_delta(None)
            return {}
        self._http_started = True
        tail = ""

        def observe(part: str | None):
            nonlocal tail
            # Custom gateways can use arbitrary key formats. Handle an echo
            # split across frames without retaining the key on the observer.
            if part and key:
                joined = tail + part
                if key in joined:
                    return self.http_delta(None)
                tail = joined[-len(key):]
            self.http_delta(part)

        return {"on_delta": observe}

    def http_delta(self, part: str | None):
        # HTTP parsers run inside asyncio.to_thread. Only the owning event loop
        # mutates the preview and calls the same sink used by desktop completion.
        with suppress(RuntimeError):
            if part is None:
                self._loop.call_soon_threadsafe(self.close)
            else:
                self._loop.call_soon_threadsafe(self.feed, part)

    def agy_frame(self, kind, frame, routing_only):
        if not routing_only:
            self.close()
        elif kind == "step_update" and frame.get("step_type") == "agent_response":
            part = frame.get("text_delta")
            if isinstance(part, str):
                self.feed(part)


class CliResult:
    def __init__(self, provider: str, on_conversation: Callable[[str], None] | None = None) -> None:
        self.provider = provider
        self._on_conversation = on_conversation
        self.answer = ""
        self._agent_response: list[str] = []
        self.conversation_id = ""
        self.failed = False
        self.terminal = False
        self.work_seen = False
        self.routing_only = provider in {"agy", "codex"}
        self.error = ""
        self._line = bytearray()
        self._plain: list[str] = []
        self._structured = False
        self.first_frame_at = None
        self.command_count = self.command_failures = 0

    @property
    def has_frames(self) -> bool:
        return self._structured or self._line[:256].lstrip().startswith((b"{", b"[{"))

    def feed(self, chunk: bytes) -> None:
        lines = chunk.split(b"\n")
        self._line.extend(lines[0])
        if len(lines) > 1:
            self._accept(bytes(self._line))
            for line in lines[1:-1]:
                self._accept(line)
            self._line = bytearray(lines[-1])

    def finish(self) -> str:
        if self._line:
            self._accept(bytes(self._line))
            self._line.clear()
        if self._structured:
            return self.answer.strip() or "".join(self._agent_response).strip()
        return "\n".join(self._plain).strip()

    def _accept(self, line: bytes) -> None:
        text = line.decode("utf-8", errors="replace").rstrip("\r")
        if not text.lstrip().startswith(("{", "[")):
            if text.strip():
                self.routing_only = False
            if not self._structured:
                self._plain.append(text)
            return
        try:
            event = json.loads(text)
        except ValueError:
            self.routing_only = False
            # A damaged JSON frame must never become part of the public answer.
            if text.lstrip().startswith(("{", "[{")):
                self._structured = True
                self._plain.clear()
            elif not self._structured:
                self._plain.append(text)
            return
        self._structured = True
        self._plain.clear()
        if not isinstance(event, dict):
            self.routing_only = False
            return
        if self.first_frame_at is None:
            self.first_frame_at = time.monotonic()
        if self.provider == "codex":
            kind = event.get("type")
            item = event.get("item")
            safe = (kind in ("thread.started", "turn.started", "turn.completed") and item is None
                    or kind in ("item.started", "item.completed") and isinstance(item, dict)
                    and item.get("type") in ("reasoning", "agent_message"))
            sources = (event, item) if isinstance(item, dict) else (event,)
            self.routing_only &= bool(safe and not self.terminal and (not self.answer or kind == "turn.completed")
                                      and not any(part.get(k) for part in sources
                                                  for k in ("tool_calls", "tool_call", "function_call")))
        if self.provider == "agy":
            kind = event.get("event") or event.get("type")
            data = event.get(kind) if isinstance(kind, str) else None
            frame = data if isinstance(data, dict) else event
            conv = frame.get("conversation_id") or frame.get("session_id")
            if isinstance(conv, str) and conv and conv != self.conversation_id:
                self.conversation_id = conv
                if self._on_conversation:
                    self._on_conversation(conv)
            self.routing_only &= not self.terminal and routing_frame(kind, frame)
            if kind is not None and (preview := PREVIEW.get()):
                # Nested and top-level fields both participate in the preview gate.
                preview.agy_frame(kind, frame, self.routing_only and routing_frame(kind, {**event, **frame}))
            self.work_seen |= kind == "step_update"
            if kind == "step_update" and frame.get("step_type") == "agent_response":
                delta = frame.get("text_delta")
                if isinstance(delta, str):
                    self._agent_response.append(delta)
            elif kind == "result" or (kind is None and ("response" in event or "status" in event)):
                self.terminal = True
                self.failed |= frame.get("status") not in (None, "OK", "SUCCESS") or event.get("is_error") is True
                if self.failed:
                    self.error = str(frame.get("error") or "")
                result = frame.get("response", event.get("result"))
                if isinstance(result, str):
                    self.answer = result
        elif event.get("type") == "turn.completed":
            self.terminal = True
        elif event.get("type") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "command_execution":
                self.command_count += 1
                self.command_failures += int(item.get("status") == "failed" or item.get("exit_code") not in (0, None))
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                self.answer = item["text"]
        elif event.get("type") in ("turn.failed", "error"):
            self.failed = True


async def drain_cli_process(
    proc: asyncio.subprocess.Process,
    payload: bytes,
    on_stdout: Callable[[bytes], None],
    on_stderr: Callable[[bytes], None],
    *,
    idle: float,
    wall: float,
    terminate: Callable[[], None],
) -> None:
    loop = asyncio.get_running_loop()
    started = last_event = loop.time()

    async def pump(stream: asyncio.StreamReader, consume: Callable[[bytes], None]) -> None:
        nonlocal last_event
        while chunk := await stream.read(65536):
            last_event = loop.time()
            consume(chunk)

    writer_started = False

    async def write_prompt() -> None:
        nonlocal writer_started
        writer_started = True

        try:
            from app.desktop_actions import CURRENT
            turn = CURRENT.get()
            if turn and turn.supervised:
                await asyncio.to_thread(turn.arm_cli)
            proc.stdin.write(payload)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    tasks = [
        asyncio.create_task(write_prompt()),
        asyncio.create_task(pump(proc.stdout, on_stdout)),
        asyncio.create_task(pump(proc.stderr, on_stderr)),
        asyncio.create_task(proc.wait()),
    ]
    pending = set(tasks)
    try:
        while pending:
            now = loop.time()
            remaining = min(started + wall, last_event + idle) - now
            if remaining <= 0:
                raise asyncio.TimeoutError("CLI wall timeout" if now >= started + wall else "CLI idle timeout")
            done, pending = await asyncio.wait(pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
    except BaseException:
        terminate()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A deadline can expire before the writer coroutine has entered its finally block.
        if not writer_started:
            proc.stdin.close()
        await proc.wait()
        raise
