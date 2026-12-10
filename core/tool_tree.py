"""Deterministic tool exposure for unambiguous, first-round intents."""

from __future__ import annotations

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
            r"记[个笔一]?账|开销|支出|备忘|上次[说聊提]|历史记录|回忆|整理记忆|记住|(?:上次|之前).{0,8}(?:聊|讲|学|记|说)|"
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
            r"在不在线|是否在线|在线状态|加密握手|配对管家|管家之间|(?:发|转告|告诉|回复).{0,14}(?:管家|贾维斯|星期五)|"
            r"(?:管家|分身|星期五).{0,12}(?:传话|通信|配对|发消息|发条消息)|(?:发|转)(?:给(?:他|她|它|对方)|过去|出去)|"
            r"\b(?:peer|paired butler|another butler|other butler|handshake|is\s+.{1,40}\s+online)\b"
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
    r"长难句|怎么理解|示意图|流程图|画.{0,3}图|"
    r"\b(?:what is|how does|explain|difference between|diagram|circuit)\b", re.IGNORECASE,
)
# Switching and explicit continuation may be expressed jointly with another request.
_SESSION = re.compile(
    r"切换|切回|换回|新话题|新对话|翻篇|\b(?:switch|reset topic|new topic)\b", re.IGNORECASE,
)
_SCOPE = 4096


def prune_api_tools_for_turn(
    user_text: str, exposed_names: set[str], *, retry_round: int = 0,
) -> set[str]:
    """Preserve the full advertised set when the request has no clear scope."""
    if not user_text or not user_text.strip() or retry_round > 0 or len(user_text) > _SCOPE:
        return set(exposed_names)
    if _SESSION.search(user_text):
        return set(exposed_names)
    domains = {domain for domain, pattern in _PATTERNS.items() if pattern.search(user_text)}
    if "peer_diplomat" in domains:
        domains.add("desk_schedule")
    if not domains and _EXPLAIN.search(user_text):
        return set()
    if "channels_push" in domains:
        domains.add("workspace_media")
    if not 1 <= len(domains) <= (3 if "channels_push" in domains else 2):
        return set(exposed_names)
    return exposed_names & set().union(*(TOOL_DOMAINS[domain] for domain in domains))
