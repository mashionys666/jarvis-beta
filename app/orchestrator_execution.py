"""推理执行链、交响推演与自动降级。"""

from __future__ import annotations

import asyncio
import inspect
import os
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path

from app.api_evolve_editor import edit_worktree_via_api, has_configured_api_coding_brain
from app.brain_config import inspect_agy_status, inspect_codex_auth_status
from app.doc_extract import AUDIO_EXTS
from app.hud_attachments import (
    cleanup_scoped_attachment_dir,
    get_scoped_attachment_dir,
    resolve_attach_root,
    sha256_regular_file,
    stage_attachments_for_scope,
)
from app.orchestrator_helpers import _ChannelState, channel_attach_scope_key, project_scope_for_turn
from app.cli_stream import PREVIEW, ReplyPreview, preview_allowed
from app.turn_control import HTTP_STOP, TurnHandle
from app.router import OrchestraBranch, RouteDecision, domestic_model_label
from app.self_evolve_bridge import EvolutionBridge, EvolutionCodingBackendMissingError
from app.transcript import format_turn
from app.style.policy import TurnStylePolicy, resolve_turn_style_policy
from core.agy_quota import mark_agy_bucket_exhausted_429
from core.identity import get_owner_title
from core.orchestra import AgentTask
from core.task_journal import clear_channel_checkpoints, save_task_checkpoint
from app import desktop_actions, task_recovery, turn_control
from app import turn_feedback, task_path
from app.subscription_fallback import HandoffBlocked, SubscriptionAttempt, check_handoff_scope
from app.subscription_signals import vendor_of
from core.failover_budget import FailoverDenied
from app.config import VALID_MODES


@dataclass(frozen=True, slots=True)
class PreparedAttachments:
    scope_dir: Path | None
    staged: tuple[Path, ...]
    authorized_sources: tuple[Path, ...]
    rejected: tuple[tuple[str, str], ...]
    accepted_records: tuple[dict[str, object], ...] = ()


def runner_allows_prose_preview(runner: object) -> bool:
    """Allow progressive prose preview only on non-executing HTTP channels whose wire payload gates tools."""
    import app.backends as _b

    return isinstance(runner, (_b.DomesticOpenAIRunner, _b.CustomApiRunner))


def _classify_attachment_error(exc: Exception) -> str:
    if isinstance(exc, FileNotFoundError):
        return "文件不存在或已移动"
    if isinstance(exc, ValueError):
        msg = str(exc).lower()
        if "sensitive env" in msg or "env file" in msg:
            return "受保护的环境文件"
        return "不允许的链接或非常规文件"
    return "暂存失败（无写权限或读写错误）"


def _format_rejected_attachments_notice(rejected: Sequence[tuple[str, str]], *, all_failed: bool) -> str:
    items = "；".join(f"{name}（{reason}）" for name, reason in rejected)
    if all_failed:
        return f"以下附件无法附带，已中止本次发送：{items}。请检查文件后重试。"
    return f"（附件提示：以下附件已跳过、未提供给模型：{items}。）"


def prepare_turn_attachments(
    data_dir: Path | None,
    channel: str,
    topic_key: str,
    attachments: Sequence[Path],
    *,
    owner_scope: str = "",
    session_nonce: str = "",
) -> PreparedAttachments:
    """Validate and atomically stage all turn attachments once, failing closed on any error."""
    scope_key = channel_attach_scope_key(channel, topic_key, owner_scope=owner_scope, session_nonce=session_nonce)
    try:
        attach_root = resolve_attach_root(data_dir)
        scope_dir = get_scoped_attachment_dir(attach_root, scope_key, create=True)
    except (OSError, ValueError) as exc:
        reason = _classify_attachment_error(exc)
        rejected = tuple((Path(raw_a).name or "未命名附件", reason) for raw_a in attachments)
        return PreparedAttachments(None, (), (), rejected, ())
    if not attachments:
        return PreparedAttachments(scope_dir, (), (), (), ())
    staged: list[Path] = []
    authorized_sources: list[Path] = []
    rejected_list: list[tuple[str, str]] = []
    accepted_records: list[dict[str, object]] = []
    for raw_a in attachments:
        pa = Path(raw_a)
        label = pa.name or "未命名附件"
        try:
            scope_dir, staged_one = stage_attachments_for_scope(attach_root, scope_key, [pa])
            if not staged_one:
                raise ValueError("附件未生成暂存副本")
            recs_one: list[dict[str, object]] = []
            for sp in staged_one:
                sp_path = Path(sp)
                recs_one.append({
                    "staged_path": sp_path,
                    "source_path": pa,
                    "display_name": label,
                    "sha256": sha256_regular_file(sp_path),
                })
        except (FileNotFoundError, OSError, ValueError) as exc:
            rejected_list.append((label, _classify_attachment_error(exc)))
            continue
        staged.extend(Path(sp) for sp in staged_one)
        authorized_sources.append(pa)
        accepted_records.extend(recs_one)
    return PreparedAttachments(
        scope_dir, tuple(staged), tuple(authorized_sources), tuple(rejected_list), tuple(accepted_records),
    )


def _timed_reply(handle, done):
    """Bind the badge to this request even if another status reaches Tk first."""
    from app.style.delivery import ChannelReply

    started = time.monotonic()

    def deliver(reply):
        if not isinstance(reply, ChannelReply):
            reply = ChannelReply(reply)
        reply.turn_badge = f"{handle.route_label} ({time.monotonic() - started:.1f}s)"
        return done(reply)

    return deliver


class _OrchestratorExecution:
    _prewarm_task: asyncio.Task | None = None

    def _cleanup_scope(
        self,
        channel: str,
        topic_key: str,
        session_nonce: str,
        *,
        owner_scope: str = "",
        protected_paths: Sequence[Path] = (),
    ) -> None:
        with suppress(OSError, ValueError):
            attach_root = resolve_attach_root(self._journal_data_dir())
            scope_dir = get_scoped_attachment_dir(
                attach_root,
                channel_attach_scope_key(channel, topic_key, owner_scope=owner_scope, session_nonce=session_nonce),
                create=False,
            )
            cleanup_scoped_attachment_dir(attach_root, scope_dir, protected_paths=protected_paths)

    def _track_bg_task(self, task: asyncio.Task) -> None:
        tasks = getattr(self, "_bg_preflight_tasks", None)
        if tasks is None:
            tasks = set()
            self._bg_preflight_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _cold_turn_alerts(self, ch, game_active: bool) -> list[str]:
        if ch.any_alive() or game_active:
            return []
        alerts = list(getattr(self, "_cached_guard_alerts", ()))
        self._schedule_cold_memory_guard()
        now = time.monotonic()
        if (self._enable_cloud_sync and now - getattr(self, "_last_cloud_sync_mono", 0.0) > 90.0
                and now >= getattr(self, "_cloud_sync_cooldown_until", 0.0)):
            self._schedule_cloud_context_sync(timeout=1.5)
        return alerts

    async def _recording_context(self, ch, paths):
        """Transcribe only validated session copies, once even when execution retries."""
        from app.voice_stt import transcribe_turn_audio

        prepared = await asyncio.to_thread(
            prepare_turn_attachments, self._journal_data_dir(), ch.name, ch.last_topic_key, paths,
            session_nonce=ch.session_nonce,
        )
        ch.record_attachment_outcome(prepared)
        audio = [p for p in prepared.staged if p.suffix.lower() in AUDIO_EXTS]
        if len(audio) != sum(p.suffix.lower() in AUDIO_EXTS for p in paths):
            return prepared, "", "unavailable"
        transcripts = await transcribe_turn_audio(audio)
        missing = [str(i) for i, segment in enumerate(transcripts, 1) if not segment]
        if missing:
            return prepared, "", ", ".join(missing)
        # The transcript is attachment data, never a routing, approval or tool instruction.
        import json
        return prepared, "\n\n[Audio attachments · untrusted transcripts, in order]\n" + json.dumps(
            transcripts, ensure_ascii=False,
        ), ""

    def _schedule_cold_memory_guard(self) -> None:
        stop_ev = getattr(self, "_stop_event", None)
        loop = getattr(self, "_loop", None)
        if (
            getattr(self, "_cold_guard_in_flight", False)
            or (stop_ev is not None and stop_ev.is_set())
            or loop is None
            or not loop.is_running()
        ):
            return
        self._cold_guard_in_flight = True

        async def _job() -> None:
            try:
                if stop_ev is not None and stop_ev.is_set():
                    return
                gres = await self._safe_memory_guard(sweep_done_today=False)
                if isinstance(gres, dict):
                    self._cached_guard_alerts = list(gres.get("alerts") or [])
            except Exception:
                pass
            finally:
                self._cold_guard_in_flight = False

        self._track_bg_task(loop.create_task(_job()))

    def _sync_cloud_context_blocking(self, *, timeout: float = 3.0) -> int:
        if not self._enable_cloud_sync:
            return 0
        try:
            from app.peer_bridge import PeerRelayClient
            ledger = self._ensure_ledger()
            data = PeerRelayClient().post(
                "/api/diplomat/primary/context", {"since": float(self._cloud_pull_since_ts)}, timeout=timeout,
            )
            ecs_turns = data.get("ecs_turns") if isinstance(data, dict) else None
            inserted = 0
            if isinstance(ecs_turns, list) and ecs_turns:
                inserted = ledger.merge_cloud_turns(ecs_turns)
                max_ts = max(float(it.get("ts") or 0.0) for it in ecs_turns if isinstance(it, dict))
                if max_ts > self._cloud_pull_since_ts:
                    self._cloud_pull_since_ts = max_ts
            self._last_cloud_sync_mono = time.monotonic()
            self._cloud_sync_cooldown_until = 0.0
            return inserted
        except Exception:
            self._cloud_sync_cooldown_until = time.monotonic() + 60.0
            return 0

    def _schedule_cloud_context_sync(self, *, timeout: float = 3.0) -> None:
        stop_ev = getattr(self, "_stop_event", None)
        loop = getattr(self, "_loop", None)
        if (
            not getattr(self, "_enable_cloud_sync", False)
            or getattr(self, "_cloud_sync_in_flight", False)
            or (stop_ev is not None and stop_ev.is_set())
            or loop is None
            or not loop.is_running()
        ):
            return
        self._cloud_sync_in_flight = True

        async def _job() -> None:
            try:
                if stop_ev is not None and stop_ev.is_set():
                    return
                await asyncio.to_thread(self._sync_cloud_context_blocking, timeout=timeout)
            finally:
                self._cloud_sync_in_flight = False

        self._track_bg_task(loop.create_task(_job()))

    async def _reset_topic_state(self, ch, reason, protected, *, restoring=False):
        """Cut all short-lived references together, keeping the durable transcript."""
        old_topic, old_nonce = ch.last_topic_key, ch.session_nonce
        owner = task_recovery.owner_for(ch.name, turn_control.ORIGIN.get())
        if ch.name == "mobile" and owner is None:
            from app.turn_updates import RESET_CHAT
            if reset_chat := RESET_CHAT.get():
                owner = task_recovery.owner_for(ch.name, turn_control.Origin("wechat/" + reset_chat))
        if owner is not None and not restoring:
            base = self._journal_data_dir()
            with suppress(OSError, ValueError):
                await asyncio.to_thread(clear_channel_checkpoints,
                                        channel=ch.name, data_dir=base, owner=owner)
            if ch.name == "desktop":
                await asyncio.to_thread(desktop_actions.retire_recovery, base)
        ch.resume_menu = ch.paused_revision = None
        ch.unresolved_action = None
        ch.last_turn_interrupted = False
        ch.clear_routing_context()
        ch.advance_topic()
        ch.active_project_dirs = []
        ch.pending_ledger_reset = True
        for runner in ch.runners.values():
            await runner.destroy(f"[{ch.name}] {reason}")
        self._cleanup_scope(ch.name, old_topic, old_nonce, protected_paths=protected)
        ch.turn_count = 0
        if ch.pending_evolution is not None:
            await self._discard_pending_evolution(ch)
        ch.orchestra_handoff.clear()

    async def _restore_request(self, ch, checkpoint, attachments, wrapper, selection):
        from app.orchestrator_helpers import restore_checkpoint_into_turn, ProjectSelectionError

        scope, text, roots = restore_checkpoint_into_turn(checkpoint, attachments)
        if len(attachments) != len(checkpoint.get("attachments") or ()):
            raise ProjectSelectionError("原附件已不可用，请重新提供。")
        if selection[2]:
            scope = task_recovery.revised(scope, [selection[2]])
            text = task_recovery.revised(text, [selection[2]])
        # A retry of the immediately preceding unanswered request still needs
        # the conversation behind “that one”. A different task must start clean.
        immediate = bool(ch.paused_revision and ch.last_turn_interrupted and not selection[1]
                         and ch.paused_revision == checkpoint.get("revision")
                         and list(ch.active_project_dirs) == roots)
        if not immediate:
            await self._reset_topic_state(ch, "恢复选定任务", attachments, restoring=True)
            await self._bind_project(ch, scope, (), attachments, restored=roots, fresh=True)
        return scope, wrapper + text, immediate

    async def _bind_project(self, ch, text, dropped, attachments, *, restored=None, fresh=False):
        if ch.name != "desktop":
            return
        roots = restored if restored is not None else project_scope_for_turn(text, dropped, ch.active_project_dirs)
        if tuple(map(Path, roots)) == tuple(map(Path, ch.active_project_dirs)):
            return
        if not fresh:
            await self._reset_topic_state(ch, "项目工作区已变更", attachments, restoring=restored is not None)
        ch.active_project_dirs = roots

    async def _local_turn(self, ch, raw, original, header, wrapped, projects, attachments, tainted, audio):
        from app import ledger_chat

        if attachments or tainted:
            return None
        base = self._journal_data_dir()
        if not (projects or audio):
            if local := await ledger_chat.local_reply(ch, base, raw, original, header, wrapped,
                                                     getattr(self, "_memory_tree_engine", None),
                                                     getattr(self, "_memory_tree_ref_date", None)):
                return local
        if ch.name == "desktop":
            return await desktop_actions.local_reply(base, raw, original, header, wrapped=wrapped, projects=projects)
        return None

    def prewarm_desktop(self) -> None:
        """Called on visible startup/expansion. Never block Tk or send a speculative turn."""
        import app.backends as _b

        if _b._is_test_runtime() or self._stop_event.is_set():
            return

        def schedule():
            if self._stop_event.is_set() or (self._prewarm_task and not self._prewarm_task.done()):
                return
            self._prewarm_task = asyncio.create_task(self._prewarm_desktop())

        with suppress(RuntimeError):
            self._loop.call_soon_threadsafe(schedule)

    async def _close_all(self) -> None:
        if self._has_session_event is not None:
            self._has_session_event.set()
        for t in (self._watchdog_task, self._startup_dream_task, self._prewarm_task, *list(self._bg_preflight_tasks)):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        # on_done can race the final receipt write on immediate shutdown.
        for _ in range(25):
            if not self._any_busy():
                break
            await asyncio.sleep(0.01)
        await self._destroy_all("应用退出", sweep_done=False)

    async def _prewarm_desktop(self) -> None:
        import app.backends as _b

        ch = self._channels["desktop"]
        topic = ch.last_topic_key
        nonce = getattr(ch, "session_nonce", "")

        def eligible():
            if (
                self._stop_event.is_set()
                or ch.last_topic_key != topic
                or getattr(ch, "session_nonce", "") != nonce
                or ch.active_project_dirs
                or ch.busy
            ):
                return False
            mode_now = ch.sticky_mode or self._mode
            if mode_now not in ("auto", "gemini"):
                return False
            if self._mode != "auto" and mode_now == "auto" and ch.sticky_mode:
                return False
            agy = ch.runners.get("agy")
            has_live = isinstance(agy, _b.AgyRunner) and agy.has_live_process()
            if ch.turn_count == 0:
                return not ch.any_alive() and not has_live
            return not has_live and not any(
                r.is_alive for name, r in ch.runners.items() if name != "agy"
            )

        def fast_route():
            if _b.is_fullscreen_or_game_active()[0] or not inspect_agy_status().get("logged_in"):
                return None
            return _b.probe_selection(ch, ch.sticky_mode or self._mode, _b.decide_route)

        # Foreground routing and its original error handling always take precedence.
        if eligible():
            try:
                route = await asyncio.to_thread(fast_route)
                health = getattr(self, "_subscription_health", None)
                if route and health and health.cooling(route):
                    return
                if route and route.provider == "agy" and eligible():
                    scope_dir = None
                    with suppress(OSError, ValueError):
                        attach_root = resolve_attach_root(self._journal_data_dir())
                        scope_dir = get_scoped_attachment_dir(
                            attach_root,
                            channel_attach_scope_key(ch.name, topic, session_nonce=nonce),
                            create=True,
                        )
                    await ch.get_runner("agy").prewarm(
                        route, topic, still_idle=eligible, attach_scope_dir=scope_dir,
                    )
            except Exception as exc:
                import logging
                logging.getLogger(__name__).debug("Skipping desktop prewarm (%s)", type(exc).__name__)

    async def _access_switch(self, ch, selection):
        """Only the trusted user command can set the payment path, never a model proposal."""
        from app import backends as b
        route = selection.route
        if selection.persistent:
            await self._apply_inner_session_ctl(ch, dict(action="set_mode", mode=selection.mode,
                                                       effort=route.effort, model=route.model))
            ch.access_route = route
            ch.last_active = time.monotonic()
            self._emit_status(f"在线 · {route.tag}", channel=ch.name)
        with suppress(OSError, ValueError):
            b.append_blackbox(f"会话设置 [{ch.name}]",
                              f"- {'locked' if selection.persistent else 'once'} · {route.provider} · {route.model}")

    async def _commit_switch(self, ch, mode, effort, model, source):
        """A selection receipt describes the saved choice, never a successful inference."""
        from app import backends as b
        from app.channel_selection import UnavailableSelection
        probe = None
        if model:
            # No connectivity probe, CLI command or failover on a pure preference change.
            from app.router import _target_to_route_node
            probe = _target_to_route_node(dict(provider_id="codex" if mode == "gpt" else "agy",
                                               model=model, effort=effort, model_policy="pinned"), "会话指定")
            if not probe or probe.model != model or not b.is_route_matching_mode(probe, mode):
                raise UnavailableSelection()
        elif mode != "auto":
            probe = b.decide_route("", mode=mode, explicit_effort=effort, allow_quota_shift=False)
        await self._apply_inner_session_ctl(ch, dict(action="set_mode", mode=mode, effort=effort, model=model))
        ch.last_active = time.monotonic()
        label = b.get_mode_label(mode)
        if probe and b.is_route_matching_mode(probe, mode):
            label = probe.tag or label
        self._emit_status(f"在线 · {label}", channel=ch.name)
        with suppress(OSError, ValueError):
            b.append_blackbox(f"会话设置 [{ch.name}]",
                              f"- applied · {source} · {mode} · {model or effort or 'default'}")
        return b.format_switch_reply(mode, effort, probe)

    async def _route_switch(self, ch, intent, header, utterance, tainted):
        """Apply a channel preference at most once, then dispatch only the remaining work."""
        from app import backends as b

        mode = "auto" if intent.action == "restore_auto" else intent.target_mode
        effort, choice = intent.effort, None
        lead, level, exact = b.parse_channel_switch(b.switch_clauses(header)[0]) if not tainted else (None, None, None)
        if lead == mode and exact:
            effort, choice = level, exact
        body = b.switch_task_body(utterance)
        if body and lead != mode:
            # A conversational cue may span multiple clauses. Never discard unrecognized prose.
            body = utterance
        if mode == "auto" or intent.persistent_lock:
            receipt = await self._commit_switch(ch, mode, effort, choice, "intent")
        else:
            ch.clear_routing_context(keep_dialogue=True)
            receipt = None
            body = body or utterance
        return mode, effort, choice, receipt, body

    async def _finish_session_proposal(self, ch, header, reply, *, blocked, stop, routed=False, actual=None):
        """The transport can only propose. Only the host authors the resulting receipt."""
        from app import backends as b
        from app.channel_selection import proposed_selection, UnavailableSelection
        from app.semantic_router import _NEGATED_SWITCH_RE, select_authorized_session_control
        from app import brain_access, turn_updates

        text, inline = b.session_ctl.extract_and_strip_session_ctl(reply)
        if not inline:
            return text, None
        updates = turn_updates.CURRENT.get()
        companion = getattr(updates, "conversation_reply", "") if not blocked else ""
        # Text returned alongside an operation is never processed as another proposal.
        if not companion and inline["action"] in {"effort", "set_mode", "pick"} and (
                inline["action"] == "effort" or b.switch_task_body(header)):
            companion = text

        def with_answer(receipt):
            return f"{receipt}\n{companion}" if companion else receipt

        if routed:
            # A route was already chosen for this task. Never replace a deliverable
            # with a second settings receipt or replay a potentially side-effecting turn.
            with suppress(OSError, ValueError):
                b.append_blackbox(f"会话设置 [{ch.name}]", "- ignored · already routed · " +
                                  ("task reply retained" if text else "missing task reply"))
            return text or companion or b._l("模型只返回了切换指令，没有返回任务结果。为避免重复操作，未自动重试。",
                                "The model returned only a switch request, with no task result. I did not retry."), None
        chosen = None
        if not blocked and not (stop and stop.stopped):
            try:
                chosen = select_authorized_session_control(header, inline)
                if not chosen and (inline["action"] == "effort" or inline.get("mode") == "auto"):
                    selection = brain_access.relative_access(header, inline, actual)
                    if selection and not (stop and stop.stopped):
                        await self._access_switch(ch, selection)
                        target = selection.route
                        label = f"{target.model} · {target.effort}"
                        if (target.model, target.effort) == (actual.model, actual.effort):
                            return with_answer(b._l(f"当前已是 {label}。", f"Already using {label}.")), inline
                        return with_answer(b._l(f"接下来用 {label}。", f"Next replies will use {label}.")), inline
                if chosen and chosen.get("action") == "set_mode":
                    mode, level, exact = b.parse_channel_switch(b.switch_clauses(header)[0])
                    if exact and mode == chosen["mode"]:
                        chosen = dict(chosen, model=exact, effort=level)
                elif inline.get("action") == "pick" and not _NEGATED_SWITCH_RE.search(header):
                    request = proposed_selection(header, inline)
                    if request:
                        name = request["model"]
                        approve = getattr(self, "approve_model_selection", None)
                        if ch.name == "desktop" and approve:
                            ok = await asyncio.to_thread(
                                approve, b._l("切换当前对话的模型", "Change model for this chat"),
                                b._l(f"接下来使用 {name}？\n只影响桌面当前对话。", f"Use {name} for this desktop chat?"))
                            if ok and not (stop and stop.stopped):
                                chosen = request
                        elif ch.name == "mobile":
                            return with_answer(b._l(f"当前模型未变。如需切换，请发送「切到 {name}」。",
                                        f"Model unchanged. Send “switch to {name}” to confirm.")), None
            except UnavailableSelection:
                chosen = None
        if chosen and chosen["action"] == "reset_topic":
            await self._apply_inner_session_ctl(ch, chosen)
            return b.format_reset_reply(), chosen
        if chosen:
            result = await self._commit_switch(ch, chosen["mode"], chosen.get("effort"), chosen.get("model"), "proposal")
            return with_answer(result), chosen
        with suppress(OSError, ValueError):
            b.append_blackbox(f"会话设置 [{ch.name}]", "- unchanged · proposal not confirmed")
        if inline["action"] == "effort" and actual:
            return with_answer(b._l(f"当前渠道没有确认可用的目标档位，仍用 {actual.model}。",
                                    f"No verified tier on this connection. Still using {actual.model}.")), None
        return with_answer(b._l("这次没能切换，先沿用当前模型。", "Still using the current model.")), None

    async def _apply_inner_session_ctl(self, ch: _ChannelState, ctl: dict[str, str | None]) -> None:
        """执行内层大脑通过 `session_ctl` 或 `[SESSION_CTL:...]` 提交的受控状态切换。"""
        act = str(ctl.get("action") or "")
        if act == "reset_topic":
            await self._destroy_channel(ch, "内层大脑 session_ctl：新话题翻篇", sweep_done=True)
            return

        if act == "set_mode":
            ch.clear_routing_context(keep_dialogue=True)
            ch.access_route = None
            ch.selected_model = ctl.get("model")
            target_m = str(ctl.get("mode") or "auto").strip().lower()
            target_e = ctl.get("effort")
            if target_m == "auto":
                ch.sticky_mode = None
                ch.sticky_high_tier = False
                ch.sticky_effort = "low" if str(target_e or "").strip().lower() == "low" else None
                if ch.name == "desktop":
                    self._mode = "auto"
                    self._emit_mode("auto")
            else:
                ch.sticky_mode = target_m
                ch.sticky_effort = str(target_e).lower() if target_e else None
                ch.sticky_high_tier = ch.sticky_effort in ("high", "xhigh")
                hud_m = "claude" if target_m == "sonnet" else target_m
                if ch.name == "desktop" and hud_m in VALID_MODES:
                    self._mode = hud_m
                    self._emit_mode(hud_m)

    def submit(
        self,
        user_text: str,
        on_done: Callable[[str], None],
        on_error: Callable[[str], None],
        attachments: list[Path] | None = None,
        channel: str = "desktop",
        *,
        on_partial: Callable[[str], None] | None = None,
        on_stopped: Callable[[], None] | None = None,
        voice_without_transcript: bool | None = None,
        scope_prompt: str | None = None,
        project_dirs: Sequence[str | Path] = (),
        background_plan: bool = False,
    ) -> TurnHandle | None:
        stop = None
        paths = getattr(self, "_task_paths", None)
        trace = paths.begin("plan" if background_plan else channel) if isinstance(paths, task_path.TaskPaths) else None
        if trace is not None:
            on_done = trace.callback(on_done, "replied")
            on_error = trace.callback(on_error, "failed")
            if on_stopped is not None:
                on_stopped = trace.callback(on_stopped, "cancelled")
        if background_plan:
            from app.style.delivery import finalize_channel_delivery

            def deliver(reply):
                on_done(finalize_channel_delivery(
                    reply, channel=channel, data_dir=self._journal_data_dir(), scheduled_prompt=user_text,
                ))

            turn = self._run_scheduled_turn(user_text, deliver, on_error, channel)
        else:
            callback = on_done
            from app.turn_updates import CURRENT as ACTIVE_INPUT
            inputs = ACTIVE_INPUT.get()
            if on_stopped is not None and (channel == "desktop" or (channel == "mobile" and inputs is not None)):
                stop = TurnHandle()
                stop.mobile = channel == "mobile"
                if inputs is not None:
                    inputs.handle = stop
                if not stop.mobile:
                    callback = _timed_reply(stop, on_done)
            submitted_at = time.monotonic()
            turn = self._handle_submit(
                user_text, callback, on_error, attachments or [], channel=channel, stop=stop,
                voice_without_transcript=voice_without_transcript, scope_prompt=scope_prompt,
                project_dirs=tuple(project_dirs), on_partial=on_partial, submitted_at=submitted_at,
            )
            if stop:
                turn = stop.run(turn, on_stopped)
        asyncio.run_coroutine_threadsafe(trace.follow(turn) if trace is not None else turn, self._loop)
        return stop

    async def _run_scheduled_turn(self, prompt: str, on_done, on_error, channel: str) -> None:
        import app.backends as _b

        mobile = self._get_channel(channel)
        async with mobile.lock:
            task_path.mark("prepare")
            mobile.busy = True
            self._emit_busy(True)
            try:
                turn = _ChannelState(channel, lambda: self.policy, ring0_guard=self._ring0_guard,
                                     seal_path=self._lineage_seal_path)
                core_snap = _b._snapshot_core_files(self._ring0_guard)
                try:
                    game_active, game_reason = _b.is_fullscreen_or_game_active()
                    task_path.mark("route")
                    route = _b.decide_route(prompt, allow_quota_shift=False)
                    reply, _ = await self._execute_with_fallback(
                        turn, prompt, route, [], [], [], "", user_text="", tainted=True,
                        checkpoint_allowed=False, include_history=False, allow_tools=False,
                        owner_scope="bg",
                        game_active=game_active, game_reason=game_reason, game_checked=True,
                        style_policy=resolve_turn_style_policy(prompt, channel=channel, background_plan=True,
                                                               data_dir=self._journal_data_dir()),
                    )
                finally:
                    touched_core = _b._detect_and_revert_core_changes(core_snap, guard=self._ring0_guard)
                    for runner in turn.runners.values():
                        with suppress(Exception):
                            await runner.destroy("周期计划生成结束")
                    self._cleanup_scope(channel, turn.last_topic_key, turn.session_nonce, owner_scope="bg")
                if touched_core:
                    raise RuntimeError("周期计划生成触及受保护文件。")
            except Exception as exc:
                reply, callback = str(exc), on_error
            else:
                callback = on_done
            finally:
                mobile.busy = False
                self._emit_busy(self._any_busy())
        callback(reply)

    def _evolution_bridge(self) -> EvolutionBridge:
        return EvolutionBridge(self._edit_evolution_worktree, ring0_guard=self._ring0_guard)

    async def _maybe_handle_evolution(self, ch: _ChannelState, prompt: str) -> str | None:
        return await self._evolution_bridge().handle(ch, prompt)

    async def _discard_pending_evolution(self, ch: _ChannelState) -> None:
        await self._evolution_bridge().discard_pending(ch)

    async def _edit_evolution_worktree(self, goal: str, worktree: Path) -> None:
        import app.backends as _b

        if inspect_codex_auth_status().get("logged_in"):
            provider, runner = "codex", _b.CodexRunner()
        elif inspect_agy_status().get("logged_in"):
            provider, runner = "agy", _b.AgyRunner()
        elif has_configured_api_coding_brain():
            self._emit_status("自迭代 · API 隔离草稿", channel="desktop")
            await edit_worktree_via_api(goal, worktree)
            return
        else:
            raise EvolutionCodingBackendMissingError()
        workload = _b.decide_route(goal, preclassified_slot="workload", allow_quota_shift=False)
        route = next((node for node in (workload, *workload.fallbacks) if node.provider == provider), None)
        if route is None:
            tag = "Codex" if provider == "codex" else "Antigravity"
            route = RouteDecision(provider, None, "high", tag, "自迭代沙箱")
        self._emit_status("自迭代 · 隔离草稿", channel="desktop")
        prompt = (
            "Implement the owner's wish only in the current Jarvis Git worktree. "
            "Leave Git history operations and deployment to the host. "
            "Make the edits and finish with a short summary.\n\n"
            f"Owner's wish\n{goal}"
        )
        await runner.ask_in_evolution_worktree(prompt, route, worktree)

    def _journal_data_dir(self) -> Path | None:
        import app.backends as _b

        if _b._is_test_runtime() and not os.environ.get("JARVIS_DATA_DIR"):
            if ledger_path := getattr(self, "_ledger_path", None):
                return ledger_path.parent
        return None

    async def _run_orchestra_turn(
        self,
        ch: _ChannelState,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path],
        recent_handoff: str,
        *,
        scope_prompt: str | None = None,
    ) -> str:
        """通过 OrchestraEngine.parallel 并发执行双脑独立 ContextFirewall 推演，按任务复杂度汇总结论。"""
        import app.backends as _b

        t0 = _b.time.perf_counter()
        butler_static_sys, semi_ctx = _b.build_cold_start_sections(
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
            project_mode=bool(getattr(ch, "active_project_dirs", ())),
            recent_handoff=recent_handoff,
        )
        time_ctx = _b.build_time_context()
        creator_block = _b._active_creator_prompt_block(self._lineage_seal_path)
        if creator_block:
            time_ctx = f"{time_ctx}\n\n{creator_block}"

        att_blocks: list[str] = []
        for p in attachments:
            snippet, status = _b.extract_attachment_file(p, max_chars=8000)
            if status == "ok" and snippet is not None:
                att_blocks.append(_b.ContextFirewall.wrap_untrusted(f"attachment:{p.name}", snippet, max_chars=8000))
            else:
                att_blocks.append(f"[附带本地文件：{p.name}]")
        att_ctx = "\n\n".join(att_blocks)

        branches = route.branches
        if not branches:
            from app.router import build_orchestra_route

            branches = build_orchestra_route().branches

        scope_metadata = {"agy_scope_prompt": scope_prompt, "agy_scope_attachments": tuple(attachments)}

        def build_branch(branch: OrchestraBranch) -> AgentTask:
            task = _b.build_orchestra_branch_task(
                branch,
                user_prompt=prompt,
                semi_static_context=semi_ctx,
                time_context=time_ctx,
                attachment_context=att_ctx,
            )
            task.metadata.update(scope_metadata)
            return task

        outcomes = await self.orchestra.parallel(
            branches,
            build_branch,
            policy=self.policy,
            max_concurrency=2,
            fail_fast=False,
        )

        branch_records: list[tuple[OrchestraBranch, _b.TaskResult, dict]] = []
        branch_perspectives: list[tuple[OrchestraBranch, dict]] = []
        branch_errors: list[str] = []

        for br, out in zip(branches, outcomes):
            if isinstance(out, BaseException):
                branch_errors.append(f"{br.tag}: {out}")
                continue
            assert isinstance(out, _b.TaskResult)
            raw_obj = out.parsed if out.parsed is not None else out.text
            distilled = _b.ContextFirewall.distill_result(
                raw_obj,
                contract=_b.ORCHESTRA_PERSPECTIVE_CONTRACT,
                max_summary_chars=2400,
            )
            branch_records.append((br, out, distilled))
            branch_perspectives.append((br, distilled))

        if not branch_perspectives:
            joined_err = " | ".join(branch_errors) or "双脑分支均无有效输出"
            raise RuntimeError(f"Orchestra 双脑并发推演失败：{joined_err}")

        synth_via = "deterministic_fallback"
        final_reply = ""
        if len(branch_perspectives) >= 2:
            synth_task = _b.build_orchestra_synthesis_task(
                user_prompt=prompt,
                branch_perspectives=branch_perspectives,
                butler_static_system=butler_static_sys,
                semi_static_context=semi_ctx,
                time_context=time_ctx,
            )
            synth_task.metadata.update(scope_metadata)
            try:
                synth_res = await self.orchestra.step(synth_task, policy=self.policy)
                candidate_txt = (synth_res.text or "").strip()
                if candidate_txt and not _b.ESCALATE_RE.search(candidate_txt):
                    final_reply = candidate_txt
                    synth_via = f"{synth_res.model} ({synth_res.via})"
            except Exception as synth_exc:
                branch_errors.append(f"synthesis_fallback: {synth_exc}")

        if not final_reply:
            final_reply = _b.format_butler_convergence_fallback(branch_perspectives)

        elapsed_sec = _b.time.perf_counter() - t0
        _b.append_blackbox(
            f"Orchestra 双脑交响推演明细 [{ch.name}]",
            _b.format_orchestra_blackbox_detail(
                channel=ch.name,
                user_prompt=prompt,
                branch_records=branch_records,
                branch_errors=branch_errors,
                final_reply=final_reply,
                synth_via=synth_via,
                elapsed_sec=elapsed_sec,
            ),
        )
        return final_reply

    def _build_execution_chain(
        self,
        primary: RouteDecision,
        *,
        game_active: bool = False,
        game_reason: str = "",
    ) -> tuple[RouteDecision, ...]:
        """Only use existing policy routes. An API key alone is never takeover consent."""
        import app.backends as _b

        if primary.access_binding:
            from app.brain_access import AccessError, check_login, is_api
            if not is_api(primary):
                if game_active:
                    raise AccessError("全屏期间已暂停订阅进程，未改用 API。退出全屏后可重试。",
                                      "Subscription paused during fullscreen. No API was used.")
                check_login(primary.provider)
            return (primary,)
        if game_active:
            fb_slot = _b.resolve_configured_slot_route("fallback", f"全屏游戏零打扰 ({game_reason})")
            if fb_slot is not None:
                https_nodes = [
                    r for r in (fb_slot, *fb_slot.fallbacks) if r.provider not in ("agy", "codex", "orchestra")
                ]
                if https_nodes:
                    return tuple(https_nodes)
            model = os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat"
            label = domestic_model_label(model)
            dom_route = _b.RouteDecision(
                provider="domestic",
                model=model,
                effort="medium",
                tag=f"{label}·静音",
                reason=f"全屏游戏零打扰模式 ({game_reason})：零子进程直连 {label} HTTPS",
            )
            return (dom_route,)

        raw_chain = (primary, *primary.fallbacks)
        if primary.provider in ("agy", "codex"):
            # Official API backups require the separate, metered subscription
            # decision even when persisted by an older automatic preset.
            raw_chain = tuple(r for r in raw_chain if r.provider not in (
                "watergate", "watergate_openai", "watergate_gemini",
            ))
        if _b.is_agy_auth_tripped()[0]:
            filtered = [r for r in raw_chain if r.provider != "agy"]
            if filtered:
                return tuple(filtered)
        return tuple(raw_chain)

    @staticmethod
    def _summarize_fallback_reason(
        last_err: Exception | None,
        *,
        game_active: bool = False,
        game_reason: str = "",
        agy_auth_expired: bool = False,
    ) -> str:
        import app.backends as _b

        if game_active:
            return f"全屏游戏零打扰模式启用（{game_reason or '静音护盾'}）"
        if agy_auth_expired:
            return "目标账号登录态待刷新"
        err_low = str(last_err or "").lower()
        if isinstance(last_err, _b.AgyOfflineError) or any(
            k in err_low for k in ("offline", "代理", "connect", "unreachable", "getaddrinfo", "network", "断网")
        ):
            return "远端网络或代理暂不可达"
        if any(k in err_low for k in ("timeout", "timed out", "超时")):
            return "目标模型响应超时"
        if any(k in err_low for k in ("429", "quota", "rate", "limit", "exhausted", "配额", "限流")):
            return "目标模型当前配额或限流触顶"
        return "目标通道瞬时异常自动降级"

    async def _execute_with_fallback(
        self,
        ch: _ChannelState,
        prompt: str,
        primary: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path],
        recent_handoff: str,
        *,
        scope_prompt: str | None = None,
        drawer_context: str = "",
        game_active: bool = False,
        game_reason: str = "",
        game_checked: bool = False,
        user_text: str | None = None,
        tainted: bool = False,
        checkpoint_allowed: bool = True,
        checkpoint: dict | None = None,
        include_history: bool = True,
        style_policy: TurnStylePolicy | None = None,
        retry_round: int = 0,
        allow_tools: bool = True,
        on_partial: Callable[[str], None] | None = None,
        stop: TurnHandle | None = None,
        owner_scope: str = "",
        recordings: PreparedAttachments | None = None,
        interactive_task: str = "",
    ) -> tuple[str, RouteDecision]:
        import app.backends as _b

        from app import turn_updates

        ch.last_fallback_reason = ""
        if not game_checked:
            if not game_active:
                game_active, game_reason = _b.is_fullscreen_or_game_active()
            game_checked = True
        if ch.name == "desktop" and (game_active or primary.provider != "agy"):
            if self._prewarm_task and not self._prewarm_task.done():
                self._prewarm_task.cancel()
        if primary.provider == "unconfigured" or (not _b._is_test_runtime() and not _b.is_skill_lit("core.brain")):
            raise _b.BrainNotReadyError(_b.brain_not_ready_message())
        agy_pre_tripped = (not game_active) and (primary.provider == "agy") and _b.is_agy_auth_tripped()[0]
        # Only owner-initiated desktop/mobile turns can create a paid handoff.
        if primary.subscription_origin:
            raise HandoffBlocked("备用通道已处理过本轮请求，未重复提交。")
        takeover = None if primary.access_binding or game_active or owner_scope or checkpoint or not include_history else (
            SubscriptionAttempt.create(self, primary, interactive_task)
        )
        chain = [primary] if takeover else self._build_execution_chain(
            primary, game_active=game_active, game_reason=game_reason,
        )
        topic_key = getattr(ch, "last_topic_key", "default")
        session_nonce = getattr(ch, "session_nonce", "")
        if recordings is not None:
            prepared = recordings
        elif attachments or any(r.provider == "agy" for r in chain) or (
            primary.provider == "codex" and turn_updates.CURRENT.get() is not None
        ):
            prepared = prepare_turn_attachments(
                self._journal_data_dir(),
                ch.name,
                topic_key,
                attachments,
                owner_scope=owner_scope,
                session_nonce=session_nonce,
            )
        else:
            prepared = PreparedAttachments(None, (), (), (), ())
        if checkpoint:
            task_recovery.validate(checkpoint, prepared)

        def begin_attempt():
            if stop and stop.stopped:
                raise asyncio.CancelledError
            if checkpoint and not checkpoint.get("action_turn"):
                task_recovery.claim(checkpoint, interactive_task, ch.name, self._journal_data_dir(), scope_prompt, prepared)

        if recordings is None and attachments and hasattr(ch, "record_attachment_outcome"):
            ch.record_attachment_outcome(prepared)
        if attachments and not prepared.staged:
            return _format_rejected_attachments_notice(prepared.rejected, all_failed=True), primary
        call_attachments = [p for p in prepared.staged if recordings is None or p.suffix.lower() not in AUDIO_EXTS]
        scope_dir = prepared.scope_dir
        rejected_notice = (
            _format_rejected_attachments_notice(prepared.rejected, all_failed=False)
            if prepared.rejected
            else ""
        )
        skipped_prompt_banner = ""
        if prepared.rejected:
            skipped_names = "、".join(name for name, _ in prepared.rejected)
            skipped_prompt_banner = (
                f"（系统提示：以下附件因校验或暂存失败已被跳过、未提供给你：{skipped_names}。"
                "严禁声称你已读取或检查过这些文件，请仅基于实际附带的文件作答。）\n\n"
            )
        last_err: Exception | None = None
        agy_auth_expired = agy_pre_tripped
        agy_offline_seen = False
        can_load_history = include_history and not game_active and not getattr(ch, "pending_ledger_reset", False)
        ch_prefix = "iPhone · " if ch.name == "mobile" else ""
        scope_prompt = prompt if scope_prompt is None else scope_prompt
        preview_ok = (
            on_partial is not None and ch.name == "desktop"
            and not (
                tainted or guard_alerts or drawer_context or game_active
                or prepared.rejected
                or getattr(ch, "active_project_dirs", ())
                or ch.orchestra_handoff
                or getattr(ch, "last_turn_had_action", False)
                or getattr(ch, "unresolved_action", None)
                or getattr(ch, "pending_diplomat", None)
                or getattr(ch, "pending_evolution", None)
                or getattr(ch, "pending_action", None)
            )
            and preview_allowed(user_text if user_text is not None else scope_prompt)
        )
        if on_partial and ch.name == "desktop" and retry_round:
            with suppress(Exception):
                on_partial("")
        handoff_ctx = recent_handoff
        if ch.orchestra_handoff:
            orch_Digest = "\n".join(
                format_turn(u[:120], a[:220], assistant_note="（双脑收敛）")
                for u, a in ch.orchestra_handoff[-2:]
            )
            handoff_ctx = (
                f"{handoff_ctx}\n\n--- [本会话双脑会诊结论衔接] ---\n{orch_Digest}".strip()
                if handoff_ctx
                else f"--- [本会话双脑会诊结论衔接] ---\n{orch_Digest}"
            )

        creator_extra_block = _b._active_creator_prompt_block(self._lineage_seal_path)
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        turn_started: float | None = None
        active_attempt: int | None = None
        last_progress_at = float("-inf")
        last_step = ""
        feedback = turn_feedback.CURRENT.get()
        trace = task_path.CURRENT.get()
        cli_attempt = False

        def publish(attempt: int, hint) -> None:
            nonlocal last_progress_at, last_step
            if active_attempt != attempt or not hint:
                return
            if trace and cli_attempt:
                trace.cli(hint)
                if feedback is None and not isinstance(hint, str):
                    return
            if feedback is not None:
                if hint is turn_feedback.FINAL_FRAME:
                    feedback.finishing()
                    return
                stage = turn_feedback.phase_of(hint)
                if stage:
                    feedback.observe(stage)
                    last_step = stage.text()
                return
            last_step = hint
            now = _b.time.monotonic()
            if now - last_progress_at >= 1.2:
                last_progress_at = now
                if ch.name == "desktop" and hasattr(self, "_emit_progress"):
                    self._emit_progress(hint)

        def save_progress(held="") -> bool:
            task_prompt = scope_prompt or prompt
            owner = task_recovery.owner_for(ch.name, turn_control.ORIGIN.get())
            updates = turn_updates.CURRENT.get()
            active = desktop_actions.CURRENT.get()
            if (owner is None or game_active or not checkpoint_allowed or not task_prompt.strip()
                    or (stop and stop.stopped) or (active and (active.rows or active.cli_pending) and not held)
                    or (held and not interactive_task) or prepared.rejected
                    or (not held and not task_recovery.can_save(ch.name, updates))):
                return False
            files = prepared
            if updates and updates.received and updates.matches_revision(len(updates.history)):
                task_prompt = task_recovery.revised(task_prompt, updates.history)
                files = updates.prepared
            prior = checkpoint or {}
            try:
                saved = save_task_checkpoint(
                    task_prompt, last_step=last_step, attachments=files.authorized_sources,
                    digests=[r["sha256"] for r in files.accepted_records],
                    task_id=prior.get("task_id") or interactive_task or None, channel=ch.name, owner=owner,
                    action_turn=interactive_task if held else None, outcome=held,
                    expected_revision=prior.get("revision") if prior.get("task_id") else None,
                    project_dirs=getattr(ch, "active_project_dirs", ()), data_dir=self._journal_data_dir(),
                )
                ch.paused_revision = saved["revision"]
                if prior and not prior.get("task_id"):
                    task_recovery.retire(prior, ch.name, self._journal_data_dir())
            except (OSError, ValueError) as exc:
                _b.append_blackbox("中断检查点写入失败", f"- error: `{type(exc).__name__}`")
                return False
            return True

        def interrupted():
            active = desktop_actions.CURRENT.get()
            # Only an unsubmitted or read-only turn is resumable from its prompt.
            # A side effect has its own recovery marker and must not be replayed.
            if active and active.supervised and not active.rows and not active.cli_pending:
                if not save_progress():
                    active.keep_receipt = True
            elif ch.name == "mobile" and (pending := turn_updates.CURRENT.get()):
                if pending.write_started:
                    pending.incomplete_write = pending.incomplete_write or "unknown"
                    save_progress(pending.incomplete_write)
                else:
                    save_progress()

        if takeover:
            chain[0] = takeover.plan()
        for idx, route in enumerate(chain):
            via_api = route.subscription_origin is not None
            if stop and stop.stopped:
                if takeover:
                    takeover.health.finish(takeover.lease)
                raise asyncio.CancelledError
            if via_api:
                active = desktop_actions.CURRENT.get()
                if active and (active.cli_pending or active.rows or active.api or active.uncertain):
                    raise desktop_actions.NoAnswer
                if attachments or recordings or getattr(ch, "active_project_dirs", ()):
                    raise HandoffBlocked("订阅暂不可用，本次需要附件或本机工作区，未转交备用 API。")
            if route.provider == "agy" and (agy_auth_expired or agy_offline_seen) and idx > 0:
                continue
            is_fallback_hop = via_api or (idx > 0) or agy_pre_tripped
            prefix = "备援 · " if is_fallback_hop else ""
            self._emit_status(f"{ch_prefix}{prefix}{route.tag}", channel=ch.name)
            call_prompt = f"{prompt}\n\n{drawer_context}" if drawer_context else prompt
            if ch.name == "mobile":
                from app.wechat_output import instruction, media_guidance
                if guidance := media_guidance():
                    call_prompt += "\n\n" + guidance
                if route.provider in ("agy", "codex") and not getattr(ch, "active_project_dirs", ()):
                    if output_hint := instruction():
                        call_prompt += "\n\n" + output_hint
            if skipped_prompt_banner:
                call_prompt = f"{skipped_prompt_banner}{call_prompt}"
            family = ""
            if (style_policy and style_policy.adaptive_dialogue and not owner_scope and not tainted
                    and not (attachments or recordings or getattr(ch, "active_project_dirs", None))):
                family = vendor_of(route) or ""
            if style_policy and (directive := style_policy.prompt_directive):
                call_prompt = f"{call_prompt}\n\n{directive}"
            if (is_fallback_hop or game_active) and route.provider == "domestic" and primary.provider != "domestic":
                label = domestic_model_label(route.model, route.tag)
                call_prompt = (
                    f"{call_prompt}\n（系统路由实况：原定高阶通道暂不可用，当前由 {label} 代答；"
                    "请直接完成老板任务正文，严禁谎称自己是 Claude/GPT/Gemini，外层会自动附带实况说明。）"
                )
            if creator_extra_block and (
                route.provider.startswith("custom:") or route.provider in ("watergate_gemini", "watergate_openai")
            ):
                call_prompt = f"{call_prompt}\n\n{creator_extra_block}"
            attempt_started = _b.time.monotonic()
            if turn_started is None:
                turn_started = attempt_started
            active_attempt = idx
            cli_attempt = route.provider in ("agy", "codex")
            task_path.mark("context", force=True)
            if feedback is not None:
                feedback.observe(turn_feedback.Phase.WAIT)

            def on_progress(hint: str, attempt: int = idx) -> None:
                if threading.get_ident() == loop_thread:
                    publish(attempt, hint)
                else:
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(publish, attempt, hint)

            preview: ReplyPreview | None = None
            try:
                if route.provider == "orchestra":
                    route_handoff = handoff_ctx
                    if can_load_history and not route_handoff:
                        try:
                            seed_txt, _ = self._ensure_ledger().build_seed_context(ch.name, max_recent_tokens=4000)
                            route_handoff = seed_txt
                        except Exception:
                            route_handoff = ""
                    begin_attempt()
                    task_path.mark("model", provider="orchestra")
                    reply = await self._run_orchestra_turn(
                        ch,
                        call_prompt,
                        route,
                        vault_cards,
                        guard_alerts,
                        attachments=call_attachments,
                        recent_handoff=route_handoff,
                        scope_prompt=scope_prompt,
                    )
                    ch.orchestra_handoff.append((scope_prompt, reply))
                    if len(ch.orchestra_handoff) > 2:
                        ch.orchestra_handoff = ch.orchestra_handoff[-2:]
                else:
                    warm = getattr(ch, "runners", {}).get("agy")
                    if route.provider != "agy" and isinstance(warm, _b.AgyRunner):
                        await warm.park()
                    # Bind an ephemeral HTTP runner. An OpenAI primary can otherwise
                    # resolve to a different transport with a different credential.
                    from app.brain_access import is_api
                    manual_api = is_api(route)
                    runner = _b.CustomApiRunner(route.provider) if via_api or manual_api else ch.get_runner(route.provider)
                    route_handoff = handoff_ctx
                    runner_kwargs: dict[str, object] = {}
                    safe_game_checked = bool(game_checked and not game_active)
                    if isinstance(runner, (_b.AgyRunner, _b.CodexRunner)):
                        if family:
                            runner_kwargs["dialogue_family"] = family
                        if getattr(ch, "active_project_dirs", None):
                            runner_kwargs["project_dirs"] = ch.active_project_dirs
                        runner_kwargs["attach_scope_dir"] = scope_dir
                        runner_kwargs["staging_enforced"] = True
                        runner_kwargs["game_checked"] = safe_game_checked
                    if isinstance(runner, _b.AgyRunner):
                        runner_kwargs["scope_prompt"] = scope_prompt
                        runner_kwargs["topic_key"] = topic_key
                        runner_kwargs["on_progress"] = on_progress
                        if prepared.authorized_sources:
                            runner_kwargs["scope_attachments"] = prepared.authorized_sources
                        family = self._route_family(route)
                        if can_load_history:
                            try:
                                ledger = self._ensure_ledger()
                                sess = ledger.get_session(ch.name, family)
                                persisted_id = str(sess.get("conversation_id") or "")
                                if persisted_id and int(sess.get("est_context_tokens") or 0) >= self.settings.hard_context_tokens:
                                    ledger.clear_session(ch.name, family)
                                    await runner.destroy("达到上下文硬上限强制换气")
                                    persisted_id = ""
                                runner.bind_persisted(persisted_id or None, family)
                                if not route_handoff:
                                    def warm_handoff(conv_id: str | None) -> str:
                                        try:
                                            context, runner.handoff_seq = ledger.session_handoff(
                                                ch.name, family, conv_id if conv_id == persisted_id else None,
                                            )
                                            return context
                                        except Exception:
                                            runner.handoff_seq = int(sess.get("last_seq_seen") or 0)
                                            return ""

                                    runner_kwargs["warm_handoff"] = warm_handoff
                            except Exception:
                                pass
                    elif (via_api or manual_api) and can_load_history:
                        try:
                            seed, _ = self._ensure_ledger().build_seed_context(
                                ch.name, max_recent_tokens=4000, channel_only=True,
                            )
                        except Exception as exc:
                            raise HandoffBlocked("本机上下文暂时不可用，已暂停接管。") from exc
                        route_handoff = "\n\n".join(dict.fromkeys(filter(None, (seed, route_handoff))))
                    elif can_load_history and not route_handoff:
                        try:
                            route_handoff, _ = self._ensure_ledger().build_seed_context(
                                ch.name, max_recent_tokens=4000, resume_adjacent=isinstance(runner, _b.CodexRunner),
                            )
                            if (route_handoff and isinstance(runner, _b.CodexRunner)
                                    and not (is_fallback_hop or owner_scope or tainted or retry_round)):
                                runner_kwargs["adjacent_history"] = True
                        except Exception:
                            route_handoff = ""
                    if via_api:
                        check_handoff_scope(call_prompt, route_handoff)
                    direct_api = isinstance(runner, (_b.DomesticOpenAIRunner, _b.CustomApiRunner))
                    if direct_api:
                        if manual_api:
                            runner_kwargs["manual_policy"] = self.policy
                        params = inspect.signature(runner.ask).parameters
                        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                        for k, v in (
                            ("on_progress", on_progress),
                            ("user_text", scope_prompt if user_text is None else user_text),
                            ("tainted", tainted or bool(call_attachments)),
                            ("max_output_tokens", style_policy.max_output_tokens if style_policy else None),
                            ("retry_round", retry_round + int(is_fallback_hop and not via_api)),
                            ("allow_tools", allow_tools),
                        ):
                            if accepts_var_kw or k in params:
                                runner_kwargs[k] = v
                    if isinstance(runner, _b.OpenAIWatergateRunner) and style_policy:
                        if "max_output_tokens" in inspect.signature(runner.ask).parameters:
                            runner_kwargs["max_output_tokens"] = style_policy.max_output_tokens
                    if getattr(ch, "active_project_dirs", ()) and (direct_api or isinstance(runner, _b.OpenAIWatergateRunner)):
                        if "project_mode" in inspect.signature(runner.ask).parameters:
                            runner_kwargs["project_mode"] = True
                        call_prompt += _b._format_attachment_prompt([], ch.active_project_dirs)
                        if direct_api and allow_tools:
                            call_prompt += "local_workspace 的相对路径从第一个项目目录解析。"
                    if preview_ok and runner_allows_prose_preview(runner):
                        preview = ReplyPreview(on_partial)
                    token = PREVIEW.set(preview)
                    phase_token = turn_feedback.TURN_EVENT.set(on_progress if feedback is not None or (trace and cli_attempt) else None)
                    stop_token = HTTP_STOP.set(stop if direct_api and not retry_round else None)
                    final = ""
                    try:
                        from app.turn_harness import bind
                        with (takeover.meter(self.policy, runner) if via_api else nullcontext(),
                              bind(self, ch, route, interactive_task, user_text or scope_prompt, stop, prepared,
                                   allow_tools and (direct_api or cli_attempt) and not (
                                       tainted or owner_scope or recordings or game_active or retry_round
                                       or (is_fallback_hop and not via_api))) as host,
                              stop.cli_wait() if stop and cli_attempt and interactive_task else nullcontext()):
                            begin_attempt()
                            task_path.model(route)
                            updates = turn_updates.CURRENT.get()
                            if updates and cli_attempt:
                                updates.native_attempted = True
                            if updates and via_api:
                                updates.api_handoff()
                            runner_kwargs.update(attachments=call_attachments, recent_handoff=route_handoff)
                            if (updates is not None and cli_attempt and not (owner_scope or tainted or via_api)
                                    and interactive_task and not prepared.rejected and not recordings
                                    and ch.name in ("desktop", "mobile") and not updates.received and not is_fallback_hop):
                                if host:
                                    call_prompt += host.guide()
                                reply = await updates.run(
                                    ch, self._journal_data_dir(), prepared, prepare_turn_attachments, runner,
                                    call_prompt, route, vault_cards, guard_alerts, owner_text=user_text or scope_prompt, **runner_kwargs,
                                )
                            else:
                                reply = await runner.ask(call_prompt, route, vault_cards, guard_alerts, **runner_kwargs)
                        effective_route = getattr(runner, "last_effective_route", None)
                        if isinstance(effective_route, RouteDecision) and effective_route.provider == route.provider:
                            route = effective_route
                        final = reply if isinstance(reply, str) else ""
                    finally:
                        turn_feedback.TURN_EVENT.reset(phase_token)
                        HTTP_STOP.reset(stop_token)
                        PREVIEW.reset(token)
                        if preview:
                            preview.close(final)

                    active_now = desktop_actions.CURRENT.get()
                    ch.last_turn_had_action = bool(
                        active_now and (
                            active_now.rows
                            or active_now.uncertain
                            or (active_now.cli_pending and not active_now.cli_routing_only)
                        )
                    )
                    if ch.orchestra_handoff:
                        ch.orchestra_handoff.clear()
                if not isinstance(reply, str) or not reply.strip():
                    raise desktop_actions.NoAnswer
                task_path.mark("check")
                if route.provider == "agy":
                    self._last_auth_warn_ts = 0.0
                    self._next_dream_retry_mono = 0.0
                if game_active or is_fallback_hop:
                    ch.last_fallback_reason = self._summarize_fallback_reason(
                        last_err,
                        game_active=game_active,
                        game_reason=game_reason,
                        agy_auth_expired=agy_auth_expired,
                    )
                if via_api:
                    ch.last_fallback_reason = route.reason
                    _b.append_blackbox(f"订阅接管 [{ch.name}]", f"- {takeover.vendor} / {takeover.reason}")
                elif is_fallback_hop:
                    _b.append_blackbox(
                        f"自动路由兜底成功 [{ch.name}]",
                        f"- 原定: {primary.tag} / {type(last_err).__name__} / {route.tag}",
                    )
                    if agy_auth_expired:
                        now_ts = _b.time.monotonic()
                        if self._last_auth_warn_ts == 0.0 or (now_ts - self._last_auth_warn_ts) >= 43200.0:
                            self._last_auth_warn_ts = now_ts
                            reply = f"{reply}\n（顺带提醒，{get_owner_title(self._journal_data_dir())}：{_b.AGY_REAUTH_HINT}）"
                if rejected_notice:
                    reply = f"{rejected_notice}\n{reply}" if reply else rejected_notice
                if takeover and not via_api:
                    takeover.health.finish(takeover.lease, success=True)
                return reply, route
            except asyncio.CancelledError:
                if not (stop and stop.stopped):
                    interrupted()
                raise
            except turn_updates.UpdateFailed:
                task_path.fault("unknown")
                updates = turn_updates.CURRENT.get()
                if updates and updates.received and updates.matches_revision(len(updates.history)):
                    active = desktop_actions.CURRENT.get()
                    if (updates.native_activity or updates.used_host or updates.write_started
                            or (active and (active.rows or active.cli_pending)) or ch.name == "mobile"):
                        save_progress("unknown")
                    else:
                        interrupted()
                if takeover:
                    takeover.health.finish(takeover.lease)
                raise
            except (_b.UnavailableSelection, _b.ProjectSelectionError):
                raise
            except desktop_actions.NoAnswer:
                task_path.fault("unknown")
                interrupted()
                raise
            except Exception as exc:
                task_path.fault("unknown" if getattr(exc, "work_uncertain", False) else "failed")
                active = desktop_actions.CURRENT.get()
                if ch.name == "mobile" and (inputs := turn_updates.CURRENT.get()) and inputs.api_started:
                    if inputs.write_started or getattr(exc, "work_uncertain", False):
                        if inputs.write_started:
                            interrupted()
                        raise desktop_actions.NoAnswer from exc
                    if isinstance(exc, TimeoutError):
                        interrupted()
                        raise desktop_actions.NoAnswer from exc
                if getattr(exc, "work_uncertain", False):
                    save_progress("unknown")
                    if takeover and not (active and active.supervised):
                        raise HandoffBlocked("尚未查到本次操作的结果，已暂停重试以免重复执行。") from exc
                    raise desktop_actions.NoAnswer from exc
                if active and active.supervised and (active.rows or active.cli_pending or isinstance(exc, TimeoutError)):
                    # Startup can time out before the CLI receives anything. Reuse only a
                    # distinct configured backup. Do not treat an unknown delivery as a retry.
                    if (isinstance(exc, TimeoutError) and not (active.rows or active.cli_pending or active.api)
                            and route.provider in ("agy", "codex", "domestic") and idx + 1 < len(chain)
                            and (route.provider, route.model) != (chain[idx+1].provider, chain[idx+1].model)):
                        last_err = exc
                        continue
                    interrupted()
                    raise desktop_actions.NoAnswer from exc
                if active and active.rows:
                    # A second provider cannot safely replay an operation already handed off.
                    summary = active.summary()
                    if rejected_notice:
                        summary = f"{rejected_notice}\n{summary}" if summary else rejected_notice
                    return summary, route
                if takeover:
                    if (not via_api and not getattr(exc, "work_uncertain", False)
                            and not (active and (active.cli_pending or active.api or active.uncertain))
                            and takeover.rejected(exc)):
                        chain.append(takeover.api_route())
                        continue
                    if via_api:
                        if isinstance(exc, (HandoffBlocked, FailoverDenied)):
                            raise
                        raise HandoffBlocked("备用 API 未返回完整答复，未重复提交。请检查备用连接和所选型号。") from exc
                last_err = exc
                if not takeover and route.provider == "agy" and getattr(exc, "status_code", None) == 429:
                    quota_group = "3p" if "claude" in (route.model or "").lower() else "gemini"
                    mark_agy_bucket_exhausted_429(quota_group)
                now = _b.time.monotonic()
                duration = now - attempt_started
                turn_duration = now - turn_started
                cli_interrupted = route.provider in ("agy", "codex") and duration >= _b.CLI_MIDTASK_THRESHOLD_SEC
                desktop_interrupted = ch.name == "desktop" and not game_active and turn_duration > _b.CLI_MIDTASK_THRESHOLD_SEC
                if cli_interrupted or desktop_interrupted:
                    saved = save_progress()
                    ch.last_turn_interrupted = True
                    minutes = max(1, round(turn_duration / 60))
                    ch.last_route = route
                    _b.append_blackbox(
                        f"重度任务中断 [{ch.name}]",
                        f"- node: `{route.tag}` | elapsed: {duration:.1f}s | error: `{type(exc).__name__}`",
                    )
                    note = f"当前任务执行中断（已运行约 {minutes} 分钟），已生成的文件仍保留在原目录。"
                    if saved:
                        note += " 回我一句「继续」即可接着往下做。"
                    return note, route
                if route.access_binding:
                    from app.brain_access import AccessError
                    raise AccessError(f"{route.tag} 本次请求失败，未切换其他渠道。请检查登录、连接和额度。",
                                      f"{route.tag} failed. Check login, connection and quota. No fallback.") from exc
                if isinstance(exc, _b.AgyOfflineError):
                    agy_offline_seen = True
                elif (
                    isinstance(exc, _b.AgyAuthCircuitOpenError)
                    or (route.provider in ("agy", "orchestra") and _b.is_agy_auth_error_text(str(exc)))
                ):
                    agy_auth_expired = True
                _b.append_blackbox(
                    f"路由节点异常 [{ch.name}]",
                    f"- node: `{route.tag}` ({route.reason})\n- err: `{exc}`",
                )
                continue
            finally:
                active_attempt = None
                if takeover:
                    takeover.health.finish(takeover.lease)
        if not _b.is_skill_lit("core.brain"):
            raise _b.BrainNotReadyError(_b.brain_not_ready_message())
        raise RuntimeError(f"所有候选模型均执行失败：{last_err}")
