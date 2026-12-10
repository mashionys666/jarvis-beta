"""Owner-only conversational staging and confirmation for diplomatic mail."""

from __future__ import annotations

import asyncio
import json
import re
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.peer_bridge import PeerRelayClient, PeerRelayError, send_diplomatic_envelope
from app.peer_inbox import close_consult, find_open_consult
from core.identity import (
    AmbiguousPeerError, get_agent_profile, get_identity_data_dir, list_peers, peer_name_aliases, resolve_peer_by_name,
)
from core.paths import require_plain_path
from core.peer_protocol import (
    ATTACHMENT_LIMIT, ATTACHMENT_TYPES, TEXT_LIMIT, encode_attachment, make_diplomatic_envelope,
    parse_diplomatic_reply, safe_attachment_name, valid_message_id,
)
from core.triage_guard import extract_trusted_header, extract_trusted_project_paths

_CONFIRM = {"发吧", "确认发送", "发送", "send", "confirm send"}
_CANCEL = {"取消", "算了", "cancel"}
_CONFIRM_RE = re.compile(
    r"^(?:发(?:吧|送|出去(?:吧)?|出(?:吧)?|过去(?:吧)?|给(?:他|她|它|对方)(?:吧)?)?"
    r"|转给(?:他|她|它|对方)(?:吧)?"
    r"|确认(?:发送)?|确定(?:发送)?|立即发送|马上发(?:吧|送)?"
    r"|(?:好(?:的)?|行|可以|没问题|嗯|ok|yes)[，,\s]*(?:发(?:吧|送|出去|过去|给(?:他|她|它|对方))?|确认(?:发送)?)"
    r"|send(?:\s+it|\s+now)?|confirm(?:\s+send)?)$",
    re.I,
)
_CANCEL_RE = re.compile(
    r"^(?:取消(?:发送)?|算了|不发了?|别发了?|不用发了?|先不发了?|撤回|作废|cancel|abort|don't\s+send)$",
    re.I,
)
_PRONOUN_TARGET_RE = re.compile(r"^(?:他|她|它|对方|那位管家|这位管家|这个管家|him|her|it|them)$", re.I)
_CONSULT = re.compile(r"^(?:请)?(?:帮我)?\s*(?:让|请)\s*(?P<target>.+?)\s*(?:帮我)?(?:问问|代问|问)\s*(?P<body>.+)$")
_TEXT_DELIVERY = re.compile(r"^(?:请|帮我)?\s*(?:转发给|转交给|发送给|发给|转告)\s*(?P<target>[^:：]+)[：:]\s*(?P<body>.+)$")
_GIVE_MSG_DELIVERY = re.compile(
    r"^(?:请)?(?:帮我)?\s*(?:给|向|跟|对)\s*(?P<target>.+?)\s*"
    r"(?:发(?:一?[条个份段])?(?:消息|信息|微信|信|话)|带(?:一?[句个段])?话|留(?:一?[句个条])?(?:言|话)|说(?:一?声|一?下)|讲(?:一?声|一?下))"
    r"\s*(?:[，,。；;：:\s]+)?(?:(?:就|直|便)?说(?:一声)?[，,：:\s]*)?(?P<body>.+)$"
)
_TELL_DELIVERY = re.compile(
    r"^(?:请)?(?:帮我)?\s*(?:转告|告诉|通知)\s*(?P<target>.+?)\s*(?:一声|一下)?"
    r"(?:[，,：:\s]+(?:(?:就|直)?说[，,：:\s]*)?|(?:说[，,：:\s]*))(?P<body>.+)$"
)
_DELIVERY = re.compile(r"^(?P<body>.*?)\s*(?:转发给|转交给|发送给|发给|传给|转给)\s*(?P<target>.+?)\s*$")
_EN_DELIVERY = re.compile(r"^(?:please\s+)?send\s+(?P<body>.+?)\s+to\s+(?P<target>.+)$", re.I)
_GENERATE = re.compile(r"(?:生成|制作|做(?:个|一|份)|写(?:个|一|份)|整理|汇总|总结|绘制|绘图|画(?:个|一|张)|起草|create|generate|draft|summari[sz]e|make\b)", re.I)
_NEGATED = re.compile(r"(?:不要|别|不必|不用|不许|暂不|先不|禁止)\s*(?:发送|转交|发给|转发|传给|转给|代问)|\b(?:don't|do not|never)\s+send\b", re.I)

_PURPOSE = re.compile(r"^(?:(?:然后|再|并|顺便)\s*)?(?:(?:让|叫|请|找|麻烦)(?:他|她|它|对方)|(?:请)?帮我)")
_RECENT_PAIR = re.compile(r"从.{1,15}到你的回复")
_RECENT_TWO = re.compile(r"这两条|上面两条|刚才的对话")
_RECENT_ONE = re.compile(r"上一条|刚才那条")
_RECENT_MEDIA = re.compile(
    r"(?:(?:把|将)\s*)?(?:上面|刚才|上一条|刚刚|这|那|该)(?:一)?(?:张|个|份|幅)?\s*(?P<kind>截图|截屏|图片?|照片|文件|附件|文档|表格|报告)"
    r"|(?:this|that|the\s+(?:above|last|previous))\s+(?P<en_kind>screenshot|screen\s*shot|image|photo|picture|file|attachment|document)",
    re.I,
)
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
_PROPOSAL_PREFIX = "[PEER_SEND:"


@dataclass
class GenerationPlan:
    peer: dict
    request: str
    prompt: str
    outbox: Path
    suffixes: frozenset[str]
    relay_url: str
    delivery_purpose: str = ""


def _target_name(query: str) -> str:
    return re.sub(r"^(?:他|她|对方)的\s*", "", query.strip(" .。!?！？"))


def _intent(header: str) -> tuple[str, str, str, bool, bool] | None:
    if _NEGATED.search(header):
        return None
    if match := _CONSULT.fullmatch(header):
        return "CONSULT", _target_name(match["target"]), match["body"].strip(), False, False
    if match := _TEXT_DELIVERY.fullmatch(header):
        return "DELIVER", _target_name(match["target"]), match["body"].strip(), False, False
    if match := (_GIVE_MSG_DELIVERY.fullmatch(header) or _TELL_DELIVERY.fullmatch(header)):
        body = match["body"].strip(" ，,。；;")
        if body:
            return "DELIVER", _target_name(match["target"]), body, bool(_GENERATE.search(body)), True
    if match := _DELIVERY.fullmatch(header) or _EN_DELIVERY.fullmatch(header):
        text = match["body"].strip(" ，,。；;")
        return "DELIVER", _target_name(match["target"]), text, bool(_GENERATE.search(text)), False
    return None


def _match_known_peer_prefix(raw_target: str, *, data_dir=None) -> tuple[dict | None, str]:
    aliases = {alias for peer in list_peers(data_dir) for alias in (*peer_name_aliases(peer), peer.get("short_id", "")) if alias}
    raw_target = raw_target.strip()
    for alias in sorted(aliases, key=len, reverse=True):
        match = re.match(re.escape(alias), raw_target, re.I)
        if not match:
            continue
        purpose = raw_target[match.end():].lstrip(" ，,。；;：:\t")
        if not purpose:
            break
        if _PURPOSE.match(purpose):
            return _require_peer(match[0], data_dir=data_dir), purpose
    return None, ""


def _require_peer(target: str, *, data_dir=None) -> dict:
    try:
        peer = resolve_peer_by_name(target, data_dir=data_dir)
    except AmbiguousPeerError as exc:
        candidates = "、".join(f"{peer['agent_name']}（{peer['short_id']}）" for peer in exc.peers)
        raise ValueError(f"有多位管家符合此称呼，请用身份短号指定：{candidates}。") from exc
    if peer is None:
        raise ValueError("没有找到这位管家。请在后台「身份与互联」使用六位配对码互加。")
    return peer


def _is_self_target(query: str, *, data_dir=None) -> bool:
    cleaned = re.sub(r"^[\s.。!?！？，,；;：:]+|[\s.。!?！？，,；;：:]+$", "", query)
    try:
        if resolve_peer_by_name(cleaned, data_dir=data_dir) or _match_known_peer_prefix(cleaned, data_dir=data_dir)[0]:
            return False
    except AmbiguousPeerError:
        return False

    if re.fullmatch(
        r"(?:我(?:自己|本人|们)?|本人|自己|俺|咱(?:们)?|你(?:自己)?|您)"
        r"(?:的?\s*(?:微信|企微|手机|电脑|桌面|邮箱|邮件|飞书|钉钉|窗口|这[边里])"
        r"|(?:来|去)?\s*(?:看看|看一?下|看下|瞧瞧|瞅瞅|参考|学习|研究|保存|留存|收藏|备用|确认|核对|审阅)(?:一?下)?)?"
        r"[呀啊吧呢嘛哦噢~～]*", cleaned, re.I,
    ) or re.fullmatch(
        r"(?:微信|企微|手机|邮箱|飞书|这里|这边|当前(?:窗口|对话|聊天)|聊天框|屏幕上?)[上里内中]?[呀啊吧呢嘛]*",
        cleaned, re.I,
    ) or re.fullmatch(
        r"(?:me|myself|us|you|yourself|here|this\s+chat|my\s+(?:wechat|wecom|phone|email|pc|desktop|screen|inbox))"
        r"(?:\s+(?:please|now|for\s+review|to\s+see|to\s+check))?", cleaned, re.I,
    ):
        return True
    profile = get_agent_profile(data_dir)
    local_names = {str(profile.get(field) or "").strip().casefold() for field in ("owner_title", "agent_name")}
    return cleaned.casefold() in local_names - {""}


def _resolve_recent_attachment(session, text: str) -> tuple[Path | None, str]:
    match = _RECENT_MEDIA.search(text)
    if not match:
        return None, text
    now = time.monotonic()
    recent = [p for ts, p in (getattr(session, "recent_attachments", None) or ())
              if now - ts <= 600 and isinstance(p, Path) and p.is_file()]
    if not recent:
        return None, text
    kind = (match.group("kind") or match.group("en_kind") or "").lower()
    chosen = recent[-1]
    if any(word in kind for word in ("图", "照片", "屏", "shot", "image", "photo", "picture")):
        chosen = next((p for p in reversed(recent) if p.suffix.lower() in _IMAGE_SUFFIXES), chosen)
    cleaned = (text[:match.start()] + text[match.end():]).strip(" ，,。；;：:\t")
    return chosen, cleaned


def _recent_delivery(session, text: str, purpose: str) -> str | None:
    if _RECENT_PAIR.search(text) or _RECENT_ONE.search(text):
        turn_count = 1
    elif _RECENT_TWO.search(text):
        turn_count = 2
    else:
        return None
    turns = (getattr(session, "recent_dialogue", None) or ())[-turn_count:]
    if not turns:
        raise ValueError("当前会话没有可转发的近期对话。")
    lead = f"处理要求：{purpose}\n\n" if purpose else ""
    dialogue = "\n\n".join(f"用户：{user}\n助手：{assistant}" for user, assistant in turns)
    return lead + dialogue[:TEXT_LIMIT - len(lead)]


def _file_attachment(path: Path) -> dict:
    path = require_plain_path(path)
    safe_attachment_name(path.name)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= ATTACHMENT_LIMIT:
        raise ValueError("附件须为不超过 25 MiB 的普通文件。")
    with path.open("rb") as handle:
        return encode_attachment(path.name, handle.read(ATTACHMENT_LIMIT + 1))


def _stage(session, peer: dict, kind: str, text: str, *, data_dir, relay_url: str, file_path: Path | None = None) -> str:
    attachment = _file_attachment(file_path) if file_path is not None else None
    envelope = make_diplomatic_envelope(peer["instance_id"], kind, text, attachment=attachment, data_dir=data_dir)
    session.pending_diplomat = dict(peer=peer, kind=kind, text=text, file_path=file_path, envelope=envelope, relay_url=relay_url,
                                    expires=time.monotonic() + 600)
    session.last_diplomat_peer = (time.monotonic(), peer)
    lines = [f"📤 待发件 · 收件管家：{peer['agent_name']}（{peer['short_id']}）"]
    if attachment:
        lines.append(f"附件：{attachment['filename']}")
    if text:
        preview = text[:440] + ("…" if len(text) > 440 else "")
        lines.append(f"{'代问' if kind == 'CONSULT' else '正文'}：{preview}")
    lines.append("请回「发吧」发出，或回「取消」。")
    return "\n".join(lines)


def _validate_peer_text(text: str) -> None:
    if not isinstance(text, str) or not text.strip() or len(text) > TEXT_LIMIT:
        raise ValueError(f"请输入 1 至 {TEXT_LIMIT} 个字符的待发正文。")


def stage_peer_delivery(session, target: str, text: str, *, data_dir=None) -> str:
    try:
        _validate_peer_text(text)
        peer = _require_peer(target, data_dir=data_dir)
        relay_url = PeerRelayClient(data_dir=data_dir).url
        return _stage(session, peer, "DELIVER", text, data_dir=data_dir, relay_url=relay_url)
    except (OSError, ValueError, PeerRelayError) as exc:
        return f"暂未备好待发件：{exc}"


def build_peer_tool_proposal(target: str, text: str, *, data_dir=None) -> str:
    _validate_peer_text(text)
    peer = _require_peer(target, data_dir=data_dir)
    payload = json.dumps({"target": peer["short_id"], "text": text}, ensure_ascii=False, separators=(",", ":"))
    return f"{_PROPOSAL_PREFIX}{payload}]"


_FOOTER_SIG_RE = re.compile(r"^(?:——|--|—)\s*\S.*$")
_INLINE_PROPOSAL_RE = re.compile(r"\[PEER_SEND:(\{[^\r\n]*?\})\]")


def finish_peer_tool_proposal(session, output: str, *, data_dir=None) -> str | None:
    if _PROPOSAL_PREFIX not in output:
        return None
    non_empty = [ln.strip() for ln in output.splitlines() if ln.strip()]
    while non_empty and _FOOTER_SIG_RE.match(non_empty[-1]):
        non_empty.pop()
    marker = ""
    if non_empty and non_empty[-1].startswith(_PROPOSAL_PREFIX) and non_empty[-1].endswith("]"):
        marker = non_empty[-1]
    else:
        for ln in reversed(non_empty):
            if ln.startswith(_PROPOSAL_PREFIX) and ln.endswith("]"):
                marker = ln
                break
        if not marker:
            if m := _INLINE_PROPOSAL_RE.search(output):
                marker = m.group(0)
    if not marker or len(marker) > 6 * TEXT_LIMIT + 512:
        return None
    try:
        proposal = json.loads(marker[len(_PROPOSAL_PREFIX):-1])
    except (ValueError, RecursionError):
        proposal = None
    if (not isinstance(proposal, dict) or proposal.keys() != {"target", "text"}
            or not isinstance(proposal["target"], str) or not 0 < len(proposal["target"]) <= 64):
        return "待发件格式无效，请重新指定联系人和正文。"
    return stage_peer_delivery(session, proposal["target"], proposal["text"], data_dir=data_dir)


def _resolve_pronoun_peer(session, *, data_dir=None) -> dict | None:
    turns = (getattr(session, "recent_dialogue", None) or ())[-2:]
    if turns:
        recent_blob = "\n".join(f"{u}\n{a}" for u, a in turns).casefold()
        matched: list[dict] = []
        for peer in list_peers(data_dir):
            aliases = {a.casefold() for a in (*peer_name_aliases(peer), peer.get("short_id", "")) if a and len(a.strip()) >= 2}
            if any(alias in recent_blob for alias in aliases):
                matched.append(peer)
        if len(matched) == 1:
            return matched[0]
    last_info = getattr(session, "last_diplomat_peer", None)
    if isinstance(last_info, tuple) and len(last_info) == 2 and (time.monotonic() - float(last_info[0])) <= 600:
        cand = last_info[1]
        if isinstance(cand, dict) and cand.get("instance_id"):
            return resolve_peer_by_name(cand["instance_id"], data_dir=data_dir)
    return None


def _generation_plan(peer: dict, text: str, data_dir: Path, relay_url: str, *, purpose: str = "") -> GenerationPlan:
    outbox = require_plain_path(data_dir / "workspace" / "outbox" / uuid.uuid4().hex)
    outbox.mkdir(mode=0o700, parents=True)
    lower = text.lower()
    suffixes = {suffix for suffix in ATTACHMENT_TYPES if re.search(rf"(?<![a-z]){suffix[1:]}(?![a-z])", lower)}
    if re.search(r"图片|插图|绘图|image|illustration", lower) and not suffixes:
        suffixes.update({".png", ".jpg", ".jpeg", ".webp"})
    prompt = (f"{text}\n\n本轮只制作用户要求的交付物。请将生成的文件写入此目录：{outbox.as_posix()}。"
              "只写所需交付物，完成后告诉用户文件名。所有发送操作由桌面确认流程处理。")
    return GenerationPlan(peer, text, prompt, outbox, frozenset(suffixes), relay_url, purpose)


def finish_generation(session, plan: GenerationPlan, output: str, *, data_dir=None) -> str:
    candidates = [path for path in plan.outbox.iterdir() if path.suffix.lower() in (plan.suffixes or ATTACHMENT_TYPES.keys())]
    try:
        lead = f"处理要求：{plan.delivery_purpose}" if plan.delivery_purpose else ""
        if len(candidates) == 1:
            return _stage(session, plan.peer, "DELIVER", lead, data_dir=data_dir, relay_url=plan.relay_url, file_path=candidates[0])
        if not candidates and not plan.suffixes and output.strip():
            text = "\n\n".join(filter(None, (lead, output.strip())))[:TEXT_LIMIT]
            return _stage(session, plan.peer, "DELIVER", text, data_dir=data_dir, relay_url=plan.relay_url)
    except (OSError, ValueError) as exc:
        return f"交付物暂未加入待发件：{exc}"
    return f"{output}\n请选定一份生成的附件再加入待发件。".strip()


def _send_consult_reply(peer_id: str, reply_to: str, text: str, *, data_dir, relay_url=None, msg_id=None) -> dict:
    envelope = make_diplomatic_envelope(peer_id, "CONSULT_REPLY", text, reply_to=reply_to, msg_id=msg_id, data_dir=data_dir)
    result = send_diplomatic_envelope(envelope, data_dir=data_dir, relay_url=relay_url)
    close_consult(reply_to, data_dir=data_dir)
    return result


def reply_from_owner_task(task: dict, *, data_dir, relay_url: str) -> None:
    text = task["text"].strip()
    peer = next((row for row in list_peers(data_dir) if row["instance_id"] == task.get("peer_instance_id")), None)
    reply_to = task.get("reply_to")
    if text and peer and valid_message_id(reply_to):
        try:
            _send_consult_reply(peer["instance_id"], reply_to, text, data_dir=data_dir,
                                relay_url=relay_url, msg_id=task["task_id"])
        except PeerRelayError as exc:
            if exc.status != 409:
                raise
            close_consult(reply_to, data_dir=data_dir)


async def handle_diplomatic_turn(session, prompt: str, attachments: list[Path] | None = None, *, data_dir=None) -> str | GenerationPlan | None:
    header = extract_trusted_header(prompt)
    command = header.strip(" .。!！?？~～").casefold()
    pending = getattr(session, "pending_diplomat", None)
    if pending and (command in _CANCEL or _CANCEL_RE.fullmatch(command)):
        session.pending_diplomat = None
        return "待发件已取消。"
    if pending and (command in _CONFIRM or _CONFIRM_RE.fullmatch(command)):
        if pending["expires"] < time.monotonic():
            session.pending_diplomat = None
            return "待发件已过期，请重新发起。"
        peer = pending["peer"]
        current = resolve_peer_by_name(peer["instance_id"], data_dir=data_dir)
        if current is None or current["pubkey_hex"] != peer["pubkey_hex"]:
            session.pending_diplomat = None
            return "收件管家已移除，请重新配对。"
        try:
            client = PeerRelayClient(data_dir=data_dir)
            if client.url != pending["relay_url"]:
                session.pending_diplomat = None
                return "中继地址已变更，请重新预览待发件。"
            result = await asyncio.to_thread(send_diplomatic_envelope, pending["envelope"], data_dir=data_dir, relay_url=client.url)
        except PeerRelayError as exc:
            return f"待发件仍保留，发送未确认：{exc}"
        session.pending_diplomat = None
        destination = f"「{peer['agent_name']} · {peer['short_id']}」"
        if result.get("wecom_delivered") is True:
            return f"已通过加密专线发往{destination}。对方微信已送达，桌面端上线后同步。"
        return f"已通过加密专线发往{destination}的桌面收件箱。"

    if reply := parse_diplomatic_reply(header):
        try:
            consult = find_open_consult(reply[0], data_dir=data_dir)
            if not consult:
                return "当前没有匹配的待回复代问。"
            await asyncio.to_thread(_send_consult_reply, consult["from_id"], consult["msg_id"], reply[1], data_dir=data_dir)
        except PeerRelayError as exc:
            if exc.status == 409:
                close_consult(consult["msg_id"], data_dir=data_dir)
                return "这条代问已结案。"
            return f"回信未送达：{exc}"
        except ValueError as exc:
            return f"回信未送达：{exc}"
        return f"已向「{consult['from_name']} · {consult['from_id'][-7:]}」转达回信。"

    intent = _intent(header)
    if intent is None:
        return None
    kind, query, text, generate, soft_target = intent
    if not query:
        return None
    try:
        if _is_self_target(query, data_dir=data_dir):
            return None
        if _PRONOUN_TARGET_RE.fullmatch(query):
            peer = _resolve_pronoun_peer(session, data_dir=data_dir)
            if peer is None:
                return "请指明要发给哪位已配对管家（例如：发给星期五）。"
            purpose = ""
        else:
            peer, purpose = _match_known_peer_prefix(query, data_dir=data_dir) if kind == "DELIVER" else (None, "")
            if peer is None:
                try:
                    peer = _require_peer(query, data_dir=data_dir)
                except ValueError:
                    if soft_target and "管家" not in query:
                        return None
                    raise
    except (OSError, ValueError) as exc:
        return str(exc)
    try:
        paths = attachments or [Path(path) for path in extract_trusted_project_paths(prompt)]
        recalled_path = None
        if kind == "DELIVER" and not paths:
            recalled_path, text = _resolve_recent_attachment(session, text)
            if recalled_path is not None:
                paths = [recalled_path]
        recent = _recent_delivery(session, text, purpose) if kind == "DELIVER" and recalled_path is None else None
        relay_url = PeerRelayClient(data_dir=data_dir).url
        if len(paths) > 1:
            return "每次可转交一份附件。请选一份或压缩成 ZIP。"
        if generate and recent is None and not paths:
            return _generation_plan(peer, text, get_identity_data_dir(data_dir), relay_url, purpose=purpose)
        if recent is not None:
            text = recent
        elif purpose:
            text = f"处理要求：{purpose}\n\n{text}".strip()
        if not paths and (not text or re.fullmatch(r"(?:把|将)?(?:这|该|那)(?:张|个|份|些)?(?:图(?:片)?|文件|附件|资料)?", text)):
            return "请附上要转交的文件，或直接说要转达的正文。"
        body = text if not paths or kind == "CONSULT" or purpose or soft_target or recent is not None or _TEXT_DELIVERY.fullmatch(header) else ""
        return _stage(session, peer, kind, body, data_dir=data_dir, relay_url=relay_url, file_path=paths[0] if paths else None)
    except (OSError, ValueError, PeerRelayError) as exc:
        return f"暂未备好待发件：{exc}"
