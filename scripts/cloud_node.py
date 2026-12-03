#!/usr/bin/env python3
"""Jarvis OS — 云端常驻节点（企微双向回调与白名单代理 + 手机直连 + 关机顶班）."""

from __future__ import annotations

import base64
import hmac
import http.client
import json
import os
import secrets
import shutil
import ssl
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
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import build_cold_start_prompt, format_wechat_body, load_dotenv  # noqa: E402
from app.doc_extract import (  # noqa: E402
    extract_attachment_text_bytes,
    sanitize_attachment_filename,
    sniff_extension_from_bytes,
)
from app.router import (  # noqa: E402
    MODE_LABELS,
    extract_explicit_mode,
    is_model_status_query,
    parse_new_topic_intent,
    parse_standalone_mode_switch,
)
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.mail_watch import get_active_pending_followups, resolve_pending_followups  # noqa: E402
from scripts.notify_wechat import send_wechat  # noqa: E402
from scripts.wecom_crypto import parse_encrypted_post, verify_echostr  # noqa: E402

WECOM_ORIGIN = "https://qyapi.weixin.qq.com"
DESKTOP_TUNNEL_BASE = "http://127.0.0.1:47292"
MAX_ASK_BODY_BYTES = 36 * 1024 * 1024  # 兼容 28MB+ JSON 及 25MB 原始多附件 Base64 透传
STAGE_TTL_SEC = 600.0  # 10 分钟暂存有效期
STAGE_MAX_FILES = 10
STAGE_MAX_BYTES = 25 * 1024 * 1024  # 单批上限 25MB 原始字节
STAGE_ACK_DEBOUNCE_SEC = 1.5  # 连发多文件防刷屏合并回执窗口
IMAGE_BURST_DEBOUNCE_SEC = 3.5  # 相册连发多图自动聚合并发窗口
OFFLINE_FILE_MAX_CHARS = 12000
WORKER_GATEWAY_PORT = int(os.environ.get("JARVIS_WORKER_PORT", "18444") or "18444")
WORKER_SPOOL_DIR = Path(os.environ.get("JARVIS_WORKER_SPOOL_DIR", "/var/spool/jarvis-worker"))
WAF_LOG_PATH = Path(os.environ.get("JARVIS_WAF_LOG", "/var/log/jarvis-waf.log"))
WAF_LOG_MAX_BYTES = 5 * 1024 * 1024
WAF_LOG_KEEP_BYTES = 2_500_000
MAX_ACTIVE_CONNS_TOTAL = int(os.environ.get("JARVIS_MAX_ACTIVE_CONNS", "96") or "96")
MAX_ACTIVE_CONNS_PER_IP = int(os.environ.get("JARVIS_MAX_CONNS_PER_IP", "16") or "16")
_WORKER_SEM = threading.BoundedSemaphore(12)
_WAF_LOG_LOCK = threading.Lock()
_SAFE_IP_TOKEN_RE = re.compile(r"^[0-9a-fA-F:.]{3,64}$")
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _normalize_client_ip(ip: str) -> str:
    s = (ip or "").strip()
    if s.startswith("::ffff:"):
        s = s[7:]
    return s


def _is_exempt_ip(ip: str) -> bool:
    s = _normalize_client_ip(ip)
    return not s or s == "::1" or s.startswith("127.")


def _record_waf_event(ip: str, status_code: int, method: str = "-", raw_path: str = "-") -> None:
    """将外部触发 401/403/429 的恶意请求写入 /var/log/jarvis-waf.log 供 fail2ban 内核封禁（>5MB 自动截断保留后半）."""
    norm_ip = _normalize_client_ip(ip)
    if _is_exempt_ip(norm_ip) or not _SAFE_IP_TOKEN_RE.match(norm_ip):
        return
    clean_method = re.sub(r"[^A-Za-z0-9_-]", "", (method or "-")[:16]) or "-"
    clean_path = re.sub(r"[\x00-\x20\x7f]+", "", (raw_path or "-").split("?", 1)[0])[:80] or "/"
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts} [JARVIS-WAF] status={int(status_code)} ip={norm_ip} method={clean_method} path={clean_path}\n".encode("utf-8")
    with _WAF_LOG_LOCK:
        try:
            if not WAF_LOG_PATH.parent.exists():
                return
            if WAF_LOG_PATH.exists() and WAF_LOG_PATH.stat().st_size >= WAF_LOG_MAX_BYTES:
                with open(WAF_LOG_PATH, "rb+") as rfp:
                    size = rfp.seek(0, os.SEEK_END)
                    keep_from = max(0, size - WAF_LOG_KEEP_BYTES)
                    rfp.seek(keep_from, os.SEEK_SET)
                    tail = rfp.read()
                    nl = tail.find(b"\n")
                    if 0 <= nl < len(tail) - 1:
                        tail = tail[nl + 1 :]
                    rfp.seek(0, os.SEEK_SET)
                    rfp.write(tail)
                    rfp.truncate()
            with open(WAF_LOG_PATH, "ab") as fp:
                fp.write(line)
        except OSError:
            pass


class _ConnectionGuard:
    """入口层并发连接信号量保护：限制单外部 IP <= 16、全局活跃外部连接 <= 96，本机 127.0.0.1 豁免."""

    def __init__(self, max_total: int = MAX_ACTIVE_CONNS_TOTAL, max_per_ip: int = MAX_ACTIVE_CONNS_PER_IP) -> None:
        self._lock = threading.Lock()
        self._max_total = max(1, int(max_total))
        self._max_per_ip = max(1, int(max_per_ip))
        self._active_total = 0
        self._per_ip: dict[str, int] = {}

    def try_acquire(self, ip: str) -> bool:
        norm = _normalize_client_ip(ip)
        if _is_exempt_ip(norm):
            return True
        with self._lock:
            cur_ip = self._per_ip.get(norm, 0)
            if self._active_total >= self._max_total or cur_ip >= self._max_per_ip:
                return False
            self._active_total += 1
            self._per_ip[norm] = cur_ip + 1
            return True

    def release(self, ip: str) -> None:
        norm = _normalize_client_ip(ip)
        if _is_exempt_ip(norm):
            return
        with self._lock:
            self._active_total = max(0, self._active_total - 1)
            rem = self._per_ip.get(norm, 0) - 1
            if rem <= 0:
                self._per_ip.pop(norm, None)
            else:
                self._per_ip[norm] = rem


def _spool_worker_callback(raw_path: str, raw_body: bytes) -> bool:
    """当 127.0.0.1:18444 瞬时重启不可达时，将原始路径与回调密文落盘 spool/（硬限 200 条 / 50MB）."""
    try:
        WORKER_SPOOL_DIR.mkdir(parents=True, exist_ok=True)
        existing = list(WORKER_SPOOL_DIR.glob("*.bin"))
        if len(existing) >= 200 or sum(p.stat().st_size for p in existing) >= 50 * 1024 * 1024:
            return False
        fname = f"{int(time.time() * 1000)}_{secrets.token_hex(4)}.bin"
        fd, tmp_p = tempfile.mkstemp(prefix=".sp_", suffix=".tmp", dir=str(WORKER_SPOOL_DIR))
        with os.fdopen(fd, "wb") as fp:
            fp.write(raw_path.encode("utf-8") + b"\n" + raw_body)
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_p, 0o644)
        os.replace(tmp_p, WORKER_SPOOL_DIR / fname)
        return True
    except Exception:
        return False


class _RateGuard:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._public_hits: dict[str, deque[float]] = {}
        self._fails: dict[str, int] = {}
        self._locked: dict[str, float] = {}

    def _prune_if_oversized_locked(self, now: float) -> None:
        if len(self._hits) > 2048:
            stale = [k for k, dq in self._hits.items() if not dq or (now - dq[-1]) > 120.0]
            for k in stale:
                self._hits.pop(k, None)
        if len(self._public_hits) > 2048:
            stale_p = [k for k, dq in self._public_hits.items() if not dq or (now - dq[-1]) > 120.0]
            for k in stale_p:
                self._public_hits.pop(k, None)
        if len(self._locked) > 2048:
            expired = [k for k, exp in self._locked.items() if now >= exp]
            for k in expired:
                self._locked.pop(k, None)

    def allow(self, ip: str) -> tuple[bool, str]:
        norm = _normalize_client_ip(ip)
        if _is_exempt_ip(norm):
            return True, ""
        now = time.monotonic()
        with self._lock:
            self._prune_if_oversized_locked(now)
            if now < self._locked.get(norm, 0.0):
                return False, f"鉴权失败已锁定，请 {int(self._locked[norm] - now)}s 后重试。"
            dq = self._hits.setdefault(norm, deque())
            while dq and (now - dq[0]) > 60.0:
                dq.popleft()
            if len(dq) >= 30:
                return False, "请求过于频繁，已触发限流保护。"
            dq.append(now)
        return True, ""

    def allow_public_http(self, ip: str, limit_per_min: int = 120) -> bool:
        """防按流量计费被死循环恶意刷页面或高频目录扫描：单外部 IP 公共页/404 每分钟上限 120 次."""
        norm = _normalize_client_ip(ip)
        if _is_exempt_ip(norm):
            return True
        now = time.monotonic()
        with self._lock:
            self._prune_if_oversized_locked(now)
            if now < self._locked.get(norm, 0.0):
                return False
            dq = self._public_hits.setdefault(norm, deque())
            while dq and (now - dq[0]) > 60.0:
                dq.popleft()
            if len(dq) >= limit_per_min:
                return False
            dq.append(now)
        return True

    def record_auth(self, ip: str, ok: bool) -> None:
        norm = _normalize_client_ip(ip)
        if _is_exempt_ip(norm):
            return
        with self._lock:
            if ok:
                self._fails.pop(norm, None)
                return
            c = self._fails.get(norm, 0) + 1
            self._fails[norm] = c
            if c >= 5:
                self._locked[norm] = time.monotonic() + 900.0
                self._fails[norm] = 0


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
        self.ack_timer: threading.Timer | None = None
        self.burst_timer: threading.Timer | None = None

    def cancel_timers(self) -> None:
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

_WAKE_FULL_RE = re.compile(
    r"^\s*(?:"
    r"/wake(?:\s+full)?"
    r"|(?:请|麻烦|帮我|先)*(?:拉起|唤醒|启动|打开|切(?:回|成|到)?)\s*(?:(?:电脑端?|本机|我家的?|家的?)\s*)?"
    r"(?:(?:代理|vpn)\s*(?:和|与|及|并|跟|\+|&)\s*)?"
    r"(?:满血版?\s*(?:jarvis|贾维斯|hud)?|(?:jarvis|贾维斯|hud)\s*满血版?|jarvis|贾维斯|hud|电脑端?)"
    r")\s*[吧呀呢啦哈。！!~～]*\s*$",
    re.IGNORECASE,
)
_AUTO_WAKE_HINT_RE = re.compile(
    r"(?:(?:打开|启动|拉起|唤醒|挂上|连接|关闭|重启).*(?:vpn|代理|软件|电脑|桌面|hud|程序|应用|jarvis|贾维斯|满血))"
    r"|(?:关机|休眠|锁屏|截屏|截图|看下?电脑|查下?本机|查本地|看本地|长篇报告|研究论文|改论文|跑脚本|跑测试|写代码|查进程|pc_ctl)",
    re.IGNORECASE,
)


class _SentinelHub:
    """管理云端节点与家庭电脑轻量 Wake Sentinel 之间的长轮询唤醒与回执。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active_polls = 0
        self._last_seen_mono = 0.0
        self._last_host = ""
        self._pending_cmd: dict | None = None
        self._acks: dict[str, dict] = {}

    def touch(self) -> None:
        with self._lock:
            self._last_seen_mono = time.monotonic()

    def mark_disconnected(self) -> None:
        with self._lock:
            if self._active_polls == 0:
                self._last_seen_mono = 0.0

    def is_online(self, stale_sec: float = 45.0) -> bool:
        with self._lock:
            if self._active_polls > 0:
                return True
            return self._last_seen_mono > 0.0 and (time.monotonic() - self._last_seen_mono) <= stale_sec

    def status_dict(self, stale_sec: float = 45.0) -> dict:
        with self._lock:
            now = time.monotonic()
            age = round(now - self._last_seen_mono, 1) if self._last_seen_mono > 0.0 else None
            online = self._active_polls > 0 or (self._last_seen_mono > 0.0 and (now - self._last_seen_mono) <= stale_sec)
            return {
                "online": online,
                "active_polls": self._active_polls,
                "host": self._last_host,
                "last_seen_age_sec": age,
            }

    def poll(self, host: str = "", timeout: float = 25.0) -> dict | None:
        deadline = time.monotonic() + max(0.2, float(timeout))
        with self._cond:
            self._active_polls += 1
            self._last_seen_mono = time.monotonic()
            if host:
                self._last_host = host[:64]
            try:
                while self._pending_cmd is None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return None
                    self._cond.wait(timeout=rem)
                cmd = self._pending_cmd
                self._pending_cmd = None
                return cmd
            finally:
                self._active_polls = max(0, self._active_polls - 1)

    def ack(self, cmd_id: str, result: dict) -> None:
        with self._cond:
            if cmd_id:
                self._acks[cmd_id] = result
                while len(self._acks) > 32:
                    oldest = next(iter(self._acks))
                    self._acks.pop(oldest, None)
            self._cond.notify_all()

    def enqueue_and_wait(self, action: str = "wake_full", timeout: float = 35.0) -> dict:
        with self._cond:
            now = time.monotonic()
            online = self._active_polls > 0 or (self._last_seen_mono > 0.0 and (now - self._last_seen_mono) <= 45.0)
            if not online:
                return {"ok": False, "error": "sentinel_offline"}
            cmd_id = f"{action}-{int(time.time() * 1000)}-{threading.get_ident()}"
            self._pending_cmd = {"id": cmd_id, "action": action, "ts": time.time()}
            self._cond.notify_all()
            deadline = time.monotonic() + max(0.5, float(timeout))
            while cmd_id not in self._acks:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    if self._pending_cmd and self._pending_cmd.get("id") == cmd_id:
                        self._pending_cmd = None
                    return {"ok": False, "error": "sentinel_ack_timeout"}
                self._cond.wait(timeout=rem)
            return self._acks.pop(cmd_id)

    def reset_for_test(self) -> None:
        with self._cond:
            self._active_polls = 0
            self._last_seen_mono = 0.0
            self._last_host = ""
            self._pending_cmd = None
            self._acks.clear()
            self._cond.notify_all()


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
    q = (probe_text or "").strip()
    if _SLASH_HIGH_MODE_RE.match(q):
        return True
    if parse_standalone_mode_switch(q) in _HIGH_DESKTOP_MODES:
        return True
    if extract_explicit_mode(q) in _HIGH_DESKTOP_MODES:
        return True
    if q and _AUTO_WAKE_HINT_RE.search(q):
        return True
    if has_attachments and extract_explicit_mode(q) in _HIGH_DESKTOP_MODES:
        return True
    return False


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
            "Sir，您的电脑当前未启动，云端顶班节点仅挂载了轻量 DeepSeek（无 Claude / GPT / Gemini 账号通道）。"
            f"需要调用高阶模型时请先唤醒电脑端 Jarvis；若直接用云端 DeepSeek 应急，直接发任务即可。{tail}"
        )
    return f"Sir，您的电脑当前未启动，云端节点当前正由轻量 DeepSeek 顶班待命，您直接发任务即可。{tail}"


def _cloud_deepseek_fallback(user_text: str, *, raw_user_text: str = "") -> str:
    """当本机电脑关机/休眠时，由云端节点结合 synced 账本上下文调用 DeepSeek 顶班回复（防断片失忆 & 严禁伪造高阶模型身份）。"""
    probe_text = (raw_user_text or user_text).strip()
    is_reset_cmd, reset_remainder = parse_new_topic_intent(probe_text)
    if is_reset_cmd:
        _mark_cloud_reset()
        if not reset_remainder:
            return "已开启全新云端会话窗口（长期记忆档案仍保留），Sir，请讲新话题。"
        probe_text = reset_remainder
        user_text = reset_remainder

    standalone_switch = parse_standalone_mode_switch(probe_text)
    if standalone_switch is not None:
        return _cloud_standby_standalone_switch_reply(standalone_switch)

    load_dotenv()
    model = os.environ.get("DOMESTIC_MODEL", "deepseek-chat").strip() or "deepseek-chat"
    if is_model_status_query(probe_text):
        sentinel_tag = (
            "本机 Wake Sentinel 在线（可随时拉起 VPN 与 HUD）"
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
        return "抱歉，Sir，您的电脑当前未开机，且云端未配置备用推理密钥。"
    base = os.environ.get("DOMESTIC_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")

    sys_prompt = build_cold_start_prompt("", vault_cards=[], guard_alerts=[], include_agents=False)
    sentinel_online = _SENTINEL.is_online()
    if sentinel_online:
        standby_rule = (
            "\n（当前老板家用电脑已开机且 Wake Sentinel 哨兵在线，仅 VPN 与本地 Jarvis HUD 尚未拉起，你暂时在云端节点用 DeepSeek 顶班："
            "日常对话直接自然衔接，禁挂【J.A.R.V.I.S.】前缀；严禁谎称电脑关机！可提示老板直接发“启动满血jarvis”或“拉起满血”远程唤起 VPN 与满血主脑）"
            "\n【严禁输出 [ESCALATE:...] 升档暗号：当前为云端单节点顶班，无法升档，必须直接完整作答。】"
        )
    else:
        standby_rule = (
            "\n（当前老板电脑未开机，你正在云端顶班节点使用 DeepSeek 顶班：日常对话直接自然衔接，禁挂【J.A.R.V.I.S.】前缀；"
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
            reply = esc_inline_re.sub("", _call_ds(retry_msgs)).strip() or "收到，Sir，请发具体文件或补充要求，我直接为您处理。"
    if requested_high_mode:
        header = f"（注：电脑未启动，云端无法调用 {requested_label}，以下由云端 DeepSeek 先行应急处理：）"
        clamped = f"{header}\n{format_wechat_body(reply)}\n——DeepSeek"
    else:
        clamped = f"{format_wechat_body(reply)}\n——DeepSeek"
    mem_user = (probe_text or user_text).strip()
    with _CLOUD_TURN_LOCK:
        _CLOUD_RECENT_TURNS.append((time.monotonic(), mem_user[:1200], clamped))
    _append_ecs_turn(mem_user, clamped, model)
    return clamped


def _cloud_offline_attachments_fallback(user_text: str, staged_items: list[dict]) -> str:
    """电脑未开机时，在云端直接解析多份纯文本/代码/BibTeX/Word(.docx)（及可选PDF）交 DeepSeek 分析；纯图片/不可读二进制据实说明。"""
    clean_q = (user_text or "").strip()
    standalone_switch = parse_standalone_mode_switch(clean_q) if clean_q else None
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
            return "收到，Sir。图片与原声语音条需要您的电脑在线才能调用多模态主脑处理（或您可直接用微信语音转文字发我，关机也能回）。"
        names_str = "、".join(f"《{n}》" for n, _ in unparsed_items[:5])
        return (
            f"收到，Sir。您的电脑当前未启动，云端轻量节点无法离线解析图片或复杂二进制附件（{names_str}）；"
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
        ans = f"{format_wechat_body(body)}\n{note}\n——DeepSeek"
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
                    "reply": "" if is_wechat else "连接闪断，本机算完后将直接发到您微信，Sir。",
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
    """下发 wake_full 给本机 Sentinel 启动 VPN + HUD，并等待 SSH 反向隧道就绪。"""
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
    if desk is not None:
        # 若本机触发了超长任务异步转微信交付或隧道中途闪断直推兜底（async_handoff），此处返回空串避免重复推送
        if desk.get("async_handoff"):
            return str(desk.get("reply") or "")
        if desk.get("reply"):
            return str(desk["reply"])
    if require_desktop:
        return "收到，Sir。图片与原声语音条需要您的电脑在线才能调用多模态主脑处理（或您可直接用微信语音转文字发我，关机也能回）。"
    return _cloud_deepseek_fallback(fallback_text, raw_user_text=fallback_text)


def _answer_with_staged_attachments(
    user_text: str,
    staged_items: list[dict],
    secret_token: str,
    *,
    is_voice_recog: bool = False,
) -> str:
    """将攒齐的多份附件与老板指令一次性打包发往本机 /ask；若本机未开机则自动走云端离线文档提取+DeepSeek顶班。"""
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
    else:
        if len(staged_items) == 1:
            prompt_txt = "Sir 从微信发来一张图片，请直接结合上下文分析回答。"
            disp = "[微信图片]"
        else:
            prompt_txt = f"Sir 从微信连发了 {len(staged_items)} 张图片，请一并结合上下文综合分析回答。"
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
        require_desktop=has_image,
        has_attachments=True,
    ):
        desk = _try_wake_desktop_and_retry(raw, secret_token, is_wechat=True)
    if desk is not None:
        if desk.get("async_handoff"):
            return str(desk.get("reply") or "")
        if desk.get("reply"):
            return str(desk["reply"])

    return _cloud_offline_attachments_fallback(clean_q, staged_items)


def _schedule_stage_ack_locked(user_key: str, basket: _StageBasket) -> None:
    if basket.ack_timer is not None:
        basket.ack_timer.cancel()

    def _fire_ack() -> None:
        msg = ""
        with _STAGE_LOCK:
            b = _WECOM_STAGE.get(user_key)
            if b is None or not b.items or not b.ack_recent_names:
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
                send_wechat("J.A.R.V.I.S.", msg)
            except Exception:
                pass

    t = threading.Timer(STAGE_ACK_DEBOUNCE_SEC, _fire_ack)
    t.daemon = True
    basket.ack_timer = t
    t.start()


def _schedule_image_burst_locked(user_key: str, basket: _StageBasket, secret_token: str) -> None:
    if basket.burst_timer is not None:
        basket.burst_timer.cancel()

    def _fire_burst() -> None:
        with _STAGE_LOCK:
            b = _WECOM_STAGE.get(user_key)
            if b is None or not b.burst_images:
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
                send_wechat("J.A.R.V.I.S.", ans)
        except Exception as exc:
            send_wechat("J.A.R.V.I.S.", f"抱歉，Sir，处理刚才的图片时遇到异常：{exc}")

    t = threading.Timer(IMAGE_BURST_DEBOUNCE_SEC, _fire_burst)
    t.daemon = True
    basket.burst_timer = t
    t.start()


def _process_wecom_message(info: dict, secret_token: str) -> None:
    """统一处理企微回调解密后的消息（支持多文件/多图攒齐暂存、相册连发去抖聚合与文字一键打包触发）。"""
    msg_type = (info.get("MsgType") or "").strip().lower()
    if msg_type not in ("text", "image", "voice", "file"):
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
            send_wechat("J.A.R.V.I.S.", limit_msg)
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
            send_wechat("J.A.R.V.I.S.", limit_msg)
        return

    if msg_type == "text":
        user_q = (info.get("Content") or "").strip()
        if not user_q:
            return
        if _WAKE_FULL_RE.match(user_q):
            if _is_desktop_tunnel_alive():
                send_wechat("J.A.R.V.I.S.", "⚡ 电脑端 Jarvis HUD 已在线，当前可直接走满血主脑，Sir。")
                return
            if not _SENTINEL.is_online():
                send_wechat(
                    "J.A.R.V.I.S.",
                    "⚠ 本机 Wake Sentinel 离线，无法远程拉起 VPN 与 HUD（请先 UU 远程解锁进桌面并保持 Sentinel 运行）。",
                )
                return
            send_wechat("J.A.R.V.I.S.", "⚡ 收到，正在远程拉起 默认 VPN 客户端 与本机 Jarvis HUD，请稍候…")
            res = _wake_desktop_via_sentinel(timeout_sec=35.0, tunnel_wait_sec=10.0)
            if res.get("ok") and res.get("tunnel_ready"):
                send_wechat("J.A.R.V.I.S.", "✅ VPN 代理与本机 Jarvis 满血隧道已就绪，现在所有高阶模型与本地控制均可直接响应。")
            elif res.get("ok"):
                send_wechat("J.A.R.V.I.S.", "✅ VPN 与本机 Jarvis HUD 已拉起，SSH 隧道建立中（约数秒后即可满血响应）。")
            else:
                send_wechat("J.A.R.V.I.S.", f"❌ 远程拉起失败：{res.get('error', 'unknown_error')}")
            return
        if _STAGE_HOLD_RE.match(user_q):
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
                "J.A.R.V.I.S.",
                "👌 已开启多文件暂存（10分钟内有效），您尽管把文件和图片一个个发过来，发完后直接打字告诉我怎么处理就行（发「清空」可取消）。",
            )
            return

        if _STAGE_CLEAR_RE.match(user_q):
            with _STAGE_LOCK:
                basket = _WECOM_STAGE.get(user_key)
                if basket is not None:
                    basket.clear_all()
            send_wechat("J.A.R.V.I.S.", "🗑 已清空暂存的附件。")
            return
    else:  # voice
        recog = (info.get("Recognition") or "").strip()
        if not recog:
            media_id = (info.get("MediaId") or "").strip()
            if not media_id:
                return
            amr_bytes = _wecom_fetch_media(media_id)
            aud_bytes, ext = _amr_to_wav_if_possible(amr_bytes)
            with _STAGE_LOCK:
                basket = _WECOM_STAGE.get(user_key)
                staged_for_voice: list[dict] = []
                if basket is not None:
                    now = time.monotonic()
                    _prune_basket_if_expired_locked(basket, now)
                    basket.cancel_timers()
                    staged_for_voice = [*basket.items, *basket.burst_images]
                    basket.clear_all()
            if staged_for_voice:
                att_list = [
                    {
                        "name": str(it["name"]),
                        "ext": str(it["ext"]),
                        "b64": base64.b64encode(it["raw_bytes"]).decode("ascii"),
                    }
                    for it in staged_for_voice
                ]
                att_list.append(
                    {
                        "name": f"voice_{int(time.time())}{ext}",
                        "ext": ext,
                        "b64": base64.b64encode(aud_bytes).decode("ascii"),
                    }
                )
                payload = {
                    "text": "请直接听取附带的老板语音音频，并结合一并附带的暂存文件/图片完成老板交代的指令（严禁在回复里提“音频文件”字样）。",
                    "display_label": f"[微信语音条 + {len(staged_for_voice)}个附件]",
                    "attachments": att_list,
                }
                ans = _answer_payload_unified(payload, "", secret_token, require_desktop=True)
            else:
                payload = {
                    "text": "请直接听取附带的老板语音音频，像面对面对话一样自然回答或执行其中的指令（严禁在回复里提“音频文件”字样）。",
                    "display_label": "[微信语音条]",
                    "file_base64": base64.b64encode(aud_bytes).decode("ascii"),
                    "file_ext": ext,
                }
                ans = _answer_payload_unified(payload, "", secret_token, require_desktop=True)
            if ans:
                send_wechat("J.A.R.V.I.S.", ans)
            return
        user_q = recog

    # 纯模型切换口令：不消耗暂存篮里的附件，允许老板“先传文件 -> 切模型 -> 发分析指令”
    if parse_standalone_mode_switch(user_q) is not None:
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
            send_wechat("J.A.R.V.I.S.", ans)
        return

    with _STAGE_LOCK:
        basket = _WECOM_STAGE.get(user_key)
        staged: list[dict] = []
        if basket is not None:
            now = time.monotonic()
            _prune_basket_if_expired_locked(basket, now)
            basket.cancel_timers()
            staged = [*basket.items, *basket.burst_images]
            basket.clear_all()

    if staged:
        ans = _answer_with_staged_attachments(user_q, staged, secret_token, is_voice_recog=(msg_type == "voice"))
    else:
        vp = _attach_pending_mail_hint(user_q)
        if msg_type == "voice":
            vp["display_label"] = f"🎙 {user_q}"
        ans = _answer_payload_unified(vp, user_q, secret_token, require_desktop=False)

    if ans:
        send_wechat("J.A.R.V.I.S.", ans)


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


def make_cloud_handler(secret_token: str, guard: _RateGuard, conn_guard: _ConnectionGuard | None = None):
    active_conn_guard = conn_guard or _ConnectionGuard()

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
            # 必须在 5s 内先回 success，再异步推理并主动推送答复到微信独立栏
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
            msg_type = info.get("MsgType", "").lower()
            if msg_type not in ("text", "image", "voice", "file"):
                return

            def _bg_reply() -> None:
                try:
                    _process_wecom_message(info, secret_token)
                except Exception as exc:
                    send_wechat("J.A.R.V.I.S.", f"抱歉，Sir，处理刚才的消息时遇到异常：{exc}")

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
            if clean == "/wecom-callback":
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
            if clean == "/wecom-callback":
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
                    self._send_json(400, {"ok": False, "reply": "未收到有效文字或附件内容，Sir。"})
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


class _HardenedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def process_request_thread(self, request, client_address) -> None:
        if isinstance(request, ssl.SSLSocket):
            try:
                request.settimeout(20.0)
                request.do_handshake()
            except Exception:
                self.shutdown_request(request)
                return
        super().process_request_thread(request, client_address)


def _start_port(port: int, handler_cls, tls: tuple[Path, Path] | None = None) -> ThreadingHTTPServer | None:
    try:
        srv = _HardenedHTTPServer(("0.0.0.0", port), handler_cls)
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(tls[0]), keyfile=str(tls[1]))
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=srv.serve_forever, name=f"JarvisCloud-{port}", daemon=True).start()
        print(f"Jarvis Cloud Node listening on 0.0.0.0:{port} (tls={bool(tls)})", flush=True)
        return srv
    except OSError as exc:
        print(f"Port {port} skipped: {exc}", flush=True)
        return None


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
    handler_cls = make_cloud_handler(token, guard, conn_guard)

    _start_reminder_ticker()

    # 同时监听 80（企微标准回调）、443（HTTPS 回调）、18443（手机直连 + 本机企微白名单代理）
    _start_port(80, handler_cls)
    tls_cert = ROOT_DIR / ".tls" / "cert.pem"
    tls_key = ROOT_DIR / ".tls" / "key.pem"
    if tls_cert.exists() and tls_key.exists():
        _start_port(443, handler_cls, tls=(tls_cert, tls_key))

    main_port = int(os.environ.get("JARVIS_CLOUD_PORT", "18443") or "18443")
    srv = _HardenedHTTPServer(("0.0.0.0", main_port), handler_cls)
    print(f"Jarvis Cloud Primary listening on 0.0.0.0:{main_port}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
