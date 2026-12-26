"""Load a verified, updateable Windows console outside the live application tree."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid
import zipfile

from core import proc
from core.file_store import file_lock
from core.paths import get_butler_runtime_dir, get_data_dir, require_plain_path

ROOT = Path(__file__).resolve().parents[1]
HOST = "JarvisConsole.exe"
FILES = {HOST, "Microsoft.Web.WebView2.Core.dll", "Microsoft.Web.WebView2.WinForms.dll",
         "WebView2Loader.dll", "LICENSE.txt", "NOTICE.txt"}
LIMIT = 4 * 1024 * 1024


def _bundle(root: Path):
    folder = root / "launchers/windows"
    archive = require_plain_path(folder / "cockpit-x64.zip")
    if archive.stat().st_size > LIMIT:
        raise ValueError("Oversized console archive")
    data = archive.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    source = require_plain_path(folder / "Cockpit.cs").read_bytes().replace(b"\r\n", b"\n")
    manifest = require_plain_path(folder / "cockpit-x64.sha256").read_text(encoding="ascii").split()
    if manifest != [digest, hashlib.sha256(source).hexdigest()]:
        raise ValueError("Console archive or source differs from build manifest")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        members = z.infolist()
        if (len(members) != len(FILES) or set(z.namelist()) != FILES or
                sum(i.file_size for i in members) > LIMIT or
                any(not i.file_size or (i.external_attr >> 28) == 10 for i in members)):
            raise ValueError("Unexpected console payload")
        return digest, {name: z.read(name) for name in FILES}


def validate_bundle(root: Path = ROOT) -> str:
    return _bundle(root)[0]


def stage_host(root: Path, cache: Path) -> Path:
    digest, files = _bundle(root)
    hosts = require_plain_path(cache / "hosts")
    with file_lock(require_plain_path(hosts / ".stage.lock")):
        folder = require_plain_path(hosts / digest)
        if not folder.exists():
            with tempfile.TemporaryDirectory(dir=hosts) as tmp:
                staging = Path(tmp) / "app"
                staging.mkdir()
                for name, body in files.items():
                    (staging / name).write_bytes(body)
                staging.rename(folder)
        if {item.name for item in folder.iterdir()} != FILES:
            raise ValueError("Unexpected files in console directory")
        for name, body in files.items():
            path = require_plain_path(folder / name)
            if path.stat().st_size != len(body) or path.read_bytes() != body:
                raise ValueError("Damaged console in cache")
        return folder / HOST


def _environment() -> dict[str, str]:
    keep = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA",
            "USERPROFILE", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA",
            "ALLUSERSPROFILE", "HOMEDRIVE", "HOMEPATH", "COMPUTERNAME", "PROCESSOR_ARCHITECTURE",
            "NUMBER_OF_PROCESSORS", "USERDOMAIN", "USERNAME", "LOGONSERVER", "PUBLIC"}
    env = {k.upper(): v for k, v in os.environ.items() if k.upper() in keep}
    win = env.get("SYSTEMROOT", r"C:\Windows")
    env["PATH"] = os.pathsep.join([str(Path(win) / "System32"), win])
    return env


def _start(exe: Path, args: list[str]) -> tuple[int, int]:
    import _winapi

    handle = _winapi.CreateEventW(0, True, False, "Local\\Jarvis.Start." + args[3])
    try:
        child = proc.popen([str(exe), *args], cwd=exe.parent, env=_environment(), show_gui=True)
        deadline = time.monotonic() + 22
        while time.monotonic() < deadline:
            if _winapi.WaitForSingleObject(handle, 80) == 0:
                threading.Thread(target=child.wait, name="JarvisConsoleExit", daemon=True).start()
                return 0, child.pid
            code = child.poll()
            if code is not None:
                # Exit without a navigation receipt is only valid for a runtime probe.
                return (21 if code == 0 and args[2] != "check" else code), child.pid
        child.kill()
        child.wait(timeout=3)
        return 22, child.pid
    finally:
        _winapi.CloseHandle(handle)


def launch(port: int, title: str, width: int, height: int, *, connect=False, check=False) -> dict:
    try:
        if not 0 < port < 65536:
            raise ValueError("Invalid port")
        data = get_data_dir(auto_bootstrap=False)
        cache = require_plain_path(get_butler_runtime_dir(data) / "cockpit")
        exe = stage_host(ROOT, cache)
        identity = hashlib.sha256(f"{os.path.normcase(data)}\0{port}".encode()).hexdigest()[:32]
        profile = require_plain_path(cache / "profiles" / identity)
        profile.mkdir(parents=True, exist_ok=True)
        mode = "check" if check else "connect" if connect else "open"
        code, pid = _start(exe, [str(port), uuid.uuid4().hex if check else identity, mode, uuid.uuid4().hex,
                                 str(profile), title, str(int(width)), str(int(height)), "正在打开后台…"])
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
        code = 23
    if code in (0, 10):
        return {"ok": True, "mode": "webview2", "reused": code == 10, "pid": pid if code == 0 else None}
    if code == 11:
        return {"ok": False, "mode": "webview2", "cancelled": True, "error": "已关闭后台窗口。"}
    reason = {20: "未找到 Microsoft Edge WebView2 运行时，请安装或修复后重试。",
              22: "后台页面未能加载，请重新打开。",
              23: "后台窗口组件缺失、损坏或不可访问，请修复安装。"}.get(code, "后台窗口初始化失败，请修复 WebView2 运行时。")
    return {"ok": False, "mode": "webview2", "code": code, "error": reason, "repairable": True}
