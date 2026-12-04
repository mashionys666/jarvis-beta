"""Cloud HTTP ingress limits, worker callback spool, and desktop wake coordination."""

from __future__ import annotations

import os
import re
import secrets
import ssl
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path


MAX_ACTIVE_CONNS_TOTAL = int(os.environ.get("JARVIS_MAX_ACTIVE_CONNS", "96") or "96")
MAX_ACTIVE_CONNS_PER_IP = int(os.environ.get("JARVIS_MAX_CONNS_PER_IP", "16") or "16")
_WAF_LOG_LOCK = threading.Lock()
_SAFE_IP_TOKEN_RE = re.compile(r"^[0-9a-fA-F:.]{3,64}$")


def _normalize_client_ip(ip: str) -> str:
    s = (ip or "").strip()
    if s.startswith("::ffff:"):
        s = s[7:]
    return s


def _is_exempt_ip(ip: str) -> bool:
    s = _normalize_client_ip(ip)
    return not s or s == "::1" or s.startswith("127.")


def write_waf_event(ip: str, status_code: int, method: str, raw_path: str,
                    log_path: Path, max_bytes: int, keep_bytes: int) -> None:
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
            if not log_path.parent.exists():
                return
            if log_path.exists() and log_path.stat().st_size >= max_bytes:
                with open(log_path, "rb+") as rfp:
                    size = rfp.seek(0, os.SEEK_END)
                    keep_from = max(0, size - keep_bytes)
                    rfp.seek(keep_from, os.SEEK_SET)
                    tail = rfp.read()
                    nl = tail.find(b"\n")
                    if 0 <= nl < len(tail) - 1:
                        tail = tail[nl + 1 :]
                    rfp.seek(0, os.SEEK_SET)
                    rfp.write(tail)
                    rfp.truncate()
            with open(log_path, "ab") as fp:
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


def spool_worker_callback(raw_path: str, raw_body: bytes, spool_dir: Path) -> bool:
    """当 127.0.0.1:18444 瞬时重启不可达时，将原始路径与回调密文落盘 spool/（硬限 200 条 / 50MB）."""
    try:
        spool_dir.mkdir(parents=True, exist_ok=True)
        existing = list(spool_dir.glob("*.bin"))
        if len(existing) >= 200 or sum(p.stat().st_size for p in existing) >= 50 * 1024 * 1024:
            return False
        fname = f"{int(time.time() * 1000)}_{secrets.token_hex(4)}.bin"
        fd, tmp_p = tempfile.mkstemp(prefix=".sp_", suffix=".tmp", dir=str(spool_dir))
        with os.fdopen(fd, "wb") as fp:
            fp.write(raw_path.encode("utf-8") + b"\n" + raw_body)
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_p, 0o644)
        os.replace(tmp_p, spool_dir / fname)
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
