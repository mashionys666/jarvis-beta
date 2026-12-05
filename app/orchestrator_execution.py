"""推理执行链、交响推演与自动降级。"""

from __future__ import annotations

import os
from pathlib import Path

from app.orchestrator_helpers import _ChannelState
from app.router import OrchestraBranch, RouteDecision
from app.self_evolve_bridge import EvolutionBridge
from app.transcript import format_turn
from core.agy_quota import mark_agy_bucket_exhausted_429
from core.orchestra import AgentTask


class _OrchestratorExecution:
    def _evolution_bridge(self) -> EvolutionBridge:
        return EvolutionBridge(self._edit_evolution_worktree, ring0_guard=self._ring0_guard)

    async def _maybe_handle_evolution(self, ch: _ChannelState, prompt: str) -> str | None:
        return await self._evolution_bridge().handle(ch, prompt)

    async def _discard_pending_evolution(self, ch: _ChannelState) -> None:
        await self._evolution_bridge().discard_pending(ch)

    async def _edit_evolution_worktree(self, goal: str, worktree: Path) -> None:
        import app.backends as _b

        workload = _b.decide_route(goal, preclassified_slot="workload", allow_quota_shift=False)
        route = next((node for node in (workload, *workload.fallbacks) if node.provider == "codex"), None)
        if route is None:
            route = RouteDecision("codex", None, "high", "Codex · 工程档", "自迭代沙箱")
        self._emit_status("自迭代 · 隔离草稿", channel="desktop")
        prompt = (
            "Implement the owner's wish only in the current Jarvis Git worktree. "
            "Leave Git history operations and deployment to the host. "
            "Make the edits and finish with a short summary.\n\n"
            f"Owner's wish\n{goal}"
        )
        await _b.CodexRunner().ask_in_evolution_worktree(prompt, route, worktree)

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
                    final_reply = _b.clamp_boss_view(candidate_txt, 5)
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
            dom_route = _b.RouteDecision(
                provider="domestic",
                model=os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat",
                effort="medium",
                tag="DeepSeek·静音",
                reason=f"全屏游戏零打扰模式 ({game_reason})：零子进程直连 DeepSeek HTTPS",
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
    ) -> tuple[str, RouteDecision]:
        import app.backends as _b

        ch.last_fallback_reason = ""
        if primary.provider == "unconfigured" or (not _b._is_test_runtime() and not _b.is_skill_lit("core.brain")):
            raise _b.BrainNotReadyError(_b.brain_not_ready_message())
        agy_pre_tripped = (not game_active) and (primary.provider == "agy") and _b.is_agy_auth_tripped()[0]
        chain = self._build_execution_chain(primary, game_active=game_active, game_reason=game_reason)
        last_err: Exception | None = None
        agy_auth_expired = agy_pre_tripped
        agy_offline_seen = False
        can_load_history = not game_active and not getattr(ch, "pending_ledger_reset", False)
        ch_prefix = "iPhone · " if ch.name == "mobile" else ""
        scope_prompt = prompt if scope_prompt is None else scope_prompt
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

        for idx, route in enumerate(chain):
            if route.provider == "agy" and (agy_auth_expired or agy_offline_seen) and idx > 0:
                continue
            is_fallback_hop = (idx > 0) or agy_pre_tripped
            prefix = "备援 · " if is_fallback_hop else ""
            self._emit_status(f"{ch_prefix}{prefix}{route.tag}", channel=ch.name)
            call_prompt = f"{prompt}\n\n{drawer_context}" if drawer_context else prompt
            if (is_fallback_hop or game_active) and route.provider == "domestic" and primary.provider != "domestic":
                call_prompt = (
                    f"{call_prompt}\n（系统路由实况：原定高阶通道暂不可用，当前由 DeepSeek 代答；"
                    "请直接完成老板任务正文，严禁谎称自己是 Claude/GPT/Gemini，外层会自动附带实况说明。）"
                )
            if creator_extra_block and (
                route.provider.startswith("custom:") or route.provider in ("watergate_gemini", "watergate_openai")
            ):
                call_prompt = f"{call_prompt}\n\n{creator_extra_block}"
            attempt_started = _b.time.monotonic()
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
                        attachments=attachments,
                        recent_handoff=route_handoff,
                        scope_prompt=scope_prompt,
                    )
                    ch.orchestra_handoff.append((scope_prompt, reply))
                    if len(ch.orchestra_handoff) > 2:
                        ch.orchestra_handoff = ch.orchestra_handoff[-2:]
                else:
                    runner = ch.get_runner(route.provider)
                    route_handoff = handoff_ctx
                    runner_kwargs = {}
                    if getattr(ch, "active_project_dirs", None) and isinstance(runner, (_b.AgyRunner, _b.CodexRunner)):
                        runner_kwargs["project_dirs"] = ch.active_project_dirs
                    if isinstance(runner, _b.AgyRunner):
                        runner_kwargs["scope_prompt"] = scope_prompt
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
                    reply = await runner.ask(
                        call_prompt,
                        route,
                        vault_cards,
                        guard_alerts,
                        attachments=attachments,
                        recent_handoff=route_handoff,
                        **runner_kwargs,
                    )
                    if ch.orchestra_handoff:
                        ch.orchestra_handoff.clear()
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
                            reply = f"{reply}\n（顺带提醒，Sir：{_b.AGY_REAUTH_HINT}）"
                return reply, route
            except Exception as exc:
                last_err = exc
                if route.provider == "agy" and getattr(exc, "status_code", None) == 429:
                    quota_group = "3p" if "claude" in (route.model or "").lower() else "gemini"
                    mark_agy_bucket_exhausted_429(quota_group)
                duration = _b.time.monotonic() - attempt_started
                if route.provider in ("agy", "codex") and duration >= _b.CLI_MIDTASK_THRESHOLD_SEC:
                    minutes = max(1, round(duration / 60))
                    ch.last_route = route
                    _b.append_blackbox(
                        f"重度任务中断 [{ch.name}]",
                        f"- node: `{route.tag}` | elapsed: {duration:.1f}s | error: `{type(exc).__name__}`",
                    )
                    return (
                        f"当前重度任务在执行中途连接中断（已运行约 {minutes} 分钟），"
                        "已生成的文件已保留在原目录；回我一句「继续」即可接着往下做。",
                        route,
                    )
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
        if not _b.is_skill_lit("core.brain"):
            raise _b.BrainNotReadyError(_b.brain_not_ready_message())
        raise RuntimeError(f"所有候选模型均执行失败：{last_err}")
