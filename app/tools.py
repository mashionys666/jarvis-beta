"""Jarvis 原子工具注册表（只暴露少量正交动作，不按场景堆 if-else，由大模型临场组合编排）。"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core.i18n import get_lang, normalize_lang  # noqa: E402
from core.skill_registry import BASE_LOCAL_TOOLS, get_exposed_tool_names, is_skill_lit  # noqa: E402


@dataclass(frozen=True)
class AtomicTool:
    name: str
    purpose: str
    command: str


# 正交原子动作集：数量仅随“能力种类”增长，绝不随“遇到的场景”增长
ATOMIC_TOOLS: tuple[AtomicTool, ...] = (
    AtomicTool(
        name="todo_manage",
        purpose="待办与重要邮件跟进全生命周期（新增/知道了停催/永久静默/暂缓/顺延/消掉已确认邮件），自动同步云端并推微信高亮回执",
        command='py -3 scripts/heartbeat.py [--add-todo "<内容>" [--due YYYY-MM-DD] [--tier soft|hard] | --ack "<词>" | --mute "<词>" | --snooze "<词>" YYYY-MM-DD | --defer "<词>" YYYY-MM-DD | --ack-mail "<词或all>"] --sync-change',
    ),
    AtomicTool(
        name="memory_sync",
        purpose="归档/清空夜间 Dream 待审记忆（inbox.md），或更新 vault 胶囊后推送双端并发微信回执",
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
        name="timer_remind",
        purpose="分钟级倒计时、定点闹钟与周期提醒（弥补 todo_manage 仅管按日死线的缺口），支持本机与云端 24h 准点推微信",
        command='py -3 scripts/remind_ctl.py [--add "<内容>" --at "<+25m|21:30|2026-12-12 14:00|fri@17:30|workday@09:00>" --sync | --list | --cancel "<ID或词>" --sync]',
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
        command='py -3 -m app.memory_tree [record -d <ledger|notes|ideas|自定义抽屉> "<含日期与金额的自然原话>" [--direction expense|income|note] | query "<如：前天我的账 / 本月开销 / 关键词>" [-d <抽屉>]]',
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
    "todo_manage": "Full to-do and important-mail follow-up lifecycle (add / acknowledge / mute / snooze / defer / clear confirmed mail), synced to the cloud with a highlighted push receipt",
    "memory_sync": "Archive or clear nightly Dream review items (inbox.md), or update vault capsules and push to both ends with a receipt",
    "notify_wechat": "Send the boss highlighted text, HD images or files of any format over WeChat (python-docx/openpyxl/python-pptx/fpdf2/Pillow are installed locally, and the built-in image-generator subagent can render HD images for free)",
    "feishu_doc": "Create Feishu cloud docs (auto-share and Markdown formatting), read the full text or append edits",
    "feishu_send_or_drive": "Send HD images, files or messages natively to the boss's dedicated Feishu bot chat, or archive uploads to Feishu Drive",
    "capability_scout": "Capability-gap self-iteration: when no tool can do what the boss asks, log the gap and research feasibility in the background (same topic within 30 days returns the earlier verdict)",
    "worker_ctl": "One-way absolute control over the isolated Jarvis-Worker twin (numeric status, start/restart, graceful stop or kill, pause/resume, clear queue, quota allocation, dispatch configured pipeline jobs, approve/reject tickets, push ledger; responses pass a strict anti-injection numeric whitelist)",
    "timer_remind": "Minute-level countdowns, fixed-time alarms and recurring reminders (fills the gap of todo_manage handling day-level deadlines only), local and cloud 24h on-time pushes",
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


def render_tool_schema(lang: str | None = None) -> str:
    """生成紧凑的原子工具表，供冷启动注入；外设工具仅在对应技能点亮时才出现，基础本地工具恒常在列。"""
    eff = _eff_lang(lang)
    en = eff == "en"
    exposed = get_exposed_tool_names()
    lines = ["[Available atomic tools (compose them yourself from the boss's intent)]" if en else "【可用原子工具（由你根据口语意图自主组合编排）】"]
    pruned = False
    for t in ATOMIC_TOOLS:
        if t.name not in BASE_LOCAL_TOOLS and t.name not in exposed:
            pruned = True
            continue
        purpose = PURPOSE_EN.get(t.name, t.purpose) if en else t.purpose
        command = t.command.replace("-m app.memory_tree", "app/memory_tree.py").replace("-m app.session_ctl", "app/session_ctl.py")
        command = re.sub(r"(?<=py -3 )((?:app|scripts)/[a-z_]+\.py)\b",
                         lambda match: f'"{(_ROOT / match[1]).resolve()}"', command)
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
