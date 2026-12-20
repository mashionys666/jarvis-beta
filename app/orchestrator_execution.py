"""推理执行链、交响推演与自动降级。"""

from __future__ import annotations

import asyncio
import inspect
import os
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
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
from app.orchestrator_helpers import _ChannelState, channel_attach_scope_key
from app.cli_stream import PREVIEW, ReplyPreview, preview_allowed
from app.api_tool_loop import HTTP_STOP, TurnHandle
from app.router import OrchestraBranch, RouteDecision, domestic_model_label
from app.self_evolve_bridge import EvolutionBridge, EvolutionCodingBackendMissingError
from app.transcript import format_turn
from app.style.policy import TurnStylePolicy, resolve_turn_style_policy
from core.agy_quota import mark_agy_bucket_exhausted_429
from core.identity import get_owner_title
from core.orchestra import AgentTask
from core.task_journal import save_task_checkpoint
from app import desktop_actions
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
        done(reply)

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
            mode_now = ch.sticky_mode or self._mode
            if mode_now == "gemini":
                sticky_eff = ch.sticky_effort or ("high" if ch.sticky_high_tier else None)
                return _b.decide_route(
                    "", mode="gemini",
                    force_deep=bool(ch.sticky_high_tier or sticky_eff in ("high", "xhigh")),
                    explicit_effort=sticky_eff, allow_quota_shift=False,
                )
            return _b.decide_route("", mode="auto", preclassified_slot="fast", allow_quota_shift=False)

        # Foreground routing and its original error handling always take precedence.
        if eligible():
            try:
                route = await asyncio.to_thread(fast_route)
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

    async def _apply_inner_session_ctl(self, ch: _ChannelState, ctl: dict[str, str | None]) -> None:
        """执行内层大脑通过 `session_ctl` 或 `[SESSION_CTL:...]` 提交的受控状态切换。"""
        act = str(ctl.get("action") or "")
        if act == "reset_topic":
            await self._destroy_channel(ch, "内层大脑 session_ctl：新话题翻篇", sweep_done=True)
            return

        if act == "set_mode":
            ch.clear_routing_context()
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
        if background_plan:
            from app.style.delivery import finalize_channel_delivery

            def deliver(reply):
                on_done(finalize_channel_delivery(
                    reply, channel=channel, data_dir=self._journal_data_dir(), scheduled_prompt=user_text,
                ))

            turn = self._run_scheduled_turn(user_text, deliver, on_error, channel)
        else:
            callback = on_done
            if channel == "desktop" and on_stopped is not None:
                stop = TurnHandle()
                callback = _timed_reply(stop, on_done)
            submitted_at = time.monotonic()
            turn = self._handle_submit(
                user_text, callback, on_error, attachments or [], channel=channel, stop=stop,
                voice_without_transcript=voice_without_transcript, scope_prompt=scope_prompt,
                project_dirs=tuple(project_dirs), on_partial=on_partial, submitted_at=submitted_at,
            )
            if stop:
                turn = stop.run(turn, on_stopped)
        asyncio.run_coroutine_threadsafe(turn, self._loop)
        return stop

    async def _run_scheduled_turn(self, prompt: str, on_done, on_error, channel: str) -> None:
        import app.backends as _b

        mobile = self._get_channel(channel)
        async with mobile.lock:
            mobile.busy = True
            self._emit_busy(True)
            try:
                turn = _ChannelState(channel, lambda: self.policy, ring0_guard=self._ring0_guard,
                                     seal_path=self._lineage_seal_path)
                core_snap = _b._snapshot_core_files(self._ring0_guard)
                try:
                    game_active, game_reason = _b.is_fullscreen_or_game_active()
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
        """通过 OrchestraEngine.parallel 并发执行双脑独立 ContextFirewall 推演并收敛为 3~5 行管家拍板结论。"""
        import app.backends as _b

        t0 = _b.time.perf_counter()
        butler_static_sys, semi_ctx = _b.build_cold_start_sections(
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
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
        """组装『1. 订阅 OAuth 主力优先 -> 2. OpenAI $40 API 水闸顶班 -> 3. 国内 DeepSeek 断网兜底』执行链。

        全屏游戏静音护盾开启时：100% 剥离本地 CLI 子进程（agy / codex），强制走纯进程内 HTTPS（DeepSeek / ApiWatergate）。
        """
        import app.backends as _b

        wg = getattr(self.policy, "watergate", None)
        can_use_oai_api = wg is not None and wg.checkout_api_key_for_cli("openai") is not None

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
            if can_use_oai_api:
                is_deep = primary.effort in ("high", "xhigh")
                wg_model = "gpt-6.2-astra" if is_deep else "gpt-6.2-sol"
                wg_route = _b.RouteDecision(
                    provider="watergate",
                    model=wg_model,
                    effort=primary.effort,
                    tag="API·静音",
                    reason=f"全屏游戏零打扰备援 ({game_reason})：{wg_model}",
                )
                return (dom_route, wg_route)
            return (dom_route,)

        raw_chain = list((primary, *primary.fallbacks))
        if primary.provider == "domestic":
            return tuple(raw_chain)

        if can_use_oai_api and not any(r.provider == "watergate" for r in raw_chain):
            codex_idx = next((i for i, r in enumerate(raw_chain) if r.provider == "codex"), None)
            if codex_idx is not None:
                ref = raw_chain[codex_idx]
                wg_model = ref.model or ("gpt-6.2-astra" if ref.effort in ("high", "xhigh") else "gpt-6.2-sol")
                wg_effort = ref.effort
                insert_at = codex_idx + 1
            else:
                is_deep = primary.effort in ("high", "xhigh")
                wg_model = "gpt-6.2-astra" if is_deep else "gpt-6.2-sol"
                wg_effort = primary.effort
                dom_idx = next((i for i, r in enumerate(raw_chain) if r.provider == "domestic"), None)
                insert_at = dom_idx if dom_idx is not None else len(raw_chain)

            wg_tag = "API·Astra" if "astra" in wg_model.lower() else "API·Sol"
            wg_route = _b.RouteDecision(
                provider="watergate",
                model=wg_model,
                effort=wg_effort,
                reason=f"订阅配额耗尽自动切 OpenAI 赠金 API 顶班：{wg_model}",
                tag=wg_tag,
            )
            raw_chain.insert(insert_at, wg_route)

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
        include_history: bool = True,
        style_policy: TurnStylePolicy | None = None,
        retry_round: int = 0,
        allow_tools: bool = True,
        on_partial: Callable[[str], None] | None = None,
        stop: TurnHandle | None = None,
        owner_scope: str = "",
        recordings: PreparedAttachments | None = None,
    ) -> tuple[str, RouteDecision]:
        import app.backends as _b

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
        chain = self._build_execution_chain(primary, game_active=game_active, game_reason=game_reason)
        topic_key = getattr(ch, "last_topic_key", "default")
        session_nonce = getattr(ch, "session_nonce", "")
        if recordings is not None:
            prepared = recordings
        elif attachments or any(r.provider == "agy" for r in chain):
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

        def publish(attempt: int, hint: str) -> None:
            nonlocal last_progress_at, last_step
            if active_attempt != attempt or not hint:
                return
            last_step = hint
            now = _b.time.monotonic()
            if now - last_progress_at >= 1.2:
                last_progress_at = now
                if ch.name == "desktop" and hasattr(self, "_emit_progress"):
                    self._emit_progress(hint)

        def save_progress() -> bool:
            task_prompt = scope_prompt or prompt
            if ch.name != "desktop" or game_active or not checkpoint_allowed or not task_prompt.strip():
                return False
            try:
                active = desktop_actions.CURRENT.get()
                save_task_checkpoint(
                    task_prompt, last_step=last_step, attachments=list(prepared.authorized_sources),
                    action_turn=active.key if active and active.rows else None,
                    project_dirs=getattr(ch, "active_project_dirs", ()), data_dir=self._journal_data_dir(),
                )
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

        for idx, route in enumerate(chain):
            if route.provider == "agy" and (agy_auth_expired or agy_offline_seen) and idx > 0:
                continue
            is_fallback_hop = (idx > 0) or agy_pre_tripped
            prefix = "备援 · " if is_fallback_hop else ""
            self._emit_status(f"{ch_prefix}{prefix}{route.tag}", channel=ch.name)
            call_prompt = f"{prompt}\n\n{drawer_context}" if drawer_context else prompt
            if skipped_prompt_banner:
                call_prompt = f"{skipped_prompt_banner}{call_prompt}"
            if style_policy and style_policy.prompt_directive:
                call_prompt = f"{call_prompt}\n\n{style_policy.prompt_directive}"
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
                    runner = ch.get_runner(route.provider)
                    route_handoff = handoff_ctx
                    runner_kwargs: dict[str, object] = {}
                    safe_game_checked = bool(game_checked and not game_active)
                    if isinstance(runner, (_b.AgyRunner, _b.CodexRunner)):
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
                                            if conv_id and conv_id == persisted_id:
                                                context, _ = ledger.build_delta_context(
                                                    ch.name, family, current_session_ref=conv_id, max_tokens=4000,
                                                )
                                            else:
                                                context, _ = ledger.build_seed_context(ch.name, max_recent_tokens=4000)
                                            return context
                                        except Exception:
                                            return ""

                                    runner_kwargs["warm_handoff"] = warm_handoff
                            except Exception:
                                pass
                    elif can_load_history and not route_handoff:
                        try:
                            route_handoff, _ = self._ensure_ledger().build_seed_context(ch.name, max_recent_tokens=4000)
                        except Exception:
                            route_handoff = ""
                    direct_api = isinstance(runner, (_b.DomesticOpenAIRunner, _b.CustomApiRunner))
                    if direct_api:
                        params = inspect.signature(runner.ask).parameters
                        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                        for k, v in (
                            ("on_progress", on_progress),
                            ("user_text", scope_prompt if user_text is None else user_text),
                            ("tainted", tainted or bool(call_attachments)),
                            ("max_output_tokens", style_policy.max_output_tokens if style_policy else None),
                            ("retry_round", retry_round + int(is_fallback_hop)),
                            ("allow_tools", allow_tools),
                        ):
                            if accepts_var_kw or k in params:
                                runner_kwargs[k] = v
                    if isinstance(runner, _b.OpenAIWatergateRunner) and style_policy:
                        if "max_output_tokens" in inspect.signature(runner.ask).parameters:
                            runner_kwargs["max_output_tokens"] = style_policy.max_output_tokens
                    if preview_ok and runner_allows_prose_preview(runner):
                        preview = ReplyPreview(on_partial)
                    token = PREVIEW.set(preview)
                    stop_token = HTTP_STOP.set(stop if direct_api and not retry_round else None)
                    final = ""
                    try:
                        reply = await runner.ask(
                            call_prompt, route, vault_cards, guard_alerts,
                            attachments=call_attachments, recent_handoff=route_handoff, **runner_kwargs,
                        )
                        effective_route = getattr(runner, "last_effective_route", None)
                        if isinstance(effective_route, RouteDecision) and effective_route.provider == route.provider:
                            route = effective_route
                        final = reply if isinstance(reply, str) else ""
                    finally:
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
                active = desktop_actions.CURRENT.get()
                if active and active.supervised and (not isinstance(reply, str) or not reply.strip()):
                    raise desktop_actions.NoAnswer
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
                if is_fallback_hop:
                    err_summary = str(last_err or "agy auth circuit open")
                    if route.provider == "watergate":
                        _b.append_blackbox(
                            f"订阅配额耗尽自动切 OpenAI 赠金 API 顶班 [{ch.name}]",
                            f"- 原定: `{primary.tag}` 失败 (`{err_summary}`)\n- 顶班: `{route.tag}` (`{route.model}` via `ApiWatergate`) 成功",
                        )
                    else:
                        _b.append_blackbox(
                            f"自动路由兜底成功 [{ch.name}]",
                            f"- 原定: `{primary.tag}` 失败 (`{err_summary}`)\n- 切换: `{route.tag}` 成功",
                        )
                    if agy_auth_expired:
                        now_ts = _b.time.monotonic()
                        if self._last_auth_warn_ts == 0.0 or (now_ts - self._last_auth_warn_ts) >= 43200.0:
                            self._last_auth_warn_ts = now_ts
                            reply = f"{reply}\n（顺带提醒，{get_owner_title(self._journal_data_dir())}：{_b.AGY_REAUTH_HINT}）"
                if rejected_notice:
                    reply = f"{rejected_notice}\n{reply}" if reply else rejected_notice
                return reply, route
            except asyncio.CancelledError:
                if not (stop and stop.stopped):
                    interrupted()
                raise
            except desktop_actions.NoAnswer:
                interrupted()
                raise
            except Exception as exc:
                active = desktop_actions.CURRENT.get()
                if getattr(exc, "work_uncertain", False) and not (active and active.supervised):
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
                last_err = exc
                if route.provider == "agy" and getattr(exc, "status_code", None) == 429:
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
                    if saved or cli_interrupted:
                        note += " 回我一句「继续」即可接着往下做。"
                    return note, route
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
        if not _b.is_skill_lit("core.brain"):
            raise _b.BrainNotReadyError(_b.brain_not_ready_message())
        raise RuntimeError(f"所有候选模型均执行失败：{last_err}")
