"""Owner-only conversational staging and confirmation for diplomatic mail."""

from __future__ import annotations

import asyncio
import re
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.peer_bridge import PeerRelayClient, PeerRelayError, send_diplomatic_envelope
from app.peer_inbox import close_consult, find_open_consult
from core.identity import AmbiguousPeerError, get_identity_data_dir, list_peers, resolve_peer_by_name
from core.paths import require_plain_path
from core.peer_protocol import (
    ATTACHMENT_LIMIT, ATTACHMENT_TYPES, TEXT_LIMIT, encode_attachment, make_diplomatic_envelope,
    parse_diplomatic_reply, safe_attachment_name, valid_message_id,
)
from core.triage_guard import extract_trusted_header, extract_trusted_project_paths

_CONFIRM = {"发吧", "确认发送", "发送", "send", "confirm send"}
_CANCEL = {"取消", "算了", "cancel"}
_CONSULT = re.compile(r"^(?:请)?(?:帮我)?\s*(?:让|请)\s*(?P<target>.+?)\s*(?:帮我)?(?:问问|代问|问)\s*(?P<body>.+)$")
_TEXT_DELIVERY = re.compile(r"^(?:请|帮我)?\s*(?:转发给|转交给|发送给|发给|转告)\s*(?P<target>[^:：]+)[：:]\s*(?P<body>.+)$")
_DELIVERY = re.compile(r"^(?P<body>.*?)\s*(?:转发给|转交给|发送给|发给|传给|转给)\s*(?P<target>.+?)\s*$")
_EN_DELIVERY = re.compile(r"^(?:please\s+)?send\s+(?P<body>.+?)\s+to\s+(?P<target>.+)$", re.I)
_GENERATE = re.compile(r"(?:生成|制作|做(?:个|一|份)|写(?:个|一|份)|整理|汇总|总结|绘制|绘图|画(?:个|一|张)|起草|create|generate|draft|summari[sz]e|make\b)", re.I)
_NEGATED = re.compile(r"(?:不要|别|不必|不用|不许|暂不|先不|禁止)\s*(?:发送|转交|发给|转发|传给|转给|代问)|\b(?:don't|do not|never)\s+send\b", re.I)


@dataclass
class GenerationPlan:
    peer: dict
    request: str
    prompt: str
    outbox: Path
    suffixes: frozenset[str]
    relay_url: str


def _target_name(query: str) -> str:
    return re.sub(r"^(?:他|她|对方)的\s*", "", query.strip(" .。!?！？"))


def _intent(header: str) -> tuple[str, str, str, bool] | None:
    if _NEGATED.search(header):
        return None
    if match := _CONSULT.fullmatch(header):
        return "CONSULT", _target_name(match["target"]), match["body"].strip(), False
    if match := _TEXT_DELIVERY.fullmatch(header):
        return "DELIVER", _target_name(match["target"]), match["body"].strip(), False
    if match := _DELIVERY.fullmatch(header) or _EN_DELIVERY.fullmatch(header):
        text = match["body"].strip(" ，,。；;")
        return "DELIVER", _target_name(match["target"]), text, bool(_GENERATE.search(text))
    return None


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
    lines = [f"📤 待发件 · 收件管家：{peer['agent_name']}（{peer['short_id']}）"]
    if attachment:
        lines.append(f"附件：{attachment['filename']}")
    if text:
        preview = text[:440] + ("…" if len(text) > 440 else "")
        lines.append(f"{'代问' if kind == 'CONSULT' else '正文'}：{preview}")
    lines.append("请回「发吧」发出，或回「取消」。")
    return "\n".join(lines)


def _generation_plan(peer: dict, text: str, data_dir: Path, relay_url: str) -> GenerationPlan:
    outbox = require_plain_path(data_dir / "workspace" / "outbox" / uuid.uuid4().hex)
    outbox.mkdir(mode=0o700, parents=True)
    lower = text.lower()
    suffixes = {suffix for suffix in ATTACHMENT_TYPES if re.search(rf"(?<![a-z]){suffix[1:]}(?![a-z])", lower)}
    if re.search(r"图片|插图|绘图|image|illustration", lower) and not suffixes:
        suffixes.update({".png", ".jpg", ".jpeg", ".webp"})
    prompt = (f"{text}\n\n本轮只制作用户要求的交付物。请将生成的文件写入此目录：{outbox.as_posix()}。"
              "只写所需交付物，完成后告诉用户文件名。所有发送操作由桌面确认流程处理。")
    return GenerationPlan(peer, text, prompt, outbox, frozenset(suffixes), relay_url)


def finish_generation(session, plan: GenerationPlan, output: str, *, data_dir=None) -> str:
    candidates = [path for path in plan.outbox.iterdir() if path.suffix.lower() in (plan.suffixes or ATTACHMENT_TYPES.keys())]
    try:
        if len(candidates) == 1:
            return _stage(session, plan.peer, "DELIVER", "", data_dir=data_dir, relay_url=plan.relay_url, file_path=candidates[0])
        if not candidates and not plan.suffixes and output.strip():
            return _stage(session, plan.peer, "DELIVER", output.strip()[:TEXT_LIMIT], data_dir=data_dir, relay_url=plan.relay_url)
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
    command = header.strip(" .。!！").casefold()
    pending = getattr(session, "pending_diplomat", None)
    if pending and command in _CANCEL:
        session.pending_diplomat = None
        return "待发件已取消。"
    if pending and command in _CONFIRM:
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
    kind, query, text, generate = intent
    if not query:
        return None
    try:
        peer = resolve_peer_by_name(query, data_dir=data_dir)
    except AmbiguousPeerError as exc:
        candidates = "、".join(f"{peer['agent_name']}（{peer['short_id']}）" for peer in exc.peers)
        return f"有多位管家符合此称呼，请用身份短号指定：{candidates}。"
    if peer is None:
        return "没有找到这位管家。请在总览舱「身份与互联」使用六位配对码互加。"
    try:
        relay_url = PeerRelayClient(data_dir=data_dir).url
        paths = attachments or [Path(path) for path in extract_trusted_project_paths(prompt)]
        if len(paths) > 1:
            return "每次可转交一份附件。请选一份或压缩成 ZIP。"
        if generate and not paths:
            return _generation_plan(peer, text, get_identity_data_dir(data_dir), relay_url)
        if not paths and (not text or re.fullmatch(r"(?:把|将)?(?:这|该|那)(?:张|个|份|些)?(?:图(?:片)?|文件|附件|资料)?", text)):
            return "请附上要转交的文件，或直接说要转达的正文。"
        body = text if not paths or kind == "CONSULT" or _TEXT_DELIVERY.fullmatch(header) else ""
        return _stage(session, peer, kind, body, data_dir=data_dir, relay_url=relay_url, file_path=paths[0] if paths else None)
    except (OSError, ValueError, PeerRelayError) as exc:
        return f"暂未备好待发件：{exc}"
