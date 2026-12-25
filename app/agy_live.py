"""Antigravity ACP v1, on the existing bounded warm-session lifecycle."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time

from app import desktop_actions, native_work, turn_feedback
from app.model_sync import _EFFORT_SUFFIX_RE
from app.attachment_prompt import _format_attachment_prompt
from app.subscription_signals import protocol_rejection, reject_before_work
from app.turn_updates import CURRENT, UpdateFailed
from core.paths import require_plain_path

_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


def _content(text, files):
    # Documents stay in the already authorized turn directory. Prefer inline
    # pixels when ACP supports them, otherwise retain the validated file reference.
    blocks = [{"type": "text", "text": text}]
    remaining = 30 * 1024 * 1024
    for p in files:
        mime = _TYPES.get(p.suffix.lower())
        if not mime:
            continue
        info = require_plain_path(p).lstat()
        if info.st_size > min(remaining, 20 * 1024 * 1024):
            continue
        with p.open("rb") as source:
            if info.st_nlink != 1 or not os.path.samestat(info, os.fstat(source.fileno())):
                raise UpdateFailed
            data = source.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise UpdateFailed
        remaining -= len(data)
        blocks.append({"type": "image", "mimeType": mime, "data": base64.b64encode(data).decode("ascii")})
    return blocks


def _select(config, name, target):
    """A display name is valid only when it resolves to exactly one advertised ID."""
    opt = next((c for c in config if c["id"] == name), None)
    if not opt:
        return None
    matches = set()
    for row in opt.get("options", []):
        for entry in row.get("options", [row]):
            if target.casefold() in {str(entry.get(k, "")).casefold() for k in ("name", "value")}:
                matches.add(entry["value"])
    return matches.pop() if len(matches) == 1 else None


async def _permission(params, session):
    """A native one-time challenge belongs to the originating owner turn."""
    if not (session and isinstance(params, dict) and params.get("sessionId") == session):
        return None
    tool = params.get("toolCall")
    options = params.get("options")
    if not isinstance(tool, dict) or not tool.get("toolCallId") or not isinstance(options, list):
        return None
    choices = [o.get("optionId") for o in options if isinstance(o, dict) and o.get("kind") == "allow_once"]
    if len(choices) != 1 or not isinstance(choices[0], str) or not choices[0]:
        return None
    if sum(isinstance(o, dict) and o.get("optionId") == choices[0] for o in options) != 1:
        return None
    raw = tool.get("rawInput")
    if not isinstance(raw, dict) or not raw or tool.get("kind") not in ("execute", "read", "edit", "search"):
        return None
    return choices[0] if await native_work.review(tool["kind"], raw) else None


class Session:
    def __init__(self, proc):
        self.proc = proc
        self.serial = 0
        self.session = ""
        self.images = False
        self.denied = False
        self.routing_only = False
        self.timing = {}
        self.mode = None
        self.modes = set()

    async def write(self, **fields):
        wire = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False) + "\n"
        self.proc.stdin.write(wire.encode("utf-8"))
        await self.proc.stdin.drain()

    async def request(self, method, **params):
        self.serial += 1
        await self.write(id=self.serial, method=method, params=params)
        return self.serial

    async def read(self):
        while line := await self.proc.stdout.readline():
            msg = json.loads(line)
            if not isinstance(msg, dict):
                raise ValueError("invalid ACP message")
            if "method" not in msg or "id" not in msg:
                return msg
            if msg["method"] == "session/request_permission":
                self.routing_only = False
                choice = await _permission(msg.get("params"), self.session)
                if choice:
                    await self.write(id=msg["id"], result={"outcome": {"outcome": "selected", "optionId": choice}})
                    continue
                self.denied = True
                await self.write(id=msg["id"], result={"outcome": {"outcome": "cancelled"}})
                if self.session:
                    raise desktop_actions.PermissionBlocked
            else:
                await self.write(id=msg["id"], error={"code": -32601, "message": "Unsupported request"})
        raise EOFError

    async def setup(self, cwd, model, resume, *, requested_effort=""):
        async def call(method, **params):
            key = await self.request(method, **params)
            while True:
                msg = await self.read()
                if msg.get("id") == key:
                    if "error" in msg:
                        raise ValueError("ACP setup unavailable")
                    return msg["result"]

        hello = await call("initialize", protocolVersion=1, clientCapabilities={})
        info = hello["agentInfo"]
        if (hello["protocolVersion"] != 1 or info["name"] != "Antigravity ACP Server"
                or tuple(map(int, info["version"].split(".")[:3])) < (1, 6, 1)):
            raise ValueError("ACP steering version not verified")
        caps = hello["agentCapabilities"]
        self.images = caps.get("promptCapabilities", {}).get("image") is True
        if resume:
            result = await call("session/resume", sessionId=resume, cwd=cwd, mcpServers=[])
        else:
            result = await call("session/new", cwd=cwd, mcpServers=[])
        self.session = result.get("sessionId", resume)
        if not self.session or (resume and self.session != resume):
            raise ValueError("ACP session mismatch")
        config = result.get("configOptions", [])
        suffix = _EFFORT_SUFFIX_RE.search(model)
        wanted = _select(config, "model", model)
        separate_level = not wanted and suffix is not None
        effort = next(x for x in suffix.groups() if x).lower() if suffix else requested_effort
        if separate_level:
            wanted = _select(config, "model", model[:suffix.start()].strip())

        async def choose(name, value):
            nonlocal config
            if not value:
                raise ValueError("ACP option unavailable")

            def selected():
                return any(row["id"] == name and row.get("currentValue") == value for row in config)
            if not selected():
                response = await call("session/set_config_option", sessionId=self.session, configId=name, value=value)
                config = response["configOptions"]
            if not selected():
                raise ValueError("ACP option not applied")

        await choose("model", wanted)
        if effort and (separate_level or any(c["id"] == "thought_level" for c in config)):
            value = _select(config, "thought_level", effort)
            if not value and effort == "xhigh":
                value = _select(config, "thought_level", "Extra")
            await choose("thought_level", value)
        self._modes(config)
        return self.session

    def _modes(self, config):
        option = next((item for item in config if item.get("id") == "mode"), {})
        self.mode = option.get("currentValue")
        self.modes = {opt.get("value") for opt in option.get("options", [])}

    def _mode_ack(self, update):
        # ACP can deliver the notifications *after* set_config_option returned.
        # They do not consume a tool call. Never infer a grant from an event.
        if not self.mode:
            return False
        if update["sessionUpdate"] == "current_mode_update":
            return (set(update) == {"sessionUpdate", "currentModeId"}
                    and update["currentModeId"] == self.mode)
        options = update.get("configOptions")
        return (set(update) == {"sessionUpdate", "configOptions"}
                and isinstance(options, list) and bool(options)
                and all(isinstance(o, dict) and o.get("id") for o in options)
                and [o.get("currentValue") for o in options if o["id"] == "mode"] == [self.mode])

    async def _work_mode(self):
        # A parked session can next serve a background job or read-only continuation.
        # Select against this request, never against the identity at prewarm time.
        inspecting = getattr(CURRENT.get(), "inspecting", False)
        if not self.modes and not inspecting:
            return
        target = "plan" if inspecting else (
            "auto" if native_work.automatic_turn() and "auto" in self.modes else "default")
        if self.mode == target:
            return
        if target not in self.modes:
            raise UpdateFailed
        key = await self.request("session/set_config_option", sessionId=self.session, configId="mode", value=target)
        while True:
            msg = await self.read()
            if msg.get("id") == key:
                self._modes(msg.get("result", {}).get("configOptions", []))
                if self.mode != target:
                    raise UpdateFailed
                return

    async def prompt(self, payload, idle):
        updates = CURRENT.get()
        if updates and not updates.accepting:
            updates = None
        files = updates.prepared.staged if updates and self.images else ()
        message = await asyncio.to_thread(_content, payload, files) if files else _content(payload, ())
        await asyncio.wait_for(self._work_mode(), min(8, idle))
        started = time.monotonic()
        unanswered = {await self.request("session/prompt", sessionId=self.session, prompt=message)}
        self.routing_only, self.denied = True, False
        output, tools, first = [], set(), None
        notify = turn_feedback.TURN_EVENT.get()

        async def material():
            delta = await updates.take()
            if delta is not None:
                note = await asyncio.to_thread(_format_attachment_prompt, list(delta.files))
                return await asyncio.to_thread(_content, delta.text + note, delta.files if self.images else ())

        read = wake = adding = None
        try:
            while unanswered or adding:
                if read is None:
                    read = asyncio.create_task(self.read())
                if updates and wake is None and adding is None:
                    wake = asyncio.create_task(updates.ready.wait())
                tasks = [t for t in (read, wake, adding) if t]
                done, _ = await asyncio.wait(tasks, timeout=idle,
                                             return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    raise TimeoutError
                if read in done:
                    frame, read = read.result(), None
                    key = frame.get("id")
                    if key in unanswered:
                        if "error" in frame and self.routing_only and first is None and not self.denied:
                            if signal := protocol_rejection("agy", frame):
                                await reject_before_work(signal)
                        if frame.get("result", {}).get("stopReason") != "end_turn":
                            raise desktop_actions.NoAnswer
                        unanswered.remove(key)
                        if not unanswered and adding is None:
                            break
                    elif frame.get("method") == "session/update":
                        p = frame["params"]
                        if p.get("sessionId") != self.session:
                            raise UpdateFailed
                        u = p["update"]
                        kind = u["sessionUpdate"]
                        if kind == "agent_message_chunk" and u["content"].get("type") == "text":
                            output.append(u["content"]["text"])
                            if first is None:
                                first = time.monotonic()
                                if notify:
                                    notify(turn_feedback.Phase.COMPOSE)
                        elif kind in ("config_option_update", "current_mode_update"):
                            if not self._mode_ack(u):
                                raise UpdateFailed
                        elif kind in ("tool_call", "tool_call_update"):
                            output.clear()
                            self.routing_only = False
                            tools.add(u["toolCallId"])
                            if notify:
                                status = u.get("status")
                                notify(turn_feedback.ToolReturn.RECEIVED if status == "completed" else
                                       turn_feedback.ToolReturn.FAILED if status == "failed" else turn_feedback.Phase.TOOL)
                        elif kind not in ("agent_thought_chunk", "user_message_chunk", "usage_update",
                                          "session_info_update", "available_commands_update"):
                            self.routing_only = False
                    # Drain frames already in the pipe before cutting off the old draft.
                    # In particular, keep reading while a voice file is transcribed.
                    continue
                if wake in done:
                    wake = None
                    adding = asyncio.create_task(material())
                elif adding in done:
                    blocks, adding = adding.result(), None
                    if blocks:
                        unanswered.add(await self.request("session/prompt", sessionId=self.session, prompt=blocks))
                        output.clear()
                        self.routing_only = False
            answer = "".join(output).strip()
            if not answer:
                raise desktop_actions.NoAnswer
            self.routing_only &= not self.denied
            if updates:
                updates.routing_only = self.routing_only
                if tools and not self.denied:
                    updates.native_activity = True
            self.timing = {"calls": len(tools), "llm_s": time.monotonic() - started,
                           "ttft_s": first - started if first else None}
            if notify:
                notify(turn_feedback.FINAL_FRAME)
            return answer
        except asyncio.CancelledError:
            from app.turn_control import interrupt

            def confirmed(frame):
                if ("method" in frame or "error" in frame or frame.get("id") not in unanswered
                        or frame.get("result", {}).get("stopReason") != "cancelled"):
                    return False
                unanswered.remove(frame["id"])
                return not unanswered

            async def read_result():
                return json.loads(await self.proc.stdout.readline())

            await interrupt(CURRENT.get(), read,
                            lambda: self.write(method="session/cancel", params={"sessionId": self.session}),
                            read_result, confirmed)
            raise
        finally:
            tasks = [task for task in (read, wake, adding) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
