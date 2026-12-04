"""Install the official subscription CLIs for the desktop Cockpit."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import webbrowser
from collections.abc import Callable, Mapping
from pathlib import Path


class CliBootstrapError(RuntimeError):
    """Installation failure with a message suitable for the Cockpit."""


def _node_dir(env: Mapping[str, str]) -> Path:
    program_files = env.get("PROGRAMW6432") or env.get("PROGRAMFILES") or r"C:\Program Files"
    return Path(program_files) / "nodejs"


def _find_npm_cmd(env: Mapping[str, str]) -> str | None:
    path = env.get("PATH") or env.get("Path") or ""
    found = shutil.which("npm.cmd", path=path) or shutil.which("npm", path=path)
    if found:
        return found
    candidate = _node_dir(env) / "npm.cmd"
    return str(candidate) if candidate.is_file() else None


def _extend_npm_path(env: dict[str, str]) -> None:
    path = env.get("PATH") or env.get("Path") or ""
    env.pop("Path", None)
    paths = [part for part in path.split(os.pathsep) if part]
    paths.append(str(_node_dir(env)))
    if appdata := env.get("APPDATA"):
        paths.append(str(Path(appdata) / "npm"))
    env["PATH"] = os.pathsep.join(dict.fromkeys(paths))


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
    winget = shutil.which("winget")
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


def _open_download_page(url: str) -> bool:
    try:
        return webbrowser.open(url)
    except (OSError, webbrowser.Error):
        return False


def install_codex(
    env: dict[str, str],
    find_codex_cmd: Callable[[], list[str] | None],
    progress: Callable[[str], None],
) -> list[str]:
    npm_cmd = _find_npm_cmd(env)
    if not npm_cmd:
        progress("正在准备安装 Node.js LTS，请稍候…")
        _try_winget("OpenJS.NodeJS.LTS", env, timeout=300)
    _extend_npm_path(env)
    npm_cmd = npm_cmd or _find_npm_cmd(env)
    if not npm_cmd:
        if _open_download_page("https://nodejs.org/"):
            raise CliBootstrapError("已打开 Node.js 官方下载页。@openai/codex 需要 Node.js LTS，安装后请重试。")
        raise CliBootstrapError("@openai/codex 需要 Node.js LTS，请从 nodejs.org 安装后重试。")

    progress("正在自动下载安装官方 OpenAI Codex CLI 组件，请稍候…")
    try:
        returncode = _run_installer([npm_cmd, "install", "-g", "@openai/codex"], env, timeout=240)
    except subprocess.TimeoutExpired:
        raise CliBootstrapError("OpenAI Codex CLI 安装超时，请重试。") from None
    except (OSError, subprocess.SubprocessError):
        raise CliBootstrapError("无法启动 OpenAI Codex CLI 安装，请重试。") from None
    if returncode:
        raise CliBootstrapError("OpenAI Codex CLI 安装失败，请重试。")
    cmd = find_codex_cmd()
    if not cmd:
        raise CliBootstrapError("安装已结束，但尚未检测到 OpenAI Codex CLI，请重试。")
    return cmd


def install_agy(
    env: dict[str, str],
    find_agy_exe: Callable[[], str | None],
    progress: Callable[[str], None],
) -> str:
    _try_winget("Google.Antigravity", env, timeout=180)
    exe = find_agy_exe()
    if exe:
        return exe

    if _open_download_page("https://antigravity.google/download"):
        progress(
            "已打开 Google Antigravity 官方下载页；安装完成后无需手动配置，Jarvis 将自动检测并拉起 Google 登录…"
            "请在页面的 Antigravity CLI 区域选择 Windows 安装方式。"
        )
    else:
        progress(
            "请访问 antigravity.google/download，在 Antigravity CLI 区域选择 Windows 安装方式。"
            "Jarvis 将自动检测并拉起 Google 登录…"
        )
    deadline = time.monotonic() + 300.0
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(3.0, remaining))
        exe = find_agy_exe()
        if exe:
            return exe
    raise CliBootstrapError("等待 Antigravity CLI 安装超时。请在官方下载页选择 Windows 版 CLI，安装后重试。")
