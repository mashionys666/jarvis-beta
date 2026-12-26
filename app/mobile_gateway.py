#!/usr/bin/env python3
"""Jarvis OS — iPhone 快捷指令私密语音/文本直连网关（仅绑定 Tailscale 私网 / 本地回环）.

安全红线：
- 严禁裸露公网端口：仅绑定本机 Tailscale 加密私网 IP（100.64.0.0/10）或 127.0.0.1。
- 强鉴权：所有 /ask 请求必须携带 Authorization: Bearer <JARVIS_MOBILE_TOKEN>（存 .env，常时比对防时序攻击）。
- 全能力复用：请求直通 SessionOrchestrator（完整复用 AUTO 路由、四层记忆、核心准则回滚守卫与 DeepSeek 兜底）。
- 零空转开销：阻塞式 ThreadingHTTPServer，无请求时 0.00% CPU。
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import math
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import proc as jarvis_proc
from core.i18n import get_lang  # noqa: E402
from core.identity import get_agent_display_name, get_owner_title  # noqa: E402
from core.settings import get_cloud_host, get_cloud_port, get_setting, get_ssh_key_path, resolve_writable_env_file  # noqa: E402
from core.peer_settings import get_relay_settings  # noqa: E402
from core.tenant_media import encode_reply_images  # noqa: E402
from app.config import ATTACH_DIR, ENV_FILE, load_dotenv  # noqa: E402
from app.doc_extract import sanitize_attachment_filename, sniff_extension_from_bytes  # noqa: E402
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from app.owner_wechat import send_mobile_reply as send_wechat  # noqa: E402

MOBILE_PORT = 47292
WECHAT_SYNC_WAIT_SEC = 150.0
WECHAT_ACTIVITY_NOTICE_SEC = 30.0
WECHAT_SLOW_NOTICE_SEC = 60.0
MOBILE_SYNC_WAIT_SEC = 50.0  # iPhone 快捷指令同步等待上限；超时自动无感转微信交付结果，绝不丢单
MAX_ASK_BODY_BYTES = 36 * 1024 * 1024  # 支持多附件批量 Base64 透传（兼容 25MB 原始附件膨胀后 <=36MB）
OUTBOX_DIR = ROOT_DIR / "app" / ".outbox"
OUTBOX_MANIFEST = OUTBOX_DIR / "manifest.json"
_OUTBOX_LOCK = threading.Lock()


def wechat_notice_schedule() -> tuple[float, float]:
    """First check and quiet-turn deadline. Preserve explicitly chosen single timers, including off."""
    raw = os.environ.get("JARVIS_WECHAT_SLOW_NOTICE_SEC", "")
    if raw:
        try:
            seconds = float(raw)
            if math.isfinite(seconds):
                return seconds, seconds
        except ValueError:
            pass
    return WECHAT_ACTIVITY_NOTICE_SEC, WECHAT_SLOW_NOTICE_SEC


def wait_for_wechat_notice(finished, feedback, grace: float) -> bool:
    """One pending notice per question. The final reply can cancel either wait."""
    if grace > 0 and not feedback.has_operation_progress() and finished.wait(grace):
        return False
    return not finished.wait(feedback.notice_delay())


def build_wechat_slow_notice(data_dir: Path | None = None, *, feedback=None) -> str:
    from core.turn_feedback import Phase
    owner = get_owner_title(data_dir)
    english = get_lang(data_dir) == "en"
    message = feedback.mobile(english=english) if feedback else Phase.WAIT.text(english)
    return f"{owner}, {message}" if english else f"{owner}，{message}"


def stage_outbox_file(src_path: Path, ttl_hours: int = 24) -> str:
    """将待分享图片/文件拷入隔离沙箱 app/.outbox/ 并签发 24h 一次性加密访问 URL（严禁暴露任意磁盘路径）。"""
    if not src_path.is_file():
        raise FileNotFoundError(f"文件不存在：{src_path}")
    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", src_path.name) or "jarvis_file"
    token = secrets.token_urlsafe(18)
    stored_name = f"{token[:8]}_{safe_name}"
    dst = OUTBOX_DIR / stored_name
    shutil.copy2(src_path, dst)

    now = time.time()
    with _OUTBOX_LOCK:
        manifest: dict[str, dict] = {}
        if OUTBOX_MANIFEST.exists():
            try:
                manifest = json.loads(OUTBOX_MANIFEST.read_text(encoding="utf-8"))
            except Exception:
                manifest = {}
        # 顺手清理过期文件
        expired = [k for k, v in manifest.items() if float(v.get("exp", 0)) < now]
        for k in expired:
            old_f = OUTBOX_DIR / str(manifest[k].get("stored", ""))
            old_f.unlink(missing_ok=True)
            manifest.pop(k, None)

        manifest[token] = {"stored": stored_name, "orig": safe_name, "exp": now + ttl_hours * 3600}
        OUTBOX_MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    load_dotenv()
    cloud_host = get_cloud_host()
    cloud_port = str(get_cloud_port())
    quoted = urllib.parse.quote(safe_name)
    if cloud_host:
        return f"http://{cloud_host}:{cloud_port}/dl/{token}/{quoted}"
    domain = os.environ.get("NGROK_DOMAIN", "").strip()
    if domain and os.environ.get("JARVIS_DISABLE_NGROK", "0").strip() != "1":
        return f"https://{domain}/dl/{token}/{quoted}"
    return f"http://127.0.0.1:{MOBILE_PORT}/dl/{token}/{quoted}"
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")  # 可选兼容私网网段
_win_hidden_kwargs = jarvis_proc.win_subprocess_kwargs


def find_ngrok_exe() -> str | None:
    found = shutil.which("ngrok")
    if found:
        return found
    winget_root = Path(os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"))
    if winget_root.exists():
        for exe in winget_root.glob("Ngrok.Ngrok*\\ngrok.exe"):
            return str(exe)
    return None


def ensure_mobile_token() -> str:
    """确保当前实例 .env 中存在随机 32 字符 JARVIS_MOBILE_TOKEN，绝不跨实例污染根目录 .env。"""
    load_dotenv()
    existing = (os.environ.get("JARVIS_MOBILE_TOKEN") or get_setting("JARVIS_MOBILE_TOKEN")).strip()
    if existing:
        return existing

    token = secrets.token_urlsafe(24)
    os.environ["JARVIS_MOBILE_TOKEN"] = token
    target = resolve_writable_env_file()
    if target is None:
        return token
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        txt = target.read_text(encoding="utf-8") if target.exists() else ""
        if "JARVIS_MOBILE_TOKEN=" in txt:
            lines = [f"JARVIS_MOBILE_TOKEN={token}" if l.startswith("JARVIS_MOBILE_TOKEN=") else l for l in txt.splitlines()]
            txt = "\n".join(lines) + "\n"
        else:
            txt = txt.rstrip() + f"\n\n# iPhone 快捷指令私密直连鉴权 Token（仅 Tailscale 内网有效）\nJARVIS_MOBILE_TOKEN={token}\n"
        target.write_text(txt, encoding="utf-8")
    except OSError:
        pass
    return token


def detect_tailscale_ip() -> str | None:
    """检测本机 Tailscale 100.x.y.z 私网 IPv4（未安装或未登录返回 None）。"""
    # 1. 优先查 tailscale CLI
    ts_exe = shutil.which("tailscale") or (
        r"C:\Program Files\Tailscale\tailscale.exe"
        if Path(r"C:\Program Files\Tailscale\tailscale.exe").exists()
        else None
    )
    if ts_exe:
        try:
            r = jarvis_proc.run(
                [ts_exe, "ip", "-4"],
                capture_output=True,
                text=True,
                timeout=3,
                **_win_hidden_kwargs(),
            )
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    ip = line.strip()
                    try:
                        if ipaddress.ip_address(ip) in CGNAT_NET:
                            return ip
                    except ValueError:
                        continue
        except Exception:
            pass

    # 2. 兜底扫描本机网卡
    try:
        import psutil

        for _nic, addrs in psutil.net_if_addrs().items():
            for addr in addrs:
                if getattr(addr, "family", None) == 2:  # AF_INET
                    try:
                        if ipaddress.ip_address(addr.address) in CGNAT_NET:
                            return addr.address
                    except ValueError:
                        continue
    except Exception:
        pass
    return None


def _is_peer_disconnected(conn: socket.socket) -> bool:
    """非阻塞探测对端是否已发送 FIN / 关闭连接（含 SSH 反向隧道远端服务重启触发的 CHANNEL_EOF 半关闭）。"""
    orig_timeout = conn.gettimeout()
    try:
        conn.setblocking(False)
        peeked = conn.recv(1, socket.MSG_PEEK)
        return peeked == b""
    except BlockingIOError:
        return False
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        return True
    finally:
        try:
            conn.settimeout(orig_timeout)
        except OSError:
            pass


class MobileGatewayServer:
    """轻量嵌入式私密 HTTP 网关，供 iPhone 快捷指令直连本机 Jarvis。"""

    def __init__(
        self,
        orchestrator,
        on_mobile_exchange: Callable[[str, str], None] | None = None,
        port: int = MOBILE_PORT,
    ) -> None:
        from app.turn_updates import WeChatTurns
        self._wechat_turns = WeChatTurns()
        self._orch = orchestrator
        self._on_exchange = on_mobile_exchange
        self._port = port
        self._token = ensure_mobile_token()
        self._servers: list[ThreadingHTTPServer] = []
        self._threads: list[threading.Thread] = []
        self._ngrok_proc: subprocess.Popen | None = None
        self._tunnel_stop = threading.Event()
        self._proc_lock = threading.Lock()
        self._ssh_proc: subprocess.Popen | None = None
        self._tunnel_thread: threading.Thread | None = None
        self.bound_hosts: list[str] = []
        # 安全限流与防爆破锁（按来源 IP 统计：每分钟 <= 15 次，连续 5 次 401 锁定 15 分钟）
        self._sec_lock = threading.Lock()
        self._rate_hits: dict[str, deque[float]] = {}
        self._auth_fails: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}

    def _check_rate_and_lock(self, client_ip: str) -> tuple[bool, str]:
        now = time.monotonic()
        with self._sec_lock:
            until = self._locked_until.get(client_ip, 0.0)
            if now < until:
                rem = int(until - now)
                return False, f"鉴权连续失败已暂时锁定，请 {rem} 秒后再试。"
            dq = self._rate_hits.setdefault(client_ip, deque())
            while dq and (now - dq[0]) > 60.0:
                dq.popleft()
            if len(dq) >= 15:
                return False, "请求过于频繁（>15次/分钟），已触发限流保护。"
            dq.append(now)
        return True, ""

    def _record_auth_result(self, client_ip: str, ok: bool) -> None:
        with self._sec_lock:
            if ok:
                self._auth_fails.pop(client_ip, None)
                return
            cnt = self._auth_fails.get(client_ip, 0) + 1
            self._auth_fails[client_ip] = cnt
            if cnt >= 5:
                self._locked_until[client_ip] = time.monotonic() + 900.0
                self._auth_fails[client_ip] = 0
                append_blackbox("手机网关安全告警：触发防爆破锁定", f"- ip: `{client_ip}` 连续 5 次鉴权失败，已锁定 15 分钟。")

    def _make_handler(self):
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return  # 静默，不向控制台刷日志

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()

            def _check_auth(self) -> bool:
                auth = (self.headers.get("Authorization") or "").strip()
                if not auth.lower().startswith("bearer "):
                    return False
                provided = auth[7:].strip()
                return hmac.compare_digest(provided, gateway._token)

            def do_GET(self) -> None:
                clean_path = self.path.split("?", 1)[0]
                if clean_path.rstrip("/") == "/health":
                    # 绝不向外网泄露本机 Tailscale IP / 主机绑定信息
                    response = {"ok": True, "service": "jarvis-mobile"}
                    chat = self.headers.get("X-Jarvis-Chat")
                    if chat and self._check_auth():
                        response["control_target"] = gateway._wechat_turns.control_target(chat)
                        response["active_input"] = gateway._wechat_turns.target(chat)
                    self._send_json(200, response)
                    return
                if clean_path.rstrip("/") == "/wecom-callback":
                    from scripts.wecom_crypto import verify_echostr

                    load_dotenv()
                    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    try:
                        plain = verify_echostr(
                            token=os.environ.get("WECOM_CALLBACK_TOKEN", "").strip(),
                            encoding_aes_key=os.environ.get("WECOM_ENCODING_AES_KEY", "").strip(),
                            corp_id=os.environ.get("WECOM_CORP_ID", "").strip(),
                            msg_signature=(qs.get("msg_signature") or [""])[0],
                            timestamp=(qs.get("timestamp") or [""])[0],
                            nonce=(qs.get("nonce") or [""])[0],
                            echostr=(qs.get("echostr") or [""])[0],
                        )
                        raw = plain.encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    except Exception as exc:
                        err = f"verify_failed: {exc}".encode("utf-8")
                        self.send_response(403)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("Content-Length", str(len(err)))
                        self.end_headers()
                        self.wfile.write(err)
                    return
                if clean_path.startswith("/dl/"):
                    parts = clean_path.split("/")
                    if len(parts) >= 4:
                        dl_tok = parts[2].strip()
                        with _OUTBOX_LOCK:
                            manifest = {}
                            if OUTBOX_MANIFEST.exists():
                                try:
                                    manifest = json.loads(OUTBOX_MANIFEST.read_text(encoding="utf-8"))
                                except Exception:
                                    manifest = {}
                            entry = manifest.get(dl_tok)
                        if entry and float(entry.get("exp", 0)) >= time.time():
                            stored = str(entry.get("stored", ""))
                            orig = str(entry.get("orig", "file"))
                            fpath = (OUTBOX_DIR / stored).resolve()
                            if fpath.parent == OUTBOX_DIR.resolve() and fpath.is_file():
                                data = fpath.read_bytes()
                                mime = mimetypes.guess_type(orig)[0] or "application/octet-stream"
                                is_inline = mime.startswith("image/") or mime == "application/pdf"
                                disp = "inline" if is_inline else "attachment"
                                encoded_name = urllib.parse.quote(orig)
                                self.send_response(200)
                                self.send_header("Content-Type", mime)
                                self.send_header("Content-Length", str(len(data)))
                                self.send_header("Content-Disposition", f"{disp}; filename*=UTF-8''{encoded_name}")
                                self.end_headers()
                                self.wfile.write(data)
                                return
                    self._send_json(404, {"ok": False, "error": "expired_or_invalid_link"})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def _drain_small_body(self) -> None:
                try:
                    n = int(self.headers.get("Content-Length") or "0")
                    if 0 < n <= 65536:
                        self.rfile.read(n)
                except Exception:
                    pass

            def do_POST(self) -> None:
                if self.path.rstrip("/") != "/ask":
                    self._drain_small_body()
                    self._send_json(404, {"ok": False, "error": "not_found", "reply": "接口路径无效。"})
                    return
                # 取 X-Forwarded-For 最右侧由反代（Ngrok）追加的真实源 IP，防伪造请求头绕过防爆破锁
                xff = (self.headers.get("X-Forwarded-For") or "").strip()
                client_ip = xff.split(",")[-1].strip() if xff else self.client_address[0]
                allowed, deny_reason = gateway._check_rate_and_lock(client_ip)
                if not allowed:
                    self._drain_small_body()
                    self._send_json(429, {"ok": False, "error": "rate_limited", "reply": deny_reason})
                    return

                auth_ok = self._check_auth()
                gateway._record_auth_result(client_ip, auth_ok)
                if not auth_ok:
                    self._drain_small_body()
                    self._send_json(
                        401,
                        {"ok": False, "error": "unauthorized", "reply": "鉴权失败(401)：请检查快捷指令 Authorization Token。"},
                    )
                    return

                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_length", "reply": "请求长度格式错误。"})
                    return
                if length <= 0 or length > MAX_ASK_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "payload_too_large", "reply": "请求体超过 28MB 批量上限。"})
                    return

                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    self._send_json(400, {"ok": False, "error": "invalid_json", "reply": "请求 JSON 解析失败。"})
                    return

                text = str(body.get("text") or "").strip()
                source = str(body.get("source") or "shortcut").strip().lower()
                from app.turn_updates import Addition, wechat_chat, wechat_owner, RESET_CHAT
                chat = wechat_chat(body, source, text)
                turns = gateway._wechat_turns
                # Pin before decoding media or starting speech recognition.
                pinned = body.get("control_for", body.get("append_to", turns.control_target(chat)))
                target = body["append_to"] if "append_to" in body else (turns.target(chat) if chat else "")
                if "append_to" in body and not target and chat and turns.control_target(chat) and not pinned:
                    self._send_json(200, {"ok": False, "reply": "收到资料后任务已切换，请重新发送，避免用错资料。"})
                    return
                attachments: list[Path] = []

                def _alloc_attach_path(safe_orig: str) -> Path:
                    ATTACH_DIR.mkdir(parents=True, exist_ok=True)
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                    prefix = ".env-mobile_" if safe_orig.casefold().startswith(".env") else "mobile_"
                    cand = ATTACH_DIR / f"{prefix}{ts}_{safe_orig}"
                    if not cand.exists():
                        return cand
                    seq = 2
                    while True:
                        alt = ATTACH_DIR / f"{prefix}{ts}_{seq}_{safe_orig}"
                        if not alt.exists():
                            return alt
                        seq += 1

                def _decode_part(encoded: str) -> bytes:
                    if "," in encoded and (source != "wechat" or encoded.startswith("data:")):
                        encoded = encoded.split(",", 1)[1]
                    raw = base64.b64decode(encoded, validate=source == "wechat")
                    if source == "wechat" and not raw:
                        raise ValueError("empty media part")
                    return raw

                def _save_part(path: Path, raw: bytes) -> None:
                    with path.open("xb") as dest:
                        try:
                            dest.write(raw)
                            dest.flush()
                        except OSError:
                            dest.close()
                            path.unlink(missing_ok=True)
                            raise
                    attachments.append(path)

                img_b64 = str(body.get("image_base64") or "").strip()
                if img_b64:
                    try:
                        raw_img = _decode_part(img_b64)
                        img_ext = sniff_extension_from_bytes(raw_img, ".jpg")
                        ATTACH_DIR.mkdir(parents=True, exist_ok=True)
                        img_path = ATTACH_DIR / f"mobile_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{img_ext}"
                        _save_part(img_path, raw_img)
                    except Exception:
                        pass

                file_b64 = str(body.get("file_base64") or "").strip()
                if file_b64:
                    try:
                        raw_f = _decode_part(file_b64)
                        ext = str(body.get("file_ext") or "").strip()
                        if not ext:
                            ext = sniff_extension_from_bytes(raw_f, ".bin")
                        raw_fname = str(body.get("file_name") or "").strip()
                        if raw_fname:
                            safe_orig = sanitize_attachment_filename(raw_fname, fallback_ext=ext)
                            f_path = _alloc_attach_path(safe_orig)
                        else:
                            if not ext.startswith("."):
                                ext = "." + ext
                            ext = re.sub(r"[^.a-zA-Z0-9]", "", ext)[:10] or ".bin"
                            ATTACH_DIR.mkdir(parents=True, exist_ok=True)
                            f_path = ATTACH_DIR / f"mobile_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
                        _save_part(f_path, raw_f)
                    except Exception:
                        pass

                raw_att_list = body.get("attachments")
                if isinstance(raw_att_list, list):
                    for item in raw_att_list[:16]:
                        if not isinstance(item, dict):
                            continue
                        b64_s = str(item.get("b64") or item.get("data") or "").strip()
                        if not b64_s:
                            continue
                        try:
                            raw_bytes = _decode_part(b64_s)
                            raw_ext = str(item.get("ext") or "").strip()
                            raw_name = str(item.get("name") or item.get("filename") or "").strip()
                            if not raw_ext and not Path(raw_name).suffix:
                                raw_ext = sniff_extension_from_bytes(raw_bytes, ".bin")
                            safe_orig = sanitize_attachment_filename(raw_name, fallback_ext=raw_ext or ".bin")
                            dst_path = _alloc_attach_path(safe_orig)
                            _save_part(dst_path, raw_bytes)
                        except Exception:
                            continue

                if source == "wechat":
                    expected = int(bool(img_b64)) + int(bool(file_b64))
                    if isinstance(raw_att_list, list):
                        expected += len(raw_att_list)
                    if (raw_att_list is not None and not isinstance(raw_att_list, list)) or len(attachments) != expected:
                        # Only files exclusively created by this request may be discarded.
                        for path in attachments:
                            try:
                                path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        self._send_json(400, {"ok": False, "error": "incomplete_attachments",
                                              "reply": "本机没收到完整附件，这次没有执行。请重新发送附件和说明。"})
                        return
                if not text and not attachments:
                    self._send_json(400, {"ok": False, "error": "empty_prompt", "reply": f"没有收到有效语音或文字内容，{get_owner_title()}。"})
                    return

                display_q = str(body.get("display_label") or text or "[移动多媒体]").strip()
                from core.turn_feedback import is_turn_stop
                owner_text = str(body.get("owner_text", text))
                if chat and pinned and body.get("voice_without_transcript") is True and len(attachments) == 1:
                    # Decode on this HTTP worker, not behind the running model's lock.
                    import asyncio
                    from app.doc_extract import AUDIO_EXTS
                    from app.voice_stt import transcribe_turn_audio
                    if attachments[0].suffix.lower() in AUDIO_EXTS:
                        try:
                            spoken, = asyncio.run(transcribe_turn_audio(attachments))
                        except Exception:
                            spoken = ""
                        if not spoken.strip():
                            self._send_json(200, {"ok": False, "reply": "没听清这条语音。如需停止，请发文字「停止」。"})
                            return
                        if pinned != turns.control_target(chat):
                            self._send_json(200, {"ok": False, "reply": "原任务已经结束，未将语音用于其他任务。"})
                            return
                        text = owner_text = spoken.strip()
                        attachments = []
                        display_q = "🎙 " + owner_text
                        body = {}
                from app.native_work import MobileReview
                from core.turn_feedback import review_token
                if chat and (token := review_token(owner_text)):
                    accepted = not attachments and turns.answer_review(chat, pinned, token)
                    self._send_json(200, {"ok": True, "async_handoff": bool(accepted),
                                          "reply": "" if accepted else "本会话没有匹配的有效授权，未执行操作。"})
                    return
                if chat and not attachments and is_turn_stop(owner_text):
                    notice = turns.stop(chat, pinned)
                    self._send_json(200, {"ok": True, "async_handoff": not notice, "reply": notice})
                    return
                if target:
                    item = Addition("" if body.get("material_only") is True else owner_text,
                                    tuple(attachments), display_q, body.get("voice_without_transcript") is True)
                    if chat and turns.offer(chat, target, item):
                        # The original request retains the only timer and the only response path.
                        self._send_json(200, {"ok": True, "async_handoff": True, "appended": True, "reply": ""})
                    else:
                        self._send_json(200, {"ok": False, "reply": "没能追加到刚才的任务。请把这条内容单独发一次。"})
                    return
                updates = turns.start(chat) if chat else None
                reply_path = "当前就在本人微信会话中，回复会自动回到这里，无需另行推送。" if source == "wechat" else ""

                if updates is not None:
                    updates.review = MobileReview(lambda body: send_wechat(get_agent_display_name(), body)[0])
                safe_prompt = (
                    "【来源：远程移动入口。本人请求按已授权的工作区和原生能力办理。"
                    f"不可逆操作须确认，保护凭据与系统配置。{reply_path}】\n{text}"
                )

                done_evt = threading.Event()
                handoff_lock = threading.Lock()
                handed_off = False
                result: dict[str, object] = {"ok": False, "reply": ""}

                def _deliver_late_to_wechat(reply_text: str) -> None:
                    if gateway._on_exchange:
                        try:
                            gateway._on_exchange(display_q, reply_text)
                        except Exception:
                            pass
                    try:
                        # 直接发送纯净正文（不挂生硬标题头，不复述内部提示词）
                        send_wechat(get_agent_display_name(), reply_text)
                    except Exception:
                        pass

                def _complete(reply_text: str, ok: bool) -> None:
                    nonlocal display_q
                    turns.finish(chat, updates)
                    with handoff_lock:
                        if done_evt.is_set():
                            return
                        if updates and updates.history:
                            display_q = "\n".join([display_q, *updates.history])
                        late = handed_off
                        if not late:
                            result.update(ok=ok, reply=reply_text)
                        done_evt.set()
                    if late:
                        threading.Thread(target=_deliver_late_to_wechat, args=(reply_text,), daemon=True).start()

                voice_options = {"voice_without_transcript": True} if (
                    source == "wechat" and body.get("voice_without_transcript") is True
                ) else {}
                from app.turn_feedback import TurnFeedback, submit_tracked
                feedback = TurnFeedback()
                reset_scope = RESET_CHAT.set(wechat_owner(body, source))
                try:
                    if updates is not None:
                        from app.turn_updates import stopped_message
                        voice_options["on_stopped"] = lambda: _complete(stopped_message(get_lang(), updates.handle), True)
                    submit_tracked(gateway._orch, feedback,
                        safe_prompt,
                        on_done=lambda text: _complete(text, True),
                        on_error=lambda text: _complete(text, False),
                        attachments=attachments, updates=updates,
                        channel="mobile", wechat_reply=source == "wechat",
                        **voice_options,
                    )
                except Exception:
                    _complete("本机暂时无法接收这次请求。", False)
                finally:
                    RESET_CHAT.reset(reset_scope)
                wait_limit = WECHAT_SYNC_WAIT_SEC if source == "wechat" else MOBILE_SYNC_WAIT_SEC
                notice_not_sent = threading.Event()
                first, deadline = wechat_notice_schedule() if source == "wechat" else (0.0, 0.0)

                def _push_if_pending() -> None:
                    if not wait_for_wechat_notice(done_evt, feedback, deadline - first):
                        return
                    title = get_agent_display_name()
                    notice = build_wechat_slow_notice(feedback=feedback)
                    if not done_evt.is_set() and not (updates and updates.review and updates.review.waiting):
                        accepted, code = send_wechat(title, notice)
                        if not accepted and code in ("WECOM_CONFIG_ERR", "WECOM_PRE_SEND_UNAVAILABLE"):
                            notice_not_sent.set()

                if 0 < first <= deadline < wait_limit:
                    done_evt.wait(timeout=first)
                    if not done_evt.is_set():
                        threading.Thread(target=_push_if_pending, daemon=True).start()
                        done_evt.wait(timeout=max(0.1, wait_limit - first))
                else:
                    notice_not_sent.set()
                    done_evt.wait(timeout=wait_limit)
                if not done_evt.is_set():
                    with handoff_lock:
                        if not done_evt.is_set():
                            handed_off = True
                    if handed_off:
                        reply = ""
                        if notice_not_sent.is_set():
                            if source != "wechat":
                                reply = f"收到，{get_owner_title()}，正在后台深算，算完直接发到您微信。"
                            elif get_lang() == "en":
                                reply = "Still working through the details — I'll send the full result once ready."
                            else:
                                reply = "还在整理细节，弄完直接发给您。"
                        append_blackbox("移动长任务转微信异步交付", f"- source: `{source}` | from: `{client_ip}`")
                        try:
                            self._send_json(
                                200,
                                {
                                    "ok": True,
                                    "async_handoff": True,
                                    "reply": reply,
                                },
                            )
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError) as exc:
                            append_blackbox(
                                "移动网关异步回执写回断连",
                                f"- source: `{source}` | from: `{client_ip}` | err: `{type(exc).__name__}: {exc}`",
                            )
                        return

                reply_str = str(result["reply"])
                if gateway._on_exchange:
                    try:
                        gateway._on_exchange(display_q, result["reply"])
                    except Exception:
                        pass
                append_blackbox(f"移动网关请求 [{source}]", f"- from: `{client_ip}`\n- text: {display_q[:120]}")
                peer_eof = _is_peer_disconnected(self.connection)
                send_exc: Exception | None = None
                response = {"ok": bool(result["ok"]), "reply": reply_str}
                delivery = getattr(result["reply"], "wechat", None)
                if source == "wechat" and delivery and (len(delivery.chunks) > 1 or delivery.images):
                    response["wechat"] = {"chunks": delivery.chunks, "images": encode_reply_images(delivery)}
                try:
                    self._send_json(200 if result["ok"] else 500, response)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError) as exc:
                    send_exc = exc

                if (send_exc is not None or peer_eof) and reply_str.strip():
                    pushed_ok = False
                    push_detail = "skipped"
                    try:
                        pushed_ok, push_detail = send_wechat(get_agent_display_name(), result["reply"])
                    except Exception as push_exc:
                        push_detail = f"{type(push_exc).__name__}: {push_exc}"
                    reason_tag = f"{type(send_exc).__name__}: {send_exc}" if send_exc is not None else "SSH_CHANNEL_EOF/peer_half_closed"
                    append_blackbox(
                        "移动网关断连本机直推兜底",
                        f"- source: `{source}` | from: `{client_ip}` | reason: `{reason_tag}`\n"
                        f"- wechat_fallback: ok={pushed_ok} ({push_detail})",
                    )

        return Handler

    def start(self) -> list[str]:
        hosts = ["127.0.0.1"]
        ts_ip = detect_tailscale_ip()
        if ts_ip and ts_ip not in hosts:
            hosts.append(ts_ip)

        handler_cls = self._make_handler()
        for host in hosts:
            try:
                srv = ThreadingHTTPServer((host, self._port), handler_cls)
                srv.daemon_threads = True
                t = threading.Thread(target=srv.serve_forever, name=f"JarvisMobile-{host}", daemon=True)
                t.start()
                self._servers.append(srv)
                self._threads.append(t)
                self.bound_hosts.append(f"{host}:{self._port}")
            except OSError:
                continue

        if not get_relay_settings()[1] and not self._start_ecs_tunnel_if_configured():
            self._start_ngrok_if_configured()
        return list(self.bound_hosts)

    def _start_ecs_tunnel_if_configured(self) -> bool:
        load_dotenv()
        cloud_host = get_cloud_host()
        key_path = get_ssh_key_path()
        ssh_exe = shutil.which("ssh")
        if not (cloud_host and key_path and key_path.is_file() and ssh_exe):
            return False

        def _keepalive_loop() -> None:
            cmd = [
                ssh_exe,
                "-N",
                "-i",
                str(key_path),
                "-o",
                "StrictHostKeyChecking=yes",
                "-o", "BatchMode=yes",
                "-o", "ForwardAgent=no",
                "-o",
                "ServerAliveInterval=25",
                "-o",
                "ServerAliveCountMax=3",
                "-o",
                "ExitOnForwardFailure=yes",
                "-R",
                f"127.0.0.1:{ self._port }:127.0.0.1:{ self._port }",
                f"root@{cloud_host}",
            ]
            while not self._tunnel_stop.is_set():
                proc: subprocess.Popen | None = None
                try:
                    with self._proc_lock:
                        if self._tunnel_stop.is_set():
                            break
                        proc = jarvis_proc.popen(
                            cmd,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            **_win_hidden_kwargs(below_normal=True),
                        )
                        self._ssh_proc = proc
                    proc.wait()
                except Exception:
                    pass
                finally:
                    with self._proc_lock:
                        if self._ssh_proc is proc:
                            self._ssh_proc = None
                if not self._tunnel_stop.is_set():
                    self._tunnel_stop.wait(5.0)

        self._tunnel_thread = threading.Thread(target=_keepalive_loop, name="JarvisECSTunnel", daemon=True)
        self._tunnel_thread.start()
        cport = str(get_cloud_port())
        self.bound_hosts.append(f"http://{cloud_host}:{cport}")
        return True

    def _start_ngrok_if_configured(self) -> None:
        load_dotenv()
        if os.environ.get("JARVIS_DISABLE_NGROK", "0").strip() == "1":
            return
        domain = os.environ.get("NGROK_DOMAIN", "").strip()
        if not domain:
            return
        exe = find_ngrok_exe()
        if not exe:
            return
        try:
            with self._proc_lock:
                self._ngrok_proc = jarvis_proc.popen(
                    [exe, "http", f"--domain={domain}", f"127.0.0.1:{self._port}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_win_hidden_kwargs(below_normal=True),
                )
            self.bound_hosts.append(f"https://{domain}")
        except OSError:
            self._ngrok_proc = None

    def stop(self) -> None:
        self._tunnel_stop.set()
        with self._proc_lock:
            ssh_proc = self._ssh_proc
            self._ssh_proc = None
            ngrok_proc = self._ngrok_proc
            self._ngrok_proc = None

        for proc in (ssh_proc, ngrok_proc):
            if proc is not None and proc.poll() is None:
                try:
                    from app.game_guard import kill_process_tree

                    kill_process_tree(proc.pid)
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass

        if self._tunnel_thread is not None and self._tunnel_thread.is_alive():
            self._tunnel_thread.join(timeout=2.0)
        self._tunnel_thread = None

        for srv in self._servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        self._servers.clear()
        self._threads.clear()


def main() -> int:
    ts_ip = detect_tailscale_ip()
    ensure_mobile_token()
    print(f"tailscale_ip={ts_ip or 'NOT_CONNECTED'} port={MOBILE_PORT} token_ready=True")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
