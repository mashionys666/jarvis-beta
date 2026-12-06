"""Install the official subscription CLIs for the desktop Cockpit."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import sysconfig
import tempfile
import threading
import time
import urllib.request
import webbrowser
import zipfile
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any

from core.paths import require_plain_path
from core.toolchain import (
    find_managed_codex_cmd,
    find_npm_cmd,
    managed_npm_install_dirs,
    managed_tool_update,
    refresh_windows_path_env,
)

_NODE_VERSION = "v22.14.0"
_NODE_FOLDER = f"node-{_NODE_VERSION}-win-x64"
_NODE_SHA256 = "55b639295920b219bb2acbcfa00f90393a2789095b7323f79475c9f34795f217"
_NODE_SOURCES = (
    ("镜像站", f"https://npmmirror.com/mirrors/node/{_NODE_VERSION}/{_NODE_FOLDER}.zip"),
    ("Node.js 官方站", f"https://nodejs.org/dist/{_NODE_VERSION}/{_NODE_FOLDER}.zip"),
)
_NPM_REGISTRIES = ("https://registry.npmmirror.com", "https://registry.npmjs.org")
_NODE_ZIP_LIMIT = 80 * 1024 * 1024
_NODE_EXTRACT_LIMIT = 256 * 1024 * 1024


class CliBootstrapError(RuntimeError):
    """Installation failure with a message suitable for the Cockpit."""


def _download_node_archive(url: str, archive: Path) -> None:
    digest = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(url, timeout=30) as response, archive.open("wb") as output:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > _NODE_ZIP_LIMIT:
                raise CliBootstrapError("Node.js 安装包超过大小限制")
            digest.update(chunk)
            output.write(chunk)
    if digest.hexdigest() != _NODE_SHA256:
        raise CliBootstrapError("Node.js 安装包 SHA-256 校验失败")


def _extract_node_archive(archive: Path, destination: Path) -> Path:
    with zipfile.ZipFile(archive) as source:
        members = source.infolist()
        if sum(member.file_size for member in members) > _NODE_EXTRACT_LIMIT:
            raise CliBootstrapError("Node.js 安装包解压后超过大小限制")
        for member in members:
            parts = member.orig_filename.removesuffix("/").split("/")
            if parts[0] != _NODE_FOLDER or any(
                not part or part in {".", ".."} or part.endswith((".", " "))
                or (os.path.isreserved(part) if hasattr(os.path, "isreserved") else PureWindowsPath(part).is_reserved())
                or any(ord(char) < 32 or char in '\\<>:"|?*' for char in part)
                for part in parts
            ):
                raise CliBootstrapError("Node.js 安装包内含无效路径")
            mode = stat.S_IFMT(member.external_attr >> 16)
            if mode not in {0, stat.S_IFREG, stat.S_IFDIR} or member.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise CliBootstrapError("Node.js 安装包内含不支持的文件类型")
            target = destination.joinpath(*parts)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open(member) as node_file, target.open("xb") as output:
                    shutil.copyfileobj(node_file, output)
    staged = destination / _NODE_FOLDER
    if not all((staged / filename).is_file() for filename in ("node.exe", "npm.cmd")):
        raise CliBootstrapError("Node.js 安装包缺少 node.exe 或 npm.cmd")
    return staged


def _install_portable_node(data_dir: Path | str | None, progress: Callable[[str], None]) -> None:
    machine = (
        os.environ.get("PROCESSOR_ARCHITEW6432")
        or os.environ.get("PROCESSOR_ARCHITECTURE")
        or sysconfig.get_platform().removeprefix("win-")
    ).lower()
    if os.name != "nt" or machine not in {"amd64", "x86_64"}:
        raise CliBootstrapError("当前平台不支持自动安装 Windows x64 便携版")
    progress("正在下载并校验 Node.js LTS 便携版，请稍候…")
    failures = []
    with managed_tool_update(data_dir) as inventory:
        root = inventory.root
        node_dir = require_plain_path(root / "node")
        if all((node_dir / filename).is_file() for filename in ("node.exe", "npm.cmd")):
            return
        if node_dir.exists():
            raise CliBootstrapError("本地托管 Node.js 目录不完整")
        root.mkdir(parents=True, exist_ok=True)
        for label, url in _NODE_SOURCES:
            with tempfile.TemporaryDirectory(prefix=".node-stage-", dir=root) as temporary:
                stage = Path(temporary)
                archive = stage / "node.zip"
                try:
                    _download_node_archive(url, archive)
                    staged = _extract_node_archive(archive, stage)
                except CliBootstrapError as exc:
                    failures.append(f"{label}（{exc}）")
                    continue
                except (OSError, zipfile.BadZipFile, NotImplementedError):
                    failures.append(f"{label}（下载或解压失败）")
                    continue
                staged.replace(node_dir)
                try:
                    inventory.record("node", node_dir / "node.exe", "portable_zip")
                except (OSError, RuntimeError, ValueError):
                    node_dir.replace(staged)
                    raise
                return
    raise CliBootstrapError("、".join(failures))


def _run_installer(args: list[str], env: dict[str, str], timeout: int) -> int:
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=timeout,
        check=False,
    ).returncode


def _try_winget(package_id: str, env: dict[str, str], timeout: int) -> None:
    winget = shutil.which("winget", path=env.get("PATH"))
    if not winget:
        return
    try:
        _run_installer(
            [winget, "install", "--id", package_id, "-e", "--accept-package-agreements",
             "--accept-source-agreements", "--silent"],
            env,
            timeout,
        )
    except (OSError, subprocess.SubprocessError):
        pass  # Discovery after WinGet decides whether a download page is needed.


_ACTIVE_OAUTH_PROCS: dict[str, Any] = {}
_OAUTH_PROC_LOCK = threading.Lock()
_OPENAI_AUTH_URL_RE = re.compile(r"https://auth\.openai\.com/\S+")


def find_modern_browser_exe() -> str | None:
    """Prefer Chrome then Edge on Windows so OAuth never falls back to legacy Internet Explorer."""
    if os.name != "nt" or os.environ.get("JARVIS_TEST_MODE") == "1":
        return None
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog = os.environ.get("ProgramFiles", r"C:\Program Files")
    prog_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    candidates = [
        shutil.which("chrome"),
        str(Path(prog) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(prog_x86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe") if local_app else None,
        r"D:\Program Files\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge"),
        str(Path(prog_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        str(Path(prog) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        str(Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe") if local_app else None,
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def open_modern_browser(url: str) -> bool:
    exe = find_modern_browser_exe()
    if exe:
        try:
            subprocess.Popen(
                [exe, url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            pass
    try:
        return webbrowser.open(url)
    except (OSError, webbrowser.Error):
        return False


def _open_download_page(url: str) -> bool:
    return open_modern_browser(url)


def register_oauth_proc(target: str, proc: Any) -> None:
    with _OAUTH_PROC_LOCK:
        _ACTIVE_OAUTH_PROCS[target] = proc


def cancel_oauth_proc(target: str) -> bool:
    with _OAUTH_PROC_LOCK:
        proc = _ACTIVE_OAUTH_PROCS.pop(target, None)
    if proc is None:
        return False
    kill_oauth_proc(proc)
    return True


def kill_oauth_proc(proc: Any) -> None:
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and isinstance(pid, int) and pid > 0:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except Exception:
        pass


def run_codex_oauth_login(
    popen_fn: Callable[..., Any],
    cmd: list[str],
    child_env: dict[str, str],
    *,
    on_url: Callable[[str], None],
) -> tuple[str, str]:
    """Run `codex login` with BROWSER=none, open Chrome/Edge directly, and return (status, message)."""
    login_env = {**child_env, "BROWSER": "none"}
    proc = popen_fn(
        [*cmd, "login"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=login_env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    register_oauth_proc("codex", proc)
    try:
        pipe = getattr(proc, "stdout", None)
        if not isinstance(pipe, io.IOBase):
            out_bytes, _ = proc.communicate(timeout=180.0)
            text = (out_bytes or b"").decode("utf-8", errors="replace") if isinstance(out_bytes, bytes) else str(out_bytes or "")
        else:
            chunks: list[str] = []
            opened = False

            def _reader() -> None:
                nonlocal opened
                try:
                    for raw in iter(pipe.readline, b""):
                        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                        chunks.append(line)
                        if not opened and (m := _OPENAI_AUTH_URL_RE.search(line)):
                            opened = True
                            url = m.group(0).strip()
                            on_url(url)
                            open_modern_browser(url)
                except Exception:
                    pass

            t = threading.Thread(target=_reader, name="CodexOAuthUrlReader", daemon=True)
            t.start()
            proc.wait(timeout=180.0)
            t.join(timeout=1.5)
            text = "".join(chunks)
    except subprocess.TimeoutExpired:
        kill_oauth_proc(proc)
        return "error", "登录等待超时，请点击上方按钮重新发起登录（或复制链接粘贴到 Chrome/Edge 最上方地址栏）。"
    finally:
        with _OAUTH_PROC_LOCK:
            if _ACTIVE_OAUTH_PROCS.get("codex") is proc:
                _ACTIVE_OAUTH_PROCS.pop("codex", None)

    if proc.returncode == 0:
        return "done", "OpenAI 订阅账号已完成授权登录，可点击「连通测试」确认。"
    snippet = text.strip()[-120:]
    return "error", f"OpenAI 登录未完成（{snippet or '已取消或中断'}）"


def install_codex(
    env: dict[str, str],
    find_codex_cmd: Callable[[], list[str] | None],
    progress: Callable[[str], None],
    *,
    data_dir: Path | str | None = None,
) -> list[str]:
    refresh_windows_path_env(env, data_dir)
    if cmd := find_codex_cmd() or find_managed_codex_cmd(data_dir):
        return cmd
    npm_cmd = find_npm_cmd(data_dir, env=env)
    if not npm_cmd:
        try:
            _install_portable_node(data_dir, progress)
            refresh_windows_path_env(env, data_dir)
            npm_cmd = find_npm_cmd(data_dir, env=env)
            if not npm_cmd:
                raise CliBootstrapError("安装完成后未检测到 npm")
        except (OSError, RuntimeError, ValueError) as exc:
            detail = str(exc) if isinstance(exc, CliBootstrapError) else "无法写入本地托管工具目录"
            if _open_download_page("https://nodejs.org/"):
                fallback = "已打开官方下载页。安装后请重试。"
            else:
                fallback = "请从 nodejs.org 安装后重试。"
            raise CliBootstrapError(f"Node.js LTS 自动安装失败（{detail}）。{fallback}") from None

    progress("正在自动下载安装官方 OpenAI Codex CLI 组件，请稍候…")
    managed_npm_env = {"NPM_CONFIG_GLOBAL", "NPM_CONFIG_BIN_LINKS", "NPM_CONFIG_CACHE", "NPM_CONFIG_REGISTRY"}
    npm_env = {key: value for key, value in env.items() if key.upper() not in managed_npm_env}
    npm_env.update(NPM_CONFIG_GLOBAL="false", NPM_CONFIG_BIN_LINKS="true")
    try:
        with managed_npm_install_dirs(data_dir) as (prefix, cache):
            install_data_dir = prefix.parent.parent
            if cmd := find_managed_codex_cmd(install_data_dir):
                return cmd
            npm_env["NPM_CONFIG_CACHE"] = str(cache)
            args = [npm_cmd, "install", "--prefix", str(prefix), "--cache", str(cache),
                    "--no-audit", "--no-fund", "@openai/codex"]
            for registry in _NPM_REGISTRIES:
                try:
                    result = _run_installer(args, {**npm_env, "NPM_CONFIG_REGISTRY": registry}, timeout=240)
                except (OSError, subprocess.SubprocessError):
                    continue
                if result == 0 and (cmd := find_managed_codex_cmd(install_data_dir)):
                    return cmd
            raise CliBootstrapError("OpenAI Codex CLI 安装失败，请检查网络连接后重试。")
    except CliBootstrapError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise CliBootstrapError("无法完成本地 Codex CLI 安装，请重试。") from None


def install_agy(
    env: dict[str, str],
    find_agy_exe: Callable[[], str | None],
    progress: Callable[[str], None],
) -> str:
    refresh_windows_path_env(env)
    _try_winget("Google.Antigravity", env, timeout=180)
    refresh_windows_path_env(env)
    exe = find_agy_exe()
    if exe:
        return exe

    if _open_download_page("https://antigravity.google/download"):
        progress(
            "已打开 Google Antigravity 官方下载页；安装完成后无需手动配置，系统将自动检测并拉起 Google 登录…"
            "请在页面的 Antigravity CLI 区域选择 Windows 安装方式。"
        )
    else:
        progress(
            "请访问 antigravity.google/download，在 Antigravity CLI 区域选择 Windows 安装方式。"
            "系统将自动检测并拉起 Google 登录…"
        )
    deadline = time.monotonic() + 300.0
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(3.0, remaining))
        refresh_windows_path_env(env)
        exe = find_agy_exe()
        if exe:
            return exe
    raise CliBootstrapError("等待 Antigravity CLI 安装超时。请在官方下载页选择 Windows 版 CLI，安装后重试。")
