"""Antigravity 的常驻 NDJSON 会话与进程回收。"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import NamedTuple, NoReturn

from app import game_guard
from app.cli_stream import PREVIEW, routing_frame
from core.agy_janitor import register_jarvis_agy_session, retire_jarvis_agy_session
from core.agy_quota import AgyQuotaExhaustedError, is_agy_quota_429
from core.isolation_guard import WinJobProcessGuard

AgySessionKey = tuple[str, tuple[str, ...], str, str] | tuple[str, tuple[str, ...], str, str, str]
PayloadBuilder = Callable[[str | None, Mapping[str, str]], tuple[str, Mapping[str, str]]]
_LIVE_IDS: set[str] = set()
_PARKED_IDS: set[str] = set()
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


def get_parked_agy_session_ids() -> set[str]:
    with _LIVE_IDS_LOCK:
        return _PARKED_IDS.copy()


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
        self.loaded_cards: dict[str, str] = {}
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

    def close(self, *, retire: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        self.disarm_idle_timer()
        self._close_process()
        self._finish_close(retire=retire)

    async def aclose(self, *, grace_seconds: float = 4.0, retire: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        self.disarm_idle_timer()
        proc = self._proc
        drain = None
        try:
            if proc is not None and proc.returncode is None and proc.stdin is not None:
                proc.stdin.close()
                if proc.stdout is not None:
                    drain = asyncio.create_task(self._drain_stdout(proc.stdout))
                await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
        except (TimeoutError, OSError):
            pass
        finally:
            self._close_process()
            if drain is not None:
                drain.cancel()
            if self.exit_task is not None and proc is not None and proc.returncode is None:
                self.exit_task.cancel()
            self._finish_close(retire=retire)
            tasks = [task for task in (drain, self.stderr_task, self.exit_task)
                     if task is not None and task is not asyncio.current_task()]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _drain_stdout(stream: asyncio.StreamReader) -> None:
        while await stream.read(65536):
            pass

    def _finish_close(self, *, retire: bool) -> None:
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if self.stderr_task is not None and self.stderr_task is not current:
            self.stderr_task.cancel()
        self.loaded_cards.clear()
        if self.conversation_id:
            if retire:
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
        if not self._busy and not self._closed and proc.returncode is not None:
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
                self._routing_only = False
                self._observe_diagnostic(line.decode("utf-8", errors="replace"))
                continue
            try:
                event = json.loads(line)
            except (ValueError, RecursionError) as exc:
                raise _TransportError("Antigravity 返回了无效的流式帧。") from exc
            if not isinstance(event, dict):
                self._routing_only = False
                continue
            kind = event.get("event") or event.get("type")
            if isinstance(kind, str):
                nested = event.get(kind)
                return kind, {**nested, **event} if isinstance(nested, dict) else event
            self._routing_only = False
        if self._auth_seen:
            raise _AuthenticationError
        raise _TransportError("Antigravity 流式会话已关闭。")

    async def _start(self, exe: str, env: dict[str, str], *, enforce_guards: bool, idle_timeout: float,
                     resume_conversation_id: str | None = None) -> None:
        model, extra_dirs, cwd, *_ = self.key
        cmd = [
            exe, "--input-format", "stream-json", "--output-format", "stream-json",
            "--dangerously-skip-permissions", "--disable-slash-commands", "--print-timeout", "0",
            "--model", model,
        ]
        for directory in extra_dirs:
            cmd.extend(["--add-dir", directory])
        if resume_conversation_id:
            cmd.extend(["--conversation", resume_conversation_id])

        self._enforce_guards = enforce_guards
        self._env = env
        if enforce_guards:
            self._env = game_guard.prepare_agy_headless_env(env, resolve_proxy=False)
            await asyncio.to_thread(game_guard.check_agy_ready, env=self._env,
                                    enforce_game_guard=False, enforce_network_guard=True)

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
                    if resume_conversation_id and conv_id != resume_conversation_id:
                        raise _TransportError("Antigravity 未恢复已停放的会话。")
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

        self._routing_only = True
        deltas: list[str] = []
        last_progress_at = float("-inf")
        while True:
            kind, frame = await self._read_frame(idle_timeout)
            self._routing_only &= kind != "init" and routing_frame(kind, frame)
            if preview := PREVIEW.get():
                preview.agy_frame(kind, frame, self._routing_only)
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
        resume_conversation_id: str | None = None,
    ) -> tuple[str, str]:
        started = time.monotonic()
        self._busy = True
        self._quota_exhausted = False
        self._routing_only = False
        self._work_seen = False
        from app.desktop_actions import CURRENT, NoAnswer
        active = CURRENT.get()
        sent = False

        async def exchange():
            nonlocal sent
            if self._proc is None:
                start_kwargs = dict(enforce_guards=enforce_guards, idle_timeout=idle_timeout)
                if resume_conversation_id:
                    try:
                        await self._start(exe, env, resume_conversation_id=resume_conversation_id, **start_kwargs)
                    except (AgyWarmError, _TransportError):
                        await self.aclose()
                        retire_jarvis_agy_session(resume_conversation_id)
                        self._proc = self.stderr_task = self.exit_task = None
                        self._closed = self._auth_seen = self._quota_exhausted = self._invalid_model = False
                        self._busy = True
                        await self._start(exe, env, **start_kwargs)
                else:
                    await self._start(exe, env, **start_kwargs)
            current = self.conversation_id
            payload, new_cards = build_payload(current if self.turn_count or current == resume_conversation_id else None,
                                               self.loaded_cards)
            if active and active.supervised:
                await asyncio.to_thread(active.arm_cli)
            sent = True
            answer = await self._send(payload, idle_timeout, on_progress)
            if active and active.supervised:
                if not answer.strip():
                    raise NoAnswer
                active.cli_routing_only = self._routing_only
            return answer, new_cards

        try:
            reply, new_cards = await asyncio.wait_for(exchange(), wall_timeout)
        except (AgyQuotaExhaustedError, _AuthenticationError) as exc:
            if sent and active and active.cli_pending and not self._work_seen:
                await asyncio.to_thread(active.rejected)
            if isinstance(exc, _AuthenticationError):
                self._raise_auth_failure()
            raise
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
                retry_one_off=not sent and self.turn_count == 0 and time.monotonic() - started < 10.0,
            ) from exc
        finally:
            self._busy = False
        if self.turn_count:
            register_jarvis_agy_session(self.conversation_id, active=True)
        self.turn_count += 1
        self.loaded_cards.update(new_cards)
        self.last_used_at = time.monotonic()
        return reply, self.conversation_id


class _PendingStart(NamedTuple):
    session: AgyWarmSession
    exe: str
    env: dict[str, str]
    start: asyncio.Task[bool]
    released: asyncio.Event
    guarded: bool


class AgyWarmPool:
    """Serialize turns and rotate live processes without losing parked topics."""

    def __init__(self, *, capacity: int = 3, max_turns: int = 64, idle_seconds: float = 1800.0) -> None:
        self._capacity = capacity
        self._max_turns = max_turns
        self._idle_seconds = idle_seconds
        self._sessions: OrderedDict[AgySessionKey, AgyWarmSession] = OrderedDict()
        self._parked_conversations: OrderedDict[AgySessionKey, str] = OrderedDict()
        self._park_closures: dict[AgySessionKey, asyncio.Task] = {}
        self._lock = asyncio.Lock()
        self._active_task: asyncio.Task | None = None
        self._generation = 0
        self._reset_epoch = 0
        # An empty handshake must never count as history, a parked topic or a live turn.
        self._prime: _PendingStart | None = None

    def _release_prime(self) -> None:
        if self._prime is not None:
            prime = self._prime
            self._prime = None
            prime.released.set()
            prime.start.cancel()
            prime.session.close()

    async def prewarm(self, key: AgySessionKey, *, exe: str, env: dict[str, str],
                      enforce_guards: bool, lifetime: float = 90.0) -> None:
        """Prepare only init. A matching first turn can take ownership even mid-handshake."""
        if self._prime or self._lock.locked() or self._sessions or self._parked_conversations:
            return
        self._generation += 1
        session = AgyWarmSession(key, self._generation, self._discard)
        released = asyncio.Event()

        async def initialize() -> bool:
            try:
                await asyncio.wait_for(session._start(exe, env, enforce_guards=enforce_guards, idle_timeout=15), 15)
                return True
            except Exception:
                session.close()
                released.set()
                return False

        start = asyncio.create_task(initialize())
        self._prime = _PendingStart(session, exe, env, start, released, enforce_guards)
        deadline = time.monotonic() + lifetime
        try:
            while not released.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(released.wait(), min(3.0, remaining))
                except asyncio.TimeoutError:
                    if enforce_guards and (await asyncio.to_thread(game_guard.is_fullscreen_or_game_active))[0]:
                        break
        finally:
            if self._prime and self._prime.session is session:
                self._release_prime()
            if session._closed:
                await asyncio.wait([start])

    async def _claim_prime(self, key: AgySessionKey, exe: str, env: dict[str, str],
                           enforce_guards: bool, wall_timeout: float) -> AgyWarmSession | None:
        prime = self._prime
        assert prime is not None
        if (prime.session.key != key or prime.exe != exe or prime.env != env or prime.guarded != enforce_guards):
            self._release_prime()
            return None
        self._prime = None
        prime.released.set()
        try:
            if await asyncio.wait_for(prime.start, wall_timeout) and self._reusable(prime.session):
                if enforce_guards:
                    game_guard.check_agy_ready()
                return prime.session
        except BaseException:
            prime.session.close()
            raise
        prime.session.close()
        return None

    def _reusable(self, session: AgyWarmSession) -> bool:
        return session.reusable(max_turns=self._max_turns, idle_seconds=self._idle_seconds)

    @staticmethod
    def _topic_key(key: AgySessionKey, topic_key: str) -> AgySessionKey:
        return (*key[:4], topic_key) if topic_key != "default" else key

    def conversation_id(self, key: AgySessionKey, *, topic_key: str = "default") -> str | None:
        session = self._sessions.get(self._topic_key(key, topic_key))
        if session is not None and self._reusable(session):
            return session.conversation_id or None
        return None

    def _discard(self, session: AgyWarmSession) -> None:
        if self._prime and self._prime.session is session:
            self._release_prime()
        if self._sessions.get(session.key) is session:
            del self._sessions[session.key]
            session.close()

    def _unpark(self, key: AgySessionKey, *, retire: bool = False) -> str | None:
        conversation = self._parked_conversations.pop(key, None)
        if conversation:
            if retire:
                retire_jarvis_agy_session(conversation)
            with _LIVE_IDS_LOCK:
                _PARKED_IDS.discard(conversation.lower())
        return conversation

    def _on_idle(self, session: AgyWarmSession) -> asyncio.Task | None:
        if self._sessions.get(session.key) is not session or session._busy:
            return None
        del self._sessions[session.key]
        key, conversation = session.key, session.conversation_id
        if conversation:
            self._parked_conversations[key] = conversation
            with _LIVE_IDS_LOCK:
                _PARKED_IDS.add(conversation.lower())
            if len(self._parked_conversations) > 16:
                self._unpark(next(iter(self._parked_conversations)), retire=True)
        task = asyncio.create_task(session.aclose(retire=not conversation))
        self._park_closures[key] = task
        task.add_done_callback(lambda _: self._park_closures.pop(key, None))
        return task

    async def park_async(self) -> None:
        async with self._lock:
            self._release_prime()
            for session in list(self._sessions.values()):
                self._on_idle(session)
            await asyncio.gather(*self._park_closures.values(), return_exceptions=True)

    def _reset(self) -> list[AgyWarmSession]:
        self._reset_epoch += 1
        self._release_prime()
        if self._active_task is not None:
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if self._active_task is not current:
                self._active_task.cancel()
        sessions = list(self._sessions.values())
        self._sessions.clear()
        return sessions

    def close(self) -> list[asyncio.Task[None]]:
        tasks = list(self._park_closures.values())
        for session in self._reset():
            session.close()
            tasks.extend(task for task in (session.stderr_task, session.exit_task) if task is not None)
        for key in list(self._parked_conversations):
            self._unpark(key, retire=True)
        return tasks

    async def clear_async(self) -> None:
        sessions = self._reset()
        closures = list(self._park_closures.values())
        await asyncio.gather(*(session.aclose() for session in sessions), *closures, return_exceptions=True)
        for key in list(self._parked_conversations):
            self._unpark(key, retire=True)

    async def ask(
        self, key: AgySessionKey, *, exe: str, env: dict[str, str], build_payload: PayloadBuilder,
        wall_timeout: float, idle_timeout: float, enforce_guards: bool,
        on_progress: Callable[[str], None] | None = None, topic_key: str = "default",
        resume_conversation_id: str | None = None,
    ) -> tuple[str, str]:
        epoch = self._reset_epoch
        key = self._topic_key(key, topic_key)
        async with self._lock:
            if epoch != self._reset_epoch:
                raise asyncio.CancelledError
            if enforce_guards:
                try:
                    game_guard.check_agy_ready()
                except (game_guard.GameGuardActiveError, game_guard.AgyAuthCircuitOpenError):
                    await self.clear_async()
                    raise
            self._active_task = asyncio.current_task()
            session = None
            try:
                if self._prime:
                    if resume_conversation_id or self._parked_conversations:
                        self._release_prime()
                    else:
                        before = time.monotonic()
                        session = await self._claim_prime(key, exe, env, enforce_guards, wall_timeout)
                        wall_timeout -= time.monotonic() - before
                        if session:
                            self._sessions[key] = session
                for entry in list(self._sessions.values()):
                    if entry.key[2] == key[2] and entry.key[3] != key[3]:
                        self._discard(entry)
                    elif not self._reusable(entry):
                        if entry._proc is not None and entry._proc.returncode is None and entry.turn_count < self._max_turns:
                            if closure := self._on_idle(entry):
                                await asyncio.shield(closure)
                        else:
                            self._discard(entry)
                session = self._sessions.get(key)
                parked = None
                if session is None:
                    if len(self._sessions) >= self._capacity:
                        if closure := self._on_idle(next(iter(self._sessions.values()))):
                            await asyncio.shield(closure)
                    if closure := self._park_closures.get(key):
                        await asyncio.shield(closure)
                    parked = self._parked_conversations.get(key)
                    self._generation += 1
                    session = AgyWarmSession(key, self._generation, self._discard)
                    self._sessions[key] = session
                session.disarm_idle_timer()
                resume = parked or resume_conversation_id
                try:
                    reply = await session.ask(
                        exe, env, build_payload, wall_timeout=wall_timeout, idle_timeout=idle_timeout,
                        enforce_guards=enforce_guards, on_progress=on_progress, resume_conversation_id=resume,
                    )
                finally:
                    if parked:
                        self._unpark(key, retire=session.conversation_id != parked)
            except BaseException:
                if session is not None:
                    self._discard(session)
                raise
            finally:
                self._active_task = None
            if epoch != self._reset_epoch:
                raise asyncio.CancelledError
            if self._reusable(session):
                self._sessions.move_to_end(key)
                session.idle_timer = asyncio.get_running_loop().call_later(self._idle_seconds, self._on_idle, session)
            else:
                del self._sessions[key]
                await session.aclose()
            return reply
