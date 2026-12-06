"""Launch the replacement Cockpit process after the previous server closes."""

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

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
    subprocess.Popen(
        [find_python_cli() or sys.executable, str(server_script), "--serve-only", "--port", str(port)],
        cwd=ROOT_DIR, env=environment_for_jarvis_child(),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS) if os.name == "nt" else 0,
        close_fds=True,
    )
