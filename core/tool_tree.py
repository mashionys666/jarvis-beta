"""Deterministic tool exposure for unambiguous, first-round intents."""

from __future__ import annotations

from collections.abc import Iterable
import re

TOOL_DOMAINS = {
    "desk_schedule": frozenset({"todo_manage", "timer_remind", "plan_schedule", "special_dates"}),
    "memory_vault": frozenset({"memory_drawer", "memory_recall", "memory_sync"}),
    "workspace_media": frozenset({"local_workspace", "media_craft"}),
    "channels_push": frozenset({"notify_wechat", "feishu_doc", "feishu_send_or_drive"}),
    "peer_diplomat": frozenset({"peer_send", "peer_ping"}),
    "system_worker": frozenset({"pc_control", "worker_ctl", "theme_customize", "persona_customize", "cloud_standby_ctl"}),
    "evolve_scout": frozenset({"capability_scout", "skill_forge"}),
}

_PATTERNS = {
    domain: re.compile(pattern, re.IGNORECASE)
    for domain, pattern in {
        "desk_schedule": (
            r"待办|闹钟|提醒|顺延|计时|定时|计划|倒计时|排程|每天|每周|工作日|"
            r"生日|纪念日|忌日|节日|阴历|农历|阳历|过节|母亲节|父亲节|情人节|七夕|中秋|春节|除夕|"
            r"\b(?:birthday|anniversary|holiday|lunar|festival)\b|"
            r"\b(?:to-?do|remind(?:er)?|alarm|timer|schedule|daily|weekly|defer|plan)s?\b"
        ),
        "memory_vault": (
            r"记[个笔一]?账|记一笔|账本|收支|开销|支出|进账|收入|报销|退款|分摊|垫付|花了|[0-9](?:块|元)|备忘|上次[说聊提]|历史记录|回忆|整理记忆|记住|(?:上次|之前).{0,8}(?:聊|讲|学|记|说)|"
            r"\b(?:memo|expense|ledger|remember|recall|history|memory)\b"
        ),
        "workspace_media": (
            r"文档|文件|目录|文件夹|工作区|写[个一篇份]|生成|制作|做[个一段]|导出|保存|动画|动图|音频|语音|配音|朗读|铃声|旋律|"
            r"\b(?:txt|md|pdf|docx?|xlsx?|pptx?|csv|gif|mp4|wav|mp3|file|document|animation|audio|speech|tts)\b"
        ),
        "channels_push": (
            r"微信|企业微信|企微|飞书|云盘|推送|发给?我|甩给?我|传给?我|发过来|传过来|附件|"
            r"\b(?:send\s+(?:it\s+)?to\s+me|send\s+me)\b|"
            r"\b(?:wechat|wecom|weixin|feishu|lark|push notification)\b"
        ),
        "peer_diplomat": (
            r"在不在线|是否在线|在线状态|加密握手|配对管家|管家之间|待发件|当前会话待发管家草稿|"
            r"(?:给|向|对|跟|和|找|让|替|帮我给)\s*[^\s，,。！？:：]{1,16}?\s*(?:发(?:一?[条个份段句])?(?:消息|信息|信|话)|传(?:个|句)?话|带(?:个|句)?话|转告|转达|说一声)|"
            r"(?:发|转告|告诉|回复|转发|转交|传给|发给).{0,16}(?:管家|秘书|助理|分身)|"
            r"(?:管家|秘书|助理|分身).{0,14}(?:传话|通信|配对|发消息|发条消息|发个消息|在线)|"
            r"(?:发|转)(?:给(?:他|她|它|对方)|过去|出去)|(?:^|[，,。\s])(?:发吧|确认发(?:送|出)?|取消发(?:送)?)(?:$|[，,。！!\s])|"
            r"\b(?:peer|paired\s+(?:butler|assistant|secretary)|(?:another|other)\s+(?:butler|assistant|secretary)|handshake|is\s+.{1,40}\s+online|confirm\s+send)\b"
        ),
        "system_worker": (
            r"截图|截屏|剪贴板|关机|重启|锁屏|音量|进程|工单|工作分身|"
            r"性格|主动建议|少给建议|更直接|\b(?:persona|personality)\b|主题|配色|色系|皮肤|#[a-f0-9]{6}\b|"
            r"云端.{0,10}(?:模型|大脑|顶班)|(?:切|换).{0,8}云端|\bcloud\s+(?:model|brain|standby)\b|"
            r"\b(?:screenshot|clipboard|shutdown|reboot|volume|worker|theme|colou?r scheme)\b"
        ),
        "evolve_scout": (
            r"能力缺口|自迭代|自演进|工作流|锻造技能|新技能|寻找技能|"
            r"\b(?:skill forge|capability gap|workflow|self-evolution)\b"
        ),
    }.items()
}
_EXPLAIN = re.compile(
    r"原理|是什么|什么是|为什么|(?:有|哪)(?:什么|些)?类型|区别|对比|怎么工作|讲讲|教我|"
    r"解释|介绍|了解|教程|流程|步骤|怎么(?:注册|使用|安装|配置|写|学|用)|"
    r"长难句|怎么理解|示意图|流程图|画.{0,3}图|"
    r"\b(?:what is|how does|explain|difference between|diagram|circuit|walkthrough|tutorial|guide)\b",
    re.IGNORECASE,
)
# Switching and explicit continuation may be expressed jointly with another request.
_SESSION = re.compile(
    r"切换|切回|换回|新话题|新对话|翻篇|\b(?:switch|reset topic|new topic)\b", re.IGNORECASE,
)
_SCOPE = 4096


def prune_api_tools_for_turn(
    user_text: str, exposed_names: set[str], *, retry_round: int = 0, peer_names: Iterable[str] = (),
) -> set[str]:
    """Legacy view for callers that only need to distinguish no-tool explanations."""
    hints = prefetch_for_turn(user_text, peer_names=peer_names)
    return set(exposed_names) if hints is None or retry_round else exposed_names & hints


def prefetch_for_turn(user_text: str, *, peer_names: Iterable[str] = ()) -> set[str] | None:
    """Optional hints, never a permission grant. None = unknown, empty = text only."""
    if not user_text or not user_text.strip() or len(user_text) > _SCOPE:
        return None
    if _SESSION.search(user_text):
        return None
    domains = {domain for domain, pattern in _PATTERNS.items() if pattern.search(user_text)}
    if "peer_diplomat" not in domains and peer_names:
        low_text = user_text.casefold()
        compact_text = low_text.replace(".", "")
        for alias in peer_names:
            norm = str(alias or "").strip().casefold()
            if len(norm) >= 2 and (norm in low_text or norm.replace(".", "") in compact_text):
                domains.add("peer_diplomat")
                break
    if "peer_diplomat" in domains:
        domains.add("desk_schedule")
    if not domains and _EXPLAIN.search(user_text):
        return set()
    if "channels_push" in domains:
        domains.add("workspace_media")
    if not 1 <= len(domains) <= (3 if "channels_push" in domains else 2):
        # Keep the paired destination available even when combining many domains.
        return set(TOOL_DOMAINS["peer_diplomat"]) if "peer_diplomat" in domains else None
    return set().union(*(TOOL_DOMAINS[domain] for domain in domains))
