"""Connect local desktop wishes and confirmations to the audited evolution pipeline."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from core import self_evolve
from core.addressing import persona_pattern, strip_address_prefix
from core.isolation_guard import Ring0IntegrityGuard
from core.triage_guard import extract_trusted_header
from core.user_theme import THEME_SPEC_PATTERN, get_data_dir_for_root, theme_color

if TYPE_CHECKING:
    from app.orchestrator_helpers import _ChannelState


_ROLLBACK = (
    r"/evolve\s+rollback|revert last evolution|"
    r"(?:请|帮我)?(?:回退|回滚|撤销)(?:刚才|上一版|上一次)(?:的)?"
    r"(?:(?:对\s*{agent}\s*的)?(?:自迭代|改动|修改))"
)
_CHARTER_LITERALS = frozenset(path.casefold() for path in self_evolve.CRITICAL_CHARTER_PATHS)
_RULE_NAMES = "|".join(re.escape(path) for path in sorted(_CHARTER_LITERALS))
_CHARTER_WISH = re.compile(_RULE_NAMES, re.IGNORECASE)
_EDIT_WISH = (
    r"^(?:请|帮我|请你|能否|能不能|给我)?\s*(?:"
    r"(?:给|为)\s*(?:你自己|自身|{agent})\s*(?:加|新增|增加|做|实现|升级)|"
    r"(?:把|将)\s*(?:{agent}\s*的|你自己(?:的)?|你(?:的)?|自身的)"
    r".{1,55}(?:改|升级|重做|优化|新增|调整|添加)|"
    r"(?:改|修改|升级|优化|重做|扩展|新增|调整|加|更新)"
    r"\s*(?:{agent}\s*的?|你自己的|你自身的|你的|自身的|自迭代)|"
    rf"(?:改|修改|重写|更新|调整|编辑|追加|在|把)\s*[`'\"“‘「『]?(?:{_RULE_NAMES})(?![\w.-])"
    r")|^(?:please\s+)?(?:update|modify|change|edit|upgrade|add\s+.{1,50}\s+to)\s+"
    rf"(?:{{agent}}(?:'s)?(?![a-z0-9_])|your own\b|[`'\"“‘「『]?(?:{_RULE_NAMES}))"
)
_THEME_SURFACE = r"(?:桌面(?:端)?|总览[舱仓]|悬浮窗|驾驶舱|界面|窗口|全局|聊天窗|HUD|Cockpit)"
_THEME_SURFACES = rf"{_THEME_SURFACE}(?:\s*[、,，/+和及与跟]\s*{_THEME_SURFACE})*"
_THEME_NAME = r"(?:主题(?:色|颜色)?|配色|颜色|皮肤|外观|样式)"
_THEME_STRUCTURE = r"(?:布局|字体(?:大小)?|动画|动效|间距|控件)"
_THEME_EDIT = r"(?:改|换|调|设|刷|切换|调整|设置)"
_THEME_DESTINATION = r"\s*(?:成|为|到)\s*"
_THEME_CHANGE = rf"\s*{_THEME_EDIT}{_THEME_DESTINATION}"
_RESTORE_THEME = r"(?:恢复|还原|重置)(?:为|成)?\s*(?:默认(?:的)?(?:主题|配色|颜色)|主题(?:为|到)?默认)"
_THEME_WISH = re.compile(
    r"^(?:请(?:你)?|帮我|给我|能(?:否|不能))?\s*(?:(?:把|将)\s*)?(?:"
    rf"(?:{_THEME_SURFACES}\s*的?\s*)?{_THEME_NAME}{_THEME_CHANGE}\S|"
    rf"{_THEME_EDIT}\s*(?:{_THEME_SURFACES}\s*的?\s*)?{_THEME_NAME}{_THEME_DESTINATION}\S|"
    rf"{_THEME_SURFACES}{_THEME_CHANGE}[^，,。！？!?\n]{{0,24}}(?:色|主题|配色|皮肤)|"
    rf"{_THEME_EDIT}(?:成|为|个)?\s*[^，,。！？!?\n]{{1,16}}(?:色系|配色|主题|皮肤)|"
    rf"{_THEME_SURFACES}\s*的?\s*{_THEME_STRUCTURE}\s*{_THEME_EDIT}\S|"
    rf"{_THEME_EDIT}\s*{_THEME_SURFACES}\s*的?\s*{_THEME_STRUCTURE}"
    r")|^(?:please\s+)?(?:change|set|switch|update)\s+(?:(?:the|your)\s+)?"
    r"(?:(?:desktop|hud|cockpit)(?:\s+and\s+(?:desktop|hud|cockpit))?\s+)?"
    r"(?:theme|colou?r scheme)\s+to\s+\S"
    r"|^(?:please\s+)?(?:change|adjust|update|redesign)\s+(?:the\s+)?"
    r"(?:your|desktop|hud|cockpit)\s+(?:layout|fonts?|animation)\b"
    rf"|^(?:请(?:你)?|帮我|给我)?\s*{_RESTORE_THEME}",
    re.IGNORECASE,
)
_COLOR_WISH = re.compile(
    r"^(?:请(?:你)?|帮我|给我|能(?:否|不能))?\s*(?:(?:把|将)\s*)?(?:"
    rf"(?:{_THEME_SURFACES}\s*的?\s*)?{_THEME_NAME}{_THEME_CHANGE}|"
    rf"{_THEME_EDIT}\s*(?:{_THEME_SURFACES}\s*的?\s*)?{_THEME_NAME}{_THEME_DESTINATION}|"
    rf"{_THEME_SURFACES}{_THEME_CHANGE}|{_THEME_EDIT}(?:成|为|个)?\s*|"
    r"(?:please\s+)?(?:change|set|switch|update)\s+(?:(?:the|your)\s+)?"
    r"(?:(?:desktop|hud|cockpit)(?:\s+and\s+(?:desktop|hud|cockpit))?\s+)?"
    r"(?:theme|colou?r scheme)\s+to\s+)"
    "[\"'“‘「『]?" rf"(?P<spec>{THEME_SPEC_PATTERN})" "[\"'”’」』]?"
    rf"(?:\s*(?:搭配|配|加|和|与|\+|with|and|to)\s*[\"'“‘「『]?(?P<accent>{THEME_SPEC_PATTERN})"
    r"[\"'”’」』]?\s*(?:渐变|点缀|混搭|gradient|accents?)?)?"
    rf"(?:色?系|主题|配色|皮肤)?的?(?:[,，、]\s*(?:{_THEME_SURFACES})(?:等等|等)?)?$",
    re.IGNORECASE,
)
_RESET_WISH = re.compile(rf"^(?:请(?:你)?|帮我|给我)?\s*(?:{_RESTORE_THEME}|(?:please\s+)?reset (?:the )?theme)$",
                         re.IGNORECASE)


def _theme_spec(request: str) -> dict[str, str] | None:
    command = strip_address_prefix(request).rstrip("。！？!? .")
    if _RESET_WISH.fullmatch(command):
        return {"action": "reset"}
    match = _COLOR_WISH.fullmatch(command)
    if not match:
        return None
    primary = theme_color(match["spec"])
    if match["accent"]:
        accent = theme_color(match["accent"])
        return {"color": primary, "accent": accent} if primary and accent else None
    return {"color": primary} if primary else {"action": "reset"}


_PRESENTATION_FILES = {
    "app/cockpit_window.py", "app/jarvis_hud.py", "core/i18n.py", "core/theme.py",
    "dashboard/jarvis_cockpit.html", "scripts/build_cockpit.py",
}
_PRESENTATION_PREFIXES = ("app/hud_", "locales/", "scripts/cockpit_")
_HUD_THEME_SOURCES = {"app/hud_theme.py", "core/theme.py"}

_CONFIRM = {"确认合入", "确认修改", "同意执行", "yes, apply"}
_CANCEL = {"取消", "放弃修改", "算了", "cancel"}
_GATE_DETAILS = {
    "BLOCKED_RING0": "触及受保护路径",
    "BLOCKED_FILE_TYPE": "包含不支持的链接或文件类型",
    "BLOCKED_AST": "Python 静态安全检查未通过",
    "TESTS_FAILED": "隔离回归测试未通过",
    "DIFF_CHANGED_DURING_TESTS": "回归测试期间草稿发生变化",
    "EMPTY_DIFF": "草稿没有文件变更",
}


class EvolutionCodingBackendMissingError(RuntimeError):
    """No local coding backend is available for the evolution worktree."""


def _read_intent(prompt: str) -> tuple[str, str]:
    colors = frozenset(re.findall(rf"(?:{THEME_SPEC_PATTERN})", prompt[:512].casefold()))
    header = extract_trusted_header(prompt, allowed_quoted_literals=_CHARTER_LITERALS | colors)
    header = re.sub(r"^/(?:gpt|codex|agy|gemini|auto|claude|opus|sonnet)\s+", "", header, flags=re.IGNORECASE)
    command = header.rstrip("。！？!? .").casefold()
    if persona_pattern(_ROLLBACK).fullmatch(command):
        return "rollback", ""
    if command in _CONFIRM:
        return "confirm", ""
    if command in _CANCEL:
        return "cancel", ""
    if slash := re.match(r"^/evolve(?:\s+|$)", header, re.IGNORECASE):
        return "wish", header[slash.end():].strip()
    request = strip_address_prefix(header).replace("\\", "/")
    if _theme_spec(request):
        return "wish", header
    if _THEME_WISH.search(request):
        # Let the active model choose the two colors for an open-ended palette request.
        if (re.search(r"渐变|混搭|搭配|双色|混色|点缀|gradient|accents?", request, re.I)
                and not re.search(_THEME_STRUCTURE + r"|layout|fonts?|animation", request, re.I)):
            return "", ""
        return "wish", header
    if persona_pattern(_EDIT_WISH).search(request):
        return "wish", header
    return "", ""


def _refresh_presentation(repo_root: Path | None, changed_files: list[str]) -> None:
    if not any(path in _PRESENTATION_FILES or path.startswith(_PRESENTATION_PREFIXES) for path in changed_files):
        return
    with suppress(Exception):
        from core.updater import _rebuild_cockpit

        _rebuild_cockpit(repo_root or self_evolve.ROOT_DIR)
    with suppress(Exception):
        from scripts.cockpit_identity_api import notify_hud_identity_changed

        notify_hud_identity_changed(action="RELOAD_CONFIG", reload_theme=bool(_HUD_THEME_SOURCES.intersection(changed_files)))


class EvolutionBridge:
    def __init__(
        self,
        edit_worktree: Callable[[str, Path], Awaitable[None]],
        *,
        repo_root: Path | None = None,
        ring0_guard: Ring0IntegrityGuard | None = None,
    ) -> None:
        self.edit_worktree = edit_worktree
        self.repo_root = repo_root
        self.ring0_guard = ring0_guard

    async def discard_pending(self, session: _ChannelState) -> None:
        pending = session.pending_evolution
        if pending is not None:
            await asyncio.to_thread(
                self_evolve.discard_evolution_session, pending["session_id"], repo_root=self.repo_root,
            )
            session.pending_evolution = None

    async def handle(self, session: _ChannelState, prompt: str) -> str | None:
        intent, goal = _read_intent(prompt)
        pending = session.pending_evolution
        if not intent or (intent in {"confirm", "cancel"} and pending is None):
            return None
        if intent == "wish" and (spec := _theme_spec(goal)):
            try:
                from app.tools import execute_structured_tool

                result = await asyncio.to_thread(
                    execute_structured_tool, "theme_customize", spec,
                    data_dir=get_data_dir_for_root(self.repo_root or self_evolve.ROOT_DIR),
                )
                return result["output"] if result["ok"] else result["message"]
            except (OSError, ValueError):
                return "主题配色保存失败。"
        if session.name != "desktop":
            return "请在本机桌面发起和确认自迭代。"
        try:
            if intent == "rollback":
                return await self._rollback()
            if intent == "cancel":
                await self.discard_pending(session)
                return "已放弃本次自迭代草稿，现网未做任何改动。"
            if intent == "confirm":
                return await self._promote(session, pending)
            if pending:
                return "已有自迭代草稿待处理。请先回复「确认合入」或「取消」。"
            if not goal:
                return "请在 /evolve 后写明希望调整的能力或文件。"
            return await self._draft(session, goal)
        except EvolutionCodingBackendMissingError:
            return "请先在「设置 → 账号与 API 渠道」登录 ChatGPT Codex 或 Google Antigravity。登录后，我就能替你调整自己的界面和功能。"
        except (OSError, RuntimeError, ValueError):
            return "自迭代操作遇到本地 Git 或执行错误。"

    async def _draft(self, session: _ChannelState, goal: str) -> str:
        draft = await asyncio.to_thread(self_evolve.create_evolution_session, goal, repo_root=self.repo_root)
        sid = draft.session_id
        worktree = Path(draft.worktree_path)
        keep = False
        try:
            await self.edit_worktree(goal, worktree)
            await asyncio.to_thread(self_evolve.commit_evolution_session, sid, repo_root=self.repo_root)
            audit = await asyncio.to_thread(self_evolve.audit_evolution_diff, worktree)
            if not audit.allowed:
                detail = _GATE_DETAILS.get(audit.verdict, audit.verdict)
                files = "、".join(audit.blocked_files)
                return f"自迭代草稿已丢弃。{detail}{f'（{files}）' if files else '。'}"
            proposal = {
                "session_id": sid, "diff_sha256": audit.diff_sha256, "changed_files": audit.changed_files,
                "critical_files": audit.critical_files, "diff_summary": audit.diff_summary, "summary": goal,
            }
            session.pending_evolution = proposal
            if audit.critical_files or _CHARTER_WISH.search(goal.replace("\\", "/")):
                keep = True
                files = "、".join(audit.changed_files)
                guarded = "、".join(audit.critical_files or audit.changed_files)
                return (
                    f"自迭代草稿已通过隔离测试。拟修改 {files}。\n"
                    f"核心影响涉及 {guarded}。目标为「{goal}」。\n"
                    "请回复「确认合入」或「取消」。"
                )
            reply = await self._promote(session, proposal)
            keep = session.pending_evolution is None
            return reply
        finally:
            if not keep:
                await asyncio.to_thread(self_evolve.discard_evolution_session, sid, repo_root=self.repo_root)
                if session.pending_evolution and session.pending_evolution["session_id"] == sid:
                    session.pending_evolution = None

    async def _promote(self, session: _ChannelState, pending: dict) -> str:
        result = await asyncio.to_thread(
            self_evolve.promote_evolution, pending["session_id"], repo_root=self.repo_root,
            expected_diff_sha256=pending["diff_sha256"], local_owner_confirmed=True,
            ring0_guard=self.ring0_guard, run_tests=False,
        )
        if not result.ok:
            if "diff_sha256" in result.error or result.get("audit"):
                await self.discard_pending(session)
            return result.error
        session.pending_evolution = None
        await asyncio.to_thread(_refresh_presentation, self.repo_root, result.changed_files)
        files = "、".join(result.changed_files)
        lines = [f"已合入自迭代 {result.promoted_commit[:12]}。变更 {files}。"]
        if result.baseline_synced is False:
            lines.append("完整性基准同步待完成。")
        if result.cleanup_pending:
            lines.append("草稿目录清理待完成。")
        lines.append("如需撤销随时说『回退上一版改动』。")
        return "\n".join(lines)

    async def _rollback(self) -> str:
        status = await asyncio.to_thread(self_evolve.evolution_status, repo_root=self.repo_root)
        if not status.can_rollback:
            return "当前没有可直接回滚的自迭代。"
        result = await asyncio.to_thread(
            self_evolve.rollback_last_evolution, repo_root=self.repo_root,
            expected_diff_sha256=status.diff_sha256, expected_head=status.current_head,
            expected_session_id=status.session_id, local_owner_confirmed=True, ring0_guard=self.ring0_guard,
        )
        if not result.ok:
            return result.error
        await asyncio.to_thread(_refresh_presentation, self.repo_root, result.changed_files)
        files = "、".join(result.changed_files)
        tail = "\n完整性基准同步待完成。" if result.baseline_synced is False else ""
        return f"已回滚自迭代。当前提交 {result.rolled_back_to}。\n已恢复 {files}。{tail}"
