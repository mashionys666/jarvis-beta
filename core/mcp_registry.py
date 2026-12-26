"""Owner-local MCP profiles. Only local configuration names executable code.
Browser controls can grant or revoke one exact revision, never change the endpoint.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import getproxies

from core.file_store import file_lock, read_json, write_json
from core.mcp_client import Client, KINDS, encode
from core.mcp_wire import HttpWire, StdioWire, WireError
from core.paths import get_butler_runtime_dir, require_plain_path


def _digest(value):
    return sha256(encode(value).encode()).hexdigest()


def _check(ok):
    if not ok:
        raise ValueError("Invalid MCP configuration")


def _read(path):
    path = require_plain_path(path)
    if path.exists():
        _check(path.stat().st_size <= 256 * 1024)
    return read_json(path, {})


def _presets(root):
    prefix = root / "playwright/node_modules/@playwright/mcp"
    browser = root / "playwright/browsers/chromium_headless_shell-1259/chrome-headless-shell-win64/chrome-headless-shell.exe"
    node = Path(os.getenv("ProgramFiles", r"C:\Program Files")) / "nodejs/node.exe"
    return {
        "learn": dict(label="Microsoft Learn", url="https://learn.microsoft.com/api/mcp",
                      tools=["microsoft_docs_search", "microsoft_docs_fetch", "microsoft_code_sample_search"]),
        "github": dict(label="GitHub · Read-only", url="https://api.githubcopilot.com/mcp/x/repos/readonly",
                       credential=True, tools=["get_file_contents", "list_commits", "get_commit", "list_branches"]),
        "playwright": dict(label="Playwright", argv=[str(node), str(prefix / "cli.js"), "--headless",
                                                   "--executable-path", str(browser)], tools=["browser_navigate"]),
    }


def _proxy():
    parsed = urlsplit(getproxies().get("https", ""))
    _check(parsed.hostname in ("localhost", "127.0.0.1") and parsed.scheme == "http"
           and parsed.port and not parsed.username and not parsed.password)
    return parsed.port


def _env(root):
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive", "ProgramFiles", "ProgramFiles(x86)")
           if k in os.environ}
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        (root / key).mkdir()
        env[key] = str(root / key)
    return env


@dataclass(frozen=True)
class Service:
    server: str
    spec: dict
    revision: str
    grant: dict = field(repr=False)
    ready: bool = True

    @property
    def transport(self):
        return "stdio" if "argv" in self.spec else urlsplit(self.spec["url"]).scheme

    @property
    def scope(self):
        return {k: self.spec[k] for k in KINDS if self.spec.get(k)}

    def describe(self):
        if self.spec.get("unavailable"):
            return self.server
        endpoint = self.spec.get("url") or encode(self.spec["argv"])
        return endpoint + " · " + " | ".join(k + " " + ", ".join(names) for k, names in self.scope.items())

    def permits(self, channel):
        return self.ready and bool(self.grant) and (
            channel == "desktop" or (channel == "mobile" and self.grant.get("mobile") is True))

    def row(self):
        return dict(server=self.server, label=self.spec["label"], transport=self.transport, ready=self.ready,
                    enabled=bool(self.grant), mobile=bool(self.grant.get("mobile")),
                    proxy=bool(self.grant.get("proxy")), revision=self.revision, detail=self.describe(),
                    credential=self.spec.get("credential", False), stored=bool(self.grant.get("sealed")))

    def entropy(self):
        return bytes.fromhex(_digest([self.server, self.spec]))

    def secret(self):
        if not self.spec.get("credential"):
            return ""
        from core.lineage import dpapi_unprotect
        return dpapi_unprotect(base64.b64decode(self.grant["sealed"], validate=True),
                               self.entropy()).decode("ascii")


def _service(name, spec, grants):
    _check(re.fullmatch("[a-z][a-z0-9_-]{0,31}", name) and isinstance(spec, dict)
           and not spec.keys() - {"label", "url", "argv", "credential", *KINDS})
    label = spec.get("label")
    _check(isinstance(label, str) and label.isprintable() and 0 < len(label) <= 48)
    _check(type(spec.get("credential", False)) is bool)
    _check(("url" in spec) != ("argv" in spec))
    ready = True
    if "url" in spec:
        url = spec["url"]
        _check(isinstance(url, str) and len(url) <= 512 and "?" not in url)
        HttpWire(url)
        _check(not spec.get("credential") or url.startswith("https://"))
    else:
        argv = spec["argv"]
        _check(not spec.get("credential") and isinstance(argv, list) and 1 <= len(argv) <= 24
               and all(isinstance(a, str) and a.isprintable() and len(a) <= 512 for a in argv)
               and Path(argv[0]).is_absolute() and not argv[0].startswith(("//", "\\\\")))
        ready = require_plain_path(Path(argv[0])).is_file()
        if name == "playwright":
            code = require_plain_path(Path(argv[1]))
            ready = (ready and code.is_file() and require_plain_path(Path(argv[-1])).is_file()
                     and _read(code.with_name("package.json")).get("version") == "0.0.88")
    for k in KINDS:
        names = spec.get(k, [])
        _check(isinstance(names, list) and len(names) <= 16
               and all(isinstance(n, str) and 0 < len(n) <= 512 and n.isprintable() for n in names)
               and len(names) == len(set(names)))
    _check(any(spec.get(k) for k in KINDS))
    entry = grants.get(name, {})
    revision = _digest([name, spec, entry])[:16]
    if entry and entry.get("config") != _digest(spec):
        ready = False  # Old grant remains visible for revocation only.
    return Service(name, spec, revision, entry, ready)


class Registry:
    def __init__(self, data_dir):
        self.install = require_plain_path(get_butler_runtime_dir(data_dir) / "mcp")
        profile = _digest(os.path.normcase(str(require_plain_path(data_dir))))[:24]
        self.root = require_plain_path(self.install / "profiles" / profile)
        self.grants = self.root / "grants.json"

    def services(self):
        presets = _presets(self.install)
        grants = _read(self.grants)
        try:
            custom = _read(self.root / "servers.json")
            _check(not custom.keys() & presets.keys() and len(custom) <= 13)
        except (OSError, ValueError, RecursionError):
            custom = {}
        result = {}
        for key, spec in {**presets, **custom}.items():
            try:
                result[key] = _service(key, spec, grants)
            except (OSError, ValueError, WireError, TypeError):
                continue
        # Removal or corruption of a manifest must not make its credential irrevocable.
        for key in grants.keys() - result.keys():
            result[key] = Service(key, dict(label=key, unavailable=True, argv=[]),
                                  _digest([key, grants[key]])[:16], grants[key], False)
        return result

    def rows(self):
        return [s.row() for s in self.services().values()]

    def set(self, server, revision, *, enabled, mobile, proxy, token=""):
        _check(all(type(b) is bool for b in (enabled, mobile, proxy)) and isinstance(token, str))
        with file_lock(require_plain_path(self.root / "control.lock"), timeout=1):
            service = self.services()[server]
            _check(service.revision == revision)
            grants = _read(self.grants)
            if not enabled:
                _check(not (mobile or proxy or token))
                grants.pop(server, None)
                write_json(self.grants, grants)
                # A full or damaged audit log cannot keep a credential active.
                try:
                    self.record(server, "", "revoked")
                except (OSError, ValueError, TypeError, RecursionError):
                    pass
                return
            else:
                _check(service.ready and (not proxy or service.transport == "https"))
                grant = dict(config=_digest(service.spec), mobile=mobile, proxy=proxy, nonce=secrets.token_hex(16))
                if service.spec.get("credential"):
                    if token:
                        from core.lineage import dpapi_protect
                        _check(len(token) <= 4096)
                        HttpWire(service.spec["url"], token=token)
                        sealed = dpapi_protect(token.encode("ascii"), service.entropy(), "Jarvis MCP")
                        grant["sealed"] = base64.b64encode(sealed).decode()
                    else:
                        _check(service.grant.get("sealed"))
                        grant["sealed"] = service.grant["sealed"]
                else:
                    _check(not token)
                grants[server] = grant
            self.record(server, "", "grant_requested")
            write_json(self.grants, grants)

    def current(self, service):
        try:
            return service.permits("desktop") and self.services().get(service.server) == service
        except Exception:
            return False

    def record(self, server, target, status, ticket="", channel="cockpit"):
        with file_lock(require_plain_path(self.root / "audit.lock"), timeout=0.3):
            path = require_plain_path(self.root / "audit.json")
            rows = _read(path).get("events", [])[-255:]
            rows.append(dict(time=int(time.time()), server=server, target=_digest(target)[:16] if target else "",
                             status=status, ticket=ticket, channel=channel))
            write_json(path, {"events": rows})

    async def probe(self, server):
        service = self.services()[server]
        _check(service.permits("desktop"))
        async def inspect(client):
            return {k: len(await client.catalog(k, names)) for k, names in service.scope.items() if k in client.kinds}
        self.record(server, "", "probe")
        return await self.run(service, inspect)

    async def run(self, service, action, *, live=lambda: True, args=None):
        def authorized():
            return live() and self.current(service)

        async def work():
            for legacy in (False, True):
                if not authorized():
                    raise PermissionError
                async with _connection(service, args) as wire:
                    wire.authorized = authorized
                    client = Client(wire, authorized)
                    try:
                        await client.start(legacy=legacy)
                    except WireError as exc:
                        if legacy or not exc.timed_out or client.counter != 1 or service.transport != "stdio":
                            raise
                        continue
                    result = await action(client)
                    if service.server == "playwright" and args is not None and result.get("ok"):
                        _read_snapshot(wire.cwd, result)
                    return result

        async with asyncio.timeout(45):
            task = asyncio.create_task(work())
            try:
                while not task.done():
                    await asyncio.wait((task,), timeout=0.25)
                    if not authorized():
                        raise PermissionError
                return task.result()
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def _read_snapshot(cwd, result):
    # Playwright 0.0.88 returns a local snapshot link. Never resolve model-supplied paths.
    folder = require_plain_path(cwd / ".playwright-mcp")
    files = list(folder.glob("page-*.yml"))
    if len(files) != 1:
        raise ValueError("Missing or ambiguous browser evidence")
    with require_plain_path(files[0]).open(encoding="utf-8") as f:
        text = f.read(6001)
    _check(bool(text.strip()))
    result.update(text=text[:6000], incomplete=len(text) > 6000,
                  status="partial" if len(text) > 6000 else "returned")


@asynccontextmanager
async def _connection(service, args):
    if service.transport != "stdio":
        port = _proxy() if service.grant.get("proxy") else None
        async with HttpWire(service.spec["url"], token=service.secret(), proxy_port=port) as wire:
            yield wire
        return

    with tempfile.TemporaryDirectory(prefix="jarvis-mcp-") as tmp:
        cwd = Path(tmp)
        argv = tuple(service.spec["argv"])
        if service.server == "playwright":
            argv += ("--isolated", "--sandbox")
            if args is not None:
                target = urlsplit(args["url"])
                _check(target.scheme in ("http", "https") and target.hostname and "@" not in target.netloc
                       and "\\" not in target.netloc and target.netloc.isascii())
                argv += ("--allowed-origins", target.scheme + "://" + target.netloc)
        async with StdioWire(argv, env=_env(cwd), cwd=cwd) as wire:
            yield wire
