"""Drain subprocess pipes while retaining only the CLI's final public answer."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable


class CliResult:
    def __init__(self, provider: str, on_conversation: Callable[[str], None] | None = None) -> None:
        self.provider = provider
        self._on_conversation = on_conversation
        self.answer = ""
        self._agent_response: list[str] = []
        self.conversation_id = ""
        self.failed = False
        self.error = ""
        self._line = bytearray()
        self._plain: list[str] = []
        self._structured = False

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
            if not self._structured:
                self._plain.append(text)
            return
        try:
            event = json.loads(text)
        except ValueError:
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
            return
        if self.provider == "agy":
            kind = event.get("event") or event.get("type")
            data = event.get(kind) if isinstance(kind, str) else None
            frame = data if isinstance(data, dict) else event
            conv = frame.get("conversation_id") or frame.get("session_id")
            if isinstance(conv, str) and conv and conv != self.conversation_id:
                self.conversation_id = conv
                if self._on_conversation:
                    self._on_conversation(conv)
            if kind == "step_update" and frame.get("step_type") == "agent_response":
                delta = frame.get("text_delta")
                if isinstance(delta, str):
                    self._agent_response.append(delta)
            elif kind == "result" or (kind is None and ("response" in event or "status" in event)):
                self.failed |= frame.get("status") == "ERROR" or event.get("is_error") is True
                if self.failed:
                    self.error = str(frame.get("error") or "")
                result = frame.get("response", event.get("result"))
                if isinstance(result, str):
                    self.answer = result
        elif event.get("type") == "item.completed":
            item = event.get("item")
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

    async def write_prompt() -> None:
        try:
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
        await proc.wait()
        raise
