"""Only loopback fixtures and children in a temporary directory."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.mcp_wire import HttpWire, StdioWire, WireError


class StdioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name)
        self.env = {"SystemRoot": os.environ["SystemRoot"]} if sys.platform == "win32" else {}

    def wire(self, script):
        return StdioWire(
            (sys.executable, "-I", "-B", "-u", "-c", script), env=self.env, cwd=self.cwd
        )

    async def test_lines_notifications_and_stale_ids(self):
        script = """
import json, sys
for line in sys.stdin:
    frame = json.loads(line)
    if "id" in frame:
        print(json.dumps({"method": "progress"}))
        print(json.dumps({"id": True, "result": "stale"}))
        print(json.dumps({"id": frame["id"], "result": "ok"}))
"""
        async with self.wire(script) as wire:
            self.assertIsNone(await wire.exchange({"method": "ready"}))
            self.assertEqual(await wire.exchange({"id": 1}), {"id": 1, "result": "ok"})
            self.assertEqual(await wire.exchange({"id": "b"}), {"id": "b", "result": "ok"})

    async def test_invalid_streams(self):
        for output in (
            'print(\'{"method":"reverse","id":1}\')',
            'print("secret")',
            'print("{}\\n" * 129)',
            'print("x" * (1024 * 1024))',
            'print(\'{"id":1}\', end="")',
        ):
            with self.subTest(output=output):
                async with self.wire("input(); " + output) as wire:
                    with self.assertRaises(WireError) as error:
                        await wire.exchange({"id": 1}, timeout=3)
                    self.assertNotIn("secret", str(error.exception))
                    self.assertEqual(error.exception.status, 0)

    async def test_process_tree_cleanup(self):
        script = """
import subprocess, sys, time
input()
subprocess.Popen([sys.executable, "-I", "-B", "-c",
                  'import time,pathlib;time.sleep(1.25);pathlib.Path("orphan").touch()'])
print('{"id":1}')
input()
time.sleep(30)
"""
        for operation in ("exit", "cancel", "timeout"):
            async with self.wire(script) as wire:
                await wire.exchange({"id": 1})
                if operation == "timeout":
                    with self.assertRaisesRegex(WireError, "timed out") as error:
                        await wire.exchange({"id": 2}, timeout=0.1)
                    self.assertTrue(error.exception.timed_out)
                    with self.assertRaises(WireError):
                        await wire.exchange({"id": 3})
                if operation == "cancel":
                    task = asyncio.create_task(wire.exchange({"id": 2}))
                    await asyncio.sleep(0.05)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
        await asyncio.sleep(1.5)
        self.assertFalse((self.cwd / "orphan").exists())

    async def test_absolute_path_and_redacted_failure(self):
        with self.assertRaises(WireError):
            StdioWire(("relative",), env=self.env, cwd=self.cwd)
        with self.assertRaises(WireError) as error:
            async with StdioWire((str(self.cwd / "secret.exe"),), env=self.env, cwd=self.cwd):
                pass
        self.assertNotIn("secret", str(error.exception))
        self.assertNotIn(str(self.cwd), str(error.exception))


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.connect_data = []
        self.responses = []
        self.connected = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.addAsyncCleanup(self.server.wait_closed)
        self.addCleanup(self.server.close)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/mcp?test=1"

    async def serve(self, reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            first, *lines = request.decode("ascii").splitlines()
            headers = dict(line.split(": ", 1) for line in lines if line)
            if first.startswith("CONNECT "):
                response = self.responses.pop(0)
                writer.write(response)
                await writer.drain()
                data = bytearray(request)
                if response.startswith(b"HTTP/1.1 200"):
                    data.extend(await reader.read(65536))
                    writer.write(b"Plaintext instead of TLS\r\n")
                    await writer.drain()
                data.extend(await reader.read())
                self.connect_data.append(bytes(data))
                self.disconnected.set()
                return
            payload = await reader.readexactly(int(headers["content-length"]))
            self.requests.append((first, headers, payload))
            self.connected.set()
            response = self.responses.pop(0)
            if response is None:
                await reader.read()
                self.disconnected.set()
            else:
                writer.write(response)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def reply(self, body=b"", status=200, extra=b""):
        self.responses.append(
            f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n".encode()
            + extra + b"\r\n" + body
        )

    async def test_session_and_chunked_events(self):
        self.reply(b'{"id":1,"result":{}}', extra=b"Mcp-Session-Id: one\r\n")
        self.reply(status=202)
        self.responses.append(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            + b"".join(
                f"{len(data):x}\r\n".encode() + data + b"\r\n"
                for data in (
                    b': keepalive\r\ndata: {"method":"progress"}\n\n',
                    b'data: {"id":1}\r\rdata: {"id":2,\r',
                    b'\ndata: "result":"ok"}\r\n\r\n',
                )
            )
        )
        self.reply(status=204)
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}):
            async with HttpWire(self.url) as wire:
                await wire.exchange({"id": 1, "method": "initialize"})
                headers = {"MCP-Protocol-Version": "fixture-version"}
                self.assertIsNone(await wire.exchange({"method": "ready"}, headers=headers))
                result = await wire.exchange({"id": 2}, headers=headers)
                self.assertEqual(result, {"id": 2, "result": "ok"})
        self.assertEqual(len(self.requests), 4)
        for index, (first, headers, payload) in enumerate(self.requests):
            method = "DELETE" if index == 3 else "POST"
            self.assertEqual(first, f"{method} /mcp?test=1 HTTP/1.1")
            self.assertNotIn("authorization", headers)
            self.assertNotIn(b"fixture", payload)
            if index:
                self.assertEqual(headers["mcp-session-id"], "one")
                self.assertEqual(headers["mcp-protocol-version"], "fixture-version")
            else:
                self.assertNotIn("mcp-session-id", headers)

    async def test_status_and_legacy_errors(self):
        message = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "unknown"}}
        self.reply(json.dumps(message).encode(), status=400)
        for status in (400, 404, 401, 307):
            self.reply(b"private", status=status, extra=b"Location: /other\r\n")
        self.reply(status=403)
        async with HttpWire(self.url) as wire:
            self.assertEqual(await wire.exchange({"id": 1}), message)
            for status in (400, 404, 401, 307):
                with self.assertRaises(WireError) as error:
                    await wire.exchange({"id": 1})
                self.assertEqual(error.exception.status, status)
                self.assertFalse(error.exception.timed_out)
                self.assertNotIn("private", str(error.exception))
            with self.assertRaises(WireError) as error:
                await wire.exchange({"method": "ready"})
            self.assertEqual(error.exception.status, 403)
        self.assertEqual(len(self.requests), 6)

    async def test_auth_failure_never_retries_even_with_legacy_body(self):
        from core.mcp_client import Client
        self.reply(b'{"jsonrpc":"2.0","id":1,"error":{"code":-32601}}', status=401)
        async with HttpWire(self.url) as wire:
            with self.assertRaises(WireError) as error:
                await Client(wire).start()
        self.assertEqual(error.exception.status, 401)
        self.assertEqual(len(self.requests), 1)

    async def test_rejected_inputs_and_response_limits(self):
        for url in ("http://example.invalid", "http://user@localhost", "ftp://localhost"):
            with self.assertRaises(WireError):
                HttpWire(url)
        with self.assertRaises(WireError):
            HttpWire(self.url, token="key\r\nInjected: value")
        with self.assertRaises(WireError):
            HttpWire(self.url, token="fixture")
        request = HttpWire("https://example.invalid/mcp", token="fixture")._request_bytes("POST", b"", {})
        self.assertIn(b"authorization: Bearer fixture\r\n", request)
        self.reply(b'{"id":1,"method":"reverse"}')
        self.reply(b"data: {}\n\n" * 129, extra=b"Content-Type: text/event-stream\r\n")
        self.responses.append(b"HTTP/1.1 200 OK\r\nContent-Length: 1048577\r\n\r\n")
        self.responses.append(b'HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n{"id":1}')
        async with HttpWire(self.url) as wire:
            for headers in ({"Authorization": "secret"}, {"X-Test": "a\r\nb"}):
                with self.assertRaises(WireError):
                    await wire.exchange({"id": 1}, headers=headers)
            for _ in range(4):
                with self.assertRaises(WireError):
                    await wire.exchange({"id": 1})
        self.assertEqual(len(self.requests), 4)

    async def test_interrupt_live_socket(self):
        for operation in ("cancel", "timeout"):
            self.responses.append(None)
            self.connected.clear()
            self.disconnected.clear()
            async with HttpWire(self.url) as wire:
                task = asyncio.create_task(wire.exchange({"id": 1}, timeout=0.2))
                await asyncio.wait_for(self.connected.wait(), 1)
                if operation == "cancel":
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    with self.assertRaisesRegex(WireError, "timed out"):
                        await task
                await asyncio.wait_for(self.disconnected.wait(), 1)

    async def test_explicit_proxy_rejection_and_invalid_tls(self):
        port = self.server.sockets[0].getsockname()[1]
        url = "https://example.invalid:8443/secret-path"
        for invalid in (True, 0, 65536, "1234"):
            with self.assertRaises(WireError):
                HttpWire(url, proxy_port=invalid)
        with self.assertRaises(WireError):
            HttpWire(self.url, proxy_port=port)
        for status in (407, 302, 200):
            self.disconnected.clear()
            self.reply(status=status, extra=b"Location: /other\r\n")
            async with HttpWire(url, token="private-credential", proxy_port=port) as wire:
                with self.assertRaises(WireError) as error:
                    await wire.exchange({"id": 1}, timeout=3)
                self.assertFalse(error.exception.timed_out)
                self.assertEqual(error.exception.status, 0)
                await asyncio.wait_for(self.disconnected.wait(), 1)
            data = self.connect_data[-1]
            self.assertTrue(data.startswith(b"CONNECT example.invalid:8443 HTTP/1.1\r\n"))
            self.assertNotIn(b"private-credential", data)
            self.assertNotIn(b"secret-path", data)
            self.assertNotIn(b"authorization", data.lower())
        self.assertEqual(len(self.connect_data), 3)


if __name__ == "__main__":
    unittest.main()
