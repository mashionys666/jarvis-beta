"""Ultra-lightweight Jarvis Wake Sentinel for Windows standby (~4-8 MB RAM).

Long-polls the cloud node (`cloud_node.py`) (`/sentinel/poll`) over direct connection (bypassing
any dead/stale system proxy). When notified to wake full-power Jarvis, executes:
  1. Launch the configured local proxy client and wait for its listener
  2. Launch Jarvis HUD (`pythonw.exe app/jarvis_hud.py --hidden`) and wait for :47291 & :47292
  3. ACK result back to the cloud node at `/sentinel/ack` so WeChat / cloud requests seamlessly switch to full power.
"""
from __future__ import annotations

import ctypes
from datetime import datetime
import json
import os
from pathlib import Path

import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import proc as jarvis_proc
from core.paths import JARVIS_CTL, ROOT_DIR, installed_state_dir
DEFAULT_HUD_IPC_PORT = 47291
DEFAULT_GATEWAY_PORT = 47292

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


def _load_env_map(env_path: Path | None = None) -> dict[str, str]:
    """Minimal stdlib .env parser (avoids importing heavy packages)."""
    target = env_path or (installed_state_dir(ROOT_DIR) / ".env")
    loaded: dict[str, str] = {}
    if not target.exists():
        return loaded
    try:
        for raw in target.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip().strip('"').strip("'")
            if key:
                loaded[key] = val
                os.environ.setdefault(key, val)
    except Exception:
        pass
    return loaded


def _resolve_cloud_base() -> str:
    """Delegate to core.settings (returns "" when cloud is not configured)."""
    from core.settings import get_cloud_base_url

    return get_cloud_base_url()


def _resolve_pythonw() -> str:
    from core.paths import find_pythonw_gui

    return find_pythonw_gui()


def _trim_working_set() -> None:
    if sys.platform != "win32":
        return
    try:
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        handle = k32.GetCurrentProcess()
        psapi.EmptyWorkingSet(handle)
    except Exception:
        pass


def _is_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_for_ports(ports: list[int], timeout_sec: float, check_fn=_is_port_open) -> bool:
    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    while time.monotonic() < deadline:
        if all(check_fn("127.0.0.1", p) for p in ports):
            return True
        time.sleep(0.35)
    return all(check_fn("127.0.0.1", p) for p in ports)


def _is_proc_running(image_name: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        out = jarvis_proc.check_output(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
            creationflags=CREATE_NO_WINDOW,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
        return image_name.lower() in out.lower()
    except Exception:
        return False


def _detached_popen(cmd: list[str], cwd: Path | None = None, *, env=None) -> None:
    flags = CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    jarvis_proc.popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )


def _append_wake_log(title: str, body: str) -> None:
    try:
        now = datetime.now()
        from core.paths import get_blackbox_dir

        bb_dir = get_blackbox_dir()
        bb_dir.mkdir(parents=True, exist_ok=True)
        path = bb_dir / f"{now:%Y-%m-%d}.md"
        if not path.exists():
            path.write_text(f"# Jarvis 黑匣子审计 ({now:%Y-%m-%d})\n\n", encoding="utf-8")
        entry = f"## {now:%H:%M:%S} · {title}\n{body.rstrip()}\n\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(entry)
    except Exception:
        pass


def execute_wake_full(
    *,
    proxy_client_exe: Path | None = None,
    hud_script: Path | None = None,
    proxy_timeout: float = 20.0,
    hud_timeout: float = 22.0,
    port_check_fn=_is_port_open,
    proc_check_fn=_is_proc_running,
    popen_fn=None,
    **legacy_options,
) -> dict:
    """Try the configured proxy before HUD, without making a stale path fatal."""
    from core.proxy_status import local_client, local_program_environment, observe_proxy
    from core.settings import LEGACY_PROXY_NAME, get_proxy_client_exe

    proxy_client_exe = legacy_options.pop(f"{LEGACY_PROXY_NAME}_exe", proxy_client_exe)
    proxy_timeout = legacy_options.pop(f"{LEGACY_PROXY_NAME}_timeout", proxy_timeout)
    if legacy_options:
        unexpected = next(iter(legacy_options))
        raise TypeError(f"execute_wake_full() got an unexpected keyword argument {unexpected!r}")

    started_at = time.monotonic()
    steps: dict[str, str] = {}
    client_bin = Path(proxy_client_exe) if proxy_client_exe is not None else get_proxy_client_exe()
    hud_file = hud_script or (ROOT_DIR / "app" / "jarvis_hud.py")

    # Keep the step name used by relay acknowledgements.
    proxy_step = LEGACY_PROXY_NAME
    if client_bin is None:
        steps[proxy_step] = "skipped_unconfigured"
    elif observe_proxy(port_check_fn).listeners:
        steps[proxy_step] = "listener_ready"
    elif not local_client(client_bin):
        steps[proxy_step] = "skipped_invalid_client"
    else:
        try:
            step = "process_running"
            if not proc_check_fn(client_bin.name):
                if popen_fn:
                    popen_fn([str(client_bin)], cwd=client_bin.parent)
                else:
                    _detached_popen([str(client_bin)], cwd=client_bin.parent, env=local_program_environment())
                step = "launched"
            deadline = time.monotonic() + proxy_timeout
            # Some clients only publish their system endpoint after launch.
            while True:
                observed = observe_proxy(port_check_fn)
                if observed.listeners or not observed.endpoints or time.monotonic() >= deadline:
                    steps[proxy_step] = f"{step}_port_ready" if observed.listeners else f"{step}_unverified"
                    break
                time.sleep(0.35)
        except OSError:
            steps[proxy_step] = "launch_failed"

    # 2. Start Jarvis HUD (--hidden) via unified jarvis_ctl.py (or explicit hud_script in tests) and wait for :47291 & :47292
    popen_fn = popen_fn or _detached_popen
    if port_check_fn("127.0.0.1", DEFAULT_HUD_IPC_PORT) and port_check_fn("127.0.0.1", DEFAULT_GATEWAY_PORT):
        steps["hud"] = "already_online"
    else:
        ctl_file = ROOT_DIR / JARVIS_CTL
        if hud_script is None and ctl_file.exists():
            pyw = _resolve_pythonw()
            popen_fn([pyw, str(ctl_file), "hud", "--hidden", "--foreground"], cwd=ROOT_DIR)
        else:
            if not hud_file.exists():
                return {
                    "ok": False,
                    "error": f"Jarvis HUD script not found: {hud_file}",
                    "steps": {**steps, "hud": "missing_script"},
                }
            pyw = _resolve_pythonw()
            popen_fn([pyw, str(hud_file), "--hidden"], cwd=ROOT_DIR)
        steps["hud"] = "launched"

        if not _wait_for_ports(
            [DEFAULT_HUD_IPC_PORT, DEFAULT_GATEWAY_PORT],
            hud_timeout,
            check_fn=port_check_fn,
        ):
            return {
                "ok": False,
                "error": f"Jarvis HUD ports {DEFAULT_HUD_IPC_PORT}/{DEFAULT_GATEWAY_PORT} did not open within {hud_timeout}s",
                "steps": {**steps, "hud": "timeout"},
            }
        steps["hud"] = "ports_ready"

    elapsed = round(time.monotonic() - started_at, 2)
    return {"ok": True, "elapsed_sec": elapsed, "steps": steps}


def _http_get_json(url: str, token: str, timeout: float = 32.0) -> dict | None:
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    with _DIRECT.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def _http_post_json(url: str, token: str, payload: dict, timeout: float = 10.0) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with _DIRECT.open(req, timeout=timeout) as resp:
        resp.read()


def _acquire_single_instance_mutex():
    if sys.platform != "win32":
        return None
    try:
        k32 = ctypes.windll.kernel32
        handle = k32.CreateMutexW(None, False, "Local\\JarvisWakeSentinelMutex")
        if not handle:
            return None
        # ERROR_ALREADY_EXISTS = 183
        if k32.GetLastError() == 183:
            k32.CloseHandle(handle)
            return False
        return handle
    except Exception:
        return None


def main() -> int:
    _load_env_map()
    mutex = _acquire_single_instance_mutex()
    if mutex is False:
        return 0

    token = (os.environ.get("JARVIS_MOBILE_TOKEN") or "").strip()
    if not token:
        _append_wake_log("Wake Sentinel 启动失败", "- reason: missing `JARVIS_MOBILE_TOKEN` in `.env`")
        return 1

    cloud_base = _resolve_cloud_base()
    if not cloud_base:
        _append_wake_log("Wake Sentinel skipped", "- Wake Sentinel skipped: cloud base URL not configured")
        return 0
    if urllib.parse.urlsplit(cloud_base).scheme != "https":
        _append_wake_log("Wake Sentinel skipped", "- HTTPS required for token authentication")
        return 1
    host_name = socket.gethostname()
    poll_url = f"{cloud_base}/sentinel/poll?host={urllib.parse.quote(host_name)}"
    ack_url = f"{cloud_base}/sentinel/ack"

    _append_wake_log("Wake Sentinel 启动", f"- host: `{host_name}`\n- ecs: `{cloud_base}`")
    _trim_working_set()

    backoff = 2.0
    while True:
        try:
            data = _http_get_json(poll_url, token, timeout=35.0)
            backoff = 2.0
            cmd = data.get("cmd") if isinstance(data, dict) else None
            if isinstance(cmd, dict):
                cmd_id = str(cmd.get("id") or "")
                action = str(cmd.get("action") or "").strip()
                if action == "wake_full":
                    res = execute_wake_full()
                else:
                    res = {"ok": False, "error": f"unknown action: {action}"}
                _append_wake_log(
                    "Wake Sentinel 执行指令",
                    f"- id: `{cmd_id}`\n- action: `{action}`\n- ok: `{res.get('ok')}`\n- steps: `{json.dumps(res.get('steps', {}), ensure_ascii=False)}`\n- error: `{res.get('error', '')}`",
                )
                try:
                    _http_post_json(ack_url, token, {"id": cmd_id, **res}, timeout=10.0)
                except Exception:
                    pass
                _trim_working_set()
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                _append_wake_log("Wake Sentinel 鉴权失败", "- code: 401 unauthorized; retrying in 60s")
                time.sleep(60.0)
            else:
                time.sleep(backoff)
                backoff = min(30.0, backoff * 1.5)
        except Exception:
            time.sleep(backoff)
            backoff = min(30.0, backoff * 1.5)
            _trim_working_set()


if __name__ == "__main__":
    raise SystemExit(main())
