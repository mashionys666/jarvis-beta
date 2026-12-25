"""Owner-only conversational staging and confirmation for diplomatic mail."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.peer_bridge import PeerRelayClient, PeerRelayError, send_diplomatic_envelope
from app.peer_inbox import close_consult, find_open_consult
from core.identity import (
    AmbiguousPeerError, get_identity_data_dir, get_owner_title, list_peer_target_aliases, list_peers,
    name_key, peer_disambiguation, persona_aliases, resolve_peer_by_name, self_names,
)
from core.paths import require_plain_path
from core.peer_protocol import (
    ATTACHMENT_LIMIT, ATTACHMENT_TYPES, TEXT_LIMIT, encode_attachment, make_diplomatic_envelope,
    parse_diplomatic_reply, safe_attachment_name, valid_message_id,
)
from core.triage_guard import extract_trusted_header, extract_trusted_project_paths

_CONFIRM = {"发吧", "确认发送", "发送", "send", "confirm send"}
_CANCEL = {"取消", "算了", "cancel"}
_PRONOUN_QUERY = frozenset({"他", "她", "它", "对方", "him", "her", "it", "them"})
_CONSULT = re.compile(r"^(?:请)?(?:帮我)?\s*(?:让|请)\s*(?P<target>.+?)\s*(?:帮我)?(?:问问|代问|问)\s*(?P<body>.+)$")
_TEXT_DELIVERY = re.compile(r"^(?:请|帮我)?\s*(?:转发给|转交给|发送给|发给|转告)\s*(?P<target>[^:：]+)[：:]\s*(?P<body>.+)$")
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


def _is_image_path(path: Path, display_name: str | None = None) -> bool:
    return path.suffix.lower() in _IMAGE_SUFFIXES or (
        bool(display_name) and Path(display_name).suffix.lower() in _IMAGE_SUFFIXES
    )


def _is_pronoun_target(query: str) -> bool:
    cleaned = query.strip(" .。!?！？").casefold()
    if not cleaned:
        return True
    if cleaned in _PRONOUN_QUERY:
        return True
    stripped = cleaned.rstrip("吧呀啊哦呢嘛~～")
    if stripped in _PRONOUN_QUERY:
        return True
    for pron in _PRONOUN_QUERY:
        if len(pron) == 1 and cleaned.startswith(pron) and len(cleaned) > 1 and cleaned[1] in "，,。；;：: 吧呀啊哦呢嘛":
            return True
        if len(pron) > 1 and cleaned.startswith(pron) and (len(cleaned) == len(pron) or cleaned[len(pron)] in " ,.;:，。；："):
            return True
    return False


def _revoke_pending_confirmation(session) -> None:
    """Revoke short-confirmation eligibility for any previous diplomatic preview."""
    seq = int(getattr(session, "diplomat_preview_seq", 0) or 0) + 1
    session.diplomat_preview_seq = seq
    session.active_diplomat_preview_id = None
    session.pending_diplomat = None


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


def _match_known_peer_prefix(raw_target: str, *, data_dir=None) -> tuple[dict | None, str]:
    aliases = {name_key(alias) for alias in list_peer_target_aliases(data_dir)}
    aliases.update(name_key(alias) for name in self_names(data_dir) for alias in persona_aliases(name))
    raw_target = raw_target.strip()
    # Split only after a complete directory entry. A longer known name with
    # an unrecognised suffix must never fall back to a different, shorter one.
    if name_key(raw_target) in aliases:
        return None, ""
    for end in range(min(len(raw_target) - 1, 64), 0, -1):
        candidate = raw_target[:end].rstrip()
        if name_key(candidate) not in aliases:
            continue
        purpose = raw_target[end:].lstrip(" ，,。；;：:\t")
        if _PURPOSE.match(purpose):
            return _require_peer(candidate, data_dir=data_dir), purpose
        break
    return None, ""


class _UnknownPeer(ValueError):
    """No directory match. Distinct from ambiguous or inaccessible identities."""


def _require_peer(target: str, *, data_dir=None) -> dict:
    try:
        peer = resolve_peer_by_name(target, data_dir=data_dir)
    except AmbiguousPeerError as exc:
        raise ValueError(peer_disambiguation(exc.peers)) from exc
    if peer is None:
        raise _UnknownPeer("没有找到这位管家。请在后台「身份与互联」使用六位配对码互加。")
    return peer


def _is_self_target(query: str, *, data_dir=None) -> bool:
    cleaned = re.sub(r"^[\s.。!?！？，,；;：:]+|[\s.。!?！？，,；;：:]+$", "", query)
    try:
        if resolve_peer_by_name(cleaned, data_dir=data_dir):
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
    local_names = {name_key(alias) for name in self_names(data_dir) for alias in persona_aliases(name)}
    local_names.add(name_key(get_owner_title(data_dir)))
    return name_key(cleaned) in local_names - {""}


def _is_reparse_stat(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _text_mentions_filename(text: str, filename: str) -> bool:
    name = (filename or "").strip()
    if not name:
        return False
    pattern = rf"(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_.-])"
    return bool(re.search(pattern, text, re.IGNORECASE))


def _strip_filename_reference(text: str, filename: str) -> str:
    name = (filename or "").strip()
    if not name:
        return text.strip(" ，,。；;：:\t")
    pattern = (
        r"(?:(?:把|将)\s*)?(?:(?:上面|刚才|上一条|刚刚|这|那|该)(?:一)?(?:张|个|份|幅)?\s*)?"
        rf"(?:的\s*)?[《「\"'‘“]?(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_.-])[》」\"'’”]?"
    )
    return re.sub(pattern, "", text, count=1, flags=re.IGNORECASE).strip(" ，,。；;：:\t")


def _record_display_name(rec: dict) -> str:
    return str(rec.get("display_name") or Path(rec["staged_path"]).name)


def _record_sha256(rec: dict) -> str | None:
    digest = str(rec.get("sha256") or "").strip()
    return digest or None


def _resolve_recent_attachment(
    session, text: str, *, allow_bare_name: bool = True,
) -> tuple[Path | None, str, str | None, str | None]:
    match = _RECENT_MEDIA.search(text)
    now = time.monotonic()
    recent_entries = [
        (ts, p) for ts, p in (getattr(session, "recent_attachments", None) or ())
        if now - ts <= 600 and isinstance(p, Path) and p.is_file()
    ]
    meta_map = getattr(session, "recent_attachment_meta", None)
    if not isinstance(meta_map, dict):
        meta_map = {}

    def _lookup_meta(path: Path) -> tuple[str | None, str | None]:
        rec = meta_map.get(os.path.normcase(str(path.absolute())))
        if isinstance(rec, dict):
            return _record_display_name(rec), _record_sha256(rec)
        return None, None

    def _clean_after_match(raw_text: str, filename: str | None = None) -> str:
        out = raw_text
        m = _RECENT_MEDIA.search(out)
        if m:
            out = (out[:m.start()] + out[m.end():]).strip(" ，,。；;：:\t")
        if filename:
            out = _strip_filename_reference(out, filename)
        return out

    newest_recent_ts = max((ts for ts, _ in recent_entries), default=0.0)
    raw_outcome = getattr(session, "last_attachment_outcome", None)
    outcome = (
        raw_outcome
        if (
            isinstance(raw_outcome, dict)
            and now - float(raw_outcome.get("ts") or 0.0) <= 600
            and newest_recent_ts <= float(raw_outcome.get("ts") or 0.0) + 1e-6
        )
        else None
    )

    live_recent_keys = {os.path.normcase(str(p.absolute())) for _, p in recent_entries}
    live_accepted: list[dict] = []
    if outcome is not None:
        for rec in outcome.get("accepted") or ():
            if (
                isinstance(rec, dict)
                and isinstance(rec.get("staged_path"), Path)
                and rec["staged_path"].is_file()
                and os.path.normcase(str(rec["staged_path"].absolute())) in live_recent_keys
            ):
                live_accepted.append(rec)

    if allow_bare_name or match:
        # 1. Explicit filename match against current batch (or earlier accepted live attachments).
        if outcome is not None:
            named_accepted = [rec for rec in live_accepted if _text_mentions_filename(text, _record_display_name(rec))]
            rejected_items = list(outcome.get("rejected") or ())
            named_rejected = [str(name) for name, _ in rejected_items if _text_mentions_filename(text, str(name))]
            if named_rejected and not named_accepted:
                raise ValueError(f"附件 {'、'.join(named_rejected)} 上一轮未能成功接收，无法转交；请检查文件后重新附上。")
            if len(named_accepted) == 1:
                rec = named_accepted[0]
                disp = _record_display_name(rec)
                return rec["staged_path"], _clean_after_match(text, disp), disp, _record_sha256(rec)
            if len(named_accepted) > 1:
                names = "、".join(_record_display_name(r) for r in named_accepted)
                raise ValueError(f"匹配到多份近期已接收附件（{names}），请明确指定一份或重新附上。")

        if allow_bare_name and recent_entries:
            recent_named: list[tuple[Path, str | None, str | None]] = []
            seen_keys: set[str] = set()
            for _, p in reversed(recent_entries):
                key = os.path.normcase(str(p.absolute()))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                disp, sha = _lookup_meta(p)
                label = disp or p.name
                if _text_mentions_filename(text, label):
                    recent_named.append((p, disp, sha))
            if len(recent_named) == 1:
                p, disp, sha = recent_named[0]
                return p, _clean_after_match(text, disp or p.name), disp, sha
            if len(recent_named) > 1:
                names = "、".join(disp or p.name for p, disp, _ in recent_named)
                raise ValueError(f"匹配到多份近期已接收附件（{names}），请明确指定一份或重新附上。")

    if not match:
        return None, text, None, None

    kind = (match.group("kind") or match.group("en_kind") or "").lower()
    is_image_kind = any(word in kind for word in ("图", "照片", "屏", "shot", "image", "photo", "picture"))
    cleaned = _clean_after_match(text)

    if outcome is not None:
        status = str(outcome.get("status") or "")
        skipped_names = "、".join(str(name) for name, _ in (outcome.get("rejected") or ()))
        if status == "aborted":
            detail = f"（已跳过：{skipped_names}）" if skipped_names else ""
            raise ValueError(
                f"上一轮附件未能成功接收{detail}，不会自动改用更早的旧文件；请重新附上要转交的文件。"
            )
        if status == "partial":
            if live_accepted:
                accepted_names = "、".join(_record_display_name(r) for r in live_accepted)
                skip_part = f"（已跳过：{skipped_names}）" if skipped_names else ""
                raise ValueError(
                    f"上一轮附件批次存在跳过项，指代不明确。当前已成功接收：{accepted_names}{skip_part}。"
                    "请直接说明要转交的文件名，或重新附上该文件。"
                )
            detail = f"（已跳过：{skipped_names}）" if skipped_names else ""
            raise ValueError(
                f"上一轮附件未能成功接收{detail}，不会自动改用更早的旧文件；请重新附上要转交的文件。"
            )
        if is_image_kind:
            img_recs = [
                r for r in live_accepted
                if _is_image_path(r["staged_path"], _record_display_name(r))
            ]
            if len(img_recs) == 1:
                rec = img_recs[0]
                return rec["staged_path"], cleaned, _record_display_name(rec), _record_sha256(rec)
            if len(img_recs) > 1:
                accepted_names = "、".join(_record_display_name(r) for r in img_recs)
                raise ValueError(
                    f"上一轮共有多张已接收图片（{accepted_names}），指代不明确。请直接说明要转交的文件名，或重新附上该文件。"
                )
            for _, p in reversed(recent_entries):
                disp, sha = _lookup_meta(p)
                if _is_image_path(p, disp):
                    return p, cleaned, disp, sha
            if live_accepted:
                other_names = "、".join(_record_display_name(r) for r in live_accepted)
                raise ValueError(
                    f"近期已接收的附件中没有图片或截图（当前仅有：{other_names}），请重新附上截图，或明确说明要转交该文件名。"
                )
            raise ValueError("近期没有可转交的图片或截图，请重新附上后再试。")
        if len(live_accepted) > 1:
            accepted_names = "、".join(_record_display_name(r) for r in live_accepted)
            raise ValueError(
                f"上一轮共有多份已接收附件（{accepted_names}），指代不明确。请直接说明要转交的文件名，或重新附上该文件。"
            )
        if len(live_accepted) == 1:
            rec = live_accepted[0]
            return rec["staged_path"], cleaned, _record_display_name(rec), _record_sha256(rec)
        return None, text, None, None

    recent = [p for _, p in recent_entries]
    if not recent:
        return None, text, None, None
    if is_image_kind:
        img_candidates = [p for p in reversed(recent) if _is_image_path(p, _lookup_meta(p)[0])]
        if not img_candidates:
            other_names = "、".join((_lookup_meta(p)[0] or p.name) for p in recent[-3:])
            raise ValueError(
                f"近期已接收的附件中没有图片或截图（当前仅有：{other_names}），请重新附上截图，或明确说明要转交该文件名。"
            )
        chosen = img_candidates[0]
    else:
        chosen = recent[-1]
    disp, sha = _lookup_meta(chosen)
    return chosen, cleaned, disp, sha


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


def _read_verified_file(path: Path, *, expected_sha256: str | None = None) -> tuple[bytes, str]:
    path = require_plain_path(path)
    info = path.lstat()
    if _is_reparse_stat(info) or not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= ATTACHMENT_LIMIT:
        raise ValueError("附件须为不超过 25 MiB 的普通文件。")
    with path.open("rb") as handle:
        finfo = os.fstat(handle.fileno())
        if not stat.S_ISREG(finfo.st_mode) or (
            info.st_ino and finfo.st_ino and not os.path.samestat(info, finfo)
        ):
            raise ValueError("附件须为不超过 25 MiB 的普通文件。")
        raw = handle.read(ATTACHMENT_LIMIT + 1)
    if not 0 < len(raw) <= ATTACHMENT_LIMIT:
        raise ValueError("附件须为不超过 25 MiB 的普通文件。")
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and digest != expected_sha256:
        raise ValueError("附件内容与刚才处理的版本不一致，请重新附上后再转交。")
    return raw, digest


def _file_attachment(
    path: Path, *, display_name: str | None = None, expected_sha256: str | None = None,
) -> dict:
    raw, _ = _read_verified_file(path, expected_sha256=expected_sha256)
    filename = display_name or path.name
    safe_attachment_name(filename)
    return encode_attachment(filename, raw)


def _envelope_binding(envelope: dict) -> tuple:
    return envelope.get("msg_id"), envelope.get("to_id"), envelope.get("sig")


def _stage(
    session, peer: dict, kind: str, text: str, *, data_dir, relay_url: str,
    file_path: Path | None = None, display_name: str | None = None, expected_sha256: str | None = None,
    verify_file_on_confirm: bool = False,
) -> str:
    attachment = None
    file_sha256 = None
    if file_path is not None:
        raw, file_sha256 = _read_verified_file(file_path, expected_sha256=expected_sha256)
        filename = display_name or file_path.name
        safe_attachment_name(filename)
        attachment = encode_attachment(filename, raw)
    envelope = make_diplomatic_envelope(peer["instance_id"], kind, text, attachment=attachment, data_dir=data_dir)
    if envelope.get("to_id", peer["instance_id"]) != peer["instance_id"]:
        raise ValueError("收件管家信息不一致，请重新发起。")
    seq = int(getattr(session, "diplomat_preview_seq", 0) or 0) + 1
    session.diplomat_preview_seq = seq
    preview_id = f"{seq}:{uuid.uuid4().hex[:8]}"
    pending = dict(
        preview_id=preview_id, peer_id=peer["instance_id"],
        peer=peer, kind=kind, text=text, file_path=file_path, relay_url=relay_url,
        envelope=envelope, envelope_binding=_envelope_binding(envelope), directory=get_identity_data_dir(data_dir),
        expires=time.monotonic() + 600,
    )
    if file_sha256 is not None:
        pending["file_sha256"] = file_sha256
        pending["verify_file_on_confirm"] = bool(verify_file_on_confirm)
    if attachment is not None:
        pending["display_name"] = attachment["filename"]
    session.active_diplomat_preview_id = preview_id
    session.pending_diplomat = pending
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
    _revoke_pending_confirmation(session)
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
    payload = json.dumps({"target": peer["instance_id"], "text": text}, ensure_ascii=False, separators=(",", ":"))
    return f"{_PROPOSAL_PREFIX}{payload}]"


_FOOTER_SIG_RE = re.compile(r"^(?:——|--|—)\s*\S.*$")
_INLINE_PROPOSAL_RE = re.compile(r"\[PEER_SEND:(\{[^\r\n]*?\})\]")
_CONFIRM_MARKER = "[PEER_CONFIRM]"
_CANCEL_MARKER = "[PEER_CANCEL]"


def _current_recipient(peer: dict, *, data_dir) -> dict | None:
    """Refresh display fields only if both parts of the original binding remain valid."""
    current = resolve_peer_by_name(peer["instance_id"], data_dir=data_dir)
    if current and current["instance_id"] == peer["instance_id"] and current["pubkey_hex"] == peer["pubkey_hex"]:
        return current
    return None


def format_pending_diplomat_hint(session) -> str:
    pending = getattr(session, "pending_diplomat", None)
    if not isinstance(pending, dict):
        return ""
    if float(pending.get("expires") or 0.0) < time.monotonic():
        _revoke_pending_confirmation(session)
        return ""
    preview_id = pending.get("preview_id")
    if preview_id is not None and preview_id != getattr(session, "active_diplomat_preview_id", None):
        _revoke_pending_confirmation(session)
        return ""
    try:
        peer = _current_recipient(pending["peer"], data_dir=pending["directory"])
    except (KeyError, OSError, ValueError):
        return ""
    if peer is None:
        _revoke_pending_confirmation(session)
        return ""
    att = pending.get("file_path")
    att_label = pending.get("display_name") or (Path(att).name if att else "")
    att_note = f"，附件：《{att_label}》" if att else ""
    body_note = f"，正文：「{str(pending.get('text') or '')[:200]}」" if pending.get("text") else ""
    return (
        f"[当前会话待发管家草稿：收件管家「{peer.get('agent_name', '')} ({peer.get('short_id', '')})」{att_note}{body_note}。\n"
        "若用户本轮表达确认发出（如“发给它/发过去/好/确认”），请调用 peer_send confirm（或在回复末行保留 [PEER_CONFIRM]）；"
        f"若仅修改内容，调用 peer_send stage 时沿用收件 ID {pending.get('peer_id', '')}；"
        "若放弃发送则调用 peer_send cancel（保留 [PEER_CANCEL]）。]"
    )


def confirm_pending_diplomat_sync(session, *, data_dir=None) -> str:
    pending = getattr(session, "pending_diplomat", None)
    if not isinstance(pending, dict):
        return "当前没有待确认的发件草稿。"
    preview_id = pending.get("preview_id")
    if preview_id is not None and preview_id != getattr(session, "active_diplomat_preview_id", None):
        _revoke_pending_confirmation(session)
        return "当前待发件预览已失效，请重新预览后再确认发送。"
    if pending["expires"] < time.monotonic():
        _revoke_pending_confirmation(session)
        return "待发件已过期，请重新发起。"
    peer = pending["peer"]
    envelope = pending.get("envelope")
    peer_id = pending.get("peer_id")
    if (not peer_id or peer_id != peer.get("instance_id") or not isinstance(envelope, dict)
            or pending.get("envelope_binding") != _envelope_binding(envelope)
            or envelope.get("to_id", peer_id) != peer_id):
        _revoke_pending_confirmation(session)
        return "收件管家信息不一致，已取消本次草稿，请重新发起。"
    current = _current_recipient(peer, data_dir=data_dir)
    if current is None:
        _revoke_pending_confirmation(session)
        return "收件管家已移除，请重新配对。"
    file_path = pending.get("file_path")
    expected_sha256 = pending.get("file_sha256")
    if expected_sha256 and isinstance(envelope.get("attachment"), dict):
        if envelope["attachment"].get("sha256") != str(expected_sha256):
            _revoke_pending_confirmation(session)
            return "待发附件内容已变化或不可用，已取消本次草稿，请重新附上确认。"
    if file_path is not None and expected_sha256 and pending.get("verify_file_on_confirm", True):
        try:
            _read_verified_file(Path(file_path), expected_sha256=str(expected_sha256))
        except (OSError, ValueError):
            _revoke_pending_confirmation(session)
            return "待发附件内容已变化或不可用，已取消本次草稿，请重新附上确认。"
    try:
        client = PeerRelayClient(data_dir=data_dir)
        if client.url != pending["relay_url"]:
            _revoke_pending_confirmation(session)
            return "中继地址已变更，请重新预览待发件。"
        result = send_diplomatic_envelope(envelope, data_dir=data_dir, relay_url=client.url)
    except PeerRelayError as exc:
        return f"待发件仍保留，发送未确认：{exc}"
    _revoke_pending_confirmation(session)
    destination = f"「{current['agent_name']} · {current['short_id']}」"
    if result.get("wecom_delivered") is True:
        return f"已通过加密专线发往{destination}。对方微信已送达，桌面端上线后同步。"
    return f"已通过加密专线发往{destination}的桌面收件箱。"


def finish_peer_tool_proposal(session, output: str, *, data_dir=None) -> str | None:
    has_send = _PROPOSAL_PREFIX in output
    has_confirm = _CONFIRM_MARKER in output
    has_cancel = _CANCEL_MARKER in output
    if not (has_send or has_confirm or has_cancel):
        return None
    non_empty = [ln.strip() for ln in output.splitlines() if ln.strip()]
    while non_empty and _FOOTER_SIG_RE.match(non_empty[-1]):
        non_empty.pop()
    for ln in reversed(non_empty):
        if ln == _CONFIRM_MARKER:
            return confirm_pending_diplomat_sync(session, data_dir=data_dir)
        if ln == _CANCEL_MARKER:
            _revoke_pending_confirmation(session)
            return "待发件已取消。"
        if ln.startswith(_PROPOSAL_PREFIX) and ln.endswith("]"):
            marker = ln
            break
    else:
        if has_confirm:
            return confirm_pending_diplomat_sync(session, data_dir=data_dir)
        if has_cancel:
            _revoke_pending_confirmation(session)
            return "待发件已取消。"
        m = _INLINE_PROPOSAL_RE.search(output)
        marker = m.group(0) if m else ""
    if not marker or len(marker) > 6 * TEXT_LIMIT + 512:
        return None
    try:
        proposal = json.loads(marker[len(_PROPOSAL_PREFIX):-1])
    except (ValueError, RecursionError):
        proposal = None
    if (not isinstance(proposal, dict) or proposal.keys() != {"target", "text"}
            or not isinstance(proposal["target"], str) or not 0 < len(proposal["target"]) <= 64):
        _revoke_pending_confirmation(session)
        return "待发件格式无效，请重新指定联系人和正文。"
    return stage_peer_delivery(session, proposal["target"], proposal["text"], data_dir=data_dir)


def _record_diplomatic_memory(session, user_text: str, reply_text: str, ledger=None, ledger_fn=None) -> str:
    dialogue = getattr(session, "recent_dialogue", None)
    if isinstance(dialogue, list):
        dialogue.append((user_text, reply_text))
        del dialogue[:-3]
    try:
        active_ledger = ledger if ledger is not None else (ledger_fn() if callable(ledger_fn) else None)
    except Exception:
        active_ledger = None
    if active_ledger is not None:
        try:
            active_ledger.append_turn(
                origin="local",
                channel=str(getattr(session, "name", "desktop") or "desktop"),
                engine="diplomat",
                model="diplomat",
                user_text=user_text,
                assistant_text=reply_text,
            )
        except Exception:
            pass
    return reply_text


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
        peer = _current_recipient(plan.peer, data_dir=data_dir)
        if peer is None:
            return "收件管家已移除，请重新配对。"
        lead = f"处理要求：{plan.delivery_purpose}" if plan.delivery_purpose else ""
        if len(candidates) == 1:
            return _stage(session, peer, "DELIVER", lead, data_dir=data_dir, relay_url=plan.relay_url, file_path=candidates[0])
        if not candidates and not plan.suffixes and output.strip():
            text = "\n\n".join(filter(None, (lead, output.strip())))[:TEXT_LIMIT]
            return _stage(session, peer, "DELIVER", text, data_dir=data_dir, relay_url=plan.relay_url)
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


async def handle_diplomatic_turn(
    session, prompt: str, attachments: list[Path] | None = None, *, data_dir=None, ledger=None, ledger_fn=None
) -> str | GenerationPlan | None:
    def _mem(reply_txt: str) -> str:
        return _record_diplomatic_memory(session, header, reply_txt, ledger=ledger, ledger_fn=ledger_fn)

    header = extract_trusted_header(prompt)
    command = header.strip(" .。!！").casefold()
    pending = getattr(session, "pending_diplomat", None)
    if pending and command in _CANCEL:
        _revoke_pending_confirmation(session)
        return _mem("待发件已取消。")
    if pending and command in _CONFIRM:
        reply_txt = await asyncio.to_thread(confirm_pending_diplomat_sync, session, data_dir=data_dir)
        return _mem(reply_txt)

    if reply := parse_diplomatic_reply(header):
        try:
            consult = find_open_consult(reply[0], data_dir=data_dir)
            if not consult:
                return _mem("当前没有匹配的待回复代问。")
            await asyncio.to_thread(_send_consult_reply, consult["from_id"], consult["msg_id"], reply[1], data_dir=data_dir)
        except PeerRelayError as exc:
            if exc.status == 409:
                close_consult(consult["msg_id"], data_dir=data_dir)
                return _mem("这条代问已结案。")
            return _mem(f"回信未送达：{exc}")
        except ValueError as exc:
            return _mem(f"回信未送达：{exc}")
        return _mem(f"已向「{consult['from_name']} · {consult['from_id'][-7:]}」转达回信。")

    intent = _intent(header)
    if intent is None:
        return None
    kind, query, text, generate = intent
    if _is_pronoun_target(query):
        return None
    try:
        if _is_self_target(query, data_dir=data_dir):
            return None
        # Any concrete new sending intent immediately revokes short-confirmation eligibility
        # of any previous preview — even if peer lookup, attachment validation, or staging fails.
        _revoke_pending_confirmation(session)
        peer, purpose = _match_known_peer_prefix(query, data_dir=data_dir) if kind == "DELIVER" else (None, "")
        if peer is None:
            peer = _require_peer(query, data_dir=data_dir)
    except _UnknownPeer as exc:
        # A suffix captured from free prose may include an entire clause. Only
        # diagnose an unknown recipient locally for a standalone identifier.
        # Known display names (including punctuation) resolved above still win.
        if kind == "DELIVER" and not _TEXT_DELIVERY.fullmatch(header) and not query.isidentifier():
            return None
        return _mem(str(exc))
    except (OSError, ValueError) as exc:
        return _mem(str(exc))
    try:
        paths = attachments or [Path(path) for path in extract_trusted_project_paths(prompt)]
        recalled_path = recalled_name = recalled_sha256 = None
        if kind == "DELIVER" and not paths:
            recalled_path, text, recalled_name, recalled_sha256 = _resolve_recent_attachment(
                session, text, allow_bare_name=not bool(_TEXT_DELIVERY.fullmatch(header)),
            )
            if recalled_path is not None:
                paths = [recalled_path]
        recent = _recent_delivery(session, text, purpose) if kind == "DELIVER" and recalled_path is None else None
        relay_url = PeerRelayClient(data_dir=data_dir).url
        if len(paths) > 1:
            return _mem("每次可转交一份附件。请选一份或压缩成 ZIP。")
        if generate and recent is None and not paths:
            return _generation_plan(peer, text, get_identity_data_dir(data_dir), relay_url, purpose=purpose)
        if recent is not None:
            text = recent
        elif purpose:
            text = f"处理要求：{purpose}\n\n{text}".strip()
        if not paths and (not text or re.fullmatch(r"(?:把|将)?(?:这|该|那)(?:张|个|份|些)?(?:图(?:片)?|文件|附件|资料)?", text)):
            return _mem("请附上要转交的文件，或直接说要转达的正文。")
        body = text if not paths or kind == "CONSULT" or purpose or recent is not None or _TEXT_DELIVERY.fullmatch(header) else ""
        staged_txt = _stage(
            session, peer, kind, body, data_dir=data_dir, relay_url=relay_url,
            file_path=paths[0] if paths else None,
            display_name=recalled_name if recalled_path is not None else None,
            expected_sha256=recalled_sha256 if recalled_path is not None else None,
            verify_file_on_confirm=bool(paths),
        )
        return _mem(staged_txt)
    except (OSError, ValueError, PeerRelayError) as exc:
        return _mem(f"暂未备好待发件：{exc}")
