#!/usr/bin/env python3
"""Jarvis OS — 云端常驻节点（企微双向回调与白名单代理 + 手机直连 + 关机顶班）."""

from __future__ import annotations

import base64
import hmac
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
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

from core.identity import get_agent_display_name, get_owner_title
from app.config import build_cold_start_prompt, format_wechat_body, load_dotenv  # noqa: E402
from app.doc_extract import (  # noqa: E402
    extract_attachment_text_bytes,
    sanitize_attachment_filename,
    sniff_extension_from_bytes,
)
from app.router import (  # noqa: E402
    AUDIO_EXTS,
    MODE_LABELS,
    _strip_system_wrapper,
    extract_explicit_mode,
    is_model_status_query,
    parse_new_topic_intent,
    parse_standalone_mode_switch,
)
from core.addressing import persona_pattern  # noqa: E402
from core.settings import LEGACY_PROXY_NAME  # noqa: E402
from core.triage_guard import extract_trusted_header  # noqa: E402
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.cloud_peer_hub import PeerHub  # noqa: E402
from scripts.cloud_runtime import (  # noqa: E402
    _ConnectionGuard, _HardenedHTTPServer, _RateGuard, _SentinelHub, _start_port,
    spool_worker_callback, write_waf_event,
)
from scripts.mail_watch import get_active_pending_followups, resolve_pending_followups  # noqa: E402
from scripts.notify_wechat import WECOM_ORIGIN, read_desktop_wechat_reply, send_wechat  # noqa: E402
from scripts.wecom_crypto import parse_encrypted_post, verify_echostr  # noqa: E402

DESKTOP_TUNNEL_BASE = "http://127.0.0.1:47292"
MAX_ASK_BODY_BYTES = 36 * 1024 * 1024  # 兼容 28MB+ JSON 及 25MB 原始多附件 Base64 透传
STAGE_TTL_SEC = 600.0  # 10 分钟暂存有效期
STAGE_MAX_FILES = 10
STAGE_MAX_BYTES = 25 * 1024 * 1024  # 单批上限 25MB 原始字节
STAGE_ACK_DEBOUNCE_SEC = 1.5  # 连发多文件防刷屏合并回执窗口
IMAGE_BURST_DEBOUNCE_SEC = 3.5  # 相册连发多图自动聚合并发窗口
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


_CLOUD_TURN_LOCK = threading.Lock()
_CLOUD_RECENT_TURNS: deque[tuple[float, str, str]] = deque(maxlen=6)
_CLOUD_SYNC_LOCK = threading.Lock()
CLOUD_CONTEXT_CACHE_FILE = ROOT_DIR / "memory" / ".cloud_context_cache.json"
CLOUD_ECS_TURNS_FILE = ROOT_DIR / "memory" / ".cloud_ecs_turns.json"


def _load_cloud_context_cache() -> dict:
    with _CLOUD_SYNC_LOCK:
        if not CLOUD_CONTEXT_CACHE_FILE.exists():
            return {"working_memory": "", "recent_turns": [], "reset_after_ts": 0.0}
        try:
            data = json.loads(CLOUD_CONTEXT_CACHE_FILE.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {"working_memory": "", "recent_turns": [], "reset_after_ts": 0.0}


def _save_cloud_context_cache(data: dict) -> None:
    with _CLOUD_SYNC_LOCK:
        try:
            CLOUD_CONTEXT_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            CLOUD_CONTEXT_CACHE_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass


def _load_ecs_turns_locked() -> list[dict]:
    if not CLOUD_ECS_TURNS_FILE.exists():
        return []
    try:
        data = json.loads(CLOUD_ECS_TURNS_FILE.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _append_ecs_turn(user_text: str, assistant_text: str, model: str) -> dict:
    item = {
        "uid": uuid.uuid4().hex,
        "ts": time.time(),
        "origin": "ecs",
        "channel": "mobile",
        "engine": "ecs_deepseek",
        "model": model or "deepseek-chat",
        "user_text": (user_text or "").strip(),
        "assistant_text": (assistant_text or "").strip(),
    }
    with _CLOUD_SYNC_LOCK:
        items = _load_ecs_turns_locked()
        items.append(item)
        if len(items) > 40:
            items = items[-40:]
        try:
            CLOUD_ECS_TURNS_FILE.parent.mkdir(parents=True, exist_ok=True)
            CLOUD_ECS_TURNS_FILE.write_text(
                json.dumps(items, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
    return item


def _get_ecs_turns_since(since_ts: float = 0.0) -> list[dict]:
    with _CLOUD_SYNC_LOCK:
        items = _load_ecs_turns_locked()
        return [it for it in items if isinstance(it, dict) and float(it.get("ts") or 0.0) > float(since_ts)]


def _mark_cloud_reset() -> float:
    now_ts = time.time()
    with _CLOUD_TURN_LOCK:
        _CLOUD_RECENT_TURNS.clear()
    cache = _load_cloud_context_cache()
    cache["reset_after_ts"] = now_ts
    cache["recent_turns"] = []
    _save_cloud_context_cache(cache)
    return now_ts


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
    return bool(persona_pattern(_WAKE_FULL).fullmatch(text))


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
    if require_desktop:
        return True
    q = extract_trusted_header(_strip_system_wrapper(probe_text))
    if _SLASH_HIGH_MODE_RE.match(q):
        return True
    if parse_standalone_mode_switch(q) in _HIGH_DESKTOP_MODES:
        return True
    if extract_explicit_mode(q) in _HIGH_DESKTOP_MODES:
        return True
    return bool(q and persona_pattern(_AUTO_WAKE_HINT).search(q))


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


def _take_staged_attachments(user_key: str) -> tuple[list[dict], _StageBasket | None, int]:
    with _STAGE_LOCK:
        basket = _WECOM_STAGE.get(user_key)
        if basket is None:
            return [], None, 0
        _prune_basket_if_expired_locked(basket, time.monotonic())
        items = [*basket.items, *basket.burst_images]
        basket.clear_all()
        return items, basket, basket.generation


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
    tail = f"\n（当前已暂存的 {staged_count} 个附件仍为您保留。）" if staged_count > 0 else ""
    if target_mode in _HIGH_DESKTOP_MODES:
        return (
            f"{get_owner_title()}，您的电脑当前未启动，云端顶班节点仅挂载了轻量 DeepSeek（无 Claude / GPT / Gemini 账号通道）。"
            f"需要调用高阶模型时请先唤醒电脑端 {get_agent_display_name()}；若直接用云端 DeepSeek 应急，直接发任务即可。{tail}"
        )
    return f"{get_owner_title()}，您的电脑当前未启动，云端节点当前正由轻量 DeepSeek 顶班待命，您直接发任务即可。{tail}"


def _cloud_deepseek_fallback(user_text: str, *, raw_user_text: str | None = None) -> str:
    """当本机电脑关机/休眠时，由云端节点结合 synced 账本上下文调用 DeepSeek 顶班回复（防断片失忆 & 严禁伪造高阶模型身份）。"""
    raw_query = user_text if raw_user_text is None else raw_user_text
    probe_text = extract_trusted_header(_strip_system_wrapper(raw_query))
    is_reset_cmd, reset_remainder = parse_new_topic_intent(probe_text)
    if is_reset_cmd:
        _mark_cloud_reset()
        probe_text = reset_remainder
        raw_reset, raw_remainder = parse_new_topic_intent(raw_query)
        if raw_reset:
            reset_remainder = raw_remainder
        if not reset_remainder:
            return f"已开启全新云端会话窗口（长期记忆档案仍保留），{get_owner_title()}，请讲新话题。"
        user_text = reset_remainder + user_text[len(raw_query):] if user_text.startswith(raw_query) else reset_remainder

    standalone_switch = parse_standalone_mode_switch(probe_text)
    if standalone_switch is not None:
        return _cloud_standby_standalone_switch_reply(standalone_switch)

    load_dotenv()
    model = os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat"
    if is_model_status_query(probe_text):
        sentinel_tag = (
            "本机 Wake Sentinel 在线（可启动本机代理客户端与 HUD）"
            if _SENTINEL.is_online()
            else "本机 Wake Sentinel 离线"
        )
        return (
            "当前运行端：云端顶班节点（电脑未启动或 HUD 未在线）\n"
            f"实际大脑：DeepSeek ({model}) | {sentinel_tag}\n"
            "——DeepSeek"
        )

    explicit_mode = extract_explicit_mode(probe_text)
    requested_high_mode = explicit_mode if explicit_mode in _HIGH_DESKTOP_MODES else None
    requested_label = MODE_LABELS.get(requested_high_mode, "") if requested_high_mode else ""

    api_key = os.environ.get("DOMESTIC_API_KEY", "").strip()
    if not api_key:
        return f"抱歉，{get_owner_title()}，您的电脑当前未开机，且云端未配置备用推理密钥。"
    base = os.environ.get("DOMESTIC_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")

    sys_prompt = build_cold_start_prompt("", vault_cards=[], guard_alerts=[], include_agents=False)
    sentinel_online = _SENTINEL.is_online()
    if sentinel_online:
        standby_rule = (
            "\n（当前老板家用电脑已开机且 Wake Sentinel 哨兵在线，本机代理客户端与 HUD 尚未启动，你暂时在云端用 DeepSeek 顶班。"
            f"自然衔接对话，省略【{get_agent_display_name()}】前缀，按电脑已开机的状态回答。如需本机能力，可提示老板发送“启动满血{get_agent_display_name()}”或“拉起满血”。）"
            "\n【严禁输出 [ESCALATE:...] 升档暗号：当前为云端单节点顶班，无法升档，必须直接完整作答。】"
        )
    else:
        standby_rule = (
            f"\n（当前老板电脑未开机，你正在云端顶班节点使用 DeepSeek 顶班：日常对话直接自然衔接，禁挂【{get_agent_display_name()}】前缀；"
            "若涉及改本地文件可告知开机后自动同步或调用 heartbeat.py 处理）"
            "\n【严禁输出 [ESCALATE:...] 升档暗号：当前为云端单节点顶班，无法升档，必须直接完整作答。】"
        )
    if requested_high_mode:
        standby_rule += (
            f"\n【严厉诚实红线：老板本条指定了 {requested_label}，但因电脑未开机，你实际上是云端 DeepSeek 应急节点，绝非 Claude / GPT / Gemini！"
            "严禁谎称“已为您切换至 Claude/GPT/Gemini”或冒充其他模型身份；请直接干脆地处理老板的任务正文，外层会自动附带实况说明。】"
        )
    cloud_cache = _load_cloud_context_cache()
    reset_after_ts = float(cloud_cache.get("reset_after_ts") or 0.0)
    wm_card = str(cloud_cache.get("working_memory") or "").strip()
    synced_block = f"\n\n--- [本机同步工作记忆卡] ---\n{wm_card}" if wm_card else ""

    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": sys_prompt + standby_rule + synced_block,
        }
    ]
    seen_pairs: set[tuple[str, str]] = set()
    synced_turns = cloud_cache.get("recent_turns") if isinstance(cloud_cache.get("recent_turns"), list) else []
    ecs_persisted = _get_ecs_turns_since(reset_after_ts)
    merged_ctx: list[dict] = [
        it for it in [*synced_turns, *ecs_persisted]
        if isinstance(it, dict) and float(it.get("ts") or 0.0) > reset_after_ts
    ]
    merged_ctx.sort(key=lambda x: float(x.get("ts") or 0.0))
    for it in merged_ctx[-10:]:
        u = str(it.get("user_text") or "").strip()
        a = str(it.get("assistant_text") or "").strip()
        if (u or a) and (u, a) not in seen_pairs:
            seen_pairs.add((u, a))
            messages.append({"role": "user", "content": u})
            messages.append({"role": "assistant", "content": a})

    now = time.monotonic()
    with _CLOUD_TURN_LOCK:
        history = [(u, a) for ts, u, a in _CLOUD_RECENT_TURNS if (now - ts) <= 7200.0]
    for u, a in history:
        if (u, a) not in seen_pairs:
            seen_pairs.add((u, a))
            messages.append({"role": "user", "content": u})
            messages.append({"role": "assistant", "content": a})
    runtime_tail = (
        f"\n[本轮真实执行引擎（代码注入，严禁虚报为 Hydrogen/Claude/GPT/Gemini）："
        f"model={model} | tag=DeepSeek | 通道=云端顶班]"
    )
    messages.append({"role": "user", "content": f"{user_text}{runtime_tail}"})

    def _call_ds(msgs: list[dict[str, str]]) -> str:
        raw_req = urllib.request.Request(
            f"{base}/chat/completions",
            data=json.dumps({"model": model, "messages": msgs, "temperature": 0.4}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        with _DIRECT.open(raw_req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return str(data["choices"][0]["message"]["content"]).strip()

    esc_inline_re = re.compile(r"\[ESCALATE\s*:\s*[a-z_]+\]", re.IGNORECASE)
    reply = _call_ds(messages)
    if esc_inline_re.search(reply):
        cleaned = esc_inline_re.sub("", reply).strip()
        if cleaned:
            reply = cleaned
        else:
            retry_msgs = [
                *messages,
                {"role": "assistant", "content": reply},
                {"role": "user", "content": "严禁输出 [ESCALATE:...] 内部标记，请立刻用自然中文直接回答上述问题。"},
            ]
            reply = esc_inline_re.sub("", _call_ds(retry_msgs)).strip() or f"收到，{get_owner_title()}，请发具体文件或补充要求，我直接为您处理。"
    if requested_high_mode:
        reply = f"（注：电脑未启动，云端无法调用 {requested_label}，以下由云端 DeepSeek 先行应急处理：）\n{reply}"
    clamped = f"{format_wechat_body(reply, max_lines=4)}\n——DeepSeek"
    mem_user = (reset_remainder if is_reset_cmd else raw_query or user_text).strip()
    with _CLOUD_TURN_LOCK:
        _CLOUD_RECENT_TURNS.append((time.monotonic(), mem_user[:1200], clamped))
    _append_ecs_turn(mem_user, clamped, model)
    return clamped


def _cloud_offline_attachments_fallback(user_text: str, staged_items: list[dict]) -> str:
    """电脑未开机时，在云端直接解析多份纯文本/代码/BibTeX/Word(.docx)（及可选PDF）交 DeepSeek 分析；纯图片/不可读二进制据实说明。"""
    clean_q = (user_text or "").strip()
    standalone_switch = parse_standalone_mode_switch(extract_trusted_header(_strip_system_wrapper(clean_q)))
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
        body = ans[:-len("\n——DeepSeek")].strip() if ans.endswith("\n——DeepSeek") else ans
        ans = f"{format_wechat_body(body, max_lines=3)}\n{note}\n——DeepSeek"
    return ans


def _try_forward_to_desktop(raw_body: bytes, token: str, timeout_sec: int = 65, is_wechat: bool = False) -> dict | None:
    """优先走本机 SSH 反向隧道（127.0.0.1:47292，毫秒级判定开/关机）；冷备兼容 Ngrok。

    关键时序与断连防重放策略：
    1. 先以 1.8s 快速探活 `/health`：PC 关机时 1ms 返回 ConnectionRefused，秒切云端 DeepSeek 顶班。
    2. 探活成功后向本机 `/ask` 投递请求；HTTP 读取超时（如微信 255s / 快捷指令 65s）严格大于本机 `mobile_gateway.py`
       的 `wait_limit`（245s / 50s），避免本机还在算、云端先超时切 DeepSeek 造成双回复。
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
        raw = mr.read()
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


def _amr_to_wav_if_possible(amr_bytes: bytes) -> tuple[bytes, str]:
    """在云端用 ffmpeg 毫秒级把微信 .amr 语音条转成通用 16kHz .wav 供本机多模态模型直接听懂。"""
    if not shutil.which("ffmpeg"):
        return amr_bytes, ".amr"
    with tempfile.TemporaryDirectory() as td:
        in_p = Path(td) / "in.amr"
        out_p = Path(td) / "out.wav"
        in_p.write_bytes(amr_bytes)
        win_kw: dict = {}
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            win_kw = {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": si}
        r = subprocess.run(
            ["ffmpeg", "-y", "-i", str(in_p), "-ar", "16000", "-ac", "1", str(out_p)],
            capture_output=True,
            timeout=15,
            **win_kw,
        )
        if r.returncode == 0 and out_p.exists() and out_p.stat().st_size > 0:
            return out_p.read_bytes(), ".wav"
    return amr_bytes, ".amr"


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


def _answer_payload_unified(payload: dict, fallback_text: str, secret_token: str, require_desktop: bool = False) -> str:
    payload = {"source": "wechat", **payload}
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
            prompt_txt = f"{get_owner_title()} 从微信发来一张图片，请直接结合上下文分析回答。"
            disp = "[微信图片]"
        else:
            prompt_txt = f"{get_owner_title()} 从微信连发了 {len(staged_items)} 张图片，请一并结合上下文综合分析回答。"
            disp = f"[微信图片×{len(staged_items)}]"
        payload = {"text": prompt_txt, "display_label": disp}

    payload["attachments"] = att_payload
    full_payload = {"source": "wechat", **payload}
    raw = json.dumps(full_payload, ensure_ascii=False).encode("utf-8")
    desk = _try_forward_to_desktop(raw, secret_token, timeout_sec=255, is_wechat=True)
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
        return _RAW_MEDIA_OFFLINE_REPLY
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
                send_wechat(get_agent_display_name(), msg)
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

    def _fire_burst() -> None:
        with _STAGE_LOCK:
            b = _WECOM_STAGE.get(user_key)
            if b is not basket or b.generation != generation or b.burst_timer is not t or not b.burst_images:
                return
            b.burst_timer = None
            if b.hold_mode or b.items:
                # 窗口期内老板发了文件或开启了暂存模式：并入暂存篮等文字指令
                b.items.extend(b.burst_images)
                b.burst_images.clear()
                return
            burst = list(b.burst_images)
            b.burst_images.clear()
        try:
            ans = _answer_with_staged_attachments("", burst, secret_token)
            if ans:
                send_wechat(get_agent_display_name(), ans)
        except Exception as exc:
            send_wechat(get_agent_display_name(), f"抱歉，{get_owner_title()}，处理刚才的图片时遇到异常：{exc}")

    t = threading.Timer(IMAGE_BURST_DEBOUNCE_SEC, _fire_burst)
    t.daemon = True
    basket.burst_timer = t
    t.start()


def _process_wecom_message(info: dict, secret_token: str) -> None:
    """统一处理企微回调解密后的消息（支持多文件/多图攒齐暂存、相册连发去抖聚合与文字一键打包触发）。"""
    msg_type = (info.get("MsgType") or "").strip().lower()
    if msg_type not in _WECOM_MESSAGE_TYPES:
        return
    if msg_type in _VIDEO_TYPES:
        send_wechat(get_agent_display_name(), _VIDEO_UNAVAILABLE_REPLY)
        return
    user_key = (info.get("FromUserName") or "default").strip() or "default"

    if msg_type == "file":
        media_id = (info.get("MediaId") or "").strip()
        if not media_id:
            return
        file_bytes = _wecom_fetch_media(media_id)
        limit_msg = ""
        with _STAGE_LOCK:
            basket = _WECOM_STAGE.setdefault(user_key, _StageBasket())
            now = time.monotonic()
            _prune_basket_if_expired_locked(basket, now)
            if basket.burst_images:
                if basket.burst_timer is not None:
                    basket.burst_timer.cancel()
                    basket.burst_timer = None
                basket.items.extend(basket.burst_images)
                basket.burst_images.clear()
            basket.seq += 1
            fname, fext = _resolve_wecom_attachment_name(info, media_id, file_bytes, "attachment", seq=basket.seq)
            cur_bytes = sum(len(x["raw_bytes"]) for x in basket.items)
            if len(basket.items) >= STAGE_MAX_FILES or (cur_bytes + len(file_bytes)) > STAGE_MAX_BYTES:
                limit_msg = (
                    f"⚠️ 暂存失败：《{fname}》超出单批上限（最多 {STAGE_MAX_FILES} 个附件 / 总计 25MB，当前已有 {len(basket.items)} 个）。"
                    "请先打字处理当前这批，或发「清空」重来。"
                )
            else:
                basket.items.append({"name": fname, "ext": fext, "raw_bytes": file_bytes, "kind": "file", "ts": now})
                basket.ack_recent_names.append((fname, "file"))
                basket.updated_at = now
                _schedule_stage_ack_locked(user_key, basket)
        if limit_msg:
            send_wechat(get_agent_display_name(), limit_msg)
        return

    if msg_type == "image":
        media_id = (info.get("MediaId") or "").strip()
        if not media_id:
            return
        img_bytes = _wecom_fetch_media(media_id)
        limit_msg = ""
        with _STAGE_LOCK:
            basket = _WECOM_STAGE.setdefault(user_key, _StageBasket())
            now = time.monotonic()
            _prune_basket_if_expired_locked(basket, now)
            basket.seq += 1
            iname, iext = _resolve_wecom_attachment_name(info, media_id, img_bytes, "image", seq=basket.seq)
            if basket.hold_mode or len(basket.items) > 0:
                if basket.burst_images:
                    if basket.burst_timer is not None:
                        basket.burst_timer.cancel()
                        basket.burst_timer = None
                    basket.items.extend(basket.burst_images)
                    basket.burst_images.clear()
                cur_bytes = sum(len(x["raw_bytes"]) for x in basket.items)
                if len(basket.items) >= STAGE_MAX_FILES or (cur_bytes + len(img_bytes)) > STAGE_MAX_BYTES:
                    limit_msg = (
                        f"⚠️ 暂存失败：图片超出单批上限（最多 {STAGE_MAX_FILES} 个附件 / 总计 25MB，当前已有 {len(basket.items)} 个）。"
                        "请先打字处理当前这批，或发「清空」重来。"
                    )
                else:
                    basket.items.append({"name": iname, "ext": iext, "raw_bytes": img_bytes, "kind": "image", "ts": now})
                    basket.ack_recent_names.append((iname, "image"))
                    basket.updated_at = now
                    _schedule_stage_ack_locked(user_key, basket)
            else:
                cur_bytes = sum(len(x["raw_bytes"]) for x in basket.burst_images)
                if len(basket.burst_images) >= STAGE_MAX_FILES or (cur_bytes + len(img_bytes)) > STAGE_MAX_BYTES:
                    limit_msg = f"⚠️ 连发图片超出单批上限（最多 {STAGE_MAX_FILES} 张 / 总计 25MB）。"
                else:
                    basket.burst_images.append({"name": iname, "ext": iext, "raw_bytes": img_bytes, "kind": "image", "ts": now})
                    basket.updated_at = now
                    _schedule_image_burst_locked(user_key, basket, secret_token)
        if limit_msg:
            send_wechat(get_agent_display_name(), limit_msg)
        return

    if msg_type == "text":
        user_q = (info.get("Content") or "").strip()
        if not user_q:
            return
        control_text = extract_trusted_header(user_q)
        if _is_full_wake_command(control_text):
            if _is_desktop_tunnel_alive():
                send_wechat(get_agent_display_name(), f"⚡ 电脑端 HUD 已在线，当前可直接走满血主脑，{get_owner_title()}。")
                return
            if not _SENTINEL.is_online():
                send_wechat(
                    get_agent_display_name(),
                    "⚠ 本机 Wake Sentinel 离线。请用 UU 远程解锁桌面并保持 Sentinel 运行。",
                )
                return
            send_wechat(get_agent_display_name(), "⚡ 正在启动本机代理客户端与 HUD。")
            res = _wake_desktop_via_sentinel(timeout_sec=35.0, tunnel_wait_sec=10.0)
            if res.get("ok") and res.get("tunnel_ready"):
                send_wechat(get_agent_display_name(), "✅ 本机隧道已就绪，可以使用高阶模型与本机控制。")
            elif res.get("ok"):
                send_wechat(get_agent_display_name(), "✅ 本机 HUD 已启动，正在建立 SSH 隧道。")
            else:
                send_wechat(get_agent_display_name(), f"❌ 远程拉起失败：{res.get('error', 'unknown_error')}")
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
                basket.hold_mode = True
                basket.updated_at = now
            send_wechat(
                get_agent_display_name(),
                "👌 已开启多文件暂存（10分钟内有效），您尽管把文件和图片一个个发过来，发完后直接打字告诉我怎么处理就行（发「清空」可取消）。",
            )
            return

        if _STAGE_CLEAR_RE.match(control_text):
            with _STAGE_LOCK:
                basket = _WECOM_STAGE.get(user_key)
                if basket is not None:
                    basket.clear_all()
            send_wechat(get_agent_display_name(), "🗑 已清空暂存的附件。")
            return
    else:  # voice
        user_q = (info.get("Recognition") or "").strip()
        media_id = (info.get("MediaId") or "").strip()
        if not user_q and not media_id:
            return
        staged, claimed_basket, generation = _take_staged_attachments(user_key)
        if media_id and (staged or not user_q):
            try:
                raw_audio = _wecom_fetch_media(media_id)
                if not raw_audio:
                    raise ValueError("empty voice media")
                audio, ext = _amr_to_wav_if_possible(raw_audio)
                staged.append({"name": f"voice_{int(time.time())}{ext}", "ext": ext, "raw_bytes": audio, "kind": "audio"})
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
                if not user_q:
                    with _STAGE_LOCK:
                        basket = _WECOM_STAGE.get(user_key)
                        if staged and basket is not None and basket is claimed_basket and basket.generation == generation and not basket.updated_at:
                            basket.items.extend(staged)
                            basket.updated_at = time.monotonic()
                    send_wechat(get_agent_display_name(), f"暂时未能读取这条语音，{get_owner_title()}。请重发语音或发文字指令。")
                    return
        if staged:
            ans = _answer_with_staged_attachments(user_q, staged, secret_token, is_voice_recog=bool(user_q))
        else:
            payload = _attach_pending_mail_hint(user_q)
            payload["display_label"] = f"🎙 {user_q}"
            ans = _answer_payload_unified(payload, user_q, secret_token)
        if ans:
            send_wechat(get_agent_display_name(), ans)
        return

    # 纯模型切换口令：不消耗暂存篮里的附件，允许老板“先传文件 -> 切模型 -> 发分析指令”
    if parse_standalone_mode_switch(control_text) is not None:
        staged_cnt = 0
        with _STAGE_LOCK:
            basket = _WECOM_STAGE.get(user_key)
            if basket is not None:
                now = time.monotonic()
                _prune_basket_if_expired_locked(basket, now)
                staged_cnt = len(basket.items) + len(basket.burst_images)
                if staged_cnt > 0:
                    basket.updated_at = now
        ans = _answer_payload_unified(_attach_pending_mail_hint(user_q), user_q, secret_token, require_desktop=False)
        if ans and staged_cnt > 0 and "暂存" not in ans:
            ans = f"{ans}\n（当前暂存的 {staged_cnt} 个附件继续保留，请直接发送处理指令。）"
        if ans:
            send_wechat(get_agent_display_name(), ans)
        return

    staged, _, _ = _take_staged_attachments(user_key)
    if staged:
        ans = _answer_with_staged_attachments(user_q, staged, secret_token)
    else:
        ans = _answer_payload_unified(_attach_pending_mail_hint(user_q), user_q, secret_token)

    if ans:
        send_wechat(get_agent_display_name(), ans)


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

        def _verify_token(self) -> bool:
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
            if not info:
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

            def _bg_reply() -> None:
                try:
                    _process_wecom_message(info, secret_token)
                except Exception as exc:
                    send_wechat(get_agent_display_name(), f"抱歉，{get_owner_title()}，处理刚才的消息时遇到异常：{exc}")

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
            if relay.dispatch(self, "GET", clean):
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
            if relay.dispatch(self, "POST", clean):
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
                client_ip = self.client_address[0] if self.client_address else ""
                authed = self._verify_token()
                guard.record_auth(client_ip, authed)
                if not authed:
                    self._drain_small()
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw_b = self.rfile.read(length) if 0 < length <= 2 * 1024 * 1024 else b"{}"
                try:
                    req_d = json.loads(raw_b.decode("utf-8", errors="replace"))
                    if not isinstance(req_d, dict):
                        req_d = {}
                except Exception:
                    req_d = {}
                pull_since = float(req_d.get("pull_since_ts") or 0.0)
                if "working_memory" in req_d or "recent_turns" in req_d:
                    existing = _load_cloud_context_cache()
                    old_reset = float(existing.get("reset_after_ts") or 0.0)
                    new_reset = max(old_reset, float(req_d.get("reset_after_seq_ts") or 0.0))
                    _save_cloud_context_cache(
                        {
                            "working_memory": str(req_d.get("working_memory") or ""),
                            "covered_until_seq": int(req_d.get("covered_until_seq") or 0),
                            "recent_turns": req_d.get("recent_turns") if isinstance(req_d.get("recent_turns"), list) else [],
                            "reset_after_ts": new_reset,
                            "synced_at": time.time(),
                        }
                    )
                self._send_json(200, {"ok": True, "ecs_turns": _get_ecs_turns_since(pull_since)})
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
        from scripts.remind_ctl import tick_due_reminders

        while True:
            try:
                if not _is_desktop_tunnel_alive():
                    tick_due_reminders(notify=True)
            except Exception:
                pass
            time.sleep(20)

    threading.Thread(target=_loop, name="JarvisRemindTicker", daemon=True).start()


def main() -> int:
    load_dotenv()
    token = os.environ.get("JARVIS_MOBILE_TOKEN", "").strip()
    if not token:
        raise RuntimeError("缺少 JARVIS_MOBILE_TOKEN")
    guard = _RateGuard()
    conn_guard = _ConnectionGuard()
    relay = PeerHub()
    relay.resume_outbox()
    handler_cls = make_cloud_handler(token, guard, conn_guard, peer_hub=relay)
    _start_reminder_ticker()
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
