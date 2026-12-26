"""Bounded, serial MCP transports. Callers own protocol negotiation and policy."""

from __future__ import annotations

import asyncio
import ctypes
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

from core import proc

_MAX_BYTES = 1024 * 1024
_MAX_MESSAGES = 128
_MAX_HEADERS = 64 * 1024


class WireError(Exception):
    """Safe to report. Never include endpoint, child output or server text."""

    def __init__(self, message: str = "MCP transport failed", *, status: int = 0, timed_out: bool = False):
        super().__init__(message)
        self.status = status
        self.timed_out = timed_out


def _encode(frame: dict) -> bytes:
    payload = json.dumps(frame, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(payload) + 1 > _MAX_BYTES:
        raise WireError("MCP request too large")
    return payload


def _decode(payload: bytes) -> dict:
    message = json.loads(payload.decode("utf-8"))
    if not isinstance(message, dict):
        raise WireError("Invalid MCP message")
    return message


def _matches(message: dict, expected: object) -> bool:
    if "method" in message and "id" in message:
        raise WireError("MCP server requests are unsupported")
    actual = message.get("id")
    return expected is not None and type(actual) is type(expected) and actual == expected


class _Wire:
    @staticmethod
    def authorized():
        return True

    async def __aenter__(self):
        if getattr(self, "_entered", False):
            raise WireError("MCP transport already used")
        self._entered = True
        self._lock = asyncio.Lock()
        self._active = True
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._active = False
        try:
            await self._close()
        except Exception:
            if exc is None:
                raise WireError("MCP transport cleanup failed") from None

    async def exchange(
        self, frame: dict, *, headers: dict[str, str] | None = None, timeout: float = 12
    ) -> dict | None:
        if not getattr(self, "_active", False):
            raise WireError("MCP transport closed")
        async with self._lock:
            if not self._active:
                raise WireError("MCP transport closed")
            try:
                async with asyncio.timeout(timeout):
                    return await self._exchange(frame, headers or {})
            except asyncio.CancelledError:
                self._active = False
                await self._close()
                raise
            except WireError:
                raise
            except TimeoutError:
                failure = WireError("MCP transport timed out", timed_out=True)
            except Exception:
                failure = WireError()
            raise failure


def _resume_windows_process(pid: int) -> None:
    # CREATE_SUSPENDED prevents a child from spawning before job assignment.
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
    if not handle:
        raise WireError("MCP child initialization failed")
    try:
        if ctypes.WinDLL("ntdll").NtResumeProcess(ctypes.c_void_p(handle)) != 0:
            raise WireError("MCP child initialization failed")
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


class StdioWire(_Wire):
    @property
    def cwd(self):
        return self._cwd

    def __init__(self, argv: tuple[str, ...], *, env: dict[str, str], cwd: Path):
        if not argv or not Path(argv[0]).is_absolute():
            raise WireError("MCP executable must be absolute")
        if sys.platform == "win32" and Path(str(argv[0]).rstrip(" .")).suffix.lower() in {".bat", ".cmd"}:
            raise WireError("MCP shell scripts are unsupported")
        self._argv = argv
        self._env = env.copy()
        self._cwd = cwd
        self._child = None
        self._job = None

    async def __aenter__(self):
        await super().__aenter__()
        try:
            if sys.platform == "win32":
                options = proc.hidden_kwargs(creationflags=0x00000004)  # CREATE_SUSPENDED
            else:
                options = {"start_new_session": True}
            self._child = await asyncio.create_subprocess_exec(
                *self._argv,
                executable=self._argv[0],
                cwd=self._cwd,
                env=self._env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=_MAX_BYTES,
                **options,
            )
            if sys.platform == "win32":
                from core.isolation_guard import WinJobProcessGuard

                self._job = WinJobProcessGuard()
                if not self._job.assign_pid(self._child.pid):
                    raise WireError("MCP process isolation failed")
                _resume_windows_process(self._child.pid)
            return self
        except asyncio.CancelledError as exc:
            await self.__aexit__(type(exc), exc, None)
            raise
        except Exception as exc:
            await self.__aexit__(type(exc), exc, None)
        raise WireError("MCP child initialization failed")

    async def _close(self):
        child, self._child = self._child, None
        if child is None:
            return
        if self._job is not None:
            self._job.terminate_and_close()
        elif sys.platform == "win32":
            if child.returncode is None:
                child.kill()
        else:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.stdin.close()
        # A paused stdout pipe must drain before asyncio can finish wait().
        async with asyncio.timeout(3):
            while await child.stdout.read(65536):
                pass
            await child.wait()

    async def _exchange(self, frame: dict, headers: dict[str, str]) -> dict | None:
        try:
            child = self._child
            if not self.authorized():
                raise PermissionError
            child.stdin.write(_encode(frame) + b"\n")
            await child.stdin.drain()
            if "id" not in frame:
                return None
            remaining = _MAX_BYTES
            for _ in range(_MAX_MESSAGES):
                line = await child.stdout.readline()
                remaining -= len(line)
                if not line.endswith(b"\n") or remaining < 0:
                    raise WireError("MCP stream ended or exceeded limit")
                message = _decode(line)
                if _matches(message, frame["id"]):
                    return message
            raise WireError("Too many MCP messages")
        except BaseException as exc:
            await self.__aexit__(type(exc), exc, None)
            raise


def _endpoint(url: str):
    if not url.isascii() or any(not 33 <= ord(c) <= 126 for c in url) or "#" in url or "\\" in url:
        raise WireError("Invalid MCP endpoint")
    parts = urlsplit(url)
    host = parts.hostname
    if not host or "@" in parts.netloc or "%" in host or parts.port == 0:
        raise WireError("Invalid MCP endpoint")
    if not re.fullmatch(r"[a-z0-9.-]+", host) and ipaddress.ip_address(host).version != 6:
        raise WireError("Invalid MCP endpoint")
    if parts.scheme == "http":
        if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
            raise WireError("MCP endpoint requires HTTPS")
    elif parts.scheme != "https":
        raise WireError("MCP endpoint requires HTTPS")
    return parts


async def _loopback_host(host: str, port: int) -> str:
    if host != "localhost":
        return host
    # Connect to the checked numeric address, never a second DNS lookup.
    addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    candidates = [item[4][0] for item in addresses if ipaddress.ip_address(item[4][0]).is_loopback]
    if not candidates:
        raise WireError("MCP localhost resolution failed")
    return next((address for address in candidates if ":" not in address), candidates[0])


def _header_value(value: str) -> str:
    if not value or any(not 32 <= ord(c) <= 126 for c in value):
        raise WireError("Invalid MCP header")
    return value


async def _read_headers(reader: asyncio.StreamReader) -> tuple[int, dict[str, str]]:
    line = await reader.readline()
    match = re.fullmatch(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?\r\n", line)
    if not match:
        raise WireError("Invalid MCP HTTP response")
    status = int(match[1])
    remaining = _MAX_HEADERS - len(line)
    headers = {}
    for _ in range(100):
        line = await reader.readline()
        remaining -= len(line)
        if remaining < 0 or not line.endswith(b"\r\n"):
            break
        if line == b"\r\n":
            return status, headers
        name, separator, value = line[:-2].partition(b":")
        key = name.decode("ascii").lower()
        if not separator or not key:
            break
        if key in headers and key in {
            "transfer-encoding", "content-length", "content-type", "content-encoding", "mcp-session-id"
        }:
            break
        headers[key] = value.strip(b" \t").decode("latin-1")
    raise WireError("Invalid MCP HTTP headers")


async def _body(reader: asyncio.StreamReader, headers: dict[str, str]) -> AsyncIterator[bytes]:
    transfer = headers.get("transfer-encoding", "").lower()
    length = headers.get("content-length")
    if transfer and (transfer != "chunked" or length is not None):
        raise WireError("Invalid MCP HTTP framing")
    if headers.get("content-encoding", "identity").lower() != "identity":
        raise WireError("Unsupported MCP HTTP encoding")
    if length is not None and not re.fullmatch(r"[0-9]+", length):
        raise WireError("Invalid MCP HTTP length")
    remaining = _MAX_BYTES
    size = int(length) if length is not None else None
    while True:
        if transfer:
            line = await reader.readline()
            remaining -= len(line)
            if not re.fullmatch(rb"[0-9a-fA-F]+(?:;[^\r\n]*)?\r\n", line):
                raise WireError("Invalid MCP HTTP chunk")
            size = int(line.split(b";", 1)[0], 16)
            if size == 0:
                while True:
                    trailer = await reader.readline()
                    remaining -= len(trailer)
                    if remaining < 0 or not trailer.endswith(b"\r\n"):
                        raise WireError("Invalid MCP HTTP trailer")
                    if trailer == b"\r\n":
                        return
        if size is not None and size > remaining:
            raise WireError("MCP HTTP response too large")
        while size != 0:
            chunk = await reader.read(min(65536, size) if size is not None else 65536)
            if not chunk:
                if size is not None:
                    raise WireError("Truncated MCP HTTP response")
                return
            remaining -= len(chunk)
            if remaining < 0:
                raise WireError("MCP HTTP response too large")
            if size is not None:
                size -= len(chunk)
            yield chunk
        if not transfer:
            return
        remaining -= 2
        if await reader.readexactly(2) != b"\r\n":
            raise WireError("Invalid MCP HTTP chunk")


async def _events(body: AsyncIterator[bytes]) -> AsyncIterator[dict]:
    """Dispatch only complete SSE events, including split CRLF and multiline data."""
    pending = bytearray()
    fields = []
    skip_lf = False
    async for chunk in body:
        start = 0
        for marker in re.finditer(rb"[\r\n]", chunk):
            end = marker.start()
            if skip_lf and end == start and chunk[end] == 10:
                skip_lf = False
                start = end + 1
                continue
            skip_lf = chunk[end] == 13
            pending.extend(chunk[start:end])
            start = end + 1
            if pending == b"data" or pending.startswith(b"data:"):
                fields.append(bytes(pending[5:]).removeprefix(b" "))
            elif not pending and fields:
                payload = b"\n".join(fields)
                fields.clear()
                if payload:
                    yield _decode(payload)
            pending.clear()
        if start < len(chunk):
            skip_lf = False
            pending.extend(chunk[start:])


class HttpWire(_Wire):
    def __init__(self, url: str, *, token: str = "", proxy_port: int | None = None):
        try:
            self._url = _endpoint(url)
            if token and (self._url.scheme != "https" or not re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", token)):
                raise WireError("Invalid MCP bearer token")
            self._token = token
            if proxy_port is not None and (
                type(proxy_port) is not int or not 1 <= proxy_port <= 65535 or self._url.scheme != "https"
            ):
                raise WireError("Invalid MCP proxy")
            self._proxy_port = proxy_port
        except Exception:
            raise WireError("Invalid MCP endpoint, credential or proxy") from None
        self._session = None
        self._headers = {}

    async def _close(self):
        if self._session:
            try:
                async with asyncio.timeout(2):
                    await self._request("DELETE", b"", None, self._headers)
            except Exception:
                pass
            finally:
                self._session = None

    async def _exchange(self, frame: dict, headers: dict[str, str]) -> dict | None:
        self._headers = headers.copy()
        return await self._request("POST", _encode(frame), frame, self._headers)

    def _request_bytes(self, method: str, payload: bytes, headers: dict[str, str]) -> bytes:
        target = self._url.path or "/"
        if self._url.query:
            target += "?" + self._url.query
        fields = {
            "host": self._url.netloc,
            "connection": "close",
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
            "content-length": str(len(payload)),
        }
        reserved = fields.keys() | {
            "authorization", "proxy-authorization", "cookie", "mcp-session-id",
            "transfer-encoding", "upgrade", "expect",
        }
        for name, value in headers.items():
            key = name.lower()
            if not re.fullmatch(r"[a-z0-9!#$%&'*+.^_`|~-]+", key) or key in reserved or key in fields:
                raise WireError("Invalid MCP request header")
            fields[key] = _header_value(value)
        if self._token:
            fields["authorization"] = "Bearer " + self._token
        if self._session:
            fields["mcp-session-id"] = self._session
        lines = [f"{method} {target} HTTP/1.1"]
        lines.extend(f"{key}: {value}" for key, value in fields.items())
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        if len(head) > _MAX_HEADERS:
            raise WireError("MCP headers too large")
        return head + payload

    async def _connect(self):
        tls = self._url.scheme == "https"
        port = self._url.port or (443 if tls else 80)
        host = self._url.hostname if tls else await _loopback_host(self._url.hostname, port)
        if self._proxy_port is None:
            return await asyncio.open_connection(host, port, ssl=ssl.create_default_context() if tls else None)

        reader, writer = await asyncio.open_connection("127.0.0.1", self._proxy_port)
        try:
            authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            writer.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii"))
            await writer.drain()
            status, _ = await _read_headers(reader)
            if status != 200:
                raise WireError("MCP proxy rejected tunnel")
            await writer.start_tls(ssl.create_default_context(), server_hostname=host)
            return reader, writer
        except BaseException:
            writer.transport.abort()
            raise

    async def _request(self, method: str, payload: bytes, frame: dict | None, headers: dict[str, str]):
        request = self._request_bytes(method, payload, headers)
        reader, writer = await self._connect()
        try:
            if not self.authorized():
                raise PermissionError
            writer.write(request)
            await writer.drain()
            status, response_headers = await _read_headers(reader)
            if 300 <= status < 400:
                raise WireError("MCP HTTP redirection refused", status=status)
            if frame is None:
                return None
            success = 200 <= status < 300
            if not success and status not in (400, 404, 405):
                raise WireError("MCP HTTP request rejected", status=status)
            if "id" not in frame:
                if not success:
                    raise WireError("MCP notification rejected", status=status)
                return None
            if success and frame.get("method") == "initialize" and "mcp-session-id" in response_headers:
                session = _header_value(response_headers["mcp-session-id"])
                if " " in session:
                    raise WireError("Invalid MCP session ID")
                self._session = session
            try:
                return await self._reply(reader, response_headers, frame["id"], success)
            except Exception:
                if success:
                    raise
            raise WireError("MCP HTTP request rejected", status=status)
        finally:
            writer.transport.abort()

    async def _reply(self, reader, headers, expected, success):
        media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        body = _body(reader, headers)
        if media_type == "text/event-stream":
            count = 0
            async for message in _events(body):
                count += 1
                if count > _MAX_MESSAGES:
                    raise WireError("Too many MCP messages")
                if _matches(message, expected):
                    break
            else:
                raise WireError("MCP event stream ended")
        else:
            payload = bytearray()
            async for chunk in body:
                payload.extend(chunk)
            message = _decode(payload)
            if not _matches(message, expected):
                raise WireError("Unexpected MCP response ID")
        if not success and not isinstance(message.get("error"), dict):
            raise WireError("Invalid MCP HTTP error response")
        if self._token and self._token in json.dumps(message, ensure_ascii=False):
            raise WireError("Unexpected credential in MCP response")
        return message
