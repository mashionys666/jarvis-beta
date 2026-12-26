"""Jarvis 全能总秘后台引擎：多账号自动路由（Flash/Neon/Opus/GPT）、故障静默兜底与自动清记忆。"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from uuid import uuid4
from pathlib import Path
from typing import Callable

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import (  # noqa: E402
    CLI_IDLE_TIMEOUT_SEC,
    CLI_MIDTASK_THRESHOLD_SEC,
    CLI_WALL_TIMEOUT_SEC,
    THESIS_DIR,
    VALID_MODES,
    HudSettings,
    build_cold_start_prompt,
    build_cold_start_sections,
    build_continuation_prompt,
    clamp_boss_view,
    format_model_signature,
    load_dotenv,
    load_recent_blackbox_handoff,
)
from app.context_ledger import (  # noqa: E402
    DEFAULT_LEDGER_PATH,
    ContextLedger,
    _is_test_runtime,
    estimate_tokens,
)
from app.eq import build_time_context  # noqa: E402
from app.cli_stream import CliResult, drain_cli_process  # noqa: E402
from app.game_guard import (  # noqa: E402
    AGY_REAUTH_HINT,
    AgyAuthCircuitOpenError,
    AgyOfflineError,
    GameGuardActiveError,
    hidden_startupinfo as _hidden_startupinfo,
    is_agy_auth_error_text,
    is_agy_auth_tripped,
    is_fullscreen_or_game_active,
    kill_process_tree,
    resolve_working_proxy_env,
    run_agy_async,
    win_subprocess_kwargs,
)
from app.doc_extract import extract_attachment_file  # noqa: E402
from app.model_sync import get_model_tiers  # noqa: E402
from app.policy import (  # noqa: E402
    ORCHESTRA_PERSPECTIVE_CONTRACT,
    ButlerPolicy,
    build_orchestra_branch_task,
    build_orchestra_synthesis_task,
    format_butler_convergence_fallback,
    format_orchestra_blackbox_detail,
)
from app import desktop_actions, memory_tree, session_ctl, task_path  # noqa: E402
from app.turn_control import TurnHandle  # noqa: E402
from app.brain_config import CustomApiRunner, _find_codex_cmd, get_brain_config  # noqa: E402,F401
from app.router import (  # noqa: E402
    domestic_model_label,
    MODE_LABELS,
    OrchestraBranch,
    RouteDecision,
    _strip_system_wrapper,
    build_escalated_route,
    can_route_native_audio,
    decide_route,
    extract_explicit_effort,
    switch_task_body,
    format_reset_reply,
    format_switch_reply,
    get_mode_label,
    is_model_status_query,
    is_route_matching_mode,
    match_vault_cards,
    parse_new_topic_intent,
    switch_clauses,
    resolve_configured_slot_route,
    reuse_route_for_quota,
)
from app.semantic_router import classify_turn_intent  # noqa: E402
from app.tools import build_unlit_skill_hint  # noqa: E402
from app.style.delivery import finalize_channel_delivery  # noqa: E402
from app.channel_selection import UnavailableSelection, channel_mode, config_revision, parse_channel_switch, probe_selection
from app.style.policy import is_hint_opt_out, resolve_turn_style_policy, save_hint_opt_out  # noqa: E402
from core import ContextFirewall, OrchestraEngine, TaskResult, lineage  # noqa: E402
from core.i18n import get_lang, normalize_lang  # noqa: E402
from core.identity import get_agent_display_name, get_owner_title  # noqa: E402
from core.paths import installed_state_dir, require_plain_path  # noqa: E402
from core.skill_registry import is_skill_lit  # noqa: E402
from app import task_recovery  # noqa: E402
from core.theme import is_creator_active  # noqa: E402
from core.triage_guard import _normalize as _triage_norm, extract_trusted_header, extract_unpasted_text  # noqa: E402
from app.diplomat_orchestrator import GenerationPlan, finish_generation, finish_peer_tool_proposal, format_pending_diplomat_hint, handle_diplomatic_turn  # noqa: E402
from core.isolation_guard import (  # noqa: E402
    DEFAULT_RING0_MANIFEST_PATH,
    Ring0IntegrityGuard,
    WinJobProcessGuard,
    build_sanitized_agent_env,
)
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.memory_guard import atomic_write_text, run_memory_guard  # noqa: E402
from app.orchestrator_execution import _OrchestratorExecution  # noqa: E402
from app.orchestrator_helpers import (  # noqa: E402
    AUDIO_EXTS, ESCALATE_INLINE_RE, ESCALATE_RE, IMAGE_EXTS, PROTECTED_CORE_FILES, TEXT_EXTS, BrainNotReadyError,
    _ChannelState, _DRAWER_PURE_WRITE_RE, _DRAWER_QUESTION_HINT_RE, _DRAWER_TOPIC_QUERY_RE, _STATUS_EN_PAIRS,
    _active_creator_prompt_block, _detect_and_revert_core_changes, _format_attachment_prompt, _is_boss_creator, _l,
    _localize_status, _prefetch_memory_drawer_context, _resolve_active_ring0_guard, _runtime_identity_note,
    _snapshot_core_files, _strip_escalate_tags, brain_not_ready_message,
    ProjectSelectionError, resolve_cloud_sync_endpoint,
)
from app.runners import AgyRunner, CodexRunner, DomesticOpenAIRunner, OpenAIWatergateRunner  # noqa: E402


DEFERRED_MAINT_FILE = installed_state_dir(ROOT_DIR) / "memory" / ".deferred_maint.json"

CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
SUBPROCESS_FLAGS = CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
SESSION_ID_RE = re.compile(r"session id:\s*([0-9a-fA-F-]{8,})")


def _find_agy_exe() -> str | None:
    found = shutil.which("agy")
    if found:
        return str(Path(found).resolve())
    candidate = Path(os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"))
    return str(candidate.resolve()) if candidate.exists() else None


class SessionOrchestrator(_OrchestratorExecution):
    """事件驱动的全能总秘调度器：多端独立并发通道 + 自动路由 + 交响双脑推演 + 故障兜底 + 轮次/闲置自净重建。"""

    def __init__(
        self,
        settings: HudSettings,
        on_status: Callable[[str], None] | None = None,
        on_mode_change: Callable[[str], None] | None = None,
        on_busy_change: Callable[[bool], None] | None = None,
        *,
        on_progress: Callable[[str], None] | None = None,
        policy: ButlerPolicy | None = None,
        orchestra: OrchestraEngine | None = None,
        deferred_maint_file: Path | None = None,
        ledger_path: Path | None = None,
        enable_cloud_sync: bool | None = None,
        startup_dream_delay_sec: float = 45.0,
        game_poll_sec: float = 60.0,
        offline_poll_sec: float = 180.0,
        ring0_guard: Ring0IntegrityGuard | None = None,
        lineage_seal_path: Path | None = None,
        memory_tree_engine: memory_tree.MemoryTreeEngine | None = None,
        memory_tree_ref_date: str | None = None,
    ) -> None:
        self.settings = settings
        self._on_status = on_status
        self._on_progress = on_progress
        self._on_mode_change = on_mode_change
        self._on_busy_change = on_busy_change
        self.policy = policy if policy is not None else ButlerPolicy()
        self.orchestra = orchestra if orchestra is not None else OrchestraEngine(default_policy=self.policy)
        self._lineage_seal_path: Path | None = Path(lineage_seal_path) if lineage_seal_path is not None else None
        if not _is_test_runtime():
            if self._lineage_seal_path is None:
                is_creator_active()
            else:
                lineage.auto_activate_local_sovereign(seal_path=self._lineage_seal_path)
        self._memory_tree_engine: memory_tree.MemoryTreeEngine | None = memory_tree_engine
        self._memory_tree_ref_date: str | None = memory_tree_ref_date
        self._ring0_guard: Ring0IntegrityGuard | None = _resolve_active_ring0_guard(ring0_guard)
        if self._ring0_guard is not None:
            try:
                self._ring0_guard.sync_host_baseline()
            except Exception:
                pass

        self._mode = settings.mode if settings.mode in VALID_MODES else "auto"
        self._channels: dict[str, _ChannelState] = {
            "desktop": _ChannelState("desktop", lambda: self.policy, ring0_guard=self._ring0_guard, seal_path=self._lineage_seal_path),
            "mobile": _ChannelState("mobile", lambda: self.policy, ring0_guard=self._ring0_guard, seal_path=self._lineage_seal_path),
        }
        # 向后兼容属性引用（指向桌面主通道）
        self._runners = self._channels["desktop"].runners
        self._last_auth_warn_ts = 0.0
        self._deferred_maint_file = deferred_maint_file if deferred_maint_file is not None else DEFERRED_MAINT_FILE
        self._maint_lock = threading.Lock()
        self._sweep_pending, self._dream_pending = self._load_deferred_maint()
        self._dream_in_flight = False
        self._next_dream_retry_mono = 0.0
        self._dream_error_retries = 0
        self._owned_tmp_ledger_dir: Path | None = None
        if ledger_path is not None:
            self._ledger_path = Path(ledger_path)
        elif _is_test_runtime():
            td = Path(tempfile.mkdtemp(prefix="jarvis_orch_test_ledger_"))
            self._owned_tmp_ledger_dir = td
            self._ledger_path = td / "context_ledger.db"
            atexit.register(shutil.rmtree, td, True)
        else:
            self._ledger_path = DEFAULT_LEDGER_PATH
        self._ledger: ContextLedger | None = None
        self._ledger_lock = threading.Lock()
        self._compacting_slots: set[str] = set()
        self._enable_cloud_sync = (not _is_test_runtime()) if enable_cloud_sync is None else bool(enable_cloud_sync)
        self._last_cloud_sync_mono = 0.0
        self._cloud_sync_cooldown_until = 0.0
        self._cloud_pull_since_ts = 0.0
        self._cloud_sync_in_flight = False
        self._cached_guard_alerts: list[str] = []
        self._cold_guard_in_flight = False
        self._bg_preflight_tasks: set[asyncio.Task] = set()
        self._startup_dream_delay_sec = max(0.0, float(startup_dream_delay_sec))
        self._game_poll_sec = max(0.01, float(game_poll_sec))
        self._offline_poll_sec = max(0.01, float(offline_poll_sec))
        self._min_poll_sec = min(1.0, self._game_poll_sec, self._offline_poll_sec)
        self._memory_guard_lock: asyncio.Lock | None = None
        self._has_session_event: asyncio.Event | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._startup_dream_task: asyncio.Task | None = None
        self._stop_event = threading.Event()

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="JarvisEngine", daemon=True)
        self._thread.start()

    def _ensure_ledger(self) -> ContextLedger:
        with self._ledger_lock:
            if self._ledger is None:
                self._ledger = ContextLedger(self._ledger_path)
            return self._ledger

    @staticmethod
    def _route_family(route: RouteDecision) -> str:
        m = (route.model or "").lower()
        return "claude" if any(k in m for k in ("claude", "opus", "sonnet")) else "gemini"

    @staticmethod
    def _resolve_cloud_sync_endpoint() -> tuple[str, str]:
        return resolve_cloud_sync_endpoint()

    def _summarize_for_working_memory_sync(self, prev_summary: str, turns: list[dict]) -> str:
        # Keeping an API credential is not permission to send the ledger to it.
        from app.context_ledger import compact_excerpts
        return compact_excerpts(prev_summary, turns)

    def _prepare_working_card(self, ledger, state):
        upper = ledger.latest_seq()
        covered, card = state.covered, state.previous
        while covered < upper:
            batch = [t for t in ledger.get_turns_since(covered, limit=80) if t["seq"] <= upper]
            if not batch:
                break
            card = self._summarize_for_working_memory_sync(card, batch)
            if not card.strip():
                raise ValueError("Empty working memory")
            covered = batch[-1]["seq"]
        return card, covered

    async def _run_background_compaction(self, channel: str, family: str) -> bool:
        slot_key = f"{channel}:{family}"
        if slot_key in self._compacting_slots:
            return False
        if is_fullscreen_or_game_active()[0]:
            return False
        self._compacting_slots.add(slot_key)
        try:
            ledger = self._ensure_ledger()
            state = ledger.compaction_state(channel, family)
            summary, max_seq = await asyncio.to_thread(self._prepare_working_card, ledger, state)
            if max_seq == state.covered:
                return False
            ch = self._channels.get(channel)
            if ch is not None and ch.pending_ledger_reset:
                return False
            if not ledger.finish_compaction(channel, family, state, summary, max_seq):
                return False
            if ch is not None:
                agy_runner = ch.runners.get("agy")
                if (isinstance(agy_runner, AgyRunner) and agy_runner._model_family == family
                        and agy_runner._conversation_id == state.session["conversation_id"]):
                    await agy_runner.destroy("上下文超预算后台压缩双缓冲换气")
            append_blackbox(
                f"上下文双缓冲异步换气 [{slot_key}]",
                f"- covered_until_seq: `{max_seq}`\n- summary_tokens: `{estimate_tokens(summary)}`",
            )
            self._schedule_cloud_context_sync()
            return True
        except Exception as exc:
            append_blackbox(f"后台压缩换气跳过 [{slot_key}]", f"- err: `{exc}`")
            return False
        finally:
            self._compacting_slots.discard(slot_key)

    def _schedule_background_compaction(self, channel: str, family: str) -> None:
        slot_key = f"{channel}:{family}"
        if slot_key in self._compacting_slots or is_fullscreen_or_game_active()[0]:
            return
        if self._loop.is_running():
            self._loop.create_task(self._run_background_compaction(channel, family))

    def _load_deferred_maint(self) -> tuple[bool, bool]:
        if not self._deferred_maint_file.is_file():
            return False, False
        try:
            data = json.loads(self._deferred_maint_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False, False
            return bool(data.get("sweep_pending")), bool(data.get("dream_pending"))
        except Exception:
            return False, False

    def _set_deferred_maint(
        self,
        *,
        sweep_pending: bool | None = None,
        dream_pending: bool | None = None,
    ) -> None:
        with self._maint_lock:
            if sweep_pending is not None:
                self._sweep_pending = bool(sweep_pending)
            if dream_pending is not None:
                self._dream_pending = bool(dream_pending)
            if not self._sweep_pending and not self._dream_pending:
                try:
                    self._deferred_maint_file.unlink(missing_ok=True)
                except OSError:
                    try:
                        atomic_write_text(
                            self._deferred_maint_file,
                            json.dumps({"sweep_pending": False, "dream_pending": False}, indent=2) + "\n",
                        )
                    except Exception:
                        pass
                return
            payload = {
                "sweep_pending": self._sweep_pending,
                "dream_pending": self._dream_pending,
                "updated_at": time.time(),
            }
            try:
                atomic_write_text(
                    self._deferred_maint_file,
                    json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                )
            except Exception:
                pass

    @property
    def active_mode(self) -> str:
        return self._mode

    def _get_channel(self, channel: str) -> _ChannelState:
        key = (channel or "desktop").strip().lower()
        ch = self._channels.get(key)
        if ch is None:
            ch = _ChannelState(key, lambda: self.policy, ring0_guard=self._ring0_guard, seal_path=self._lineage_seal_path)
            ch.lock = asyncio.Lock()
            self._channels[key] = ch
        elif ch.lock is None:
            ch.lock = asyncio.Lock()
        return ch

    def _emit_status(self, text: str, channel: str = "desktop") -> None:
        if not self._on_status:
            return
        # Mobile exchanges carry their own badge. They do not change the desktop mode.
        if channel != "desktop":
            return
        try:
            self._on_status(_localize_status(text))
        except Exception:
            pass

    def _emit_mode(self, mode: str) -> None:
        if self._on_mode_change:
            with suppress(Exception):
                self._on_mode_change(mode)

    def _emit_progress(self, text: str) -> None:
        if self._on_progress is not None:
            with suppress(Exception):
                self._on_progress(_localize_status(text))
        else:
            self._emit_status(text)

    def _emit_busy(self, busy: bool) -> None:
        if self._on_busy_change:
            with suppress(Exception):
                self._on_busy_change(busy)

    def _any_alive(self) -> bool:
        return any(ch.any_alive() for ch in self._channels.values())

    def _any_busy(self) -> bool:
        return any(ch.busy for ch in self._channels.values())

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        for ch in self._channels.values():
            ch.lock = asyncio.Lock()
        self._memory_guard_lock = asyncio.Lock()
        self._has_session_event = asyncio.Event()
        if self._sweep_pending or self._dream_pending:
            self._has_session_event.set()
        self._watchdog_task = self._loop.create_task(self._idle_watchdog())
        self._startup_dream_task = self._loop.create_task(
            self._startup_dream_catchup(delay_sec=self._startup_dream_delay_sec)
        )
        self._loop.run_forever()

    async def _safe_memory_guard(self, sweep_done_today: bool = False) -> dict:
        if self._memory_guard_lock is None:
            self._memory_guard_lock = asyncio.Lock()
        async with self._memory_guard_lock:
            return await asyncio.to_thread(run_memory_guard, sweep_done_today=sweep_done_today)

    async def _park_channel(self, ch: _ChannelState, reason: str, sweep_done: bool = True) -> None:
        """闲置收口：休眠内存运行态与挥发性缓冲并触发维护，保留 SQLite 中的持久化 conversation_id 指针。"""
        for r in ch.runners.values():
            if isinstance(r, AgyRunner):
                await r.park()
            else:
                await r.destroy(f"[{ch.name}] {reason}")
        ch.orchestra_handoff.clear()
        game_on, _ = is_fullscreen_or_game_active()
        if game_on:
            if sweep_done:
                self._set_deferred_maint(sweep_pending=True)
            if (self._sweep_pending or self._dream_pending) and self._has_session_event is not None:
                self._has_session_event.set()
            elif not self._any_alive() and self._has_session_event is not None:
                self._has_session_event.clear()
            return

        # 仅当缓存大且闲置过久时，才在后台预压缩换气；上下文不大则原封保留会话指针
        try:
            ledger = self._ensure_ledger()
            for slot in ledger.get_stale_slots(ch.name, min_tokens=self.settings.idle_compact_tokens):
                self._schedule_background_compaction(ch.name, slot["model_family"])
        except Exception:
            pass

        try:
            await self._safe_memory_guard(sweep_done_today=sweep_done)
            if sweep_done and self._sweep_pending:
                self._set_deferred_maint(sweep_pending=False)
        except Exception:
            if sweep_done:
                self._set_deferred_maint(sweep_pending=True)
        if (self._sweep_pending or self._dream_pending) and self._has_session_event is not None:
            self._has_session_event.set()
        elif not self._any_alive() and self._has_session_event is not None:
            self._has_session_event.clear()

    def _flush_pending_ledger_reset(self, ch: _ChannelState) -> None:
        if ch.pending_ledger_reset:
            try:
                self._ensure_ledger().mark_channel_reset(ch.name)
            except Exception:
                return
            ch.pending_ledger_reset = False

    async def _destroy_channel(
        self,
        ch: _ChannelState,
        reason: str,
        sweep_done: bool = True,
        *,
        protected_attachments: Sequence[Path] = (),
    ) -> None:
        await self._reset_topic_state(ch, reason, protected_attachments)
        game_on, _ = is_fullscreen_or_game_active()
        if game_on:
            # 游戏期间绝对零磁盘清扫：持久化记入 .deferred_maint.json，退游后由 _idle_watchdog 自动补跑
            if sweep_done:
                self._set_deferred_maint(sweep_pending=True)
            if (self._sweep_pending or self._dream_pending) and self._has_session_event is not None:
                self._has_session_event.set()
            elif not self._any_alive() and self._has_session_event is not None:
                self._has_session_event.clear()
            return

        self._flush_pending_ledger_reset(ch)
        try:
            await self._safe_memory_guard(sweep_done_today=sweep_done)
            if sweep_done and self._sweep_pending:
                self._set_deferred_maint(sweep_pending=False)
        except Exception:
            if sweep_done:
                self._set_deferred_maint(sweep_pending=True)
        if (self._sweep_pending or self._dream_pending) and self._has_session_event is not None:
            self._has_session_event.set()
        elif not self._any_alive() and self._has_session_event is not None:
            self._has_session_event.clear()

    async def _destroy_all(self, reason: str, sweep_done: bool = True) -> None:
        for ch in list(self._channels.values()):
            ch.clear_routing_context()
            ch.pending_diplomat = None
            ch.active_project_dirs.clear()
            for r in ch.runners.values():
                await r.destroy(f"[{ch.name}] {reason}")
            ch.turn_count = 0
            if ch.pending_evolution is not None:
                await self._discard_pending_evolution(ch)
            ch.orchestra_handoff.clear()
        game_on, _ = is_fullscreen_or_game_active()
        if game_on:
            if sweep_done:
                self._set_deferred_maint(sweep_pending=True)
            if (
                not self._stop_event.is_set()
                and (self._sweep_pending or self._dream_pending)
                and self._has_session_event is not None
            ):
                self._has_session_event.set()
            elif self._has_session_event is not None:
                self._has_session_event.clear()
            return

        try:
            await self._safe_memory_guard(sweep_done_today=sweep_done)
            if sweep_done and self._sweep_pending:
                self._set_deferred_maint(sweep_pending=False)
        except Exception:
            if sweep_done:
                self._set_deferred_maint(sweep_pending=True)
        if (
            not self._stop_event.is_set()
            and (self._sweep_pending or self._dream_pending)
            and self._has_session_event is not None
        ):
            self._has_session_event.set()
        elif self._has_session_event is not None:
            self._has_session_event.clear()

    async def _process_deferred_maintenance(self) -> None:
        """退游且通道空闲后，可靠补跑持久化待办（sweep_done_today=True 与 Dream 提纯），断网/掉登自动退避续挂。"""
        game_on, _ = is_fullscreen_or_game_active()
        if game_on:
            return

        for ch in self._channels.values():
            self._flush_pending_ledger_reset(ch)
        if self._sweep_pending:
            try:
                await self._safe_memory_guard(sweep_done_today=True)
                self._set_deferred_maint(sweep_pending=False)
            except Exception as exc:
                append_blackbox("延后记忆自净重试异常", f"- err: `{exc}`")

        if self._dream_pending and not self._dream_in_flight:
            if time.monotonic() >= self._next_dream_retry_mono:
                await self._run_background_dream()

    async def _idle_watchdog(self) -> None:
        assert self._has_session_event is not None
        try:
            while not self._stop_event.is_set():
                await self._has_session_event.wait()
                if self._stop_event.is_set():
                    break
                alive_channels = [ch for ch in self._channels.values() if ch.any_alive()]
                if not alive_channels and not self._sweep_pending and not self._dream_pending:
                    self._has_session_event.clear()
                    if self._any_alive() or self._sweep_pending or self._dream_pending or self._stop_event.is_set():
                        self._has_session_event.set()
                    continue

                now = time.monotonic()
                min_remaining = float("inf")
                expired_any = False

                for ch in alive_channels:
                    rem = self.settings.idle_timeout_sec - (now - ch.last_active)
                    if rem > 0:
                        min_remaining = min(min_remaining, rem)
                        continue
                    if ch.busy:
                        min_remaining = min(min_remaining, 10.0)
                        continue
                    if ch.lock is not None:
                        async with ch.lock:
                            if ch.any_alive() and (time.monotonic() - ch.last_active) >= self.settings.idle_timeout_sec:
                                await self._park_channel(
                                    ch,
                                    f"闲置超 {self.settings.idle_timeout_sec // 60} 分钟收口自净（保留对话指针）",
                                    sweep_done=True,
                                )
                                expired_any = True

                if expired_any and not self._any_alive():
                    self._set_deferred_maint(dream_pending=True)
                    if is_fullscreen_or_game_active()[0]:
                        self._emit_status("待机 · 游戏静音延后自净")
                    else:
                        self._emit_status("待机 · 已自净释放")

                if (self._sweep_pending or self._dream_pending) and not self._any_busy():
                    await self._process_deferred_maintenance()
                    if self._sweep_pending or self._dream_pending:
                        if is_fullscreen_or_game_active()[0]:
                            min_remaining = min(min_remaining, self._game_poll_sec)
                        elif self._next_dream_retry_mono > time.monotonic():
                            min_remaining = min(
                                min_remaining,
                                max(self._min_poll_sec, self._next_dream_retry_mono - time.monotonic()),
                            )
                        else:
                            min_remaining = min(min_remaining, self._game_poll_sec)
                    elif not self._any_alive():
                        self._has_session_event.clear()
                        if self._any_alive() or self._sweep_pending or self._dream_pending or self._stop_event.is_set():
                            self._has_session_event.set()
                        continue
                elif self._sweep_pending or self._dream_pending:
                    min_remaining = min(min_remaining, 10.0)

                if min_remaining < float("inf"):
                    await asyncio.sleep(min(max(min_remaining, self._min_poll_sec), 300.0))
                else:
                    await asyncio.sleep(min(max(30.0, self._min_poll_sec), 300.0))
        except asyncio.CancelledError:
            return

    async def _startup_dream_catchup(self, delay_sec: float = 45.0) -> None:
        """启动延迟 45 秒低优先级巡检：若过去 3 天有昨晚未满 30 分钟关机遗留的用户原话且通道空闲，静默回补提纯。"""
        try:
            await asyncio.sleep(delay_sec)
            if self._stop_event.is_set():
                return
            if self._dream_pending or self._dream_in_flight:
                if self._has_session_event is not None:
                    self._has_session_event.set()
                return
            if self._any_busy() or is_fullscreen_or_game_active()[0] or is_agy_auth_tripped()[0]:
                self._set_deferred_maint(dream_pending=True)
                if self._has_session_event is not None:
                    self._has_session_event.set()
                return
            await self._run_background_dream()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            append_blackbox("启动期 Dream 漏扫回补跳过", f"- err: `{exc}`")

    async def _run_background_dream(self) -> str:
        if self._dream_in_flight:
            return "IN_FLIGHT"
        self._dream_in_flight = True
        try:
            if is_fullscreen_or_game_active()[0]:
                self._set_deferred_maint(dream_pending=True)
                self._next_dream_retry_mono = time.monotonic() + self._game_poll_sec
                if self._has_session_event is not None:
                    self._has_session_event.set()
                return "DEFERRED_GAME_ACTIVE"
            if is_agy_auth_tripped()[0]:
                self._set_deferred_maint(dream_pending=True)
                self._next_dream_retry_mono = time.monotonic() + self._offline_poll_sec
                if self._has_session_event is not None:
                    self._has_session_event.set()
                return "SKIP_AGY_AUTH_EXPIRED"

            from scripts.dream_consolidate import run_dream

            res = await asyncio.to_thread(run_dream, None, False, 3)
            status = str((res or {}).get("status") or "").strip()

            if status.startswith(("OK", "SKIP_NO_NEW_USER_CHAT", "SKIP_NO_FILE")):
                self._set_deferred_maint(dream_pending=False)
                self._next_dream_retry_mono = 0.0
                self._dream_error_retries = 0
                return status

            if status.startswith("DEFERRED_GAME_ACTIVE"):
                self._set_deferred_maint(dream_pending=True)
                self._next_dream_retry_mono = time.monotonic() + self._game_poll_sec
                if self._has_session_event is not None:
                    self._has_session_event.set()
                return status

            if status.startswith(("DEFERRED_OFFLINE", "SKIP_AGY_AUTH_EXPIRED")):
                self._set_deferred_maint(dream_pending=True)
                self._next_dream_retry_mono = time.monotonic() + self._offline_poll_sec
                if self._has_session_event is not None:
                    self._has_session_event.set()
                return status

            self._set_deferred_maint(dream_pending=False)
            self._next_dream_retry_mono = 0.0
            self._dream_error_retries = 0
            return status or "UNKNOWN"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            append_blackbox("后台 Dream 提纯跳过", f"- err: `{exc}`")
            self._dream_error_retries += 1
            if self._dream_pending and self._dream_error_retries <= 3 and "未找到 agy.exe" not in str(exc):
                self._set_deferred_maint(dream_pending=True)
                self._next_dream_retry_mono = time.monotonic() + self._offline_poll_sec
                if self._has_session_event is not None:
                    self._has_session_event.set()
            else:
                self._set_deferred_maint(dream_pending=False)
                self._next_dream_retry_mono = 0.0
            return f"ERROR:{exc}"
        finally:
            self._dream_in_flight = False

    def set_mode(self, mode: str) -> None:
        if mode not in VALID_MODES:
            return
        self._mode = mode
        self._channels["desktop"].clear_routing_context(keep_dialogue=True)
        self._channels["desktop"].selected_model = None
        self._channels["desktop"].access_route = None
        self._channels["desktop"].sticky_mode = None if mode == "auto" else mode
        self._channels["desktop"].sticky_high_tier = False
        self._channels["desktop"].sticky_effort = None
        self._emit_mode(mode)
        label = {"auto": "AUTO 智能调度", "gemini": "Gemini", "claude": "Claude Opus", "gpt": "GPT 5x"}[mode]
        self._emit_status(f"在线 · {label}")  # _emit_status 统一本地化（en: Online · AUTO Smart Routing）

    def reset_now(
        self,
        reason: str = "手动触发新话题",
        on_done: Callable[[str], None] | None = None,
        channel: str | None = None,
    ) -> None:
        async def _do_reset() -> None:
            targets = [self._get_channel(channel)] if channel else list(self._channels.values())
            for ch in targets:
                assert ch.lock is not None
                async with ch.lock:
                    await self._destroy_channel(ch, reason, sweep_done=True)
                    ch.last_active = time.monotonic()
            self._emit_status(f"新会话 · {self._mode.upper()}")
            if on_done:
                on_done(format_reset_reply())

        asyncio.run_coroutine_threadsafe(_do_reset(), self._loop)

    async def _handle_submit(
        self,
        raw_text: str,
        on_done: Callable[[str], None],
        on_error: Callable[[str], None],
        attachments: list[Path] | None = None,
        channel: str = "desktop",
        *,
        on_partial: Callable[[str], None] | None = None,
        stop: TurnHandle | None = None,
        voice_without_transcript: bool | None = None,
        scope_prompt: str | None = None,
        project_dirs: Sequence[str | Path] = (),
        submitted_at: float | None = None,
    ) -> None:
        from app import turn_updates, turn_control, tools

        t_submit = time.monotonic() if submitted_at is None else submitted_at
        text = raw_text.strip()
        attachments = list(attachments or [])
        if not text and not attachments:
            return
        text = text or "请帮我看看附带的图片/文件。"
        ch = self._get_channel(channel)
        assert ch.lock is not None
        async with ch.lock:
            if stop:
                stop.admitted()
            task_path.mark("prepare")
            ch.busy = True
            self._emit_busy(True)
            actions = action_token = None
            origin = turn_control.origin_for(ch.name, turn_updates.CURRENT.get(), getattr(self, "approve_action", None))
            origin_token = turn_control.ORIGIN.set(origin)
            try:
                user_utterance = _strip_system_wrapper(text)
                scope_prompt = user_utterance if scope_prompt is None else scope_prompt
                wrapper_prefix = text[: len(text) - len(user_utterance)] if user_utterance and text.endswith(user_utterance) else ""
                has_audio_early = any(p.suffix.lower() in AUDIO_EXTS for p in attachments)
                allow_unconfigured_audio = has_audio_early and not is_skill_lit("core.brain")
                transcribe = has_audio_early and (bool(ch.access_route)
                    or not (allow_unconfigured_audio or can_route_native_audio(channel_mode(ch, self._mode))))
                # Only the mobile voice protocol can supply a spoken instruction.
                if has_audio_early and ch.name == "mobile" and voice_without_transcript is not None:
                    from app.voice_stt import transcribe_turn_audio
                    voice = [p for p in attachments if p.suffix.lower() in AUDIO_EXTS]
                    if len(voice) == 1 and not voice_without_transcript and user_utterance.strip():
                        attachments.remove(voice[0])
                        transcribe = has_audio_early = False
                    elif voice_without_transcript and len(voice) == 1:
                        from core.turn_feedback import is_turn_stop, review_token
                        parts = await transcribe_turn_audio(voice)
                        if not parts[0] and transcribe:
                            return on_done("暂时无法转写这条语音。\n请在微信中转成文字后重发，或右键点击电脑端麦克风检查语音组件。")
                        if is_turn_stop(parts[0]) or review_token(parts[0]):
                            return on_done("这条语音没有对应的进行中任务，未执行操作。")
                        if parts[0]:
                            attachments.remove(voice[0])
                            text, user_utterance, scope_prompt = wrapper_prefix + parts[0], parts[0], parts[0]
                            transcribe = has_audio_early = False
                original_user_text = scope_prompt
                control_text = extract_trusted_header(user_utterance)
                tainted_turn = transcribe or ("云端待闭环重要邮件上下文" in wrapper_prefix) or extract_unpasted_text(original_user_text).strip() != _triage_norm(original_user_text).strip()
                recovery = task_recovery.request(ch, user_utterance, origin, not (
                    tainted_turn or attachments or project_dirs or voice_without_transcript or (wrapper_prefix and ch.name != "mobile")))
                if origin and not (tainted_turn or attachments or voice_without_transcript or project_dirs):
                    confirmation = await asyncio.to_thread(tools.confirm_owner_request, original_user_text, self._journal_data_dir())
                    if confirmation is not None:
                        return on_done(confirmation)
                lexical_reset, reset_remainder = parse_new_topic_intent(control_text)
                if not lexical_reset and not wrapper_prefix:
                    await self._bind_project(ch, scope_prompt, project_dirs, attachments)
                local = await self._local_turn(ch, raw_text, original_user_text, control_text, wrapper_prefix,
                                               project_dirs, attachments, tainted_turn, has_audio_early)
                if local is not None:
                    return on_done(local)
                task_path.mark("route")
                if is_hint_opt_out(control_text) and control_text.strip() == original_user_text.strip():
                    if not save_hint_opt_out(self._journal_data_dir()):
                        return on_done(_l("当前版本没有自动小提示，旧版偏好未能保存。",
                                          "Automatic tips are off. The preference for older versions wasn't saved."))
                    return on_done(_l("已关闭小提示。", "Hints are off."))
                ch_prefix = "iPhone · " if ch.name == "mobile" else ""
                ch.prune_recent_attachments()
                diplomatic = await handle_diplomatic_turn(ch, scope_prompt, attachments, ledger_fn=lambda: None if is_fullscreen_or_game_active()[0] else self._ensure_ledger())
                if isinstance(diplomatic, str):
                    ch.last_active = time.monotonic()
                    return on_done(diplomatic)
                if isinstance(diplomatic, GenerationPlan):
                    scope_prompt = control_text = diplomatic.request
                    user_utterance = diplomatic.prompt
                    text = wrapper_prefix + user_utterance

                if not attachments:
                    lineage_trigger = lineage.parse_natural_lineage_trigger(user_utterance)
                    if lineage_trigger is not None:
                        ch.last_active = time.monotonic()
                        if lineage_trigger == "":
                            st_lin = lineage.get_lineage_status(seal_path=self._lineage_seal_path)
                            if st_lin.get("totp_bound"):
                                deny_msg = f"身份校验需凭动态码而非口头声明。请附上验证器上的 6 位动态码（例如：{get_agent_display_name()}，是我 123456）。"
                            else:
                                deny_msg = "当前尚未绑定动态口令验证器，请先在本机完成 2FA 验证器扫码绑定后再校验。"
                            append_blackbox(
                                f"开发者身份口头请求已拦截 [{ch.name}]",
                                f"- utterance: `{user_utterance[:80]}`\n- totp_bound: `{bool(st_lin.get('totp_bound'))}`",
                            )
                            on_done(deny_msg)
                            return

                        ok_lin, msg_lin = lineage.verify_creator_code(
                            lineage_trigger,
                            seal_path=self._lineage_seal_path,
                        )
                        if ok_lin:
                            self._emit_status(f"{ch_prefix}开发者身份已校验", channel=ch.name)
                            append_blackbox(
                                f"开发者身份校验通过 [{ch.name}]",
                                "- status: `creator_verified=True` (内存共鸣态持续至撤销或进程退出，凭证已脱敏)",
                            )
                            creator_alias = (os.environ.get("JARVIS_CREATOR_ALIAS") or "").strip()
                            alias_suffix = f" {creator_alias}" if creator_alias else ""
                            on_done(_l(
                                f"身份核验通过。欢迎回来，我的创造者{alias_suffix}。",
                                f"Identity verified. Welcome back, my creator{alias_suffix}.",
                            ))
                        else:
                            append_blackbox(
                                f"开发者身份校验未通过 [{ch.name}]",
                                f"- reason: `{msg_lin}`",
                            )
                            on_done(f"身份校验未通过：{msg_lin}")
                        return

                if not lexical_reset:
                    evolution_reply = await self._maybe_handle_evolution(ch, scope_prompt)
                    if evolution_reply is not None:
                        if attachments:
                            ch.record_direct_attachments(attachments)
                        ch.last_active = time.monotonic()
                        on_done(evolution_reply)
                        return
                checkpoint = game_state = None
                if recovery and not diplomatic:
                    base = self._journal_data_dir()
                    checkpoint, receipt = await asyncio.to_thread(task_recovery.select, ch, base, get_lang(base), recovery)
                    if receipt:
                        return await task_recovery.deliver_selection(ch, receipt, on_done, ch)
                    game_state = is_fullscreen_or_game_active()
                    if game_state[0] and checkpoint:
                        return on_done(_l("全屏期间任务保持暂停。", "Task paused during full-screen use."))
                from app.brain_access import describe_access, requested_access
                access = None if tainted_turn or diplomatic or checkpoint or lexical_reset else requested_access(
                    control_text, user_utterance, ch, self._mode, decide_route)
                if access:
                    await self._access_switch(ch, access)
                    if not access.body and not attachments:
                        task_path.mark("control")
                        return on_done(access.receipt(_l))
                    scope_prompt = user_utterance = access.body
                    text, control_text = wrapper_prefix + access.body, ""
                standalone_target, standalone_eff, choice = (
                    parse_channel_switch(control_text) if not access and not attachments and not tainted_turn else (None, None, None)
                )
                slash = re.match(r"^/(\w+)\b", control_text, re.IGNORECASE)
                deterministic_slash = slash and slash[1].lower() in {
                    "orchestra", "ds", "deepseek", "gpt", "codex", "sonnet", "claude",
                    "opus", "gemini", "agy", "auto", "new", "reset", "clear", "fresh",
                    "status", "model", "whoami", "brain",
                }
                intent = None
                locked = ch.sticky_mode is not None or ch.sticky_effort == "low"
                untranscribed_audio = has_audio_early and (voice_without_transcript or not user_utterance or not raw_text.strip())
                if not access and checkpoint is None and standalone_target is None and not deterministic_slash and not untranscribed_audio:
                    previous = ch.last_route
                    intent = await asyncio.to_thread(
                        classify_turn_intent, user_utterance,
                        desktop_turn=ch.name == "desktop",
                        mobile_turn=ch.name == "mobile",
                        local_only=locked and not has_audio_early,
                        current_mode=channel_mode(ch, self._mode),
                        last_route_summary=(
                            {"model": previous.model, "slot": ch.last_slot, "effort": previous.effort}
                            if previous else None
                        ),
                        recent_dialogue=ch.recent_dialogue[-2:],
                        has_attachments=bool(attachments),
                        attachments=attachments,
                    )
                is_reset_cmd = lexical_reset or (intent is not None and intent.action == "reset_topic")
                if is_reset_cmd:
                    control_text = reset_remainder
                    raw_reset, raw_remainder = parse_new_topic_intent(user_utterance)
                    if raw_reset:
                        reset_remainder = raw_remainder
                    await self._destroy_channel(
                        ch, "用户指令：新话题/重开窗口", sweep_done=True, protected_attachments=attachments,
                    )
                    ch.last_active = time.monotonic()
                    if not reset_remainder and not attachments:
                        cur_lbl = get_mode_label(channel_mode(ch, self._mode))
                        self._emit_status(f"{ch_prefix}新会话 · {cur_lbl}", channel=ch.name)
                        on_done(format_reset_reply())
                        return
                    user_utterance = reset_remainder or "请帮我看看附带的图片/文件。"
                    text = f"{wrapper_prefix}{user_utterance}" if wrapper_prefix else user_utterance
                    scope_prompt = user_utterance
                    evolution_reply = await self._maybe_handle_evolution(ch, scope_prompt)
                    if evolution_reply is not None:
                        on_done(evolution_reply)
                        return
                    scope_reset, scope_remainder = parse_new_topic_intent(scope_prompt)
                    if scope_reset:
                        scope_prompt = scope_remainder
                    if not wrapper_prefix:
                        await self._bind_project(ch, scope_prompt, project_dirs, attachments, fresh=True)

                # 2A. 纯切换模型短指令（0 Token 即刻持久锁定当前通道 sticky_mode / sticky_effort，杜绝下一条掉回 Hydrogen）
                if standalone_target is not None:
                    task_path.mark("control")
                    receipt = await self._commit_switch(ch, standalone_target, standalone_eff, choice, "direct")
                    on_done(receipt)
                    return

                # 2A-2. 纯查询当前大脑/模型状态（0 Token 由代码直接据实作答，杜绝 DeepSeek 照静态提示词虚报 Hydrogen）
                status_requested = intent.action == "query_status" if intent else is_model_status_query(control_text)
                if status_requested:
                    task_path.mark("control")
                    game_active_now, game_reason_now = is_fullscreen_or_game_active()
                    eff_now = channel_mode(ch, self._mode)
                    probe = probe_selection(ch, eff_now, decide_route)
                    en_ui = get_lang() == "en"
                    if probe.access_binding:
                        paused = game_active_now and probe.provider in ("agy", "codex")
                        run_env = _l("全屏暂停", "Paused during fullscreen") if paused else _l("本机指定渠道", "Selected connection")
                        next_brain = f"{probe.model} ({probe.tag})"
                    elif game_active_now:
                        dom_m = os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat"
                        label = domestic_model_label(dom_m)
                        run_env = (
                            f"Local fullscreen-game mute ({game_reason_now}, direct {label})"
                            if en_ui
                            else f"本机全屏游戏静音（{game_reason_now}，直连 {label}）"
                        )
                        next_brain = f"{dom_m} ({label}·{'muted' if en_ui else '静音'})"
                    elif probe.provider == "domestic" and eff_now != "domestic":
                        label = domestic_model_label(probe.model, probe.tag)
                        run_env = (
                            f"Local offline / overseas unreachable ({label} fallback engaged)"
                            if en_ui
                            else f"本机断梯/海外不可达（{label} 自动兜底）"
                        )
                        next_brain = f"{probe.model or probe.provider} ({probe.tag})"
                    else:
                        run_env = ("Local, directly online" if en_ui else "本机在线直连") + " · " + describe_access(probe, en_ui)
                        next_brain = f"{probe.model or probe.provider} ({probe.tag})"
                        from app.subscription_fallback import forecast
                        next_brain = forecast(self, probe, next_brain, en_ui)
                    if en_ui:
                        eff_label_map = {
                            "low": "Low tier locked",
                            "medium": "Medium tier locked",
                            "high": "High tier locked",
                            "xhigh": "XHigh tier locked",
                        }
                        tier_note = (
                            f" ({eff_label_map[ch.sticky_effort]})"
                            if ch.sticky_effort in eff_label_map
                            else (" (High tier locked)" if ch.sticky_high_tier else "")
                        )
                    else:
                        eff_label_map = {"low": "低档锁定", "medium": "中档锁定", "high": "高档锁定", "xhigh": "极高档锁定"}
                        tier_note = (
                            f"（{eff_label_map[ch.sticky_effort]}）"
                            if ch.sticky_effort in eff_label_map
                            else ("（高档锁定）" if ch.sticky_high_tier else "")
                        )
                    mode_lbl = get_mode_label(eff_now) + tier_note
                    if en_ui:
                        prev_line = (
                            f"Last turn executed by: {ch.last_actual_model} ({ch.last_actual_tag})"
                            if ch.last_actual_tag
                            else "Last turn executed by: no model inference yet in this session"
                        )
                        status_reply = (
                            f"Runtime: {run_env}\n"
                            f"Channel mode: {mode_lbl} | Next turn handled by: {next_brain}\n"
                            f"{prev_line}"
                        )
                    else:
                        prev_line = (
                            f"上一轮实际执行：{ch.last_actual_model} ({ch.last_actual_tag})"
                            if ch.last_actual_tag
                            else "上一轮实际执行：本会话尚未触发模型推理"
                        )
                        status_reply = (
                            f"当前运行端：{run_env}\n"
                            f"当前通道模式：{mode_lbl} | 下一轮默认接单：{next_brain}\n"
                            f"{prev_line}"
                        )
                    ch.last_active = time.monotonic()
                    self._emit_status(f"{ch_prefix}在线 · {mode_lbl}", channel=ch.name)
                    on_done(status_reply)
                    return

                force_once_mode: str | None = access.mode if access else None
                force_once_effort: str | None = None
                for prefix, mname in (
                    ("/orchestra", "orchestra"),
                    ("/ds", "domestic"),
                    ("/deepseek", "domestic"),
                    ("/gpt", "gpt"),
                    ("/codex", "gpt"),
                    ("/sonnet", "sonnet"),
                    ("/claude", "claude"),
                    ("/opus", "claude"),
                    ("/gemini", "gemini"),
                    ("/agy", "gemini"),
                    ("/auto", "auto"),
                ):
                    if control_text.lower() == prefix or control_text.lower().startswith(prefix + " "):
                        ch.clear_routing_context(keep_dialogue=True)
                        if mname == "auto":
                            ch.access_route = None
                            ch.selected_model = None
                            ch.sticky_mode = None
                            ch.sticky_high_tier = False
                            ch.sticky_effort = None
                            if ch.name == "desktop":
                                self._mode = "auto"
                                self._emit_mode("auto")
                            force_once_mode = "auto"
                        else:
                            force_once_mode = mname
                            force_once_effort = extract_explicit_effort(control_text)
                        parts = user_utterance.split(maxsplit=1)
                        stripped_body = parts[1] if len(parts) == 2 else ""
                        if not stripped_body and not attachments:
                            lbl = MODE_LABELS.get(mname, mname.upper()) if get_lang() != "en" else get_mode_label(mname)
                            self._emit_status(f"{ch_prefix}在线 · {lbl}", channel=ch.name)
                            if mname == "auto":
                                on_done(format_switch_reply("auto"))
                            else:
                                ch.sticky_mode = mname
                                ch.access_route = None
                                ch.selected_model = None
                                ch.sticky_high_tier = False
                                ch.sticky_effort = None
                                on_done(format_switch_reply(mname))
                            return
                        user_utterance = stripped_body or "请帮我看看附带的图片/文件。"
                        text = f"{wrapper_prefix}{user_utterance}" if wrapper_prefix else user_utterance
                        break

                if intent and intent.action in ("switch_model", "restore_auto"):
                    force_once_mode, force_once_effort, choice, receipt, body = await self._route_switch(
                        ch, intent, control_text, user_utterance, tainted_turn,
                    )
                    if receipt and not body and not attachments:
                        return on_done(receipt)
                    if body or attachments:
                        if scope_prompt == user_utterance:
                            scope_prompt = body
                        user_utterance = body
                        text = wrapper_prefix + body

                game_active, game_reason = game_state if game_state is not None else is_fullscreen_or_game_active()
                if checkpoint is not None:
                    scope_prompt, text, immediate = await self._restore_request(
                        ch, checkpoint, attachments, wrapper_prefix, recovery)
                    user_utterance = scope_prompt
                if not game_active:
                    self._flush_pending_ledger_reset(ch)
                guard_alerts = self._cold_turn_alerts(ch, game_active)
                recent_handoff = ""
                requested = force_once_mode if force_once_mode is not None else ch.sticky_mode
                effective_mode = requested or channel_mode(ch, self._mode)
                explicit_requested_mode = requested if requested and (
                    requested in ("claude", "sonnet", "gpt", "gemini", "orchestra") or requested.startswith("custom:")
                ) else None
                has_audio = not transcribe and any(p.suffix.lower() in AUDIO_EXTS for p in attachments)
                has_image = any(p.suffix.lower() in IMAGE_EXTS for p in attachments)
                sticky_eff_active = (
                    (ch.sticky_effort or ("high" if ch.sticky_high_tier else None))
                    if force_once_mode in (None, ch.sticky_mode)
                    else None
                )
                effective_effort = force_once_effort or sticky_eff_active or (intent.effort if intent else None)
                force_deep = bool(
                    (ch.sticky_high_tier or effective_effort in ("high", "xhigh"))
                    and force_once_mode in (None, ch.sticky_mode)
                    and effective_effort not in ("low", "medium")
                )
                revision = config_revision()
                follow_up = (
                    ch.last_route is not None and not has_audio and (
                        ch.last_turn_interrupted if checkpoint is not None
                        else intent is not None and intent.action == "continue_prev"
                    )
                )
                pinned = access.route if access else ch.access_route if force_once_mode is None else None
                reuse_previous = follow_up and not ch.last_route.access_binding and (checkpoint is not None or (
                    revision == ch.route_config_revision and
                    (not ch.selected_model or ch.last_route.model == ch.selected_model)
                ))
                eff_pre_slot = (
                    "fast"
                    if (effective_mode == "auto" and ch.sticky_effort == "low" and force_once_mode is None)
                    else (
                        intent.slot
                        if intent and intent.action in ("switch_model", "route", "restore_auto", "reset_topic")
                        else None
                    )
                )
                if follow_up and not reuse_previous:
                    eff_pre_slot = ch.last_slot
                route = pinned or (reuse_route_for_quota(
                    ch.last_route, effective_mode, ch.last_slot, ch, allow_quota_shift=not (game_active or has_image),
                ) if reuse_previous else decide_route(
                    "" if getattr(intent, "via", "") == "daily" else text, mode=effective_mode, has_attachments=bool(attachments), has_audio=has_audio,
                    force_deep=force_deep, explicit_effort=effective_effort, preclassified_slot=eff_pre_slot,
                    selected_model=ch.selected_model if force_once_mode is None else choice,
                    session=ch, has_image=has_image, allow_quota_shift=not game_active, allow_unconfigured_audio=allow_unconfigured_audio,
                ))
                if intent and intent.action == "route" and not reuse_previous and ch.last_route and not ch.sticky_mode:
                    if time.monotonic() - ch.last_active > 600:
                        old_topic_key = getattr(ch, "last_topic_key", "topic:0")
                        old_nonce = getattr(ch, "session_nonce", "")
                        ch.advance_topic()
                        self._cleanup_scope(ch.name, old_topic_key, old_nonce, protected_paths=attachments)
                vault_cards = match_vault_cards(user_utterance or text, max_cards=2, allow_fts=not reuse_previous)
                drawer_prefetch_ctx = _prefetch_memory_drawer_context(
                    user_utterance or text,
                    engine=self._memory_tree_engine,
                    reference_date=self._memory_tree_ref_date,
                )
                try:
                    unlit_hint = build_unlit_skill_hint(user_utterance or text)
                except Exception:
                    unlit_hint = ""
                if extra_hint := "\n".join(filter(None, (unlit_hint, format_pending_diplomat_hint(ch)))):
                    drawer_prefetch_ctx = f"{drawer_prefetch_ctx}\n{extra_hint}".strip()

                recordings = None
                if transcribe:
                    recordings, context, failed = await self._recording_context(ch, attachments)
                    if failed:
                        return on_done(_l(f"录音未能完整转写（{failed}），本次未提交。请检查文件和离线语音识别后重试。",
                                          f"Audio transcription incomplete ({failed}). Nothing submitted. Check the files and offline recognition."))
                    text += context
                    attachments = [p for p in attachments if p.suffix.lower() not in AUDIO_EXTS]
                core_snap = {} if game_active else _snapshot_core_files(self._ring0_guard)

                t0 = time.monotonic()
                initial_tag = ""
                was_interrupted, ch.paused_revision = ch.last_turn_interrupted, None
                ch.last_turn_interrupted = False
                prev_att_state = (list(ch.recent_attachments), dict(ch.recent_attachment_meta), ch.last_attachment_outcome)
                style_policy = resolve_turn_style_policy(control_text, channel=ch.name, data_dir=self._journal_data_dir(), session=ch, may_rewrite=not (tainted_turn or game_active or diplomatic))
                if ch.name == "desktop":
                    actions = desktop_actions.DesktopTurn(self._journal_data_dir(), supervised=True)
                    actions.project_dirs = tuple(ch.active_project_dirs)
                    actions.submitted_at = t_submit  # type: ignore[attr-defined]
                    actions.lang = get_lang(actions.base)
                    actions.approve = getattr(self, "approve_owner_push", None)
                    actions.stop = stop
                    if not (tainted_turn or diplomatic or checkpoint or voice_without_transcript):
                        actions.approve_native = getattr(self, "approve_native", None)
                    action_token = desktop_actions.CURRENT.set(actions)
                execution_options = {
                    "interactive_task": (actions.key if actions else uuid4().hex) if ch.name in ("desktop", "mobile") else "",
                    "style_policy": style_policy,
                    "scope_prompt": scope_prompt,
                    "drawer_context": drawer_prefetch_ctx,
                    "game_active": game_active,
                    "game_reason": game_reason,
                    "game_checked": True,
                    "user_text": original_user_text,
                    "tainted": tainted_turn or checkpoint is not None or isinstance(diplomatic, GenerationPlan),
                    "checkpoint_allowed": not (tainted_turn or voice_without_transcript or diplomatic),
                }
                if recordings is not None:
                    execution_options.update(recordings=recordings, checkpoint_allowed=False)
                if checkpoint:
                    execution_options.update(checkpoint=checkpoint, include_history=immediate)
                if stop and not diplomatic:
                    execution_options["stop"] = stop
                if on_partial and not (diplomatic or checkpoint or voice_without_transcript):
                    execution_options["on_partial"] = on_partial
                try:
                    full_reply, actual_route = await self._execute_with_fallback(
                        ch,
                        text,
                        route,
                        vault_cards,
                        guard_alerts,
                        attachments,
                        recent_handoff,
                        **execution_options,
                    )
                    updates = turn_updates.CURRENT.get()
                    if updates and updates.used_host:
                        style_policy = replace(style_policy, may_rewrite=False)
                        execution_options["tainted"] = True
                    if updates is not None and updates.received:
                        # Do not reinterpret a delta as a session change, a confirmation or a retry of the original.
                        if not full_reply.strip() or (ESCALATE_INLINE_RE.search(full_reply) and not _strip_escalate_tags(full_reply)):
                            raise turn_updates.UpdateFailed
                        scope_prompt = "\n".join([scope_prompt, *updates.history])
                        execution_options["tainted"] = tainted_turn = True
                        style_policy = replace(style_policy, may_rewrite=False)
                    initial_tag = actual_route.tag
                    # 若极速模型自判难度超标输出 [ESCALATE:...]，跨模式通用拦截并同族无感升档重算
                    esc_m = ESCALATE_RE.search(full_reply) if (
                        not (updates and (updates.received or updates.used_host)) and not game_active
                        and not actual_route.access_binding and not actual_route.subscription_origin and actual_route.provider != "domestic"
                        and (not actions or actions.can_escalate(actual_route.provider, full_reply))
                    ) else None
                    if esc_m and len(full_reply.strip()) < 100:
                        esc_target = esc_m.group(1).lower()
                        esc_route = build_escalated_route(
                            esc_target, family_mode=effective_mode, session=ch,
                            allow_quota_shift=not (has_image or has_audio),
                        )
                        if (
                            esc_route.provider != actual_route.provider
                            or esc_route.model != actual_route.model
                            or esc_route.effort != actual_route.effort
                        ):
                            if actions and actions.cli_pending:
                                await asyncio.to_thread(actions.rejected)
                            append_blackbox(
                                "极速模型自主请求升档",
                                f"- mode: `{effective_mode}` | from: `{actual_route.tag}` -> to: `{esc_route.tag}` (`{esc_target}`)",
                            )
                            escalated_prompt = (
                                text
                                if esc_route.provider == "orchestra"
                                else f"{text}\n（注：已为你切换至高阶深度模型，请直接给出最终高质量答复，禁止再输出 ESCALATE 标记）"
                            )
                            full_reply, actual_route = await self._execute_with_fallback(
                                ch,
                                escalated_prompt,
                                esc_route,
                                vault_cards,
                                guard_alerts,
                                attachments,
                                recent_handoff,
                                retry_round=1, **execution_options,
                            )

                    # 零裸漏兜底：严禁任何 [ESCALATE:...] 内部暗号暴露给用户
                    if ESCALATE_INLINE_RE.search(full_reply):
                        cleaned_reply = desktop_actions.require_cli_reply(actions, _strip_escalate_tags(full_reply))
                        if not cleaned_reply and actual_route.access_binding and not (actions and actions.rows):
                            raise desktop_actions.NoAnswer
                        if cleaned_reply or (actions and actions.rows):
                            full_reply = cleaned_reply or actions.summary()
                        else:
                            append_blackbox("拦截未消费的 ESCALATE 暗号并强制直答", f"- route: `{actual_route.tag}`")
                            forced_prompt = f"{text}\n（系统强制要求：当前通道无法再升档，严禁输出任何 [ESCALATE:...] 内部标签，请立刻直接用中文回答老板。）"
                            full_reply, actual_route = await self._execute_with_fallback(
                                ch,
                                forced_prompt,
                                actual_route,
                                vault_cards,
                                guard_alerts,
                                attachments,
                                recent_handoff,
                                retry_round=1, **execution_options,
                            )
                            full_reply = _strip_escalate_tags(full_reply)
                            if not full_reply:
                                full_reply = f"收到，{get_owner_title(self._journal_data_dir())}，请发具体文件或补充要求，我直接为您处理。"
                except (Exception, asyncio.CancelledError):
                    if stop and stop.stopped:
                        ch.last_turn_interrupted = was_interrupted
                        # A later "send that file" must not select an abandoned attachment.
                        ch.recent_attachments, ch.recent_attachment_meta, ch.last_attachment_outcome = prev_att_state
                    if self._ring0_guard is not None:
                        try:
                            self._ring0_guard.verify_and_restore(restore=True)
                        except Exception:
                            pass
                    raise
                elapsed = time.monotonic() - t0
                if actual_route.subscription_origin or actual_route.access_binding:
                    style_policy = replace(style_policy, may_rewrite=False)

                model_reply = full_reply
                full_reply, active_ctl = await self._finish_session_proposal(
                    ch, control_text, full_reply, stop=stop, routed=force_once_mode is not None, actual=actual_route,
                    blocked=execution_options["tainted"] or bool(attachments or recordings or diplomatic),
                )
                control_receipt = full_reply != model_reply and force_once_mode is None
                if control_receipt:
                    style_policy = replace(style_policy, may_rewrite=False)

                if actual_route.provider in ("agy", "codex", "orchestra"):
                    touched_core = _detect_and_revert_core_changes(
                        core_snap, guard=self._ring0_guard,
                    )
                else:
                    touched_core = []

                if touched_core:
                    append_blackbox(
                        f"核心准则修改已拦截 [{ch.name}]",
                        f"- 已恢复 `{', '.join(touched_core)}`",
                    )
                    full_reply = (
                        f"已恢复刚才触及的核心文件（{', '.join(touched_core)}）。"
                        "请在本机桌面用 /evolve 描述修改，审计通过后即可确认合入。"
                    )

                host_completed = control_receipt or bool(updates and updates.used_host)
                if full_reply != model_reply and isinstance(runner := ch.runners.get(actual_route.provider), CodexRunner):
                    runner.record_host_reply(model_reply, full_reply)
                if actions and not touched_core and not host_completed:
                    proposal = full_reply
                    full_reply = await asyncio.to_thread(actions.cli_proposal, full_reply, actual_route.provider, execution_options["tainted"])
                    host_completed = full_reply != proposal
                    if host_completed and isinstance(runner := ch.runners.get(actual_route.provider), CodexRunner):
                        runner.record_host_reply(proposal, full_reply)
                if not (execution_options["tainted"] or touched_core or diplomatic or control_receipt) and (staged := await asyncio.to_thread(finish_peer_tool_proposal, ch, full_reply)):
                    full_reply = staged
                ch.last_turn_had_action = bool(
                    getattr(ch, "last_turn_had_action", False)
                    or (actions and (actions.rows or actions.uncertain))
                    or host_completed
                    or getattr(ch, "unresolved_action", None)
                    or getattr(ch, "pending_diplomat", None)
                    or getattr(ch, "pending_evolution", None)
                )

                if ch.name == "mobile":
                    from app.wechat_output import protect_media_reply
                    full_reply = protect_media_reply(full_reply)
                disclosure_line = ""
                if explicit_requested_mode and not pinned and not is_route_matching_mode(actual_route, explicit_requested_mode):
                    requested_label = get_mode_label(explicit_requested_mode)
                    if ch.last_fallback_reason:
                        fb_reason = ch.last_fallback_reason
                    elif has_audio:
                        fb_reason = "原声语音条需调用原生多模态听觉通道"
                    elif actual_route.provider == "domestic":
                        fb_reason = "海外代理未连通自动切国内通道"
                    else:
                        fb_reason = "目标通道自动降级"
                    disclosure_line = f"（实况说明：您指定了 {requested_label}，因{fb_reason}，本条实际由 {actual_route.tag} 代答。）"

                if updates and updates.local_menu == full_reply:
                    return await task_recovery.deliver_selection(ch, full_reply, on_done, updates, actions)
                ch.turn_count += 1
                if active_ctl is None:
                    ch.last_route = actual_route.subscription_origin or actual_route
                    ch.route_config_revision = revision
                    if not follow_up:
                        ch.last_slot = intent.slot if intent else "fast"
                if not active_ctl or active_ctl.get("action") != "reset_topic":
                    ch.recent_dialogue.append((scope_prompt, full_reply))
                    del ch.recent_dialogue[:-3]
                ch.last_active = time.monotonic()
                if not game_active:
                    self._flush_pending_ledger_reset(ch)
                if not game_active and not ch.pending_ledger_reset:
                    try:
                        ledger = self._ensure_ledger()
                        agy_runner = ch.runners.get("agy")
                        sess_ref = (
                            (agy_runner._conversation_id or "")
                            if actual_route.provider == "agy" and isinstance(agy_runner, AgyRunner)
                            else ""
                        )
                        new_seq, _ = ledger.append_turn(
                            origin="local",
                            channel=ch.name,
                            engine=actual_route.provider,
                            model=str(actual_route.model or actual_route.provider),
                            user_text=scope_prompt,
                            assistant_text=full_reply,
                            recall_scope=task_recovery.recall_scope(ch, origin) if execution_options["checkpoint_allowed"] and not attachments else "",
                            session_ref="" if host_completed else sess_ref,
                        )
                        if actual_route.provider == "agy" and sess_ref:
                            fam = self._route_family(actual_route)
                            prev_sess = ledger.get_session(ch.name, fam)
                            base_tok = (
                                int(prev_sess.get("est_context_tokens") or 0)
                                if prev_sess.get("conversation_id") == sess_ref
                                else 2500
                            )
                            new_est = base_tok + estimate_tokens(scope_prompt) + estimate_tokens(full_reply)
                            # Keep other channels and host-only replies visible to the next delta.
                            seen = agy_runner.handoff_seq
                            if seen is None or seen == new_seq - 1:
                                seen = new_seq - int(host_completed)
                            ledger.save_session(
                                ch.name,
                                fam,
                                conversation_id=sess_ref,
                                last_seq_seen=seen,
                                est_context_tokens=new_est,
                            )
                            if new_est >= self.settings.soft_context_tokens:
                                self._schedule_background_compaction(ch.name, fam)
                        self._schedule_cloud_context_sync()
                    except Exception:
                        pass
                route_badge = (
                    f"{initial_tag}→{actual_route.tag}"
                    if initial_tag and actual_route.tag != initial_tag
                    else actual_route.tag
                )
                ch.last_actual_tag = route_badge
                ch.last_actual_model = str(actual_route.model or actual_route.provider)
                ch.last_actual_reason = actual_route.reason
                if self._any_alive() and self._has_session_event is not None:
                    self._has_session_event.set()

                provenance_line = format_model_signature(actual_route.model, actual_route.tag) if ch.name == "mobile" else ""
                logged_reply = "\n".join(filter(None, (full_reply, disclosure_line or provenance_line)))
                if actual_route.subscription_origin and not disclosure_line:
                    disclosure_line = _l(f"本轮由 {actual_route.model} API 接管。", f"Answered via {actual_route.model} API.")
                cards_str = ", ".join(f for f, _ in vault_cards) if vault_cards else "无"
                src_tag = "iPhone" if ch.name == "mobile" else "HUD"
                metrics = " | ".join(getattr(actions, "cli_timings", ()))
                metrics += getattr(updates, "delegation_metrics", "")
                if updates and updates.received:
                    metrics += f" additions={len(updates.history)} followups={updates.boundaries}"
                with suppress(OSError, ValueError):
                    append_blackbox(
                        f"{src_tag} [{route_badge}] ({elapsed:.1f}s)",
                        f"- Intent: {getattr(intent, 'via', 'local')}/{getattr(intent, 'slot', 'direct')} | {metrics}\n"
                        f"- **Channel**: `{ch.name}` | **Route**: `{actual_route.reason}` | 胶囊: `{cards_str}` | Turn: `{ch.turn_count}`\n"
                        f"- **User**: {original_user_text if force_once_mode is not None else text}\n- **Full Reply**:\n\n{logged_reply}",
                    )
                mode_tag = f"AUTO→{route_badge}" if effective_mode == "auto" else route_badge
                if stop:
                    stop.route_label = mode_tag
                self._emit_status(f"{ch_prefix}在线 · {mode_tag} ({elapsed:.1f}s)", channel=ch.name)
                if isinstance(diplomatic, GenerationPlan):
                    on_done(finish_generation(ch, diplomatic, full_reply))
                else:
                    delivered = desktop_actions.deliver(
                        actions, full_reply, finalize_channel_delivery,
                        style_policy=style_policy, channel=ch.name, data_dir=self._journal_data_dir(),
                        disclosure=disclosure_line, provenance=provenance_line if force_once_mode and not disclosure_line else "",
                    )
                    if ch.name == "mobile" and hasattr(delivered, "wechat"):
                        delivered.turn_badge = f"{mode_tag} ({elapsed:.1f}s)"
                    accepted = on_done(delivered) is not False
                    if accepted and not (ch.last_turn_interrupted or touched_core or (actions and actions.uncertain)
                                         or (stop and stop.stopped)):
                        if actions:
                            await asyncio.to_thread(actions.returned)
                        if checkpoint:
                            with suppress(OSError, ValueError):
                                task_recovery.retire(checkpoint, ch.name, self._journal_data_dir())

            except ProjectSelectionError as exc:
                task_path.fault("blocked")
                on_done(str(exc))
            except UnavailableSelection as exc:
                task_path.fault("blocked")
                with suppress(OSError, ValueError):
                    append_blackbox(f"会话设置 [{ch.name}]", "- unchanged · " + ("ambiguous" if exc.choices else "unavailable"))
                on_done(exc.reply(_l))
            except desktop_actions.NoAnswer as exc:
                blocked = isinstance(exc, desktop_actions.PermissionBlocked)
                task_path.fault("blocked" if blocked else "unknown")
                if (trace := task_path.CURRENT.get()) is not None:
                    trace.finish("failed" if blocked else "unknown")
                with suppress(OSError, ValueError):
                    append_blackbox(f"本轮中断 [{ch.name}]", f"- {type(exc).__name__}")
                # Keep a partial response out of the transcript, style pass and session controls.
                ch.last_turn_interrupted = True
                if _detect_and_revert_core_changes(core_snap, guard=self._ring0_guard):
                    return on_done(_l("已恢复受保护文件，请检查其他操作结果。", "Protected files restored. Check other actions."))
                if blocked:
                    if ch.name == "mobile":
                        return on_done(_l("这一步需要额外权限，未取得本次授权，任务已停止。",
                                          "Stopped. The additional permission was not granted."))
                    if actions:
                        await asyncio.to_thread(actions.interrupted)
                    return on_done(_l("这一步需要在桌面单次授权，未获授权，任务已停下。此前已执行的操作不会撤销。",
                                      "This step needed desktop approval. The task stopped. Prior actions were not undone."))
                if isinstance(exc, turn_updates.UpdateFailed):
                    if actions:
                        await asyncio.to_thread(actions.interrupted)
                    return on_done(_l("没能确认补充内容已完整处理。已停在这里，请先核对之前的操作，避免重复执行。",
                                      "I couldn't verify the update. Check any prior actions before retrying."))
                if ch.name == "mobile" and (pending := turn_updates.CURRENT.get()) and pending.incomplete_write:
                    return on_done(task_recovery.held_reply(pending.incomplete_write, get_lang() == "en"))
                if ch.name == "mobile" and ch.paused_revision:
                    return on_done(_l("未收到完整答复，回复「继续」即可接上。", "No final reply. Reply “resume” to continue."))
                on_done(await asyncio.to_thread(actions.interrupted) if actions else _l(
                    "还没有完整答复。请先核对执行结果，避免重复操作。",
                    "No final reply. Check the outcome before resubmitting."))
            except BrainNotReadyError as exc:
                task_path.fault()
                append_blackbox(f"大脑未点火引导 [{ch.name}]", "- core.brain 未点亮：已引导用户前往驾驶舱完成「管家激活」")
                self._emit_status("待机 · 大脑未点火", channel=ch.name)
                on_done(str(exc) or brain_not_ready_message())
            except Exception as exc:
                err_msg = str(exc)
                append_blackbox(f"执行报错 [{ch.name}]", f"- input: `{text}`\n- error: `{err_msg}`")
                self._emit_status("执行异常", channel=ch.name)
                on_error(clamp_boss_view(err_msg, 5))
            finally:
                turn_control.ORIGIN.reset(origin_token)
                if action_token is not None:
                    actions.closed = True
                    if not (stop and stop.stopped):
                        ch.cash_receipt = getattr(actions, "cash_receipt", None)
                        ch.unresolved_action = actions.resume_key()
                    desktop_actions.CURRENT.reset(action_token)
                ch.busy = False
                self._emit_busy(self._any_busy())

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._close_all(), self._loop)
            try:
                fut.result(timeout=6.0)  # the warm CLI itself has a four second close grace
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._ledger is not None:
            self._ledger.close()
        if self._owned_tmp_ledger_dir is not None:
            shutil.rmtree(self._owned_tmp_ledger_dir, ignore_errors=True)
            self._owned_tmp_ledger_dir = None
        if not self._loop.is_running() and not self._loop.is_closed():
            self._loop.close()
