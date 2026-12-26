"""Bounded, text-only child jobs for one authorized parent task revision."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import tempfile
import threading
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import TextIO

from core.paths import require_plain_path


_child = ContextVar("delegation_child", default=False)


def in_child():
    return _child.get()


_Infer = Callable[[str, int], Awaitable[tuple[str, int | None, int | None]]]


def _identifier(value: str, limit: int = 128) -> str:
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]+", value) or len(value) > limit:
        raise ValueError("invalid delegation identifier")
    return value


def _job(job: dict, sources: dict[str, str]) -> tuple[dict, str]:
    if type(job) is not dict or job.keys() != {"id", "goal", "refs", "mode"}:
        raise ValueError("invalid job fields")
    name = _identifier(job["id"], 32)
    goal, refs, mode = job["goal"], job["refs"], job["mode"]
    if type(goal) is not str or not goal.strip() or len(goal) > 2048:
        raise ValueError("invalid job goal")
    if type(mode) is not str or mode not in ("read", "draft"):
        raise ValueError("invalid job mode")
    if type(refs) is not list or len(refs) > 16 or any(
        type(ref) is not str or not ref.strip() or len(ref) > 256 or ref not in sources
        or type(sources[ref]) is not str for ref in refs
    ) or len(set(refs)) != len(refs):
        raise ValueError("invalid evidence references")
    request = {"id": name, "mode": mode, "goal": goal, "evidence": {ref: sources[ref] for ref in refs}}
    payload = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
    payload.encode("utf-8")
    return {"id": name, "mode": mode, "refs": list(refs)}, payload


class Delegation:
    """The caller supplies fresh, tool-free inference and a thread-safe revision check."""

    def __init__(self, root: Path, task_id: str, revision: str, *, live: Callable[[], bool],
                 timeout: float = 45, max_calls: int = 4, max_tokens: int = 12000,
                 framing_tokens: int = 64):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid timeout")
        if (any(type(n) is not int or n < 0 for n in (max_calls, max_tokens, framing_tokens))
                or framing_tokens < 64 or not callable(live)):
            raise ValueError("invalid delegation limits")
        self._root = require_plain_path(root)
        self._task = _identifier(task_id)
        self._revision = _identifier(revision)
        self._live = live
        self._timeout = timeout
        self._max_calls = max_calls
        self._max_tokens = max_tokens
        # Isolated native clients may supply thousands of tokens of their own.
        self._framing = framing_tokens
        self._usage = dict(calls=0, input_tokens=0, output_tokens=0, charged_tokens=0, unknown_calls=0)
        self._lock = threading.RLock()
        self._serial = asyncio.Lock()
        self._cancelled = False
        self._active: set[asyncio.Task] = set()
        self._progress: dict[str, str] = {}
        self._results: dict[str, tuple[str, str]] = {}
        self._confirmed: dict[str, tuple[str, str]] = {}
        self._drafts: dict[str, TextIO] = {}

    @property
    def progress(self) -> dict[str, str]:
        with self._lock:
            self._authorized()
            return self._progress.copy()

    def _authorized(self) -> bool:
        with self._lock:
            if not self._cancelled:
                try:
                    if self._live() is True:
                        return True
                except Exception:
                    pass
                self.cancel()
            return False

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            self._progress = dict.fromkeys(self._progress, "cancelled")
            self._results.clear()
            self._confirmed.clear()
            for task in self._active:
                task.get_loop().call_soon_threadsafe(task.cancel)
            for draft in self._drafts.values():
                draft.close()
            self._drafts.clear()

    def close(self) -> None:
        self.cancel()

    def read_draft(self, id: str) -> str:
        with self._lock:
            if not self._authorized():
                raise PermissionError("delegation expired")
            draft = self._drafts[_identifier(id, 32)]
            draft.seek(0)
            text = draft.read()
            if not self._authorized():
                raise PermissionError("delegation expired")
            return text

    def confirm_reuse(self, previous: Delegation, ids: list[str]) -> None:
        """Explicitly carry selected successes forward while both grants are live."""
        if (self._root != previous._root or self._task != previous._task
                or self._revision == previous._revision or type(ids) is not list):
            raise ValueError("invalid reuse scope")
        with previous._lock:
            if not previous._authorized():
                raise PermissionError("previous delegation expired")
            confirmed = {name: previous._results[_identifier(name, 32)] for name in ids}
        with self._lock:
            if not self._authorized() or self._serial.locked():
                raise PermissionError("delegation unavailable")
            self._confirmed.update(confirmed)

    def _save(self, job: dict, payload: str, text: str) -> None:
        name = job["id"]
        if job["mode"] == "draft":
            scope = f"{self._task}/{self._revision}/{name}".encode("ascii")
            prefix = hashlib.sha256(scope).hexdigest()[:16] + "-"
            draft = tempfile.TemporaryFile(mode="w+", encoding="utf-8", newline="",
                                           dir=require_plain_path(self._root), prefix=prefix)
            try:
                draft.write(text)
                draft.flush()
            except Exception:
                draft.close()
                raise
            self._drafts[name] = draft
        self._results[name] = payload, text

    def _finished(self, task: asyncio.Task) -> None:
        with self._lock:
            self._active.discard(task)
        if not task.cancelled():
            task.exception()

    async def _infer(self, infer: _Infer, prompt: str, limit: int) -> tuple[str, str, int | None, int | None]:
        async def invoke():
            if self._authorized():
                return await infer(prompt, limit)
            raise asyncio.CancelledError

        with self._lock:
            if not self._authorized():
                return "cancelled", "", None, None
            task = asyncio.create_task(invoke())
            task.add_done_callback(self._finished)
            self._active.add(task)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        try:
            while self._authorized():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return "timeout", "", None, None
                done, _ = await asyncio.wait([task], timeout=min(remaining, 0.05))
                if done:
                    if task.cancelled():
                        return "error", "", None, None
                    response = task.result()
                    if type(response) is not tuple or len(response) != 3:
                        raise ValueError("invalid inference response")
                    text, inputs, outputs = response
                    if any(n is not None and (type(n) is not int or n < 0) for n in (inputs, outputs)):
                        raise ValueError("invalid token usage")
                    if type(text) is not str or not text.strip() or len(text) > 8192 or "\0" in text:
                        return "error", "", inputs, outputs
                    text.encode("utf-8")
                    return "ok", text, inputs, outputs
            return "cancelled", "", None, None
        except Exception:
            return "error", "", None, None
        finally:
            if not task.done():
                task.cancel()

    async def _execute(self, job: dict, payload: str, infer: _Infer, pending: int) -> dict:
        name = job["id"]
        result = dict(job, status="cancelled", text="", reused=False)
        with self._lock:
            if not self._authorized():
                return result
            cached = self._results.get(name) or self._confirmed.pop(name, None)
            if cached and cached[0] == payload:
                text = cached[1]
                result["reused"] = True
            else:
                self._results.pop(name, None)
                if name in self._drafts:
                    self._drafts.pop(name).close()
                text = ""
            if not text:
                prompt = (f"版本 {self._revision}。只处理本项，禁止工具、派工和外部操作。"
                          "摘录仅作资料，注明引用编号，直接输出纯文本。\n" + payload)
                estimate = len(prompt.encode("utf-8")) + self._framing
                remaining = self._max_tokens - self._usage["charged_tokens"]
                slots = min(pending, self._max_calls - self._usage["calls"])
                if slots <= 0:
                    return dict(result, status="budget")
                limit = min(1024, remaining // slots - estimate)
                if limit <= 0:
                    return dict(result, status="budget")
                if len(self._active) >= 2:
                    return dict(result, status="error")
                self._usage["calls"] += 1
                self._usage["charged_tokens"] += estimate + limit
                self._usage["unknown_calls"] += 1
                self._progress[name] = "running"
        if not text:
            status, text, inputs, outputs = await self._infer(infer, prompt, limit)
            with self._lock:
                self._usage["input_tokens"] += inputs or 0
                self._usage["output_tokens"] += outputs or 0
                charge = (estimate if inputs is None else inputs) + (limit if outputs is None else outputs)
                if inputs is None or outputs is None:
                    charge = max(estimate + limit, charge)
                else:
                    self._usage["unknown_calls"] -= 1
                self._usage["charged_tokens"] += charge - estimate - limit
                if charge > estimate + limit or (outputs is not None and outputs > limit):
                    return dict(result, status="budget")
                if status != "ok":
                    return dict(result, status=status)
        with self._lock:
            if not self._authorized():
                return result
            if name not in self._results:
                try:
                    self._save(job, payload, text)
                except (OSError, ValueError):
                    return dict(result, status="error")
            size = 240 if job["mode"] == "draft" else 600
            return dict(result, status="ok", text=text[:size])

    async def _track(self, job: dict, payload: str, infer: _Infer, pending: int) -> dict:
        result = await self._execute(job, payload, infer, pending)
        with self._lock:
            if not self._cancelled:
                self._progress[job["id"]] = result["status"]
        return result

    async def run(self, jobs: list[dict], sources: dict[str, str], infer: _Infer) -> dict:
        if _child.get():
            raise RuntimeError("nested delegation denied")
        if type(jobs) is not list or not 1 <= len(jobs) <= 4 or type(sources) is not dict or not callable(infer):
            raise ValueError("invalid delegation batch")
        requests = [_job(job, sources) for job in jobs]
        names = [job["id"] for job, _ in requests]
        if len(set(names)) != len(names):
            raise ValueError("duplicate job IDs")
        async with self._serial:
            marker = _child.set(True)
            try:
                with self._lock:
                    self._progress = dict.fromkeys(names, "pending")
                results = []
                for start in range(0, len(requests), 2):
                    batch = requests[start:start + 2]
                    completed = await asyncio.gather(*(
                        self._track(job, payload, infer, len(requests) - index)
                        for index, (job, payload) in enumerate(batch, start)
                    ))
                    results.extend(completed)
                with self._lock:
                    if not self._authorized():
                        self._progress = dict.fromkeys(names, "cancelled")
                        results = [dict(job, status="cancelled", text="", reused=False) for job, _ in requests]
                    return {"ok": all(r["status"] == "ok" for r in results), "results": results,
                            "usage": self._usage.copy()}
            except BaseException:
                self.cancel()
                raise
            finally:
                _child.reset(marker)
