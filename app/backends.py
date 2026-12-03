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
import urllib.error
import urllib.request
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
    format_wechat_body,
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
from app import memory_tree, session_ctl  # noqa: E402
from app.brain_config import CustomApiRunner, get_brain_config  # noqa: E402
from app.router import (  # noqa: E402
    MODE_LABELS,
    OrchestraBranch,
    RouteDecision,
    _strip_system_wrapper,
    build_escalated_route,
    decide_route,
    extract_explicit_effort,
    has_attached_switch_task,
    format_reset_reply,
    format_switch_reply,
    get_mode_label,
    is_model_status_query,
    is_route_matching_mode,
    match_vault_cards,
    parse_new_topic_intent,
    parse_standalone_switch,
    resolve_configured_slot_route,
)
from app.semantic_router import classify_turn_intent  # noqa: E402
from app.tools import build_unlit_skill_hint  # noqa: E402
from core import ContextFirewall, OrchestraEngine, TaskResult, lineage  # noqa: E402
from core.i18n import get_lang, normalize_lang  # noqa: E402
from core.skill_registry import is_skill_lit  # noqa: E402
from core.isolation_guard import (  # noqa: E402
    DEFAULT_RING0_MANIFEST_PATH,
    Ring0IntegrityGuard,
    WinJobProcessGuard,
    build_sanitized_agent_env,
)
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.memory_guard import atomic_write_text, run_memory_guard  # noqa: E402

DEFERRED_MAINT_FILE = ROOT_DIR / "memory" / ".deferred_maint.json"

CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
SUBPROCESS_FLAGS = CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
SESSION_ID_RE = re.compile(r"session id:\s*([0-9a-fA-F-]{8,})")
ESCALATE_RE = re.compile(
    r"^\s*\[ESCALATE\s*:\s*(research|research_deep|workload|apex|orchestrate|orchestra|balanced|writing|engineering|deep)\]\s*$",
    re.IGNORECASE | re.MULTILINE,
)
ESCALATE_INLINE_RE = re.compile(r"\[ESCALATE\s*:\s*[a-z_]+\]", re.IGNORECASE)


def _strip_escalate_tags(text: str) -> str:
    return ESCALATE_INLINE_RE.sub("", text or "").strip()


class BrainNotReadyError(RuntimeError):
    """core.brain 技能尚未点火（无 CLI 订阅登录态亦无任何 API Key）：由外层转为温和引导，绝不抛裸异常。"""


def brain_not_ready_message(lang: str | None = None) -> str:
    """首次运行大脑未点火的温和引导（打开驾驶舱完成「大脑点火」）。"""
    en = (normalize_lang(lang) if lang else get_lang()) == "en"
    if en:
        return (
            "Sir, my brain isn't ignited yet. Open the Cockpit (Ctrl+D or the tray menu) and complete Brain Ignition: "
            "sign in to a CLI subscription (agy / codex) or paste any API key. Once it's lit, I'm all yours."
        )
    return (
        "Sir，我的大脑还没点火。请打开驾驶舱（Ctrl+D 或托盘菜单），完成「大脑点火」："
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


def _runtime_identity_note(route: RouteDecision, *, seal_path: Path | None = None) -> str:
    """生成注入动态尾部的大脑真名标识与（校验激活时的）开发者共鸣语态，杜绝虚报身份且不击穿静态缓存。"""
    base = (
        f"\n[本轮真实执行引擎（代码注入，严禁虚报其他模型）："
        f"model={route.model or route.provider} | tag={route.tag} | 通道={route.reason}]"
    )
    creator_block = _active_creator_prompt_block(seal_path)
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
    r"^(?:sir[,，\s]*|boss[,，\s]*|贾维斯[,，\s]*|jarvis[,，\s]*)?"
    r"(?:请|麻烦|帮我|先)?(?:记一?笔账?|记个?(?:账|开销|花费|备忘|随手备忘|灵感|点子)|记下|记录一?下|写一?条备忘|添一?笔"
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
    if _DRAWER_PURE_WRITE_RE.match(clean) and not _DRAWER_QUESTION_HINT_RE.search(clean):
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
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".amr", ".ogg", ".flac", ".aac"}
TEXT_EXTS = {
    ".txt", ".md", ".py", ".kt", ".java", ".json", ".yaml", ".yml", ".toml",
    ".xml", ".csv", ".log", ".tex", ".bib", ".sql", ".sh", ".ps1", ".bat", ".ini",
}


def _format_attachment_prompt(attachments: list[Path]) -> str:
    if not attachments:
        return ""
    lines = ["\n[老板附带的本地媒体/文件（请直接读取处理）]"]
    docx_previews: list[str] = []
    for p in attachments:
        suf = p.suffix.lower()
        kind = "图片" if suf in IMAGE_EXTS else ("语音音频" if suf in AUDIO_EXTS else "文件")
        lines.append(f"- ({kind}) {p}")
        if suf == ".docx" and p.exists():
            txt, status = extract_attachment_file(p, max_chars=8000)
            if status == "ok" and txt:
                docx_previews.append(f"\n--- [Word 附件正文预提取：{p.name}] ---\n{txt}")
    return "\n".join(lines) + "\n" + "".join(docx_previews)

PROTECTED_CORE_FILES = (
    ROOT_DIR / "AGENTS.md",
    ROOT_DIR / "memory" / "rules.md",
    ROOT_DIR / "memory" / "profile.md",
    ROOT_DIR / "dashboard" / "HEARTBEAT.md",
    ROOT_DIR / ".env",
    ROOT_DIR / ".github" / "workflows" / "jarvis_cloud_watch.yml",
    ROOT_DIR / "app" / "backends.py",
    ROOT_DIR / "app" / "policy.py",
    ROOT_DIR / "app" / "mobile_gateway.py",
)
EXACT_CONFIRM_SET = {
    "确认", "确认修改", "确认改", "同意", "同意修改", "准了",
    "可以改", "改吧", "没问题改吧", "好的改吧", "ok", "yes", "confirm",
}
EXACT_CANCEL_SET = {"取消", "算了", "别改", "不要改", "不改", "cancel", "no"}
PUNCT_STRIP_RE = re.compile(r"[\s，,。\.！!？?~～、；;：:\"'“”‘’]+")


def _normalize_short_reply(text: str) -> str:
    return PUNCT_STRIP_RE.sub("", text.strip().lower())


def _is_exact_confirm(text: str) -> bool:
    """整句精确匹配二次确认，杜绝 'token'/'book'/'执行脚本' 等子串误放行。"""
    norm = _normalize_short_reply(text)
    return bool(norm) and norm in EXACT_CONFIRM_SET


def _is_exact_cancel(text: str) -> bool:
    norm = _normalize_short_reply(text)
    return bool(norm) and norm in EXACT_CANCEL_SET


def _resolve_active_ring0_guard(
    explicit_guard: Ring0IntegrityGuard | None = None,
) -> Ring0IntegrityGuard | None:
    """获取当前生效的 Ring-0 密码学完整性守卫（测试态下若未显式注入守卫则跳过锁真实主仓文件，零干扰单测 mock）。"""
    if explicit_guard is not None:
        return explicit_guard
    if _is_test_runtime():
        return None
    return Ring0IntegrityGuard()


def _snapshot_core_files(
    guard: Ring0IntegrityGuard | None = None,
) -> dict[str, object]:
    """在启动子进程前同步宿主主人（Boss）手工编辑的最新基准，仅锁定 CLI 子进程执行窗口内的越界篡改。"""
    active = _resolve_active_ring0_guard(guard)
    if active is None:
        return {}
    try:
        active.sync_host_baseline()
    except Exception:
        return {}
    return {"_ring0_guard": active}


def _detect_and_revert_core_changes(
    before: dict[str, object] | None,
    allow_modify: bool,
    *,
    guard: Ring0IntegrityGuard | None = None,
) -> list[str]:
    """向后兼容委托钩子：通过 `Ring0IntegrityGuard.verify_and_restore` 原子恢复未授权篡改，或刷新获批密封。"""
    active = guard
    if active is None and isinstance(before, dict):
        cand = before.get("_ring0_guard")
        if isinstance(cand, Ring0IntegrityGuard):
            active = cand
    if active is None:
        return []

    if allow_modify:
        verdict = active.verify_and_restore(restore=False)
        touched = list(verdict.get("tampered_files") or [])
        if touched:
            active.seal_golden_state(_internal_gate_bypass=True)
        return touched

    verdict = active.verify_and_restore(restore=True)
    return list(verdict.get("tampered_files") or [])


def _find_agy_exe() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path(os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"))
    return str(candidate) if candidate.exists() else None


def _find_codex_cmd() -> list[str] | None:
    """优先直调 node.exe + codex.js，彻底绕过 codex.cmd 防止 Windows 闪黑框。"""
    npm_root = Path(os.path.expandvars(r"%APPDATA%\npm"))
    codex_js = npm_root / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    node_exe = shutil.which("node") or (
        r"C:\Program Files\nodejs\node.exe" if Path(r"C:\Program Files\nodejs\node.exe").exists() else None
    )
    if node_exe and codex_js.exists():
        return [node_exe, str(codex_js)]

    for name in ("codex.cmd", "codex"):
        found = shutil.which(name)
        if found:
            return [found]
    candidate = npm_root / "codex.cmd"
    return [str(candidate)] if candidate.exists() else None


class AgyRunner:
    """驱动本机 Antigravity CLI（Gemini 3.8 Flash / Gemini 4 Neon / Claude Opus 5.5 账号态）。"""

    def __init__(self, ring0_guard: Ring0IntegrityGuard | None = None, *, seal_path: Path | None = None) -> None:
        self._lineage_seal_path = seal_path
        self._conversation_id: str | None = None
        self._model_family: str = "gemini"
        self._active_in_ram: bool = False
        self._active_proc: asyncio.subprocess.Process | None = None
        self._loaded_cards: set[str] = set()
        self._ring0_guard: Ring0IntegrityGuard | None = ring0_guard
        self.last_ring0_restored: list[str] = []

    @property
    def is_alive(self) -> bool:
        return self._active_in_ram

    def bind_persisted(self, conv_id: str | None, family: str) -> None:
        clean_id = (conv_id or "").strip() or None
        if self._conversation_id != clean_id or self._model_family != family:
            self._conversation_id = clean_id
            self._model_family = family
            self._loaded_cards.clear()

    def park(self) -> None:
        """休眠卸载运行态标志，但保留已持久化的 conversation_id 指针供下次直接续聊。"""
        self._active_in_ram = False

    async def ask(
        self,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
    ) -> str:
        exe = _find_agy_exe()
        if not exe:
            raise RuntimeError("未找到本机 agy.exe。")

        attachments = attachments or []
        att_block = _format_attachment_prompt(attachments)
        tail_block = f"{att_block}{_runtime_identity_note(route, seal_path=self._lineage_seal_path)}"
        is_fresh = self._conversation_id is None
        new_cards = [(f, c) for f, c in vault_cards if f not in self._loaded_cards]

        if is_fresh:
            payload = str(
                build_cold_start_prompt(
                    f"{prompt}{tail_block}",
                    vault_cards=new_cards,
                    guard_alerts=guard_alerts,
                    include_agents=False,  # agy 自动加载工作区 AGENTS.md
                    recent_handoff=recent_handoff,
                )
            )
        else:
            payload = str(
                build_continuation_prompt(
                    f"{prompt}{tail_block}",
                    new_cards=new_cards,
                    extra_context=recent_handoff,
                )
            )

        cmd = [
            exe,
            "--output-format",
            "stream-json",
            "--print-timeout",
            "0",
            "--dangerously-skip-permissions",
        ]
        if route.model:
            cmd.extend(["--model", route.model])
        extra_dirs: list[str] = []
        if THESIS_DIR.exists():
            extra_dirs.append(str(THESIS_DIR))
        for p in attachments:
            parent = str(p.parent)
            if parent not in extra_dirs and parent.lower() != str(ROOT_DIR).lower():
                extra_dirs.append(parent)
        for d in extra_dirs:
            cmd.extend(["--add-dir", d])
        if self._conversation_id:
            cmd.extend(["--conversation", self._conversation_id])

        # 强制通过 isolation_guard 剥离 .env 全部后台机密，仅保留代理与基础系统运行环境
        proxy_env = resolve_working_proxy_env(os.environ)
        child_env = build_sanitized_agent_env(base_env=proxy_env)
        self.last_ring0_restored = []
        active_guard = _resolve_active_ring0_guard(self._ring0_guard)
        if active_guard is not None:
            try:
                if not getattr(self, "_defer_ring0_to_orchestrator", False):
                    active_guard.sync_host_baseline()
                elif not active_guard.manifest_path.is_file():
                    active_guard.sync_host_baseline()
            except Exception:
                pass
            active_guard.enter_subprocess_guard()

        def _track_proc(p: asyncio.subprocess.Process | None) -> None:
            self._active_proc = p

        def _track_conversation(conv: str) -> None:
            self._conversation_id = conv

        try:
            rc, out, err = await run_agy_async(
                cmd,
                payload.encode("utf-8"),
                cwd=ROOT_DIR,
                env=child_env,
                timeout=CLI_WALL_TIMEOUT_SEC,
                idle_timeout=CLI_IDLE_TIMEOUT_SEC,
                on_proc=_track_proc,
                on_conversation=_track_conversation,
            )
        finally:
            if active_guard is not None:
                active_guard.exit_subprocess_guard()
                if not getattr(self, "_defer_ring0_to_orchestrator", False):
                    try:
                        v_res = active_guard.verify_and_restore(restore=True)
                        self.last_ring0_restored = list(v_res.get("tampered_files") or [])
                    except Exception:
                        pass

        result = CliResult("agy", _track_conversation)
        result.feed(out.encode("utf-8"))
        answer = result.finish()
        if rc != 0:
            if "invalid model" in err.lower():
                # 官方模型名称变更时自动刷新本地目录缓存
                try:
                    get_model_tiers(force_refresh=True)
                except Exception:
                    pass
            raise RuntimeError(f"Antigravity ({route.tag}) 失败（exit={rc}）。")

        if result.failed:
            raise RuntimeError(f"Antigravity ({route.tag}) 执行失败。")
        for f, _ in new_cards:
            self._loaded_cards.add(f)
        self._active_in_ram = True
        return answer or "已完成，无额外输出。"

    async def destroy(self, reason: str) -> None:
        if self._active_proc and self._active_proc.returncode is None:
            try:
                self._active_proc.kill()
            except Exception:
                pass
        self._active_in_ram = False
        if self._conversation_id is None:
            return
        old_id = self._conversation_id
        self._conversation_id = None
        self._loaded_cards.clear()
        append_blackbox("AGY 会话销毁", f"- reason: {reason}\n- old_conversation_id: `{old_id}`")


class CodexRunner:
    """驱动本机 Codex CLI（--ephemeral 无痕模式，绝不污染 Codex 桌面端会话列表）。"""

    def __init__(self, ring0_guard: Ring0IntegrityGuard | None = None, *, seal_path: Path | None = None) -> None:
        self._lineage_seal_path = seal_path
        self._active = False
        self._recent_turns: list[tuple[str, str]] = []
        self._active_proc: asyncio.subprocess.Process | None = None
        self._loaded_cards: set[str] = set()
        self._ring0_guard: Ring0IntegrityGuard | None = ring0_guard
        self.last_ring0_restored: list[str] = []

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
    ) -> str:
        game_on, game_reason = is_fullscreen_or_game_active()
        if game_on:
            raise GameGuardActiveError(f"GameGuard 已拦截本地 Codex CLI ({game_reason})，自动切换纯内存 HTTPS 通道。")

        base_cmd = _find_codex_cmd()
        if not base_cmd:
            raise RuntimeError("未找到本机 codex CLI。")

        attachments = attachments or []
        att_block = _format_attachment_prompt(attachments)
        effort_cfg = f'model_reasoning_effort="{route.effort}"'
        recent_block = ""
        if not recent_handoff and self._recent_turns:
            snippets = [f"老板：{u[:160]}\n贾维斯：{a[:200]}" for u, a in self._recent_turns[-3:]]
            recent_block = "\n--- 本次会话近 3 轮摘要 ---\n" + "\n".join(snippets) + "\n"

        payload = build_cold_start_prompt(
            f"{recent_block}{prompt}{att_block}{_runtime_identity_note(route, seal_path=getattr(self, '_lineage_seal_path', None))}",
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=True,
            recent_handoff=recent_handoff,
        )
        cmd = [
            *base_cmd,
            "exec",
            "--json",
            "--ephemeral",
            "--skip-git-repo-check",
            "-s",
            "workspace-write",
            "-c",
            effort_cfg,
            "-C",
            str(ROOT_DIR),
        ]
        if route.model:
            cmd.extend(["-m", route.model])
        extra_dirs: list[str] = []
        if THESIS_DIR.exists():
            extra_dirs.append(str(THESIS_DIR))
        for p in attachments:
            if p.suffix.lower() in IMAGE_EXTS and p.exists():
                cmd.extend(["-i", str(p)])
            parent = str(p.parent)
            if parent not in extra_dirs and parent.lower() != str(ROOT_DIR).lower():
                extra_dirs.append(parent)
        for d in extra_dirs:
            cmd.extend(["--add-dir", d])

        # 强制通过 isolation_guard 剥离 .env 全部后台机密，并在 WinJobProcessGuard 进程树围栏内执行
        proxy_env = resolve_working_proxy_env(os.environ)
        child_env = build_sanitized_agent_env(base_env=proxy_env)
        self.last_ring0_restored = []
        active_guard = _resolve_active_ring0_guard(self._ring0_guard)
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
            with tempfile.TemporaryDirectory(prefix="jarvis-codex-") as tmp, WinJobProcessGuard() as job_guard:
                final_file = Path(tmp) / "last-message.txt"
                cmd.extend(["-o", str(final_file), "-"])
                proc = await asyncio.create_subprocess_exec(
                    *cmd, cwd=str(ROOT_DIR), env=child_env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **win_subprocess_kwargs(below_normal=True),
                )
                self._active_proc = proc
                job_guard.assign_pid(proc.pid)

                def terminate() -> None:
                    job_guard.terminate_and_close()
                    if proc.returncode is None:
                        kill_process_tree(proc.pid)
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass

                result = CliResult("codex")
                await drain_cli_process(
                    proc, payload.encode("utf-8"), result.feed, lambda _: None,
                    idle=CLI_IDLE_TIMEOUT_SEC, wall=CLI_WALL_TIMEOUT_SEC, terminate=terminate,
                )
                out = result.finish()
                if proc.returncode != 0 or result.failed:
                    raise RuntimeError(f"GPT ({route.tag}) 失败（exit={proc.returncode}）。")
                if not result.answer.strip() and final_file.is_file():
                    out = final_file.read_text(encoding="utf-8").strip() or out
        finally:
            self._active_proc = None
            if active_guard is not None:
                active_guard.exit_subprocess_guard()
                if not getattr(self, "_defer_ring0_to_orchestrator", False):
                    try:
                        v_res = active_guard.verify_and_restore(restore=True)
                        self.last_ring0_restored = list(v_res.get("tampered_files") or [])
                    except Exception:
                        pass

        self._active = True
        self._recent_turns.append((prompt, out))
        if len(self._recent_turns) > 3:
            self._recent_turns = self._recent_turns[-3:]
        for f, _ in vault_cards:
            self._loaded_cards.add(f)

        return out or "已完成，无额外输出。"

    async def destroy(self, reason: str) -> None:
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
        append_blackbox("Codex 无痕会话重置", f"- reason: {reason}\n- cleared_turns: {turns}")


class DomesticOpenAIRunner:
    """国内免 VPN 兜底引擎（纯标准库 urllib，兼容 DeepSeek / 智谱 / 硅基流动 / 通义千问 / Ollama）。"""

    def __init__(self, *, seal_path: Path | None = None) -> None:
        self._lineage_seal_path = seal_path
        self._recent_turns: list[tuple[str, str]] = []

    @property
    def is_alive(self) -> bool:
        return bool(self._recent_turns)

    def _call_sync(self, url: str, api_key: str, model: str, messages: list[dict]) -> str:
        body = json.dumps({"model": model, "messages": messages, "temperature": 0.4}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return str(data["choices"][0]["message"]["content"]).strip()

    async def ask(
        self,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
    ) -> str:
        api_key = os.environ.get("DOMESTIC_API_KEY", "").strip()
        if not api_key:
            from app.config import load_dotenv

            load_dotenv()
            api_key = os.environ.get("DOMESTIC_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("未配置国内备用 DOMESTIC_API_KEY。")
        base = os.environ.get("DOMESTIC_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
        model = route.model or os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat"
        url = f"{base}/chat/completions"

        # 为纯文本兜底模型内联读取文本/代码/Word(.docx)/可读PDF附件，图片则明确告知
        att_notes: list[str] = []
        for p in attachments or []:
            suf = p.suffix.lower()
            if suf in IMAGE_EXTS:
                att_notes.append(f"\n[附件图片：{p.name}（当前为纯文本 DeepSeek 兜底通道，暂无法看图，连上海外代理后自动走多模态）]")
            else:
                snippet, status = extract_attachment_file(p, max_chars=6000)
                if status == "ok" and snippet is not None:
                    att_notes.append(f"\n--- 附件 {p.name} ---\n{snippet}")
                else:
                    att_notes.append(f"\n[附件：{p.name}（二进制格式 {suf or 'unknown'} 暂无法由纯文本兜底直读）]")

        sys_prompt, user_turn_msg = build_cold_start_prompt(
            prompt + "".join(att_notes) + _runtime_identity_note(route, seal_path=self._lineage_seal_path),
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
            recent_handoff=recent_handoff,
            split_layout=True,
        )
        messages: list[dict] = [{"role": "system", "content": sys_prompt}]
        if not recent_handoff:
            for u, a in self._recent_turns[-3:]:
                messages.append({"role": "user", "content": u})
                messages.append({"role": "assistant", "content": a})
        messages.append({"role": "user", "content": user_turn_msg})

        reply = await asyncio.to_thread(self._call_sync, url, api_key, model, messages)
        self._recent_turns.append((prompt, reply))
        if len(self._recent_turns) > 3:
            self._recent_turns = self._recent_turns[-3:]
        return reply or "已完成。"

    async def destroy(self, reason: str) -> None:
        self._recent_turns.clear()


class OpenAIWatergateRunner:
    """OpenAI $40 API 赠金水闸顶班引擎（平时零消耗待命，仅当 OAuth 订阅滚动配额触顶/429/超时时在切 DeepSeek 前无缝接管）。"""

    def __init__(self, policy_getter: Callable[[], ButlerPolicy], *, seal_path: Path | None = None) -> None:
        self._lineage_seal_path = seal_path
        self._policy_getter = policy_getter
        self._recent_turns: list[tuple[str, str]] = []

    @property
    def is_alive(self) -> bool:
        return bool(self._recent_turns)

    async def ask(
        self,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
    ) -> str:
        policy = self._policy_getter()
        watergate = policy.watergate
        if watergate is None:
            raise RuntimeError("未初始化 Butler ApiWatergate。")

        att_notes: list[str] = []
        for p in attachments or []:
            suf = p.suffix.lower()
            if suf in IMAGE_EXTS:
                att_notes.append(f"\n[附件图片：{p.name}（当前为纯文本 API 备勤通道，暂不传图）]")
            else:
                snippet, status = extract_attachment_file(p, max_chars=6000)
                if status == "ok" and snippet is not None:
                    att_notes.append(f"\n--- 附件 {p.name} ---\n{snippet}")
                else:
                    att_notes.append(f"\n[附件：{p.name}]")

        recent_block = ""
        if not recent_handoff and self._recent_turns:
            snippets = [f"老板：{u[:160]}\n贾维斯：{a[:200]}" for u, a in self._recent_turns[-3:]]
            recent_block = "\n--- 本次会话近 3 轮摘要 ---\n" + "\n".join(snippets) + "\n"

        sys_prompt, user_turn_msg = build_cold_start_prompt(
            f"{recent_block}{prompt}{''.join(att_notes)}{_runtime_identity_note(route, seal_path=self._lineage_seal_path)}",
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
            recent_handoff=recent_handoff,
            split_layout=True,
        )
        req_model = (route.model or "").strip()
        is_deep = ("astra" in req_model.lower()) or (route.effort in ("high", "xhigh"))
        wg_resp = await watergate.infer_async(
            provider="openai",
            model=req_model or None,
            user_message=user_turn_msg,
            system_instruction=sys_prompt,
            effort=route.effort,
            max_output_tokens=4096,
            temperature=0.3,
            timeout_sec=120.0,
            is_deep=is_deep,
            is_fast=(route.effort == "low"),
        )
        reply = (wg_resp.text or "").strip()
        self._recent_turns.append((prompt, reply))
        if len(self._recent_turns) > 3:
            self._recent_turns = self._recent_turns[-3:]
        return reply or "已完成。"

    async def destroy(self, reason: str) -> None:
        self._recent_turns.clear()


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
        agy_r = AgyRunner(ring0_guard=ring0_guard, seal_path=seal_path)
        codex_r = CodexRunner(ring0_guard=ring0_guard, seal_path=seal_path)
        agy_r._defer_ring0_to_orchestrator = True  # type: ignore[attr-defined]
        codex_r._defer_ring0_to_orchestrator = True  # type: ignore[attr-defined]
        self.runners: dict[
            str,
            AgyRunner | CodexRunner | OpenAIWatergateRunner | DomesticOpenAIRunner | CustomApiRunner,
        ] = {
            "agy": agy_r,
            "codex": codex_r,
            "watergate": OpenAIWatergateRunner(policy_getter, seal_path=seal_path),
            "domestic": DomesticOpenAIRunner(seal_path=seal_path),
        }
        self.lock: asyncio.Lock | None = None
        self.turn_count: int = 0
        self.last_active: float = time.monotonic()
        self.awaiting_core_confirm: bool = False
        self.busy: bool = False
        self.orchestra_handoff: list[tuple[str, str]] = []
        self.sticky_mode: str | None = None
        self.sticky_high_tier: bool = False
        self.sticky_effort: str | None = None
        self.last_fallback_reason: str = ""
        self.last_actual_tag: str = ""
        self.last_actual_model: str = ""
        self.last_actual_reason: str = ""
        self.last_route: RouteDecision | None = None
        self.last_slot = "fast"
        self.recent_dialogue: list[tuple[str, str]] = []

    def clear_routing_context(self) -> None:
        self.last_route = None
        self.last_slot = "fast"
        self.recent_dialogue.clear()

    def get_runner(
        self, provider: str
    ) -> AgyRunner | CodexRunner | OpenAIWatergateRunner | DomesticOpenAIRunner | CustomApiRunner:
        if provider == "watergate_openai":
            ov = (get_brain_config().get("builtin_overrides") or {}).get("watergate_openai") or {}
            b_url = str(ov.get("base_url") or "https://api.openai.com/v1").strip().lower()
            if "api.openai.com" in b_url:
                return self.runners["watergate"]
        if provider in self.runners:
            return self.runners[provider]
        if provider == "watergate_gemini" or provider == "watergate_openai" or provider.startswith("custom:"):
            runner = CustomApiRunner(provider)
            self.runners[provider] = runner
            return runner
        raise KeyError(f"未知的推理后端渠道：{provider}")

    def any_alive(self) -> bool:
        return any(r.is_alive for r in self.runners.values())


class SessionOrchestrator:
    """事件驱动的全能总秘调度器：多端独立并发通道 + 自动路由 + 交响双脑推演 + 故障兜底 + 轮次/闲置自净重建。"""

    def __init__(
        self,
        settings: HudSettings,
        on_status: Callable[[str], None] | None = None,
        on_mode_change: Callable[[str], None] | None = None,
        on_busy_change: Callable[[bool], None] | None = None,
        *,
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
        self._on_mode_change = on_mode_change
        self._on_busy_change = on_busy_change

        self.policy = policy if policy is not None else ButlerPolicy()
        self.orchestra = orchestra if orchestra is not None else OrchestraEngine(default_policy=self.policy)
        self._lineage_seal_path: Path | None = Path(lineage_seal_path) if lineage_seal_path is not None else None
        if not _is_test_runtime():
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
        self._confirmed_core_ops = 0
        self._core_confirm_epoch = 0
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
        self._cloud_pull_since_ts = 0.0
        self._cloud_sync_in_flight = False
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

    def _sync_cloud_context_blocking(self, *, timeout: float = 3.0) -> int:
        if not self._enable_cloud_sync:
            return 0
        base, tok = self._resolve_cloud_sync_endpoint()
        if not base or not tok:
            return 0
        try:
            ledger = self._ensure_ledger()
            snap = ledger.export_cloud_snapshot(max_recent_tokens=4000)
            snap["pull_since_ts"] = float(self._cloud_pull_since_ts)
            body = json.dumps(snap, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/context/sync",
                data=body,
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                method="POST",
            )
            direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with direct.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            ecs_turns = data.get("ecs_turns") if isinstance(data, dict) else None
            inserted = 0
            if isinstance(ecs_turns, list) and ecs_turns:
                inserted = ledger.merge_cloud_turns(ecs_turns)
                max_ts = max(float(it.get("ts") or 0.0) for it in ecs_turns if isinstance(it, dict))
                if max_ts > self._cloud_pull_since_ts:
                    self._cloud_pull_since_ts = max_ts
            self._last_cloud_sync_mono = time.monotonic()
            return inserted
        except Exception:
            return 0

    def _schedule_cloud_context_sync(self) -> None:
        if not self._enable_cloud_sync or self._cloud_sync_in_flight:
            return
        self._cloud_sync_in_flight = True

        async def _job() -> None:
            try:
                await asyncio.to_thread(self._sync_cloud_context_blocking, timeout=3.0)
            finally:
                self._cloud_sync_in_flight = False

        if self._loop.is_running():
            self._loop.create_task(_job())

    def _summarize_for_working_memory_sync(self, prev_summary: str, turns: list[dict]) -> str:
        blocks = []
        for t in turns:
            blocks.append(f"[{t.get('channel')}/{t.get('model')}] 老板：{t.get('user_text')}\n贾维斯：{t.get('assistant_text')}")
        transcript = "\n\n".join(blocks)
        if len(transcript) > 24000:
            transcript = transcript[-24000:]

        load_dotenv()
        api_key = os.environ.get("DOMESTIC_API_KEY", "").strip()
        base = os.environ.get("DOMESTIC_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
        model = os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat"
        if api_key:
            sys_p = (
                "你是对话工作记忆压缩器。请把【已有工作记忆】和【新增完整对话】整合成一份 ≤1200 字的高密度工作记忆卡：\n"
                "1. 保留进行中的话题与上下文脉络；2. 精确保留所有数字、日期、文件名、端口、技术决定与承诺（严禁模糊）；"
                "3. 列出尚未解决的问题与老板当前所处场景。只输出压缩后的工作记忆正文，禁套话。"
            )
            user_p = f"【已有工作记忆】\n{prev_summary or '（无）'}\n\n【新增完整对话】\n{transcript}"
            payload = {
                "model": model,
                "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}],
                "temperature": 0.2,
            }
            req = urllib.request.Request(
                f"{base}/chat/completions",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                method="POST",
            )
            direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with direct.open(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            summary = str(data["choices"][0]["message"]["content"]).strip()
            if summary:
                return summary

        # 离线确定性保底摘要（按整轮保留关键句）
        tail = turns[-6:]
        lines = [prev_summary.strip()] if prev_summary.strip() else []
        for t in tail:
            lines.append(f"- 老板：{str(t.get('user_text') or '')[:140]} -> 贾维斯：{str(t.get('assistant_text') or '')[:180]}")
        return "\n".join(lines[-10:]).strip()

    async def _run_background_compaction(self, channel: str, family: str) -> bool:
        slot_key = f"{channel}:{family}"
        if slot_key in self._compacting_slots:
            return False
        if is_fullscreen_or_game_active()[0]:
            return False
        self._compacting_slots.add(slot_key)
        try:
            ledger = self._ensure_ledger()
            wm = ledger.get_working_memory()
            covered = int(wm.get("covered_until_seq") or 0)
            new_turns = ledger.get_turns_since(covered, limit=80)
            if not new_turns:
                ledger.clear_session(channel, family)
                return False
            summary = await asyncio.to_thread(
                self._summarize_for_working_memory_sync,
                str(wm.get("summary_text") or ""),
                new_turns,
            )
            max_seq = int(new_turns[-1]["seq"])
            ledger.save_working_memory(summary, max_seq)
            ledger.clear_session(channel, family)
            ch = self._channels.get(channel)
            if ch is not None:
                agy_runner = ch.runners.get("agy")
                if isinstance(agy_runner, AgyRunner) and agy_runner._model_family == family:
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
        # 桌面正在推理时，手机端状态不覆盖桌面实时进度条
        if channel != "desktop" and self._channels["desktop"].busy:
            return
        try:
            self._on_status(_localize_status(text))
        except Exception:
            pass

    def _emit_mode(self, mode: str) -> None:
        if self._on_mode_change:
            try:
                self._on_mode_change(mode)
            except Exception:
                pass

    def _emit_busy(self, busy: bool) -> None:
        if self._on_busy_change:
            try:
                self._on_busy_change(busy)
            except Exception:
                pass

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
                r.park()
            else:
                await r.destroy(f"[{ch.name}] {reason}")
        ch.awaiting_core_confirm = False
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

    async def _destroy_channel(self, ch: _ChannelState, reason: str, sweep_done: bool = True) -> None:
        ch.clear_routing_context()
        for r in ch.runners.values():
            await r.destroy(f"[{ch.name}] {reason}")
        ch.turn_count = 0
        ch.awaiting_core_confirm = False
        ch.orchestra_handoff.clear()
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
            for r in ch.runners.values():
                await r.destroy(f"[{ch.name}] {reason}")
            ch.turn_count = 0
            ch.awaiting_core_confirm = False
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
        self._channels["desktop"].clear_routing_context()
        self._channels["desktop"].sticky_mode = None if mode == "auto" else mode
        self._channels["desktop"].sticky_high_tier = False
        self._channels["desktop"].sticky_effort = None
        self._emit_mode(mode)
        label = {"auto": "AUTO 智能调度", "gemini": "Gemini", "claude": "Claude Opus", "gpt": "GPT 5x"}[mode]
        self._emit_status(f"在线 · {label}")  # _emit_status 统一本地化（en: Online · AUTO Smart Routing）

    def submit(
        self,
        user_text: str,
        on_done: Callable[[str], None],
        on_error: Callable[[str], None],
        attachments: list[Path] | None = None,
        channel: str = "desktop",
    ) -> None:
        asyncio.run_coroutine_threadsafe(
            self._handle_submit(user_text, on_done, on_error, attachments or [], channel=channel),
            self._loop,
        )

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

    async def _apply_inner_session_ctl(self, ch: _ChannelState, ctl: dict[str, str | None]) -> None:
        """执行内层大脑通过 `session_ctl` 或 `[SESSION_CTL:...]` 提交的受控状态切换。"""
        act = str(ctl.get("action") or "")
        if act == "reset_topic":
            await self._destroy_channel(ch, "内层大脑 session_ctl：新话题翻篇", sweep_done=True)
            if not is_fullscreen_or_game_active()[0]:
                try:
                    self._ensure_ledger().mark_channel_reset(ch.name)
                except Exception:
                    pass
            return

        if act == "set_mode":
            ch.clear_routing_context()
            target_m = str(ctl.get("mode") or "auto").strip().lower()
            target_e = ctl.get("effort")
            if target_m == "auto":
                ch.sticky_mode = None
                ch.sticky_high_tier = False
                ch.sticky_effort = None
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

    async def _run_orchestra_turn(
        self,
        ch: _ChannelState,
        prompt: str,
        route: RouteDecision,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path],
        recent_handoff: str,
    ) -> str:
        """通过 OrchestraEngine.parallel 并发执行双脑独立 ContextFirewall 推演并收敛为 3~5 行管家拍板结论。"""
        t0 = time.perf_counter()
        butler_static_sys, semi_ctx = build_cold_start_sections(
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
            recent_handoff=recent_handoff,
        )
        time_ctx = build_time_context()
        creator_block = _active_creator_prompt_block(self._lineage_seal_path)
        if creator_block:
            time_ctx = f"{time_ctx}\n\n{creator_block}"

        att_blocks: list[str] = []
        for p in attachments:
            snippet, status = extract_attachment_file(p, max_chars=8000)
            if status == "ok" and snippet is not None:
                att_blocks.append(ContextFirewall.wrap_untrusted(f"attachment:{p.name}", snippet, max_chars=8000))
            else:
                att_blocks.append(f"[附带本地文件：{p.name}]")
        att_ctx = "\n\n".join(att_blocks)

        branches = route.branches
        if not branches:
            from app.router import build_orchestra_route

            branches = build_orchestra_route().branches

        outcomes = await self.orchestra.parallel(
            branches,
            lambda br: build_orchestra_branch_task(
                br,
                user_prompt=prompt,
                semi_static_context=semi_ctx,
                time_context=time_ctx,
                attachment_context=att_ctx,
            ),
            policy=self.policy,
            max_concurrency=2,
            fail_fast=False,
        )

        branch_records: list[tuple[OrchestraBranch, TaskResult, dict]] = []
        branch_perspectives: list[tuple[OrchestraBranch, dict]] = []
        branch_errors: list[str] = []

        for br, out in zip(branches, outcomes):
            if isinstance(out, BaseException):
                branch_errors.append(f"{br.tag}: {out}")
                continue
            assert isinstance(out, TaskResult)
            raw_obj = out.parsed if out.parsed is not None else out.text
            distilled = ContextFirewall.distill_result(
                raw_obj,
                contract=ORCHESTRA_PERSPECTIVE_CONTRACT,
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
            synth_task = build_orchestra_synthesis_task(
                user_prompt=prompt,
                branch_perspectives=branch_perspectives,
                butler_static_system=butler_static_sys,
                semi_static_context=semi_ctx,
                time_context=time_ctx,
            )
            try:
                synth_res = await self.orchestra.step(synth_task, policy=self.policy)
                candidate_txt = (synth_res.text or "").strip()
                if candidate_txt and not ESCALATE_RE.search(candidate_txt):
                    final_reply = clamp_boss_view(candidate_txt, 5)
                    synth_via = f"{synth_res.model} ({synth_res.via})"
            except Exception as synth_exc:
                branch_errors.append(f"synthesis_fallback: {synth_exc}")

        if not final_reply:
            final_reply = format_butler_convergence_fallback(branch_perspectives)

        elapsed_sec = time.perf_counter() - t0
        append_blackbox(
            f"Orchestra 双脑交响推演明细 [{ch.name}]",
            format_orchestra_blackbox_detail(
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
        wg = getattr(self.policy, "watergate", None)
        can_use_oai_api = wg is not None and wg.checkout_api_key_for_cli("openai") is not None

        if game_active:
            fb_slot = resolve_configured_slot_route("fallback", f"全屏游戏零打扰 ({game_reason})")
            if fb_slot is not None:
                https_nodes = [
                    r for r in (fb_slot, *fb_slot.fallbacks) if r.provider not in ("agy", "codex", "orchestra")
                ]
                if https_nodes:
                    return tuple(https_nodes)
            dom_route = RouteDecision(
                provider="domestic",
                model=os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat",
                effort="medium",
                tag="DeepSeek·静音",
                reason=f"全屏游戏零打扰模式 ({game_reason})：零子进程直连 DeepSeek HTTPS",
            )
            if can_use_oai_api:
                is_deep = primary.effort in ("high", "xhigh")
                wg_model = "gpt-6.2-astra" if is_deep else "gpt-6.2-sol"
                wg_route = RouteDecision(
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
            wg_route = RouteDecision(
                provider="watergate",
                model=wg_model,
                effort=wg_effort,
                reason=f"订阅配额耗尽自动切 OpenAI 赠金 API 顶班：{wg_model}",
                tag=wg_tag,
            )
            raw_chain.insert(insert_at, wg_route)

        if is_agy_auth_tripped()[0]:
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
        if game_active:
            return f"全屏游戏零打扰模式启用（{game_reason or '静音护盾'}）"
        if agy_auth_expired:
            return "目标账号登录态待刷新"
        err_low = str(last_err or "").lower()
        if isinstance(last_err, AgyOfflineError) or any(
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
        drawer_context: str = "",
        game_active: bool = False,
        game_reason: str = "",
    ) -> tuple[str, RouteDecision]:
        ch.last_fallback_reason = ""
        if primary.provider == "unconfigured" or (not _is_test_runtime() and not is_skill_lit("core.brain")):
            raise BrainNotReadyError(brain_not_ready_message())
        agy_pre_tripped = (not game_active) and (primary.provider == "agy") and is_agy_auth_tripped()[0]
        chain = self._build_execution_chain(primary, game_active=game_active, game_reason=game_reason)
        last_err: Exception | None = None
        agy_auth_expired = agy_pre_tripped
        agy_offline_seen = False
        ch_prefix = "iPhone · " if ch.name == "mobile" else ""
        handoff_ctx = recent_handoff
        if ch.orchestra_handoff:
            orch_Digest = "\n".join(
                f"老板：{u[:120]}\n贾维斯（双脑收敛）：{a[:220]}"
                for u, a in ch.orchestra_handoff[-2:]
            )
            handoff_ctx = (
                f"{handoff_ctx}\n\n--- [本会话双脑会诊结论衔接] ---\n{orch_Digest}".strip()
                if handoff_ctx
                else f"--- [本会话双脑会诊结论衔接] ---\n{orch_Digest}"
            )

        creator_extra_block = _active_creator_prompt_block(self._lineage_seal_path)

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
            attempt_started = time.monotonic()
            try:
                if route.provider == "orchestra":
                    route_handoff = handoff_ctx
                    if not game_active and not route_handoff:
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
                    )
                    ch.orchestra_handoff.append((prompt, reply))
                    if len(ch.orchestra_handoff) > 2:
                        ch.orchestra_handoff = ch.orchestra_handoff[-2:]
                else:
                    runner = ch.get_runner(route.provider)
                    route_handoff = handoff_ctx
                    if isinstance(runner, AgyRunner):
                        family = self._route_family(route)
                        if not game_active:
                            try:
                                ledger = self._ensure_ledger()
                                sess = ledger.get_session(ch.name, family)
                                persisted_id = str(sess.get("conversation_id") or "")
                                if persisted_id and int(sess.get("est_context_tokens") or 0) >= self.settings.hard_context_tokens:
                                    ledger.clear_session(ch.name, family)
                                    await runner.destroy("达到上下文硬上限强制换气")
                                    persisted_id = ""
                                else:
                                    runner.bind_persisted(persisted_id or None, family)
                                if not route_handoff:
                                    if persisted_id:
                                        route_handoff, _ = ledger.build_delta_context(
                                            ch.name,
                                            family,
                                            current_session_ref=persisted_id,
                                            max_tokens=4000,
                                        )
                                    else:
                                        route_handoff, _ = ledger.build_seed_context(
                                            ch.name,
                                            max_recent_tokens=4000,
                                        )
                            except Exception:
                                pass
                    elif not game_active and not route_handoff:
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
                        append_blackbox(
                            f"订阅配额耗尽自动切 OpenAI 赠金 API 顶班 [{ch.name}]",
                            f"- 原定: `{primary.tag}` 失败 (`{err_summary}`)\n- 顶班: `{route.tag}` (`{route.model}` via `ApiWatergate`) 成功",
                        )
                    else:
                        append_blackbox(
                            f"自动路由兜底成功 [{ch.name}]",
                            f"- 原定: `{primary.tag}` 失败 (`{err_summary}`)\n- 切换: `{route.tag}` 成功",
                        )
                    if agy_auth_expired:
                        now_ts = time.monotonic()
                        if self._last_auth_warn_ts == 0.0 or (now_ts - self._last_auth_warn_ts) >= 43200.0:
                            self._last_auth_warn_ts = now_ts
                            reply = f"{reply}\n（顺带提醒，Sir：{AGY_REAUTH_HINT}）"
                return reply, route
            except Exception as exc:
                last_err = exc
                duration = time.monotonic() - attempt_started
                if route.provider in ("agy", "codex") and duration >= CLI_MIDTASK_THRESHOLD_SEC:
                    minutes = max(1, round(duration / 60))
                    ch.last_route = route
                    append_blackbox(
                        f"重度任务中断 [{ch.name}]",
                        f"- node: `{route.tag}` | elapsed: {duration:.1f}s | error: `{type(exc).__name__}`",
                    )
                    return (
                        f"当前重度任务在执行中途连接中断（已运行约 {minutes} 分钟），"
                        "已生成的文件已保留在原目录；回我一句「继续」即可接着往下做。",
                        route,
                    )
                if isinstance(exc, AgyOfflineError):
                    agy_offline_seen = True
                elif (
                    isinstance(exc, AgyAuthCircuitOpenError)
                    or (route.provider in ("agy", "orchestra") and is_agy_auth_error_text(str(exc)))
                ):
                    agy_auth_expired = True
                append_blackbox(
                    f"路由节点异常 [{ch.name}]",
                    f"- node: `{route.tag}` ({route.reason})\n- err: `{exc}`",
                )
                continue
        if not is_skill_lit("core.brain"):
            raise BrainNotReadyError(brain_not_ready_message())
        raise RuntimeError(f"所有候选模型均执行失败：{last_err}")

    async def _handle_submit(
        self,
        raw_text: str,
        on_done: Callable[[str], None],
        on_error: Callable[[str], None],
        attachments: list[Path] | None = None,
        channel: str = "desktop",
    ) -> None:
        text = raw_text.strip()
        attachments = attachments or []
        if not text and not attachments:
            return
        if not text and attachments:
            text = "请帮我看看附带的图片/文件。"

        ch = self._get_channel(channel)
        assert ch.lock is not None
        async with ch.lock:
            ch.busy = True
            self._emit_busy(True)
            try:
                user_utterance = _strip_system_wrapper(text)
                wrapper_prefix = text[: len(text) - len(user_utterance)] if (user_utterance and text.endswith(user_utterance)) else ""
                ch_prefix = "iPhone · " if ch.name == "mobile" else ""

                # 0. 开发者身份校验双因素门禁（0 Token 拦截纯口头声明，绝不放行给大模型）
                if not attachments:
                    lineage_trigger = lineage.parse_natural_lineage_trigger(user_utterance)
                    if lineage_trigger is not None:
                        ch.last_active = time.monotonic()
                        if lineage_trigger == "":
                            st_lin = lineage.get_lineage_status(seal_path=self._lineage_seal_path)
                            if st_lin.get("totp_bound"):
                                deny_msg = "身份校验需凭动态码而非口头声明。请附上验证器上的 6 位动态码（例如：Jarvis，是我 123456）。"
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

                # 1. 口语化「新话题 / 重开窗口 / 翻篇」识别（仅重置当前通道对话视野，长期记忆档案与 FTS 历史仍完整保留）
                standalone_target, standalone_eff = (
                    parse_standalone_switch(user_utterance) if not attachments else (None, None)
                )
                slash = re.match(r"^/(\w+)\b", user_utterance, re.IGNORECASE)
                deterministic_slash = slash and slash[1].lower() in {
                    "orchestra", "ds", "deepseek", "gpt", "codex", "sonnet", "claude",
                    "opus", "gemini", "agy", "auto", "new", "reset", "clear", "fresh",
                    "status", "model", "whoami", "brain",
                }
                intent = None
                if standalone_target is None and not deterministic_slash:
                    previous = ch.last_route
                    intent = await asyncio.to_thread(
                        classify_turn_intent, user_utterance,
                        current_mode=ch.sticky_mode or self._mode,
                        last_route_summary=(
                            {"model": previous.model, "slot": ch.last_slot, "effort": previous.effort}
                            if previous else None
                        ),
                        recent_dialogue=ch.recent_dialogue[-2:],
                        has_attachments=bool(attachments),
                    )
                lexical_reset, reset_remainder = parse_new_topic_intent(user_utterance)
                is_reset_cmd = intent.action == "reset_topic" if intent else lexical_reset
                if is_reset_cmd:
                    await self._destroy_channel(ch, "用户指令：新话题/重开窗口", sweep_done=True)
                    if not is_fullscreen_or_game_active()[0]:
                        try:
                            self._ensure_ledger().mark_channel_reset(ch.name)
                        except Exception:
                            pass
                    ch.last_active = time.monotonic()
                    if not reset_remainder and not attachments:
                        cur_lbl = get_mode_label(ch.sticky_mode or self._mode)
                        self._emit_status(f"{ch_prefix}新会话 · {cur_lbl}", channel=ch.name)
                        on_done(format_reset_reply())
                        return
                    user_utterance = reset_remainder or "请帮我看看附带的图片/文件。"
                    text = f"{wrapper_prefix}{user_utterance}" if wrapper_prefix else user_utterance

                # 2A. 纯切换模型短指令（0 Token 即刻持久锁定当前通道 sticky_mode / sticky_effort，杜绝下一条掉回 Hydrogen）
                if standalone_target is not None:
                    ch.clear_routing_context()
                    ch.last_active = time.monotonic()
                    if standalone_target == "auto":
                        ch.sticky_mode = None
                        ch.sticky_high_tier = False
                        ch.sticky_effort = None
                        if ch.name == "desktop":
                            self._mode = "auto"
                            self._emit_mode("auto")
                        self._emit_status(f"{ch_prefix}在线 · AUTO 智能调度", channel=ch.name)
                        on_done(format_switch_reply("auto"))
                        return
                    ch.sticky_mode = standalone_target
                    ch.sticky_effort = standalone_eff
                    ch.sticky_high_tier = standalone_eff in ("high", "xhigh")
                    hud_mode = "claude" if standalone_target == "sonnet" else standalone_target
                    if ch.name == "desktop" and hud_mode in VALID_MODES:
                        self._mode = hud_mode
                        self._emit_mode(hud_mode)
                    lbl = get_mode_label(standalone_target)
                    locked_probe = decide_route(
                        "你好",
                        mode=standalone_target,
                        force_deep=ch.sticky_high_tier,
                        explicit_effort=ch.sticky_effort,
                    )
                    status_badge = (
                        locked_probe.tag if is_route_matching_mode(locked_probe, standalone_target) else lbl
                    ) or lbl
                    self._emit_status(f"{ch_prefix}在线 · {status_badge}", channel=ch.name)
                    on_done(format_switch_reply(standalone_target, standalone_eff, locked_probe))
                    return

                # 2A-2. 纯查询当前大脑/模型状态（0 Token 由代码直接据实作答，杜绝 DeepSeek 照静态提示词虚报 Hydrogen）
                status_requested = intent.action == "query_status" if intent else is_model_status_query(user_utterance)
                if status_requested:
                    game_active_now, game_reason_now = is_fullscreen_or_game_active()
                    eff_now = ch.sticky_mode or self._mode
                    sticky_eff_now = ch.sticky_effort or ("high" if ch.sticky_high_tier else None)
                    probe = decide_route(
                        "你好",
                        mode=eff_now,
                        force_deep=ch.sticky_high_tier,
                        explicit_effort=sticky_eff_now,
                    )
                    en_ui = get_lang() == "en"
                    if game_active_now:
                        dom_m = os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat"
                        run_env = (
                            f"Local fullscreen-game mute ({game_reason_now}, direct DeepSeek)"
                            if en_ui
                            else f"本机全屏游戏静音（{game_reason_now}，直连 DeepSeek）"
                        )
                        next_brain = f"{dom_m} (DeepSeek·{'muted' if en_ui else '静音'})"
                    elif probe.provider == "domestic" and eff_now != "domestic":
                        run_env = (
                            "Local offline / overseas unreachable (DeepSeek fallback engaged)"
                            if en_ui
                            else "本机断梯/海外不可达（DeepSeek 自动兜底）"
                        )
                        next_brain = f"{probe.model or probe.provider} ({probe.tag})"
                    else:
                        run_env = "Local, directly online" if en_ui else "本机在线直连"
                        next_brain = f"{probe.model or probe.provider} ({probe.tag})"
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

                # 2B. 带任务正文的当轮显式指定模型（如“/sonnet 帮我润色...”或“切Claude sonnet 高，帮我审阅...”）
                raw_utterance_for_effort = user_utterance
                force_once_mode: str | None = None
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
                    if user_utterance.lower() == prefix or user_utterance.lower().startswith(prefix + " "):
                        ch.clear_routing_context()
                        if mname == "auto":
                            ch.sticky_mode = None
                            ch.sticky_high_tier = False
                            ch.sticky_effort = None
                            if ch.name == "desktop":
                                self._mode = "auto"
                                self._emit_mode("auto")
                            force_once_mode = "auto"
                        else:
                            force_once_mode = mname
                            force_once_effort = extract_explicit_effort(raw_utterance_for_effort)
                        stripped_body = user_utterance[len(prefix) :].strip()
                        if not stripped_body and not attachments:
                            lbl = MODE_LABELS.get(mname, mname.upper()) if get_lang() != "en" else get_mode_label(mname)
                            self._emit_status(f"{ch_prefix}在线 · {lbl}", channel=ch.name)
                            if mname == "auto":
                                on_done(format_switch_reply("auto"))
                            else:
                                ch.sticky_mode = mname
                                ch.sticky_high_tier = False
                                ch.sticky_effort = None
                                on_done(format_switch_reply(mname))
                            return
                        user_utterance = stripped_body or "请帮我看看附带的图片/文件。"
                        text = f"{wrapper_prefix}{user_utterance}" if wrapper_prefix else user_utterance
                        break

                if intent and intent.action in ("switch_model", "restore_auto"):
                    force_once_mode = "auto" if intent.action == "restore_auto" else intent.target_mode
                    force_once_effort = intent.effort
                    ch.clear_routing_context()
                    if force_once_mode == "auto" or intent.persistent_lock:
                        await self._apply_inner_session_ctl(ch, {
                            "action": "set_mode", "mode": force_once_mode, "effort": force_once_effort,
                        })
                        if not attachments and not has_attached_switch_task(user_utterance):
                            on_done(format_switch_reply(force_once_mode, force_once_effort))
                            return

                # 3. 零 Token 自动记忆自检 + 微信醒来前云端账本增量拉取（全屏游戏期间零文件扫描、零子进程）
                game_active, game_reason = is_fullscreen_or_game_active()
                guard_alerts: list[str] = []
                recent_handoff = ""
                if not ch.any_alive() and not game_active:
                    try:
                        gres = await self._safe_memory_guard(sweep_done_today=False)
                        guard_alerts = gres.get("alerts", [])
                    except Exception:
                        pass
                    if self._enable_cloud_sync and (time.monotonic() - self._last_cloud_sync_mono) > 90.0:
                        try:
                            await asyncio.to_thread(self._sync_cloud_context_blocking, timeout=1.5)
                        except Exception:
                            pass

                # 5. 智能路由（极速优先 + 自主升档）+ 按需匹配 Vault 胶囊 + 核心准则防擅改快照守卫
                effective_mode = "auto" if force_once_mode == "auto" else (force_once_mode or ch.sticky_mode or self._mode)
                explicit_requested_mode: str | None = None
                if force_once_mode in ("claude", "sonnet", "gpt", "gemini", "orchestra") or (
                    force_once_mode and force_once_mode.startswith("custom:")
                ):
                    explicit_requested_mode = force_once_mode
                elif force_once_mode is None and (
                    ch.sticky_mode in ("claude", "sonnet", "gpt", "gemini", "orchestra")
                    or (ch.sticky_mode and ch.sticky_mode.startswith("custom:"))
                ):
                    explicit_requested_mode = ch.sticky_mode

                has_audio = any(p.suffix.lower() in AUDIO_EXTS for p in attachments)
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
                reuse_previous = (
                    intent is not None and intent.action == "continue_prev"
                    and ch.last_route is not None and not has_audio
                )
                route = ch.last_route if reuse_previous else decide_route(
                    text,
                    mode=effective_mode,
                    has_attachments=bool(attachments),
                    has_audio=has_audio,
                    force_deep=force_deep,
                    explicit_effort=effective_effort,
                    preclassified_slot=intent.slot if intent and intent.action in ("switch_model", "route", "restore_auto", "reset_topic") else None,
                )
                vault_cards = match_vault_cards(user_utterance or text, max_cards=2)
                drawer_prefetch_ctx = _prefetch_memory_drawer_context(
                    user_utterance or text,
                    engine=self._memory_tree_engine,
                    reference_date=self._memory_tree_ref_date,
                )
                try:
                    unlit_hint = build_unlit_skill_hint(user_utterance or text)
                except Exception:
                    unlit_hint = ""
                if unlit_hint:
                    drawer_prefetch_ctx = f"{drawer_prefetch_ctx}\n{unlit_hint}".strip()

                # 远程手机通道永不放行核心准则写权限，仅桌面主通道支持二次确认放行
                is_confirm_turn = (ch.name == "desktop") and ch.awaiting_core_confirm and _is_exact_confirm(user_utterance)
                if ch.awaiting_core_confirm and _is_exact_cancel(user_utterance):
                    ch.awaiting_core_confirm = False

                snap_epoch = self._core_confirm_epoch
                core_snap = {} if game_active else _snapshot_core_files(self._ring0_guard)
                if is_confirm_turn:
                    self._confirmed_core_ops += 1

                t0 = time.monotonic()
                initial_tag = ""
                try:
                    full_reply, actual_route = await self._execute_with_fallback(
                        ch,
                        text,
                        route,
                        vault_cards,
                        guard_alerts,
                        attachments,
                        recent_handoff,
                        drawer_context=drawer_prefetch_ctx,
                        game_active=game_active,
                        game_reason=game_reason,
                    )
                    initial_tag = actual_route.tag
                    # 若极速模型自判难度超标输出 [ESCALATE:...]，跨模式通用拦截并同族无感升档重算
                    esc_m = ESCALATE_RE.search(full_reply) if (not game_active and actual_route.provider != "domestic") else None
                    if esc_m and len(full_reply.strip()) < 100:
                        esc_target = esc_m.group(1).lower()
                        esc_route = build_escalated_route(esc_target, family_mode=effective_mode)
                        if (
                            esc_route.provider != actual_route.provider
                            or esc_route.model != actual_route.model
                            or esc_route.effort != actual_route.effort
                        ):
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
                                drawer_context=drawer_prefetch_ctx,
                                game_active=game_active,
                                game_reason=game_reason,
                            )

                    # 零裸漏兜底：严禁任何 [ESCALATE:...] 内部暗号暴露给用户
                    if ESCALATE_INLINE_RE.search(full_reply):
                        cleaned_reply = _strip_escalate_tags(full_reply)
                        if cleaned_reply:
                            full_reply = cleaned_reply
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
                                drawer_context=drawer_prefetch_ctx,
                                game_active=game_active,
                                game_reason=game_reason,
                            )
                            full_reply = _strip_escalate_tags(full_reply)
                            if not full_reply:
                                full_reply = "收到，Sir，请发具体文件或补充要求，我直接为您处理。"
                except Exception:
                    if not is_confirm_turn and self._ring0_guard is not None:
                        try:
                            self._ring0_guard.verify_and_restore(restore=True)
                        except Exception:
                            pass
                    raise
                finally:
                    if is_confirm_turn:
                        self._confirmed_core_ops = max(0, self._confirmed_core_ops - 1)
                        self._core_confirm_epoch += 1
                elapsed = time.monotonic() - t0

                # 消费内层大脑通过 [SESSION_CTL:...] 或 `py -3 -m app.session_ctl` 发起的合规状态切换
                full_reply, inline_ctl = session_ctl.extract_and_strip_session_ctl(full_reply)
                cli_ctl = session_ctl.consume_pending_session_ctl(channel=ch.name)
                active_ctl = cli_ctl or inline_ctl
                if active_ctl is not None:
                    await self._apply_inner_session_ctl(ch, active_ctl)
                    if not full_reply:
                        full_reply = "已按您的意思调整妥当。"

                # 校验 Ring-0 核心禁区文件是否被越界改动：通过 DPAPI 黄金密封原子还原或刷新获批密封
                if actual_route.provider in ("agy", "codex", "orchestra"):
                    can_revert = (
                        not is_confirm_turn
                        and self._confirmed_core_ops == 0
                        and self._core_confirm_epoch == snap_epoch
                    )
                    if is_confirm_turn or can_revert:
                        touched_core = _detect_and_revert_core_changes(
                            core_snap,
                            allow_modify=is_confirm_turn,
                            guard=self._ring0_guard,
                        )
                    else:
                        touched_core = []
                else:
                    touched_core = []

                if touched_core and not is_confirm_turn:
                    if ch.name == "desktop":
                        ch.awaiting_core_confirm = True
                    append_blackbox(
                        f"核心准则修改已拦截 [{ch.name}]",
                        f"- 触发文件: `{', '.join(touched_core)}`\n- 已自动回滚，等待本机桌面明确确认后放行。",
                    )
                    tip = (
                        "如确认需要变更，回复「确认」我再正式落盘。"
                        if ch.name == "desktop"
                        else "远程手机通道禁止改写核心文件，请在电脑端确认操作。"
                    )
                    full_reply = (
                        f"抱歉，Sir，刚才这一步触及核心准则（{', '.join(touched_core)}），我已先行拦截并还原。\n"
                        f"{full_reply}\n{tip}"
                    )
                elif touched_core and is_confirm_turn:
                    ch.awaiting_core_confirm = False
                    append_blackbox("核心准则修改已获二次确认放行", f"- 已放行文件: `{', '.join(touched_core)}`")
                elif ch.name == "desktop" and any(k in full_reply for k in ("二次确认", "确认要改", "确认吗", "确认修改")):
                    ch.awaiting_core_confirm = True
                elif is_confirm_turn:
                    ch.awaiting_core_confirm = False

                # 6. 诚实降级披露：用户显式指定高阶模型但实际落到异构家族兜底时，绝不静默伪装
                disclosure_line = ""
                if explicit_requested_mode and not is_route_matching_mode(actual_route, explicit_requested_mode):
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

                ch.turn_count += 1
                if active_ctl is None:
                    ch.last_route = actual_route
                    if not reuse_previous:
                        ch.last_slot = intent.slot if intent else "fast"
                    ch.recent_dialogue.append((user_utterance, full_reply))
                    del ch.recent_dialogue[:-3]
                ch.last_active = time.monotonic()
                if not game_active:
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
                            user_text=user_utterance or text,
                            assistant_text=full_reply,
                            session_ref=sess_ref,
                        )
                        if actual_route.provider == "agy" and sess_ref:
                            fam = self._route_family(actual_route)
                            prev_sess = ledger.get_session(ch.name, fam)
                            base_tok = (
                                int(prev_sess.get("est_context_tokens") or 0)
                                if prev_sess.get("conversation_id") == sess_ref
                                else 2500
                            )
                            new_est = base_tok + estimate_tokens(user_utterance or text) + estimate_tokens(full_reply)
                            ledger.save_session(
                                ch.name,
                                fam,
                                conversation_id=sess_ref,
                                last_seq_seen=new_seq,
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

                if game_active:
                    state_label = "本机游戏静音"
                elif actual_route.provider == "domestic" and effective_mode != "domestic":
                    state_label = "本机断梯兜底"
                elif ch.sticky_mode:
                    sticky_lbl = get_mode_label(ch.sticky_mode)
                    eff_short_map = {"low": "·低档", "medium": "·中档", "high": "·高档", "xhigh": "·极高档"}
                    tier_suf = (
                        eff_short_map[ch.sticky_effort]
                        if ch.sticky_effort in eff_short_map
                        else ("·高档" if ch.sticky_high_tier else "")
                    )
                    state_label = f"本机·锁{sticky_lbl}{tier_suf}"
                else:
                    state_label = "本机·AUTO"
                provenance_line = format_model_signature(actual_route.model, actual_route.tag)

                logged_reply = (
                    f"{full_reply}\n{disclosure_line}"
                    if disclosure_line
                    else (f"{full_reply}\n{provenance_line}" if ch.name == "mobile" else full_reply)
                )
                cards_str = ", ".join(f for f, _ in vault_cards) if vault_cards else "无"
                src_tag = "iPhone" if ch.name == "mobile" else "HUD"
                append_blackbox(
                    f"{src_tag} [{route_badge}] ({elapsed:.1f}s)",
                    f"- **Channel**: `{ch.name}` | **Route**: `{actual_route.reason}` | 胶囊: `{cards_str}` | Turn: `{ch.turn_count}`\n"
                    f"- **User**: {text}\n- **Full Reply**:\n\n{logged_reply}",
                )
                mode_tag = f"AUTO→{route_badge}" if effective_mode == "auto" else route_badge
                self._emit_status(f"{ch_prefix}在线 · {mode_tag} ({elapsed:.1f}s)", channel=ch.name)
                if disclosure_line:
                    on_done(f"{format_wechat_body(full_reply) if ch.name == 'mobile' else clamp_boss_view(full_reply, 4)}\n{disclosure_line}")
                elif ch.name == "mobile":
                    on_done(f"{format_wechat_body(full_reply)}\n{provenance_line}")
                else:
                    on_done(clamp_boss_view(full_reply, 5))

            except BrainNotReadyError as exc:
                append_blackbox(f"大脑未点火引导 [{ch.name}]", "- core.brain 未点亮：已引导用户前往驾驶舱完成「大脑点火」")
                self._emit_status("待机 · 大脑未点火", channel=ch.name)
                on_done(str(exc) or brain_not_ready_message())
            except Exception as exc:
                err_msg = str(exc)
                append_blackbox(f"执行报错 [{ch.name}]", f"- input: `{text}`\n- error: `{err_msg}`")
                self._emit_status("执行异常", channel=ch.name)
                on_error(clamp_boss_view(err_msg, 5))
            finally:
                ch.busy = False
                self._emit_busy(self._any_busy())

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._loop.is_running():
            async def _close_all() -> None:
                if self._has_session_event is not None:
                    self._has_session_event.set()
                for t in (self._watchdog_task, self._startup_dream_task):
                    if t and not t.done():
                        t.cancel()
                        try:
                            await t
                        except asyncio.CancelledError:
                            pass
                await self._destroy_all("应用退出", sweep_done=False)

            fut = asyncio.run_coroutine_threadsafe(_close_all(), self._loop)
            try:
                fut.result(timeout=4.0)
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
