#!/usr/bin/env python3
"""Jarvis OS 统一总控单入口 (`jarvis_ctl.py`).

高内聚收编全系统桌面与后台入口，彻底消除零散脚本拼凑：
- `hud`      ：优先经 Win32 鉴权命名管道秒级唤醒运行中的星核悬浮窗，未运行时静默拉起；
- `cockpit`  ：拉起原生感无地址栏全息总览桌面窗口（或管理本机守护服务）；
- `sentinel` ：启动/单次触发超轻量远程唤醒哨兵；
- `worker`   ：统一管控独立副业工坊守护进程；
- `janitor`  ：查看或执行本机附件、对话账本、Jarvis 自有 Antigravity 会话或工具链清理；
- `evolve`   ：受控自迭代演进区创建、静态门禁审计、2FA 授权合入与一键原子回滚；
- `lineage`  ：命令行查看开发者签名状态、签发挑战或校验 2FA 动态码；
- `harden`   ：预览或提权部署 `jarvis-agent` 低权标准账户与 Ring-0 黄金密封核验；
- `build`    ：调用原生 `.pyd` 与独立防拆解发行包编译流水线。
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from core import proc as jarvis_proc
from core.paths import ENV_TEMPLATE, HUD_LAUNCHER, JARVIS_CTL, OVERVIEW_LAUNCHER, ROOT_DIR, find_python_cli

CREATE_NO_WINDOW = 0x08000000
LEGACY_IPC_HOST = "127.0.0.1"
LEGACY_IPC_PORT = 47291
HUD_MUTEX_NAME = "Local\\JarvisOS_DesktopHUD_Mutex"
HUD_REPLACE_GRACE_SEC = 2.5
HUD_TERMINATE_WAIT_SEC = 1.0
PYTHON_PROCESS_NAME = re.compile(r"python[\d.]*w?(?:\.exe)?", re.IGNORECASE)
WINDOWS_EPOCH_SECONDS = 11_644_473_600


def resolve_gui_python() -> str:
    """Pair the CLI interpreter with proc.popen's CREATE_NO_WINDOW.

    A GUI interpreter has no console to pass on. On Windows a library's own
    child can then allocate a new terminal, even if pythonw was started hidden.
    """
    return find_python_cli()


def try_ipc_control_hud(
    action: str = "WAKE",
    *,
    pipe_name: str | None = None,
    token_path: Path | None = None,
    allow_legacy_fallback: bool = True,
) -> dict[str, Any]:
    """优先通过 Win32 鉴权命名管道向运行中的 HUD 发送控制指令；兼容旧版回环唤醒。"""
    act = (action or "WAKE").strip().upper()
    quit_deadline = time.monotonic() + HUD_REPLACE_GRACE_SEC if act == "QUIT" else None
    try:
        from core.ipc_bus import IpcBusClient

        client = IpcBusClient(pipe_name=pipe_name, token_path=token_path)
        if act == "STATUS":
            res = client.call("hud.status", {}, timeout=0.8)
            return {"ok": True, "via": "named_pipe", "result": res}
        res = client.call("hud.control", {"action": act}, timeout=0.8)
        return {"ok": True, "via": "named_pipe", "result": res}
    except Exception as pipe_exc:
        if not allow_legacy_fallback or act == "STATUS" or (
            quit_deadline is not None and time.monotonic() >= quit_deadline
        ):
            return {"ok": False, "via": "named_pipe", "error": str(pipe_exc)}

    try:
        with socket.create_connection((LEGACY_IPC_HOST, LEGACY_IPC_PORT), timeout=0.35) as sock:
            sock.sendall((act + "\n").encode("utf-8"))
            resp = sock.recv(64)
            if resp.strip() == b"OK":
                return {"ok": True, "via": "legacy_tcp", "result": {"action": act}}
    except OSError as sock_exc:
        return {"ok": False, "via": "none", "error": str(sock_exc)}
    return {"ok": False, "via": "none", "error": "HUD not running"}


def _hud_instance_exists() -> bool:
    """Probe the running HUD's mutex without taking ownership."""
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenMutexW(0x00100000, False, HUD_MUTEX_NAME)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 2  # ERROR_FILE_NOT_FOUND
    kernel32.CloseHandle(handle)
    return True


def _hud_script_argument(argv: list[str]) -> Path | None:
    """Identify a HUD script in Python's script position, not in application arguments."""
    arguments = iter(argv[1:])
    for arg in arguments:
        if arg == "--":
            arg = next(arguments, "")
            break
        if not arg.startswith("-"):
            break
        if arg in {"-W", "-X", "--check-hash-based-pycs"}:
            next(arguments, None)
        elif not (arg.startswith(("-W", "-X")) or re.fullmatch(r"-[bBdEiIOPqRsSuvx]+", arg)):
            return None
    else:
        return None
    script = Path(arg)
    if script.name.lower() == "jarvis_hud.py":
        return script
    if script.name.lower() != "jarvis_ctl.py" or next(arguments, None) != "hud":
        return None
    ctl_arguments = set(arguments)
    if "--foreground" not in ctl_arguments and ctl_arguments.intersection({"deck", "reset", "quit", "status"}):
        return None
    return script


def _is_local_hud_script(script: Path, cwd: str | None = None) -> bool:
    if not script.is_absolute():
        if not cwd:
            return False
        script = Path(cwd) / script
    try:
        return script.resolve() in (ROOT_DIR / JARVIS_CTL, ROOT_DIR / "app" / "jarvis_hud.py")
    except (OSError, RuntimeError):
        return False


class _HudProcess:
    """Keep a verified Windows process handle through termination and exit."""

    def __init__(self, kernel32, handle: int) -> None:
        self._kernel32 = kernel32
        self._handle = handle

    def is_running(self) -> bool:
        return self._kernel32.WaitForSingleObject(self._handle, 0) != 0

    def terminate(self) -> None:
        self._kernel32.TerminateProcess(self._handle, 1)

    def close(self) -> None:
        self._kernel32.CloseHandle(self._handle)


def _windows_hud_candidates(timeout: float):
    """Find absolute launcher paths on installations predating the psutil dependency."""
    # CIM reports command lines without the working directory needed to resolve relative scripts.
    script = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$items = @(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe'" |
    Where-Object { $_.CommandLine -and $_.CreationDate } | ForEach-Object {
        @{pid = $_.ProcessId; command = $_.CommandLine; created = $_.CreationDate.ToFileTimeUtc()}
    })
ConvertTo-Json -InputObject $items -Compress
"""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        result = jarvis_proc.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            check=True, capture_output=True, encoding="utf-8", timeout=timeout, creationflags=CREATE_NO_WINDOW,
        )
        rows = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    for row in rows:
        count = ctypes.c_int()
        argv = shell32.CommandLineToArgvW(row["command"], ctypes.byref(count))
        if not argv:
            continue
        try:
            arguments = argv[:count.value]
        finally:
            kernel32.LocalFree(ctypes.cast(argv, wintypes.HLOCAL))
        path = _hud_script_argument(arguments)
        if path is not None and _is_local_hud_script(path):
            yield row["pid"], row["created"] / 10_000_000 - WINDOWS_EPOCH_SECONDS


def _hud_candidates(timeout: float):
    try:
        import psutil
    except ImportError:
        yield from _windows_hud_candidates(timeout)
        return

    current_pid = os.getpid()
    for pid in psutil.pids():
        if pid == current_pid:
            continue
        try:
            proc = psutil.Process(pid)
            if not PYTHON_PROCESS_NAME.fullmatch(proc.name()):
                continue
            path = _hud_script_argument(proc.cmdline())
            if path is not None and _is_local_hud_script(path, None if path.is_absolute() else proc.cwd()):
                yield proc.pid, proc.create_time()
        except psutil.Error:
            continue


def _win32_process_start(kernel32, handle) -> float | None:
    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel32.GetProcessTimes(handle, *(ctypes.byref(stamp) for stamp in times)):
        return None
    created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    return created / 10_000_000 - WINDOWS_EPOCH_SECONDS


def _find_hud_processes(started_before: float, timeout: float) -> list[_HudProcess]:
    if sys.platform != "win32":
        return []
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    current_pid = os.getpid()
    protected_pids = {current_pid, os.getppid()}  # The Windows venv redirector may share this HUD's argv.
    current_session = wintypes.DWORD()
    if not kernel32.ProcessIdToSessionId(current_pid, ctypes.byref(current_session)):
        return []
    if __name__ == "__main__":
        # Concurrent force commands can only terminate processes older than the caller.
        caller_started = _win32_process_start(kernel32, kernel32.GetCurrentProcess())
        if caller_started is not None:
            started_before = min(started_before, caller_started)
    processes = []
    for pid, expected_start in _hud_candidates(timeout):
        if pid in protected_pids or expected_start >= started_before:
            continue
        # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE
        handle = kernel32.OpenProcess(0x00101001, False, pid)
        if not handle:
            continue
        session = wintypes.DWORD()
        if (kernel32.ProcessIdToSessionId(pid, ctypes.byref(session))
                and session.value == current_session.value):
            actual_start = _win32_process_start(kernel32, handle)
            # CIM exposes creation time to the nearest microsecond.
            if actual_start is not None and abs(actual_start - expected_start) < 0.00001:
                processes.append(_HudProcess(kernel32, handle))
                continue
        kernel32.CloseHandle(handle)
    return processes


def _wait_for_hud_exit(processes: list[_HudProcess], quit_request: threading.Thread, deadline: float) -> bool:
    while quit_request.is_alive() or _hud_instance_exists() or any(proc.is_running() for proc in processes):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))
    return True


def _replace_running_hud() -> bool:
    started_before = time.time()
    deadline = time.monotonic() + HUD_REPLACE_GRACE_SEC
    # A connected but stalled named pipe can block the synchronous IPC client.
    quit_request = threading.Thread(target=try_ipc_control_hud, args=("QUIT",), name="JarvisHudQuit", daemon=True)
    quit_request.start()
    processes = _find_hud_processes(started_before, max(0.05, deadline - time.monotonic()))
    try:
        if _wait_for_hud_exit(processes, quit_request, deadline):
            return True
        for proc in processes:
            if proc.is_running():
                proc.terminate()
        # Wait for the mutex to close and for the QUIT sender to finish before starting a new listener.
        return _wait_for_hud_exit(processes, quit_request, time.monotonic() + HUD_TERMINATE_WAIT_SEC)
    finally:
        for proc in processes:
            proc.close()


def spawn_detached_hud(
    *, hidden: bool = False, mode: str | None = None, hotkey: str | None = None,
    idle_minutes: float | None = None, force_hud: bool = False, onboarding_greeting: bool = False,
) -> int:
    """在独立无黑框后台进程中拉起桌面悬浮窗。"""
    from core.settings import environment_for_jarvis_child

    exe = resolve_gui_python()
    cmd = [exe, str(ROOT_DIR / JARVIS_CTL), "hud", "--foreground", "--skip-onboarding"]
    if force_hud:
        cmd.append("--force-hud")
    if hidden:
        cmd.append("--hidden")
    if mode:
        cmd.extend(["--mode", mode])
    if hotkey:
        cmd.extend(["--hotkey", hotkey])
    if idle_minutes is not None:
        cmd.extend(["--idle-minutes", str(idle_minutes)])
    env = environment_for_jarvis_child()
    if onboarding_greeting:
        env["JARVIS_ONBOARDING_GREETING"] = "1"
    proc = jarvis_proc.popen(
        cmd,
        cwd=str(ROOT_DIR),
        env=env,
        show_gui=not hidden,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    return int(proc.pid or 0)


def _cmd_hud(args: argparse.Namespace) -> int:
    action = str(args.action or "wake").strip().upper()
    replace = args.force_hud and action == "WAKE"
    if replace and not _replace_running_hud():
        error = "旧 HUD 进程或 IPC 未完成退出，无法启动替换实例。"
        if args.json:
            print(json.dumps({"ok": False, "error": error}, ensure_ascii=False))
        else:
            print(error, file=sys.stderr)
        return 1

    if action == "WAKE" and not (replace or args.skip_onboarding or args.hidden):
        from core.bootstrap import is_onboarding_needed

        if is_onboarding_needed():
            from app.cockpit_window import open_from_launcher

            try:
                info = open_from_launcher()
            except OSError:
                info = {"ok": False, "error": "无法打开初次配置窗口。"}
            if args.json:
                print(json.dumps(info, ensure_ascii=False))
            if info.get("ok") is False:
                if not args.json:
                    print(info.get("error") or "总览启动失败", file=sys.stderr)
                return 11
            return 0

    if args.foreground:
        from app import jarvis_hud

        hud_argv: list[str] = [str(ROOT_DIR / "app" / "jarvis_hud.py")]
        if args.hidden:
            hud_argv.append("--hidden")
        if args.mode:
            hud_argv.extend(["--mode", args.mode])
        if args.hotkey:
            hud_argv.extend(["--hotkey", args.hotkey])
        if args.idle_minutes is not None:
            hud_argv.extend(["--idle-minutes", str(args.idle_minutes)])
        orig_argv = sys.argv[:]
        try:
            sys.argv = hud_argv
            return int(jarvis_hud.main())
        finally:
            sys.argv = orig_argv

    if args.hidden and not replace:
        probe = try_ipc_control_hud("STATUS", allow_legacy_fallback=False)
        if probe["ok"]:
            if args.json:
                print(json.dumps({"ok": True, "status": "already_running", **probe}, ensure_ascii=False))
            return 0
    elif not replace:
        ipc_res = try_ipc_control_hud(action)
        if ipc_res["ok"] or action != "WAKE":
            if args.json:
                print(json.dumps(ipc_res, ensure_ascii=False))
            elif not ipc_res["ok"]:
                print(f"HUD 当前未运行（action={action}）：{ipc_res.get('error', '')}", file=sys.stderr)
            return 0 if ipc_res["ok"] else 1

    pid = spawn_detached_hud(hidden=args.hidden, mode=args.mode, hotkey=args.hotkey, idle_minutes=args.idle_minutes)
    if args.json:
        status = {"status": "spawned_hidden"} if args.hidden else {"via": "spawned_new"}
        print(json.dumps({"ok": True, "pid": pid, **status}, ensure_ascii=False))
    return 0


def _install_shortcuts(desktop: Path | None, start_menu: Path | None) -> None:
    """Create Unicode shell links using the user's actual Windows shell folders."""
    script = """
$ErrorActionPreference = 'Stop'
$shell = New-Object -ComObject WScript.Shell
$desktop = $env:JARVIS_LINK_DESKTOP
$menu = $env:JARVIS_LINK_MENU
if (!$desktop) { $desktop = $shell.SpecialFolders.Item('Desktop') }
if (!$menu) { $menu = $shell.SpecialFolders.Item('Programs') }
foreach ($folder in @($desktop, $menu)) {
    [void][IO.Directory]::CreateDirectory($folder)
    $overviewName = if (Test-Path -LiteralPath (Join-Path $folder 'Jarvis 总览舱.lnk')) { 'Jarvis 总览舱' } else { 'Jarvis 总览' }
    foreach ($item in @(@('Jarvis 助手', $env:JARVIS_LINK_HUD), @($overviewName, $env:JARVIS_LINK_OVERVIEW))) {
        $link = $shell.CreateShortcut((Join-Path $folder ($item[0] + '.lnk')))
        $link.TargetPath = Join-Path $env:SystemRoot 'System32/wscript.exe'
        $link.Arguments = '//B "' + (Join-Path $env:JARVIS_LINK_ROOT $item[1]) + '"'
        $link.WorkingDirectory = $env:JARVIS_LINK_ROOT
        $link.IconLocation = (Join-Path $env:JARVIS_LINK_ROOT 'app/jarvis.ico') + ',0'
        $link.Save()
    }
}
"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    env = dict(os.environ, JARVIS_LINK_ROOT=str(ROOT_DIR),
               JARVIS_LINK_HUD=HUD_LAUNCHER, JARVIS_LINK_OVERVIEW=OVERVIEW_LAUNCHER,
               JARVIS_LINK_DESKTOP=str(desktop.resolve()) if desktop else "",
               JARVIS_LINK_MENU=str(start_menu.resolve()) if start_menu else "")
    jarvis_proc.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                   check=True, env=env)


def _cmd_install(args: argparse.Namespace) -> int:
    from core.bootstrap import ensure_instance_initialized
    from core.paths import get_data_dir

    test_mode = os.environ.get("JARVIS_TEST_MODE") == "1"
    if test_mode and not (args.desktop_dir and args.start_menu_dir):
        print("Test install requires isolated desktop and start menu directories.", file=sys.stderr)
        return 2
    if test_mode and not os.environ.get("JARVIS_DATA_DIR", "").strip():
        data = args.desktop_dir.resolve().parent / "instance"
    else:
        data = get_data_dir(auto_bootstrap=False)
    if test_mode and data == ROOT_DIR:
        print("Test install requires a separate data directory.", file=sys.stderr)
        return 2
    if test_mode or not (ROOT_DIR / "memory" / "profile.md").is_file():
        ensure_instance_initialized(data)
    env_override = os.environ.get("JARVIS_ENV_FILE")
    env_path = Path(env_override) if env_override else (data if test_mode else ROOT_DIR) / ".env"
    if test_mode and env_path.resolve() == ROOT_DIR / ".env":
        print("Test install requires an isolated environment file.", file=sys.stderr)
        return 2
    env_path.parent.mkdir(parents=True, exist_ok=True)
    template = (ROOT_DIR / ENV_TEMPLATE).read_bytes()
    try:
        with env_path.open("xb") as stream:
            stream.write(template)
    except FileExistsError:
        pass
    _install_shortcuts(args.desktop_dir, args.start_menu_dir)
    if args.no_launch or test_mode:
        return 0
    return main(["hud"])


def _cmd_cockpit(args: argparse.Namespace) -> int:
    if args.rebuild:
        from scripts.build_cockpit import build_cockpit

        out_path = build_cockpit()
        if args.json:
            print(json.dumps({"ok": True, "rebuilt": str(out_path)}, ensure_ascii=False))
        else:
            print(f"已刷新静态总览：{out_path}")
        if args.rebuild_only:
            return 0

    if args.serve_only:
        from scripts import cockpit_server

        orig_argv = sys.argv[:]
        try:
            sys.argv = [str(ROOT_DIR / "scripts" / "cockpit_server.py"), "--serve-only", "--port", str(args.port)]
            return int(cockpit_server.main())
        finally:
            sys.argv = orig_argv

    from app.cockpit_window import open_from_launcher

    info = open_from_launcher(port=args.port, prefer_webview=not getattr(args, "browser", False))
    if args.json:
        print(json.dumps(info, ensure_ascii=False))
    elif not info["ok"]:
        print(info["error"], file=sys.stderr)
    return 0 if info["ok"] else 1


def _cmd_sentinel(args: argparse.Namespace) -> int:
    from scripts import wake_sentinel

    if args.wake_once:
        res = wake_sentinel.execute_wake_full()
        print(json.dumps(res, ensure_ascii=False, indent=2 if not args.json else None))
        return 0 if res.get("ok") else 1

    if args.foreground:
        return int(wake_sentinel.main())

    exe = resolve_gui_python()
    proc = jarvis_proc.popen(
        [exe, str(ROOT_DIR / JARVIS_CTL), "sentinel", "--foreground"],
        cwd=str(ROOT_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    out = {"ok": True, "status": "sentinel_background_started", "pid": int(proc.pid or 0)}
    print(json.dumps(out, ensure_ascii=False) if args.json else f"唤醒哨兵已在后台启动 (pid={out['pid']})。")
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    rest = list(args.worker_args or [])
    if rest and rest[0] == "--":
        rest = rest[1:]
    if not rest:
        rest = ["status"]

    if rest[0] == "daemon":
        daemon_py = ROOT_DIR / "worker" / "daemon.py"
        proc = jarvis_proc.run([sys.executable, str(daemon_py), *rest[1:]], cwd=str(ROOT_DIR))
        return int(proc.returncode)

    ctl_py = ROOT_DIR / "scripts" / "worker_ctl.py"
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = jarvis_proc.run(
        [sys.executable, str(ctl_py), *rest],
        cwd=str(ROOT_DIR),
        creationflags=creationflags,
    )
    return int(proc.returncode)


def _cmd_evolve(args: argparse.Namespace) -> int:
    from core.isolation_guard import Ring0IntegrityGuard
    from core.self_evolve import (
        audit_evolution_diff,
        create_evolution_session,
        discard_evolution_session,
        evolution_status,
        promote_evolution,
        rollback_last_evolution,
    )

    sub_act = args.evolve_cmd
    if sub_act == "list":
        sess_dir = ROOT_DIR / "workspace" / "evolve_wt" / ".sessions"
        items: list[dict[str, Any]] = []
        if sess_dir.is_dir():
            for fp in sorted(sess_dir.glob("*.json")):
                try:
                    items.append(json.loads(fp.read_text(encoding="utf-8")))
                except Exception:
                    pass
        print(json.dumps({"ok": True, "sessions": items}, ensure_ascii=False, indent=2))
        return 0

    if sub_act == "create":
        meta = create_evolution_session(goal=args.goal)
        print(json.dumps({"ok": True, **dict(meta)}, ensure_ascii=False, indent=2))
        return 0

    if sub_act == "audit":
        wt = Path(args.target)
        if not wt.is_dir():
            wt = ROOT_DIR / "workspace" / "evolve_wt" / args.target
        rep = audit_evolution_diff(wt, run_tests=not args.no_tests)
        print(json.dumps(dict(rep), ensure_ascii=False, indent=2))
        return 0 if rep["allowed"] else 1

    if sub_act == "promote":
        res = promote_evolution(
            args.session_id,
            auth_proof=args.auth,
            expected_diff_sha256=args.diff_sha256 or None,
            ring0_guard=Ring0IntegrityGuard(),
        )
        print(json.dumps(dict(res), ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if sub_act == "rollback":
        status = evolution_status()
        if not status.can_rollback:
            print(json.dumps({"ok": False, "error": "当前没有可直接回滚的自迭代。"}, ensure_ascii=False))
            return 1
        res = rollback_last_evolution(
            local_owner_confirmed=True, expected_diff_sha256=status.diff_sha256,
            expected_head=status.current_head, expected_session_id=status.session_id,
            ring0_guard=Ring0IntegrityGuard(),
        )
        print(json.dumps(dict(res), ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if sub_act == "discard":
        discard_evolution_session(args.session_id)
        print(json.dumps({"ok": True, "discarded": args.session_id}, ensure_ascii=False))
        return 0

    return 1


def _cmd_radar(args: argparse.Namespace) -> int:
    from core.upstream_radar import RadarConflictError, decide_radar_item, list_radar_items, scan_upstream_radar

    output: dict[str, Any] = {}
    try:
        if args.scan:
            output["scan"] = scan_upstream_radar(scan_github=not args.no_github, include_github=not args.no_github)
        if args.decide:
            item_id, action = args.decide
            output["item"] = decide_radar_item(item_id, action)
        if args.list or not output:
            output["items"] = list_radar_items()
    except RadarConflictError:
        print("该条目已处理，请刷新进化雷达收件箱。", file=sys.stderr)
        return 1
    except KeyError:
        print("未找到该进化雷达条目。", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("进化雷达收件箱暂不可用。", file=sys.stderr)
        return 1
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _cmd_lineage(args: argparse.Namespace) -> int:
    from core import lineage

    if getattr(args, "authorize_enroll", None) is not None:
        chal_arg = str(args.authorize_enroll or args.proof or "").strip()
        ok, res_str = lineage.authorize_enrollment_with_local_root(chal_arg)
        if args.json:
            payload = {"ok": ok, "auth_seal": res_str} if ok else {"ok": False, "error": res_str}
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(res_str)
        return 0 if ok else 1

    act = args.lineage_cmd
    if act == "authorize-enroll":
        ok, res_str = lineage.authorize_enrollment_with_local_root(args.proof)
        if args.json:
            payload = {"ok": ok, "auth_seal": res_str} if ok else {"ok": False, "error": res_str}
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(res_str)
        return 0 if ok else 1

    if act == "status":
        st = lineage.get_lineage_status()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            bound_txt = "已绑定动态口令验证器" if st["totp_bound"] else "尚未绑定"
            ver_txt = "已激活（纯内存态）" if st["creator_verified"] else "未激活"
            print(
                f"签名状态：{st['lineage_label']}\n"
                f"2FA 验证器：{bound_txt} | 开发者共鸣会话：{ver_txt}"
            )
        return 0

    if act == "challenge":
        chal = lineage.issue_genesis_challenge()
        print(json.dumps({"ok": True, "challenge": chal}, ensure_ascii=False) if args.json else chal)
        return 0

    if act == "verify":
        ok, msg = lineage.verify_creator_code(args.proof)
        if args.json:
            print(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False))
        else:
            print(msg)
        return 0 if ok else 1

    if act == "revoke":
        lineage.revoke_creator_session()
        print(json.dumps({"ok": True}, ensure_ascii=False) if args.json else "已结束内存中的开发者共鸣会话。")
        return 0

    return 1


def _cmd_harden(args: argparse.Namespace) -> int:
    from core.isolation_guard import Ring0IntegrityGuard, provision_low_priv_agent_account

    if args.reseal_ring0:
        guard = Ring0IntegrityGuard()
        verdict = guard.sync_host_baseline()
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
        return 0

    if args.verify_ring0:
        guard = Ring0IntegrityGuard()
        verdict = guard.ensure_initialized() if args.init_if_missing else guard.verify_and_restore(restore=True)
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
        return 0 if verdict.get("seal_valid") else 1

    res = provision_low_priv_agent_account(dry_run=not args.apply, username=args.username)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        mode_s = "真实提权配置" if args.apply else "安全预览 (dry-run)"
        print(f"=== 低权执行账户加固 [{mode_s}] (is_admin={res['is_admin']}) ===")
        if res.get("error"):
            print(f"提示：{res['error']}")
        for c in res.get("commands", []):
            print(f"  $ {c}")
    return 0 if res.get("ok") else 1


def _cmd_build(args: argparse.Namespace) -> int:
    from scripts import build_native_core

    fwd: list[str] = ["--target", args.target]
    if args.module:
        fwd.extend(["--module", args.module])
    if args.output_dir:
        fwd.extend(["--output-dir", args.output_dir])
    if args.apply:
        fwd.append("--apply")
    if args.json:
        fwd.append("--json")
    return int(build_native_core.main(fwd))


def _cmd_update(args):
    from core.paths import require_plain_path
    from core.updater import apply_update, check_for_updates, rollback_update

    if args.wizard:
        from launchers.update_wizard import show
        return show(_hud_instance_exists)
    if (args.rollback or (args.apply and args.installation_dir)) and _hud_instance_exists():
        result = {"ok": False, "error": "请先从托盘退出 Jarvis 并关闭总览，再进行离线更新或恢复。"}
    elif args.rollback:
        if args.archive:
            result = {"ok": False, "error": "--rollback cannot be combined with --archive"}
        else:
            result = rollback_update(args.installation_dir or ROOT_DIR)
    elif args.installation_dir or args.archive:
        try:
            if not (args.apply and args.installation_dir and args.archive):
                raise ValueError("--installation-dir and --archive must be used together with --apply")
            target = require_plain_path(args.installation_dir)
            if not (target / JARVIS_CTL).is_file():
                raise ValueError("The target does not contain a Jarvis installation")
            with args.archive.open("rb") as source:
                raw = source.read((128 << 20) + 1)
            if len(raw) > 128 << 20:
                raise ValueError("Release archive exceeds size limit")
            result = apply_update(target, archive_bytes=raw, restart_hud=False, require_signed=True,
                                  protect_custom=True)
        except (OSError, ValueError) as exc:
            result = {"ok": False, "error": str(exc)}
    else:
        result = apply_update() if args.apply else check_for_updates()
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result.get("error") or result.get("message") or result.get("remote_message")
              or ("Update applied" if args.apply else "Up to date"))
    return 0 if result["ok"] else 1


def _cmd_janitor(args: argparse.Namespace) -> int:
    if args.purge_toolchain:
        from core.toolchain import purge_managed_toolchain

        result = purge_managed_toolchain(dry_run=args.dry_run)
        print(json.dumps({"toolchain": result}, ensure_ascii=False))
        return int(not result["ok"])

    from scripts.memory_guard import run_storage_janitor

    result = run_storage_janitor(dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False))
    return int(bool(result["ledger"].get("error") or result["attachments"].get("errors")))


def _cmd_voice(args: argparse.Namespace) -> int:
    from core import voice_assets

    try:
        if args.action == "install":
            result = voice_assets.install()
        elif args.action == "uninstall":
            voice_assets.uninstall()
            result = voice_assets.status()
        else:
            result = voice_assets.status()
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jarvis_ctl",
        description="Jarvis OS 统一高内聚单入口总控器",
    )
    sub = parser.add_subparsers(dest="subcmd")
    from scripts.peer_cli import register_peer_commands

    register_peer_commands(sub)

    voice = sub.add_parser("voice", help="Manage local speech input")
    voice.add_argument("action", choices=("status", "install", "uninstall"))

    update = sub.add_parser("update", help="Check or apply a public update")
    mode = update.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--rollback", action="store_true", help="关闭程序后恢复最近一次升级前的程序文件")
    mode.add_argument("--wizard", action="store_true", help="从独立的已签名过渡包启动升级与恢复助手")
    update.add_argument("--json", action="store_true")
    update.add_argument("--installation-dir", type=Path, help="Migrate a legacy installation")
    update.add_argument("--archive", type=Path, help="Signed release archive to use for the migration")

    janitor = sub.add_parser("janitor", help="清理附件、对话账本、Jarvis 自有 Antigravity 会话或工具链")
    janitor.add_argument("--dry-run", action="store_true", help="预览清理数量和可释放空间")
    janitor.add_argument("--purge-toolchain", action="store_true", help="仅清理 Jarvis 自管工具链")

    p_install = sub.add_parser("install", help="初始化本机实例并创建桌面与开始菜单快捷方式")
    p_install.add_argument("--no-launch", action="store_true")
    p_install.add_argument("--desktop-dir", type=Path)
    p_install.add_argument("--start-menu-dir", type=Path)

    # 1. hud
    p_hud = sub.add_parser("hud", help="唤醒/控制或后台拉起桌面 3D 星核悬浮窗")
    p_hud.add_argument(
        "action",
        nargs="?",
        default="wake",
        choices=["wake", "deck", "reset", "quit", "status"],
        help="控制动作（默认 wake：优先走鉴权命名管道秒唤醒）",
    )
    p_hud.add_argument("--hidden", action="store_true", help="静默启动至后台托盘")
    p_hud.add_argument("--force-hud", action="store_true", help="退出旧 HUD 后启动替换实例，跳过首次引导")
    p_hud.add_argument("--skip-onboarding", action="store_true", help=argparse.SUPPRESS)
    p_hud.add_argument("--foreground", action="store_true", help="在当前进程直接承载 HUD 主循环")
    p_hud.add_argument("--mode", default="", help="可选初始路由模式")
    p_hud.add_argument("--hotkey", default="", help="可选全局唤醒快捷键")
    p_hud.add_argument("--idle-minutes", type=float, default=None, help="闲置收口分钟数")
    p_hud.add_argument("--json", action="store_true", help="输出 JSON")

    # 2. cockpit
    p_ck = sub.add_parser("cockpit", help="拉起原生感无地址栏全息总览桌面窗口")
    p_ck.add_argument("--browser", action="store_true", help="仅本次使用浏览器修复后台")
    p_ck.add_argument("--port", type=int, default=47295, help="本机守护服务端口（默认 47295）")
    p_ck.add_argument("--serve-only", action="store_true", help="仅后台运行本机守护服务不弹窗")
    p_ck.add_argument("--rebuild", action="store_true", help="同步刷新静态预览 HTML")
    p_ck.add_argument("--rebuild-only", action="store_true", help="仅刷新静态 HTML 后退出")
    p_ck.add_argument("--json", action="store_true", help="输出 JSON")

    # 3. sentinel
    p_sn = sub.add_parser("sentinel", help="启动或单次触发远程唤醒哨兵")
    p_sn.add_argument("--foreground", action="store_true", help="前台运行长轮询守护")
    p_sn.add_argument("--wake-once", action="store_true", help="立即执行一次本地满血唤醒自检")
    p_sn.add_argument("--json", action="store_true", help="输出 JSON")

    # 4. worker
    p_wk = sub.add_parser("worker", help="管控独立副业工坊分身（透传 status/start/stop/daemon 等）")
    p_wk.add_argument("worker_args", nargs=argparse.REMAINDER, help="副业工坊子参数")

    # 5. evolve
    p_ev = sub.add_parser("evolve", help="受控自迭代演进区审计、2FA 放行合入与一键回滚")
    ev_sub = p_ev.add_subparsers(dest="evolve_cmd", required=True)
    ev_sub.add_parser("list", help="列出全部自迭代会话")
    ev_cr = ev_sub.add_parser("create", help="创建独立 git worktree 自迭代分支")
    ev_cr.add_argument("--goal", required=True, help="本次自迭代演进目标")
    ev_au = ev_sub.add_parser("audit", help="对演进会话执行 Ring-0 门禁、AST 静态扫描与隔离单测")
    ev_au.add_argument("target", help="session_id 或 worktree 路径")
    ev_au.add_argument("--no-tests", action="store_true", help="仅跑静态门禁与 AST 审计")
    ev_pr = ev_sub.add_parser("promote", help="经手机 2FA 或门禁令牌核验后原子合入主仓")
    ev_pr.add_argument("session_id", help="演进会话 ID")
    ev_pr.add_argument("--auth", required=True, help="6 位手机 2FA 动态码 / jseal1: / cgk1:")
    ev_pr.add_argument("--diff-sha256", default="", help="可选锁定预期 diff_sha256")
    ev_sub.add_parser("rollback", help="一键原子回滚最近一次合入的演进变更")
    ev_rm = ev_sub.add_parser("discard", help="丢弃并清理指定演进沙箱分支")
    ev_rm.add_argument("session_id", help="演进会话 ID")

    radar = sub.add_parser("radar", help="查看进化雷达收件箱、巡检或记录决策")
    radar.add_argument("--scan", action="store_true", help="立即检查上游和 GitHub")
    radar.add_argument("--no-github", action="store_true", help="本次巡检仅使用本机 CLI")
    radar.add_argument("--list", action="store_true", help="列出收件箱条目")
    radar.add_argument("--decide", nargs=2, metavar=("ID", "ACTION"), help="记录 accept、snooze 或 ignore")
    sub.add_parser("skills", help="审批技能提案、审计作用域与维护技能版本")

    # 6. lineage
    p_ln = sub.add_parser("lineage", help="开发者身份校验状态查询与命令行验证")
    p_ln.add_argument(
        "lineage_cmd",
        nargs="?",
        default="status",
        choices=["status", "challenge", "authorize-enroll", "verify", "revoke"],
        help="校验子动作（默认 status）",
    )
    p_ln.add_argument("proof", nargs="?", default="", help="verify/authorize-enroll 时传入的 6 位码、挑战码或 jseal1: 凭证")
    p_ln.add_argument(
        "--authorize-enroll",
        dest="authorize_enroll",
        nargs="?",
        const="",
        default=None,
        metavar="CHALLENGE",
        help="使用本机私有根私钥保险箱对挑战码签发首次绑定 jseal1: 授权印章",
    )
    p_ln.add_argument("--json", action="store_true", help="输出 JSON")

    # 7. harden
    p_hd = sub.add_parser("harden", help="低权执行账户 ACL 加固与 Ring-0 黄金密封核验")
    p_hd.add_argument("--apply", action="store_true", help="管理员令牌下真实执行账户与 icacls 配置")
    p_hd.add_argument("--username", default="jarvis-agent", help="低权执行账户名")
    p_hd.add_argument("--verify-ring0", action="store_true", help="执行一次 Ring-0 DPAPI 黄金密封完整性核验")
    p_hd.add_argument("--reseal-ring0", action="store_true", help="将本机主人手动定制的准则文件同步重签为 Ring-0 黄金基准")
    p_hd.add_argument("--init-if-missing", action="store_true", help="若 Ring-0 密封尚未建档则初始化")
    p_hd.add_argument("--json", action="store_true", help="输出 JSON")

    # 8. build
    p_bd = sub.add_parser("build", help="原生 .pyd 机密扩展编译与独立防拆解打包")
    p_bd.add_argument(
        "--target",
        choices=["doctor", "pyd", "standalone", "all"],
        default="doctor",
        help="构建目标（默认 doctor 预览）",
    )
    p_bd.add_argument("--module", default="", help="指定单个核心模块（如 core/lineage.py）")
    p_bd.add_argument("--output-dir", default="", help="输出目录")
    p_bd.add_argument("--apply", action="store_true", help="真实执行编译")
    p_bd.add_argument("--json", action="store_true", help="输出 JSON")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args:
        raw_args = ["hud", "wake"]
    if raw_args[0] == "skills":
        from scripts.skill_forge import main as skill_forge

        return skill_forge(raw_args[1:])

    parser = build_parser()
    args = parser.parse_args(raw_args)
    if hasattr(args, "peer_handler"):
        try:
            return args.peer_handler(args)
        except (OSError, ValueError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if args.subcmd == "radar" and args.decide and args.decide[1] not in ("accept", "snooze", "ignore"):
        parser.error("radar --decide 的操作必须是 accept、snooze 或 ignore")

    dispatch = {
        "voice": _cmd_voice,
        "update": _cmd_update,
        "janitor": _cmd_janitor,
        "install": _cmd_install,
        "hud": _cmd_hud,
        "cockpit": _cmd_cockpit,
        "sentinel": _cmd_sentinel,
        "worker": _cmd_worker,
        "evolve": _cmd_evolve,
        "radar": _cmd_radar,
        "lineage": _cmd_lineage,
        "harden": _cmd_harden,
        "build": _cmd_build,
    }
    handler = dispatch.get(args.subcmd)
    if handler is None:
        parser.print_help()
        return 1
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
