#!/usr/bin/env python3
"""Jarvis 唤醒兼容薄跳板（统一委托至总控单入口 `jarvis_ctl.py`，优先走 Win32 鉴权命名管道）."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from jarvis_ctl import spawn_detached_hud, try_ipc_control_hud  # noqa: E402

IPC_HOST = "127.0.0.1"
IPC_PORT = 47291


def try_wake_running(command: str = "WAKE") -> bool:
    res = try_ipc_control_hud(command)
    return bool(res.get("ok"))


def launch_new_hud() -> None:
    spawn_detached_hud(hidden=False)


def main() -> int:
    cmd = sys.argv[1].upper() if len(sys.argv) > 1 else "WAKE"
    if not try_wake_running(cmd):
        if cmd == "WAKE":
            launch_new_hud()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
