"""Antigravity 的常驻 NDJSON 会话与进程回收。"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Collection
from contextlib import suppress
from typing import NoReturn

from app import game_guard
from core.agy_janitor import register_jarvis_agy_session, retire_jarvis_agy_session
from core.agy_quota import AgyQuotaExhaustedError, is_agy_quota_429
from core.isolation_guard import WinJobProcessGuard

AgySessionKey = tuple[str, tuple[str, ...], str, str]  # model, extra directories, cwd, skill index hash
PayloadBuilder = Callable[[str | None, set[str]], tuple[str, Collection[str]]]
_LIVE_IDS: set[str] = set()
_LIVE_IDS_LOCK = threading.Lock()
_PROGRESS_INTERVAL = 1.2


def _progress_hint(frame: dict) -> str:
    step_type = frame.get("step_type")
    if not isinstance(step_type, str):
        return ""
    if step_type in ("agent_response", "assistant", "assistant_response"):
        return "正在整理答复…"
    if "tool" in step_type or "function" in step_type:
        return "正在调用工具…"
    return ""


def live_agy_conversation_ids() -> set[str]:
    with _LIVE_IDS_LOCK:
        return _LIVE_IDS.copy()


class AgyWarmError(RuntimeError):
    def __init__(self, message: str, *, retry_one_off: bool = False, invalid_model: bool = False) -> None:
        super().__init__(message)
        self.retry_one_off = retry_one_off
        self.invalid_model = invalid_model


class _TransportError(RuntimeError):
    pass


class _AuthenticationError(RuntimeError):
    pass


class AgyWarmSession:
    def __init__(
        self, key: AgySessionKey, generation: int, discard: Callable[[AgyWarmSession], None],
    ) -> None:
        self.key = key
        self.generation = generation
        self.turn_count = 0
        self.conversation_id = ""
        self.loaded_cards: set[str] = set()
        self.last_used_at = time.monotonic()
        self.idle_timer: asyncio.TimerHandle | None = None
        self._discard = discard
        self._proc: asyncio.subprocess.Process | None = None
        self._job: WinJobProcessGuard | None = None
        self._assigned = False
        self._closed = False
        self._busy = False
        self._auth_seen = False
        self._quota_exhausted = False
        self._invalid_model = False
        self._work_seen = False
        self._enforce_guards = False
        self._env: dict[str, str] = {}
        self.stderr_task: asyncio.Task[None] | None = None
        self.exit_task: asyncio.Task[None] | None = None

    def reusable(self, *, max_turns: int, idle_seconds: float) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.returncode is None
            and self.turn_count < max_turns
            and time.monotonic() - self.last_used_at < idle_seconds
        )

    def disarm_idle_timer(self) -> None:
        if self.idle_timer is not None:
            self.idle_timer.cancel()
            self.idle_timer = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.disarm_idle_timer()
        self._close_process()
        if self.stderr_task is not None and self.stderr_task is not asyncio.current_task():
            self.stderr_task.cancel()
        self.loaded_cards.clear()
        if self.conversation_id:
            retire_jarvis_agy_session(self.conversation_id)
            with _LIVE_IDS_LOCK:
                _LIVE_IDS.discard(self.conversation_id.lower())

    def _close_process(self) -> None:
        if self._job is not None:
            with suppress(OSError):
                self._job.terminate_and_close()
            self._job = None
        proc = self._proc
        if proc is not None:
            if proc.returncode is None:
                if self._enforce_guards and not self._assigned:
                    game_guard.kill_process_tree(proc.pid)
                with suppress(OSError):
                    proc.kill()
            if proc.stdin is not None:
                with suppress(OSError):
                    proc.stdin.close()
            # asyncio.Process exposes no public way to close its read pipe transports.
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                with suppress(OSError):
                    transport.close()

    def _observe_diagnostic(self, message: str) -> None:
        self._auth_seen |= game_guard.is_agy_auth_error_text(message)
        self._quota_exhausted |= is_agy_quota_429(message)
        self._invalid_model |= "invalid model" in message.lower()

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        tail = ""
        try:
            while chunk := await stream.read(65536):
                message = tail + chunk.decode("utf-8", errors="replace")
                self._observe_diagnostic(message)
                if self._auth_seen:
                    self._discard(self)
                    return
                tail = message[-1200:]
        except OSError:
            self._discard(self)

    async def _watch_exit(self, proc: asyncio.subprocess.Process) -> None:
        await proc.wait()
        if not self._busy and proc.returncode is not None:
            self._discard(self)

    async def _read_frame(self, idle_timeout: float) -> tuple[str, dict]:
        assert self._proc is not None and self._proc.stdout is not None
        while not self._closed and not self._auth_seen:
            try:
                line = await asyncio.wait_for(self._proc.stdout.readline(), idle_timeout)
            except asyncio.TimeoutError as exc:
                raise asyncio.TimeoutError("CLI idle timeout") from exc
            except (OSError, ValueError) as exc:
                raise _TransportError("无法读取 Antigravity 流式会话。") from exc
            if self._closed or not line:
                break
            if not line.lstrip().startswith((b"{", b"[")):
                self._observe_diagnostic(line.decode("utf-8", errors="replace"))
                continue
            try:
                event = json.loads(line)
            except (ValueError, RecursionError) as exc:
                raise _TransportError("Antigravity 返回了无效的流式帧。") from exc
            if not isinstance(event, dict):
                continue
            kind = event.get("event") or event.get("type")
            if isinstance(kind, str):
                nested = event.get(kind)
                return kind, {**nested, **event} if isinstance(nested, dict) else event
        if self._auth_seen:
            raise _AuthenticationError
        raise _TransportError("Antigravity 流式会话已关闭。")

    async def _start(self, exe: str, env: dict[str, str], *, enforce_guards: bool, idle_timeout: float) -> None:
        model, extra_dirs, cwd, _skill_index_hash = self.key
        cmd = [
            exe, "--input-format", "stream-json", "--output-format", "stream-json",
            "--dangerously-skip-permissions", "--disable-slash-commands", "--print-timeout", "0",
            "--model", model,
        ]
        for directory in extra_dirs:
            cmd.extend(["--add-dir", directory])

        self._enforce_guards = enforce_guards
        self._env = env
        if enforce_guards:
            self._env = game_guard.prepare_agy_headless_env(env, resolve_proxy=False)
            game_guard.check_agy_ready(env=self._env, enforce_game_guard=False, enforce_network_guard=True)

        try:
            self._job = WinJobProcessGuard()
            proc = self._proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, env=self._env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=4 * 1024 * 1024,
                **game_guard.win_subprocess_kwargs(below_normal=True),
            )
            if self._closed:
                self._close_process()
                raise asyncio.CancelledError
            self._assigned = self._job.assign_pid(proc.pid)
        except asyncio.TimeoutError:
            raise
        except OSError as exc:
            raise _TransportError("无法启动 Antigravity 流式会话。") from exc
        if enforce_guards and sys.platform == "win32" and not self._assigned:
            raise _TransportError("无法将 Antigravity 流式会话绑定到 Windows Job Object。")
        assert proc.stderr is not None
        self.stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr))
        self.exit_task = asyncio.create_task(self._watch_exit(proc))
        while True:
            kind, frame = await self._read_frame(idle_timeout)
            if kind == "init":
                conv_id = frame.get("conversation_id")
                if isinstance(conv_id, str) and conv_id.strip():
                    self.conversation_id = conv_id
                    with _LIVE_IDS_LOCK:
                        _LIVE_IDS.add(conv_id.lower())
                    register_jarvis_agy_session(conv_id, active=True)
                    return
                raise _TransportError("Antigravity 初始化帧缺少会话 ID。")
            if kind == "result":
                self._observe_diagnostic(str(frame.get("error") or ""))
                if self._auth_seen:
                    raise _AuthenticationError
                raise _TransportError("Antigravity 尚未完成流式会话初始化。")

    async def _send(
        self, payload: str, idle_timeout: float, on_progress: Callable[[str], None] | None = None,
    ) -> str:
        assert self._proc is not None and self._proc.stdin is not None
        chunk = json.dumps(
            {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": payload}]}},
            ensure_ascii=False,
        ).encode("utf-8") + b"\n"
        try:
            self._proc.stdin.write(chunk)
            await asyncio.wait_for(self._proc.stdin.drain(), idle_timeout)
        except asyncio.TimeoutError as exc:
            raise asyncio.TimeoutError("CLI idle timeout") from exc
        except OSError as exc:
            if self._auth_seen:
                raise _AuthenticationError from exc
            raise _TransportError("无法向 Antigravity 写入消息。") from exc

        deltas: list[str] = []
        last_progress_at = float("-inf")
        while True:
            kind, frame = await self._read_frame(idle_timeout)
            if kind == "step_update":
                self._work_seen = True
                delta = frame.get("text_delta")
                if frame.get("step_type") == "agent_response" and isinstance(delta, str):
                    deltas.append(delta)
                if on_progress is not None and (hint := _progress_hint(frame)):
                    now = time.monotonic()
                    if now - last_progress_at >= _PROGRESS_INTERVAL:
                        last_progress_at = now
                        with suppress(Exception):
                            on_progress(hint)
            elif kind == "result":
                status = frame.get("status")
                if status != "SUCCESS":
                    self._observe_diagnostic(str(frame.get("error") or ""))
                    if self._auth_seen:
                        raise _AuthenticationError
                    if self._quota_exhausted:
                        raise AgyQuotaExhaustedError()
                    raise AgyWarmError("Antigravity 执行失败。", invalid_model=self._invalid_model)
                conv_id = frame.get("conversation_id")
                if conv_id and conv_id != self.conversation_id:
                    raise AgyWarmError("Antigravity 返回了不同的会话 ID。")
                response = frame.get("response")
                answer = response.strip() if isinstance(response, str) else ""
                return answer or "".join(deltas).strip()

    def _raise_auth_failure(self) -> NoReturn:
        self._discard(self)
        if self._enforce_guards:
            offline, reason = game_guard._should_treat_auth_fail_as_offline(
                self._env, enforce_network_guard=True, cred_mtime_fn=game_guard.get_agy_credential_mtime,
            )
            if offline:
                raise game_guard.AgyOfflineError(f"OfflineGuard: agy 刷新时网络中断 ({reason})，保留原凭据不熔断。")
            game_guard.trip_agy_auth_breaker("Authentication required")
        raise game_guard.AgyAuthCircuitOpenError(f"Authentication required: {game_guard.AGY_REAUTH_HINT}")

    async def ask(
        self, exe: str, env: dict[str, str], build_payload: PayloadBuilder, *,
        wall_timeout: float, idle_timeout: float, enforce_guards: bool,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[str, str]:
        started = time.monotonic()
        self._busy = True
        self._quota_exhausted = False
        self._work_seen = False
        sent = False

        async def exchange():
            nonlocal sent
            if self._proc is None:
                await self._start(exe, env, enforce_guards=enforce_guards, idle_timeout=idle_timeout)
            payload, new_cards = build_payload(self.conversation_id if self.turn_count else None, self.loaded_cards)
            sent = True
            return await self._send(payload, idle_timeout, on_progress), new_cards

        try:
            reply, new_cards = await asyncio.wait_for(exchange(), wall_timeout)
        except _AuthenticationError:
            self._raise_auth_failure()
        except asyncio.TimeoutError as exc:
            message = str(exc) or "CLI wall timeout"
            if self.turn_count == 0 and not sent and time.monotonic() - started < 10.0:
                raise AgyWarmError(message, retry_one_off=True) from exc
            if not str(exc):
                raise asyncio.TimeoutError(message) from exc
            raise
        except _TransportError as exc:
            if self._auth_seen:
                self._raise_auth_failure()
            if self._quota_exhausted:
                raise AgyQuotaExhaustedError() from None
            raise AgyWarmError(
                str(exc), invalid_model=self._invalid_model,
                retry_one_off=self.turn_count == 0 and not self._work_seen and time.monotonic() - started < 10.0,
            ) from exc
        finally:
            self._busy = False
        if self.turn_count:
            register_jarvis_agy_session(self.conversation_id, active=True)
        self.turn_count += 1
        self.loaded_cards.update(new_cards)
        self.last_used_at = time.monotonic()
        return reply, self.conversation_id


class AgyWarmPool:
    """每个 runner 独享的两槽 LRU。锁覆盖进程选择、完整一轮与记忆胶囊的提交。"""

    def __init__(self, *, capacity: int = 2, max_turns: int = 16, idle_seconds: float = 1800.0) -> None:
        self._capacity = capacity
        self._max_turns = max_turns
        self._idle_seconds = idle_seconds
        self._sessions: OrderedDict[AgySessionKey, AgyWarmSession] = OrderedDict()
        self._lock = asyncio.Lock()
        self._active_task: asyncio.Task | None = None
        self._generation = 0
        self._reset_epoch = 0

    def _reusable(self, session: AgyWarmSession) -> bool:
        return session.reusable(max_turns=self._max_turns, idle_seconds=self._idle_seconds)

    def conversation_id(self, key: AgySessionKey) -> str | None:
        session = self._sessions.get(key)
        if session is not None and self._reusable(session):
            return session.conversation_id or None
        return None

    def _discard(self, session: AgyWarmSession) -> None:
        if self._sessions.get(session.key) is session:
            del self._sessions[session.key]
            session.close()

    def close(self) -> list[asyncio.Task[None]]:
        self._reset_epoch += 1
        if self._active_task is not None:
            self._active_task.cancel()
        tasks: list[asyncio.Task[None]] = []
        for session in list(self._sessions.values()):
            self._discard(session)
            tasks.extend(task for task in (session.stderr_task, session.exit_task) if task is not None)
        return tasks

    async def ask(
        self, key: AgySessionKey, *, exe: str, env: dict[str, str], build_payload: PayloadBuilder,
        wall_timeout: float, idle_timeout: float, enforce_guards: bool,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[str, str]:
        epoch = self._reset_epoch
        async with self._lock:
            if epoch != self._reset_epoch:
                raise asyncio.CancelledError
            if enforce_guards:
                try:
                    game_guard.check_agy_ready()
                except (game_guard.GameGuardActiveError, game_guard.AgyAuthCircuitOpenError):
                    self.close()
                    raise
            for entry in list(self._sessions.values()):
                same_cwd = entry.key[2] == key[2]
                changed_skills = entry.key[3] != key[3]
                if not self._reusable(entry) or (same_cwd and changed_skills):
                    self._discard(entry)
            session = self._sessions.get(key)
            if session is None:
                if len(self._sessions) >= self._capacity:
                    self._discard(next(iter(self._sessions.values())))
                self._generation += 1
                session = AgyWarmSession(key, self._generation, self._discard)
                self._sessions[key] = session
            session.disarm_idle_timer()
            self._active_task = asyncio.current_task()
            try:
                reply = await session.ask(
                    exe, env, build_payload, wall_timeout=wall_timeout, idle_timeout=idle_timeout,
                    enforce_guards=enforce_guards, on_progress=on_progress,
                )
            except BaseException:
                self._discard(session)
                raise
            finally:
                self._active_task = None
            if self._reusable(session):
                self._sessions.move_to_end(key)
                session.idle_timer = asyncio.get_running_loop().call_later(self._idle_seconds, self._discard, session)
            else:
                self._discard(session)
            return reply
