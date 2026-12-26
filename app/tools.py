"""Jarvis 原子工具注册表（只暴露少量正交动作，不按场景堆 if-else，由大模型临场组合编排）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.turn_control import ORIGIN
from core import proc as jarvis_proc
from core.cron_plans import MODES as PLAN_MODES, SCHEDULE_PATTERN
from core.schedule.fresh import FEEDS
from core.identity import list_peers
from core.i18n import get_lang, normalize_lang  # noqa: E402
from core.paths import find_python_cli, get_data_dir, require_plain_path  # noqa: E402
from core.persona import PERSONA_CHOICES, customize_persona
from core.peer_settings import get_relay_settings  # noqa: E402
from core.skill_registry import disabled_tool_names as _disabled_tools
from core.skill_registry import BASE_LOCAL_TOOLS, get_exposed_tool_names, is_skill_lit  # noqa: E402
from core.tool_catalog import API_STARTERS, PERIPHERAL_TOOLS, available_tools
from core.tool_tree import prefetch_for_turn  # noqa: E402
from core.special_dates import CALENDARS, COUPLE_MODES, KINDS, RELATIONS, STORE_PATH, manage_special_dates
from core.file_store import sha256_file  # noqa: E402
from core.tool_audit import record_tool_call  # noqa: E402


@dataclass(frozen=True)
class AtomicTool:
    name: str
    purpose: str
    command: str
    tier: str = ""


_PLAN_PURPOSE = "管理长期计划、分阶段任务、进度和顺延。每隔 N 天用 everyNd@HH:MM（双周 every14d@09:00），start_date 为首次执行日期。只需按时提醒时用 timer_remind，不重复设计划。"
_PLAN_PURPOSE += " 需要查新时用 fresh_digest，source 选匹配的公开源，prompt 为本地筛选词（| 表示或，* 表示全部）。set-source 可按用户要求转换旧计划。仅本机上线后查最近24小时的标题与原文链接。agent_prompt 不能联网查新。"
_PLAN_PURPOSE_EN = "Schedule recurring work with progress and deferral. Use everyNd@HH:MM anchored on start_date (first execution), e.g. every14d@09:00. Use timer_remind alone for simple alerts. Use fresh_digest for dated headlines and links on the desktop only, with source and prompt (keywords separated by | or * for all). Use set-source to convert an existing plan on request. agent_prompt has no web access."


_SPECIAL_DATES_PURPOSE = "记录和管理公历或农历生日、纪念日、忌日与节日。确认某个日期后，本次停催，下一年恢复。"
_SPECIAL_DATES_PURPOSE_EN = "Manage solar or Chinese lunar birthdays, anniversaries, memorials and holiday reminders. Acknowledge the upcoming occurrence to stop reminders for that year."


# 正交原子动作集：数量仅随“能力种类”增长，绝不随“遇到的场景”增长
ATOMIC_TOOLS: tuple[AtomicTool, ...] = (
    AtomicTool(
        name="local_workspace",
        purpose="在 Jarvis 工作区或已配置的目录列出、读取、搜索、写入、替换文本，或导出 TXT、Markdown、DOCX、PDF、XLSX。",
        command="py -3 -m app.local_workspace '<JSON 参数，含 action: list|read|grep|write|edit|export_doc>'",
    ),
    AtomicTool(
        name="media_craft",
        purpose="生成 GIF 动图、朗读 WAV 或铃声 WAV，保存在 workspace/media，可把返回路径作为微信附件。",
        command='py -3 scripts/media_craft.py [gif --title "<标题>" | speech --text "<文本>" | tone --pattern chime]',
    ),
    AtomicTool(
        name="theme_customize",
        purpose="设置桌面 HUD 和总览舱当前主题的主色和可选点缀色，default 恢复当前主题的默认配色",
        command='py -3 scripts/theme_ctl.py [--preset pink|light_pink|purple|green|blue|gold|amber|red|default | --color "#RRGGBB"] [--accent "#RRGGBB"]',
    ),
    AtomicTool(
        name="butler_name",
        purpose="查看当前管家名字和同步状态。主人指定名字或委托自己取名时可改名，保留身份与配对。",
        command='app/identity_service.py (host only)',
    ),
    AtomicTool(
        name="persona_customize",
        purpose="查询、调整或恢复对话偏好。空值随模型，没有固定档位。仅设明确变更项。",
        command='py -3 core/persona.py [status | reset | set --preset sharp_peer|executive_brief|deep_partner|classic_butler --proactivity low|balanced|high --directness gentle|candid|blunt --warmth crisp|natural|warm --honorific-freq never|occasional|frequent --custom-notes "<偏好>"]',
    ),
    AtomicTool(
        name="peer_ping",
        purpose="按需检查已配对管家是否在线或完成加密握手",
        command='py -3 app/peer_bridge.py [--peer "<管家名称或短号>"] [--presence-only]',
        tier="L2",
    ),
    AtomicTool(
        name="todo_manage",
        purpose="本机待办与重要邮件跟进。操作需唯一命中，未找到或有歧义时请澄清。",
        command='py -3 scripts/heartbeat.py --local-todos [--list-todos | --add-todo "<内容>" [--due YYYY-MM-DD] [--tier soft|hard] | --ack "<词>" | --mute "<词>" | --snooze "<词>" YYYY-MM-DD | --defer "<词>" YYYY-MM-DD | --ack-mail "<词>"]',
    ),
    AtomicTool(
        name="memory_sync",
        purpose="归档/清空夜间 Dream 待审记忆（inbox.md），或记录本机记忆变更并按授权发送回执",
        command='py -3 scripts/dream_consolidate.py [--approve-inbox | --clear-inbox] 或 py -3 scripts/heartbeat.py --sync-change --action "<变动类型>" --detail "<摘要>"',
    ),
    AtomicTool(
        name="notify_wechat",
        purpose="按要求向已绑定的本人微信投递文字或已有附件。主管中继仅支持文字和图片。以通道回执为准。",
        command='py -3 scripts/notify_wechat.py --single-recipient --title "<标题>" --body "<正文>" [--image "<图片路径>"] [--file "<文件路径>"]',
    ),
    AtomicTool(
        name="feishu_doc",
        purpose="飞书云文档新建（自动赋权并排版 Markdown）、读取全文或追加编辑内容",
        command='py -3 scripts/feishu_hub.py [doc-create --title "<标题>" --content "<Markdown>" --send-link | doc-read --doc "<链接或ID>" | doc-append --doc "<链接或ID>" --content "<Markdown>"]',
    ),
    AtomicTool(
        name="feishu_send_or_drive",
        purpose="按授权向飞书发送文字、图片或受支持的文件，或上传到飞书云盘。上传和发给收件人分别核验。",
        command='py -3 scripts/feishu_hub.py [send-image --path "<图>" --caption "<说明>" | send-file --path "<文件>" --caption "<说明>" | send-text --text "<消息>" | drive-upload --path "<文件>" --send-file]',
    ),
    AtomicTool(
        name="capability_scout",
        purpose="按需查看已有能力记录。仅当用户明确要求新增能力时，登记脱敏摘要，留待审核。",
        command='py -3 scripts/capability_scout.py [--list | --record-only --task "<脱敏的任务摘要>" --gap "<能力缺口>"]',
    ),
    AtomicTool(
        name="worker_ctl",
        purpose="查询分身状态。管理命令仅适用于获授权的 CLI，涉及派工、配额和队列时先核实影响。",
        command='py -3 scripts/worker_ctl.py [status | start | stop | restart | kill | pause | resume | clear-queue | dispatch --kind <your_skill> [--file "<输入文件>" | --url "<链接>"] | set-quota --codex <N> --neon <M> | approve <ID> | reject <ID> --reason "<原因>" | push-ledger | sync-dlp-hashes]',
    ),
    AtomicTool(
        name="cloud_standby_ctl",
        purpose="查询或切换云端关机顶班主模型（默认智谱 GLM 优先、失败自动降级 DeepSeek；仅主节点管家可用）",
        command="py -3 core/cloud_standby_brain.py [status | switch --target glm|glm-5.3|glm-5.3-flash|deepseek]",
        tier="L2",
    ),
    AtomicTool(
        name="special_dates",
        purpose=_SPECIAL_DATES_PURPOSE,
        command='py -3 core/special_dates.py [add --title "<名称>" --month <1-12> --day <1-31> '
                '[--calendar solar|lunar] [--kind birthday|anniversary|memorial|custom] '
                '[--relation self|partner|mother|father|family|friend|work|other] [--year <YYYY>] '
                '[--leap-month] [--lead-days 7,3,0] [--note "<备注>"] | list | upcoming [--days 45] | '
                'ack --target "<名称或ID>" | remove --target "<名称或ID>" | '
                'mute-holiday --holiday "<节日>" [--unmute] | '
                'set-prefs [--couple-holidays auto|on|off] [--builtins on|off]]',
    ),
    AtomicTool(
        name="plan_schedule",
        purpose=_PLAN_PURPOSE,
        command='py -3 scripts/plan_ctl.py [add --title "<标题>" --schedule daily@08:00 --mode <agent_prompt|static_remind|fresh_digest> --prompt "<内容>" [--source ID] [--start-date YYYY-MM-DD] [--progress "<进度>"] | set-source --target ID --source ID --prompt "<筛选词>" | list | defer --target ID [--days 1] | pause/resume/remove --target ID | update-progress --target ID --progress "<进度>"] Sources: ' + ", ".join(FEEDS),
        tier="L1",
    ),
    AtomicTool(
        name="peer_send",
        purpose="查看已配对管家，准备待发消息草稿（stage），或在已有待发草稿且老板表达确认/取消时执行发送（confirm）或撤销（cancel）。将工具输出的标记原样保留在回复末尾交桌面处理。",
        command='py -3 scripts/peer_cli.py [list | stage --target "<管家名称或短号>" --text "<正文>" | confirm | cancel]',
        tier="L2",
    ),
    AtomicTool(
        name="timer_remind",
        purpose="明确要求的定点、倒计时和周期提醒。本机计算，默认沿用成员托管设置，仅本机加 --local-only，单条明确授权才加 --cloud。仅 cloud_held 表示已接管。",
        command='py -3 scripts/remind_ctl.py [--add "<内容>" --at "<+25m|21:30|2026-12-12 14:00|fri@17:30|workday@09:00>" [--cloud|--local-only] | --list | --cancel "<ID或词>" | --local "<ID>"]',
    ),
    AtomicTool(
        name="memory_recall",
        purpose="按需检索历史讨论、月度归档或近 14 天的黑匣子记录。",
        command='py -3 scripts/memory_index.py --recall "<关键词>" [--limit 4]',
    ),
    AtomicTool(
        name="skill_forge",
        purpose="提议已验证、可复用的日常方法。注明适用边界、前提、步骤、核验及失败处理。脱敏，提交后等待用户审核。",
        command='py -3 scripts/skill_forge.py --scope runtime [--propose-method "<slug>" --desc "<适用范围>" --body "<方法>" --reason "<验证依据>" | --record-hit "<slug>"]',
    ),
    AtomicTool(
        name="pc_control",
        purpose="本机白名单电脑操控：常规项直接办（status/本机截屏/本机代理开关/按名称启动和查询已安装的应用/关闭常用软件/音量媒体/锁屏/剪贴板/撤销关机）。仅在用户明确要求并授权时附加微信投递。高危项（shutdown/reboot/sleep/kill-proc）强制先 prepare 生成确认码请老板二次确认，获批后再 confirm 执行",
        command='py -3 scripts/pc_ctl.py [status | screen [--send-wechat] | proxy status|on|off | uu status|on|off | app-open <应用名> | app-status <应用名> | app-close <别名> | media mute|vol-up|vol-down|play-pause | lock | cancel-shutdown | clipboard-get | clipboard-set "<文>" | top-procs | prepare shutdown|reboot|sleep|kill-proc [--delay 60] [--target <进程>] | confirm <确认码>]',
    ),
    AtomicTool(
        name="memory_drawer",
        purpose="记录单笔实际收支、备忘或灵感，按日期和关键词查找，汇总月账或年账。分摊或退款不明确时先核实。",
        command='py -3 -m app.memory_tree [record -d <ledger|notes|ideas|自定义抽屉> "<含日期与金额的自然原话>" [--direction expense|income|note] [--amount <单笔实际金额> --currency CNY|USD|GBP --item <主体原词> --concept <品牌无关的英文品类> --purpose <明确用途> --suggested-category <建议分类> | --category <用户指定分类>] | report <YYYY-MM|YYYY> | query "<如：前天我的账 / 本月开销 / 关键词>" [-d <抽屉>]]',
    ),
    AtomicTool(
        name="session_ctl",
        purpose="先正常回答其余内容。仅应用户明确要求在末尾附一项提议。按速度或深度选档用 [SESSION_CTL:effort=low|用户要求选档的原文片段]（low/medium/high/xhigh），点名用 [SESSION_CTL:pick=型号原文]，或 [SESSION_CTL:auto|sonnet|claude|gpt|gemini|reset_topic]。切换结果由宿主报告。",
        command='py -3 -m app.session_ctl [set-mode <auto|sonnet|claude|gpt|gemini|domestic|orchestra> [--effort low|medium|high|xhigh] | reset-topic]',
    ),
)


# 英文用途说明（zh-CN 使用 AtomicTool.purpose 原文，en 使用本表）
PURPOSE_EN: dict[str, str] = {
    "local_workspace": "List, read, search, write or edit text in Jarvis workspaces. Export TXT, Markdown, DOCX, PDF or XLSX.",
    "media_craft": "Create an animated GIF, spoken WAV, or tone WAV in workspace/media. Use the returned path to attach it.",
    "butler_name": "Read this butler's name and sync status. Rename only on owner request, including delegated choice. Identity and pairings stay unchanged.",
    "persona_customize": "View, update or reset conversation preferences. Empty traits follow the model and have no fixed level. Set only requested traits.",
    "peer_ping": "Check a paired peer’s presence and optionally verify it with an encrypted handshake.",
    "theme_customize": "Set a preset or hex color and optional accent for the active HUD and Cockpit theme. Use default to reset.",
    "todo_manage": "Manage local to-dos and important-mail follow-ups. Clarify missing or ambiguous matches.",
    "memory_sync": "Archive or clear nightly Dream review items (inbox.md), or record a local change and request an authorized notification",
    "notify_wechat": "Send the boss text or existing attachments on the bound WeChat account on request. The primary relay takes only text and images. Check the receipt.",
    "feishu_doc": "Create Feishu cloud docs (auto-share and Markdown formatting), read the full text or append edits",
    "feishu_send_or_drive": "Send authorized text, images or supported files to Feishu, or upload to Drive. Verify upload and delivery separately.",
    "capability_scout": "List existing findings. Record a sanitized local draft only on explicit request for a new capability.",
    "worker_ctl": "Check worker status. Management commands require an authorized CLI. Verify the impact on jobs, quota and queues.",
    "cloud_standby_ctl": "Inspect or switch the cloud offline standby primary model (GLM with automatic DeepSeek failover; available only to the primary host butler).",
    "plan_schedule": _PLAN_PURPOSE_EN,
    "special_dates": _SPECIAL_DATES_PURPOSE_EN,
    "peer_send": "List paired butlers, stage a draft for a recipient, or confirm/cancel the active pending draft when the user approves or aborts in conversation. Keep the emitted marker verbatim on the last line.",
    "timer_remind": "Explicit timers follow member preferences. --local-only keeps one local. --cloud needs consent. Only cloud_held confirms handoff.",
    "memory_recall": "Search past discussions, monthly archives or the last 14 days of blackbox logs on demand.",
    "skill_forge": "Propose a verified, reusable method for review. Include scope, prerequisites, steps, verification and failure handling. Omit private data.",
    "pc_control": "Whitelisted local PC control: only send a screenshot with explicit authorization. Routine actions include status / local screenshot / proxy and remote toggles / open and close apps / volume and media / lock / clipboard / cancel shutdown. Risky ones (shutdown / reboot / sleep / kill-proc) must be prepared first to get a confirmation code, then confirmed by the boss",
    "memory_drawer": "Record a ledger entry, note or idea. Search by date or keyword and summarize monthly or annual spending. Clarify ambiguous splits or refunds.",
    "session_ctl": "Answer the rest normally. Only for explicit changes append one proposal. Speed/depth: [SESSION_CTL:effort=low|quote the request] (low/medium/high/xhigh). Named: [SESSION_CTL:pick=exact user words] or [SESSION_CTL:auto|sonnet|claude|gpt|gemini|reset_topic]. Host reports the result."
}

_HINT_PATTERNS: tuple[tuple[str, re.Pattern[str], tuple[str, ...]], ...] = (
    (
        "wechat",
        re.compile(r"(?:微信|企微|企业微信|推送|通知我|wechat|weixin|wecom|push\s+(?:a\s+)?(?:notification|message))", re.IGNORECASE),
        ("notify.push", "wechat.duplex"),
    ),
    (
        "feishu",
        re.compile(r"(?:飞书|feishu|lark)", re.IGNORECASE),
        ("feishu.hub",),
    ),
    (
        "worker",
        re.compile(r"(?:worker|分身|派发|派单|流水线任务|dispatch)", re.IGNORECASE),
        ("jarvis.worker",),
    ),
)

_HINT_NAMES = {
    "wechat": ("消息推送 / 微信双工", "Push Notifications / WeChat Duplex"),
    "feishu": ("飞书中枢", "Feishu Hub"),
    "worker": ("Worker 分身", "Jarvis Worker"),
}


def _eff_lang(lang: str | None) -> str:
    return normalize_lang(lang) if lang else get_lang()


def build_unlit_skill_hint(prompt: str, lang: str | None = None) -> str:
    """当用户提到微信/飞书/Worker 而对应技能尚未点亮时，提供配置入口；否则返回空串。"""
    text = prompt or ""
    if not text.strip():
        return ""
    en = _eff_lang(lang) == "en"
    for key, pat, skill_ids in _HINT_PATTERNS:
        if not pat.search(text):
            continue
        if any(is_skill_lit(sid) for sid in skill_ids):
            continue
        if key == "wechat":
            from app.wechat_output import CURRENT as wechat_reply
            if wechat_reply.get() or _relay_routes(None, check_owner=True)[1]:
                continue
        name = _HINT_NAMES[key][1 if en else 0]
        if en:
            return f"[Skill not unlocked: {name}] Setup in Cockpit > Skill Matrix > credentials > Probe. Unavailable until enabled."
        return f"【技能未点亮：{name}】配置入口在驾驶舱「能力矩阵」，填写凭据后点击「探测」。点亮前不可执行。"
    return ""


def render_tool_schema(
    lang: str | None = None, *, api_mode: bool = False, mode: str | None = None, user_text: str = "", project_mode: bool = False
) -> str:
    """生成紧凑的原子工具表，供冷启动注入；外设工具仅在对应技能点亮时才出现，基础本地工具恒常在列。"""
    eff = _eff_lang(lang)
    en = eff == "en"
    from app.work_manual import cli_index, host_boundary
    if api_mode or mode == "api":
        lead = (
            "[Only functions attached to this request are available. With none, you can only reply in text. Report pending confirmations with their code.]"
            if en else "【本轮能力以实际附带的函数为准。未附带函数时只能回复文字。操作待确认时请展示确认码。】"
        )
        # The transport prunes schemas per request and may drop all tools on fallback.
        lines = [lead, host_boundary(en)]
        if hint := build_unlit_skill_hint(user_text, eff):
            lines.append(hint)
        return "\n".join(lines)
    return cli_index(eff, project=project_mode)


@dataclass(frozen=True)
class Action:
    """One API operation. The effect selects the generic gate, never bypasses host checks."""
    effect: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    owner: str = ""  # Explicit opt-in for the interactive CLI bridge.

    def __post_init__(self):
        if self.effect not in {"read", "write", "confirm"}:
            raise ValueError("Missing tool action policy")
        if self.owner not in {"read": ("", "query"), "write": ("", "add", "ensure"),
                               "confirm": ("", "add")}[self.effect]:
            raise ValueError("Owner action does not match its effect")
        if "confirmation_code" in self.required or (self.effect == "confirm") != ("confirmation_code" in self.optional):
            raise ValueError("Confirmation policy and arguments disagree")


@dataclass(frozen=True)
class ToolSpec:
    file: str
    label: tuple[str, str]
    description: tuple[str, str]
    actions: dict[str, Action]
    fields: dict[str, dict]
    tier: str = ""


def _text(description: str, *, limit: int = 2000, pattern: str | None = None) -> dict:
    spec = {"type": "string", "description": description, "minLength": 1, "maxLength": limit}
    if pattern:
        spec["pattern"] = pattern
    return spec


def _enum(description: str, *values: str) -> dict:
    return {"type": "string", "description": description, "enum": list(values)}


def _int(description: str, minimum: int, maximum: int) -> dict:
    return {"type": "integer", "description": description, "minimum": minimum, "maximum": maximum}


_DATE = _text("Calendar date YYYY-MM-DD.", pattern=r"^20[0-9]{2}-[0-9]{2}-[0-9]{2}$")
_KEYWORD = _text("Exact item ID or a keyword identifying the item.", limit=200)
_DRAWER = _text("Drawer name, such as ledger, notes or ideas.", limit=40, pattern=r"^[\w][\w -]{0,39}$")
_ATTACHMENT = _text("Path to a regular file under the Jarvis workspace directory.", limit=500)
_CODE = _text("The matching confirmation code from the current user message.", pattern=r"^(?:[0-9A-F]{4}|[0-9A-F]{12})$")
_PC_APPS = ("uu", "gameviewer", "chrome", "edge", "wechat", "feishu", "vscode", "android-studio")
_PC_DIRS = ("explorer", "desktop", "downloads", "thesis", "jarvis")
_PC_HIGH_RISK = frozenset({"shutdown", "reboot", "sleep", "kill-proc"})


def prepares_pc_review(name, action):
    """The first dispatch only stages a request. Never includes confirm or direct operations."""
    return name == "pc_control" and (action == "prepare" or action in _PC_HIGH_RISK)


def requires_approval(name, action, args):
    """Use the same effective policy when admitting and dispatching a request."""
    return TOOL_SPECS[name].actions[action].effect == "confirm" and (
        (name, action) != ("timer_remind", "add") or args.get("cloud") is True
    )


TOOL_SPECS = {
    "local_workspace": ToolSpec(
        "app/local_workspace.py", ("工作区与文档导出", "Workspace and document export"),
        ("在工作区读写文本，或导出文档。导出的路径可作为微信附件。", PURPOSE_EN["local_workspace"]),
        {
            "list": Action("read", optional=("path",)),
            "read": Action("read", ("path",), ("start_line", "max_lines")),
            "grep": Action("read", ("query",), ("path",)),
            "write": Action("write", ("path", "content")),
            "edit": Action("write", ("path", "target", "replacement")),
            "export_doc": Action("write", ("path", "content"), ("title",)),
        },
        {"path": _text("Workspace-relative path or an absolute path in an approved workspace.", limit=500),
         "query": _text("Text to find (case-insensitive).", limit=500),
         "start_line": _int("First line, counting from 1.", 1, 1_000_000),
         "max_lines": _int("Maximum lines to return.", 1, 160),
         "target": _text("Exact text to replace once.", limit=256_000),
         "replacement": {**_text("Replacement text.", limit=256_000), "minLength": 0},
         "content": {**_text("UTF-8 text or document content. Use TSV or CSV for XLSX.", limit=256_000), "minLength": 0},
         "title": _text("Optional document title.", limit=200)},
    ),
    "media_craft": ToolSpec(
        "scripts/media_craft.py", ("动图、朗读与铃声", "GIF, speech and tones"),
        ("生成可作为微信附件的 GIF 动图、朗读或铃声。", PURPOSE_EN["media_craft"]),
        {
            "gif": Action("write", ("title",), ("subtitle", "style", "frames", "filename")),
            "speech": Action("write", ("text",), ("rate", "filename")),
            "tone": Action("write", optional=("pattern", "duration_ms", "filename")),
        },
        {"title": _text("Card title.", limit=240), "subtitle": _text("Card subtitle.", limit=300),
         "style": _enum("Animation style.", "pulse", "wave", "progress", "cards"),
         "frames": _int("Number of frames.", 4, 36),
         "text": _text("Speech text.", limit=1000), "rate": _int("Speech rate.", -5, 5),
         "pattern": _enum("Tone pattern.", "chime", "melody", "alert", "focus"),
         "duration_ms": _int("Tone duration in milliseconds.", 300, 8000),
         "filename": _text("Optional output filename, without directories.", limit=200)},
    ),
    "skill_forge": ToolSpec(
        "scripts/skill_forge.py", ("工作方法提案", "Propose a method"),
        ("仅提议已验证、可复用的工作方法。去除私人内容，须用户审核后生效。", PURPOSE_EN["skill_forge"]),
        {"propose": Action("write", ("slug", "description", "body", "reason"))},
        {"slug": _text("Short lowercase identifier.", limit=40, pattern=r"^[a-z0-9][a-z0-9-]{2,39}$"),
         "description": _text("Applicability and exclusions.", limit=180),
         "body": _text("Prerequisites, steps, verification and failure handling. Optional first line @tools followed by up to three space-separated tool IDs.", limit=4000),
         "reason": _text("What was verified.", limit=300)},
    ),
    "butler_name": ToolSpec(
        "app/identity_service.py", ("管家名字", "Butler name"),
        ("查看本管家名字和同步状态。仅在主人指定新名或委托取名时改名，保留身份与配对。", PURPOSE_EN["butler_name"]),
        {"status": Action("read", owner="query"), "rename": Action("write", ("name",), owner="ensure")},
        {"name": _text("New display name for this butler only.", limit=24)},
    ),
    "persona_customize": ToolSpec(
        "core/persona.py", ("对话性格", "Conversation persona"),
        ("查询、调整或恢复对话偏好。空值随模型，没有固定档位。仅设明确变更项。", PURPOSE_EN["persona_customize"]),
        {
            "status": Action("read"),
            "set": Action("write", optional=(*PERSONA_CHOICES, "custom_notes")),
            "reset": Action("write"),
        },
        {**{key: _enum(f"Persona {key}.", *values) for key, values in PERSONA_CHOICES.items()},
         "custom_notes": {**_text("Optional style preferences, or empty to clear.", limit=600), "minLength": 0}},
    ),
    "peer_ping": ToolSpec(
        "app/peer_bridge.py", ("管家在线状态", "Peer presence"),
        ("检查已配对管家在线状态，默认进行加密握手。", PURPOSE_EN["peer_ping"]),
        {"probe": Action("read", optional=("peer", "handshake"))},
        {"peer": {**_text("Peer name, ID, or alias.", limit=100), "minLength": 0},
         "handshake": {"type": "boolean", "description": "Verify with an encrypted PING/PONG. Defaults to true."}},
        tier="L2",
    ),

    "cloud_standby_ctl": ToolSpec(
        "core/cloud_standby_brain.py", ("云端顶班模型", "Cloud standby model"),
        ("查询或切换云端关机顶班主模型（GLM / DeepSeek），仅主节点管家可用。", PURPOSE_EN["cloud_standby_ctl"]),
        {"status": Action("read"), "switch": Action("write", ("target",))},
        {"target": _enum("Target cloud standby model.", "glm", "glm-5.3", "glm-5.3-flash", "deepseek", "deepseek-flash", "deepseek-chat")},
        tier="L2",
    ),
    "theme_customize": ToolSpec(
        "scripts/theme_ctl.py",
        ("自定义主题", "Customize theme"),
        ("设置桌面 HUD 和总览舱的当前主题。主色用 preset 或 color 二选一，混色时可加 accent。reset 仅恢复当前主题。",
         "Set the active HUD and Cockpit theme. Give a preset or color, optionally with an accent. Reset affects only the active theme."),
        {"set": Action("write", optional=("preset", "color", "accent")), "reset": Action("write")},
        {"preset": _enum("Named theme preset.", "pink", "sakura", "rose", "light_pink", "soft_pink",
                         "purple", "violet", "green", "emerald", "mint", "orange", "amber", "blue", "gold", "red", "crimson", "default"),
         "color": _text("Custom #RRGGBB color.", limit=7, pattern=r"^#[0-9A-Fa-f]{6}$"),
         "accent": _text("Optional #RRGGBB accent.", limit=7, pattern=r"^#[0-9A-Fa-f]{6}$")},
    ),
    "todo_manage": ToolSpec(
        "scripts/heartbeat.py",
        ("本地待办", "Local to-dos"),
        ("新增、查询或调整本地待办及提醒规则，或确认指定邮件的本地跟进。",
         "Manage local to-dos and reminder rules, or acknowledge a specific local mail follow-up."),
        {
            "list": Action("read", owner="query"),
            "add": Action("write", ("content",), ("date", "tier"), owner="add"),
            "ack": Action("write", ("keyword",)),
            "mute": Action("write", ("keyword",)),
            "snooze": Action("write", ("keyword", "date")),
            "defer": Action("write", ("keyword", "date")),
            "ack-mail": Action("write", ("keyword",)),
        },
        {"content": _text("Single-line task description."), "date": _DATE, "keyword": _KEYWORD,
         "tier": _enum("Deadline urgency.", "soft", "hard")},
    ),
    "special_dates": ToolSpec(
        "core/special_dates.py", ("重要日子与节日", "Special dates and holidays"),
        (_SPECIAL_DATES_PURPOSE, _SPECIAL_DATES_PURPOSE_EN),
        {
            "add": Action("write", ("title", "month", "day"),
                          ("calendar", "kind", "relation", "year", "leap_month", "lead_days", "note")),
            "list": Action("read"),
            "upcoming": Action("read", optional=("days",), owner="query"),
            "ack": Action("write", ("target",)),
            "remove": Action("write", ("target",)),
            "mute_holiday": Action("write", ("holiday",), ("muted",)),
            "set_prefs": Action("write", optional=("builtins_enabled", "couple_holidays")),
        },
        {"title": _text("Single-line title.", limit=200), "month": _int("Month.", 1, 12),
         "day": _int("Day of month.", 1, 31), "calendar": _enum("Calendar, defaults to solar.", *CALENDARS),
         "kind": _enum("Type of special date.", *KINDS), "relation": _enum("Relationship.", *RELATIONS),
         "year": _int("Original year, 1900–2100, or 0 if unknown.", 0, 2100),
         "leap_month": {"type": "boolean", "description": "Use the lunar leap month when available."},
         "lead_days": {"description": "Up to five lead stages from 0 to 30. Supply 0 for day-of reminders.",
                       "anyOf": [{"type": "array", "items": _int("Days before the event.", 0, 30)},
                                 {"type": "string", "maxLength": 120}]},
         "note": {**_text("Private note.", limit=2000), "minLength": 0},
         "days": _int("Upcoming date horizon, defaults to 45.", 1, 366), "target": _KEYWORD,
         "holiday": _text("Built-in holiday ID or name.", limit=200),
         "muted": {"type": "boolean", "description": "Mute the holiday (true by default) or unmute it."},
         "builtins_enabled": {"type": "boolean", "description": "Enable built-in holiday reminders."},
         "couple_holidays": _enum("How romantic holidays are activated.", *COUPLE_MODES)},
    ),
    "plan_schedule": ToolSpec(
        "scripts/plan_ctl.py",
        ("长期周期计划", "Recurring plans"),
        (_PLAN_PURPOSE, _PLAN_PURPOSE_EN),
        {
            "add": Action("write", ("title", "schedule", "mode", "prompt"), ("start_date", "progress", "source"), owner="add"),
            "list": Action("read", owner="query"),
            "defer": Action("write", ("target",), ("days",)),
            "pause": Action("write", ("target",)),
            "resume": Action("write", ("target",)),
            "remove": Action("write", ("target",)),
            "update-progress": Action("write", ("target", "progress")),
            "set-source": Action("write", ("target", "source", "prompt")),
        },
        {"title": _text("Plan title.", limit=200), "schedule": _text("Local cadence, such as daily@08:00.", pattern=SCHEDULE_PATTERN),
         "mode": _enum("Scheduled lesson, fixed text, or dated public headlines.", *PLAN_MODES),
         "source": _enum("Public feed required for fresh_digest. " + ", ".join(k+"="+v[0] for k,v in FEEDS.items()), *FEEDS),
         "prompt": _text("Instruction or fixed reminder.", limit=4000), "start_date": _DATE,
         "target": _KEYWORD, "progress": _text("Current stage and context for the next installment.", limit=500),
         "days": _int("Days to defer. Defaults to one.", 1, 3650)},
        tier="L1",
    ),
    "peer_send": ToolSpec(
        "scripts/peer_cli.py",
        ("管家互联", "Paired butlers"),
        ("查询已配对管家、准备待发消息草稿，或在已有待发草稿时按用户对话意图确认发送（confirm）或取消（cancel）。", PURPOSE_EN["peer_send"]),
        {
            "list": Action("read"),
            "stage": Action("write", ("target", "text")),
            "confirm": Action("write"),
            "cancel": Action("write"),
        },
        {"target": _KEYWORD, "text": _text("Message body to preview before sending.", limit=6000)},
        tier="L2",
    ),
    "timer_remind": ToolSpec(
        "scripts/remind_ctl.py",
        ("定时提醒", "Timers"),
        ("明确要求的定时提醒，默认沿用本机托管设置。仅 cloud_held 表示已接管。", "Explicit timers follow local preferences. Only cloud_held confirms handoff."),
        {
            "add": Action("confirm", ("content", "at"), ("cloud", "confirmation_code"), owner="add"),
            "list": Action("read", optional=("all",), owner="query"),
            "cancel": Action("write", ("target",)),
            "local": Action("write", ("target",)),
        },
        {"content": _text("Reminder text."), "at": _text("Time schedule such as +25m, 21:30, 2026-12-12 14:00 or fri@17:30.", limit=64),
         "target": _KEYWORD, "all": {"type": "boolean", "description": "Include completed timers when listing."},
         "cloud": {"type": "boolean", "description": "Omit to follow preferences. False keeps it local. True requests explicit cloud confirmation."},
         "confirmation_code": _CODE},
    ),
    "memory_drawer": ToolSpec(
        "app/memory_tree.py",
        ("记账与备忘", "Ledger and notes"),
        ("记录单笔实际收支、备忘或灵感。分摊或退款不明确时先核实。支持月度、年度汇总及检索。", "Record ledger entries, notes or ideas, or query by date and keyword."),
        {
            "record": Action("write", ("text",), ("drawer", "direction", "date", "amount", "category",
                                                  "currency", "item", "concept", "purpose", "suggested_category")),
            "query": Action("read", ("query",), ("drawer", "start", "end", "limit"), owner="query"),
            "list": Action("read"),
            "report": Action("read", ("period",), ("currency", "breakdown")),
        },
        {"text": _text("One entry. For ledger use the settled personal share. Clarify unresolved splits, transfers and refunds before recording."),
         "amount": _text("Confirmed positive amount for ONE entry as a decimal string.", limit=13,
                         pattern=r"^[0-9]{1,10}(?:[.][0-9]{1,2})?$"),
         "category": _text("Only a category explicitly requested for this purchase. Overrides defaults.", limit=32),
         "suggested_category": _text("Fallback expense category if the user did not specify one.", limit=32),
         "item": _text("Literal merchant or item from the request, also included in text.", limit=32),
         "concept": _text("Reusable product/service type in English snake_case, independent of brand and language.", limit=32),
         "purpose": _text("Distinct stated use in English snake_case, e.g. client_meeting. Omit when unknown.", limit=32),
         "currency": _enum("Currency of this entry.", "CNY", "USD", "GBP"),
         "breakdown": {"type": "boolean", "description": "Report only. Default: numeric totals in major currency units. Set true for category and month detail (read-only for this turn)."},
         "period": _text("Aggregate ledger locally for YYYY or YYYY-MM.", limit=7,
                         pattern=r"^20[0-9]{2}(?:-(?:0[1-9]|1[0-2]))?$"),
         "query": _text("Natural-language lookup, for example this month's expenses."),
         "drawer": _DRAWER, "direction": _enum("Ledger direction.", "expense", "income", "note"),
         "date": _DATE, "start": _DATE, "end": _DATE, "limit": _int("Maximum returned entries.", 1, 50)},
    ),
    "memory_recall": ToolSpec(
        "scripts/memory_index.py",
        ("历史回溯", "Memory recall"),
        ("按用户指定的关键词检索既往记录。", "Find past records using the user's search terms."),
        {"query": Action("read", ("query",), ("limit",), owner="query")},
        {"query": _text("Keywords for a specific past record.", limit=500), "limit": _int("Maximum number of matches.", 1, 12)},
    ),
    "capability_scout": ToolSpec(
        "scripts/capability_scout.py",
        ("能力缺口", "Capability gaps"),
        ("查看能力记录。仅当用户明确要求新增能力时，登记脱敏的本地草稿。", PURPOSE_EN["capability_scout"]),
        {"record": Action("write", ("task", "gap")), "list": Action("read")},
        {"task": _text("Sanitized one-line task summary."), "gap": _text("The concrete missing capability in one line.", limit=500)},
    ),
    "pc_control": ToolSpec(
        "scripts/pc_ctl.py",
        ("电脑操控", "PC control"),
        ("按名称打开已安装的应用用 app_open(alias=应用名)，自动核对运行状态。仅查询用 app_status。关机、重启、睡眠和强杀先生成确认码，然后按用户本轮亲自提供的确认码执行。",
         "Use app_open(alias=display name) to launch an installed app, app_status to inspect only. Power and force-stop actions prepare a code and require it in the current user message."),
        {
            "status": Action("read"),
            "top-procs": Action("read", optional=("limit",)),
            "clipboard-get": Action("read"),
            "clipboard-set": Action("write", ("value",)),
            "screen": Action("write"),
            "proxy": Action("write", ("value",)),
            "uu": Action("write", ("value",)),
            "app-open": Action("write", ("alias",), owner="ensure"),
            "app-status": Action("read", ("alias",), owner="query"),
            "app-close": Action("write", ("alias",)),
            "media": Action("write", ("value",)),
            "lock": Action("write"),
            "cancel-shutdown": Action("write"),
            "cancel-pending": Action("write"),
            "prepare": Action("write", ("operation",), ("delay", "target")),
            "shutdown": Action("write", optional=("delay",)),
            "reboot": Action("write", optional=("delay",)),
            "sleep": Action("write"),
            "kill-proc": Action("write", ("target",)),
            "confirm": Action("write", ("code",)),
        },
        {
            "value": _text("Text for clipboard_set, status/on/off for the two switches, or a media key such as mute, vol-down or play-pause."),
            "limit": _int("Maximum process rows.", 1, 20),
            "alias": _text("Installed app name. No paths, switches or executable filenames. Closing requires a configured alias.", limit=96),
            "operation": _enum("Operation to prepare.", *sorted(_PC_HIGH_RISK)),
            "delay": _int("Shutdown or restart delay in seconds.", 10, 3600),
            "target": _text("Executable basename for kill-proc.", limit=64, pattern=r"^[A-Za-z0-9_][A-Za-z0-9._-]{1,63}$"),
            "code": _CODE,
        },
    ),
    "session_ctl": ToolSpec(
        "app/session_ctl.py",
        ("会话控制", "Session controls"),
        ("仅应用户要求提议切换。速度或深度用 auto 和 effort，指定型号用 pick。其余内容照常回答，切换结果由宿主报告。",
         "Only for requested changes. For speed/depth use auto with effort. Quote named models in pick. Answer the rest normally, host reports the result."),
        {"set-mode": Action("write", ("mode",), ("effort", "pick", "request")), "reset-topic": Action("write")},
        {"mode": _enum("Target model family or automatic routing.", "auto", "sonnet", "claude", "gpt", "gemini", "domestic", "orchestra"),
         "effort": _enum("Reasoning effort.", "low", "medium", "high", "xhigh"),
         "request": _text("Quote the user's request for speed/depth when using auto with effort.", limit=96),
         "pick": _text("Exact model words from this user message.", limit=64)},
    ),
    "notify_wechat": ToolSpec(
        "scripts/notify_wechat.py",
        ("微信通知", "WeChat notification"),
        ("按用户要求向其个人微信发送文本、图片或附件。", "Send text, an image or a file to the owner’s WeChat at their request."),
        {"send": Action("write", ("title", "body"), ("image", "file"))},
        {"title": {**_text("Message title. Empty for verbatim text.", limit=200), "minLength": 0},
         "body": {**_text("Message body, which may be empty for attachments.", limit=4000), "minLength": 0},
         "image": _ATTACHMENT, "file": _ATTACHMENT},
    ),
    "feishu_doc": ToolSpec(
        "scripts/feishu_hub.py",
        ("飞书文档", "Feishu documents"),
        ("读取飞书文档。创建或追加内容需要用户确认。", "Read a Feishu document. Creating or appending content requires user confirmation."),
        {
            "doc-read": Action("read", ("doc",)),
            "doc-create": Action("confirm", ("title",), ("content", "confirmation_code")),
            "doc-append": Action("confirm", ("doc", "content"), ("confirmation_code",)),
        },
        {"doc": _text("Feishu document ID or HTTPS document link.", limit=500), "title": _text("Document title.", limit=200),
         "content": _text("Markdown document content.", limit=6000), "confirmation_code": _CODE},
    ),
    "feishu_send_or_drive": ToolSpec(
        "scripts/feishu_hub.py",
        ("飞书消息与云盘", "Feishu messages and Drive"),
        ("向已配置的飞书发送消息或上传文件，须先取得用户确认。", "Send to configured Feishu or upload a file after user confirmation."),
        {
            "send-text": Action("confirm", ("text",), ("confirmation_code",)),
            "send-image": Action("confirm", ("path",), ("caption", "confirmation_code")),
            "send-file": Action("confirm", ("path",), ("caption", "confirmation_code")),
            "drive-upload": Action("confirm", ("path",), ("confirmation_code",)),
        },
        {"text": _text("Message text.", limit=4000), "path": _ATTACHMENT, "caption": _text("Caption.", limit=500),
         "confirmation_code": _CODE},
    ),
    "memory_sync": ToolSpec(
        "scripts/dream_consolidate.py",
        ("待审记忆", "Pending memories"),
        ("采纳或经确认清空本地待审记忆。", "Approve pending local memories or clear them after confirmation."),
        {
            "approve-inbox": Action("write"),
            "clear-inbox": Action("confirm", optional=("confirmation_code",)),
        },
        {"confirmation_code": _CODE},
    ),
    "worker_ctl": ToolSpec(
        "scripts/worker_ctl.py",
        ("工作分身", "Worker"),
        ("查询分身的状态和计数。", "Read isolated Worker status and counters."),
        {"status": Action("read")},
        {},
    ),
}

_TRUSTED_READ_ACTIONS = {("worker_ctl", "status"), ("local_workspace", "list"),
                         ("special_dates", "list"), ("special_dates", "upcoming")}
_DEFAULT_ACTIONS = {"peer_ping": "probe", "memory_recall": "query", "notify_wechat": "send",
                    "theme_customize": "set", "cloud_standby_ctl": "status"}
_ACTION_ALIASES = {"drawers": "list", "recall": "query"}
_FIELD_ALIASES = {
    ("cloud_standby_ctl", "switch"): {"model": "target", "provider": "target"},
    ("todo_manage", "add"): {"text": "content", "due": "date"},
    ("timer_remind", "add"): {"text": "content"},
    ("timer_remind", "cancel"): {"keyword": "target"},
    ("memory_drawer", "record"): {"content": "text"},
    ("memory_drawer", "query"): {"text": "query"},
    ("pc_control", "clipboard-set"): {"text": "value"},
    ("pc_control", "proxy"): {"setting": "value"},
    ("pc_control", "uu"): {"setting": "value"},
    ("pc_control", "media"): {"setting": "value"},
    ("pc_control", "app-open"): {"value": "alias"},
    ("pc_control", "app-status"): {"value": "alias"},
    ("pc_control", "app-close"): {"value": "alias"},
}
_OUTBOUND_TIMEOUT_SECONDS = 300
_ATTACHMENT_MAX_BYTES = 30_000_000
_OUTPUT_MAX_CHARS = 256_000
_DISPATCH_LOCK = threading.RLock()

@dataclass(frozen=True)
class _Pending:
    expires: float
    digest: bytes
    origin: str
    base: Path
    name: str
    args: dict


_PENDING_APPROVALS: dict[str, _Pending] = {}


def pending_approval_count(base: Path, origin: str) -> int:
    """An observation only. Never wait on tool execution or consume an approval."""
    snapshot = _PENDING_APPROVALS.copy()
    now = time.monotonic()
    return sum(item.expires > now and item.origin == origin and item.base == base
               for item in snapshot.values())


def _prune(now):
    for code, pending in tuple(_PENDING_APPROVALS.items()):
        if pending.expires <= now:
            del _PENDING_APPROVALS[code]


def _remember(code, base, name, args, digest):
    _prune(time.monotonic())
    if len(_PENDING_APPROVALS) >= 64:
        del _PENDING_APPROVALS[next(iter(_PENDING_APPROVALS))]
    origin = ORIGIN.get()
    _PENDING_APPROVALS[code] = _Pending(
        time.monotonic() + _OUTBOUND_TIMEOUT_SECONDS, digest, origin.key if origin else "",
        base, name, deepcopy(args),
    )


def _pending(code, base):
    _prune(time.monotonic())
    pending = _PENDING_APPROVALS.get(code)
    origin = ORIGIN.get()
    if pending and pending.base == base and pending.origin == (origin.key if origin else ""):
        return pending
    return None


_SYSTEM_ENV = frozenset({
    "PATH", "PATHEXT", "OS", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "NUMBER_OF_PROCESSORS", "LANG", "LC_ALL", "TZ", "DISPLAY", "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "JARVIS_LANG", "JARVIS_TEST_MODE",
})
_SETTINGS_ENV = {"JARVIS_ENV_FILE", "JARVIS_CONFIG_TOML"}
_NETWORK_ENV = {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"}
_TOOL_ENV = {
    "pc_control": _SETTINGS_ENV | {"JARVIS_UU_EXE", "JARVIS_THESIS_DIR"},
    "notify_wechat": _SETTINGS_ENV | _NETWORK_ENV | {
        "WECOM_CORP_ID", "WECOM_AGENT_ID", "WECOM_SECRET", "WECOM_TO_USER", "WECOM_PROXY_URL", "PUSHPLUS_TOKEN",
        "JARVIS_MOBILE_TOKEN", "JARVIS_CLOUD_HOST", "JARVIS_CLOUD_PORT", "JARVIS_CLOUD_BASE_URL", "JARVIS_CLOUD_SCHEME",
        "JARVIS_PEER_RELAY_URL", "JARVIS_TENANT_BRIDGE",
    },
    "feishu_doc": _SETTINGS_ENV | _NETWORK_ENV | {
        "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_RECEIVE_ID", "FEISHU_RECEIVE_ID_TYPE", "FEISHU_USER_OPEN_ID",
        "FEISHU_FOLDER_TOKEN", "MAIL_USER",
    },
    "worker_ctl": {"WORKER_CONTROL_TOKEN", "WORKER_CTL_PORT"},
}
_TOOL_ENV["feishu_send_or_drive"] = _TOOL_ENV["feishu_doc"]


def get_tool_display_name(name: str, lang: str | None = None) -> str:
    """Return a localized, human-readable name for runtime progress."""
    en = _eff_lang(lang) == "en"
    tool = TOOL_SPECS.get(name)
    return tool.label[int(en)] if tool else ("Tool" if en else "工具")


def _relay_routes(data_dir: Path | str | None, *, check_owner: bool) -> tuple[bool, bool]:
    """Local route facts shared by discovery and setup hints. Never send a probe."""
    primary = owner_route = False
    try:
        active = get_data_dir(auto_bootstrap=False).resolve()
        isolated_env = (Path(data_dir).resolve() / ".env") if data_dir is not None and Path(data_dir).resolve() != active else None
        relay_url, tenant_bridge = get_relay_settings(data_dir, env_path=isolated_env)
        primary = bool(relay_url and not tenant_bridge)
        owner_route = bool(relay_url and tenant_bridge)
        if primary and isolated_env is None and check_owner:
            from app.desktop_actions import CURRENT
            turn = CURRENT.get()
            if turn and turn.supervised and turn.approve is not None:
                from app.owner_wechat import primary_route_available
                owner_route = primary_route_available(relay_url)
    except (AttributeError, OSError, ValueError):
        pass
    return primary, owner_route


def _available_tools(data_dir: Path | str | None = None) -> set[str]:
    exposed = set(get_exposed_tool_names())
    primary, owner_route = _relay_routes(data_dir, check_owner="notify_wechat" not in exposed)
    try:
        paired = bool(list_peers(data_dir))
    except (AttributeError, OSError, ValueError):
        paired = False
    return available_tools(exposed, brain=is_skill_lit("core.brain"), paired=paired,
                           primary=primary, owner_route=owner_route)


def _api_tool_names(data_dir: Path | str | None = None, *, base_only: bool = False) -> set[str]:
    # Local shortcuts need the same disable list, without probing optional integrations.
    exposed = BASE_LOCAL_TOOLS if base_only else BASE_LOCAL_TOOLS | _available_tools(data_dir)
    from app.wechat_output import CURRENT as wechat_reply
    names = (TOOL_SPECS.keys() & exposed) - _disabled_tools(data_dir)
    if wechat_reply.get():
        names.discard("notify_wechat")
    return names


def _paired_peer_aliases(data_dir: Path | str | None = None) -> tuple[str, ...]:
    try:
        from core.identity import list_peer_target_aliases
        return list_peer_target_aliases(data_dir)
    except (AttributeError, OSError, ValueError):
        return ()


def _api_schema(definition: dict, format: str) -> dict:
    if format != "gemini":
        definition["parameters"]["additionalProperties"] = False
    if format == "openai":
        return {"type": "function", "function": definition}
    if format in {"responses", "openai_responses"}:
        return {"type": "function", "strict": False, **definition}
    if format == "anthropic":
        return {"name": definition["name"], "description": definition["description"],
                "input_schema": definition["parameters"]}
    return definition


def get_api_tool_schemas(
    lang: str | None = None, *, format: str = "openai", data_dir: Path | str | None = None,
    user_text: str = "", retry_round: int = 0,
    opened: set[str] | None = None, allow_guides: bool = True, listed=(),
) -> list[dict]:
    """Render deterministic function tool definitions for the selected API."""
    if format not in {"openai", "anthropic", "gemini", "responses", "openai_responses"}:
        raise ValueError("Unsupported tool schema format")
    en = _eff_lang(lang) == "en"
    schemas = []
    available = _api_tool_names(data_dir)
    # No turn = registry inspection. A live turn never expands to the whole
    # registry on an ambiguous request, a retry, or the second tool call.
    inspect_all = opened is None and not user_text
    hints = prefetch_for_turn(user_text, peer_names=_paired_peer_aliases(data_dir))
    if inspect_all:
        exposed = set(available)
    elif hints is None:
        exposed = set(available) if len(available) <= 4 else available & API_STARTERS
    else:
        exposed = available & hints
    if not inspect_all:
        from app.manual_index import PREFETCH_LIMIT
        if len(exposed) > PREFETCH_LIMIT:
            # Keep common definitions. Discover the rest by branch, not arbitrary ID order.
            exposed.intersection_update(API_STARTERS)
    from app.desktop_actions import CURRENT
    turn = CURRENT.get()
    text_only = hints is not None and not hints
    if turn and turn.supervised and not text_only:
        exposed.update(available & {"notify_wechat"})
    exposed.update(available.intersection(opened or ()))
    # Hints optimize which full schemas are sent, never whether the model may
    # discover other enabled capabilities. Explanations can include actions.
    if not inspect_all:
        from app.work_manual import lookup_schema
        from core.work_methods import shared_methods
        methods = shared_methods(data_dir) if allow_guides and "skill_forge" in available else {}
        if available - exposed or methods:
            schemas.append(_api_schema(lookup_schema(available - exposed, _eff_lang(lang),
                                                     methods=methods, listed=listed), format))
    for name in sorted(exposed):
        tool = TOOL_SPECS[name]
        actions = {action.replace("-", "_") if name == "pc_control" else action: op
                   for action, op in tool.actions.items()}
        action_desc = "Tool operation." if en else "工具动作。"
        if len(actions) > 1 and tool.fields:
            # Describe the actual accepted shapes once. Avoid suggesting every
            # field in the shared schema is valid for every operation.
            signatures = []
            for action, op in actions.items():
                fields = [*op.required, *(key + "?" for key in op.optional)]
                if fields:
                    signatures.append(f"{action}({','.join(fields)})")
            action_desc = ("Fields (? optional) " if en else "参数（? 可选）") + " ".join(signatures)
        params = {
            "type": "object",
            "properties": {"action": _enum(action_desc, *actions), **deepcopy(tool.fields)},
            "required": [] if name in _DEFAULT_ACTIONS else ["action"],
        }
        if len(actions) == 1:
            params["required"].extend(next(iter(actions.values())).required)
        definition = {"name": name, "description": tool.description[int(en)], "parameters": params}
        schemas.append(_api_schema(definition, format))
    return schemas


def _tool_result(status: str, message: str, *, output: str = "", **extra) -> dict:
    return {"ok": status == "success", "status": status, "message": message, "output": output, **extra}


def _call_arguments(name: str, arguments: dict | str) -> tuple[str, dict]:
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        raise ValueError("工具参数须为 JSON 对象。")
    args = dict(arguments)
    action = args.pop("action", _DEFAULT_ACTIONS.get(name))
    if not isinstance(action, str):
        raise ValueError("缺少有效的工具动作。")
    action = action.replace("-", "_") if name in {"local_workspace", "special_dates"} else action.replace("_", "-")
    action = _ACTION_ALIASES.get(action, action)
    tool = TOOL_SPECS[name]
    if action not in tool.actions:
        raise ValueError("工具动作不在允许列表内。")
    for alias, field in _FIELD_ALIASES.get((name, action), {}).items():
        if alias in args and field not in args:
            args[field] = args.pop(alias)

    op = tool.actions[action]
    required = set(op.required)
    if required - args.keys() or args.keys() - (required | set(op.optional)):
        raise ValueError("参数与所选动作不匹配。")
    for key, value in args.items():
        schema = tool.fields[key]
        if name == "special_dates" and key == "lead_days":
            if not isinstance(value, list) and not (isinstance(value, str) and len(value) <= 120):
                raise ValueError("lead_days 须为整数列表或逗号分隔的字符串。")
        elif schema["type"] == "integer":
            if type(value) is not int or not schema["minimum"] <= value <= schema["maximum"]:
                raise ValueError(f"{key} 超出允许的整数范围。")
        elif schema["type"] == "boolean":
            if type(value) is not bool:
                raise ValueError(f"{key} 须为布尔值。")
        elif (
            not isinstance(value, str) or (not value.strip() and schema.get("minLength", 1)) or any(ord(ch) < 32 and ch not in "\n\t\r" for ch in value)
            or not schema.get("minLength", 1) <= len(value) <= schema.get("maxLength", 6000)
            or ("enum" in schema and value not in schema["enum"])
            or ("pattern" in schema and re.fullmatch(schema["pattern"], value) is None)
        ):
            raise ValueError(f"{key} 的值无效。")
        elif key in {"date", "due", "start", "end", "start_date"}:
            date.fromisoformat(value)
    if name == "pc_control":
        # Legacy clients may still submit the previous switch format.
        if action == "uu" and args["value"] in {"on", "status"}:
            return ("app-open" if args["value"] == "on" else "app-status"), {"alias": "uu"}
        if action in {"app-open", "app-status", "app-close"}:
            from core.installed_apps import app_key
            app_key(args["alias"])
    return action, args


def _data_path(base: Path, relative: str, *, check_children: bool = False) -> Path:
    target = require_plain_path(base / relative)
    if not target.is_relative_to(base):
        raise ValueError("数据路径超出允许范围。")
    paths = [target]
    for item in paths:
        plain = require_plain_path(item)
        if plain.is_file() and plain.stat().st_nlink > 1:
            raise ValueError("数据文件包含硬链接。")
        if check_children and plain.is_dir():
            paths.extend(plain.iterdir())
    return target


def _attachment_path(value: str, base: Path) -> Path:
    raw = Path(value)
    if raw.as_posix().startswith("//") or (raw.drive and not raw.is_absolute()) or ".." in raw.parts:
        raise ValueError("附件须位于 Jarvis 工作目录。")
    workspaces = tuple(dict.fromkeys((base / "workspace", _ROOT / "workspace")))
    if raw.is_absolute():
        candidates = (raw,)
    else:
        candidates = tuple(root / raw for root in workspaces)
        if raw.parts and raw.parts[0] == "workspace":
            candidates = (base / raw, _ROOT / raw, *candidates)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        resolved = require_plain_path(candidate)
        for root in workspaces:
            if not resolved.is_relative_to(root):
                continue
            rel = resolved.relative_to(root)
            if any(part.startswith(".") or ":" in part for part in rel.parts) or resolved.suffix.lower() in {
                ".key", ".pem", ".pfx", ".p12", ".kdbx", ".env", ".db", ".sqlite", ".sqlite3",
            }:
                raise ValueError("附件路径包含受保护的文件。")
            info = resolved.stat()
            if info.st_nlink != 1 or info.st_size > _ATTACHMENT_MAX_BYTES:
                raise ValueError("附件超出允许范围。")
            return resolved
    raise ValueError("附件须为 Jarvis 工作目录中的现有文件。")


def _doc_id(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]{8,128}", value):
        return value
    ref = urlsplit(value)
    if ref.scheme != "https" or not ref.hostname or ref.username or ref.password or ref.port not in (None, 443):
        raise ValueError("请输入有效的飞书文档链接或 ID。")
    host = ref.hostname.lower()
    if not any(host == domain or host.endswith("." + domain) for domain in ("feishu.cn", "larksuite.com")):
        raise ValueError("请输入有效的飞书文档链接或 ID。")
    match = re.fullmatch(r"/docx/([A-Za-z0-9_-]{8,128})/?", ref.path)
    if not match:
        raise ValueError("请输入有效的飞书文档链接或 ID。")
    return match[1]


def _options(args: dict, fields: tuple[str, ...]) -> list[str]:
    return [f"--{key.replace('_', '-')}={args[key]}" for key in fields if key in args]


def _single_line(*values: str) -> None:
    if any(len(value.splitlines()) != 1 for value in values):
        raise ValueError("该字段须为单行文本。")


def _tool_argv(name: str, action: str, args: dict, base: Path, env: dict) -> tuple[list[str], tuple[Path, ...]]:
    if name == "todo_manage":
        if action == "ack-mail":
            if args["keyword"].strip().casefold() in {"all", "*", "全部", "邮件"}:
                raise ValueError("请填写具体邮件关键词。")
            _data_path(base, "scripts/.mail_state.json")
            _data_path(base, "dashboard/TODAY.md")
            _data_path(base, "memory/vault", check_children=True)
            return ["--local-todos", f"--ack-mail={args['keyword']}"], ()
        _data_path(base, "dashboard/todos.md")
        if action != "add":
            _data_path(base, "dashboard/TODAY.md")
        if action == "list":
            return ["--local-todos", "--list-todos"], ()
        if action == "add":
            _single_line(args["content"])
            fields = {**args, **({"due": args["date"]} if "date" in args else {})}
            return ["--local-todos", f"--add-todo={args['content']}", *_options(fields, ("due", "tier"))], ()
        if action in {"snooze", "defer"}:
            if args["keyword"].startswith("-"):
                raise ValueError("待办关键词不能以连字符开头。")
            return ["--local-todos", f"--{action}", args["keyword"], args["date"]], ()
        return ["--local-todos", f"--{action}={args['keyword']}"], ()
    if name == "plan_schedule":
        for path in ("memory/cron_plans.json", "memory/cron_plans.lock"):
            _data_path(base, path)
        fields = ("title", "schedule", "mode", "prompt", "start_date", "progress", "target", "days", "source")
        return [action, *_options(args, fields)], ()
    if name == "peer_send":
        return [action, *_options(args, ("target", "text"))], ()
    if name == "timer_remind":
        _data_path(base, "memory/reminders.json")
        if action == "add":
            flags = ["--cloud"] if args.get("cloud") is True else ["--local-only"] if args.get("cloud") is False else []
            return _options(args, ("at",)) + flags + [f"--add={args['content']}"], ()
        if action == "list":
            return (["--list", "--all"] if args.get("all") else ["--list"]), ()
        if action == "local":
            return [f"--local={args['target']}"], ()
        if action == "cancel":
            return [f"--cancel={args['target']}"], ()
        raise ValueError("未注册的提醒操作。")
    if name == "memory_drawer":
        _data_path(base, "memory/drawers", check_children=action == "record")
        for leaf in ("memory_tree.db", "memory_tree.db-wal", "memory_tree.db-shm"):
            _data_path(base, "memory/" + leaf)
        if action == "list":
            return ["drawers", "--json"], ()
        if action == "record":
            if "amount" in args or "currency" in args:
                from app.memory_tree import normalize_drawer_name
                if normalize_drawer_name(args.get("drawer", "")) != "ledger":
                    raise ValueError("金额只用于收支账本。")
            fields = ("drawer", "direction", "date", "amount", "category", "currency",
                      "item", "concept", "purpose", "suggested_category")
            return [action, "--json", *_options(args, fields), "--", args["text"]], ()
        return [action, "--json", *_options(args, ("drawer", "start", "end", "limit")), "--", args["query"]], ()
    if name == "memory_recall":
        for folder in ("memory/vault", "memory/drawers", "logs/blackbox"):
            _data_path(base, folder, check_children=True)
        for leaf in ("memory/.memory_fts.db", "memory/.memory_fts.db-wal", "memory/.memory_fts.db-shm", "memory/memory_tree.db",
                     "memory/memory_tree.db-wal", "memory/memory_tree.db-shm", "dashboard/TODAY.md", "logs"):
            _data_path(base, leaf)
        for archive in (base / "logs").glob("20*.md"):
            _data_path(base, archive.relative_to(base).as_posix())
        return [f"--recall={args['query']}", *_options(args, ("limit",))], ()
    if name == "capability_scout":
        for leaf in ("memory/vault/capabilities.md", "memory/vault/INDEX.md"):
            _data_path(base, leaf)
        if action == "list":
            return ["--list"], ()
        _single_line(args["task"], args["gap"])
        return ["--record-only", *_options(args, ("task", "gap"))], ()
    if name == "pc_control":
        return _pc_argv(action, args, base), ()
    if name == "memory_sync":
        _data_path(base, "memory/inbox.md")
        if action == "approve-inbox":
            for leaf in ("thesis", "work", "finance", "people", "life"):
                _data_path(base, f"memory/vault/{leaf}.md")
        return ["--inbox-only", f"--{action}"], ()
    if name == "worker_ctl":
        return [action], ()
    if name == "notify_wechat":
        files = {key: _attachment_path(args[key], base) for key in ("image", "file") if key in args}
        return ["--single-recipient", *_options({**args, **files}, ("title", "body", "image", "file"))], tuple(files.values())
    if name == "feishu_doc":
        fields = {**args, **({"doc": _doc_id(args["doc"])} if "doc" in args else {})}
        return [action, *_options(fields, ("doc", "title", "content"))], ()
    if name != "feishu_send_or_drive":
        raise ValueError("工具未注册执行入口。")
    if action == "send-text":
        return [action, *_options(args, ("text",))], ()
    file = _attachment_path(args["path"], base)
    return [action, *_options({**args, "path": file}, ("path", "caption"))], (file,)


def _pc_argv(action: str, args: dict, base: Path) -> list[str]:
    if action in _PC_HIGH_RISK or action in {"prepare", "confirm", "cancel-pending"}:
        _data_path(base, "memory/.pc_ctl_pending.json")
    if prepares_pc_review("pc_control", action):
        operation = args.get("operation", action)
        if (operation == "kill-proc") != ("target" in args) or ("delay" in args and operation not in {"shutdown", "reboot"}):
            raise ValueError("高危操作的进程名或延时参数无效。")
        return ["prepare", operation, *_options(args, ("delay", "target"))]
    if action == "confirm":
        if len(args["code"]) != 4:
            raise ValueError("电脑操作确认码格式无效。")
        return [action, args["code"]]
    if action in {"media", "proxy", "uu"}:
        setting = args["value"]
        if action != "media" and setting not in {"status", "on", "off"}:
            raise ValueError("开关仅支持 status、on、off。")
        if action == "media" and setting not in {"mute", "vol-down", "vol-up", "next", "prev", "play-pause"}:
            raise ValueError("媒体操作无效。")
        return [action, setting]
    if action in {"app-open", "app-status", "app-close"}:
        if action == "app-close" and args["alias"] not in _PC_APPS:
            raise ValueError("只支持关闭白名单中的应用。")
        return [action, args["alias"]]
    if action == "clipboard-set":
        return [action, "--", args["value"]]
    return [action, *_options(args, ("limit",))]


def _user_confirmed(code: str, user_text: str) -> bool:
    if not isinstance(user_text, str):
        return False
    return re.fullmatch(rf"(?:(?i:confirm|(?:请)?确认(?:码)?)\s*[:：]?\s*)?{re.escape(code)}[。.!！]?", user_text.strip()) is not None


def _approval_preview(name: str, action: str, args: dict, files: tuple[Path, ...]) -> str:
    from core.redaction import redact_secrets

    def clip(value: str, limit: int = 100) -> str:
        text = " ".join(redact_secrets(value).split())
        return text if len(text) <= limit else text[:limit] + "…"

    attachments = "、".join(f"「{clip(file.name, 60)}」" for file in files)
    if name == "feishu_doc" and action == "doc-create":
        content = clip(args.get("content", ""))
        return f"创建飞书文档「{clip(args['title'], 60)}」" + (f"，正文「{content}」" if content else "")
    if name == "feishu_doc":
        return f"向飞书文档「{_doc_id(args['doc'])}」追加「{clip(args['content'])}」"
    if name == "timer_remind":
        return f"将提醒「{clip(args['content'])}」和时间「{clip(args['at'])}」交给云端投递"
    if name == "memory_sync":
        return "清空本地待审记忆"
    if action == "send-text":
        return f"向已配置的飞书会话发送「{clip(args['text'])}」"
    if action == "drive-upload":
        return f"上传 {attachments} 至已配置的飞书云盘"
    caption = clip(args.get("caption", ""))
    return f"向已配置的飞书会话发送 {attachments}" + (f"，说明「{caption}」" if caption else "")


def _approval(
    name: str, action: str, args: dict, base: Path, env: dict, argv: list[str], files: tuple[Path, ...], user_text: str
) -> dict | None:
    code = args.get("confirmation_code", "")
    tool_environment = sorted((key, value) for key, value in env.items() if key.upper() in _TOOL_ENV.get(name, ()))
    fingerprint = hashlib.sha256(json.dumps([name, str(base), argv, tool_environment], ensure_ascii=False).encode("utf-8"))
    if (name, action) == ("memory_sync", "clear-inbox"):
        inbox = _data_path(base, "memory/inbox.md")
        files = (inbox,) if inbox.is_file() else ()
    for file in files:
        fingerprint.update(sha256_file(file))
    digest = fingerprint.digest()
    if code:
        pending = _pending(code, base)
        if _user_confirmed(code, user_text) and pending and pending.digest == digest:
            del _PENDING_APPROVALS[code]
            return None
        return _tool_result("blocked", "请在当前消息中提供与待确认操作匹配的确认码。")
    token = secrets.token_hex(6).upper()
    _remember(token, base, name, dict(args, action=action, confirmation_code=token), digest)
    preview = f"请确认{_approval_preview(name, action, args, files)}"
    message = f"{preview}。5 分钟内回复「确认 {token}」。"
    return _tool_result("confirmation_required", message, confirmation_required=True, confirmation_code=token, pending=True, summary=preview)


def _pc_launch_receipt(argv, process):
    """Report only the evidence the local launcher can actually observe."""
    try:
        data = json.loads(process.stdout or "")
    except (TypeError, ValueError):
        data = None
    if process.returncode != 0 or not isinstance(data, dict):
        return _tool_result("unknown", "电脑没有返回可核实的状态，未重复执行。")
    alias = argv[1]
    if data.get("alias") != alias:
        return _tool_result("unknown", "电脑未返回匹配的应用状态，未重复操作。")
    if data.get("ok") is not True:
        reason = data.get("reason")
        if reason == "ambiguous":
            return _tool_result("blocked", f"电脑里有多个同名的「{alias}」，请给我更完整的应用名。")
        if reason == "missing":
            return _tool_result("error", f"没找到「{alias}」，请核对开始菜单里的名称。")
        if reason == "unsupported":
            return _tool_result("blocked", f"「{alias}」没有可直接启动的普通应用入口。")
        if reason == "elevation":
            return _tool_result("blocked", f"Windows 要求管理员授权，「{alias}」没有启动。")
        return _tool_result("unknown", f"未能核实「{alias}」的运行状态，未重复操作。")
    running = data.get("running")
    if argv[0] == "app-status" and type(running) is bool:
        message = f"「{alias}」正在运行。" if running else f"没检测到「{alias}」在运行。"
        return _tool_result("success", message, output=message, tainted=True)
    if argv[0] == "app-open" and running is True and type(data.get("already_running")) is bool:
        state = "已在运行" if data["already_running"] else "已启动"
        message = f"「{alias}」{state}。"
        return _tool_result("success", message, output=message)
    return _tool_result("unknown", f"未能核实「{alias}」的运行状态，未重复操作。")


def _process_output(name: str, action: str, process: subprocess.CompletedProcess, read_only: bool) -> dict:
    from core.redaction import redact_secrets

    source = process.stdout or process.stderr or ""
    if name == "todo_manage" and process.returncode == 3 and source.strip() in {"NO_MATCH", "AMBIGUOUS"}:
        reason = "找到多条匹配待办" if source.strip() == "AMBIGUOUS" else "没有找到可修改的待办"
        return _tool_result("blocked", reason + "，请补充标题或日期。本次没有修改。")
    output = redact_secrets(source.strip())
    if len(output) > _OUTPUT_MAX_CHARS:
        output = output[:_OUTPUT_MAX_CHARS] + "\n[输出已截断]"
    data = None
    if name in {"pc_control", "worker_ctl"}:
        try:
            value = json.loads(output)
            if isinstance(value, dict):
                data = value
        except ValueError:
            pass
    if process.returncode != 0 or (data is not None and data.get("ok") is False):
        if name == "pc_control" and action == "confirm":
            output = ""
        elif output.startswith("Traceback (most recent call last):"):
            output = output.rsplit("\n", 1)[-1]
        return _tool_result("error", "工具执行失败。", output=output, returncode=process.returncode, tainted=read_only)
    if prepares_pc_review(name, action):
        code = data.get("code") if data else ""
        if not isinstance(code, str) or not re.fullmatch(r"[0-9A-F]{4}", code):
            return _tool_result("error", "电脑操作没有返回有效的确认码。")
        summary = str(data.get("summary") or "")
        return _tool_result(
            "confirmation_required", f"待确认 · {summary}。\n请在 5 分钟内回复「确认 {code}」，未确认不会执行。",
            confirmation_required=True, confirmation_code=code, pending=True, summary=summary,
        )
    if name == "peer_send" and action in {"stage", "confirm", "cancel"}:
        marker = source.strip()
        if ((action == "stage" and marker.startswith("[PEER_SEND:") and marker.endswith("]"))
                or (action == "confirm" and marker == "[PEER_CONFIRM]")
                or (action == "cancel" and marker == "[PEER_CANCEL]")) and len(marker.splitlines()) == 1:
            return _tool_result("confirmation_required", marker)
        return _tool_result("error", "未能处理待发件指令。", output=output)
    return _tool_result(
        "success", "工具已执行。", output=output, returncode=process.returncode,
        tainted=read_only and (name, action) not in _TRUSTED_READ_ACTIONS,
    )


def is_read_action(name: str, action: str, args: dict) -> bool:
    spec = TOOL_SPECS.get(name)
    op = spec.actions.get(action) if spec else None
    return bool(op and op.effect == "read") or (
        name == "pc_control" and action in {"proxy", "uu"} and args.get("value") == "status"
    )


def confirm_owner_request(text: str, data_dir):
    """Consume only a standalone owner reply. No model reconstruction of arguments."""
    match = re.fullmatch(r"(?:(?i:confirm|(?:请)?确认(?:码)?)\s*[:：]?\s*)?([0-9A-F]{12}|[0-9A-F]{4})[。.!！]?", text.strip())
    if not match or not ORIGIN.get():
        return None
    code = match[1]
    base = require_plain_path(Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False))
    with _DISPATCH_LOCK:
        pending = _pending(code, base)
        if not pending:
            if len(code) == 4 and text.strip() == code and code not in _PENDING_APPROVALS:
                return None
            return "本会话没有匹配的有效确认，未执行操作。"
        result = execute_structured_tool(pending.name, pending.args, user_text=text, data_dir=base)
    return result["message"]


def execute_structured_tool(name, arguments, **options):
    result = _execute(name, arguments, **options)
    code = result.get("confirmation_code")
    origin = ORIGIN.get()
    if not (code and origin and origin.approve):
        return result
    # No lock across an interactive prompt. Revalidate payload, file hashes,
    # enabled capabilities and authorization after the user answers.
    try:
        approved = origin.approve(result["summary"]) is True
    except Exception:
        approved = False
    with _DISPATCH_LOCK:
        pending = _PENDING_APPROVALS.get(code)
        if pending and pending.origin == origin.key and pending.name == name:
            if approved and pending.expires > time.monotonic():
                return _execute(name, pending.args, **{**options, "user_text": code})
            del _PENDING_APPROVALS[code]
    return _tool_result("blocked", "未取得有效授权，操作已取消。", declined=True)


def _execute(
    name: str, arguments: dict | str, *, user_text: str = "", tainted: bool = False, data_dir: Path | str | None = None,
    todo_token: str = "", still_active: Callable[[], bool] | None = None,
) -> dict:
    """Validate and run a registered tool with an argument vector and the API safety boundary."""
    if not isinstance(name, str) or name not in _api_tool_names(data_dir):
        return _tool_result("blocked", "此工具当前不可用。")
    try:
        action, args = _call_arguments(name, arguments)
    except (TypeError, ValueError):
        return _tool_result("error", "工具参数无效。")
    read_only = is_read_action(name, action, args)
    if tainted and (not read_only or name in {"feishu_doc", "peer_ping"}):
        return _tool_result("blocked", "当前上下文含不受信任的内容，请用新的用户消息发起操作。")
    if name == "pc_control" and action == "confirm" and not _user_confirmed(args["code"], user_text):
        return _tool_result("blocked", "请在当前消息中提供电脑操作的确认码。")

    with _DISPATCH_LOCK:
        # A cancelled or disabled desktop write may have waited behind another tool.
        if still_active is not None and not read_only:
            if name not in _api_tool_names(data_dir) or not still_active():
                return _tool_result("blocked", "本轮授权已失效。")
        if name == "session_ctl":
            from app.session_ctl import control_marker
            marker = control_marker(action, args)
            if not marker:
                return _tool_result("blocked", "会话设置未变更。")
            return _tool_result("confirmation_required", marker)
        started = None
        needs_confirmation = False
        try:
            base = require_plain_path(Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False))
            if (name, action) == ("pc_control", "confirm") and (ORIGIN.get() or args["code"] in _PENDING_APPROVALS):
                pending = _pending(args["code"], base)
                if not pending or pending.name != name:
                    return _tool_result("blocked", "请回到发起操作的会话确认。")
                del _PENDING_APPROVALS[args["code"]]
                path = _data_path(base, "memory/.pc_ctl_pending.json")
                if not path.is_file() or pending.digest != sha256_file(path):
                    return _tool_result("blocked", "待确认的电脑操作已变更，未执行。")
            private_dirs = (".git", ".agents", ".codex", ".aws", "worker", "worker_sandbox")
            if (_ROOT.is_relative_to(base) and base != _ROOT) or any(base.is_relative_to(_ROOT / part) for part in private_dirs):
                raise ValueError("数据目录超出允许范围。")
            if name == "butler_name":
                from app.identity_service import identity_status, rename_self
                origin = ORIGIN.get()
                if not origin or not (origin.key == "desktop" or
                                      (origin.key.startswith("wechat/") and origin.key[7:])):
                    return _tool_result("blocked", "请从本人的桌面或已绑定的微信会话管理管家名字。")
                started = time.monotonic()
                profile = identity_status(data_dir=base) if read_only else rename_self(args["name"], data_dir=base)
                current = profile["agent_name"]
                ok = read_only or current == args["name"].strip()
                record_tool_call(base, tool=name, tier="read" if read_only else "write",
                                 duration_ms=round((time.monotonic() - started) * 1000), ok=ok)
                if not ok:
                    return _tool_result("error", "本机名字已变更，请重新核对当前名字。")
                en = _eff_lang(None) == "en"
                notes = {"pending": ("管家组中继尚未确认，桌面在线时会重试。", "Relay sync pending. The desktop will retry."),
                         "unavailable": ("请检查本机中继设置。", "Check local relay settings."),
                         "registered": ("中继已确认接收。", "The relay acknowledged this name.")}
                note = notes.get(profile["sync"], ("", ""))[en]
                message = (f"My name is “{current}”. " if en else f"我叫「{current}」。") + note
                # CLI read continuations consume output, whereas API adapters use data.
                state = {"agent_name": current, "sync": profile["sync"]}
                return _tool_result("success", message.strip(), data=state,
                                    output=json.dumps(state, ensure_ascii=False) if read_only else "")
            if (name, action) == ("memory_drawer", "report"):
                from app.personal_ledger import tool_report
                started = time.monotonic()
                output = tool_report(base, **args)
                record_tool_call(base, tool=name, tier="read", duration_ms=round((time.monotonic() - started) * 1000), ok=True)
                return _tool_result("success", "工具已执行。", output=output, returncode=0, tainted=args.get("breakdown", False))
            if name == "skill_forge":
                from core.work_methods import propose_method
                started = time.monotonic()
                propose_method(data_dir=base, **args)
                record_tool_call(base, tool=name, tier="write", duration_ms=round((time.monotonic() - started) * 1000), ok=True)
                message = ("Method proposed for review in Cockpit. Not active yet." if _eff_lang(None) == "en"
                           else "工作方法已提交，等待你在管理后台审核，尚未生效。")
                return _tool_result("confirmation_required", message)
            if name in {"theme_customize", "persona_customize", "peer_ping", "local_workspace", "media_craft", "special_dates", "cloud_standby_ctl"}:
                started = time.monotonic()
                if name == "theme_customize":
                    # Use the live session's palette. A new interpreter may have a different identity.
                    from scripts.theme_ctl import customize_theme

                    if action == "set" and ("preset" in args) == ("color" in args):
                        raise ValueError("请选择一个主题预设或一种颜色。")
                    _data_path(base, "dashboard")
                    spec = "default" if action == "reset" else args.get("preset") or args["color"]
                    data = customize_theme(spec, accent=args.get("accent"), data_dir=base)
                elif name == "persona_customize":
                    data = customize_persona(action, data_dir=base, **args)
                elif name == "cloud_standby_ctl":
                    from app.peer_bridge import PeerRelayError
                    from core.cloud_standby_brain import manage_cloud_brain_remote

                    try:
                        data = manage_cloud_brain_remote(action, data_dir=base, **args)
                    except PeerRelayError as exc:
                        record_tool_call(base, tool=name, tier="read" if read_only else "write",
                                         duration_ms=round((time.monotonic() - started) * 1000), ok=False)
                        return _tool_result("error", str(exc))
                elif name == "special_dates":
                    _data_path(base, STORE_PATH.as_posix())
                    if not read_only:
                        _data_path(base, STORE_PATH.with_suffix(".lock").as_posix())
                    data = manage_special_dates(action, data_dir=base, **args)
                elif name == "local_workspace":
                    from app.local_workspace import run_local_workspace

                    data = run_local_workspace(action, data_dir=base, **args)
                elif name == "media_craft":
                    from scripts.media_craft import craft_media

                    data = craft_media(action, data_dir=base, **args)
                else:
                    from app.peer_bridge import probe_peer_status

                    data = probe_peer_status(args.get("peer", ""), handshake=args.get("handshake", True), data_dir=base)
                if name == "theme_customize":
                    result = _tool_result("success", "工具已执行。", output=data, returncode=0)
                else:
                    result = _tool_result("success", "工具已执行。", data=data)
                if name == "local_workspace":
                    result["tainted"] = (
                        read_only and (name, action) not in _TRUSTED_READ_ACTIONS and bool(data.get("external"))
                    )
                record_tool_call(base, tool=name, tier="read" if read_only else "write",
                                 duration_ms=round((time.monotonic() - started) * 1000), ok=True)
                return result
            if not read_only and name in {"todo_manage", "pc_control", "memory_sync"}:
                _data_path(base, "logs/blackbox", check_children=True)
            allowed_env = _SYSTEM_ENV | _TOOL_ENV.get(name, set())
            env = {
                key: value for key, value in os.environ.items() if key.upper() in allowed_env
            }
            env.update(JARVIS_DATA_DIR=str(base), JARVIS_AUTO_BOOTSTRAP="0", PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
            if name == "pc_control" and action in {"status", "proxy"}:
                from core.proxy_status import pc_proxy_environment
                env.update(pc_proxy_environment())
            if todo_token and (name, action) == ("todo_manage", "add"):
                env["JARVIS_LOCAL_TODO_RECEIPT"] = todo_token
            if (name, action) == ("memory_drawer", "record"):
                from app.ledger_chat import bind_observation
                bind_observation(args, user_text, env)
            argv, files = _tool_argv(name, action, args, base, env)
            needs_confirmation = requires_approval(name, action, args)
            if needs_confirmation:
                gate = _approval(name, action, args, base, env, argv, files, user_text)
                if gate is not None:
                    return gate
            launcher = find_python_cli()
            python_args = ["-3"] if Path(launcher).stem.lower() == "py" else []
            executable = require_plain_path(_ROOT / TOOL_SPECS[name].file)
            started = time.monotonic()
            process = jarvis_proc.run(
                [launcher, *python_args, str(executable), *argv], cwd=str(_ROOT), shell=False, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=100 if name == "notify_wechat" else 30, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            result = _tool_result("error", "工具执行超时，请先核对操作状态。")
        except (OSError, RuntimeError, ValueError, ImportError, sqlite3.Error):
            result = _tool_result("error", "工具无法执行，请核对参数和运行环境。")
        else:
            if name == "pc_control" and action in {"app-open", "app-status"} and args["alias"] not in _PC_DIRS:
                result = _pc_launch_receipt(argv, process)
            else:
                result = _process_output(name, action, process, read_only)
            if name == "pc_control" and ORIGIN.get() and (code := result.get("confirmation_code")):
                try:
                    digest = sha256_file(_data_path(base, "memory/.pc_ctl_pending.json"))
                except (OSError, ValueError, RuntimeError):
                    return _tool_result("blocked", "未核实电脑操作的确认记录，未执行。")
                _remember(code, base, name, {"action": "confirm", "code": code}, digest)
        if started is not None:
            tier = "read" if read_only else "write"
            if needs_confirmation or (name == "pc_control" and action in _PC_HIGH_RISK | {"prepare", "confirm"}):
                tier = "confirm"
            record_tool_call(base, tool=name, tier=tier, duration_ms=round((time.monotonic() - started) * 1000), ok=result["ok"])
        return result
