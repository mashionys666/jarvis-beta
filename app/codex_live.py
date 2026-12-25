"""Ephemeral Codex app-server transport for interactive owner requests only."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import hashlib
import time

from app import desktop_actions, native_work
from app.cli_stream import CliResult
from app.config import CLI_IDLE_TIMEOUT_SEC, CLI_WALL_TIMEOUT_SEC
from app.attachment_prompt import IMAGE_EXTS, _format_attachment_prompt
from app.subscription_signals import protocol_rejection, reject_before_work
from app.turn_updates import UpdateFailed
from core.isolation_guard import WinJobProcessGuard
from core.proc import win_subprocess_kwargs


_ITEMS = {
    "agentMessage": "agent_message", "commandExecution": "command_execution",
    "webSearch": "web_search", "mcpToolCall": "mcp_tool_call", "fileChange": "file_change",
}


def _input(text, files):
    return [{"type": "text", "text": text}, *(
        {"type": "localImage", "path": str(p)} for p in files if p.suffix.lower() in IMAGE_EXTS
    )]


class Session:
    """A single owner turn. Native workspace access, no session-wide escalation."""

    def __init__(self, proc, updates):
        self.proc, self.updates = proc, updates
        self.serial = 0
        self.thread = self.turn = ""
        self.active = desktop_actions.CURRENT.get()
        self.result = CliResult("codex")
        self.native_activity = False
        self.policy = "on-request" if native_work.owner_turn() is updates else "never"

    async def write(self, message):
        self.proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def request(self, method, params):
        self.serial += 1
        await self.write({"id": self.serial, "method": method, "params": params})
        return self.serial

    async def read(self):
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                raise EOFError
            frame = json.loads(line)
            if "method" not in frame or "id" not in frame:
                return frame
            if frame["method"] == "item/commandExecution/requestApproval":
                p = frame.get("params", {})
                accepted = False
                if (self.policy == "on-request" and self.turn and self.thread and isinstance(p, dict)
                        and p.get("threadId") == self.thread and p.get("turnId") == self.turn
                        and p.get("itemId") and p.get("kind", "command") == "command"
                        and not p.get("networkApprovalContext") and not p.get("environmentId")
                        and all(isinstance(p.get(k), str) and p[k].strip() for k in ("command", "cwd"))
                        and native_work.owner_turn() is self.updates):
                    self.result.routing_only = False
                    accepted = await native_work.review("execute", {"command": p["command"], "cwd": p["cwd"]})
                await self.write({"id": frame["id"], "result": {"decision": "accept" if accepted else "decline"}})
                continue
            await self.write({"id": frame["id"], "error": {"code": -32601, "message": "Unsupported request"}})

    async def setup(self, cwd, route):
        async def call(method, params):
            key = await self.request(method, params)
            while True:
                msg = await self.read()
                if msg.get("id") == key:
                    if "error" in msg:
                        raise ValueError("app-server setup rejected")
                    return msg["result"]

        await call("initialize", {"clientInfo": {"name": "jarvis", "title": "Jarvis", "version": "1.0.0"}})
        await self.write({"method": "initialized", "params": {}})
        started = await call("thread/start", {"cwd": str(cwd), "ephemeral": True, "model": route.model or None,
                                               "sandbox": "workspace-write", "approvalPolicy": self.policy})
        self.thread = started["thread"]["id"]
        if not self.thread or started.get("approvalPolicy") != self.policy:
            raise ValueError("incompatible CLI")

    def observe(self, method, params):
        if method not in ("item/started", "item/completed"):
            return
        item = params["item"]
        if item["type"] == "userMessage":
            return
        if method == "item/completed" and item["type"] in _ITEMS and item["type"] != "agentMessage":
            self.native_activity = True
        # Reuse the exec protocol's final-answer, progress and side-effect checks.
        public = {k: item[k] for k in ("phase", "text", "status", "tool_calls", "function_call") if k in item}
        public.update(type=_ITEMS.get(item["type"], item["type"]), exit_code=item.get("exitCode"))
        self.result.feed((json.dumps({"type": method.replace("/", "."), "item": public}) + "\n").encode())

    async def drive(self, payload, files, route, writable_dirs):
        # Each inference has its own turn and result. The thread retains native
        # tool evidence for a host read continuation within this owner request.
        self.turn = ""
        self.result = CliResult("codex")
        self.native_activity = False
        if self.active and self.active.supervised:
            await asyncio.to_thread(self.active.arm_cli)
        start = await self.request("turn/start", {
            "threadId": self.thread, "input": _input(payload, files), "effort": route.effort or None,
            "approvalPolicy": "never" if self.updates.inspecting else self.policy,
            "sandboxPolicy": ({"type": "readOnly", "networkAccess": False} if self.updates.inspecting else
                              {"type": "workspaceWrite", "writableRoots": writable_dirs, "networkAccess": False}),
        })
        steer = reader = pending = None
        try:
            while True:
                if reader is None:
                    reader = asyncio.create_task(self.read())
                if self.turn and steer is None and pending is None:
                    pending = asyncio.create_task(self.updates.ready.wait())
                done, _ = await asyncio.wait([reader, pending] if pending else [reader],
                                             timeout=CLI_IDLE_TIMEOUT_SEC, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    raise TimeoutError
                if reader in done:
                    msg, reader = reader.result(), None
                    key = msg.get("id")
                    if key == start:
                        if "error" in msg:
                            if signal := protocol_rejection("codex", msg):
                                await reject_before_work(signal)
                            raise desktop_actions.NoAnswer
                        self.turn = msg["result"]["turn"]["id"]
                        self.result.feed(b'{"type":"turn.started"}\n')
                    elif steer is not None and key == steer:
                        if msg.get("result", {}).get("turnId") != self.turn:
                            raise UpdateFailed
                        steer = None
                        self.result.answer = ""  # Old prose must not satisfy a later update.
                    else:
                        p = msg.get("params", {})
                        if p.get("threadId") != self.thread:
                            continue
                        method = msg.get("method")
                        if method == "turn/completed" and p["turn"]["id"] == self.turn:
                            if steer is not None:
                                raise UpdateFailed
                            if p["turn"]["status"] != "completed":
                                if not self.result.work_seen and (signal := protocol_rejection("codex", p["turn"])):
                                    await reject_before_work(signal)
                                raise desktop_actions.NoAnswer
                            self.result.feed(b'{"type":"turn.completed"}\n')
                            if not self.result.answer.strip():
                                raise desktop_actions.NoAnswer
                            if self.active and self.active.supervised:
                                self.active.cli_routing_only = self.result.routing_only
                            self.updates.routing_only = self.result.routing_only
                            if self.native_activity:
                                self.updates.native_activity = True
                            return self.result.answer.strip()
                        if self.turn and p.get("turnId") == self.turn:
                            self.observe(method, p)
                if pending in done:
                    pending = None
                    delta = await self.updates.take()
                    if delta is not None:
                        note = await asyncio.to_thread(_format_attachment_prompt, list(delta.files))
                        steer = await self.request("turn/steer", {
                            "threadId": self.thread, "expectedTurnId": self.turn,
                            "input": _input(delta.text + note, delta.files),
                        })
        except asyncio.CancelledError:
            if self.turn:
                from app.turn_control import interrupt

                def confirmed(frame):
                    params = frame.get("params", {})
                    turn = params.get("turn", {})
                    return (frame.get("method") == "turn/completed" and params.get("threadId") == self.thread
                            and turn.get("id") == self.turn and turn.get("status") == "interrupted")

                await interrupt(self.updates, reader, lambda: self.request("turn/interrupt", {
                    "threadId": self.thread, "turnId": self.turn,
                }), self.read, confirmed)
            raise
        finally:
            tasks = [task for task in (reader, pending) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def close(updates):
    connection, updates.codex_connection = getattr(updates, "codex_connection", None), None
    if connection is None:
        return
    _, session, guard, runner = connection
    proc = session.proc
    runner._active_proc = None
    try:
        proc.stdin.close()
        drain = asyncio.create_task(proc.communicate())
        try:
            await asyncio.wait_for(asyncio.shield(drain), 0.5)
        except (TimeoutError, OSError):
            guard.terminate_and_close()
            with suppress(ProcessLookupError):
                proc.kill()
            with suppress(TimeoutError, OSError):
                await asyncio.wait_for(drain, 2)
    finally:
        guard.terminate_and_close()


async def ask(runner, updates, base, configs, payload, files, cwd, writable, env, route):
    """Keep one native thread only until the current owner request ends."""
    from app.turn_control import ORIGIN
    started = time.monotonic()
    key = (tuple(base), tuple(configs), str(cwd), tuple(writable), route.model, route.effort,
           getattr(ORIGIN.get(), "key", None), str(updates.data_dir),
           hashlib.sha256(json.dumps(env, sort_keys=True).encode()).digest())
    connection = getattr(updates, "codex_connection", None)
    if connection and (connection[0] != key or connection[3] is not runner):
        await close(updates)
        connection = None
    keep = False
    try:
        if connection is None:
            guard = WinJobProcessGuard()
            try:
                proc = await asyncio.create_subprocess_exec(
                    *base, "app-server", *configs, "-c", 'web_search="live"', cwd=str(cwd), env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    limit=8 * 1024 * 1024, **win_subprocess_kwargs(below_normal=True),
                )
            except OSError:
                guard.terminate_and_close()
                return None
            except BaseException:
                guard.terminate_and_close()
                raise
            session = Session(proc, updates)
            updates.codex_connection = (key, session, guard, runner)
            runner._active_proc = proc
            guard.assign_pid(proc.pid)
            try:
                await asyncio.wait_for(session.setup(cwd, route), 8)
            except (OSError, EOFError, ValueError, KeyError, TypeError, TimeoutError):
                return None
        else:
            session = connection[1]
        try:
            reply = await asyncio.wait_for(session.drive(payload, files, route, writable), CLI_WALL_TIMEOUT_SEC)
        except (OSError, EOFError, ValueError, KeyError, TypeError, TimeoutError, AttributeError) as exc:
            raise desktop_actions.NoAnswer from exc
        if session.active and session.active.supervised:
            session.active.cli_timings.append(
                f"codex native total={time.monotonic()-started:.2f}s commands={session.result.command_count} "
                f"failed={session.result.command_failures}")
        keep = bool(getattr(updates, "keep_native_session", False) and updates.accepting)
        return reply
    finally:
        if not keep:
            await close(updates)
