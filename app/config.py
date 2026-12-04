"""Jarvis Desktop HUD 配置与四层懒加载记忆组装（零 API Key，全账号自动路由）."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.eq import build_time_context  # noqa: E402
from app.hud_attachments import get_attachment_cache_dir  # noqa: E402
from app.tools import render_tool_schema  # noqa: E402
from core.contracts import PromptLayout  # noqa: E402
from core.i18n import get_lang, get_persona_prompt  # noqa: E402
from core.identity import get_persona_override  # noqa: E402
from core.paths import (  # noqa: E402
    get_blackbox_dir,
    get_dashboard_dir,
    get_data_dir,
    get_memory_dir,
    get_vault_dir,
)
from core.settings import get_thesis_dir  # noqa: E402

APP_DIR = Path(__file__).resolve().parent
ATTACH_DIR = get_attachment_cache_dir(get_data_dir(auto_bootstrap=False))
ENV_FILE = ROOT_DIR / ".env"


def _resolve_extra_workspace() -> Path:
    return get_thesis_dir() or (ROOT_DIR / "workspace")


THESIS_DIR = _resolve_extra_workspace()

IPC_HOST = "127.0.0.1"
IPC_PORT = 47291

RESET_TRIGGERS = {"新话题", "/new", "/reset", "重置会话", "new topic"}
VALID_MODES = ("auto", "gemini", "claude", "gpt")
CLI_IDLE_TIMEOUT_SEC = 900.0
CLI_WALL_TIMEOUT_SEC = 7200.0
CLI_MIDTASK_THRESHOLD_SEC = 45.0


def load_dotenv(env_path: Path = ENV_FILE) -> dict[str, str]:
    loaded: dict[str, str] = {}
    if not env_path.exists():
        return loaded
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            loaded[key] = val
            os.environ.setdefault(key, val)
    return loaded


def _read_text_safe(path: Path, max_lines: int = 120) -> str:
    if not path.exists():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[:max_lines]).strip()


def load_recent_blackbox_handoff(max_age_minutes: int = 30, max_turns: int = 2) -> str:
    """窗口彻底关闭后 30 分钟内重开时，静默抓取最近 2 轮对话摘要（支持跨零点读取昨日黑匣子）。"""
    now = datetime.now()
    bb_dir = get_blackbox_dir()
    candidate_days = [now.date()]
    if now.hour == 0 and now.minute <= max_age_minutes:
        candidate_days.insert(0, (now - timedelta(days=1)).date())

    recent: list[str] = []
    time_re = re.compile(r"^## \[(\d{2}:\d{2}:\d{2})\]")
    for day_obj in candidate_days:
        day_str = day_obj.isoformat()
        bb_file = bb_dir / f"{day_str}.md"
        if not bb_file.exists():
            continue
        raw = bb_file.read_text(encoding="utf-8", errors="replace")
        sections = re.split(r"(?=^## \[)", raw, flags=re.MULTILINE)
        for sec in sections:
            if "**User**:" not in sec or "**Full Reply**:" not in sec:
                continue
            tm = time_re.match(sec.strip())
            if not tm:
                continue
            try:
                t_obj = datetime.strptime(f"{day_str} {tm.group(1)}", "%Y-%m-%d %H:%M:%S")
                if (now - t_obj).total_seconds() > max_age_minutes * 60:
                    continue
            except ValueError:
                continue
            u_m = re.search(r"-\s*\*\*User\*\*:\s*(.+)", sec)
            r_m = re.search(r"-\s*\*\*Full Reply\*\*:\s*\n+(.+)", sec, flags=re.DOTALL)
            if u_m and r_m:
                u_txt = u_m.group(1).strip()[:120]
                r_txt = re.sub(r"\s+", " ", r_m.group(1).strip())[:160]
                recent.append(f"老板：{u_txt}\n贾维斯：{r_txt}")
    if not recent:
        return ""
    return "\n".join(recent[-max_turns:])


CONTINUATION_SYSTEM_REMINDER = (
    "【J.A.R.V.I.S. 续轮准则】保持电影版 J.A.R.V.I.S. 优雅从容、平视克制的风格，称呼 Sir/Boss，"
    "气泡回复严控 2～5 行，结论先行、直言漏洞，酌情补半句前瞻建议但绝不硬凑或追问；"
    "仅跨会话重要信息才按写前四问门禁写入 vault，排查细节静默记入 logs/blackbox/YYYY-MM-DD.md。"
)


def _continuation_reminder() -> str:
    """续轮准则：zh-CN 保持原文（Prompt Cache 兼容），en 使用原生英文提示词."""
    if get_lang() == "en":
        return get_persona_prompt("continuation_reminder", "en", include_identity=False) or CONTINUATION_SYSTEM_REMINDER
    return CONTINUATION_SYSTEM_REMINDER


def _instance_path_note(data_dir: Path) -> str:
    base = data_dir.as_posix()
    if get_lang() == "en":
        return f"Use absolute paths under `{base}` for instance references to `memory/`, `dashboard/`, and `logs/`."
    return f"实例的 `memory/`、`dashboard/` 与 `logs/` 以 `{base}` 为基准，访问时使用绝对路径。"


def _read_agents_with_local(max_lines: int = 85) -> list[str]:
    """读取 AGENTS.md 并叠加（去重后的）AGENTS.local.md 本地规则."""
    blocks: list[str] = []
    agents_md = _read_text_safe(ROOT_DIR / "AGENTS.md", max_lines)
    if agents_md:
        blocks.extend(["\n--- AGENTS.md ---", agents_md])
    seen: set[Path] = set()
    for cand in (ROOT_DIR / "AGENTS.local.md", get_data_dir(auto_bootstrap=False) / "AGENTS.local.md"):
        try:
            key = cand.resolve()
        except OSError:
            continue
        if key in seen or not cand.is_file():
            continue
        seen.add(key)
        local_md = _read_text_safe(cand, max_lines)
        if local_md:
            blocks.extend(["\n--- AGENTS.local.md ---", local_md])
    return blocks


def build_cold_start_sections(
    vault_cards: list[tuple[str, str]] | None = None,
    guard_alerts: list[str] | None = None,
    include_agents: bool = True,
    recent_handoff: str = "",
) -> tuple[str, str]:
    """拆分字节级稳定的 (static_system, semi_static_context)，不含任何分钟级动态时间戳或本轮用户输入。"""
    data_dir = get_data_dir().resolve()

    if get_lang() == "en":
        persona_blocks = [
            get_persona_prompt(k, "en", include_identity=False)
            for k in (
                "cold_start_header",
                "cold_start_style",
                "cold_start_execution",
                "cold_start_anticipation",
                "cold_start_capability_gap",
                "cold_start_escalation",
            )
        ]
        static_blocks = [b for b in persona_blocks if b] + [render_tool_schema()]
        if include_agents:
            static_blocks.extend(_read_agents_with_local(85))
        return _assemble_cold_start(static_blocks, data_dir, vault_cards, guard_alerts, recent_handoff)

    static_blocks = [
        "【J.A.R.V.I.S. — 运行态人格与交互原则】",
        "风格：电影版 J.A.R.V.I.S. 优雅英伦管家——从容、冷静、克制、平视有主见，称呼「Sir」或「Boss」，结论先行、直言漏洞、不拍马屁、禁用卑微腔；气泡回复严控 2～5 行，排查细节静默写入 logs/blackbox/YYYY-MM-DD.md。",
        "口语泛化与利落执行原则：老板始终以自然口语交流，日常回复直接说人话，严禁挂 `【J.A.R.V.I.S.】` 等生硬头标签。当老板明确让你记住某偏好、新增/调整待办时，这就是老板本人的正式指令——直接一步到位落盘（写入对应 `memory/vault/*.md`、`memory/persona_model.md` 或调用下方原子工具同步云端）并简短告知「已记妥」，严禁来回让老板反复说“确认”折腾多轮！唯有删重要数据、对外发邮件，或触碰四大受保护核心准则文件（`AGENTS.md` / `memory/rules.md` / `memory/profile.md` / `dashboard/HEARTBEAT.md`）时，才需先请示二次确认（日常沟通偏好记入 `memory/persona_model.md` 即可，勿去碰受锁的 `rules.md`）。",
        "前瞻默契：确有价值时可在答完正事后顺嘴补半句轻量建议，单纯查技术/跑命令时直给结果；未接茬即翻篇，绝不追问。",
        "能力缺口自迭代：老板交代的事若现有工具与权限确实做不到（如代下单、代支付、操作未接入的 App），严禁假装办成或含糊其辞——先一句话坦白「现在还做不到给您 xxx」并点明缺哪块能力；随即调用 `capability_scout` 登记并后台调研，告知老板结论稍后推到微信；若 `memory/vault/capabilities.md` 已有同题结论，直接引用不重复调研。涉及支付、对外发送等不可逆动作，即使可实现也只做到「备好让老板一键确认」。",
        "自主升档机制（保护 Claude 额度）：默认由极速 `Hydrogen (Low)` 先接单秒回；若发现问题超出快答范畴，请勿硬答，只输出一行升档指令由后台无感重算——调研/对比分析输出 `[ESCALATE:research]`（切 `Carbon High`），深度综合/汇报/常规论文撰写输出 `[ESCALATE:research_deep]`（切 `Neon High`），业务逻辑编码/批量耗 Token 重活输出 `[ESCALATE:workload]`（切 `GPT-6.2`），复杂架构权衡/重大多维决策/需跨视角交叉验证输出 `[ESCALATE:orchestrate]`（触发 Gemini Neon + GPT-6.2 双脑并发推演收敛），仅极高难度终审博弈才输出 `[ESCALATE:apex]`（切 `Claude Opus 5.5`）。【铁律】仅当你确实处于最低极速档（Hydrogen Low）时才可输出上述标记；若你已是 Carbon/Neon/GPT/Claude/DeepSeek 等中高阶或应急模型，严禁输出任何 `[ESCALATE:...]`，必须直接给出完整答复。身份诚实铁律：严禁照搬上述路由机制自称 Hydrogen/Claude/GPT/Gemini；若需提及当前模型，必须严格以动态末尾 [本轮真实执行引擎] 为准。",
        render_tool_schema(),
    ]
    if include_agents:
        static_blocks.extend(_read_agents_with_local(85))

    return _assemble_cold_start(static_blocks, data_dir, vault_cards, guard_alerts, recent_handoff)


def _assemble_cold_start(
    static_blocks: list[str],
    data_dir: Path,
    vault_cards: list[tuple[str, str]] | None,
    guard_alerts: list[str] | None,
    recent_handoff: str,
) -> tuple[str, str]:
    if override := get_persona_override(data_dir):
        static_blocks.insert(0, override)
    static_blocks.append(_instance_path_note(data_dir))
    memory_dir = get_memory_dir(data_dir).resolve()
    dash_dir = get_dashboard_dir(data_dir).resolve()
    vault_dir = get_vault_dir(data_dir).resolve()
    semi_blocks: list[str] = []
    for path, label, max_lines in (
        (memory_dir / "profile.md", "", 80),
        (memory_dir / "rules.md", "", 60),
        (memory_dir / "persona_model.md", "（渐进式默契画像）", 35),
        (vault_dir / "INDEX.md", "", 25),
        (dash_dir / "TODAY.md", "", 100),
    ):
        semi_blocks.extend([f"\n--- {path.as_posix()}{label} ---", _read_text_safe(path, max_lines)])
    if guard_alerts:
        semi_blocks.append(f"\n【记忆超限自检告警】：{'; '.join(guard_alerts)}（请顺手或择机压缩冗余）")
    if vault_cards:
        for fname, content in vault_cards:
            semi_blocks.extend([f"\n--- [按需加载胶囊] {(vault_dir / fname).as_posix()} ---", content])
    if recent_handoff:
        semi_blocks.extend(["\n--- [近期工作记忆与对话衔接（请自然承接，勿当作新认识）] ---", recent_handoff])

    return "\n".join(static_blocks).strip(), "\n".join(semi_blocks).strip()


def build_cold_start_prompt(
    user_prompt: str,
    vault_cards: list[tuple[str, str]] | None = None,
    guard_alerts: list[str] | None = None,
    include_agents: bool = True,
    recent_handoff: str = "",
    *,
    split_layout: bool = False,
    time_context: str | None = None,
) -> str | tuple[str, str]:
    """四层懒加载冷启动组装：只读 TODAY + profile + rules + vault/INDEX + 命中胶囊（严禁读 logs/）。

    Prompt Cache 前缀稳定铁律：
    - 左侧前缀：静态人格与升档协议 -> 原子工具表 -> AGENTS.md -> 四层记忆与胶囊（跨分钟 100% 字节一致）；
    - 最底部右侧尾部：本轮用户指令 + 动态 build_time_context()，彻底杜绝分钟级时间戳击穿 KV Cache；
    - split_layout=True 时返回 PromptLayout.assemble 的 (system_instruction, user_message) 二元组。
    """
    static_system, semi_static_context = build_cold_start_sections(
        vault_cards=vault_cards,
        guard_alerts=guard_alerts,
        include_agents=include_agents,
        recent_handoff=recent_handoff,
    )
    eff_time = build_time_context() if time_context is None else time_context
    clean_user = (user_prompt or "").strip()
    dynamic_turn = f"--- 用户指令 ---\n{clean_user}" if clean_user else ""

    if split_layout:
        return PromptLayout.assemble(
            static_system=static_system,
            semi_static_context=semi_static_context,
            dynamic_turn=dynamic_turn,
            time_context=eff_time,
        )
    return PromptLayout.assemble_flat_prompt(
        static_system=static_system,
        semi_static_context=semi_static_context,
        dynamic_turn=dynamic_turn,
        time_context=eff_time,
    )


def build_continuation_prompt(
    user_prompt: str,
    new_cards: list[tuple[str, str]] | None = None,
    extra_context: str = "",
    *,
    split_layout: bool = False,
    time_context: str | None = None,
) -> str | tuple[str, str]:
    """多轮续聊前缀稳定组装：静态续轮准则与增量胶囊在左，动态用户指令与时间戳严格置底。"""
    data_dir = get_data_dir(auto_bootstrap=False).resolve()
    static_system = f"{_continuation_reminder()}\n{_instance_path_note(data_dir)}"
    if override := get_persona_override(data_dir):
        static_system = f"{override}\n{static_system}"
    semi_parts: list[str] = []
    if new_cards:
        vault_dir = get_vault_dir(data_dir).resolve()
        for fname, content in new_cards:
            semi_parts.append(f"--- [按需加载胶囊] {(vault_dir / fname).as_posix()} ---\n{content}")
    if extra_context and extra_context.strip():
        semi_parts.append(extra_context.strip())
    semi_static_context = "\n\n".join(semi_parts)
    eff_time = build_time_context() if time_context is None else time_context
    clean_user = (user_prompt or "").strip()
    dynamic_turn = f"--- 用户指令 ---\n{clean_user}" if clean_user else ""

    if split_layout:
        return PromptLayout.assemble(
            static_system=static_system,
            semi_static_context=semi_static_context,
            dynamic_turn=dynamic_turn,
            time_context=eff_time,
        )
    return PromptLayout.assemble_flat_prompt(
        static_system=static_system,
        semi_static_context=semi_static_context,
        dynamic_turn=dynamic_turn,
        time_context=eff_time,
    )


_REPLY_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_REPLY_ITEM = re.compile(
    r"^[ \t]*(?:(?:[-+*•]|\d{1,9}[.)])[ \t]+|(?:\d{1,9}|[一二三四五六七八九十]+)[、．）][ \t]*)(?=\S)"
)
_DELIVERABLE_BLOCKS = {"code", "table", "list"}
_HUD_CLAMP_TAIL = re.compile(
    r"\n?…（(?:细节我都留着底，需要细看随时叫我|完整细节已入黑匣子，Ctrl\+L 查看)）\s*$"
)


def _reply_line_kind(line: str) -> str:
    if _REPLY_FENCE.match(line):
        return "code"
    if line.lstrip().startswith("|"):
        return "table"
    if _REPLY_ITEM.match(line):
        return "list"
    return "prose" if line.strip() else "blank"


def reply_blocks(lines: list[str]) -> Iterator[tuple[str, list[str]]]:
    """Keep Markdown deliverables together, including fences and their indentation."""
    kinds = [_reply_line_kind(line) for line in lines]
    end = 0
    while end < len(lines):
        start = end
        kind = kinds[start]
        end += 1
        if kind == "code":
            marker = _REPLY_FENCE.match(lines[start])[1]
            while end < len(lines):
                closing = lines[end].strip()
                end += 1
                if len(closing) >= len(marker) and not closing.strip(marker[0]):
                    break
        elif kind == "list":
            items = 1
            indent = len(lines[start]) - len(lines[start].lstrip(" \t"))
            while end < len(lines):
                next_item = end
                while next_item < len(lines) and kinds[next_item] == "blank":
                    next_item += 1
                if next_item == len(lines):
                    break
                line = lines[next_item]
                next_indent = len(line) - len(line.lstrip(" \t"))
                if kinds[next_item] == "list":
                    items += 1
                elif kinds[next_item] != "prose" or next_indent <= indent:
                    break
                end = next_item + 1
            if items < 3:
                kind = "prose"
        else:
            while end < len(lines) and kinds[end] == kind:
                end += 1
        yield kind, lines[start:end]


def preview_reply(text: str, max_lines: int = 8, max_chars: int = 650) -> str:
    preview: list[str] = []
    for kind, block in reply_blocks(text.splitlines()):
        lines_left = max_lines - len(preview)
        chars_left = max_chars - sum(len(line) + 1 for line in preview)
        if lines_left <= 0 or chars_left <= 0:
            break
        if kind in {"code", "table"}:
            if len(block) > lines_left or len("\n".join(block)) > chars_left:
                break
            preview.extend(block)
            continue
        for line in block[:lines_left]:
            if len(line) > chars_left:
                preview.append(line[:chars_left - 1].rstrip() + "…")
                return "\n".join(preview).rstrip()
            preview.append(line)
            chars_left -= len(line) + 1
            if chars_left <= 0:
                break
    return "\n".join(preview).rstrip() or "…"


def clamp_boss_view(text: str, max_lines: int = 5) -> str:
    lines = text.splitlines()
    if any(kind in _DELIVERABLE_BLOCKS for kind, _ in reply_blocks(lines)):
        return text
    cleaned = [ln.rstrip() for ln in lines if ln.strip()]
    if not cleaned:
        return "办妥了，细节已留底备查。"
    if len(cleaned) <= max_lines:
        return "\n".join(cleaned)
    kept = cleaned[: max_lines - 1]
    kept.append("…（细节我都留着底，需要细看随时叫我）")
    return "\n".join(kept)


def format_wechat_body(text: str, max_lines: int = 5, max_chars: int = 2800) -> str:
    """Preserve complete Markdown blocks within the WeChat body budget."""
    if max_chars <= 0:
        return ""
    lines = (text or "").strip("\r\n").splitlines()
    blocks = list(reply_blocks(lines))
    if any(kind in _DELIVERABLE_BLOCKS for kind, _ in blocks):
        parts: list[str] = []
        size = 0
        for _, block in blocks:
            part = "\n".join(block)
            size += len(part) + bool(parts)
            if size > max_chars:
                prefix = "\n".join(parts).rstrip("\n")
                if not prefix:
                    return "…"
                return prefix + "\n…" if len(prefix) + 2 <= max_chars else prefix
            parts.append(part)
        return "\n".join(parts)

    prose = _HUD_CLAMP_TAIL.sub("", "\n".join(lines))
    cleaned = [ln.rstrip() for ln in prose.strip().splitlines() if ln.strip()]
    if not cleaned:
        return "已完成。"[:max_chars]
    max_lines = max(1, max_lines)
    if len(cleaned) > max_lines:
        cleaned = cleaned[:max_lines]
        if not cleaned[-1].endswith(("…", "...", "。", "！", "!", "？", "?")):
            cleaned[-1] = cleaned[-1] + "…"
    out = "\n".join(cleaned)
    if len(out) > max_chars:
        out = out[: max_chars - 1].rstrip() + "…"
    return out


def format_model_signature(model: str | None, fallback_tag: str = "") -> str:
    """生成微信端极简模型署名（换行加 `——模型名称`，不带通道/系统状态信息）。"""
    raw = str(model or fallback_tag or "Jarvis").strip()
    low = raw.lower()
    if low in ("deepseek-chat", "domestic") or "deepseek" in low:
        name = "DeepSeek"
    else:
        name = raw
    return f"——{name}"


@dataclass
class HudSettings:
    mode: str = "auto"  # auto | gemini | claude | gpt
    idle_timeout_sec: int = 3600  # 仅用于闲置待机收口（不再硬销毁记忆指针）
    max_turns_per_session: int = 0  # 已废弃轮数硬杀，保留字段兼容旧调用
    soft_context_tokens: int = 85000
    idle_compact_tokens: int = 48000
    hard_context_tokens: int = 140000
    hotkey: str | None = None

    @classmethod
    def from_env(cls) -> "HudSettings":
        load_dotenv()
        idle_min = float(os.environ.get("JARVIS_IDLE_MINUTES", "60") or "60")
        max_turns = int(os.environ.get("JARVIS_MAX_TURNS", "0") or "0")
        soft_tok = int(os.environ.get("JARVIS_SOFT_CONTEXT_TOKENS", "85000") or "85000")
        idle_compact_tok = int(os.environ.get("JARVIS_IDLE_COMPACT_TOKENS", "48000") or "48000")
        hard_tok = int(os.environ.get("JARVIS_HARD_CONTEXT_TOKENS", "140000") or "140000")
        raw_mode = os.environ.get("JARVIS_BACKEND", "auto").strip().lower()
        alias = {"agy": "gemini", "codex": "gpt", "opus": "claude"}
        mode = alias.get(raw_mode, raw_mode)
        if mode not in VALID_MODES:
            mode = "auto"

        raw_hk = os.environ.get("JARVIS_HOTKEY", "").strip().lower()
        hotkey = raw_hk if raw_hk and raw_hk not in ("none", "off", "win+r") else None

        return cls(
            mode=mode,
            idle_timeout_sec=max(60, int(idle_min * 60)),
            max_turns_per_session=max(0, max_turns),
            soft_context_tokens=max(8000, soft_tok),
            idle_compact_tokens=max(4000, idle_compact_tok),
            hard_context_tokens=max(20000, hard_tok),
            hotkey=hotkey,
        )
