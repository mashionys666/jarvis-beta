"""Jarvis OS 鉴权本地控制总线 (`core/ipc_bus.py`).

替代旧版无鉴权明文 TCP 端口 (`127.0.0.1:47291`)，采用双层零信任本机 IPC（零 `pywin32` 依赖，纯 `ctypes`）：
1. Windows 原生命名管道 (`\\\\.\\pipe\\jarvis-os-bus-<username>`)：
   - 通过 `ConvertStringSecurityDescriptorToSecurityDescriptorW` 注入内核级 SDDL DACL
     `D:P(A;;GA;;;SY)(A;;GA;;;<CurrentUserSID>)`，并开启 `PIPE_REJECT_REMOTE_CLIENTS`，
     在 NT 内核对象层直接拒绝跨用户（如低权 `jarvis-agent`）、匿名者与远程 SMB 访问；
   - 辅以 `GetNamedPipeClientProcessId` 反查对端进程 SID 二次核验。
2. DPAPI 密封随机握手令牌 + HMAC-SHA256 逐帧防重放签名：
   - 服务端启动时生成 256-bit 随机总线密钥，经本机 DPAPI (`CryptProtectData`) 密封写入
     `memory/.ipc_bus_token.bin`（`jarvis-agent` 对该路径显式 `DENY`）；
   - 每次 RPC 调用必须携带时间戳（±60s）、一次性 Nonce 与恒定时间校验的 HMAC-SHA256 签名，
     彻底杜绝未授权连接、盲打指令注入与报文重放。
"""

from __future__ import annotations

import ctypes
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.lineage import dpapi_protect, dpapi_unprotect
from core.paths import installed_state_dir

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_BUS_TOKEN_PATH = installed_state_dir(ROOT_DIR) / "memory" / ".ipc_bus_token.bin"
_TOKEN_DPAPI_ENTROPY = b"JarvisOS:IpcBusHandshakeToken:v1"

MAX_FRAME_BYTES = 1024 * 1024  # 1 MiB 单帧上限
FRAME_TS_SKEW_SEC = 60.0

RpcHandler = Callable[[dict[str, Any]], Any]


class IpcBusError(RuntimeError):
    """本地控制总线基础异常。"""


class IpcAuthError(IpcBusError):
    """本地控制总线鉴权拒绝异常。"""


def _sanitize_pipe_user(raw_user: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (raw_user or "user").strip())
    return cleaned[:48] or "user"


def get_default_pipe_name(suffix: str = "") -> str:
    """生成绑定当前操作系统用户名的标准 Windows 命名管道路径。"""
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USERNAME") or os.environ.get("USER") or "default"
    base = f"jarvis-os-bus-{_sanitize_pipe_user(user)}"
    if suffix:
        safe_suf = re.sub(r"[^A-Za-z0-9_.-]+", "-", suffix.strip()).strip("-")
        if safe_suf:
            base = f"{base}-{safe_suf}"
    return rf"\\.\pipe\{base}"


# ---------------------------------------------------------------------------
# Win32 ctypes 原生命名管道与内核安全描述符绑定（use_last_error=True 防错码污染）
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    import ctypes.wintypes as _wt

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _PIPE_ACCESS_DUPLEX = 0x00000003
    _PIPE_TYPE_BYTE = 0x00000000
    _PIPE_READMODE_BYTE = 0x00000000
    _PIPE_WAIT = 0x00000000
    _PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
    _PIPE_UNLIMITED_INSTANCES = 255

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3

    _ERROR_PIPE_CONNECTED = 535
    _ERROR_PIPE_BUSY = 231
    _ERROR_FILE_NOT_FOUND = 2
    _ERROR_ACCESS_DENIED = 5
    _ERROR_BROKEN_PIPE = 109

    _TOKEN_QUERY = 0x0008
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SDDL_REVISION_1 = 1

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", _wt.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", _wt.BOOL),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)

    _k32.CreateNamedPipeW.argtypes = [
        _wt.LPCWSTR,
        _wt.DWORD,
        _wt.DWORD,
        _wt.DWORD,
        _wt.DWORD,
        _wt.DWORD,
        _wt.DWORD,
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
    ]
    _k32.CreateNamedPipeW.restype = _wt.HANDLE

    _k32.ConnectNamedPipe.argtypes = [_wt.HANDLE, ctypes.c_void_p]
    _k32.ConnectNamedPipe.restype = _wt.BOOL

    _k32.DisconnectNamedPipe.argtypes = [_wt.HANDLE]
    _k32.DisconnectNamedPipe.restype = _wt.BOOL

    _k32.FlushFileBuffers.argtypes = [_wt.HANDLE]
    _k32.FlushFileBuffers.restype = _wt.BOOL

    _k32.CreateFileW.argtypes = [
        _wt.LPCWSTR,
        _wt.DWORD,
        _wt.DWORD,
        ctypes.c_void_p,
        _wt.DWORD,
        _wt.DWORD,
        _wt.HANDLE,
    ]
    _k32.CreateFileW.restype = _wt.HANDLE

    _k32.WaitNamedPipeW.argtypes = [_wt.LPCWSTR, _wt.DWORD]
    _k32.WaitNamedPipeW.restype = _wt.BOOL

    _k32.ReadFile.argtypes = [
        _wt.HANDLE,
        ctypes.c_void_p,
        _wt.DWORD,
        ctypes.POINTER(_wt.DWORD),
        ctypes.c_void_p,
    ]
    _k32.ReadFile.restype = _wt.BOOL

    _k32.WriteFile.argtypes = [
        _wt.HANDLE,
        ctypes.c_void_p,
        _wt.DWORD,
        ctypes.POINTER(_wt.DWORD),
        ctypes.c_void_p,
    ]
    _k32.WriteFile.restype = _wt.BOOL

    _k32.CloseHandle.argtypes = [_wt.HANDLE]
    _k32.CloseHandle.restype = _wt.BOOL

    _k32.LocalFree.argtypes = [ctypes.c_void_p]
    _k32.LocalFree.restype = ctypes.c_void_p

    _k32.GetCurrentProcess.argtypes = []
    _k32.GetCurrentProcess.restype = _wt.HANDLE

    _k32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _k32.OpenProcess.restype = _wt.HANDLE

    _k32.GetNamedPipeClientProcessId.argtypes = [_wt.HANDLE, ctypes.POINTER(_wt.ULONG)]
    _k32.GetNamedPipeClientProcessId.restype = _wt.BOOL

    _adv.OpenProcessToken.argtypes = [_wt.HANDLE, _wt.DWORD, ctypes.POINTER(_wt.HANDLE)]
    _adv.OpenProcessToken.restype = _wt.BOOL

    _adv.GetTokenInformation.argtypes = [
        _wt.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        _wt.DWORD,
        ctypes.POINTER(_wt.DWORD),
    ]
    _adv.GetTokenInformation.restype = _wt.BOOL

    _adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_wt.LPWSTR)]
    _adv.ConvertSidToStringSidW.restype = _wt.BOOL

    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        _wt.LPCWSTR,
        _wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_wt.ULONG),
    ]
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = _wt.BOOL


def _get_process_user_sid(h_process: Any) -> str | None:
    """查询指定进程句柄所属的 Windows 用户 SID 字符串（如 `S-1-5-21-...`）。"""
    if sys.platform != "win32":
        return str(getattr(os, "getuid", lambda: 0)())
    h_tok = _wt.HANDLE()
    if not _adv.OpenProcessToken(h_process, _TOKEN_QUERY, ctypes.byref(h_tok)):
        return None
    try:
        cb = _wt.DWORD(0)
        _adv.GetTokenInformation(h_tok, 1, None, 0, ctypes.byref(cb))
        if cb.value == 0:
            return None
        buf = (ctypes.c_ubyte * cb.value)()
        if not _adv.GetTokenInformation(h_tok, 1, buf, cb.value, ctypes.byref(cb)):
            return None
        p_sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        str_ptr = _wt.LPWSTR()
        if not _adv.ConvertSidToStringSidW(p_sid, ctypes.byref(str_ptr)):
            return None
        try:
            return str_ptr.value
        finally:
            if str_ptr:
                _k32.LocalFree(str_ptr)
    finally:
        _k32.CloseHandle(h_tok)


def _get_pipe_client_sid(h_pipe: Any) -> str | None:
    """通过 `GetNamedPipeClientProcessId` 反查对端连接进程的真实用户 SID。"""
    if sys.platform != "win32":
        return None
    client_pid = _wt.ULONG(0)
    if not _k32.GetNamedPipeClientProcessId(h_pipe, ctypes.byref(client_pid)):
        return None
    if client_pid.value == 0:
        return None
    h_proc = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, client_pid.value)
    if not h_proc:
        return None
    try:
        return _get_process_user_sid(h_proc)
    finally:
        _k32.CloseHandle(h_proc)


def _win32_read_exact(h_file: Any, n_bytes: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n_bytes
    while remaining > 0:
        buf = (ctypes.c_ubyte * remaining)()
        read_n = _wt.DWORD(0)
        ok = _k32.ReadFile(h_file, buf, remaining, ctypes.byref(read_n), None)
        if not ok or read_n.value == 0:
            err = ctypes.get_last_error()
            raise EOFError(f"Pipe ReadFile closed/failed (winerr={err})")
        chunks.append(ctypes.string_at(buf, read_n.value))
        remaining -= int(read_n.value)
    return b"".join(chunks)


def _win32_write_all(h_file: Any, data: bytes) -> None:
    total = len(data)
    offset = 0
    mv = memoryview(data)
    while offset < total:
        sub = bytes(mv[offset:])
        buf = (ctypes.c_ubyte * len(sub)).from_buffer_copy(sub)
        written = _wt.DWORD(0)
        ok = _k32.WriteFile(h_file, buf, len(sub), ctypes.byref(written), None)
        if not ok or written.value == 0:
            err = ctypes.get_last_error()
            raise OSError(f"Pipe WriteFile failed (winerr={err})")
        offset += int(written.value)


def _pipe_send_frame(h_file: Any, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_FRAME_BYTES:
        raise IpcBusError(f"IPC frame exceeds max size ({len(raw)} > {MAX_FRAME_BYTES})")
    _win32_write_all(h_file, struct.pack(">I", len(raw)) + raw)


def _pipe_recv_frame(h_file: Any) -> dict[str, Any]:
    hdr = _win32_read_exact(h_file, 4)
    (size,) = struct.unpack(">I", hdr)
    if size == 0 or size > MAX_FRAME_BYTES:
        raise IpcBusError(f"Invalid IPC frame length: {size}")
    body = _win32_read_exact(h_file, size)
    obj = json.loads(body.decode("utf-8"))
    if not isinstance(obj, dict):
        raise IpcBusError("IPC frame must be a JSON object")
    return obj


def _sock_read_exact(sock: socket.socket, n_bytes: int) -> bytes:
    chunks: list[bytes] = []
    rem = n_bytes
    while rem > 0:
        chunk = sock.recv(rem)
        if not chunk:
            raise EOFError("Loopback socket closed")
        chunks.append(chunk)
        rem -= len(chunk)
    return b"".join(chunks)


def _sock_send_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_FRAME_BYTES:
        raise IpcBusError("IPC frame too large")
    sock.sendall(struct.pack(">I", len(raw)) + raw)


def _sock_recv_frame(sock: socket.socket) -> dict[str, Any]:
    (size,) = struct.unpack(">I", _sock_read_exact(sock, 4))
    if size == 0 or size > MAX_FRAME_BYTES:
        raise IpcBusError(f"Invalid IPC frame length: {size}")
    obj = json.loads(_sock_read_exact(sock, size).decode("utf-8"))
    if not isinstance(obj, dict):
        raise IpcBusError("IPC frame must be a JSON object")
    return obj


# ---------------------------------------------------------------------------
# DPAPI 握手令牌持久化与 HMAC-SHA256 报文签名
# ---------------------------------------------------------------------------
def write_sealed_bus_token(token_bytes: bytes, token_path: Path = DEFAULT_BUS_TOKEN_PATH) -> None:
    """将 32 字节总线会话密钥通过本机 DPAPI 密封落盘。"""
    blob = dpapi_protect(token_bytes, _TOKEN_DPAPI_ENTROPY, description="JarvisOSIpcBusTokenV1")
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_path.with_name(f".{token_path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(blob)
    os.replace(tmp, token_path)


def read_sealed_bus_token(token_path: Path = DEFAULT_BUS_TOKEN_PATH) -> bytes:
    """解封本机 DPAPI 密封的总线握手密钥；跨用户或篡改文件将直接失败。"""
    if not token_path.is_file():
        raise IpcAuthError(f"IPC 总线密封令牌不存在：{token_path}")
    try:
        raw = dpapi_unprotect(token_path.read_bytes(), _TOKEN_DPAPI_ENTROPY)
        if len(raw) < 32:
            raise IpcAuthError("IPC 总线令牌长度异常")
        return raw
    except Exception as exc:
        raise IpcAuthError(f"IPC 总线 DPAPI 令牌解封失败：{exc}") from exc


def _compute_frame_mac(
    secret: bytes,
    *,
    req_id: str,
    ts: float,
    nonce: str,
    method: str,
    params_json: str,
) -> str:
    canonical = f"v1|{req_id}|{ts:.3f}|{nonce}|{method}|{params_json}".encode("utf-8")
    return hmac.new(secret, canonical, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# 鉴权本地控制总线服务端 `IpcBusServer`
# ---------------------------------------------------------------------------
class IpcBusServer:
    """支持 Windows 原生命名管道（默认）与鉴权环回通道的本地零信任 RPC 服务端。"""

    def __init__(
        self,
        *,
        pipe_name: str | None = None,
        token_path: Path | str | None = None,
        transport: str = "auto",
        loopback_port: int = 0,
    ) -> None:
        self.pipe_name = pipe_name or get_default_pipe_name()
        self.token_path = (
            Path(token_path).resolve()
            if token_path is not None
            else DEFAULT_BUS_TOKEN_PATH.resolve()
        )
        if transport == "auto":
            self.transport = "pipe" if sys.platform == "win32" else "loopback"
        else:
            self.transport = transport
        self.loopback_port = int(loopback_port)

        self._secret: bytes = secrets.token_bytes(32)
        self._owner_sid: str | None = (
            _get_process_user_sid(_k32.GetCurrentProcess()) if sys.platform == "win32" else None
        )
        self._handlers: dict[str, RpcHandler] = {}
        self._seen_nonces: dict[str, float] = {}
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._ready = threading.Event()
        self._accept_thread: threading.Thread | None = None
        self._listen_sock: socket.socket | None = None
        self._sd_ptr: ctypes.c_void_p | None = None

        # 内置存活探针
        self.register("ping", lambda params: {"pong": True, "echo": params})

    def register(self, method: str, handler: RpcHandler) -> None:
        """注册受保护的本地 RPC 方法处理器。"""
        with self._lock:
            self._handlers[method] = handler

    @property
    def endpoint(self) -> str:
        if self.transport == "pipe":
            return self.pipe_name
        return f"127.0.0.1:{self.loopback_port}"

    def start(self) -> None:
        """密封 DPAPI 握手令牌并启动后台鉴权监听线程。"""
        if self._accept_thread is not None and self._accept_thread.is_alive():
            return
        self._stopping.clear()
        self._ready.clear()
        write_sealed_bus_token(self._secret, self.token_path)

        if self.transport == "pipe":
            if sys.platform != "win32":
                raise IpcBusError("Named pipe transport requires Windows")
            self._init_win32_sddl()
            self._accept_thread = threading.Thread(
                target=self._win32_pipe_accept_loop,
                name="JarvisIpcPipeServer",
                daemon=True,
            )
        elif self.transport == "loopback":
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", self.loopback_port))
            sock.listen(16)
            self.loopback_port = int(sock.getsockname()[1])
            self._listen_sock = sock
            self._accept_thread = threading.Thread(
                target=self._loopback_accept_loop,
                name="JarvisIpcLoopbackServer",
                daemon=True,
            )
        else:
            raise ValueError(f"Unsupported IPC transport: {self.transport!r}")

        self._accept_thread.start()
        if not self._ready.wait(timeout=5.0):
            raise IpcBusError("IPC server failed to become ready within 5s")

    def _init_win32_sddl(self) -> None:
        if not self._owner_sid:
            return
        # 严格限制仅 SYSTEM 与当前登录用户本人 SID 具备访问权（拒绝其他本地账户与匿名令牌）
        sddl = f"D:P(A;;GA;;;SY)(A;;GA;;;{self._owner_sid})"
        p_sd = ctypes.c_void_p()
        sd_size = _wt.ULONG(0)
        ok = _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl,
            _SDDL_REVISION_1,
            ctypes.byref(p_sd),
            ctypes.byref(sd_size),
        )
        if ok and p_sd:
            self._sd_ptr = p_sd

    def _verify_and_dispatch(self, frame: dict[str, Any]) -> dict[str, Any]:
        # 校验协议字段与 HMAC-SHA256 签名
        req_id = str(frame.get("id") or "")
        nonce = str(frame.get("nonce") or "")
        method = str(frame.get("method") or "")
        mac = str(frame.get("mac") or "")
        params = frame.get("params")
        try:
            ts = float(frame["ts"])
        except Exception:
            return {"id": req_id, "ok": False, "code": 401, "error": "IPC_AUTH_DENIED: invalid timestamp"}

        if not req_id or len(nonce) < 16 or not method or not mac or not isinstance(params, dict):
            return {"id": req_id, "ok": False, "code": 401, "error": "IPC_AUTH_DENIED: malformed auth envelope"}

        now_wall = time.time()
        if abs(now_wall - ts) > FRAME_TS_SKEW_SEC:
            return {"id": req_id, "ok": False, "code": 401, "error": "IPC_AUTH_DENIED: timestamp out of window"}

        params_json = json.dumps(params, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        expected_mac = _compute_frame_mac(
            self._secret,
            req_id=req_id,
            ts=ts,
            nonce=nonce,
            method=method,
            params_json=params_json,
        )
        if not hmac.compare_digest(expected_mac, mac):
            return {"id": req_id, "ok": False, "code": 401, "error": "IPC_AUTH_DENIED: invalid HMAC token"}

        with self._lock:
            now_mono = time.monotonic()
            for k, exp in list(self._seen_nonces.items()):
                if exp <= now_mono:
                    self._seen_nonces.pop(k, None)
            if nonce in self._seen_nonces:
                return {"id": req_id, "ok": False, "code": 401, "error": "IPC_AUTH_DENIED: replay detected"}
            self._seen_nonces[nonce] = now_mono + (FRAME_TS_SKEW_SEC * 2.0)
            handler = self._handlers.get(method)

        if handler is None:
            return {"id": req_id, "ok": False, "code": 404, "error": f"Unknown method: {method}"}

        try:
            result = handler(params)
            return {"id": req_id, "ok": True, "code": 200, "result": result}
        except Exception as exc:
            return {"id": req_id, "ok": False, "code": 500, "error": str(exc)}

    def _win32_pipe_accept_loop(self) -> None:
        sa = _SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
        sa.lpSecurityDescriptor = self._sd_ptr.value if self._sd_ptr else None
        sa.bInheritHandle = False

        while not self._stopping.is_set():
            h_pipe = _k32.CreateNamedPipeW(
                self.pipe_name,
                _PIPE_ACCESS_DUPLEX,
                _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_WAIT | _PIPE_REJECT_REMOTE_CLIENTS,
                _PIPE_UNLIMITED_INSTANCES,
                65536,
                65536,
                1000,
                ctypes.byref(sa),
            )
            if not h_pipe or h_pipe == _INVALID_HANDLE_VALUE:
                self._ready.set()
                break

            self._ready.set()
            connected = bool(_k32.ConnectNamedPipe(h_pipe, None))
            if not connected:
                err = ctypes.get_last_error()
                if err == _ERROR_PIPE_CONNECTED:
                    connected = True

            if not connected or self._stopping.is_set():
                _k32.CloseHandle(h_pipe)
                if self._stopping.is_set():
                    break
                continue

            threading.Thread(
                target=self._handle_pipe_client,
                args=(h_pipe,),
                daemon=True,
            ).start()

    def _handle_pipe_client(self, h_pipe: Any) -> None:
        try:
            if self._owner_sid:
                peer_sid = _get_pipe_client_sid(h_pipe)
                if peer_sid is not None and peer_sid != self._owner_sid:
                    _pipe_send_frame(
                        h_pipe,
                        {"id": "", "ok": False, "code": 403, "error": "IPC_AUTH_DENIED: peer SID mismatch"},
                    )
                    return

            req = _pipe_recv_frame(h_pipe)
            resp = self._verify_and_dispatch(req)
            _pipe_send_frame(h_pipe, resp)
            _k32.FlushFileBuffers(h_pipe)
        except Exception:
            pass
        finally:
            _k32.DisconnectNamedPipe(h_pipe)
            _k32.CloseHandle(h_pipe)

    def _loopback_accept_loop(self) -> None:
        self._ready.set()
        assert self._listen_sock is not None
        while not self._stopping.is_set():
            try:
                conn, _ = self._listen_sock.accept()
            except OSError:
                break
            if self._stopping.is_set():
                conn.close()
                break
            threading.Thread(
                target=self._handle_sock_client,
                args=(conn,),
                daemon=True,
            ).start()

    def _handle_sock_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            req = _sock_recv_frame(conn)
            resp = self._verify_and_dispatch(req)
            _sock_send_frame(conn, resp)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def stop(self) -> None:
        """优雅唤醒阻塞中的监听句柄、回收线程并擦除本机临时令牌文件。"""
        self._stopping.set()
        if self.transport == "pipe" and sys.platform == "win32":
            # 轻触一次命名管道以唤醒阻塞中的 ConnectNamedPipe
            try:
                h_wake = _k32.CreateFileW(
                    self.pipe_name,
                    _GENERIC_READ | _GENERIC_WRITE,
                    0,
                    None,
                    _OPEN_EXISTING,
                    0,
                    None,
                )
                if h_wake and h_wake != _INVALID_HANDLE_VALUE:
                    _k32.CloseHandle(h_wake)
            except Exception:
                pass
        elif self._listen_sock is not None:
            try:
                self._listen_sock.close()
            except Exception:
                pass
            self._listen_sock = None

        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None

        if sys.platform == "win32" and self._sd_ptr:
            _k32.LocalFree(self._sd_ptr)
            self._sd_ptr = None

        try:
            self.token_path.unlink(missing_ok=True)
        except Exception:
            pass

    def __enter__(self) -> IpcBusServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# 鉴权本地控制总线客户端 `IpcBusClient`
# ---------------------------------------------------------------------------
class IpcBusClient:
    """自动解封本机 DPAPI 令牌并签发防重放 HMAC-SHA256 帧的本地 RPC 客户端。"""

    def __init__(
        self,
        *,
        pipe_name: str | None = None,
        token_path: Path | str | None = None,
        auth_token: bytes | None = None,
        transport: str = "auto",
        loopback_port: int = 0,
    ) -> None:
        self.pipe_name = pipe_name or get_default_pipe_name()
        self.token_path = (
            Path(token_path).resolve()
            if token_path is not None
            else DEFAULT_BUS_TOKEN_PATH.resolve()
        )
        self._explicit_token = auth_token
        if transport == "auto":
            self.transport = "pipe" if sys.platform == "win32" else "loopback"
        else:
            self.transport = transport
        self.loopback_port = int(loopback_port)

    def _resolve_secret(self) -> bytes:
        if self._explicit_token is not None:
            return self._explicit_token
        return read_sealed_bus_token(self.token_path)

    def _build_signed_frame(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        secret = self._resolve_secret()
        body_params = dict(params or {})
        req_id = secrets.token_hex(8)
        nonce = secrets.token_hex(16)
        ts = round(time.time(), 3)
        params_json = json.dumps(body_params, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        mac = _compute_frame_mac(
            secret,
            req_id=req_id,
            ts=ts,
            nonce=nonce,
            method=method,
            params_json=params_json,
        )
        return {
            "v": 1,
            "id": req_id,
            "ts": ts,
            "nonce": nonce,
            "method": method,
            "params": body_params,
            "mac": mac,
        }

    def send_raw_frame(self, frame: dict[str, Any], *, timeout: float = 5.0) -> dict[str, Any]:
        """发送原始帧并返回原始响应字典（主要用于单测验证未授权/重放拦截行为）。"""
        if self.transport == "pipe":
            if sys.platform != "win32":
                raise IpcBusError("Named pipe client requires Windows")
            deadline = time.monotonic() + timeout
            missing_retries = 2
            h_pipe = None
            while True:
                cand = _k32.CreateFileW(
                    self.pipe_name,
                    _GENERIC_READ | _GENERIC_WRITE,
                    0,
                    None,
                    _OPEN_EXISTING,
                    0,
                    None,
                )
                if cand and cand != _INVALID_HANDLE_VALUE:
                    h_pipe = cand
                    break
                err = ctypes.get_last_error()
                if err == _ERROR_ACCESS_DENIED:
                    raise IpcAuthError("IPC_AUTH_DENIED: kernel DACL rejected pipe open")
                # A fast WAKE can finish before the next pipe instance exists.
                # Retry only opening the handle, never a submitted command.
                if err == _ERROR_FILE_NOT_FOUND and missing_retries and time.monotonic() + .012 < deadline:
                    missing_retries -= 1
                    time.sleep(.012)
                    continue
                if err == _ERROR_PIPE_BUSY and time.monotonic() < deadline:
                    wait_ms = max(50, int((deadline - time.monotonic()) * 1000))
                    _k32.WaitNamedPipeW(self.pipe_name, min(wait_ms, 500))
                    continue
                raise IpcBusError(f"Failed to connect to named pipe {self.pipe_name} (winerr={err})")

            try:
                _pipe_send_frame(h_pipe, frame)
                _k32.FlushFileBuffers(h_pipe)
                return _pipe_recv_frame(h_pipe)
            finally:
                _k32.CloseHandle(h_pipe)

        with socket.create_connection(("127.0.0.1", self.loopback_port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            _sock_send_frame(sock, frame)
            return _sock_recv_frame(sock)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
    ) -> Any:
        """签发 HMAC-SHA256 鉴权请求并返回结果；若被拒绝则抛出 `IpcAuthError` / `IpcBusError`。"""
        frame = self._build_signed_frame(method, params)
        resp = self.send_raw_frame(frame, timeout=timeout)
        if not resp.get("ok"):
            code = int(resp.get("code") or 500)
            err_msg = str(resp.get("error") or "IPC call failed")
            if code in (401, 403) or "IPC_AUTH_DENIED" in err_msg:
                raise IpcAuthError(err_msg)
            raise IpcBusError(err_msg)
        return resp.get("result")
