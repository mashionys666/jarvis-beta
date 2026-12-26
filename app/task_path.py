"""Bounded HUD-only timeline. No prompts, arguments, files or response content."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
from contextvars import ContextVar
from itertools import count
from threading import Lock
from time import monotonic_ns, strftime

from core.tool_catalog import CATALOG
from core.turn_feedback import Phase, ToolReturn

CURRENT = ContextVar("task_path", default=None)
MAX_TASKS = 8
MAX_STEPS = 40
_PHASES = frozenset(("queue", "prepare", "route", "context", "model", "manual", "tool",
                     "check", "confirm", "dispatch", "reply", "attachment", "search",
                     "command", "compose", "native", "control", "receipts", "agenda"))
_PROVIDERS = frozenset(("agy", "codex", "orchestra", "api", "local", "gemini_api", "openai_api"))
_OUTCOMES = frozenset(("returned", "failed", "blocked", "pending", "unknown", "cancelled"))
DESKTOP_STATES = ("idle", "queued", "running", "waiting", "stopping")
_CLI = {Phase.ATTACHMENT: "attachment", Phase.TOOL: "native", Phase.COMMAND: "command",
        Phase.SEARCH: "search", Phase.COMPOSE: "compose", Phase.PROCESSING: "model", Phase.WAIT: "model"}


def mark(stage, **kwargs):
    if (turn := CURRENT.get()) is not None:
        turn.mark(stage, **kwargs)


def model(route):
    if CURRENT.get() is None:
        return
    provider = route.provider
    if route.subscription_origin is not None:
        provider = {"watergate_gemini": "gemini_api", "watergate_openai": "openai_api"}.get(provider, "api")
    mark("model", provider=provider if provider in _PROVIDERS else "api")


def tool(name, action):
    if (turn := CURRENT.get()) is not None:
        from app.tools import TOOL_SPECS
        spec = TOOL_SPECS.get(name) if isinstance(name, str) else None
        action = action if isinstance(action, str) and spec and action in spec.actions else ""
        turn.mark("tool", name=name if spec else "", action=action, force=True)


def receipt(result):
    if (turn := CURRENT.get()) is not None:
        status = result.get("status")
        outcome = ("pending" if status == "confirmation_required" else
                   "unknown" if status == "unknown" else "blocked" if status == "blocked" else
                   "returned" if result.get("ok") is True else "failed")
        turn.mark("check", outcome=outcome)


def fault(outcome="failed"):
    mark("check", outcome=outcome)


class TaskPaths:
    """An instance belongs to a single desktop process. Readers never block on I/O."""
    def __init__(self, clock=monotonic_ns, *, enabled=None):
        self.clock = clock
        self.lock = Lock()
        self._ids = count(1)
        self._turns = []
        self.enabled = enabled
        self.boot = secrets.token_hex(8)
        self.revision = 0

    def begin(self, origin):
        with self.lock:
            if self.enabled and not self.enabled():
                if self._turns:
                    self._turns.clear()
                    self.revision += 1
                return None
            if len(self._turns) >= MAX_TASKS:
                victim = next((t for t in self._turns if t.done), self._turns[0])
                self._turns.remove(victim)
            turn = _Turn(self, next(self._ids), origin)
            self._turns.append(turn)
            self.revision += 1
            return turn

    def snapshot(self, since=""):
        with self.lock:
            rev = f"{self.boot}-{self.revision}"
            now = self.clock()
            if since == rev:
                active = [[t.serial, t._ms(now)] for t in self._turns if not t.done]
                return {"rev": rev, "elapsed": active} if active else {"rev": rev, "unchanged": True}
            return {"boot": self.boot, "rev": rev, "turns": [turn.snapshot(now) for turn in reversed(self._turns)]}

    def clear(self):
        with self.lock:
            self._turns.clear()
            self.revision += 1


def instance_key(data_dir):
    return hashlib.sha256(os.fsencode(os.path.normcase(data_dir.resolve()))).hexdigest()


def valid_snapshot(data, since):
    """Only accept the closed, content-free wire format, even from a stale HUD."""
    def number(value):
        return type(value) is int and 0 <= value < 2**53

    if not isinstance(data, dict) or not re.fullmatch(r"[a-f0-9]{16}-[0-9]{1,16}", data.get("rev", "")):
        return False
    if data["rev"] == since:
        if set(data) == {"rev", "unchanged"}:
            return data["unchanged"] is True
        return (set(data) == {"rev", "elapsed"} and isinstance(data["elapsed"], list)
                and 0 < len(data["elapsed"]) <= MAX_TASKS
                and all(isinstance(row, list) and len(row) == 2 and all(map(number, row))
                        for row in data["elapsed"]))
    if (set(data) != {"rev", "boot", "turns"} or data["boot"] != data["rev"].split("-")[0]
            or not isinstance(data["turns"], list) or len(data["turns"]) > MAX_TASKS):
        return False
    for t in data["turns"]:
        if (not isinstance(t, dict) or set(t) != {"id", "channel", "at", "state", "ms", "dropped", "steps"}
                or not all(number(t[k]) for k in ("id", "ms", "dropped"))
                or not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", t["at"])
                or t["channel"] not in ("desktop", "mobile", "plan", "other")
                or t["state"] not in ("active", "replied", "cancelled", "failed", "unknown")
                or not isinstance(t["steps"], list) or not 1 <= len(t["steps"]) <= MAX_STEPS):
            return False
        for s in t["steps"]:
            if (not isinstance(s, dict) or s.keys() - {"phase", "start", "ms", "state", "tool", "action", "provider"}
                    or not number(s.get("start")) or not number(s.get("ms")) or s.get("phase") not in _PHASES
                    or (s.get("state") != "active" and s.get("state") not in _OUTCOMES)
                    or ("provider" in s and s["provider"] not in _PROVIDERS)
                    or ("tool" in s and s["tool"] not in CATALOG)):
                return False
            if "action" in s:
                from app.tools import TOOL_SPECS
                if s.get("tool") not in TOOL_SPECS or s["action"] not in TOOL_SPECS[s["tool"]].actions:
                    return False
    return True


def bind_hud(hud, bus):
    from core.paths import get_data_dir
    from core import theme

    if getattr(hud, "orchestrator", None) is None:
        return  # Control and capture endpoints can start independently.
    book = TaskPaths(enabled=lambda: getattr(hud, "_theme_name", "") == "sovereign")
    hud.orchestrator._task_paths = book

    def activity(params):
        # The public summary sees the desktop conversation only. The developer
        # timeline stays disabled on ordinary installations.
        base = get_data_dir(auto_bootstrap=False)
        if getattr(hud, "_quitting", False) or params != {"instance": instance_key(base)}:
            return None
        from app.tools import pending_approval_count

        stream = getattr(hud, "_reply_stream", None)
        phase = stream.phase if stream else "idle"
        if phase == "closing":
            phase = "stopping"
        if phase == "done":
            phase = "idle"
        if phase not in DESKTOP_STATES:
            return None
        return {
            "state": phase,
            "approvals": pending_approval_count(base, "desktop"),
            "can_stop": phase in ("queued", "waiting") and stream.cancellable is True,
            "can_add": phase in ("queued", "waiting", "running") and stream.updates.accepting is True,
        }

    bus.register("hud.activity", activity)

    def read(params):
        if not book.enabled() or not theme.is_creator_active() or getattr(hud, "_quitting", False):
            book.clear()
            return None
        if not isinstance(params, dict) or set(params) != {"instance", "since"}:
            return None
        if params["instance"] != instance_key(get_data_dir(auto_bootstrap=False)):
            return None
        return book.snapshot(params["since"])

    bus.register("hud.task_paths", read)


class _Turn:
    def __init__(self, book, serial, origin):
        self.book, self.serial = book, serial
        self.origin = origin if origin in ("desktop", "mobile", "plan") else "other"
        self.start = book.clock()
        self.at = strftime("%H:%M:%S")
        self.done = ""
        self.dropped = 0
        self.provider = ""
        self.steps = [dict(phase="queue", start=0, state="active")]

    def _ms(self, now):
        return max(0, (now - self.start) // 1_000_000)

    def mark(self, stage, *, name="", action="", provider="", outcome="returned", force=False):
        if stage not in _PHASES or outcome not in _OUTCOMES:
            return
        with self.book.lock:
            previous = self.steps[-1]
            if self.done or (not force and previous["phase"] == stage and outcome == "returned"):
                return
            if (stage == previous["phase"] == "check" and len(self.steps) > 1
                    and self.steps[-2]["state"] == outcome):
                return
            offset = self._ms(self.book.clock())
            previous.update(state=outcome, ms=offset - previous["start"])
            step = dict(phase=stage, start=offset, state="active")
            if provider in _PROVIDERS:
                self.provider = provider
            if stage == "model" and self.provider:
                step["provider"] = self.provider
            if stage == "tool" and name in CATALOG:
                step["tool"] = name
                if action:
                    step["action"] = action
            if len(self.steps) == MAX_STEPS:
                self.steps.pop(1)
                self.dropped += 1
            self.steps.append(step)
            self.book.revision += 1

    def cli(self, event):
        if isinstance(event, ToolReturn):
            if self.steps[-1]["phase"] not in {"command", "native", "attachment", "search"}:
                # Some runners report completion only. Do not attribute the entire
                # previous model interval to an unobserved command.
                self.mark("native")
            self.mark("model", outcome="failed" if event is ToolReturn.FAILED else "returned", force=True)
        elif isinstance(event, Phase):
            self.mark(_CLI[event])

    def finish(self, state):
        with self.book.lock:
            if self.done:
                return
            self.done = state
            self.book.revision += 1
            last = self.steps[-1]
            last.update(ms=self._ms(self.book.clock()) - last["start"],
                        state="returned" if state == "replied" else state)

    def callback(self, fn, state):
        def observed(*args, **kwargs):
            if state == "replied":
                self.mark("reply")
            try:
                result = fn(*args, **kwargs)
            except BaseException:
                self.finish("failed")
                raise
            self.finish(state)
            return result
        return observed

    async def follow(self, coroutine):
        token = CURRENT.set(self)
        try:
            return await coroutine
        except asyncio.CancelledError:
            self.finish("cancelled")
            raise
        except Exception:
            self.finish("failed")
            raise
        finally:
            self.finish("unknown")
            CURRENT.reset(token)

    def snapshot(self, now):
        steps = [s.copy() for s in self.steps]
        last = steps[-1]
        if not self.done:
            last["ms"] = self._ms(now) - last["start"]
        return dict(id=self.serial, channel=self.origin, at=self.at, state=self.done or "active",
                    ms=last["start"] + last["ms"], dropped=self.dropped, steps=steps)
