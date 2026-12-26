#!/usr/bin/env python3
"""Jarvis OS — 云端常驻节点（企微双向回调与白名单代理 + 手机直连 + 关机顶班）."""

from __future__ import annotations

import base64
import hmac
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path
import re

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts import wecom_voice
from core.identity import DEFAULT_AGENT_NAME, get_agent_display_name, get_owner_title
from core import vault_control
from core.i18n import get_persona_prompt
from app.config import format_wechat_body, load_dotenv  # noqa: E402
from app.doc_extract import (  # noqa: E402
    extract_attachment_text_bytes,
    sanitize_attachment_filename,
    sniff_extension_from_bytes,
)
from app.router import (  # noqa: E402
    AUDIO_EXTS, MODE_LABELS, _strip_system_wrapper,
    access_reference, switch_clauses, extract_explicit_mode,
    is_model_status_query, parse_new_topic_intent, parse_standalone_mode_switch,
)
from core import cloud_standby_brain  # noqa: E402
from core.addressing import persona_pattern, strip_address_prefix  # noqa: E402
from core.settings import LEGACY_PROXY_NAME  # noqa: E402
from core.triage_guard import extract_trusted_header  # noqa: E402
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.cloud_peer_hub import PeerHub  # noqa: E402
from scripts.cloud_runtime import (  # noqa: E402
    _ConnectionGuard, _HardenedHTTPServer, _RateGuard, _SentinelHub, _start_port,
    spool_worker_callback, write_waf_event,
)
from scripts.mail_watch import get_active_pending_followups, resolve_pending_followups  # noqa: E402
from scripts.notify_wechat import WECOM_ORIGIN, read_desktop_wechat_reply, send_chat_reply as send_wechat  # noqa: E402
from scripts.wecom_crypto import parse_encrypted_post, verify_echostr  # noqa: E402

DESKTOP_TUNNEL_BASE = "http://127.0.0.1:47292"
MAX_ASK_BODY_BYTES = 36 * 1024 * 1024  # 兼容 28MB+ JSON 及 25MB 原始多附件 Base64 透传
STAGE_TTL_SEC = 600.0  # 10 分钟暂存有效期
STAGE_MAX_FILES = 10
STAGE_MAX_BYTES = 25 * 1024 * 1024  # 单批上限 25MB 原始字节
STAGE_ACK_DEBOUNCE_SEC = 1.5  # 连发多文件防刷屏合并回执窗口
# Only uncaptioned albums wait. Live input is bound to a task instead of extending a timer.
IMAGE_BURST_DEBOUNCE_SEC = 3.5
_MEDIA_RETRY = "附件没能完整接收，这批还没处理。请重新发送附件和说明。"
_VIDEO_TYPES = frozenset({"video", "shortvideo"})
_WECOM_MESSAGE_TYPES = frozenset({"text", "image", "voice", "file"}) | _VIDEO_TYPES
_VIDEO_UNAVAILABLE_REPLY = "当前暂未开启视频解析能力，您可以截图或发文件给我处理。"
_RAW_MEDIA_OFFLINE_REPLY = (
    "收到。图片与原声语音条需要您的电脑在线才能调用多模态主脑处理"
    "（或您可直接用微信语音转文字发我，关机也能回）。"
)
OFFLINE_FILE_MAX_CHARS = 12000
WORKER_GATEWAY_PORT = int(os.environ.get("JARVIS_WORKER_PORT", "18444") or "18444")
WORKER_SPOOL_DIR = Path(os.environ.get("JARVIS_WORKER_SPOOL_DIR", "/var/spool/jarvis-worker"))
WAF_LOG_PATH = Path(os.environ.get("JARVIS_WAF_LOG", "/var/log/jarvis-waf.log"))
WAF_LOG_MAX_BYTES = 5 * 1024 * 1024
WAF_LOG_KEEP_BYTES = 2_500_000
_WORKER_SEM = threading.BoundedSemaphore(12)
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def _record_waf_event(ip: str, status_code: int, method: str = "-", raw_path: str = "-") -> None:
    write_waf_event(ip, status_code, method, raw_path, WAF_LOG_PATH, WAF_LOG_MAX_BYTES, WAF_LOG_KEEP_BYTES)


def _spool_worker_callback(raw_path: str, raw_body: bytes) -> bool:
    return spool_worker_callback(raw_path, raw_body, WORKER_SPOOL_DIR)


_CLOUD_RELAY = None


def _primary_vault():
    return _CLOUD_RELAY.primary_vault() if _CLOUD_RELAY else None


def _primary_agent_name() -> str:
    if _CLOUD_RELAY is None:
        return get_agent_display_name()
    return _CLOUD_RELAY.primary_agent_name() or DEFAULT_AGENT_NAME


def _append_ecs_turn(user_text, assistant_text, model, *, engine):
    item = {
        "uid": uuid.uuid4().hex, "ts": time.time(), "origin": "ecs", "channel": "mobile",
        "engine": engine, "model": model, "user_text": user_text.strip()[:12000],
        "assistant_text": assistant_text.strip()[:12000],
    }
    vault_control.turns(_primary_vault(), append=item)
    return item


_WECOM_SEEN_LOCK = threading.Lock()
_WECOM_SEEN_MSG_IDS: deque[str] = deque(maxlen=400)
_MEDIA_HINT_LOCK = threading.Lock()
_MEDIA_FILENAME_HINTS: dict[str, str] = {}

_STAGE_HOLD_RE = re.compile(
    r"^(?:等我发完|先收文件|先别动|攒一下|准备发文件|批量发文件|暂存模式)[吧呀呢啦。！!~～]*$"
)
_STAGE_CLEAR_RE = re.compile(
    r"^(?:清空|清空附件|取消暂存|算了不发了)[吧呀呢啦。！!~～]*$"
)


class _StageBasket:
    """单用户企微多文件/多图暂存篮（线程安全由外层 _STAGE_LOCK 统一守护）."""

    def __init__(self) -> None:
        self.items: list[dict] = []
        self.burst_images: list[dict] = []
        self.ack_recent_names: list[tuple[str, str]] = []  # (name, kind)
        self.hold_mode: bool = False
        self.updated_at: float = 0.0
        self.seq: int = 0
        self.generation = 0
        self.ack_timer: threading.Timer | None = None
        self.burst_timer: threading.Timer | None = None

    def cancel_timers(self) -> None:
        self.generation += 1
        if self.ack_timer is not None:
            self.ack_timer.cancel()
            self.ack_timer = None
        if self.burst_timer is not None:
            self.burst_timer.cancel()
            self.burst_timer = None

    def clear_all(self) -> None:
        self.cancel_timers()
        self.items.clear()
        self.burst_images.clear()
        self.ack_recent_names.clear()
        self.hold_mode = False
        self.updated_at = 0.0


_STAGE_LOCK = threading.Lock()
_WECOM_STAGE: dict[str, _StageBasket] = {}

_WAKE_FULL = (
    r"^\s*(?:"
    r"/wake(?:\s+full)?"
    r"|(?:请|麻烦|帮我|先)*(?:拉起|唤醒|启动|打开|切(?:回|成|到)?)\s*(?:(?:电脑端?|本机|我家的?|家的?)\s*)?"
    rf"(?:(?:代理|{LEGACY_PROXY_NAME})\s*(?:和|与|及|并|跟|\+|&)\s*)?"
    r"(?:满血版?\s*(?:{agent}|hud)?|(?:{agent}|hud)\s*满血版?|{agent}|hud|电脑端?)"
    r")\s*[吧呀呢啦哈。！!~～]*\s*$"
)
_AUTO_WAKE_HINT = (
    rf"(?:(?:打开|启动|拉起|唤醒|挂上|连接|关闭|重启).*(?:{LEGACY_PROXY_NAME}|代理|软件|电脑|桌面|hud|程序|应用|{{agent}}|满血))"
    r"|(?:关机|休眠|锁屏|截屏|截图|看下?电脑|查下?本机|查本地|看本地|长篇报告|研究论文|改论文|跑脚本|跑测试|写代码|查进程|pc_ctl)"
    r"|写个?(?:文档|文件|txt|word|excel|ppt|pdf)|做个?(?:动画|动图|gif|视频|音频|语音)"
)


def _is_full_wake_command(text: str) -> bool:
    return bool(persona_pattern(_WAKE_FULL, agent_name=_primary_agent_name()).fullmatch(text))


_SENTINEL = _SentinelHub()


_SLASH_HIGH_MODE_RE = re.compile(
    r"^/(?:claude|opus|sonnet|gpt|codex|gemini|agy|orchestra)(?:\s+|$)",
    re.IGNORECASE,
)
_HIGH_DESKTOP_MODES = ("claude", "sonnet", "gpt", "gemini", "orchestra")


def _should_auto_wake_desktop(
    probe_text: str,
    *,
    require_desktop: bool = False,
    has_attachments: bool = False,
) -> bool:
    q = extract_trusted_header(_strip_system_wrapper(probe_text))
    if cloud_standby_brain.parse_cloud_brain_command(q):
        return False
    if require_desktop:
        return True
    if _SLASH_HIGH_MODE_RE.match(q):
        return True
    if access_reference(switch_clauses(q)[0]) or parse_standalone_mode_switch(q) in _HIGH_DESKTOP_MODES:
        return True
    if extract_explicit_mode(q) in _HIGH_DESKTOP_MODES:
        return True
    return bool(q and persona_pattern(_AUTO_WAKE_HINT, agent_name=_primary_agent_name()).search(q))


def _reset_wecom_stage_for_test() -> None:
    with _STAGE_LOCK:
        for b in _WECOM_STAGE.values():
            b.clear_all()
        _WECOM_STAGE.clear()


def _prune_basket_if_expired_locked(basket: _StageBasket, now: float) -> None:
    if (
        (basket.items or basket.burst_images or basket.hold_mode)
        and basket.updated_at > 0.0
        and (now - basket.updated_at) > STAGE_TTL_SEC
    ):
        basket.clear_all()


def _take_staged_attachments(user_key: str) -> tuple[list[dict] | None, _StageBasket | None, int]:
    with _STAGE_LOCK:
        basket = _WECOM_STAGE.get(user_key)
        if basket is None:
            return [], None, 0
        _prune_basket_if_expired_locked(basket, time.monotonic())
        items = [*basket.items, *basket.burst_images]
        basket.clear_all()
        generation = basket.generation
    # The caption owns this exact batch now. Never wait on network I/O under
    # the shared lock or silently dispatch a partial request on download failure.
    deadline = time.monotonic() + 58
    for item in items:
        ready = item.get("ready")
        if ready is not None and not ready.wait(max(0, deadline - time.monotonic())):
            return None, basket, generation
        if not item.get("raw_bytes"):
            return None, basket, generation
    if sum(len(item["raw_bytes"]) for item in items) > STAGE_MAX_BYTES:
        return None, basket, generation
    return items, basket, generation


def _parse_content_disposition_filename(disp: str) -> str:
    if not disp:
        return ""
    m_utf8 = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;\r\n]+)", disp)
    if m_utf8:
        return urllib.parse.unquote(m_utf8.group(1).strip().strip('"'))
    m_plain = re.search(r'filename\s*=\s*"([^"]+)"', disp) or re.search(r"filename\s*=\s*([^;\r\n]+)", disp)
    if m_plain:
        raw_val = m_plain.group(1).strip().strip('"')
        try:
            return raw_val.encode("latin-1").decode("utf-8")
        except UnicodeError:
            return urllib.parse.unquote(raw_val)
    return ""


def _cloud_standby_standalone_switch_reply(target_mode: str, staged_count: int = 0) -> str:
    if target_mode == "access":
        return "电脑端暂时不在线，无法切换它的订阅或 API。请等电脑端上线后再试。"
    load_dotenv()
    return cloud_standby_brain.standby_switch_hint(
        high_mode=target_mode in _HIGH_DESKTOP_MODES, owner_title=get_owner_title(),
        agent_name=_primary_agent_name(), staged_count=staged_count,
    )


def _cloud_deepseek_fallback(user_text: str, *, raw_user_text: str | None = None) -> str:
    """电脑离线时，结合同步上下文由云端顶班模型回复。"""
    raw_query = user_text if raw_user_text is None else raw_user_text
    load_dotenv()
    agent_name = _primary_agent_name()
    probe_text = strip_address_prefix(extract_trusted_header(_strip_system_wrapper(raw_query)), agent_name=agent_name)
    if access_reference(switch_clauses(probe_text)[0]):
        return _cloud_standby_standalone_switch_reply("access")
    cmd = cloud_standby_brain.parse_cloud_brain_command(probe_text)
    if cmd and cmd[0] == "switch":
        try:
            return cloud_standby_brain.set_cloud_brain_preference(cmd[1])["message"]
        except ValueError as exc:
            return str(exc)

    is_reset_cmd, reset_remainder = parse_new_topic_intent(probe_text)
    if is_reset_cmd:
        vault_control.turns(_primary_vault(), reset=True)
        probe_text = reset_remainder
        raw_reset, raw_remainder = parse_new_topic_intent(raw_query)
        if raw_reset:
            reset_remainder = raw_remainder
        if not reset_remainder:
            return f"已开启全新云端会话窗口（长期记忆档案仍保留），{get_owner_title()}，请讲新话题。"
        user_text = reset_remainder + user_text[len(raw_query):] if user_text.startswith(raw_query) else reset_remainder

    if cmd or is_model_status_query(probe_text):
        return cloud_standby_brain.format_cloud_brain_status(
            cloud_standby_brain.get_cloud_brain_status(), sentinel_online=_SENTINEL.is_online(),
        )
    standalone_switch = parse_standalone_mode_switch(probe_text)
    if standalone_switch is not None:
        return _cloud_standby_standalone_switch_reply(standalone_switch)

    explicit_mode = extract_explicit_mode(probe_text)
    requested_high_mode = explicit_mode if explicit_mode in _HIGH_DESKTOP_MODES else None
    requested_label = MODE_LABELS.get(requested_high_mode, "") if requested_high_mode else ""

    sys_prompt = "\n".join(get_persona_prompt(key, include_identity=False, agent_name=agent_name)
                           for key in ("cold_start_header", "cold_start_style"))
    sentinel_online = _SENTINEL.is_online()
    if sentinel_online:
        standby_rule = (
            "\n（当前老板家用电脑已开机且 Wake Sentinel 哨兵在线，本机代理客户端与 HUD 尚未启动，你暂时在云端顶班。"
            f"自然衔接对话，省略署名前缀，按电脑已开机的状态回答。如需本机能力，可提示老板发送“启动满血{agent_name}”或“拉起满血”。）"
            "\n【严禁输出 [ESCALATE:...] 升档暗号：当前为云端单节点顶班，无法升档，必须直接完整作答。】"
        )
    else:
        standby_rule = (
            "\n（桌面管家离线或未及时响应，无法判断是否关机。你正在云端代答，省略署名前缀。"
            "已交接的提醒由服务端独立投递。查新计划须等本机上线，不能声称已查新、已操作本机或已安排同步。）"
            "\n【严禁输出 [ESCALATE:...] 升档暗号：当前为云端单节点顶班，无法升档，必须直接完整作答。】"
        )
    if requested_high_mode:
        standby_rule += (
            f"\n【严厉诚实红线：老板本条指定了 {requested_label}，但因电脑未开机，你实际上是云端应急节点，绝非 Claude / GPT / Gemini！"
            "严禁谎称“已为您切换至 Claude/GPT/Gemini”或冒充其他模型身份；请直接干脆地处理老板的任务正文，外层会自动附带实况说明。】"
        )
    vault = _primary_vault()
    approved = vault_control.standby_context(vault, allow_memory=os.getenv("JARVIS_VAULT_ALLOW_MEMORY") == "1")
    if approved:
        standby_rule += "\n[Approved standby context]\n" + approved
    messages = [{"role": "system", "content": sys_prompt + standby_rule}]
    for item in vault_control.turns(vault)[-10:]:
        messages.append({"role": "user", "content": item["user_text"]})
        messages.append({"role": "assistant", "content": item["assistant_text"]})
    messages.append({"role": "user", "content": user_text})
    clamped, result = cloud_standby_brain.answer_cloud_standby(
        messages, opener=_DIRECT, owner_title=get_owner_title(), requested_label=requested_label,
    )
    if result is None:
        return clamped
    mem_user = (reset_remainder if is_reset_cmd else raw_query or user_text).strip()
    _append_ecs_turn(mem_user, clamped, result.model_id, engine=f"ecs_{result.channel}")
    return clamped


def _cloud_offline_attachments_fallback(user_text: str, staged_items: list[dict]) -> str:
    """电脑未开机时，在云端直接解析多份纯文本/代码/BibTeX/Word(.docx)（及可选PDF）交云端模型分析；纯图片/不可读二进制据实说明。"""
    clean_q = (user_text or "").strip()
    probe_text = extract_trusted_header(_strip_system_wrapper(clean_q))
    if access_reference(switch_clauses(probe_text)[0]):
        return _cloud_standby_standalone_switch_reply("access")
    if cloud_standby_brain.parse_cloud_brain_command(probe_text):
        return _cloud_deepseek_fallback(clean_q)
    standalone_switch = parse_standalone_mode_switch(probe_text)
    if standalone_switch is not None:
        return _cloud_standby_standalone_switch_reply(standalone_switch, staged_count=len(staged_items))

    parsed_docs: list[tuple[str, str]] = []
    unparsed_items: list[tuple[str, str]] = []
    for it in staged_items:
        fname = str(it.get("name") or "attachment")
        raw_b = it.get("raw_bytes") or b""
        txt, status = extract_attachment_text_bytes(raw_b, fname, max_chars=OFFLINE_FILE_MAX_CHARS)
        if status == "ok" and txt is not None:
            parsed_docs.append((fname, txt))
        else:
            unparsed_items.append((fname, status))

    if not parsed_docs:
        only_media = all(st in ("image", "audio") for _, st in unparsed_items)
        if only_media and not clean_q:
            return _RAW_MEDIA_OFFLINE_REPLY
        names_str = "、".join(f"《{n}》" for n, _ in unparsed_items[:5])
        return (
            f"收到，{get_owner_title()}。您的电脑当前未启动，云端轻量节点无法离线解析图片或复杂二进制附件（{names_str}）；"
            "纯文本、代码、BibTeX 与 Word(.docx) 可关机直析，其余附件请待电脑唤醒后处理。"
        )

    doc_blocks = [f"--- 附件《{name}》内容（最多提取前 {OFFLINE_FILE_MAX_CHARS} 字）---\n{content}" for name, content in parsed_docs]
    unparsed_names = "、".join(f"《{n}》" for n, _ in unparsed_items[:4])
    eff_q = clean_q or "请综合分析附带的文档内容并给出关键结论。"
    combined_prompt = f"{eff_q}\n\n" + "\n\n".join(doc_blocks)
    if unparsed_names:
        combined_prompt += f"\n\n[系统注：同批附件中的 {unparsed_names} 为图片或复杂二进制格式，因电脑未开机暂未解析，请仅基于上方已提取文本附件作答。]"

    ans = _cloud_deepseek_fallback(combined_prompt, raw_user_text=clean_q)
    if unparsed_names and unparsed_names not in ans:
        note = f"（另：{unparsed_names} 因电脑未启动暂无法离线解析。）"
        body, separator, tag = ans.rpartition("\n——")
        if not tag or "\n" in tag:
            body, separator, tag = ans, "", ""
        ans = f"{format_wechat_body(body or ans)}\n{note}{separator}{tag}"
    return ans


def _try_forward_to_desktop(raw_body: bytes, token: str, timeout_sec: int = 65, is_wechat: bool = False) -> dict | None:
    """优先走本机 SSH 反向隧道（127.0.0.1:47292，毫秒级判定开/关机）；冷备兼容 Ngrok。

    关键时序与断连防重放策略：
    1. 先以 1.8s 快速探活 `/health`：PC 关机时 1ms 返回 ConnectionRefused，切换至云端顶班。
    2. 探活成功后向本机 `/ask` 投递请求；HTTP 读取超时（如微信 255s / 快捷指令 65s）严格大于本机 `mobile_gateway.py`
       的 `wait_limit`（245s / 50s），避免本机还在算、云端先超时切至顶班模型造成双回复。
    3. 一旦请求已成功发往在线本机，若等待回包中途发生 `RemoteDisconnected` / `IncompleteRead` / 隧道闪断或超时，
       本机 `mobile_gateway.py` 会自动捕获死连接并直推结果到微信，此处返回 `async_handoff` 静默收尾，绝不用云端 DeepSeek 伪造报错或覆盖本机回复。
    """
    # 1. 首选：直连 SSH 反向隧道
    tunnel_alive = False
    try:
        ping = urllib.request.Request(f"{DESKTOP_TUNNEL_BASE}/health", method="GET")
        with _DIRECT.open(ping, timeout=1.8) as pr:
            tunnel_alive = pr.status == 200
    except Exception:
        tunnel_alive = False

    if tunnel_alive:
        conn = http.client.HTTPConnection("127.0.0.1", 47292, timeout=2.0)
        sent_to_pc = False
        try:
            conn.connect()
            if conn.sock is not None:
                conn.sock.settimeout(max(30.0, float(timeout_sec)))
            conn.request(
                "POST",
                "/ask",
                body=raw_body,
                headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
            )
            sent_to_pc = True
            resp = conn.getresponse()
            resp_raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(resp_raw)
        except Exception as exc:
            if sent_to_pc:
                append_blackbox(
                    "云端等待本机响应中途断连（交由本机直推兜底）",
                    f"- is_wechat: `{is_wechat}` | err: `{type(exc).__name__}: {exc}`",
                )
                return {
                    "ok": True,
                    "async_handoff": True,
                    "reply": "" if is_wechat else f"连接闪断，本机算完后将直接发到您微信，{get_owner_title()}。",
                }
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # 2. 冷备回退：若启用了 Ngrok
    load_dotenv()
    domain = os.environ.get("NGROK_DOMAIN", "").strip()
    if not domain or os.environ.get("JARVIS_DISABLE_NGROK", "1").strip() == "1":
        return None
    try:
        ping = urllib.request.Request(f"https://{domain}/health", method="GET")
        with _DIRECT.open(ping, timeout=2.5) as pr:
            if pr.status != 200:
                return None
        fwd = urllib.request.Request(
            f"https://{domain}/ask",
            data=raw_body,
            headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        with _DIRECT.open(fwd, timeout=65) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as he:
        try:
            return json.loads(he.read().decode("utf-8", errors="replace"))
        except Exception:
            return None
    except Exception:
        return None


def _wecom_fetch_media(media_id: str) -> bytes:
    """从企业微信拉取用户在微信聊天窗发来的原图、文件或语音条素材，并顺手缓存响应头原始文件名。"""
    load_dotenv()
    corp_id = os.environ.get("WECOM_CORP_ID", "").strip()
    secret = os.environ.get("WECOM_SECRET", "").strip()
    q = urllib.parse.urlencode({"corpid": corp_id, "corpsecret": secret})
    with _DIRECT.open(f"{WECOM_ORIGIN}/cgi-bin/gettoken?{q}", timeout=10) as tr:
        tok_data = json.loads(tr.read().decode("utf-8", errors="replace"))
    access_token = str(tok_data["access_token"])
    mq = urllib.parse.urlencode({"access_token": access_token, "media_id": media_id})
    with _DIRECT.open(f"{WECOM_ORIGIN}/cgi-bin/media/get?{mq}", timeout=45) as mr:
        raw = mr.read(STAGE_MAX_BYTES + 1)
        if not raw or len(raw) > STAGE_MAX_BYTES:
            raise ValueError("invalid media size")
        ctype = (mr.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype or ("text/plain" in ctype and raw.lstrip().startswith(b"{")):
            raise RuntimeError(f"media/get error: {raw.decode('utf-8', errors='replace')[:160]}")
        disp_name = _parse_content_disposition_filename(mr.headers.get("Content-Disposition") or "")
        if disp_name and media_id:
            with _MEDIA_HINT_LOCK:
                if len(_MEDIA_FILENAME_HINTS) >= 64:
                    _MEDIA_FILENAME_HINTS.pop(next(iter(_MEDIA_FILENAME_HINTS)), None)
                _MEDIA_FILENAME_HINTS[media_id] = disp_name
        return raw


def _resolve_wecom_attachment_name(info: dict, media_id: str, raw_bytes: bytes, default_stem: str, seq: int = 1) -> tuple[str, str]:
    """按 XML <FileName>/<Title> -> media/get Content-Disposition -> 时间戳兜底恢复真实文件名与扩展名。"""
    xml_name = (info.get("FileName") or info.get("Title") or "").strip()
    xml_ext = (info.get("FileExt") or "").strip()
    with _MEDIA_HINT_LOCK:
        hdr_name = _MEDIA_FILENAME_HINTS.pop(media_id, "") if media_id else ""
    raw_name = xml_name or hdr_name or f"{default_stem}_{int(time.time())}_{seq}"
    ext_hint = Path(raw_name).suffix
    if not ext_hint and xml_ext:
        ext_hint = f".{xml_ext.lstrip('.')}"
    if not ext_hint:
        ext_hint = sniff_extension_from_bytes(raw_bytes, ".jpg" if default_stem == "image" else ".bin")
    safe_name = sanitize_attachment_filename(raw_name, fallback_ext=ext_hint)
    return safe_name, Path(safe_name).suffix.lower()


def _wake_desktop_via_sentinel(timeout_sec: float = 35.0, tunnel_wait_sec: float = 10.0) -> dict:
    """下发 wake_full 给本机 Sentinel 启动代理客户端与 HUD，并等待 SSH 反向隧道就绪。"""
    ack_res = _SENTINEL.enqueue_and_wait("wake_full", timeout=timeout_sec)
    if not ack_res.get("ok"):
        return ack_res
    deadline = time.monotonic() + max(1.0, float(tunnel_wait_sec))
    while time.monotonic() < deadline:
        if _is_desktop_tunnel_alive():
            return {**ack_res, "tunnel_ready": True}
        time.sleep(0.5)
    return {**ack_res, "tunnel_ready": _is_desktop_tunnel_alive()}


def _try_wake_desktop_and_retry(
    raw: bytes,
    secret_token: str,
    *,
    is_wechat: bool = False,
) -> dict | None:
    if not _SENTINEL.is_online():
        return None
    wake_res = _wake_desktop_via_sentinel()
    if not wake_res.get("ok"):
        return None
    return _try_forward_to_desktop(raw, secret_token, timeout_sec=255, is_wechat=is_wechat)


def _chat_scope(user_key, token):
    if not token or not user_key or user_key == "default":
        return ""
    return hmac.digest(token.encode(), ("primary-chat/" + user_key).encode(), "sha256")[:16].hex()


def _media_target(user_key, token):
    return _turn_targets(user_key, token)[0]


def _turn_targets(user_key, token):
    # A single local tunnel probe on arrival, never a heartbeat or an upload.
    chat = _chat_scope(user_key, token)
    if not chat:
        return "", ""
    conn = http.client.HTTPConnection("127.0.0.1", 47292, timeout=0.7)
    try:
        conn.request("GET", "/health", headers={"Authorization": f"Bearer {token}", "X-Jarvis-Chat": chat})
        response = conn.getresponse()
        if response.status == 200:
            state = json.loads(response.read(1024))
            def value(key):
                item = state.get(key)
                return item if isinstance(item, str) and len(item) == 32 else ""
            return value("active_input"), value("control_target")
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        pass
    finally:
        conn.close()
    return "", ""


def _stop_turn(user_key, token, target):
    # No wake, API fallback, automatic retry or attachment consumption on control messages.
    if not target:
        return "没找到可停止的微信任务。请确认桌面在线并已支持停止。"
    body = dict(text="停止", source="wechat", interactive_chat=_chat_scope(user_key, token), control_for=target)
    reply = _try_forward_to_desktop(json.dumps(body).encode(), token, timeout_sec=30, is_wechat=True)
    if reply and (reply.get("async_handoff") or reply.get("reply")):
        return read_desktop_wechat_reply(reply)
    return "没能确认当前任务是否已停止，请核对桌面状态。"


def _answer_payload_unified(payload: dict, fallback_text: str, secret_token: str, require_desktop: bool = False,
                            *, user_key="") -> str:
    payload = {"source": "wechat", **payload}
    if chat := _chat_scope(user_key, secret_token):
        payload["interactive_chat"] = chat
        if payload.get("text") != fallback_text:
            payload["owner_text"] = fallback_text
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    desk = _try_forward_to_desktop(raw, secret_token, timeout_sec=255, is_wechat=True)
    if desk is None and _SENTINEL.is_online() and _should_auto_wake_desktop(fallback_text, require_desktop=require_desktop):
        desk = _try_wake_desktop_and_retry(raw, secret_token, is_wechat=True)
    if desk and (desk.get("async_handoff") or desk.get("reply")):
        return read_desktop_wechat_reply(desk)
    if require_desktop:
        return _RAW_MEDIA_OFFLINE_REPLY
    return _cloud_deepseek_fallback(fallback_text, raw_user_text=fallback_text)


def _answer_with_staged_attachments(
    user_text: str,
    staged_items: list[dict],
    secret_token: str,
    *,
    is_voice_recog: bool = False,
    user_key: str = "",
) -> str:
    """将攒齐的多份附件与老板指令一次性打包发往本机 /ask；若本机未开机则自动走云端离线文档提取+DeepSeek顶班。"""
    audio_items = [it for it in staged_items if it.get("kind") == "audio" or it["ext"].lower() in AUDIO_EXTS]
    att_payload = [
        {
            "name": str(it["name"]),
            "ext": str(it["ext"]),
            "b64": base64.b64encode(it["raw_bytes"]).decode("ascii"),
        }
        for it in staged_items
    ]
    clean_q = (user_text or "").strip()
    if clean_q:
        payload = _attach_pending_mail_hint(clean_q)
        names_preview = "、".join(str(it["name"]) for it in staged_items[:3])
        if len(staged_items) > 3:
            names_preview += f" 等{len(staged_items)}个"
        prefix_icon = "🎙 " if is_voice_recog else ""
        payload["display_label"] = f"[附件:{names_preview}] {prefix_icon}{clean_q}"
    elif audio_items:
        companion_count = len(staged_items) - len(audio_items)
        prompt_txt = (
            "请直接听取附带的老板语音，并结合一并附带的暂存文件或图片完成老板交代的指令。"
            if companion_count else "请直接听取附带的老板语音，像面对面对话一样自然回答或执行其中的指令。"
        )
        display = f"[微信语音条 + {companion_count}个附件]" if companion_count else "[微信语音条]"
        payload = {"text": prompt_txt + "回复中请勿提及音频文件。", "display_label": display, "voice_without_transcript": True}
    else:
        if len(staged_items) == 1:
            prompt_txt = f"{get_owner_title()} 从微信发来一张图片，请仅依据图片和明确的上文要求作答。目的不清时简短询问，不要自行查找其他资料或执行操作。"
            disp = "[微信图片]"
        else:
            prompt_txt = f"{get_owner_title()} 从微信连发了 {len(staged_items)} 张图片，请一并结合上下文综合分析回答。"
            disp = f"[微信图片×{len(staged_items)}]"
        payload = {"text": prompt_txt, "display_label": disp}

    payload["attachments"] = att_payload
    full_payload = {"source": "wechat", **payload}
    if chat := _chat_scope(user_key, secret_token):
        full_payload.update(interactive_chat=chat, owner_text=clean_q, material_only=not clean_q)
    targets = {item["target"] for item in staged_items if "target" in item}
    if len(targets) > 1:
        return "附件分属不同任务，请单独发送需要一起处理的资料。"
    if len(audio_items) == 1 and "control_for" in audio_items[0]:
        full_payload["control_for"] = audio_items[0]["control_for"]
    if targets:
        # An explicitly empty target means the file arrived outside a live turn.
        # A legacy sender omitting append_to still gets the old lookup behavior.
        full_payload["append_to"] = next(iter(targets))
    if full_payload.get("append_to"):
        if not clean_q and not audio_items:
            full_payload["display_label"] = f"[微信补充附件×{len(staged_items)}]"
    raw = json.dumps(full_payload, ensure_ascii=False).encode("utf-8")
    desk = _try_forward_to_desktop(raw, secret_token, timeout_sec=255, is_wechat=True)
    if full_payload.get("append_to") or full_payload.get("control_for"):
        if desk and (desk.get("async_handoff") or desk.get("reply")):
            return read_desktop_wechat_reply(desk)
        return "无法确认本机是否收到补充资料，请先核对任务结果。"
    has_image = any(
        it.get("kind") == "image" or str(it.get("ext") or "").lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
        for it in staged_items
    )
    if desk is None and _SENTINEL.is_online() and _should_auto_wake_desktop(
        clean_q,
        require_desktop=has_image or (bool(audio_items) and not clean_q),
        has_attachments=True,
    ):
        desk = _try_wake_desktop_and_retry(raw, secret_token, is_wechat=True)
    if desk and (desk.get("async_handoff") or desk.get("reply")):
        return read_desktop_wechat_reply(desk)

    if audio_items and not clean_q:
        return wecom_voice.OFFLINE
    offline_items = [it for it in staged_items if it not in audio_items]
    if not offline_items:
        return _cloud_deepseek_fallback(clean_q, raw_user_text=clean_q)
    return _cloud_offline_attachments_fallback(clean_q, offline_items)


def _schedule_stage_ack_locked(user_key: str, basket: _StageBasket) -> None:
    if basket.ack_timer is not None:
        basket.ack_timer.cancel()

    generation = basket.generation

    def _fire_ack() -> None:
        msg = ""
        with _STAGE_LOCK:
            b = _WECOM_STAGE.get(user_key)
            if b is not basket or b.generation != generation or b.ack_timer is not t or not b.ack_recent_names:
                return
            b.ack_timer = None
            recent = list(b.ack_recent_names)
            b.ack_recent_names.clear()
            count = len(b.items)
        if len(recent) == 1:
            r_name, r_kind = recent[0]
            if r_kind == "image":
                msg = f"📎 已暂存图片（当前共 {count} 个待处理附件）。请继续发其他文件，或直接打字告诉我怎么处理。"
            else:
                msg = f"📎 已暂存《{r_name}》（当前共 {count} 个待处理附件）。请继续发其他文件，或直接打字告诉我怎么处理。"
        else:
            if all(k == "image" for _, k in recent):
                msg = f"📎 已暂存 {len(recent)} 张图片（当前共 {count} 个待处理附件）。请继续发其他文件，或直接打字告诉我怎么处理。"
            else:
                first_name = next((n for n, k in recent if k == "file"), recent[0][0])
                msg = f"📎 已暂存《{first_name}》等 {len(recent)} 个附件（当前共 {count} 个待处理附件）。请继续发其他文件，或直接打字告诉我怎么处理。"
        if msg:
            try:
                send_wechat(_primary_agent_name(), msg)
            except Exception:
                pass

    t = threading.Timer(STAGE_ACK_DEBOUNCE_SEC, _fire_ack)
    t.daemon = True
    basket.ack_timer = t
    t.start()


def _schedule_image_burst_locked(user_key: str, basket: _StageBasket, secret_token: str) -> None:
    if basket.burst_timer is not None:
        basket.burst_timer.cancel()

    generation = basket.generation
    live = not basket.hold_mode and all(x.get("target") for x in basket.items + basket.burst_images)

    def _fire_burst() -> None:
        with _STAGE_LOCK:
            b = _WECOM_STAGE.get(user_key)
            if b is not basket or b.generation != generation or b.burst_timer is not t or not (b.items or b.burst_images):
                return
            b.burst_timer = None
            if b.hold_mode or (b.items and not live):
                # 窗口期内老板发了文件或开启了暂存模式：并入暂存篮等文字指令
                b.items.extend(b.burst_images)
                b.burst_images.clear()
                return
            burst = [*b.items, *b.burst_images]
            b.clear_all()
        try:
            ans = _answer_with_staged_attachments("", burst, secret_token, user_key=user_key)
            if ans:
                send_wechat(_primary_agent_name(), ans)
        except Exception as exc:
            send_wechat(_primary_agent_name(), f"抱歉，{get_owner_title()}，处理刚才的图片时遇到异常：{exc}")

    t = threading.Timer(min(0.35, IMAGE_BURST_DEBOUNCE_SEC) if live else IMAGE_BURST_DEBOUNCE_SEC, _fire_burst)
    t.daemon = True
    basket.burst_timer = t
    t.start()


def _reserve_media(info: dict, secret_token: str = ""):
    """Register arrival before starting a worker. A slow fetch must not split one turn."""
    kind = (info.get("MsgType") or "").strip().lower()
    if kind not in ("image", "file") or not (info.get("MediaId") or "").strip():
        return None
    user_key = (info.get("FromUserName") or "default").strip() or "default"
    with _STAGE_LOCK:
        basket = _WECOM_STAGE.setdefault(user_key, _StageBasket())
        now = time.monotonic()
        _prune_basket_if_expired_locked(basket, now)
        if len(basket.items) + len(basket.burst_images) >= STAGE_MAX_FILES:
            return (basket, None)
        basket.cancel_timers()
        basket.seq += 1
        item = {"ready": threading.Event(), "seq": basket.seq, "kind": kind, "ts": now}
        if kind == "file" or basket.hold_mode or basket.items:
            basket.items.extend(basket.burst_images)
            basket.burst_images.clear()
            basket.items.append(item)
        else:
            basket.burst_images.append(item)
        basket.updated_at = now
        held = basket.hold_mode
        item["target"] = ""
    # Reserve ordering before probing. The webhook has already been acknowledged.
    # No tunnel I/O under the basket lock, and no re-probe by a delayed worker.
    if not held and secret_token:
        target = _media_target(user_key, secret_token)
        with _STAGE_LOCK:
            if not item.get("held"):  # Explicit hold may have detached this batch meanwhile.
                item["target"] = target
    return basket, item


def _receive_media(info, user_key, reservation, secret_token):
    if reservation is None:
        return
    basket, item = reservation
    if item is None:
        send_wechat(_primary_agent_name(), f"单批最多接收 {STAGE_MAX_FILES} 个附件，超出部分未接收。")
        return
    media_id = info["MediaId"].strip()
    try:
        raw = _wecom_fetch_media(media_id)
        stem = "image" if item["kind"] == "image" else "attachment"
        name, ext = _resolve_wecom_attachment_name(info, media_id, raw, stem, seq=item["seq"])
    except Exception:
        raw = b""
    with _STAGE_LOCK:
        pending = basket.items + basket.burst_images
        owned = _WECOM_STAGE.get(user_key) is basket and item in pending
        if raw and (not owned or sum(len(i.get("raw_bytes", b"")) for i in pending) + len(raw) <= STAGE_MAX_BYTES):
            item.update(raw_bytes=raw, name=name, ext=ext)
        item["ready"].set()
        if not owned:
            # Already owned by the caption, cancelled, or expired. Never re-arm a timer.
            return
        if not item.get("raw_bytes"):
            basket.clear_all()
        else:
            basket.updated_at = time.monotonic()
            if basket.items:
                basket.ack_recent_names.append((name, item["kind"]))
            if any(not i.get("raw_bytes") for i in pending):
                return
            if basket.items and (basket.hold_mode or not all(i.get("target") for i in pending)):
                _schedule_stage_ack_locked(user_key, basket)
            else:
                _schedule_image_burst_locked(user_key, basket, secret_token)
            return
    send_wechat(_primary_agent_name(), _MEDIA_RETRY)


def _reserve_control(info, secret_token):
    """Pin short-lived control scope before queuing any speech or control work."""
    from core.turn_feedback import is_turn_stop, review_token
    voice = (info.get("MsgType") or "").strip().lower() == "voice"
    text = (info.get("Recognition" if voice else "Content") or "").strip()
    if (voice and not text) or is_turn_stop(text) or review_token(text):
        return _turn_targets((info.get("FromUserName") or "").strip() or "default", secret_token)
    return "", ""


def _process_wecom_message(info: dict, secret_token: str, *, reservation=None, control_scope=None) -> None:
    """统一处理企微回调解密后的消息（支持多文件/多图攒齐暂存、相册连发去抖聚合与文字一键打包触发）。"""
    msg_type = (info.get("MsgType") or "").strip().lower()
    if msg_type not in _WECOM_MESSAGE_TYPES:
        return
    if msg_type in _VIDEO_TYPES:
        send_wechat(_primary_agent_name(), _VIDEO_UNAVAILABLE_REPLY)
        return
    user_key = (info.get("FromUserName") or "default").strip() or "default"

    if msg_type in ("file", "image"):
        _receive_media(info, user_key, reservation or _reserve_media(info, secret_token), secret_token)
        return

    from core.turn_feedback import is_turn_stop, review_token
    user_q = (info.get("Content" if msg_type == "text" else "Recognition") or "").strip()
    target, control = control_scope or _reserve_control(info, secret_token)
    if is_turn_stop(user_q):
        if ans := _stop_turn(user_key, secret_token, control):
            send_wechat(_primary_agent_name(), ans)
        return
    if review_token(user_q):
        # Voice recognition and typed controls share the one-shot owner protocol.
        chat = _chat_scope(user_key, secret_token)
        ack = None
        if chat and control:
            body = dict(text=user_q, source="wechat", interactive_chat=chat, control_for=control)
            ack = _try_forward_to_desktop(json.dumps(body).encode(), secret_token, timeout_sec=30, is_wechat=True)
        if not ack or not ack.get("async_handoff"):
            send_wechat(_primary_agent_name(), "本会话没有匹配的有效授权，未执行操作。" if not control or ack
                        else "未收到电脑回执，请核对任务状态。")
        return

    # Recognized account commands never take ownership of a pending image/file batch.
    if msg_type == "text" or (user_q and access_reference(extract_trusted_header(user_q))):
        if not user_q:
            return
        control_text = extract_trusted_header(user_q)
        if _is_full_wake_command(control_text):
            if _is_desktop_tunnel_alive():
                send_wechat(_primary_agent_name(), f"⚡ 电脑端 HUD 已在线，当前可直接走满血主脑，{get_owner_title()}。")
                return
            if not _SENTINEL.is_online():
                send_wechat(
                    _primary_agent_name(),
                    "⚠ 本机 Wake Sentinel 离线。请用 UU 远程解锁桌面并保持 Sentinel 运行。",
                )
                return
            send_wechat(_primary_agent_name(), "⚡ 正在启动本机代理客户端与 HUD。")
            res = _wake_desktop_via_sentinel(timeout_sec=35.0, tunnel_wait_sec=10.0)
            if res.get("ok") and res.get("tunnel_ready"):
                send_wechat(_primary_agent_name(), "✅ 本机隧道已就绪，可以使用高阶模型与本机控制。")
            elif res.get("ok"):
                send_wechat(_primary_agent_name(), "✅ 本机 HUD 已启动，正在建立 SSH 隧道。")
            else:
                send_wechat(_primary_agent_name(), f"❌ 远程拉起失败：{res.get('error', 'unknown_error')}")
            return
        if _STAGE_HOLD_RE.match(control_text):
            with _STAGE_LOCK:
                basket = _WECOM_STAGE.setdefault(user_key, _StageBasket())
                now = time.monotonic()
                _prune_basket_if_expired_locked(basket, now)
                if basket.burst_timer is not None:
                    basket.burst_timer.cancel()
                    basket.burst_timer = None
                if basket.burst_images:
                    basket.items.extend(basket.burst_images)
                    basket.burst_images.clear()
                for item in basket.items:
                    item.update(target="", held=True)
                basket.hold_mode = True
                basket.updated_at = now
            send_wechat(
                _primary_agent_name(),
                "👌 已开启多文件暂存（10分钟内有效），您尽管把文件和图片一个个发过来，发完后直接打字告诉我怎么处理就行（发「清空」可取消）。",
            )
            return

        if _STAGE_CLEAR_RE.match(control_text):
            with _STAGE_LOCK:
                basket = _WECOM_STAGE.get(user_key)
                if basket is not None:
                    basket.clear_all()
            send_wechat(_primary_agent_name(), "🗑 已清空暂存的附件。")
            return
    else:  # voice
        media_id = (info.get("MediaId") or "").strip()
        if not user_q and not media_id:
            send_wechat(_primary_agent_name(), wecom_voice.UNREADABLE)
            return
        if control:
            # A spoken control is separate from any staged file collection.
            staged, claimed_basket, generation = [], None, 0
        else:
            staged, claimed_basket, generation = _take_staged_attachments(user_key)
        if staged is None:
            send_wechat(_primary_agent_name(), _MEDIA_RETRY)
            return
        if media_id and not user_q:
            try:
                raw_audio = _wecom_fetch_media(media_id)
                if not raw_audio:
                    raise ValueError("empty voice media")
                audio, ext = wecom_voice.desktop_audio(raw_audio)
                staged.append({"name": f"voice_{int(time.time())}{ext}", "ext": ext, "raw_bytes": audio, "kind": "audio", "target": target, "control_for": control})
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
                if not user_q:
                    with _STAGE_LOCK:
                        basket = _WECOM_STAGE.get(user_key)
                        if staged and basket is not None and basket is claimed_basket and basket.generation == generation and not basket.updated_at:
                            basket.items.extend(staged)
                            basket.updated_at = time.monotonic()
                    send_wechat(_primary_agent_name(), f"暂时未能读取这条语音，{get_owner_title()}。请重发语音或发文字指令。")
                    return
        if staged:
            ans = _answer_with_staged_attachments(user_q, staged, secret_token, is_voice_recog=bool(user_q), user_key=user_key)
        else:
            payload = _attach_pending_mail_hint(user_q)
            payload["display_label"] = f"🎙 {user_q}"
            ans = _answer_payload_unified(payload, user_q, secret_token, user_key=user_key)
        if ans:
            send_wechat(_primary_agent_name(), ans)
        return

    # 模型管理口令保留暂存附件，供后续任务使用。
    if (cloud_standby_brain.parse_cloud_brain_command(control_text)
            or parse_standalone_mode_switch(control_text) is not None):
        staged_cnt = 0
        with _STAGE_LOCK:
            basket = _WECOM_STAGE.get(user_key)
            if basket is not None:
                now = time.monotonic()
                _prune_basket_if_expired_locked(basket, now)
                staged_cnt = len(basket.items) + len(basket.burst_images)
                if staged_cnt > 0:
                    basket.updated_at = now
        payload = {"text": user_q} if access_reference(control_text) else _attach_pending_mail_hint(user_q)
        ans = _answer_payload_unified(payload, user_q, secret_token, require_desktop=False)
        if ans and staged_cnt > 0 and "暂存" not in ans:
            ans = f"{ans}\n（当前暂存的 {staged_cnt} 个附件继续保留，请直接发送处理指令。）"
        if ans:
            send_wechat(_primary_agent_name(), ans)
        return

    staged, _, _ = _take_staged_attachments(user_key)
    if staged is None:
        send_wechat(_primary_agent_name(), _MEDIA_RETRY)
        return
    if staged:
        ans = _answer_with_staged_attachments(user_q, staged, secret_token, user_key=user_key)
    else:
        ans = _answer_payload_unified(_attach_pending_mail_hint(user_q), user_q, secret_token, user_key=user_key)

    if ans:
        send_wechat(_primary_agent_name(), ans)


def _attach_pending_mail_hint(user_text: str) -> dict:
    """若云端存在尚未闭环的重要邮件提醒，向主脑静默附带一行已脱敏上下文，使老板随口回一句「同步/过了/没事」即可闭环更新面板。"""
    payload: dict = {"text": user_text, "display_label": user_text}
    try:
        pending = get_active_pending_followups()
    except Exception:
        pending = []
    if not pending:
        return payload

    notes: list[str] = []
    for it in pending[-2:]:
        hm = str(it.get("notified_at") or "")[11:16] or "稍早"
        subj = str(it.get("subject") or it.get("rule_label") or "关键来信")
        summ = str(it.get("summary") or "")[:90]
        asked = "已轻问过" if int(it.get("followup_count") or 0) > 0 else "刚推提醒"
        notes.append(f"{hm}「{subj}」（大意：{summ}；{asked}）")

    hint = (
        "【云端待闭环重要邮件上下文：" + "；".join(notes) + "。"
        "仅当老板本句是在回应上述邮件结果时，请直接据实修改 TODAY.md/vault 并 --sync-change（若老板说不用管/没事，调用 heartbeat.py --ack-mail 消掉）；"
        "若老板在说其他话题则正常作答，勿生硬打断。】\n"
    )
    payload["text"] = hint + user_text
    return payload


def make_cloud_handler(secret_token: str, guard: _RateGuard, conn_guard: _ConnectionGuard | None = None, *, peer_hub=None):
    active_conn_guard = conn_guard or _ConnectionGuard()
    relay = PeerHub() if peer_hub is None else peer_hub
    class CloudHandler(BaseHTTPRequestHandler):
        timeout = 20

        def log_message(self, fmt: str, *args) -> None:
            return

        def handle(self) -> None:
            client_ip = self.client_address[0] if self.client_address else ""
            if not active_conn_guard.try_acquire(client_ip):
                _record_waf_event(client_ip, 429, "CONN", "/conn-limit")
                try:
                    body = b'{"ok":false,"error":"too_many_active_connections"}'
                    hdr = (
                        b"HTTP/1.1 429 Too Many Requests\r\n"
                        b"Content-Type: application/json; charset=utf-8\r\n"
                        b"Connection: close\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    )
                    self.connection.settimeout(2.0)
                    self.connection.sendall(hdr + body)
                except Exception:
                    pass
                return
            try:
                super().handle()
            finally:
                active_conn_guard.release(client_ip)

        def send_response(self, code: int, message: str | None = None) -> None:
            super().send_response(code, message)
            if code in (401, 403, 429):
                client_ip = self.client_address[0] if self.client_address else ""
                _record_waf_event(
                    client_ip,
                    code,
                    getattr(self, "command", "-"),
                    getattr(self, "path", "-"),
                )

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_text(self, code: int, text: str) -> None:
            raw = text.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _drain_small(self) -> None:
            try:
                n = int(self.headers.get("Content-Length") or "0")
                if 0 < n <= 65536:
                    self.rfile.read(n)
            except Exception:
                pass

        def _reject_plain_mobile(self, clean):
            protected = clean in {"/ask", "/mail-resolve", "/sentinel/ack", "/sentinel/status", "/sentinel/poll"}
            proxy = clean.startswith("/wecom/") and clean != "/wecom/callback"
            if (protected or proxy) and not isinstance(self.connection, ssl.SSLSocket):
                self._drain_small()
                self.close_connection = True
                self._send_json(426, {"ok": False, "error": "HTTPS required. 请升级到 HTTPS 入口。"})
                return True
            return False

        def _verify_token(self) -> bool:
            if not isinstance(self.connection, ssl.SSLSocket):
                return False
            auth = (self.headers.get("Authorization") or "").strip()
            candidate = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if not candidate:
                candidate = (self.headers.get("X-Jarvis-Token") or "").strip()
            return bool(candidate) and hmac.compare_digest(candidate, secret_token)

        def _handle_wecom_callback_get(self) -> None:
            load_dotenv()
            cb_tok = os.environ.get("WECOM_CALLBACK_TOKEN", "").strip()
            cb_aes = os.environ.get("WECOM_ENCODING_AES_KEY", "").strip()
            corp_id = os.environ.get("WECOM_CORP_ID", "").strip()
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                plain = verify_echostr(
                    token=cb_tok,
                    encoding_aes_key=cb_aes,
                    corp_id=corp_id,
                    msg_signature=(qs.get("msg_signature") or [""])[0],
                    timestamp=(qs.get("timestamp") or [""])[0],
                    nonce=(qs.get("nonce") or [""])[0],
                    echostr=(qs.get("echostr") or [""])[0],
                )
                self._send_text(200, plain)
            except Exception as exc:
                self._send_text(403, f"verify_failed: {exc}")

        def _handle_wecom_callback_post(self) -> None:
            load_dotenv()
            cb_tok = os.environ.get("WECOM_CALLBACK_TOKEN", "").strip()
            cb_aes = os.environ.get("WECOM_ENCODING_AES_KEY", "").strip()
            corp_id = os.environ.get("WECOM_CORP_ID", "").strip()
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            length = int(self.headers.get("Content-Length") or "0")
            raw_xml = self.rfile.read(length) if 0 < length <= 2 * 1024 * 1024 else b""
            self._send_text(200, "success")
            if not raw_xml:
                return
            try:
                info = parse_encrypted_post(
                    token=cb_tok,
                    encoding_aes_key=cb_aes,
                    corp_id=corp_id,
                    msg_signature=(qs.get("msg_signature") or [""])[0],
                    timestamp=(qs.get("timestamp") or [""])[0],
                    nonce=(qs.get("nonce") or [""])[0],
                    raw_xml=raw_xml,
                )
            except Exception:
                return
            from scripts.cloud_vault_runtime import accepts_primary_message

            if not info or not accepts_primary_message(info, os.environ):
                return
            msg_id = str(info.get("MsgId") or "").strip()
            if msg_id:
                with _WECOM_SEEN_LOCK:
                    if msg_id in _WECOM_SEEN_MSG_IDS:
                        return
                    _WECOM_SEEN_MSG_IDS.append(msg_id)
            msg_type = (info.get("MsgType") or "").strip().lower()
            if msg_type not in _WECOM_MESSAGE_TYPES or relay.intercept_primary(info):
                return

            reservation = _reserve_media(info, secret_token)
            control_scope = _reserve_control(info, secret_token)

            def _bg_reply() -> None:
                try:
                    _process_wecom_message(info, secret_token, reservation=reservation, control_scope=control_scope)
                except Exception as exc:
                    send_wechat(_primary_agent_name(), f"抱歉，{get_owner_title()}，处理刚才的消息时遇到异常：{exc}")

            threading.Thread(target=_bg_reply, daemon=True).start()

        def _forward_dl(self) -> None:
            """代理转发本机 app/.outbox 临时加密图片/文件下载链接（云端直连链路）。"""
            try:
                req = urllib.request.Request(f"{DESKTOP_TUNNEL_BASE}{self.path}", method="GET")
                with _DIRECT.open(req, timeout=20) as resp:
                    raw = resp.read()
                    self.send_response(resp.status)
                    for hk in ("Content-Type", "Content-Disposition"):
                        hv = resp.headers.get(hk)
                        if hv:
                            self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
            except urllib.error.HTTPError as exc:
                self._send_json(exc.code, {"ok": False, "error": "expired_or_not_found"})
            except Exception:
                self._send_json(503, {"ok": False, "error": "desktop_offline"})

        def _forward_wecom(self, method: str) -> None:
            client_ip = self.client_address[0]
            ok_rate, msg = guard.allow(client_ip)
            if not ok_rate:
                self._drain_small()
                self._send_json(429, {"errcode": 429, "errmsg": msg})
                return
            authed = self._verify_token()
            guard.record_auth(client_ip, authed)
            if not authed:
                self._drain_small()
                self._send_json(401, {"errcode": 401, "errmsg": "unauthorized wecom proxy"})
                return

            sub_path = self.path[len("/wecom") :]
            if not sub_path.startswith("/cgi-bin/"):
                self._drain_small()
                self._send_json(403, {"errcode": 403, "errmsg": "forbidden path"})
                return

            length = int(self.headers.get("Content-Length") or "0")
            if length > 22 * 1024 * 1024:
                self._send_json(413, {"errcode": 413, "errmsg": "payload too large"})
                return
            body = self.rfile.read(length) if length > 0 else None
            headers = {}
            ctype = self.headers.get("Content-Type")
            if ctype:
                headers["Content-Type"] = ctype

            req = urllib.request.Request(f"{WECOM_ORIGIN}{sub_path}", data=body, headers=headers, method=method)
            try:
                with _DIRECT.open(req, timeout=45) as resp:
                    raw = resp.read()
                    self.send_response(resp.status)
                    self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
            except Exception as exc:
                self._send_json(502, {"errcode": 502, "errmsg": f"wecom upstream error: {exc}"})

        def _forward_worker_gateway(self, method: str, clean: str) -> None:
            """在 BoundedSemaphore(12) 保护下将企微应用 #2 回调与 /check /wdl /wup 流式反代至 127.0.0.1:18444."""
            self.close_connection = True
            real_client_ip = str(self.client_address[0]) if self.client_address else "unknown"
            if not _WORKER_SEM.acquire(blocking=False):
                self._drain_small()
                self._send_json(503, {"ok": False, "error": "worker_gateway_busy"})
                return
            try:
                if self.headers.get("Transfer-Encoding"):
                    self._send_json(400, {"ok": False, "error": "chunked_not_allowed"})
                    return
                if clean == "/wecom-worker-callback" and method == "POST":
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0 or length > 2 * 1024 * 1024:
                        self._send_text(413, "invalid_length")
                        return
                    raw_body = self.rfile.read(length)
                    conn = http.client.HTTPConnection("127.0.0.1", WORKER_GATEWAY_PORT, timeout=1.0)
                    try:
                        conn.connect()
                        if conn.sock is not None:
                            conn.sock.settimeout(3.0)
                        hdrs = {
                            "Content-Length": str(len(raw_body)),
                            "Connection": "close",
                            "X-Real-Client-IP": real_client_ip,
                        }
                        if self.headers.get("Content-Type"):
                            hdrs["Content-Type"] = self.headers["Content-Type"]
                        conn.request("POST", self.path, body=raw_body, headers=hdrs)
                        resp = conn.getresponse()
                        resp_b = resp.read(65536)
                        if resp.status < 500:
                            self.send_response(resp.status)
                            self.send_header("Content-Type", resp.getheader("Content-Type", "text/plain; charset=utf-8"))
                            self.send_header("Content-Length", str(len(resp_b)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(resp_b)
                            return
                    except Exception:
                        pass
                    finally:
                        conn.close()
                    _spool_worker_callback(self.path, raw_body)
                    self._send_text(200, "success")
                    return

                length = int(self.headers.get("Content-Length") or "0") if method == "POST" else 0
                if method == "POST" and (length <= 0 or length > 30 * 1024 * 1024):
                    self._send_json(413, {"ok": False, "error": "payload_must_be_within_30mb"})
                    return
                self.connection.settimeout(30.0)
                deadline = time.monotonic() + 120.0
                conn = http.client.HTTPConnection("127.0.0.1", WORKER_GATEWAY_PORT, timeout=3.0)
                try:
                    conn.connect()
                    if conn.sock is not None:
                        conn.sock.settimeout(45.0)
                    conn.putrequest(method, self.path)
                    conn.putheader("Connection", "close")
                    conn.putheader("X-Real-Client-IP", real_client_ip)
                    if method == "POST":
                        conn.putheader("Content-Length", str(length))
                    for hk in ("Content-Type", "X-Filename", "X-Note", "Accept-Language"):
                        hv = self.headers.get(hk)
                        if hv:
                            conn.putheader(hk, hv)
                    conn.endheaders()
                    rem = length
                    send_err: Exception | None = None
                    while rem > 0:
                        if time.monotonic() > deadline:
                            raise TimeoutError("worker_proxy_upload_deadline")
                        chunk = self.rfile.read(min(65536, rem))
                        if not chunk:
                            break
                        rem -= len(chunk)
                        if send_err is None:
                            try:
                                conn.send(chunk)
                            except OSError as exc:
                                send_err = exc
                    resp = conn.getresponse()
                    self.send_response(resp.status)
                    for hk in ("Content-Type", "Content-Length", "Content-Disposition"):
                        hv = resp.getheader(hk)
                        if hv:
                            self.send_header(hk, hv)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        if time.monotonic() > deadline:
                            break
                        buf = resp.read(65536)
                        if not buf:
                            break
                        self.wfile.write(buf)
                except Exception:
                    try:
                        self._send_json(503, {"ok": False, "error": "worker_gateway_unavailable"})
                    except Exception:
                        pass
                finally:
                    conn.close()
            finally:
                _WORKER_SEM.release()

        def do_GET(self) -> None:
            clean = self.path.split("?", 1)[0].rstrip("/")
            if relay.dispatch(self, "GET", clean) or self._reject_plain_mobile(clean):
                return
            client_ip = self.client_address[0] if self.client_address else ""
            if clean == "/health":
                if not guard.allow_public_http(client_ip):
                    self._send_json(429, {"ok": False, "error": "rate_limited"})
                    return
                self._send_json(200, {"ok": True, "node": "jarvis-hangzhou-ecs"})
                return
            if clean == "/sentinel/poll":
                authed = self._verify_token()
                guard.record_auth(client_ip, authed)
                if not authed:
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                try:
                    self.connection.settimeout(40.0)
                except Exception:
                    pass
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                host_name = (qs.get("host") or [""])[0]
                cmd = _SENTINEL.poll(host=host_name, timeout=25.0)
                try:
                    self._send_json(200, {"ok": True, "cmd": cmd})
                    _SENTINEL.touch()
                except OSError:
                    _SENTINEL.mark_disconnected()
                return
            if clean == "/sentinel/status":
                authed = self._verify_token()
                guard.record_auth(client_ip, authed)
                if not authed:
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                self._send_json(200, {"ok": True, **_SENTINEL.status_dict()})
                return
            if clean in ("/wecom-callback", "/wecom/callback"):
                self._handle_wecom_callback_get()
                return
            if (
                clean == "/wecom-worker-callback"
                or clean == "/check"
                or self.path.startswith("/check/")
                or self.path.startswith("/check?")
                or self.path.startswith("/wdl/")
                or (self.path.startswith("/wup/") and clean != "/wup/issue")
            ):
                if clean != "/wecom-worker-callback" and not self.path.startswith(("/check/status/", "/wup/status/")):
                    if not guard.allow_public_http(client_ip):
                        self._send_json(429, {"ok": False, "error": "rate_limited"})
                        return
                self._forward_worker_gateway("GET", clean)
                return
            if self.path.startswith("/dl/"):
                if not guard.allow_public_http(client_ip):
                    self._send_json(429, {"ok": False, "error": "rate_limited"})
                    return
                self._forward_dl()
                return
            if self.path.startswith("/wecom/"):
                self._forward_wecom("GET")
                return
            if not guard.allow_public_http(client_ip):
                self._send_json(429, {"ok": False, "error": "rate_limited"})
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            clean = self.path.split("?", 1)[0].rstrip("/")
            if relay.dispatch(self, "POST", clean) or self._reject_plain_mobile(clean):
                return
            if clean in ("/wecom-callback", "/wecom/callback"):
                self._handle_wecom_callback_post()
                return
            if (
                clean == "/wecom-worker-callback"
                or clean == "/check"
                or self.path.startswith("/check/")
                or (self.path.startswith("/wup/") and clean != "/wup/issue")
            ):
                self._forward_worker_gateway("POST", clean)
                return
            if self.path.startswith("/wecom/"):
                self._forward_wecom("POST")
                return

            if clean == "/context/sync":
                from core.secure_relay import UPGRADE
                self._drain_small()
                self.close_connection = True
                self._send_json(426, {"ok": False, "error": UPGRADE})
                return

            if clean == "/sentinel/ack":
                client_ip = self.client_address[0] if self.client_address else ""
                authed = self._verify_token()
                guard.record_auth(client_ip, authed)
                if not authed:
                    self._drain_small()
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw_b = self.rfile.read(length) if 0 < length <= 16384 else b"{}"
                try:
                    req_d = json.loads(raw_b.decode("utf-8", errors="replace"))
                    if not isinstance(req_d, dict):
                        req_d = {}
                except Exception:
                    req_d = {}
                cmd_id = str(req_d.get("id") or "").strip()
                _SENTINEL.ack(cmd_id, req_d)
                self._send_json(200, {"ok": True})
                return

            if clean == "/mail-resolve":
                client_ip = self.client_address[0]
                ok_rate, reason = guard.allow(client_ip)
                if not ok_rate:
                    self._drain_small()
                    self._send_json(429, {"ok": False, "error": reason})
                    return
                authed = self._verify_token()
                guard.record_auth(client_ip, authed)
                if not authed:
                    self._drain_small()
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw_b = self.rfile.read(length) if 0 < length <= 8192 else b"{}"
                try:
                    req_d = json.loads(raw_b.decode("utf-8", errors="replace"))
                    kw = str(req_d.get("keyword") or "all").strip()
                except Exception:
                    kw = "all"
                done = resolve_pending_followups(kw, reason="remote_ack")
                self._send_json(200, {"ok": True, "resolved": len(done), "items": done})
                return

            if clean != "/ask":
                client_ip = self.client_address[0] if self.client_address else ""
                self._drain_small()
                if not guard.allow_public_http(client_ip):
                    self._send_json(429, {"ok": False, "reply": "请求过于频繁，已触发限流保护。"})
                    return
                self._send_json(404, {"ok": False, "reply": "接口路径无效。"})
                return

            client_ip = self.client_address[0]
            ok_rate, reason = guard.allow(client_ip)
            if not ok_rate:
                self._drain_small()
                self._send_json(429, {"ok": False, "reply": reason})
                return

            authed = self._verify_token()
            guard.record_auth(client_ip, authed)
            if not authed:
                self._drain_small()
                self._send_json(401, {"ok": False, "reply": "鉴权失败(401)：请核对 Token。"})
                return

            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > MAX_ASK_BODY_BYTES:
                self._send_json(413, {"ok": False, "reply": "请求体超过 28MB 批量上限。"})
                return
            raw_body = self.rfile.read(length)

            desk = _try_forward_to_desktop(raw_body, secret_token)
            if desk is not None:
                self._send_json(200 if desk.get("ok") else 500, desk)
                return

            try:
                payload = json.loads(raw_body.decode("utf-8", errors="replace"))
                text = str(payload.get("text") or "").strip()
                raw_atts = payload.get("attachments") if isinstance(payload.get("attachments"), list) else []
                offline_items: list[dict] = []
                for idx, it in enumerate(raw_atts[:16]):
                    if not isinstance(it, dict):
                        continue
                    b64_s = str(it.get("b64") or it.get("data") or "").strip()
                    if not b64_s:
                        continue
                    if "," in b64_s:
                        b64_s = b64_s.split(",", 1)[1]
                    raw_b = base64.b64decode(b64_s)
                    nm = sanitize_attachment_filename(
                        str(it.get("name") or it.get("filename") or f"attachment_{idx + 1}"),
                        fallback_ext=str(it.get("ext") or ""),
                    )
                    offline_items.append({"name": nm, "ext": Path(nm).suffix.lower(), "raw_bytes": raw_b})

                if not text and not offline_items:
                    self._send_json(400, {"ok": False, "reply": f"未收到有效文字或附件内容，{get_owner_title()}。"})
                    return
                if offline_items:
                    reply = _cloud_offline_attachments_fallback(text, offline_items)
                else:
                    reply = _cloud_deepseek_fallback(text, raw_user_text=text)
                append_blackbox("云端关机顶班应答", f"- ip: `{client_ip}`\n- q: {text[:100]}\n- a: {reply}")
                self._send_json(200, {"ok": True, "cloud_standby": True, "reply": reply})
            except Exception as exc:
                self._send_json(500, {"ok": False, "reply": f"云端顶班异常：{exc}"})

    return CloudHandler


def _is_desktop_tunnel_alive() -> bool:
    """毫秒探测本机 :47292 反向隧道是否在线，避免本机开机时与云端重复推定点提醒。"""
    try:
        ping = urllib.request.Request(f"{DESKTOP_TUNNEL_BASE}/health", method="GET")
        with _DIRECT.open(ping, timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _start_reminder_ticker() -> None:
    """后台每 20 秒静默检查到期定点/周期提醒（本机离线时由云端 24h 接管推送）。"""
    def _loop() -> None:
        from scripts.cloud_vault_runtime import tick_vault_reminders
        from scripts.cloud_member_alarms import tick_members

        while True:
            try:
                # Ownership belongs to the accepted revision, independent of SSH reachability.
                tick_vault_reminders(_primary_vault(), require_handoff=True)
            except Exception:
                pass
            if _CLOUD_RELAY:
                try:
                    tick_members(_CLOUD_RELAY)
                except (OSError, RuntimeError, ValueError):
                    pass
            time.sleep(20)

    threading.Thread(target=_loop, name="JarvisRemindTicker", daemon=True).start()


def _refresh_cloud_models():
    from core import api_catalog

    while True:
        api_catalog.schedule(cloud_standby_brain.discovery_specs)
        time.sleep(api_catalog.RETRY + 5)


def main() -> int:
    global _CLOUD_RELAY
    from scripts.cloud_vault_runtime import configure_private_roots
    from scripts.notify_wechat import bind_cloud_owner

    load_dotenv()
    configure_private_roots(os.environ)
    bind_cloud_owner(os.environ.get("WECOM_TO_USER", "").strip())
    token = os.environ.get("JARVIS_MOBILE_TOKEN", "").strip()
    if not token:
        raise RuntimeError("缺少 JARVIS_MOBILE_TOKEN")
    guard = _RateGuard()
    conn_guard = _ConnectionGuard()
    relay = PeerHub()
    relay._ensure()
    _CLOUD_RELAY = relay
    relay.resume_outbox()
    handler_cls = make_cloud_handler(token, guard, conn_guard, peer_hub=relay)
    _start_reminder_ticker()
    threading.Thread(target=_refresh_cloud_models, name="CloudModelRefresh", daemon=True).start()
    _start_port(80, handler_cls)
    tls_cert = ROOT_DIR / ".tls" / "cert.pem"
    tls_key = ROOT_DIR / ".tls" / "key.pem"
    if tls_cert.exists() and tls_key.exists():
        _start_port(443, handler_cls, tls=(tls_cert, tls_key))

    main_port = int(os.environ.get("JARVIS_CLOUD_PORT", "18443") or "18443")
    srv = _HardenedHTTPServer(("0.0.0.0", main_port), handler_cls)
    print(f"Jarvis Cloud Primary listening on 0.0.0.0:{main_port}", flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        relay.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
