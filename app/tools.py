"""Jarvis 原子工具注册表（只暴露少量正交动作，不按场景堆 if-else，由大模型临场组合编排）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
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

from core import proc as jarvis_proc
from core.cron_plans import MODES as PLAN_MODES, SCHEDULE_PATTERN
from core.schedule.fresh import FEEDS
from core.identity import list_peers
from core.i18n import get_lang, normalize_lang  # noqa: E402
from core.paths import find_python_cli, get_data_dir, require_plain_path  # noqa: E402
from core.persona import PERSONA_CHOICES, customize_persona
from core.peer_settings import get_relay_settings  # noqa: E402
from core.settings import get_setting, load_config_toml  # noqa: E402
from core.skill_registry import BASE_LOCAL_TOOLS, get_exposed_tool_names, is_skill_lit  # noqa: E402
from core.tool_tree import prune_api_tools_for_turn  # noqa: E402
from core.special_dates import CALENDARS, COUPLE_MODES, KINDS, RELATIONS, STORE_PATH, manage_special_dates
from core.file_store import sha256_file  # noqa: E402
from core.tool_audit import record_tool_call  # noqa: E402


@dataclass(frozen=True)
class AtomicTool:
    name: str
    purpose: str
    command: str
    tier: str = ""


_PLAN_PURPOSE = "长期周期计划与每日动态生成调度（如：每天8点循序渐进讲一个硬件案例、元旦起每天9点提醒背单词、每天13:30生成六级长难句训练，支持设起始日期 start_date、记录阶段进度 progress，以及用户没学会/忙碌时 defer 顺延一天）。凡遇用户制定每日/每周定时提醒或动态生成学习/工作计划，必须调用本工具落盘！"
_PLAN_PURPOSE += " 需要查新时用 fresh_digest，source 选匹配的公开源，prompt 为本地筛选词（| 表示或，* 表示全部）。set-source 可按用户要求转换旧计划。仅本机上线后查最近24小时的标题与原文链接。agent_prompt 不能联网查新。"
_PLAN_PURPOSE_EN = "Schedule recurring reminders and lessons, with progress and deferral. Use fresh_digest for dated headlines and links on the desktop only, with source and prompt (keywords separated by | or * for all). Use set-source to convert an existing plan on request. agent_prompt has no web access."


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
        name="persona_customize",
        purpose="按用户明确要求查询、调整或恢复对话性格，支持预设、主动性、直率度、温度、称呼频率和自定义备注",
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
        purpose="向老板微信发送高亮文本、高清图片或任意格式文件（本机已装 python-docx/openpyxl/python-pptx/fpdf2/Pillow，且内置 image-generator 子智能体可直接免费出高清图）",
        command='py -3 scripts/notify_wechat.py --title "<标题>" --body "<正文>" [--image "<图片路径>"] [--file "<文件路径>"]',
    ),
    AtomicTool(
        name="feishu_doc",
        purpose="飞书云文档新建（自动赋权并排版 Markdown）、读取全文或追加编辑内容",
        command='py -3 scripts/feishu_hub.py [doc-create --title "<标题>" --content "<Markdown>" --send-link | doc-read --doc "<链接或ID>" | doc-append --doc "<链接或ID>" --content "<Markdown>"]',
    ),
    AtomicTool(
        name="feishu_send_or_drive",
        purpose="向老板飞书独立机器人聊天窗原生直发高清原图/任意文件/消息，或上传归档至飞书云盘",
        command='py -3 scripts/feishu_hub.py [send-image --path "<图>" --caption "<说明>" | send-file --path "<文件>" --caption "<说明>" | send-text --text "<消息>" | drive-upload --path "<文件>" --send-file]',
    ),
    AtomicTool(
        name="capability_scout",
        purpose="能力缺口自迭代：老板要办的事当前没有工具能做时，登记缺口并后台调研可实现性（同题 30 天内直接返回旧结论），结论自动推微信",
        command='py -3 scripts/capability_scout.py --task "<老板原话>" --gap "<缺的具体能力>"',
    ),
    AtomicTool(
        name="worker_ctl",
        purpose="对独立工作分身 Jarvis-Worker 行使单向绝对生杀控制权（查纯数值状态/独立拉起与重启/优雅停止与强杀处决/暂停恢复/清空队列/配额调拨与归零断粮/派发自定义流水线任务/批驳工单/推账本，响应严格过反注入数值白名单）",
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
        purpose="跨会话历史回溯：老板追问过往讨论、排错细节、月度归档或近 14 天黑匣子记录时按需毫秒级 FTS5 检索",
        command='py -3 scripts/memory_index.py --recall "<关键词>" [--limit 4]',
    ),
    AtomicTool(
        name="skill_forge",
        purpose="提交已跑通的日常工作流供老板审批。实际采用已挂载技能时记录命中，可为现有技能追加踩坑经验",
        command='py -3 scripts/skill_forge.py --scope runtime [--list | --propose "<slug>" --desc "<触发词>" --body "<步骤>" --reason "<理由>" | --record-hit "<slug>" | --patch-pitfall "<slug>" --note "<经验>" | --rollback "<slug>"]',
    ),
    AtomicTool(
        name="pc_control",
        purpose="本机白名单电脑操控：常规项直接办（status/远程截屏回传微信/本机代理开关/UU远程开关/常用软件开合/音量媒体/锁屏/剪贴板/撤销关机）；高危项（shutdown/reboot/sleep/kill-proc）强制先 prepare 生成确认码请老板二次确认，获批后再 confirm 执行",
        command='py -3 scripts/pc_ctl.py [status | screen --send-wechat | proxy status|on|off | uu status|on|off | app-open <别名> | app-close <别名> | media mute|vol-up|vol-down|play-pause | lock | cancel-shutdown | clipboard-get | clipboard-set "<文>" | top-procs | prepare shutdown|reboot|sleep|kill-proc [--delay 60] [--target <进程>] | confirm <确认码>]',
    ),
    AtomicTool(
        name="memory_drawer",
        purpose="动态抽屉记忆（记账/开销/随手备忘/灵感想法）：凡遇老板说“记笔账/记个开销/记个随手备忘”或问“前天我的账/本月开销/上次备忘”，优先调用本工具按自然日期落盘或循迹检索，零占用聊天上下文",
        command='py -3 -m app.memory_tree [record -d <ledger|notes|ideas|自定义抽屉> "<含日期与金额的自然原话>" [--direction expense|income|note] [--amount <单笔实际金额> --currency CNY|USD|GBP --item <主体原词> --concept <品牌无关的英文品类> --purpose <明确用途> --suggested-category <建议分类> | --category <用户指定分类>] | report <YYYY-MM|YYYY> | query "<如：前天我的账 / 本月开销 / 关键词>" [-d <抽屉>]]',
    ),
    AtomicTool(
        name="session_ctl",
        purpose="会话模型与话题受控切换：当理解到老板用复杂口语要求改回日常模型、切换特定模型家族或翻篇开启新话题时，合规触发持久状态切换（纯接口通道亦可在回复末尾附加 `[SESSION_CTL:<auto|sonnet|claude|gpt|gemini|reset_topic>]`）",
        command='py -3 -m app.session_ctl [set-mode <auto|sonnet|claude|gpt|gemini|domestic|orchestra> [--effort low|medium|high|xhigh] | reset-topic]',
    ),
)


# 外设工具（仅在对应技能点亮时才暴露给大模型；基础本地工具恒常在列）
PERIPHERAL_TOOLS = frozenset({"notify_wechat", "feishu_doc", "feishu_send_or_drive", "worker_ctl", "memory_sync"})

# 英文用途说明（zh-CN 使用 AtomicTool.purpose 原文，en 使用本表）
PURPOSE_EN: dict[str, str] = {
    "local_workspace": "List, read, search, write or edit text in Jarvis workspaces. Export TXT, Markdown, DOCX, PDF or XLSX.",
    "media_craft": "Create an animated GIF, spoken WAV, or tone WAV in workspace/media. Use the returned path to attach it.",
    "persona_customize": "View, update, or reset conversational style at the user’s request. For set, pass only the traits that should change.",
    "peer_ping": "Check a paired peer’s presence and optionally verify it with an encrypted handshake.",
    "theme_customize": "Set a preset or hex color and optional accent for the active HUD and Cockpit theme. Use default to reset.",
    "todo_manage": "Manage local to-dos and important-mail follow-ups. Clarify missing or ambiguous matches.",
    "memory_sync": "Archive or clear nightly Dream review items (inbox.md), or record a local change and request an authorized notification",
    "notify_wechat": "Send the boss highlighted text, HD images or files of any format over WeChat (python-docx/openpyxl/python-pptx/fpdf2/Pillow are installed locally, and the built-in image-generator subagent can render HD images for free)",
    "feishu_doc": "Create Feishu cloud docs (auto-share and Markdown formatting), read the full text or append edits",
    "feishu_send_or_drive": "Send HD images, files or messages natively to the boss's dedicated Feishu bot chat, or archive uploads to Feishu Drive",
    "capability_scout": "Capability-gap self-iteration: when no tool can do what the boss asks, log the gap and research feasibility in the background (same topic within 30 days returns the earlier verdict)",
    "worker_ctl": "One-way absolute control over the isolated Jarvis-Worker twin (numeric status, start/restart, graceful stop or kill, pause/resume, clear queue, quota allocation, dispatch configured pipeline jobs, approve/reject tickets, push ledger; responses pass a strict anti-injection numeric whitelist)",
    "cloud_standby_ctl": "Inspect or switch the cloud offline standby primary model (GLM with automatic DeepSeek failover; available only to the primary host butler).",
    "plan_schedule": _PLAN_PURPOSE_EN,
    "special_dates": _SPECIAL_DATES_PURPOSE_EN,
    "peer_send": "List paired butlers, stage a draft for a recipient, or confirm/cancel the active pending draft when the user approves or aborts in conversation. Keep the emitted marker verbatim on the last line.",
    "timer_remind": "Explicit timers follow member preferences. --local-only keeps one local. --cloud needs consent. Only cloud_held confirms handoff.",
    "memory_recall": "Cross-session history recall: when the boss asks about past discussions, debugging details, monthly archives or the last 14 days of blackbox logs, run millisecond FTS5 search on demand",
    "skill_forge": "Propose proven day-to-day workflows for the boss to review, record hits on mounted skills, and save pitfalls for existing skills",
    "pc_control": "Whitelisted local PC control: routine actions run directly (status / remote screenshot / proxy and remote toggles / open and close apps / volume and media / lock / clipboard / cancel shutdown); risky ones (shutdown / reboot / sleep / kill-proc) must be prepared first to get a confirmation code, then confirmed by the boss",
    "memory_drawer": "Dynamic drawer memory (ledger / expenses / quick notes / ideas): when the boss says to log an expense or memo, or asks about the ledger, this month's spending or the last note, call this tool first to store or query by natural date, using zero chat context",
    "session_ctl": "Controlled session model and topic switching: when the boss asks in complex phrasing to go back to the daily model, switch model family or start a new topic, trigger a persistent state switch (API-only channels may append `[SESSION_CTL:<auto|sonnet|claude|gpt|gemini|reset_topic>]` to the reply)",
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
    """当用户提到微信/飞书/Worker 而对应技能尚未点亮时，返回 3 步解锁指引；否则返回空串。"""
    text = prompt or ""
    if not text.strip():
        return ""
    en = _eff_lang(lang) == "en"
    for key, pat, skill_ids in _HINT_PATTERNS:
        if not pat.search(text):
            continue
        if any(is_skill_lit(sid) for sid in skill_ids):
            continue
        name = _HINT_NAMES[key][1 if en else 0]
        if en:
            return (
                f"[Skill not unlocked: {name}] Calmly guide the boss to unlock it in 3 steps under Cockpit > Skill Matrix: "
                "1) open the Cockpit (Ctrl+D or tray menu) and pick the skill card; "
                "2) fill in the credentials shown on the card and save; "
                "3) press Probe to light it up. Do not attempt the action until then."
            )
        return (
            f"【技能未点亮：{name}】请平静地引导老板在驾驶舱「能力矩阵」3 步解锁："
            "①打开驾驶舱（Ctrl+D 或托盘菜单）并选中该技能卡；②按卡片提示填写凭据并保存；③点击「探测」点亮。点亮前不要尝试执行该动作。"
        )
    return ""


def render_tool_schema(
    lang: str | None = None, *, api_mode: bool = False, mode: str | None = None, user_text: str = ""
) -> str:
    """生成紧凑的原子工具表，供冷启动注入；外设工具仅在对应技能点亮时才出现，基础本地工具恒常在列。"""
    eff = _eff_lang(lang)
    en = eff == "en"
    if api_mode or mode == "api":
        lead = (
            "[Only functions attached to this request are available. With none, you can only reply in text. Report pending confirmations with their code.]"
            if en else "【本轮能力以实际附带的函数为准。未附带函数时只能回复文字。操作待确认时请展示确认码。】"
        )
        # The transport prunes schemas per request and may drop all tools on fallback.
        lines = [lead]
        if hint := build_unlit_skill_hint(user_text, eff):
            lines.append(hint)
        return "\n".join(lines)
    exposed = _available_tools()
    from app.desktop_actions import CURRENT
    turn = CURRENT.get()
    disabled = _disabled_tools()
    # The system launcher can point to an unrelated interpreter without Jarvis dependencies.
    resolved_py = find_python_cli()
    cli_py = "py -3" if not resolved_py else f'"{resolved_py}"'
    if resolved_py and Path(resolved_py).stem.lower() == "py":
        cli_py += " -3"
    if sys.platform == "win32" and cli_py.startswith('"'):
        cli_py = "& " + cli_py  # PowerShell invocation operator for quoted executables
    lines = ["[Available atomic tools (compose them yourself from the boss's intent)]" if en else "【可用原子工具（由你根据口语意图自主组合编排）】"]
    pruned = False
    for t in ATOMIC_TOOLS:
        if t.name in disabled:
            continue
        if t.name != "persona_customize" and t.name not in BASE_LOCAL_TOOLS and t.name not in exposed:
            pruned = True
            continue
        purpose = PURPOSE_EN.get(t.name, t.purpose) if en else t.purpose
        if t.name == "notify_wechat" and turn and turn.supervised:
            lines.append('- Owner WeChat: return ONLY {"jarvis_tool":"notify_wechat","arguments":{"title":"…","body":"…"}}. '
                         'Optional image or file argument: existing workspace path. '
                         'The desktop confirms and sends. Do not run a command or ask for a chat confirmation.')
            continue
        command = t.command.replace("-m app.memory_tree", "app/memory_tree.py").replace("-m app.session_ctl", "app/session_ctl.py")
        command = re.sub(r"(?<=py -3 )((?:app|scripts|core)/[a-z_]+\.py)\b",
                         lambda match: f'"{(_ROOT / match[1]).resolve()}"', command)
        if cli_py != "py -3":
            command = re.sub(r"\bpy -3\b", lambda _: cli_py, command)
        lines.append(f"- {t.name}: {purpose} -> `{command}`")
    if pruned:
        if en:
            lines.append(
                "(Some peripheral tools are not unlocked yet — WeChat/Feishu/Worker. If the boss needs them, guide a 3-step unlock "
                "under Cockpit > Skill Matrix instead of attempting them.)"
            )
        else:
            lines.append("（部分外设工具尚未点亮（微信/飞书/Worker）：老板需要时请引导其在驾驶舱「能力矩阵」3 步解锁，切勿硬跑。）")
    if is_skill_lit("cloud.relay"):
        if en:
            lines.append(
                "(Ops discipline: when restarting the cloud `jarvis-cloud.service` during a remote chat, always use "
                "`systemd-run --on-active=6s systemctl restart jarvis-cloud.service` for a delayed restart; never restart "
                "synchronously and cut off the current callback response stream.)"
            )
        else:
            lines.append("（运维纪律：若在远程对话中需重启云端 `jarvis-cloud.service`，必须使用 `systemd-run --on-active=6s systemctl restart jarvis-cloud.service` 延迟重启，严禁同步立即重启切断当前回调响应流）")
    return "\n".join(lines)

@dataclass(frozen=True)
class ToolSpec:
    file: str
    label: tuple[str, str]
    description: tuple[str, str]
    actions: dict[str, tuple[str, ...]]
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

TOOL_SPECS = {
    "local_workspace": ToolSpec(
        "app/local_workspace.py", ("本地工作区", "Local workspace"),
        ("在工作区读写文本，或导出文档。导出的路径可作为微信附件。", PURPOSE_EN["local_workspace"]),
        {"list": (), "read": ("path",), "grep": ("query",), "write": ("path", "content"),
         "edit": ("path", "target", "replacement"), "export_doc": ("path", "content")},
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
        "scripts/media_craft.py", ("媒体制作", "Media creation"),
        ("生成可作为微信附件的 GIF 动图、朗读或铃声。", PURPOSE_EN["media_craft"]),
        {"gif": ("title",), "speech": ("text",), "tone": ()},
        {"title": _text("Card title.", limit=240), "subtitle": _text("Card subtitle.", limit=300),
         "style": _enum("Animation style.", "pulse", "wave", "progress", "cards"),
         "frames": _int("Number of frames.", 4, 36),
         "text": _text("Speech text.", limit=1000), "rate": _int("Speech rate.", -5, 5),
         "pattern": _enum("Tone pattern.", "chime", "melody", "alert", "focus"),
         "duration_ms": _int("Tone duration in milliseconds.", 300, 8000),
         "filename": _text("Optional output filename, without directories.", limit=200)},
    ),
    "persona_customize": ToolSpec(
        "core/persona.py", ("对话性格", "Conversation persona"),
        ("查询、设置或恢复对话性格。设置时仅传入需要变更的特征。", PURPOSE_EN["persona_customize"]),
        {"status": (), "set": (), "reset": ()},
        {**{key: _enum(f"Persona {key}.", *values) for key, values in PERSONA_CHOICES.items()},
         "custom_notes": {**_text("Optional style preferences, or empty to clear.", limit=600), "minLength": 0}},
    ),
    "peer_ping": ToolSpec(
        "app/peer_bridge.py", ("管家在线状态", "Peer presence"),
        ("检查已配对管家在线状态，默认进行加密握手。", PURPOSE_EN["peer_ping"]),
        {"probe": ()},
        {"peer": {**_text("Peer name, ID, or alias.", limit=100), "minLength": 0},
         "handshake": {"type": "boolean", "description": "Verify with an encrypted PING/PONG. Defaults to true."}},
        tier="L2",
    ),

    "cloud_standby_ctl": ToolSpec(
        "core/cloud_standby_brain.py", ("云端顶班模型", "Cloud standby model"),
        ("查询或切换云端关机顶班主模型（GLM / DeepSeek），仅主节点管家可用。", PURPOSE_EN["cloud_standby_ctl"]),
        {"status": (), "switch": ("target",)},
        {"target": _enum("Target cloud standby model.", "glm", "glm-5.3", "glm-5.3-flash", "deepseek", "deepseek-flash", "deepseek-chat")},
        tier="L2",
    ),
    "theme_customize": ToolSpec(
        "scripts/theme_ctl.py",
        ("自定义主题", "Customize theme"),
        ("设置桌面 HUD 和总览舱的当前主题。主色用 preset 或 color 二选一，混色时可加 accent。reset 仅恢复当前主题。",
         "Set the active HUD and Cockpit theme. Give a preset or color, optionally with an accent. Reset affects only the active theme."),
        {"set": (), "reset": ()},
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
        {"list": (), "add": ("content",), "ack": ("keyword",), "mute": ("keyword",),
         "snooze": ("keyword", "date"), "defer": ("keyword", "date"), "ack-mail": ("keyword",)},
        {"content": _text("Single-line task description."), "date": _DATE, "keyword": _KEYWORD,
         "tier": _enum("Deadline urgency.", "soft", "hard")},
    ),
    "special_dates": ToolSpec(
        "core/special_dates.py", ("重要日子与节日", "Special dates and holidays"),
        (_SPECIAL_DATES_PURPOSE, _SPECIAL_DATES_PURPOSE_EN),
        {"add": ("title", "month", "day"), "list": (), "upcoming": (), "ack": ("target",),
         "remove": ("target",), "mute_holiday": ("holiday",), "set_prefs": ()},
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
        {"add": ("title", "schedule", "mode", "prompt"), "list": (), "defer": ("target",),
         "pause": ("target",), "resume": ("target",), "remove": ("target",),
         "update-progress": ("target", "progress"), "set-source": ("target", "source", "prompt")},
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
        {"list": (), "stage": ("target", "text"), "confirm": (), "cancel": ()},
        {"target": _KEYWORD, "text": _text("Message body to preview before sending.", limit=6000)},
        tier="L2",
    ),
    "timer_remind": ToolSpec(
        "scripts/remind_ctl.py",
        ("定时提醒", "Timers"),
        ("明确要求的定时提醒，默认沿用本机托管设置。仅 cloud_held 表示已接管。", "Explicit timers follow local preferences. Only cloud_held confirms handoff."),
        {"add": ("content", "at"), "list": (), "cancel": ("target",), "local": ("target",)},
        {"content": _text("Reminder text."), "at": _text("Time schedule such as +25m, 21:30, 2026-12-12 14:00 or fri@17:30.", limit=64),
         "target": _KEYWORD, "all": {"type": "boolean", "description": "Include completed timers when listing."},
         "cloud": {"type": "boolean", "description": "Omit to follow preferences. False keeps it local. True requests explicit cloud confirmation."},
         "confirmation_code": _CODE},
    ),
    "memory_drawer": ToolSpec(
        "app/memory_tree.py",
        ("记忆抽屉", "Memory drawers"),
        ("记录单笔实际收支、备忘或灵感。分摊或退款不明确时先核实。支持月度、年度汇总及检索。", "Record ledger entries, notes or ideas, or query by date and keyword."),
        {"record": ("text",), "query": ("query",), "list": (), "report": ("period",)},
        {"text": _text("One entry. For ledger use the settled personal share. Clarify unresolved splits, transfers and refunds before recording."),
         "amount": _text("Confirmed positive amount for ONE entry as a decimal string.", limit=13,
                         pattern=r"^[0-9]{1,10}(?:[.][0-9]{1,2})?$"),
         "category": _text("Only a category explicitly requested for this purchase. Overrides defaults.", limit=32),
         "suggested_category": _text("Fallback expense category if the user did not specify one.", limit=32),
         "item": _text("Literal merchant or item from the request, also included in text.", limit=32),
         "concept": _text("Reusable product/service type in English snake_case, independent of brand and language.", limit=32),
         "purpose": _text("Distinct stated use in English snake_case, e.g. client_meeting. Omit when unknown.", limit=32),
         "currency": _enum("Currency of this entry.", "CNY", "USD", "GBP"),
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
        {"query": ("query",)},
        {"query": _text("Keywords for a specific past record.", limit=500), "limit": _int("Maximum number of matches.", 1, 12)},
    ),
    "capability_scout": ToolSpec(
        "scripts/capability_scout.py",
        ("能力缺口", "Capability gaps"),
        ("登记所缺能力或查看缺口台账。登记为本地记录。", "Record a missing capability locally or list known gaps."),
        {"record": ("task", "gap"), "list": ()},
        {"task": _text("User's original task in one line."), "gap": _text("The concrete missing capability in one line.", limit=500)},
    ),
    "pc_control": ToolSpec(
        "scripts/pc_ctl.py",
        ("电脑操控", "PC control"),
        ("查询状态、执行白名单本机操作。关机、重启、睡眠和强杀先生成确认码，然后按用户本轮亲自提供的确认码执行。",
         "Inspect PC status and perform allowlisted local operations. Power and force-stop actions prepare a code and require it in the current user message."),
        {
            "status": (), "top-procs": (), "clipboard-get": (), "clipboard-set": ("value",),
            "screen": (), "proxy": ("value",), "uu": ("value",), "app-open": ("alias",), "app-close": ("alias",),
            "media": ("value",), "lock": (), "cancel-shutdown": (), "cancel-pending": (),
            "prepare": ("operation",), "shutdown": (), "reboot": (), "sleep": (), "kill-proc": ("target",),
            "confirm": ("code",),
        },
        {
            "value": _text("Text for clipboard_set, status/on/off for the two switches, or a media key such as mute, vol-down or play-pause."),
            "limit": _int("Maximum process rows.", 1, 20),
            "alias": _enum("An allowlisted app or folder alias.", *_PC_APPS, *_PC_DIRS),
            "operation": _enum("Operation to prepare.", *sorted(_PC_HIGH_RISK)),
            "delay": _int("Shutdown or restart delay in seconds.", 10, 3600),
            "target": _text("Executable basename for kill-proc.", limit=64, pattern=r"^[A-Za-z0-9_][A-Za-z0-9._-]{1,63}$"),
            "code": _CODE,
        },
    ),
    "session_ctl": ToolSpec(
        "app/session_ctl.py",
        ("会话控制", "Session controls"),
        ("设置会话模式或重置当前话题。", "Set the conversation mode or start a new topic."),
        {"set-mode": ("mode",), "reset-topic": ()},
        {"mode": _enum("Target model family or automatic routing.", "auto", "sonnet", "claude", "gpt", "gemini", "domestic", "orchestra"),
         "effort": _enum("Reasoning effort.", "low", "medium", "high", "xhigh"),
         "channel": _enum("Target channel.", "desktop", "mobile", "any")},
    ),
    "notify_wechat": ToolSpec(
        "scripts/notify_wechat.py",
        ("微信通知", "WeChat notification"),
        ("按用户要求向其个人微信发送文本、图片或附件。", "Send text, an image or a file to the owner’s WeChat at their request."),
        {"send": ("title", "body")},
        {"title": {**_text("Message title. Empty for verbatim text.", limit=200), "minLength": 0},
         "body": {**_text("Message body, which may be empty for attachments.", limit=4000), "minLength": 0},
         "image": _ATTACHMENT, "file": _ATTACHMENT},
    ),
    "feishu_doc": ToolSpec(
        "scripts/feishu_hub.py",
        ("飞书文档", "Feishu documents"),
        ("读取飞书文档。创建或追加内容需要用户确认。", "Read a Feishu document. Creating or appending content requires user confirmation."),
        {"doc-read": ("doc",), "doc-create": ("title",), "doc-append": ("doc", "content")},
        {"doc": _text("Feishu document ID or HTTPS document link.", limit=500), "title": _text("Document title.", limit=200),
         "content": _text("Markdown document content.", limit=6000), "confirmation_code": _CODE},
    ),
    "feishu_send_or_drive": ToolSpec(
        "scripts/feishu_hub.py",
        ("飞书消息与云盘", "Feishu messages and Drive"),
        ("向已配置的飞书发送消息或上传文件，须先取得用户确认。", "Send to configured Feishu or upload a file after user confirmation."),
        {"send-text": ("text",), "send-image": ("path",), "send-file": ("path",), "drive-upload": ("path",)},
        {"text": _text("Message text.", limit=4000), "path": _ATTACHMENT, "caption": _text("Caption.", limit=500),
         "confirmation_code": _CODE},
    ),
    "memory_sync": ToolSpec(
        "scripts/dream_consolidate.py",
        ("待审记忆", "Pending memories"),
        ("采纳或经确认清空本地待审记忆。", "Approve pending local memories or clear them after confirmation."),
        {"approve-inbox": (), "clear-inbox": ()},
        {"confirmation_code": _CODE},
    ),
    "worker_ctl": ToolSpec(
        "scripts/worker_ctl.py",
        ("分身控制", "Worker controls"),
        ("查询分身的状态和计数。", "Read isolated Worker status and counters."),
        {"status": ()},
        {},
    ),
}

_OPTIONAL_FIELDS = {
    ("local_workspace", "list"): ("path",),
    ("local_workspace", "read"): ("start_line", "max_lines"),
    ("local_workspace", "grep"): ("path",),
    ("local_workspace", "export_doc"): ("title",),
    ("media_craft", "gif"): ("subtitle", "style", "frames", "filename"),
    ("media_craft", "speech"): ("rate", "filename"),
    ("media_craft", "tone"): ("pattern", "duration_ms", "filename"),
    ("persona_customize", "set"): (*PERSONA_CHOICES, "custom_notes"),
    ("peer_ping", "probe"): ("peer", "handshake"),
    ("theme_customize", "set"): ("preset", "color", "accent"),
    ("todo_manage", "add"): ("date", "tier"),
    ("timer_remind", "list"): ("all",),
    ("timer_remind", "add"): ("cloud", "confirmation_code"),
    ("special_dates", "add"): ("calendar", "kind", "relation", "year", "leap_month", "lead_days", "note"),
    ("special_dates", "upcoming"): ("days",),
    ("special_dates", "mute_holiday"): ("muted",),
    ("special_dates", "set_prefs"): ("builtins_enabled", "couple_holidays"),
    ("plan_schedule", "add"): ("start_date", "progress", "source"),
    ("plan_schedule", "defer"): ("days",),
    ("memory_drawer", "record"): ("drawer", "direction", "date", "amount", "category", "currency",
                                  "item", "concept", "purpose", "suggested_category"),
    ("memory_drawer", "query"): ("drawer", "start", "end", "limit"),
    ("memory_recall", "query"): ("limit",),
    ("pc_control", "top-procs"): ("limit",),
    ("pc_control", "prepare"): ("delay", "target"),
    ("pc_control", "shutdown"): ("delay",),
    ("pc_control", "reboot"): ("delay",),
    ("session_ctl", "set-mode"): ("effort", "channel"),
    ("session_ctl", "reset-topic"): ("channel",),
    ("notify_wechat", "send"): ("image", "file"),
    ("feishu_doc", "doc-create"): ("content", "confirmation_code"),
    ("feishu_doc", "doc-append"): ("confirmation_code",),
    ("feishu_send_or_drive", "send-text"): ("confirmation_code",),
    ("feishu_send_or_drive", "send-image"): ("caption", "confirmation_code"),
    ("feishu_send_or_drive", "send-file"): ("caption", "confirmation_code"),
    ("feishu_send_or_drive", "drive-upload"): ("confirmation_code",),
    ("memory_sync", "clear-inbox"): ("confirmation_code",),
}

_READ_ACTIONS = {
    ("local_workspace", "list"), ("local_workspace", "read"), ("local_workspace", "grep"),
    ("todo_manage", "list"), ("timer_remind", "list"), ("memory_drawer", "query"), ("memory_drawer", "list"), ("memory_drawer", "report"),
    ("memory_recall", "query"), ("capability_scout", "list"), ("pc_control", "status"), ("pc_control", "top-procs"),
    ("pc_control", "clipboard-get"), ("feishu_doc", "doc-read"), ("worker_ctl", "status"),
    ("special_dates", "list"), ("special_dates", "upcoming"), ("cloud_standby_ctl", "status"),
    ("plan_schedule", "list"), ("peer_send", "list"), ("peer_ping", "probe"), ("persona_customize", "status"),
}

_CONFIRM_ACTIONS = {pair for pair, fields in _OPTIONAL_FIELDS.items() if "confirmation_code" in fields}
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
    ("pc_control", "app-close"): {"value": "alias"},
}
_OUTBOUND_TIMEOUT_SECONDS = 300
_ATTACHMENT_MAX_BYTES = 30_000_000
_OUTPUT_MAX_CHARS = 256_000
_DISPATCH_LOCK = threading.RLock()
_PENDING_APPROVALS: dict[str, tuple[float, bytes]] = {}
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


def _disabled_tools(data_dir: Path | str | None = None) -> set[str]:
    active = get_data_dir(auto_bootstrap=False)
    instance = Path(data_dir).resolve() if data_dir is not None else active
    isolated = instance != active
    env_value = get_setting("JARVIS_DISABLED_TOOLS", env_file=instance / ".env" if isolated else None)
    if env_value:
        values = env_value.split(",")
    else:
        config = load_config_toml(instance / "config.toml" if isolated else None)
        security = config.get("security")
        values = security.get("disabled_tools", []) if isinstance(security, dict) else []
        if isinstance(values, str):
            values = values.split(",")
    return {item.strip().casefold() for item in values if isinstance(item, str)} if isinstance(values, list) else set()


def _available_tools(data_dir: Path | str | None = None) -> set[str]:
    exposed = set(get_exposed_tool_names()) | {"persona_customize"}
    if is_skill_lit("core.brain"):
        exposed.add("plan_schedule")
    try:
        active = get_data_dir(auto_bootstrap=False).resolve()
        isolated_env = (Path(data_dir).resolve() / ".env") if data_dir is not None and Path(data_dir).resolve() != active else None
        relay_url, tenant_bridge = get_relay_settings(data_dir, env_path=isolated_env)
        if relay_url and not tenant_bridge:
            exposed.add("cloud_standby_ctl")
        if tenant_bridge:
            exposed.add("notify_wechat")
    except (AttributeError, OSError, ValueError):
        pass
    try:
        if list_peers(data_dir):
            exposed.update({"peer_send", "peer_ping"})
    except (AttributeError, OSError, ValueError):
        pass
    return exposed


def _api_tool_names(data_dir: Path | str | None = None, *, base_only: bool = False) -> set[str]:
    # Local shortcuts need the same disable list, without probing optional integrations.
    exposed = BASE_LOCAL_TOOLS if base_only else BASE_LOCAL_TOOLS | _available_tools(data_dir)
    return (TOOL_SPECS.keys() & exposed) - _disabled_tools(data_dir)


def _paired_peer_aliases(data_dir: Path | str | None = None) -> tuple[str, ...]:
    try:
        from core.identity import peer_name_aliases

        peers = list_peers(data_dir)
        return tuple(dict.fromkeys(
            alias
            for peer in peers if isinstance(peer, dict)
            for alias in (*peer_name_aliases(peer), str(peer.get("short_id") or "").strip())
            if alias
        ))
    except (AttributeError, OSError, ValueError):
        return ()


def get_api_tool_schemas(
    lang: str | None = None, *, format: str = "openai", data_dir: Path | str | None = None,
    user_text: str = "", retry_round: int = 0,
) -> list[dict]:
    """Render deterministic function tool definitions for the selected API."""
    if format not in {"openai", "anthropic", "gemini", "responses", "openai_responses"}:
        raise ValueError("Unsupported tool schema format")
    en = _eff_lang(lang) == "en"
    schemas = []
    available = _api_tool_names(data_dir)
    exposed = prune_api_tools_for_turn(
        user_text, available, retry_round=retry_round,
        peer_names=_paired_peer_aliases(data_dir),
    )
    from app.desktop_actions import CURRENT
    turn = CURRENT.get()
    if turn and turn.supervised:
        exposed.update(available & {"notify_wechat"})
    for name in sorted(exposed):
        tool = TOOL_SPECS[name]
        actions = {action.replace("-", "_") if name == "pc_control" else action: fields for action, fields in tool.actions.items()}
        required_by_action = ", ".join(f"{action} ({', '.join(fields)})" for action, fields in actions.items() if fields)
        action_desc = "Tool operation." if en else "工具动作。"
        if required_by_action:
            action_desc += (" Required fields by action: " if en else "各动作必填字段：") + required_by_action
        params = {
            "type": "object",
            "properties": {"action": _enum(action_desc, *actions), **deepcopy(tool.fields)},
            "required": [] if name in _DEFAULT_ACTIONS else ["action"],
        }
        if format != "gemini":
            params["additionalProperties"] = False
        definition = {"name": name, "description": tool.description[int(en)], "parameters": params}
        if format == "openai":
            schemas.append({"type": "function", "function": definition})
        elif format in {"responses", "openai_responses"}:
            schemas.append({"type": "function", "strict": False, **definition})
        elif format == "anthropic":
            schemas.append({"name": name, "description": definition["description"], "input_schema": params})
        else:
            schemas.append(definition)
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

    required = set(tool.actions[action])
    if required - args.keys() or args.keys() - (required | set(_OPTIONAL_FIELDS.get((name, action), ()))):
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
        return [f"--cancel={args['target']}"], ()
    if name == "memory_drawer":
        _data_path(base, "memory/drawers", check_children=action == "record")
        for leaf in ("memory_tree.db", "memory_tree.db-wal", "memory_tree.db-shm"):
            _data_path(base, "memory/" + leaf)
        if action == "list":
            return ["drawers", "--json"], ()
        if action == "report":
            return ["report", args["period"], "--json"], ()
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
    if name == "session_ctl":
        state = _data_path(base, "memory/.session_ctl_pending.json")
        env["JARVIS_SESSION_CTL_FILE"] = str(state)
        command = [action]
        if action == "set-mode":
            command.append(args["mode"])
        return command + _options(args, ("channel", "effort")), ()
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
    if action == "send-text":
        return [action, *_options(args, ("text",))], ()
    file = _attachment_path(args["path"], base)
    return [action, *_options({**args, "path": file}, ("path", "caption"))], (file,)


def _pc_argv(action: str, args: dict, base: Path) -> list[str]:
    if action in _PC_HIGH_RISK or action in {"prepare", "confirm", "cancel-pending"}:
        _data_path(base, "memory/.pc_ctl_pending.json")
    if action in _PC_HIGH_RISK or action == "prepare":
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
    if action in {"app-open", "app-close"}:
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
    from scripts.memory_index import redact_secrets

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
    now = time.monotonic()
    for token, (expires, _) in tuple(_PENDING_APPROVALS.items()):
        if expires <= now:
            del _PENDING_APPROVALS[token]
    if code:
        if _user_confirmed(code, user_text) and _PENDING_APPROVALS.get(code, (0.0, b""))[1] == digest:
            del _PENDING_APPROVALS[code]
            return None
        return _tool_result("blocked", "请在当前消息中提供与待确认操作匹配的确认码。")
    if len(_PENDING_APPROVALS) >= 64:
        del _PENDING_APPROVALS[next(iter(_PENDING_APPROVALS))]
    token = secrets.token_hex(6).upper()
    _PENDING_APPROVALS[token] = (now + _OUTBOUND_TIMEOUT_SECONDS, digest)
    message = f"请确认{_approval_preview(name, action, args, files)}。5 分钟内回复「确认 {token}」。"
    return _tool_result("confirmation_required", message, confirmation_required=True, confirmation_code=token, pending=True)


def _process_output(name: str, action: str, process: subprocess.CompletedProcess, read_only: bool) -> dict:
    from scripts.memory_index import redact_secrets

    source = process.stdout or process.stderr or ""
    if name == "todo_manage" and process.returncode == 3 and source.strip() in {"NO_MATCH", "AMBIGUOUS"}:
        reason = "找到多条匹配待办" if source.strip() == "AMBIGUOUS" else "没有找到可修改的待办"
        return _tool_result("blocked", reason + "，请补充标题或日期。本次没有修改。")
    output = redact_secrets(source.strip())
    if len(output) > _OUTPUT_MAX_CHARS:
        output = output[:_OUTPUT_MAX_CHARS] + "\n[输出已截断]"
    data = None
    if name in {"pc_control", "session_ctl", "worker_ctl"}:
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
    if name == "pc_control" and action in _PC_HIGH_RISK | {"prepare"}:
        code = data.get("code") if data else ""
        if not isinstance(code, str) or not re.fullmatch(r"[0-9A-F]{4}", code):
            return _tool_result("error", "电脑操作没有返回有效的确认码。")
        summary = str(data.get("summary") or "")
        return _tool_result(
            "confirmation_required", f"{summary}。5 分钟内回复「确认 {code}」。",
            confirmation_required=True, confirmation_code=code, pending=True, summary=summary,
        )
    if name == "peer_send" and action in {"stage", "confirm", "cancel"}:
        marker = source.strip()
        if (
            (marker.startswith("[PEER_SEND:") and marker.endswith("]"))
            or marker in {"[PEER_CONFIRM]", "[PEER_CANCEL]"}
        ) and "\n" not in marker:
            return _tool_result("confirmation_required", marker)
        return _tool_result("error", "未能处理待发件指令。", output=output)
    return _tool_result(
        "success", "工具已执行。", output=output, returncode=process.returncode,
        tainted=read_only and (name, action) not in _TRUSTED_READ_ACTIONS,
    )


def is_read_action(name: str, action: str, args: dict) -> bool:
    return (name, action) in _READ_ACTIONS or (
        name == "pc_control" and action in {"proxy", "uu"} and args.get("value") == "status"
    )


def execute_structured_tool(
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
        started = None
        needs_confirmation = False
        try:
            base = require_plain_path(Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False))
            private_dirs = (".git", ".agents", ".codex", ".aws", "worker", "worker_sandbox")
            if (_ROOT.is_relative_to(base) and base != _ROOT) or any(base.is_relative_to(_ROOT / part) for part in private_dirs):
                raise ValueError("数据目录超出允许范围。")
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
            needs_confirmation = (name, action) in _CONFIRM_ACTIONS and (
                name != "timer_remind" or args.get("cloud") is True
            )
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
        except (OSError, RuntimeError, ValueError, ImportError):
            result = _tool_result("error", "工具无法执行，请核对参数和运行环境。")
        else:
            result = _process_output(name, action, process, read_only)
        if started is not None:
            tier = "read" if read_only else "write"
            if needs_confirmation or (name == "pc_control" and action in _PC_HIGH_RISK | {"prepare", "confirm"}):
                tier = "confirm"
            record_tool_call(base, tool=name, tier=tier, duration_ms=round((time.monotonic() - started) * 1000), ok=result["ok"])
        return result
