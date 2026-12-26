"""调度通道状态、提示词拼接与 Ring-0 保护辅助函数。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Callable

from app import memory_tree
from app.brain_config import CustomApiRunner
from app.attachment_prompt import AUDIO_EXTS, IMAGE_EXTS, TEXT_EXTS, _format_attachment_prompt
from app.policy import ButlerPolicy
from app.router import RouteDecision
from app.desktop_actions import ESCALATE_RE as ESCALATE_RE
from app.runners import AgyRunner, CodexRunner, DomesticOpenAIRunner, OpenAIWatergateRunner
from core import lineage
from core.addressing import strip_address_prefix
from core.i18n import get_lang, normalize_lang
from core.isolation_guard import ACTION_BOUNDARY_PATHS, Ring0IntegrityGuard
from core.paths import ProjectSelectionError as ProjectSelectionError
from core.paths import ROOT_DIR, is_safe_project_workspace as is_safe_project_workspace, safe_project_workspace_dirs
from core.triage_guard import extract_trusted_header, extract_trusted_project_paths


ESCALATE_INLINE_RE = re.compile(r"\[ESCALATE\s*:\s*[a-z_]+\]", re.IGNORECASE)


def _strip_escalate_tags(text: str) -> str:
    return ESCALATE_INLINE_RE.sub("", text or "").strip()


class BrainNotReadyError(RuntimeError):
    """core.brain 技能尚未点火（无 CLI 订阅登录态亦无任何 API Key）：由外层转为温和引导，绝不抛裸异常。"""


def brain_not_ready_message(lang: str | None = None) -> str:
    """首次运行管家尚未激活时的引导（打开后台完成「管家激活」）。"""
    en = (normalize_lang(lang) if lang else get_lang()) == "en"
    if en:
        return (
            "Sir, I'm not activated yet. Open the Console (Ctrl+D or the tray menu) and complete Butler Activation: "
            "sign in to a CLI subscription (agy / codex) or paste any API key. Once it's lit, I'm all yours."
        )
    return (
        "Sir，管家尚未激活。请打开后台（Ctrl+D 或托盘菜单），完成「管家激活」："
        "登录任一 CLI 订阅（agy / codex），或粘贴任意一个 API Key，点亮后我即刻待命。"
    )


_STATUS_EN_PAIRS: tuple[tuple[str, str], ...] = (
    ("在线 · ", "Online · "),
    ("新会话 · ", "New session · "),
    ("待机 · ", "Standby · "),
    ("备援 · ", "Fallback · "),
    ("AUTO 智能调度", "AUTO Smart Routing"),
    ("游戏静音延后自净", "game mute, cleanup deferred"),
    ("已自净释放", "released after cleanup"),
    ("开发者身份已校验", "creator verified"),
    ("本机·锁", "Local·Locked "),
    ("本机·AUTO", "Local·AUTO"),
    ("本机游戏静音", "Local game mute"),
    ("本机断梯兜底", "Local offline fallback"),
    ("执行异常", "Execution error"),
    ("大脑未点火", "brain not ignited"),
    ("正在查看附件…", "Viewing attachment…"),
    ("正在调用工具…", "Running a tool…"),
    ("正在整理答复…", "Preparing a reply…"),
)


def _localize_status(text: str) -> str:
    """状态栏文案本地化：zh-CN 原样保留，en 翻译已知中文片段。"""
    if get_lang() != "en":
        return text
    out = text
    for zh, en in _STATUS_EN_PAIRS:
        out = out.replace(zh, en)
    return out


def _l(zh: str, en: str) -> str:
    return en if get_lang() == "en" else zh


def _is_boss_creator(seal_path: Path | None = None) -> bool:
    """判断当前运行环境是否为创造者本人实例（好友独立实例含 `.friend_instance` 标记时返回 False）。"""
    if lineage.is_friend_instance(seal_path):
        return False
    seal = Path(seal_path or lineage.DEFAULT_SEAL_PATH)
    return seal.is_file() or lineage.DEFAULT_SOVEREIGN_ROOT_DPAPI.is_file()


def _active_creator_prompt_block(seal_path: Path | None = None) -> str:
    """当内存态开发者校验会话处于激活期时，返回动态挂载的原作者体感共鸣片段。"""
    try:
        st = lineage.get_lineage_status(seal_path=seal_path)
        if st.get("creator_verified"):
            return lineage.build_creator_mode_prompt(boss_is_creator=_is_boss_creator(seal_path))
    except Exception:
        pass
    return ""


def _runtime_identity_note(route: RouteDecision, *, seal_path: Path | None = None, agent_name: str = "") -> str:
    """生成注入动态尾部的大脑真名标识与（校验激活时的）开发者共鸣语态，杜绝虚报身份且不击穿静态缓存。"""
    import app.backends as _b

    name = f"\n[本轮管家名={json.dumps(agent_name, ensure_ascii=False)}]" if agent_name else ""
    base = (
        f"{name}"
        f"\n[本轮真实执行引擎（代码注入，严禁虚报其他模型）："
        f"model={route.model or route.provider} | tag={route.tag} | 通道={route.reason}]"
    )
    creator_block = _b._active_creator_prompt_block(seal_path)
    if creator_block:
        return f"{base}\n\n{creator_block}"
    return base


_DRAWER_TOPIC_QUERY_RE = re.compile(
    r"(?:账单|账本|账目|记账|我的账|的账|查账|算账|花了|花费|花销|开销|支出|收入|进账|收支|消费|多少钱|报销|流水|"
    r"备忘录?|随手记|随手备忘|笔记|记了什么|记的什么|写了什么|灵感|点子|脑洞|新想法|"
    r"\bexpenses?\b|\bspent\b|\bspending\b|\bledger\b|\bnotes?\b|\bmemos?\b|\bideas?\b|\bhow\s+much\b|\bwhat\s+did\s+i\b)",
    re.IGNORECASE,
)
_DRAWER_PURE_WRITE_RE = re.compile(
    r"^(?:请|麻烦|帮我|先)?(?:记一?笔账?|记个?(?:账|开销|花费|备忘|随手备忘|灵感|点子)|记下|记录一?下|写一?条备忘|添一?笔"
    r"|(?:please\s+)?(?:log|record|note\s+down|jot\s+down|add)\s+(?:an?\s+)?(?:expense|spend|note|memo|idea))",
    re.IGNORECASE,
)
_DRAWER_QUESTION_HINT_RE = re.compile(
    r"(?:查|看|翻|找|多少|哪些|什么|汇总|统计|合计|[？?]"
    r"|\bhow\s+(?:much|many)\b|\bwhat\b|\bwhich\b|\bshow\b|\blist\b|\btotal\b|\bsummar(?:y|ize)\b)",
    re.IGNORECASE,
)


def _prefetch_memory_drawer_context(
    utterance: str,
    *,
    engine: memory_tree.MemoryTreeEngine | None = None,
    reference_date: str | None = None,
) -> str:
    """当用户询问账单/花销/备忘且带时间线索（如『前天我的账』『本月开销』）时，毫秒级预取树状抽屉记录注入动态上下文。"""
    clean = (utterance or "").strip()
    if not clean or not _DRAWER_TOPIC_QUERY_RE.search(clean):
        return ""
    if _DRAWER_PURE_WRITE_RE.match(strip_address_prefix(clean)) and not _DRAWER_QUESTION_HINT_RE.search(clean):
        return ""

    start_iso, _, _, _ = memory_tree.resolve_date_range(clean, reference_date=reference_date)
    if start_iso is None and not _DRAWER_QUESTION_HINT_RE.search(clean):
        return ""

    if engine is None and not memory_tree.has_active_default_engine():
        return ""

    try:
        res = memory_tree.query_drawer(
            clean,
            limit=25,
            reference_date=reference_date,
            engine=engine,
        )
        fmt = str(res.get("formatted") or "").strip()
        if fmt:
            return f"--- [抽屉记忆按需循迹结果（本机权威记录，请直接据此作答）] ---\n{fmt}"
    except Exception:
        pass
    return ""


def extract_project_dirs_from_prompt(trusted_text: str, dropped_dirs: Sequence[str | Path] = ()) -> list[str]:
    """A drop is an explicit grant. A path in prose is not a second grant."""
    return safe_project_workspace_dirs(dropped_dirs or extract_trusted_project_paths(trusted_text))


def project_scope_for_turn(text: str, dropped: Sequence[str | Path], current: list[str]) -> list[str]:
    """Return canonical roots. A reference inside an active project keeps its working directory."""
    from app.router import project_switch_prefix
    from app.semantic_router import _NEGATED_SWITCH_RE

    if dropped:
        requested = extract_project_dirs_from_prompt(text, dropped)
        if len(requested) != len(set(map(Path, dropped))):
            raise ProjectSelectionError("无法使用所选项目目录，请检查路径。")
        return requested
    parts = text.strip().split(maxsplit=1)
    command = bool(parts and (parts[0].casefold() == "/project" or (
        parts[0] == "cd" and len(parts) == 2 and extract_trusted_project_paths(parts[1])
    )))
    body = (parts[1] if len(parts) == 2 else "") if command else text
    paths = extract_trusted_project_paths(body)
    if paths:
        # Only the selected root gets a grant. Other paths may describe sample
        # data, the old project or the destination of a comparison.
        prefix, _, tail = body.partition(paths[0])
        prefix = strip_address_prefix(prefix.strip()).rstrip(" \t\n\"'‘“「『«`")
        requested = safe_project_workspace_dirs(paths[:1])
        if command or project_switch_prefix(prefix):
            if not requested:
                raise ProjectSelectionError("无法切换到该项目，请提供可用的项目目录。")
            return requested
        if requested and not _NEGATED_SWITCH_RE.search(prefix):
            if not prefix:
                return requested
            if not tail.strip(" \t\n\"'’”」』»`。.!！"):
                if not current:
                    return requested
                if not any(Path(requested[0]).is_relative_to(root) for root in current):
                    raise ProjectSelectionError("这个目录在当前项目之外。要切换工作区，请拖入目录或使用 /project 加目录路径。")
    elif command or (current and project_switch_prefix(extract_trusted_header(body), require_object=True)):
        raise ProjectSelectionError("请选择项目目录，或使用 /new 开始独立任务。")
    if current and safe_project_workspace_dirs(current) != current:
        raise ProjectSelectionError("当前项目目录已不可用，请重新选择项目或开始新话题。")
    return current


PROTECTED_CORE_FILES = (
    *(ROOT_DIR / rel for rel in ACTION_BOUNDARY_PATHS),
    ROOT_DIR / "AGENTS.md",
    ROOT_DIR / "memory" / "rules.md",
    ROOT_DIR / "memory" / "profile.md",
    ROOT_DIR / "dashboard" / "HEARTBEAT.md",
    ROOT_DIR / ".env",
    ROOT_DIR / ".github" / "workflows" / "jarvis_cloud_watch.yml",
    ROOT_DIR / "app" / "backends.py",
    ROOT_DIR / "app" / "orchestrator_execution.py",
    ROOT_DIR / "app" / "orchestrator_helpers.py",
    ROOT_DIR / "app" / "runners.py",
    ROOT_DIR / "app" / "policy.py",
    ROOT_DIR / "app" / "mobile_gateway.py",
)


def _resolve_active_ring0_guard(
    explicit_guard: Ring0IntegrityGuard | None = None,
) -> Ring0IntegrityGuard | None:
    """获取当前生效的 Ring-0 密码学完整性守卫（测试态下若未显式注入守卫则跳过锁真实主仓文件，零干扰单测 mock）。"""
    import app.backends as _b

    if explicit_guard is not None:
        return explicit_guard
    if _b._is_test_runtime():
        return None
    return _b.Ring0IntegrityGuard()


def _snapshot_core_files(
    guard: Ring0IntegrityGuard | None = None,
) -> dict[str, object]:
    """在启动子进程前同步宿主主人（Boss）手工编辑的最新基准，仅锁定 CLI 子进程执行窗口内的越界篡改。"""
    import app.backends as _b

    active = _b._resolve_active_ring0_guard(guard)
    if active is None:
        return {}
    try:
        active.sync_host_baseline()
    except Exception:
        return {}
    return {"_ring0_guard": active}


def _detect_and_revert_core_changes(
    before: dict[str, object] | None,
    *,
    guard: Ring0IntegrityGuard | None = None,
) -> list[str]:
    """Restore protected files after ordinary chat execution."""
    import app.backends as _b

    active = guard
    if active is None and isinstance(before, dict):
        cand = before.get("_ring0_guard")
        if isinstance(cand, _b.Ring0IntegrityGuard):
            active = cand
    if active is None:
        return []

    verdict = active.verify_and_restore(restore=True)
    return list(verdict.get("tampered_files") or [])


class _ChannelState:
    """单通道独立上下文与并发锁（desktop / mobile 彻底隔离，并发互不阻塞、不串台）。"""

    def __init__(
        self,
        name: str,
        policy_getter: Callable[[], ButlerPolicy],
        ring0_guard: Ring0IntegrityGuard | None = None,
        seal_path: Path | None = None,
    ) -> None:
        self.name = name
        self._policy_getter = policy_getter
        self._ring0_guard = ring0_guard
        self._lineage_seal_path = seal_path
        self.runners: dict[
            str,
            AgyRunner | CodexRunner | OpenAIWatergateRunner | DomesticOpenAIRunner | CustomApiRunner,
        ] = {}
        for provider in ("agy", "codex", "watergate", "domestic"):
            self.get_runner(provider)
        self.lock: asyncio.Lock | None = None
        self.turn_count: int = 0
        self.last_active: float = time.monotonic()
        self.busy: bool = False
        self.pending_ledger_reset = False
        self.cash_receipt = None
        self.orchestra_handoff: list[tuple[str, str]] = []
        self.sticky_mode: str | None = None
        self.selected_model: str | None = None
        self.access_route: RouteDecision | None = None
        self.route_config_revision = None
        self.sticky_high_tier: bool = False
        self.sticky_effort: str | None = None
        self.quota_shifted: bool = False
        self.last_fallback_reason: str = ""
        self.last_actual_tag: str = ""
        self.last_actual_model: str = ""
        self.last_actual_reason: str = ""
        self.last_route: RouteDecision | None = None
        self.last_turn_interrupted = False
        self.resume_menu = self.paused_revision = None
        self.last_turn_had_action = False
        self.unresolved_action: str | None = None
        self.last_slot = "fast"
        self.topic_seq = 0
        self.last_topic_key = "topic:0"
        self.session_nonce: str = uuid.uuid4().hex[:12]
        self.recent_dialogue: list[tuple[str, str]] = []
        self.recent_attachments: list[tuple[float, Path]] = []
        self.recent_attachment_meta: dict[str, dict[str, object]] = {}
        self.last_attachment_outcome: dict[str, object] | None = None
        self.active_project_dirs: list[str] = []
        self.pending_evolution: dict | None = None
        self.pending_diplomat: dict | None = None
        self.diplomat_preview_seq: int = 0
        self.active_diplomat_preview_id: str | None = None

    def prune_recent_attachments(self, *, now: float | None = None) -> float:
        ts_now = time.monotonic() if now is None else now
        kept: list[tuple[float, Path]] = []
        for ts, p in self.recent_attachments:
            if ts_now - ts <= 600 and isinstance(p, Path) and p.is_file():
                kept.append((ts, p))
        self.recent_attachments = kept[-4:]
        live_keys = {os.path.normcase(str(p.absolute())) for _, p in self.recent_attachments}
        for key in list(self.recent_attachment_meta):
            if key not in live_keys:
                self.recent_attachment_meta.pop(key, None)
        outcome = self.last_attachment_outcome
        if isinstance(outcome, dict) and ts_now - float(outcome.get("ts") or 0.0) > 600:
            self.last_attachment_outcome = None
        return ts_now

    def record_attachment_outcome(self, prepared: object, *, now: float | None = None) -> None:
        ts_now = self.prune_recent_attachments(now=now)
        accepted_raw = list(getattr(prepared, "accepted_records", ()) or ())
        rejected_raw = list(getattr(prepared, "rejected", ()) or ())
        if not accepted_raw and not rejected_raw:
            return
        if not accepted_raw and rejected_raw:
            status = "aborted"
        elif accepted_raw and rejected_raw:
            status = "partial"
        else:
            status = "accepted"

        accepted_entries: list[dict[str, object]] = []
        for rec in accepted_raw:
            staged_p = Path(rec["staged_path"])
            src_raw = rec.get("source_path")
            entry: dict[str, object] = {
                "staged_path": staged_p,
                "source_path": Path(src_raw) if src_raw is not None else staged_p,
                "display_name": str(rec.get("display_name") or staged_p.name),
                "sha256": str(rec.get("sha256") or ""),
                "ts": ts_now,
            }
            accepted_entries.append(entry)
            key = os.path.normcase(str(staged_p.absolute()))
            self.recent_attachments = [
                (ts, p) for ts, p in self.recent_attachments
                if os.path.normcase(str(p.absolute())) != key
            ]
            self.recent_attachments.append((ts_now, staged_p))
            self.recent_attachment_meta[key] = entry

        self.recent_attachments = self.recent_attachments[-4:]
        live_keys = {os.path.normcase(str(p.absolute())) for _, p in self.recent_attachments}
        for key in list(self.recent_attachment_meta):
            if key not in live_keys:
                self.recent_attachment_meta.pop(key, None)

        self.last_attachment_outcome = {
            "ts": ts_now,
            "status": status,
            "accepted": accepted_entries,
            "rejected": [(str(name), str(reason)) for name, reason in rejected_raw],
        }

    def record_direct_attachments(self, attachments: Sequence[Path], *, now: float | None = None) -> None:
        """Validate and record direct non-staged attachments on early local returns."""
        from types import SimpleNamespace
        from app.hud_attachments import sha256_regular_file

        accepted: list[dict[str, object]] = []
        rejected: list[tuple[str, str]] = []
        for raw_a in attachments:
            pa = Path(raw_a)
            label = pa.name or "未命名附件"
            low = label.rstrip(" .").lower()
            if low == ".env" or low.startswith((".env.", ".env-")):
                rejected.append((label, "受保护的环境文件"))
                continue
            try:
                digest = sha256_regular_file(pa)
            except FileNotFoundError:
                rejected.append((label, "文件不存在或已移动"))
                continue
            except (OSError, ValueError):
                rejected.append((label, "不允许的链接或非常规文件"))
                continue
            accepted.append({
                "staged_path": pa,
                "source_path": pa,
                "display_name": label,
                "sha256": digest,
            })
        self.record_attachment_outcome(SimpleNamespace(accepted_records=tuple(accepted), rejected=tuple(rejected)), now=now)

    def advance_topic(self) -> None:
        self.topic_seq += 1
        self.last_topic_key = f"topic:{self.topic_seq}"
        self.session_nonce = uuid.uuid4().hex[:12]
        self.last_turn_had_action = False
        self.recent_attachments.clear()
        self.recent_attachment_meta.clear()
        self.last_attachment_outcome = None
        self.active_diplomat_preview_id = None
        self.pending_diplomat = None

    def clear_routing_context(self, *, keep_dialogue=False) -> None:
        self.cash_receipt = None
        self.last_route = None
        self.last_slot = "fast"
        self.last_turn_had_action = False
        if not keep_dialogue:
            self.recent_dialogue.clear()
        self.recent_attachments.clear()
        self.recent_attachment_meta.clear()
        self.last_attachment_outcome = None
        self.active_diplomat_preview_id = None
        self.pending_diplomat = None

    def get_runner(
        self, provider: str
    ) -> AgyRunner | CodexRunner | OpenAIWatergateRunner | DomesticOpenAIRunner | CustomApiRunner:
        import app.backends as _b

        if provider == "watergate_openai":
            ov = (_b.get_brain_config().get("builtin_overrides") or {}).get("watergate_openai") or {}
            b_url = str(ov.get("base_url") or "https://api.openai.com/v1").strip().lower()
            if "api.openai.com" in b_url:
                provider = "watergate"
        if provider in self.runners:
            return self.runners[provider]

        if provider in ("agy", "codex"):
            cli_type = _b.AgyRunner if provider == "agy" else _b.CodexRunner
            runner = cli_type(ring0_guard=self._ring0_guard, seal_path=self._lineage_seal_path)
            runner._defer_ring0_to_orchestrator = True  # type: ignore[attr-defined]
        elif provider == "watergate":
            runner = _b.OpenAIWatergateRunner(self._policy_getter, seal_path=self._lineage_seal_path)
        elif provider == "domestic":
            runner = _b.DomesticOpenAIRunner(seal_path=self._lineage_seal_path)
        elif provider in ("watergate_gemini", "watergate_openai") or provider.startswith("custom:"):
            runner = _b.CustomApiRunner(provider)
        else:
            raise KeyError(f"未知的推理后端渠道：{provider}")
        self.runners[provider] = runner
        return runner

    def any_alive(self) -> bool:
        return any(r.is_alive for r in self.runners.values())


def channel_attach_scope_key(
    channel: str,
    topic_key: str,
    *,
    owner_scope: str = "",
    session_nonce: str = "",
) -> str:
    """Build an isolated attachment scope key across (channel, owner/user, topic, session_nonce)."""
    ch = (channel or "desktop").strip().lower() or "desktop"
    owner = (owner_scope or "").strip().lower() or ("owner" if ch == "desktop" else ch)
    topic = (topic_key or "topic:0").strip() or "topic:0"
    nonce = (session_nonce or "").strip().lower()
    return f"{ch}:{owner}:{topic}:{nonce}" if nonce else f"{ch}:{owner}:{topic}"


def resolve_cloud_sync_endpoint() -> tuple[str, str]:
    from app.config import load_dotenv

    load_dotenv()
    tok = (os.environ.get("JARVIS_MOBILE_TOKEN") or "").strip()
    explicit = (os.environ.get("JARVIS_CLOUD_BASE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit, tok
    proxy_url = (os.environ.get("WECOM_PROXY_URL") or "").strip()
    if proxy_url:
        import urllib.parse

        parts = urllib.parse.urlsplit(proxy_url)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}", tok
    return "", tok


def restore_checkpoint_into_turn(checkpoint: dict, attachments: list[Path]) -> tuple[str, str, list[str]]:
    from contextlib import suppress
    from core import ContextFirewall
    from core.paths import require_plain_path, safe_project_workspace_dirs

    scope_prompt = checkpoint["prompt"]
    text = f"请检查已经完成的工作，再接着处理这个任务。\n\n{scope_prompt}"
    if isinstance(last_step := checkpoint.get("last_step"), str) and last_step:
        text += "\n\n" + ContextFirewall.wrap_untrusted("中断前的任务进度", last_step, max_chars=160)
    saved_dirs = checkpoint.get("project_dirs")
    projects = safe_project_workspace_dirs(
        path for path in saved_dirs if isinstance(path, str)
    ) if isinstance(saved_dirs, list) else []
    if saved_dirs and len(projects) != len(saved_dirs):
        raise ProjectSelectionError("原项目目录已不可用，请重新选择项目。")
    for stored in (checkpoint.get("attachments") or ()) if isinstance(checkpoint.get("attachments"), list) else ():
        if isinstance(stored, str) and Path(stored).is_absolute():
            with suppress(OSError, ValueError):
                path = require_plain_path(Path(stored))
                if path.is_file():
                    attachments.append(path)
    return scope_prompt, text, projects
