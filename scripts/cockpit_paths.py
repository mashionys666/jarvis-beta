"""Small on-demand HUD snapshot, independent of the architecture scan."""
from __future__ import annotations

import threading
from urllib.parse import parse_qs

from app.task_path import instance_key, valid_snapshot
from core.ipc_bus import IpcBusClient

_reading = threading.Lock()


def serve_paths(handler, query, resolve_theme):
    if not handler._check_host_and_origin(require_csrf_header=True):
        return
    if resolve_theme() != "sovereign":
        return handler._send_json(403, {"ok": False})
    since = parse_qs(query).get("since", [""])[0][:42]
    snapshot = read_paths(handler.server.effective_data_dir, since)
    if resolve_theme() != "sovereign":
        return handler._send_json(403, {"ok": False})
    handler._send_json(200, {"ok": snapshot is not None, "snapshot": snapshot})


def read_paths(base, since=""):
    # The native timeout bounds connection setup. Never stack up readers if
    # a suspended HUD stops answering after it has accepted a connection.
    if not _reading.acquire(blocking=False):
        return None
    try:
        params = {"instance": instance_key(base), "since": since}
        result = IpcBusClient().call("hud.task_paths", params, timeout=0.2)
        if valid_snapshot(result, since):
            return result
    except (OSError, ValueError, RuntimeError, EOFError, TypeError, AttributeError):
        pass
    finally:
        _reading.release()
    return None
