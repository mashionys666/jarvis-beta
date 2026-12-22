"""Cockpit restart and local desktop window commands."""

import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from core import proc as jarvis_proc
from core.paths import ROOT_DIR, find_python_cli
from core.settings import environment_for_jarvis_child


def schedule_server_restart(server: Any) -> None:
    if not getattr(server, "restart_on_update", False) or "unittest" in sys.modules:
        return
    with server._state_lock:
        if server.restart_requested:
            return
        server.restart_requested = True
        server._shutdown_triggered = True
    timer = threading.Timer(1.2, server.shutdown)
    timer.daemon = True
    timer.start()


def spawn_updated_cockpit(port: int) -> None:
    server_script = Path(__file__).with_name("cockpit_server.py").resolve()
    jarvis_proc.popen(
        [find_python_cli(), str(server_script), "--serve-only", "--port", str(port)],
        cwd=ROOT_DIR, env=environment_for_jarvis_child(),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def handle_hud_action(request: Any, path: str, body: dict) -> bool:
    """Onboarding can wake the desktop. Only an unlocked owner can open local logs."""
    if path == "/api/hud/blackbox":
        if not request._require_unlocked():
            return True
        if body:
            request._send_json(400, {"ok": False})
            return True
        from core.ipc_bus import IpcBusClient
        try:
            result = IpcBusClient().call("hud.blackbox", {}, timeout=0.8)
            opened = isinstance(result, dict) and result.get("ok") is True
        except (OSError, RuntimeError, ValueError):
            opened = False
        # Never return a path, log text or IPC diagnostics to the browser.
        request._send_json(200 if opened else 503, {"ok": opened})
        return True
    if path == "/api/hud/wake":
        from jarvis_ctl import try_ipc_control_hud, spawn_detached_hud
        greet = body.get("onboarding_greeting") is True
        try:
            if not try_ipc_control_hud("WAKE_ONBOARDING" if greet else "WAKE")["ok"]:
                spawn_detached_hud(onboarding_greeting=greet)
        except OSError as exc:
            request._send_json(503, {"ok": False, "error": str(exc)})
        else:
            request._send_json(200, {"ok": True})
        return True
    return False
