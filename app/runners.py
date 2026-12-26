"""本地 CLI、国内 API 与 OpenAI 水闸的会话驱动。"""

from __future__ import annotations

from contextvars import ContextVar

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from app import config, desktop_actions, model_sync
from app.api_tool_loop import plain_api_reply, run_api_tool_loop
from app.turn_control import open_model_request, watch_response
from app.cli_stream import PREVIEW
from app.agy_warm_pool import AgySessionKey, AgyWarmError, AgyWarmPool, live_agy_conversation_ids
from app.game_guard import run_agy_async as _native_run_agy_async
from app.policy import ButlerPolicy, codex_windows_exec_args
from app.router import RouteDecision, domestic_model_label
from app.subscription_signals import FailureSignal, SubscriptionRejected, reject_before_work
from app.transcript import ApiConversation, format_turn
from core.agy_janitor import register_jarvis_agy_session, retire_jarvis_agy_session
from core.agy_quota import AgyQuotaExhaustedError, is_agy_quota_429
from core.file_store import atomic_write_text
from core.persona import compile_persona
from core.isolation_guard import Ring0IntegrityGuard
from core.paths import ROOT_DIR, find_python_cli, get_dashboard_dir, get_data_dir, get_memory_dir, require_plain_path, safe_project_workspace_dirs
from core.settings import get_setting
from core.skill_governance import compute_scope_skill_index_hash, ensure_butler_runtime_isolated
from core.toolchain import refresh_windows_path_env
from core.triage_guard import extract_unpasted_text

# 从 app.backends 动态解析已有的运行钩子。


_AGY_PATH_START = r"(?:[a-z]:[\\/]|[\\/]|(?:\.[\\/])?(?:app|core|scripts)[\\/])"
_AGY_REPO_REFERENCE_RE = re.compile(
    rf"(?P<quote>[`'\"])(?P<quoted>{_AGY_PATH_START}[^\r\n]*?)(?P=quote)"
    r"|(?<![a-z0-9_./\\:-])(?:"
    rf"(?P<bare>{_AGY_PATH_START}[^\s`'\"<>|,;，；。！？、()（）【】]*)"
    r"|(?P<repo>jarvis[_ -]os|(?:\.[\\/])?(?:agents\.md|jarvis_ctl(?:\.py)?))(?![a-z0-9_-]|\.[a-z0-9_.-]))",
    re.IGNORECASE,
)
_AGY_SWEEP_LOCK = threading.Lock()
_last_agy_sweep: float | None = None


def _sweep_retired_agy_sessions() -> None:
    from app.game_guard import is_fullscreen_or_game_active
    from scripts.memory_guard import run_agy_brain_janitor

    if is_fullscreen_or_game_active()[0]:
        return
    report = run_agy_brain_janitor()
    if error := report.get("error"):
        logging.getLogger(__name__).warning("Antigravity janitor failed (%s)", error)


def _schedule_agy_brain_sweep() -> None:
    global _last_agy_sweep
    if os.environ.get("JARVIS_TEST_MODE") == "1":
        return
    with _AGY_SWEEP_LOCK:
        now = time.monotonic()
        if _last_agy_sweep is not None and now - _last_agy_sweep < 600:
            return
        threading.Thread(target=_sweep_retired_agy_sessions, name="JarvisAgyJanitor", daemon=True).start()
        _last_agy_sweep = now


def _is_repo_path(candidate: Path, root: Path, *, excluded: Sequence[Path] = ()) -> bool:
    """Recognize a repository path without resolving arbitrary external paths."""
    try:
        absolute = candidate.expanduser().absolute()
        lexical = Path(os.path.normpath(absolute))
        if lexical.is_relative_to(root) and not any(lexical.is_relative_to(path) for path in excluded):
            return absolute.resolve().is_relative_to(root)
    except (OSError, RuntimeError, ValueError):
        pass
    return False


def _work_dirs(data_dir: Path):
    """Grant a durable work area, never the entire installed profile or engine."""
    work = require_plain_path(data_dir / "workspace")
    work.mkdir(parents=True, exist_ok=True)
    return [p for p in (get_memory_dir(data_dir), get_dashboard_dir(data_dir), work) if p.is_dir()]


def resolve_agy_execution_cwd(
    prompt: str, extra_dirs: Sequence[Path] = (), attachments: Sequence[Path] = (),
    *, project_dirs: Sequence[str | Path] = (),
) -> Path:
    """Keep normal chats in the Butler runtime and honor explicit project roots."""
    allowed = safe_project_workspace_dirs(project_dirs)
    return Path(allowed[0]) if allowed else ensure_butler_runtime_isolated()


def _needs_agy_repo_access(prompt: str, attachments: Sequence[Path]) -> bool:
    root = ROOT_DIR.resolve()
    for token in _AGY_REPO_REFERENCE_RE.finditer(extract_unpasted_text(prompt)):
        if token.group("repo"):
            return True
        path = Path((token.group("quoted") or token.group("bare")).replace("\\", "/"))
        if _is_repo_path(root / path, root):
            return True
    staging_dir = Path(os.path.normpath(config.ATTACH_DIR.expanduser().absolute()))
    staging_dirs = (root / "app" / ".attachments", staging_dir)
    return any(_is_repo_path(Path(candidate), root, excluded=staging_dirs) for candidate in attachments)


def agy_topic_key(project_dirs: Sequence[str | Path], topic_key: str) -> str:
    if not project_dirs:
        return topic_key
    normalized = "|".join(sorted(str(directory) for directory in project_dirs))
    return "proj:" + hashlib.sha1(normalized.encode("utf-8"), usedforsecurity=False).hexdigest()[:10]


def _install_agy_persona(cwd: Path, text: str) -> None:
    path = require_plain_path(cwd / "AGENTS.md")
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except FileNotFoundError:
        pass
    atomic_write_text(path, text)


def _codex_persona_args(model: str, *, text: str | None = None) -> list[str]:
    # JSON string escapes are valid TOML basic-string escapes. Keep non-ASCII
    # characters literal so astral characters never become surrogate escapes.
    if text is None:
        text = compile_persona(model_hint=model).text
    instructions = json.dumps(text, ensure_ascii=False).replace("\x7f", r"\u007f")
    return [
        "-c", 'personality="none"', "-c", 'service_tier="priority"',
        "-c", f"developer_instructions={instructions}", *codex_windows_exec_args(),
    ]


def _prepend_python_dir_to_env(env: dict[str, str]) -> None:
    try:
        py_cli = find_python_cli()
        if py_cli:
            py_dir = str(Path(py_cli).resolve().parent)
            if Path(py_dir).is_dir():
                cur_path = env.get("PATH") or ""
                env["PATH"] = f"{py_dir}{os.pathsep}{cur_path}" if cur_path else py_dir
    except Exception:
        pass


def _reconcile_route_with_catalog(
    route: RouteDecision,
    available: Sequence[str] | None = None,
) -> RouteDecision:
    if route.access_binding or route.provider not in ("agy", "codex") or not route.model:
        return route
    catalog = list(available) if available is not None else model_sync.get_catalog_models(route.provider)
    if not catalog:
        return route
    reconciled = model_sync.resolve_cli_model(route.provider, route.model, route.model_policy, available=catalog)
    if not reconciled or reconciled == route.model:
        return route
    from app.brain_config import get_provider_display_tag

    new_tag = get_provider_display_tag(route.provider, reconciled, route.effort)
    new_reason = route.reason.replace(route.model, reconciled) if route.model in route.reason else route.reason
    return replace(route, model=reconciled, tag=new_tag, reason=new_reason)


class AgyRunner:
    """驱动本机 Antigravity CLI（Gemini 3.8 Flash / Gemini 4 Neon / Claude Opus 5.5 账号态）。"""

    def __init__(
        self, ring0_guard: Ring0IntegrityGuard | None = None, *, seal_path: Path | None = None,
        enable_warm_pool_in_test: bool = False,
    ) -> None:
        self._lineage_seal_path = seal_path
        self._conversation_id: str | None = None
        self._one_off_conversation_id: str | None = None
        self._conversation_scope: tuple | None = None
        self.handoff_seq: int | None = None
        self._conversation_key: AgySessionKey | None = None
        self._model_family: str = "gemini"
        self._active_in_ram: bool = False
        self._active_proc: asyncio.subprocess.Process | None = None
        self._loaded_cards: dict[str, str] = {}
        self._warm_pool = AgyWarmPool(capacity=1, idle_seconds=180.0)
        self._enable_warm_pool_in_test = enable_warm_pool_in_test
        self._reset_epoch = 0
        self._ring0_guard: Ring0IntegrityGuard | None = ring0_guard
        self.last_ring0_restored: list[str] = []
        self.last_timing: dict[str, Any] = {}
        self.last_effective_route: RouteDecision | None = None

    @property
    def is_alive(self) -> bool:
        return self._active_in_ram

    def has_live_process(self) -> bool:
        return self._warm_pool.has_live_session() or (
            self._active_proc is not None and self._active_proc.returncode is None
        )

    def bind_persisted(self, conv_id: str | None, family: str) -> None:
        clean_id = (conv_id or "").strip() or None
        if self._conversation_id != clean_id or self._model_family != family:
            self._retire_previous_one_off(clean_id)
            self._conversation_id = clean_id
            self._conversation_scope = None
            self._conversation_key = None
            self._model_family = family
            self._loaded_cards.clear()

    async def park(self) -> None:
        """释放内存进程并保留已持久化的会话指针。"""
        await self._warm_pool.park_async()
        self._active_in_ram = False

    def uses_warm_pool(self, route: RouteDecision) -> bool:
        import app.backends as _b

        run = _b.run_agy_async
        return bool(route.model) and (
            run is _native_run_agy_async or getattr(run, "__module__", "") == "app.config"
        ) and (self._enable_warm_pool_in_test or not _b._is_test_runtime())

    @staticmethod
    def _extra_dirs(
        attachments: Sequence[Path],
        cwd: Path,
        project_dirs: Sequence[str] | None = None,
        *,
        repo_access: bool = False,
        attach_scope_dir: Path | None = None,
        staging_enforced: bool = False,
    ) -> tuple[str, ...]:
        root = ROOT_DIR.resolve()
        scope_resolved = attach_scope_dir.expanduser().resolve() if attach_scope_dir is not None else None
        enforce = bool(staging_enforced or scope_resolved is not None)
        if enforce:
            attachment_dirs: set[Path] = set()
            if scope_resolved is not None and scope_resolved.is_dir():
                attachment_dirs.add(scope_resolved)
        else:
            attachment_dirs = {path.expanduser().resolve().parent for path in attachments}
        if project_dirs is None:
            data_dir = get_data_dir(auto_bootstrap=False)
            directories = {path.resolve() for path in _work_dirs(data_dir)}
        else:
            from app.hud_attachments import resolve_attach_root

            directories = {Path(directory) for directory in project_dirs}
            stage = resolve_attach_root().resolve()
            attachment_dirs = {
                path for path in attachment_dirs
                if path.is_relative_to(stage) or (not enforce and not path.is_relative_to(root))
            }
        directories.update(attachment_dirs)
        directories.discard(cwd)
        directories.discard(root)
        if repo_access and project_dirs is None:
            directories.add(root)
        return tuple(sorted(str(path) for path in directories))

    def _execution_key(
        self,
        route: RouteDecision,
        cwd: Path,
        attachments: Sequence[Path],
        project_dirs: Sequence[str] | None = None,
        *,
        topic_key: str = "default",
        repo_access: bool = False,
        attach_scope_dir: Path | None = None,
        staging_enforced: bool = False,
        persona_hash: str = "",
    ) -> AgySessionKey:
        extra = self._extra_dirs(
            attachments, cwd, project_dirs,
            repo_access=repo_access, attach_scope_dir=attach_scope_dir, staging_enforced=staging_enforced,
        )
        # ACP can expose one model ID with several reasoning levels.
        topic = agy_topic_key(project_dirs or (), topic_key)
        return (route.model or "", extra, str(cwd), f"{compute_scope_skill_index_hash(cwd)}:{persona_hash}",
                topic, route.effort or "")

    @staticmethod
    def _agent_env(data_dir: Path) -> dict[str, str]:
        import app.backends as _b

        proxy_env = _b.resolve_working_proxy_env(os.environ)
        child_env = _b.build_sanitized_agent_env(base_env=proxy_env)
        child_env["JARVIS_DATA_DIR"] = str(data_dir)
        child_env["JARVIS_MANAGED_TURN"] = "1"
        _prepend_python_dir_to_env(child_env)
        return child_env

    async def prewarm(
        self,
        route: RouteDecision,
        topic_key: str,
        *,
        still_idle: Callable[[], bool] | None = None,
        attach_scope_dir: Path | None = None,
    ) -> None:
        """Only the default Butler workspace is predictable before the next message."""
        import app.backends as _b

        if route.provider != "agy" or self.has_live_process() or not self.uses_warm_pool(route):
            return
        route = _reconcile_route_with_catalog(route)
        epoch = self._reset_epoch

        def prepare():
            refresh_windows_path_env()
            exe = _b._find_agy_exe()
            if not exe:
                return None
            cwd = resolve_agy_execution_cwd("", attachments=[], project_dirs=())
            data_dir = get_data_dir(auto_bootstrap=False)
            persona = compile_persona(data_dir)
            key = self._execution_key(
                route, cwd, [], topic_key=topic_key,
                attach_scope_dir=attach_scope_dir, staging_enforced=True, persona_hash=persona.session_hash,
            )
            return exe, cwd, persona, key, self._agent_env(data_dir)

        plan = await asyncio.to_thread(prepare)
        if not plan or self.has_live_process() or epoch != self._reset_epoch or (still_idle and not still_idle()):
            return
        exe, cwd, persona, key, env = plan
        if not _b._is_test_runtime():
            from app.game_guard import check_agy_ready
            check_agy_ready()
        _install_agy_persona(cwd, persona.session_text)
        resume_id = self._warm_pool.parked_conversation_id(key) or (
            self._conversation_id if self._conversation_key == key else None
        )
        await self._warm_pool.prewarm(
            key, exe=exe, env=env, enforce_guards=not _b._is_test_runtime(),
            resume_conversation_id=resume_id, interactive=True,
        )

    def warm_conversation_id(
        self, route: RouteDecision, attachments: list[Path] | None = None, *, prompt: str = "",
        project_dirs: Sequence[str | Path] = (), topic_key: str = "default",
        attach_scope_dir: Path | None = None, staging_enforced: bool = False,
    ) -> str | None:
        if not self.uses_warm_pool(route):
            return None
        route = _reconcile_route_with_catalog(route)
        paths = attachments or []
        cwd = resolve_agy_execution_cwd(prompt, attachments=paths, project_dirs=project_dirs)
        allowed_dirs = safe_project_workspace_dirs(project_dirs) if project_dirs else None
        key = self._execution_key(
            route, cwd, paths, allowed_dirs or None, topic_key=topic_key,
            repo_access=_needs_agy_repo_access(prompt, paths),
            attach_scope_dir=attach_scope_dir,
            staging_enforced=staging_enforced,
            persona_hash=compile_persona().session_hash,
        )
        return self._warm_pool.conversation_id(key)

    async def ask(
        self,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
        *,
        on_progress: Callable[[str], None] | None = None,
        warm_handoff: Callable[[str | None], str] | None = None,
        dialogue_family: str = "",
        scope_prompt: str | None = None,
        scope_attachments: Sequence[Path] | None = None,
        project_dirs: Sequence[str | Path] = (),
        topic_key: str = "default",
        attach_scope_dir: Path | None = None,
        staging_enforced: bool = False,
        game_checked: bool = False,
    ) -> str:
        import app.backends as _b

        t_ask_enter = time.monotonic()
        self.handoff_seq = None
        if not game_checked:
            game_on, game_reason = _b.is_fullscreen_or_game_active()
            if game_on:
                raise _b.GameGuardActiveError(f"GameGuard 已拦截本地 Antigravity CLI ({game_reason})。")
        refresh_windows_path_env()
        exe = _b._find_agy_exe()
        if not exe:
            raise SubscriptionRejected(FailureSignal("unavailable"), "未找到本机 agy.exe。")

        route = _reconcile_route_with_catalog(route)
        self.last_effective_route = route
        current_prompt = prompt if scope_prompt is None else scope_prompt
        attachments = [path.expanduser().resolve() for path in attachments or []]
        access_attachments = attachments if scope_attachments is None else [
            Path(path).expanduser().resolve() for path in scope_attachments
        ]
        allowed_dirs = safe_project_workspace_dirs(project_dirs)
        cwd = resolve_agy_execution_cwd(current_prompt, attachments=attachments, project_dirs=allowed_dirs)
        data_dir = get_data_dir(auto_bootstrap=False)
        persona = compile_persona(data_dir)
        model_hint = route.model or route.provider
        if not allowed_dirs:
            _install_agy_persona(cwd, persona.session_text)
        att_block = _b._format_attachment_prompt(attachments, allowed_dirs)

        def turn_for(current: RouteDecision) -> str:
            # Project prompts already include the whole persona. A warm
            # process gets a fresh name even when it predates the rename.
            note = _b._runtime_identity_note(current, seal_path=self._lineage_seal_path,
                                             agent_name="" if allowed_dirs else persona.agent_name)
            return f"{prompt}{att_block}{note}"

        key = self._execution_key(
            route, cwd, attachments, allowed_dirs or None, topic_key=topic_key,
            repo_access=_needs_agy_repo_access(current_prompt, access_attachments),
            attach_scope_dir=attach_scope_dir,
            staging_enforced=staging_enforced,
            persona_hash=persona.session_hash,
        )
        turn_prompt = turn_for(route)
        epoch = self._reset_epoch

        new_card_hashes: dict[str, str] = {}

        def build_payload(conv_id: str | None, loaded_cards: Mapping[str, str]) -> tuple[str, dict[str, str]]:
            nonlocal new_card_hashes
            new_cards = []
            new_card_hashes = {}
            for name, card in vault_cards:
                digest = hashlib.sha256(card.replace("\r\n", "\n").encode("utf-8")).hexdigest()
                if loaded_cards.get(name) != digest:
                    new_cards.append((name, card))
                    new_card_hashes[name] = digest
            handoff = recent_handoff or (warm_handoff(conv_id) if warm_handoff is not None else "")
            if conv_id is None:
                payload = _b.build_cold_start_prompt(
                    turn_prompt, vault_cards=new_cards, guard_alerts=guard_alerts,
                    include_agents=False, recent_handoff=handoff, model_hint=model_hint, include_persona=bool(allowed_dirs),
                    dialogue_family=dialogue_family, project_mode=bool(allowed_dirs),
                )
            else:
                payload = _b.build_continuation_prompt(
                    turn_prompt, new_cards=new_cards, extra_context=handoff,
                    model_hint=model_hint, include_persona=bool(allowed_dirs), project_mode=bool(allowed_dirs),
                )
            return str(payload), new_card_hashes

        # 强制通过 isolation_guard 剥离 .env 全部后台机密，仅保留代理与基础系统运行环境
        child_env = self._agent_env(data_dir)
        self.last_ring0_restored = []
        active_guard = _b._resolve_active_ring0_guard(self._ring0_guard)
        if active_guard is not None:
            try:
                if not getattr(self, "_defer_ring0_to_orchestrator", False):
                    active_guard.sync_host_baseline()
                elif not active_guard.manifest_path.is_file():
                    active_guard.sync_host_baseline()
            except Exception:
                pass
            active_guard.enter_subprocess_guard()

        try:
            # Persisted IDs without a matching runtime scope can still seed a cold turn through the ledger.
            conv_id = self._conversation_id if self._conversation_scope == key[1:] else None
            warm_resume_id = self._conversation_id if self._conversation_key == key else None
            loaded_cards = self._loaded_cards if conv_id else {}
            if self.uses_warm_pool(route):
                t_pool_enter = time.monotonic()
                warm_outcome: tuple[str, str] | None = None
                try:
                    warm_outcome = await self._warm_pool.ask(
                        key, exe=exe, env=child_env, build_payload=build_payload,
                        wall_timeout=_b.CLI_WALL_TIMEOUT_SEC, idle_timeout=_b.CLI_IDLE_TIMEOUT_SEC,
                        enforce_guards=not _b._is_test_runtime(),
                        on_progress=on_progress,
                        resume_conversation_id=warm_resume_id,
                        game_checked=True,
                    )
                except AgyWarmError as exc:
                    if self._conversation_key == key and not self._warm_pool.parked_conversation_id(key):
                        self._conversation_key = None
                    turn = desktop_actions.CURRENT.get()
                    if exc.work_uncertain or (turn and (turn.cli_pending or turn.rows)):
                        # Never resubmit a turn that may have performed an external action.
                        raise
                    if exc.invalid_model:
                        fresh_models = await asyncio.to_thread(self._refresh_models_sync)
                        candidate = _reconcile_route_with_catalog(route, available=fresh_models) if fresh_models else route
                        if epoch != self._reset_epoch:
                            raise asyncio.CancelledError
                        if candidate.model and candidate.model != route.model:
                            route = candidate
                            self.last_effective_route = route
                            model_hint = route.model or route.provider
                            turn_prompt = turn_for(route)
                            key = self._execution_key(
                                route, cwd, attachments, allowed_dirs or None, topic_key=topic_key,
                                repo_access=_needs_agy_repo_access(current_prompt, access_attachments),
                                attach_scope_dir=attach_scope_dir,
                                staging_enforced=staging_enforced,
                                persona_hash=persona.session_hash,
                            )
                            warm_resume_id = self._conversation_id if self._conversation_key == key else None
                            try:
                                warm_outcome = await self._warm_pool.ask(
                                    key, exe=exe, env=child_env, build_payload=build_payload,
                                    wall_timeout=_b.CLI_WALL_TIMEOUT_SEC, idle_timeout=_b.CLI_IDLE_TIMEOUT_SEC,
                                    enforce_guards=not _b._is_test_runtime(),
                                    on_progress=on_progress,
                                    resume_conversation_id=warm_resume_id,
                                    game_checked=True,
                                )
                            except AgyWarmError as retry_exc:
                                if self._conversation_key == key and not self._warm_pool.parked_conversation_id(key):
                                    self._conversation_key = None
                                raise RuntimeError(f"Antigravity ({route.tag}) 执行失败：{retry_exc}") from retry_exc
                        else:
                            raise RuntimeError(f"Antigravity ({route.tag}) 模型不可用：{route.model or 'unknown'}") from exc
                    elif not exc.retry_one_off:
                        raise
                    else:
                        conv_id = None
                        loaded_cards = {}
                if warm_outcome is not None:
                    answer, conv_id = warm_outcome
                    if epoch != self._reset_epoch:
                        raise asyncio.CancelledError
                    if not answer.strip():
                        raise desktop_actions.NoAnswer
                    self._remember_conversation(conv_id, key)
                    self._loaded_cards.update(new_card_hashes)
                    self._active_in_ram = True
                    timing = dict(self._warm_pool.last_timing)
                    if timing:
                        active = desktop_actions.CURRENT.get()
                        origin = getattr(active, "submitted_at", None) if active else None
                        base_t = float(origin) if isinstance(origin, (int, float)) else t_ask_enter
                        preflight_ms = max(0, round((t_pool_enter - base_t) * 1000)) + int(timing.get("prep_ms") or 0)
                        timing["preflight_ms"] = preflight_ms
                        self.last_timing = timing
                        if active and active.supervised:
                            ttft_val = timing.get("ttft_ms")
                            ttft_str = f"{int(ttft_val)}ms" if ttft_val is not None else "none"
                            rss_val = timing.get("rss_mb")
                            rss_str = f"{rss_val:.1f}MB" if isinstance(rss_val, (int, float)) else "na"
                            active.cli_timings.append(
                                f"agy(warm={int(timing.get('warm') or 0)},preflight={preflight_ms}ms,"
                                f"prime_wait={int(timing.get('prime_wait_ms') or 0)}ms,"
                                f"spawn={int(timing.get('spawn_ms') or 0)}ms,init={int(timing.get('init_ms') or 0)}ms,"
                                f"wait={int(timing.get('wait_ms') or 0)}ms,llm={int(timing.get('llm_ms') or 0)}ms,"
                                f"ttft={ttft_str},calls={int(timing.get('calls') or 0)},rss={rss_str})"
                            )
                    return answer

            if conv_id is None:
                self._retire_previous_one_off(None)
                self._conversation_id = None
                self._conversation_scope = None
                self._conversation_key = None
                self._loaded_cards.clear()
            payload, new_cards = build_payload(conv_id, loaded_cards)
            return await self._ask_one_off(
                exe, route, key, child_env, conv_id, payload, new_cards, epoch,
            )
        except (asyncio.CancelledError, desktop_actions.NoAnswer):
            # An interrupted turn must never reappear through native resume.
            if self._conversation_key == key:
                self._conversation_id = self._conversation_scope = self._conversation_key = None
                self._loaded_cards.clear()
            raise
        finally:
            if active_guard is not None:
                active_guard.exit_subprocess_guard()
                if not getattr(self, "_defer_ring0_to_orchestrator", False):
                    try:
                        v_res = active_guard.verify_and_restore(restore=True)
                        self.last_ring0_restored = list(v_res.get("tampered_files") or [])
                    except Exception:
                        pass

    @staticmethod
    def _refresh_models() -> None:
        import app.backends as _b

        try:
            _b.get_model_tiers(force_refresh=True)
        except Exception:
            pass

    @staticmethod
    def _refresh_models_sync() -> list[str]:
        import app.backends as _b

        if _b._is_test_runtime():
            return []
        try:
            return model_sync.refresh_agy_models_sync()
        except Exception:
            return []

    def _remember_conversation(self, conv_id: str, key: AgySessionKey) -> None:
        scope = key[1:]
        if self._conversation_id != conv_id or self._conversation_scope != scope:
            self._retire_previous_one_off(conv_id)
            self._loaded_cards.clear()
        self._conversation_id = conv_id
        self._conversation_scope = scope
        self._conversation_key = key

    def _retire_previous_one_off(self, next_id: str | None) -> None:
        previous = self._one_off_conversation_id
        if previous is not None and previous.lower() != (next_id or "").lower():
            self._one_off_conversation_id = None
            if previous.lower() not in live_agy_conversation_ids():
                retire_jarvis_agy_session(previous)

    async def _ask_one_off(
        self, exe: str, route: RouteDecision, key: AgySessionKey, child_env: dict[str, str],
        conv_id: str | None, payload: str, new_cards: dict[str, str], epoch: int,
    ) -> str:
        import app.backends as _b
        from app.turn_updates import CURRENT, UpdateFailed
        if getattr(CURRENT.get(), "inspecting", False):
            raise UpdateFailed

        _, extra_dirs, cwd, *_ = key
        cmd = [exe, "--output-format", "stream-json", "--print-timeout", "0", "--sandbox"]
        if route.model:
            cmd.extend(["--model", route.model])
        for directory in extra_dirs:
            cmd.extend(["--add-dir", directory])
        if conv_id:
            cmd.extend(["--conversation", conv_id])
        reported_id = None

        def track_proc(proc: asyncio.subprocess.Process | None) -> None:
            if epoch != self._reset_epoch:
                raise asyncio.CancelledError
            self._active_proc = proc

        def track_conversation(conv: str) -> None:
            nonlocal reported_id
            reported_id = conv
            if epoch == self._reset_epoch:
                self._remember_conversation(conv, key)

        active = desktop_actions.CURRENT.get()
        try:
            rc, out, err = await _b.run_agy_async(
                cmd, payload.encode("utf-8"), cwd=Path(cwd), env=child_env,
                timeout=_b.CLI_WALL_TIMEOUT_SEC, idle_timeout=_b.CLI_IDLE_TIMEOUT_SEC,
                on_proc=track_proc, on_conversation=track_conversation,
            )
            if epoch != self._reset_epoch:
                raise asyncio.CancelledError
            result = _b.CliResult("agy", track_conversation)
            result.feed(out.encode("utf-8"))
            answer = result.finish()
        finally:
            if reported_id:
                keep_session = epoch == self._reset_epoch and self._conversation_id == reported_id
                register_jarvis_agy_session(reported_id, active=keep_session)
                if keep_session:
                    self._one_off_conversation_id = reported_id
        if result.rejection:
            await reject_before_work(result.rejection)
        if (rc != 0 or result.failed) and (is_agy_quota_429(err) or is_agy_quota_429(result.error)):
            raise AgyQuotaExhaustedError()
        if rc != 0:
            if "invalid model" in err.lower():
                self._refresh_models()
            raise RuntimeError(f"Antigravity ({route.tag}) 失败（exit={rc}）。")

        if result.failed:
            raise RuntimeError(f"Antigravity ({route.tag}) 执行失败。")
        if not answer.strip() or (active and active.supervised and not result.terminal):
            raise desktop_actions.NoAnswer
        self._loaded_cards.update(new_cards)
        self._active_in_ram = True
        return answer

    async def destroy(self, reason: str) -> None:
        import app.backends as _b

        self._reset_epoch += 1
        if self._active_proc and self._active_proc.returncode is None:
            try:
                self._active_proc.kill()
            except Exception:
                pass
        self._active_proc = None
        self._active_in_ram = False
        old_id = self._conversation_id
        self._one_off_conversation_id = None
        self._conversation_id = None
        self._conversation_scope = None
        self._conversation_key = None
        self._loaded_cards.clear()
        await self._warm_pool.clear_async()
        if old_id is not None:
            retire_jarvis_agy_session(old_id)
            if not _b._is_test_runtime():
                _schedule_agy_brain_sweep()
            _b.append_blackbox("AGY 会话销毁", f"- reason: {reason}\n- old_conversation_id: `{old_id}`")


    async def ask_in_evolution_worktree(self, prompt: str, route: RouteDecision, worktree: Path) -> str:
        """Start a fresh sandboxed turn scoped to the evolution worktree."""
        import app.backends as _b

        exe = _b._find_agy_exe()
        if not exe:
            raise RuntimeError("未找到本机 Antigravity CLI。")
        cmd = [
            exe, "--sandbox", "--mode", "accept-edits", "--disable-slash-commands",
            "--output-format", "stream-json", "--print-timeout", "0",
        ]
        if route.model:
            cmd.extend(["--model", route.model])
        env = _b.build_sanitized_agent_env(base_env=os.environ)
        rc, output, diagnostic = await _b.run_agy_async(
            cmd, prompt.encode("utf-8"), cwd=worktree, env=env,
            timeout=_b.CLI_WALL_TIMEOUT_SEC, idle_timeout=_b.CLI_IDLE_TIMEOUT_SEC,
            on_conversation=lambda conv_id: register_jarvis_agy_session(conv_id, active=False),
        )
        result = _b.CliResult("agy")
        result.feed(output.encode("utf-8"))
        answer = result.finish()
        if rc != 0 or result.failed:
            if is_agy_quota_429(diagnostic) or is_agy_quota_429(result.error):
                raise AgyQuotaExhaustedError()
            raise RuntimeError(f"Antigravity 自迭代执行失败（exit={rc}）。")
        return answer


class CodexRunner:
    """驱动本机 Codex CLI（--ephemeral 无痕模式，绝不污染 Codex 桌面端会话列表）。"""

    def __init__(self, ring0_guard: Ring0IntegrityGuard | None = None, *, seal_path: Path | None = None) -> None:
        self._lineage_seal_path = seal_path
        self._active = False
        self._recent_turns: list[tuple[str, str]] = []
        self._history_scope: tuple | None = None
        self._history_epoch = 0
        self._file_receipt = None
        self._active_proc: asyncio.subprocess.Process | None = None
        self._loaded_cards: set[str] = set()
        self._ring0_guard: Ring0IntegrityGuard | None = ring0_guard
        self.last_ring0_restored: list[str] = []
        self.last_effective_route: RouteDecision | None = None

    @property
    def is_alive(self) -> bool:
        return self._active

    async def ask(
        self,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
        *,
        dialogue_family: str = "",
        project_dirs: Sequence[str | Path] = (),
        attach_scope_dir: Path | None = None,
        staging_enforced: bool = False,
        game_checked: bool = False,
        adjacent_history: bool = False,
    ) -> str:
        import app.backends as _b

        if not game_checked:
            game_on, game_reason = _b.is_fullscreen_or_game_active()
            if game_on:
                raise _b.GameGuardActiveError(f"GameGuard 已拦截本地 Codex CLI ({game_reason})，自动切换纯内存 HTTPS 通道。")

        refresh_windows_path_env()
        base_cmd = _b._find_codex_cmd()
        if not base_cmd:
            raise SubscriptionRejected(FailureSignal("unavailable"), "未找到本机 codex CLI。")

        route = _reconcile_route_with_catalog(route)
        self.last_effective_route = route
        attachments = attachments or []
        allowed_dirs = safe_project_workspace_dirs(project_dirs)
        cwd = Path(allowed_dirs[0]) if allowed_dirs else ensure_butler_runtime_isolated()
        att_block = _b._format_attachment_prompt(attachments, allowed_dirs)
        data_dir = get_data_dir(auto_bootstrap=False)
        persona = compile_persona(data_dir, model_hint=route.model or "codex")
        effort_cfg = f'model_reasoning_effort="{route.effort}"'
        configs = [
            "-c", "analytics.enabled=false", "-c", effort_cfg,
            "-c", 'approval_policy="never"', "-c", 'shell_environment_policy.inherit="all"',
            *_codex_persona_args(route.model or "codex", text=persona.text),
        ]
        if not allowed_dirs:
            configs.extend(["-c", "project_doc_max_bytes=0"])
        cmd = [
            *base_cmd, "--search", "exec", "--json", "--ephemeral", "--skip-git-repo-check",
            "-s", "workspace-write", *configs, "-C", str(cwd),
        ]
        if route.model:
            cmd.extend(["-m", route.model])
        extra_dirs: list[str] = []
        if not allowed_dirs:
            extra_dirs.extend(str(path) for path in _work_dirs(data_dir) if not path.is_relative_to(cwd))
        scope_resolved = attach_scope_dir.expanduser().resolve() if attach_scope_dir is not None else None
        enforce_staging = bool(staging_enforced or scope_resolved is not None)
        if enforce_staging and scope_resolved is not None and scope_resolved.is_dir():
            root_resolved = _b.ROOT_DIR.resolve()
            if project_dirs:
                from app.hud_attachments import resolve_attach_root

                stage = resolve_attach_root().resolve()
                allow_scope = scope_resolved.is_relative_to(stage) or not scope_resolved.is_relative_to(root_resolved)
            else:
                allow_scope = scope_resolved != root_resolved
            if allow_scope and str(scope_resolved) not in extra_dirs:
                extra_dirs.append(str(scope_resolved))
        for p in attachments:
            if p.suffix.lower() in _b.IMAGE_EXTS and p.exists():
                cmd.extend(["-i", str(p)])
            if enforce_staging:
                continue
            parent = str(p.parent)
            if (
                parent not in extra_dirs and Path(parent) != _b.ROOT_DIR
                and (not project_dirs or not Path(parent).is_relative_to(_b.ROOT_DIR)
                     or Path(parent).is_relative_to(config.ATTACH_DIR))
            ):
                extra_dirs.append(parent)
        existing_dirs = {os.path.normcase(os.path.normpath(directory)) for directory in extra_dirs}
        extra_dirs.extend(directory for directory in allowed_dirs if os.path.normcase(directory) not in existing_dirs)
        for d in extra_dirs:
            cmd.extend(["--add-dir", d])

        # 强制通过 isolation_guard 剥离 .env 全部后台机密，并在 WinJobProcessGuard 进程树围栏内执行
        proxy_env = _b.resolve_working_proxy_env(os.environ)
        child_env = _b.build_sanitized_agent_env(base_env=proxy_env)
        child_env["JARVIS_DATA_DIR"] = str(data_dir)
        child_env["JARVIS_MANAGED_TURN"] = "1"
        _prepend_python_dir_to_env(child_env)
        from app import native_work
        from app.turn_control import ORIGIN
        from app.turn_updates import CURRENT
        updates = CURRENT.get()
        identity_note = _b._runtime_identity_note(route, seal_path=getattr(self, '_lineage_seal_path', None))
        # Do not carry dialogue into a changed execution or approval boundary.
        # The new invocation sees the current name, but the same private
        # instance keeps its adjacent conversation and file references.
        scope_configs = [persona.session_hash if entry.startswith("developer_instructions=") else entry
                         for entry in configs]
        access = (
            str(cwd), tuple(sorted(extra_dirs)), hashlib.sha256(repr(scope_configs).encode("utf-8")).digest(), route.model, route.effort,
            getattr(ORIGIN.get(), "key", None), str(data_dir),
            bool(updates and updates.inspecting),
            bool(updates and native_work.owner_turn() is updates),
            hashlib.sha256(identity_note.encode("utf-8")).digest(),
        )
        # A file turn and a subsequent spoken follow-up use different style
        # instructions, even when their identity and execution scope are equal.
        scope = (access, dialogue_family)
        if self._history_scope is None or self._history_scope[0] != access:
            self._file_receipt = None
        if self._history_scope != scope:
            self._recent_turns.clear()
            self._history_scope = scope
        # Short-lived file pointers follow the same identity and project
        # boundary as the ephemeral conversation, never a replacement handoff.
        channel = getattr(updates, "channel", None)
        receipt = getattr(channel, "last_attachment_outcome", None)
        if attachments or not adjacent_history or receipt is not self._file_receipt:
            self._file_receipt = None
        elif receipt and updates.accepting:
            from app.attachment_prompt import previous_file_references
            att_block += await asyncio.to_thread(previous_file_references, receipt, scope_resolved)
        epoch = self._history_epoch
        update_start = len(updates.history) if updates is not None else 0
        # A handoff is authoritative: older cached text could contradict a
        # correction or disclose context intentionally omitted from it.
        if recent_handoff:
            self._recent_turns.clear()
        history = self._recent_turns[-3:]
        recent_block = ""
        if history:
            snippets = [format_turn(u, a) for u, a in history]
            recent_block = "\n--- 本次会话近 3 轮记录（仅供参考，不要重做已完成的操作） ---\n" + "\n".join(snippets) + "\n"
        payload = _b.build_cold_start_prompt(
            f"{prompt}{att_block}{identity_note}",
            vault_cards=vault_cards, guard_alerts=guard_alerts, include_agents=False,
            include_persona=False, dialogue_family=dialogue_family, project_mode=bool(allowed_dirs),
            recent_handoff=recent_handoff or recent_block,
        )
        self.last_ring0_restored = []
        active_guard = _b._resolve_active_ring0_guard(self._ring0_guard)
        if active_guard is not None:
            try:
                if not getattr(self, "_defer_ring0_to_orchestrator", False):
                    active_guard.sync_host_baseline()
                elif not active_guard.manifest_path.is_file():
                    active_guard.sync_host_baseline()
            except Exception:
                pass
            active_guard.enter_subprocess_guard()

        try:
            out = None
            if updates is not None and updates.accepting:
                from app import codex_live
                out = await codex_live.ask(
                    self, updates, base_cmd, configs, payload, attachments, cwd, extra_dirs,
                    child_env, route,
                )
            if out is None and updates is not None and updates.inspecting:
                # The fallback exec command is workspace-write. Never promote a
                # read-only evidence continuation to a writable execution.
                raise desktop_actions.NoAnswer
            if out is None:
                out = await self._run_exec(cmd, payload, cwd, child_env, route)
        finally:
            if active_guard is not None:
                active_guard.exit_subprocess_guard()
                if not getattr(self, "_defer_ring0_to_orchestrator", False):
                    try:
                        v_res = active_guard.verify_and_restore(restore=True)
                        self.last_ring0_restored = list(v_res.get("tampered_files") or [])
                    except Exception:
                        pass

        if not out.strip():
            raise desktop_actions.NoAnswer
        if (epoch == self._history_epoch and self._history_scope == scope
                and not (updates and getattr(getattr(updates, "handle", None), "stopped", False))):
            self._active = True
            if updates and updates.accepting and getattr(getattr(updates, "prepared", None), "accepted_records", ()):
                self._file_receipt = getattr(channel, "last_attachment_outcome", None)
            additions = updates.history[update_start:] if updates is not None else []
            user_turn = "\n".join((prompt, *additions)) if additions else prompt
            def bounded(text: str) -> str:
                return text if len(text) <= 900 else text[:440] + "\n[中间内容已截断]\n" + text[-440:]

            self._recent_turns.append((bounded(user_turn), bounded(out)))
            if len(self._recent_turns) > 3:
                self._recent_turns = self._recent_turns[-3:]
            for f, _ in vault_cards:
                self._loaded_cards.add(f)

        return out

    async def ask_in_evolution_worktree(self, prompt: str, route: RouteDecision, worktree: Path) -> str:
        """Run a fresh workspace-write turn with the evolution worktree as its sole workspace."""
        import app.backends as _b

        refresh_windows_path_env()
        base_cmd = _b._find_codex_cmd()
        if not base_cmd:
            raise RuntimeError("未找到本机 Codex CLI。")
        cmd = [
            *base_cmd, "exec", "--json", "--ephemeral", "-s", "workspace-write", "-C", str(worktree),
            "-c", f'model_reasoning_effort="{route.effort}"', "-c", 'approval_policy="never"',
            *_codex_persona_args(route.model or "codex"),
            "-c", "sandbox_workspace_write.writable_roots=[]",
            "-c", "sandbox_workspace_write.network_access=false",
        ]
        if route.model:
            cmd.extend(["-m", route.model])
        child_env = _b.build_sanitized_agent_env(base_env=_b.resolve_working_proxy_env(os.environ))
        return await self._run_exec(cmd, prompt, worktree, child_env, route)

    def record_host_reply(self, proposal: str, reply: str) -> None:
        """Keep the fallback history consistent with what the user actually saw."""
        if self._recent_turns and self._recent_turns[-1][1] == proposal:
            self._recent_turns[-1] = self._recent_turns[-1][0], reply

    async def _run_exec(
        self, cmd: list[str], payload: str, cwd: Path, env: dict[str, str], route: RouteDecision,
    ) -> str:
        import app.backends as _b

        try:
            with tempfile.TemporaryDirectory(prefix="jarvis-codex-") as tmp, _b.WinJobProcessGuard() as job_guard:
                final_file = Path(tmp) / "last-message.txt"
                started = time.monotonic()
                proc = await asyncio.create_subprocess_exec(
                    *cmd, "-o", str(final_file), "-", cwd=str(cwd), env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **_b.win_subprocess_kwargs(below_normal=True),
                )
                spawned = time.monotonic()
                self._active_proc = proc
                job_guard.assign_pid(proc.pid)

                def terminate() -> None:
                    job_guard.terminate_and_close()
                    if proc.returncode is None:
                        _b.kill_process_tree(proc.pid)
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass

                active = desktop_actions.CURRENT.get()
                result = _b.CliResult("codex")
                await _b.drain_cli_process(
                    proc, payload.encode("utf-8"), result.feed, lambda _: None,
                    idle=_b.CLI_IDLE_TIMEOUT_SEC, wall=_b.CLI_WALL_TIMEOUT_SEC, terminate=terminate,
                )
                out = result.finish()
                if active and active.supervised:
                    active.cli_routing_only = bool(result.routing_only and result.terminal and result.answer and not result.failed)
                    first = f"{result.first_frame_at - spawned:.2f}s" if result.first_frame_at is not None else "n/a"
                    finished = time.monotonic()
                    drain = f"{finished - result.terminal_at:.2f}s" if result.terminal_at is not None else "n/a"
                    active.cli_timings.append(
                        f"codex spawn={spawned - started:.2f}s first_frame={first} total={finished - started:.2f}s "
                        f"after_terminal={drain} "
                        f"commands={result.command_count} failed={result.command_failures}"
                    )
                if proc.returncode != 0 or result.failed:
                    if result.rejection and not (final_file.is_file() and final_file.stat().st_size):
                        await reject_before_work(result.rejection)
                    raise RuntimeError(f"GPT ({route.tag}) 失败（exit={proc.returncode}）。")
                if active and active.supervised and not result.terminal:
                    if final_file.is_file() and (final := final_file.read_text(encoding="utf-8").strip()):
                        return final
                    raise desktop_actions.NoAnswer
                if not result.answer.strip() and final_file.is_file():
                    return final_file.read_text(encoding="utf-8").strip() or out
                return out
        finally:
            self._active_proc = None

    async def destroy(self, reason: str) -> None:
        import app.backends as _b

        self._history_epoch += 1
        self._history_scope = None
        self._file_receipt = None
        if self._active_proc and self._active_proc.returncode is None:
            try:
                self._active_proc.kill()
            except Exception:
                pass
        if not self._active and not self._recent_turns:
            return
        turns = len(self._recent_turns)
        self._active = False
        self._recent_turns.clear()
        self._loaded_cards.clear()
        _b.append_blackbox("Codex 无痕会话重置", f"- reason: {reason}\n- cleared_turns: {turns}")


_DOMESTIC_OUTPUT_LIMIT: ContextVar[int | None] = ContextVar("domestic_output_limit", default=None)


class DomesticOpenAIRunner(ApiConversation):
    """通过标准库 urllib 访问备用推理服务，兼容 DeepSeek / 智谱 / 硅基流动 / 通义千问 / Ollama。"""

    def __init__(self, *, seal_path: Path | None = None) -> None:
        super().__init__()
        self._lineage_seal_path = seal_path

    def _call_sync(
        self, url: str, api_key: str, model: str, messages: list[dict], *, tools: list[dict] | None = None,
        on_delta=None,
    ) -> dict:
        from core.api_catalog import chat_options, resolve_model

        resolved = resolve_model(url, model)
        payload = {"model": resolved, "messages": messages, "temperature": 0.4,
                   **chat_options(url, resolved, reasoning=model == "deepseek-reasoner" and not tools)}
        limit = _DOMESTIC_OUTPUT_LIMIT.get()
        if limit is not None:
            payload["max_tokens"] = limit
        if tools:
            payload["tools"] = tools
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        if on_delta:
            from app.http_providers import _chat_stream
            return _chat_stream(open_model_request, req, 60, on_delta)
        with open_model_request(req, timeout=60) as resp, watch_response(resp):
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return data

    async def ask(
        self,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
        *,
        on_progress: Callable[[str], None] | None = None,
        user_text: str | None = None,
        tainted: bool = False,
        max_output_tokens: int | None = None,
        retry_round: int = 0,
        allow_tools: bool = True,
        project_mode: bool = False,
    ) -> str:
        import app.backends as _b

        api_key = get_setting(("DOMESTIC_API_KEY", "DEEPSEEK_API_KEY"))
        if not api_key:
            raise RuntimeError("未配置国内备用 DOMESTIC_API_KEY。")
        base = get_setting(("DOMESTIC_BASE_URL", "DOMESTIC_API_BASE"), default="https://api.deepseek.com/v1").rstrip("/")
        model = route.model or get_setting("DOMESTIC_MODEL", default="deepseek-chat")
        from app.http_providers import _normalize_openai_chat_url

        url = _normalize_openai_chat_url(base)

        label = domestic_model_label(model, route.tag)
        # 为纯文本兜底模型内联读取文本/代码/Word(.docx)/可读PDF附件，图片则明确告知
        att_notes: list[str] = []
        for p in attachments or []:
            suf = p.suffix.lower()
            if suf in _b.IMAGE_EXTS:
                att_notes.append(f"\n[附件图片：{p.name}（当前为纯文本 {label} 兜底通道，暂无法看图，连上海外代理后自动走多模态）]")
            else:
                snippet, status = _b.extract_attachment_file(p, max_chars=6000)
                if status == "ok" and snippet is not None:
                    att_notes.append(f"\n--- 附件 {p.name} ---\n{snippet}")
                else:
                    att_notes.append(f"\n[附件：{p.name}（二进制格式 {suf or 'unknown'} 暂无法由纯文本兜底直读）]")

        sys_prompt, user_turn_msg = _b.build_cold_start_prompt(
            prompt + "".join(att_notes) + _b._runtime_identity_note(route, seal_path=self._lineage_seal_path),
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
            recent_handoff=recent_handoff,
            split_layout=True,
            api_mode=True, project_mode=project_mode,
            model_hint=route.model or route.provider,
        )
        messages: list[dict] = [{"role": "system", "content": sys_prompt}]
        credential_tag = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
        history = self._history(recent_handoff, project_mode, (url, model, credential_tag))
        for u, a in history:
            messages.append({"role": "user", "content": u})
            messages.append({"role": "assistant", "content": a})
        messages.append({"role": "user", "content": user_turn_msg})

        preview = PREVIEW.get()

        def send(request: dict) -> dict:
            kwargs = {"tools": request["tools"]} if "tools" in request else {}
            if preview:
                kwargs.update(preview.http_options(request, api_key))
            token = _DOMESTIC_OUTPUT_LIMIT.set(request.get("max_tokens"))
            try:
                return self._call_sync(url, api_key, model, request["messages"], **kwargs)
            finally:
                _DOMESTIC_OUTPUT_LIMIT.reset(token)

        payload = {"messages": messages}
        if max_output_tokens is not None:
            payload["max_tokens"] = max_output_tokens
        reply = await run_api_tool_loop(
            send, payload, endpoint=url, model=model,
            credential_tag=credential_tag,
            user_text=prompt if user_text is None else user_text,
            tainted=tainted or bool(attachments), on_status=on_progress,
            retry_round=retry_round, allow_tools=allow_tools,
        )
        if not reply or not reply.strip():
            raise desktop_actions.NoAnswer
        self._remember(history, prompt, reply)
        return reply


class OpenAIWatergateRunner(ApiConversation):
    """OpenAI $40 API 赠金水闸顶班引擎（平时零消耗待命，仅当 OAuth 订阅滚动配额触顶/429/超时时在切 DeepSeek 前无缝接管）。"""

    def __init__(self, policy_getter: Callable[[], ButlerPolicy], *, seal_path: Path | None = None) -> None:
        super().__init__()
        self._lineage_seal_path = seal_path
        self._policy_getter = policy_getter

    async def ask(
        self,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
        *,
        max_output_tokens: int | None = None,
        project_mode: bool = False,
    ) -> str:
        import app.backends as _b

        policy = self._policy_getter()
        watergate = policy.watergate
        if watergate is None:
            raise RuntimeError("未初始化 Butler ApiWatergate。")

        att_notes: list[str] = []
        for p in attachments or []:
            suf = p.suffix.lower()
            if suf in _b.IMAGE_EXTS:
                att_notes.append(f"\n[附件图片：{p.name}（当前为纯文本 API 备勤通道，暂不传图）]")
            else:
                snippet, status = _b.extract_attachment_file(p, max_chars=6000)
                if status == "ok" and snippet is not None:
                    att_notes.append(f"\n--- 附件 {p.name} ---\n{snippet}")
                else:
                    att_notes.append(f"\n[附件：{p.name}]")

        recent_block = ""
        history = self._history(recent_handoff, project_mode, (route.model, id(watergate)))
        if history:
            snippets = [format_turn(u[:160], a[:200]) for u, a in history]
            recent_block = "\n--- 本次会话近 3 轮摘要 ---\n" + "\n".join(snippets) + "\n"

        sys_prompt, user_turn_msg = _b.build_cold_start_prompt(
            f"{recent_block}{prompt}{''.join(att_notes)}{_b._runtime_identity_note(route, seal_path=self._lineage_seal_path)}",
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
            recent_handoff=recent_handoff,
            split_layout=True,
            api_mode=True, project_mode=project_mode,
            model_hint=route.model or route.provider,
        )
        req_model = (route.model or "").strip()
        is_deep = ("astra" in req_model.lower()) or (route.effort in ("high", "xhigh"))
        wg_resp = await watergate.infer_async(
            provider="openai",
            model=req_model or None,
            user_message=user_turn_msg,
            system_instruction=sys_prompt,
            effort=route.effort,
            max_output_tokens=max_output_tokens or 4096,
            temperature=0.3,
            timeout_sec=120.0,
            is_deep=is_deep,
            is_fast=(route.effort == "low"),
        )
        reply = plain_api_reply(wg_resp.text)
        if not reply.strip():
            raise desktop_actions.NoAnswer
        self._remember(history, prompt, reply)
        return reply
