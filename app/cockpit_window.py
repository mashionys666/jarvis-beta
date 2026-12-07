#!/usr/bin/env python3
"""Jarvis OS — 总览桌面窗口统一启动壳（优先原生 WebView2，回退独立无地址栏 App 窗口）。"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import webbrowser
from collections.abc import Iterable
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.identity import get_agent_display_name  # noqa: E402

DEFAULT_COCKPIT_HOST = "127.0.0.1"
DEFAULT_COCKPIT_PORT = 47295
DEFAULT_WINDOW_WIDTH = 1320
DEFAULT_WINDOW_HEIGHT = 860
ICON_PATH = ROOT_DIR / "app" / "jarvis.ico"
CREATE_NO_WINDOW = 0x08000000


def has_pywebview() -> bool:
    """检测当前 Python 环境是否安装了 pywebview (`webview`)。"""
    try:
        return importlib.util.find_spec("webview") is not None
    except Exception:
        return False


def find_chromium_browser() -> str | None:
    """按优先级查找本机 Edge 或 Chrome 可执行文件，用于独立无地址栏 App 窗口模式。"""
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    prog = os.environ.get("ProgramFiles", r"C:\Program Files")

    candidates = [
        shutil.which("msedge"),
        str(Path(prog_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        str(Path(prog) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        str(Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe") if local_app else None,
        shutil.which("chrome"),
        str(Path(prog) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(prog_x86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe") if local_app else None,
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def get_app_profile_dir() -> Path:
    """返回位于系统本地缓存目录的专用轻量窗口配置目录（不污染主浏览器标签栏与代码仓库）。"""
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    profile_dir = base / "JarvisOS" / "CockpitAppWindow"
    try:
        profile_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return profile_dir


def build_app_browser_args(
    browser_exe: str,
    url: str,
    *,
    width: int = DEFAULT_WINDOW_WIDTH,
    height: int = DEFAULT_WINDOW_HEIGHT,
    profile_dir: Path | None = None,
) -> list[str]:
    """构造独立无地址栏 App 模式启动参数（固定初始窗口尺寸与独立会话目录）。"""
    pdir = profile_dir or get_app_profile_dir()
    return [
        browser_exe,
        f"--app={url}",
        f"--window-size={int(width)},{int(height)}",
        f"--user-data-dir={pdir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]


def is_server_ready(port: int = DEFAULT_COCKPIT_PORT, timeout: float = 0.4) -> bool:
    """直连探测本机总览守护微服务是否已就绪（绕过任何系统代理）。"""
    ping_url = f"http://{DEFAULT_COCKPIT_HOST}:{int(port)}/api/ping"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(ping_url, method="POST", data=b"{}")
    try:
        with opener.open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read(1024).decode("utf-8", errors="replace"))
            return isinstance(payload, dict) and payload.get("app") == "jarvis_cockpit"
    except Exception:
        return False


def _notify_window_closed(url: str) -> None:
    """原生窗口关闭后温和通知本机守护服务进入休眠倒计时。"""
    try:
        base = url.rstrip("/")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"{base}/api/window-closed", method="POST", data=b"1")
        with opener.open(req, timeout=0.6):
            pass
    except Exception:
        pass


def ensure_cockpit_server(port: int = DEFAULT_COCKPIT_PORT, wait_sec: float = 8.0) -> bool:
    """确保本机 `127.0.0.1:<port>` 总览守护服务在线；未运行时以无黑框后台进程静默拉起。"""
    if is_server_ready(port):
        return True

    py_exe = Path(sys.executable)
    pythonw = py_exe.with_name("pythonw.exe")
    runner = str(pythonw if pythonw.is_file() else py_exe)
    from core.settings import environment_for_jarvis_child

    server_script = ROOT_DIR / "scripts" / "cockpit_server.py"

    subprocess.Popen(
        [runner, str(server_script), "--serve-only", "--port", str(int(port))],
        cwd=str(ROOT_DIR),
        env=environment_for_jarvis_child(),
        creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    deadline = time.monotonic() + max(0.3, float(wait_sec))
    while time.monotonic() < deadline:
        if is_server_ready(port, timeout=0.25):
            return True
        time.sleep(0.08)
    return is_server_ready(port, timeout=0.35)


def _run_pywebview_blocking(
    url: str,
    *,
    title: str | None = None,
    width: int = DEFAULT_WINDOW_WIDTH,
    height: int = DEFAULT_WINDOW_HEIGHT,
) -> None:
    """在独立主线程中运行原生 WebView2 桌面窗口。"""
    import webview  # type: ignore[import-not-found]

    win = webview.create_window(
        title if title is not None else f"{get_agent_display_name()} 全息总览舱",
        url,
        width=int(width),
        height=int(height),
        min_size=(960, 640),
        background_color="#070d19",
    )
    if not url.startswith("file:"):
        try:
            win.events.closed += lambda: _notify_window_closed(url)
        except Exception:
            pass

    start_kwargs: dict[str, Any] = {}
    if ICON_PATH.is_file():
        start_kwargs["icon"] = str(ICON_PATH)
    try:
        webview.start(gui="edgechromium", **start_kwargs)
    except TypeError:
        webview.start()


def open_cockpit(
    port: int = DEFAULT_COCKPIT_PORT,
    *,
    url: str | None = None,
    title: str | None = None,
    width: int = DEFAULT_WINDOW_WIDTH,
    height: int = DEFAULT_WINDOW_HEIGHT,
    ensure_server: bool = True,
    prefer_webview: bool = True,
    block_webview: bool = False,
) -> dict[str, Any]:
    """统一打开 Jarvis 总览桌面窗口：
    1. 自动确保 `127.0.0.1:47295` 本机服务在线；
    2. 若安装了 `pywebview` 则以原生 WebView2 桌面窗口打开；
    3. 否则自动寻找 Edge / Chrome 以 `--app=http://127.0.0.1:47295` 无地址栏独立应用窗平滑拉起。
    """
    target_url = (url or f"http://{DEFAULT_COCKPIT_HOST}:{int(port)}").strip()
    if ensure_server and url is None and not ensure_cockpit_server(port):
        return {"ok": False, "url": target_url, "server_ready": False, "error": "总览舱本机服务未能启动，请检查端口或重试。"}

    if prefer_webview and has_pywebview():
        if title is None:
            title = f"{get_agent_display_name()} 全息总览舱"
        if block_webview:
            _run_pywebview_blocking(target_url, title=title, width=width, height=height)
            return {
                "ok": True,
                "mode": "webview",
                "url": target_url,
                "server_ready": True,
                "icon": str(ICON_PATH) if ICON_PATH.is_file() else "",
            }
        py_exe = Path(sys.executable)
        pythonw = py_exe.with_name("pythonw.exe")
        runner = str(pythonw if pythonw.is_file() else py_exe)
        cmd = [
            runner,
            "-m",
            "app.cockpit_window",
            "--webview-runner",
            "--url",
            target_url,
            "--title",
            title,
            "--width",
            str(int(width)),
            "--height",
            str(int(height)),
        ]
        try:
            subprocess.Popen(
                cmd,
                cwd=str(ROOT_DIR),
                creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            return {
                "ok": True,
                "mode": "webview",
                "url": target_url,
                "server_ready": True,
                "icon": str(ICON_PATH) if ICON_PATH.is_file() else "",
            }
        except OSError:
            pass

    browser = find_chromium_browser()
    if browser:
        args = build_app_browser_args(browser, target_url, width=width, height=height)
        try:
            subprocess.Popen(
                args,
                creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            return {
                "ok": True,
                "mode": "app_window",
                "browser": browser,
                "args": args,
                "url": target_url,
                "server_ready": True,
                "icon": str(ICON_PATH) if ICON_PATH.is_file() else "",
            }
        except OSError:
            pass

    if sys.platform == "win32":
        os.startfile(target_url)  # type: ignore[attr-defined]
    else:
        webbrowser.open(target_url)
    return {
        "ok": True,
        "mode": "default_browser",
        "url": target_url,
        "server_ready": True,
    }


def open_study_reader(title: str, raw_markdown: str, images: Iterable[Path | str]) -> dict[str, Any]:
    """Open an offline reply reader in the desktop window shell."""
    from core.render.study_reader import open_study_reader as open_reader

    return open_reader(title, raw_markdown, images)


def main() -> int:
    parser = argparse.ArgumentParser(description="打开管家桌面总览窗口")
    parser.add_argument("--port", type=int, default=DEFAULT_COCKPIT_PORT, help="本机总览服务端口（默认 47295）")
    parser.add_argument("--url", type=str, default="", help="指定打开的目标 URL")
    parser.add_argument("--title", type=str, help="窗口标题")
    parser.add_argument("--width", type=int, default=DEFAULT_WINDOW_WIDTH, help="窗口宽度")
    parser.add_argument("--height", type=int, default=DEFAULT_WINDOW_HEIGHT, help="窗口高度")
    parser.add_argument("--webview-runner", action="store_true", help="内部参数：以阻塞主线程模式承载 pywebview")
    args = parser.parse_args()

    if args.webview_runner:
        target = args.url or f"http://{DEFAULT_COCKPIT_HOST}:{int(args.port)}"
        _run_pywebview_blocking(target, title=args.title, width=args.width, height=args.height)
        return 0

    open_cockpit(
        port=args.port,
        url=args.url or None,
        title=args.title,
        width=args.width,
        height=args.height,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
