#!/usr/bin/env python3
"""Butler -> Worker one-way Privilege Diode CLI (`scripts/worker_ctl.py`).

Security invariants:
1. Reads `WORKER_CONTROL_TOKEN` exclusively from environment or `<JARVIS_ROOT>/.env`
   (NEVER reads any file under `<JARVIS_WORKER_ROOT>/*`).
2. Signs every `POST http://127.0.0.1:47293/ctl/<action>` request with HMAC-SHA256
   (`X-Worker-Timestamp`, `X-Worker-Nonce`, `X-Worker-Signature`).
3. Enforces a strict client-side response schema (`validate_worker_ctl_response`):
   ONLY `bool / int / float / strict enum / strict job_id regex` may pass into Butler's
   stdout context. Any unexpected key or free-form string triggers `SchemaViolationError`,
   blocking 100% of reverse Prompt Injection channels!
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import proc as jarvis_proc
from core.paths import find_pythonw_gui  # noqa: E402
from worker.config import CTL_HOST, CTL_PORT, get_worker_home  # noqa: E402
from worker.dlp import build_dlp_hash_payload_from_env_file, save_dlp_hash_payload  # noqa: E402

BUTLER_ENV_FILE = ROOT_DIR / ".env"
DAEMON_SCRIPT = ROOT_DIR / "worker" / "daemon.py"
CREATE_NO_WINDOW = 0x08000000

ALLOWED_STATES = ("running", "paused", "stopped")
SAFE_JOB_ID_RE = re.compile(r"^[PBW]\d{6}-\d{2,4}$")

ALLOWED_STATUS_SCHEMA: dict[str, Any] = {
    "ok": bool,
    "state": ALLOWED_STATES,
    "queued_count": int,
    "running_count": int,
    "awaiting_boss_count": int,
    "today_codex_runs": int,
    "today_neon_runs": int,
    "month_settled_cny": float,
    "month_pending_cny": float,
    "pushed_to_worker_wechat": bool,
}

OPTIONAL_SAFE_FIELDS: dict[str, Any] = {
    "dispatched_job_id": SAFE_JOB_ID_RE,
    "dlp_hash_count": int,
    "cleared_count": int,
    "month_openai_usd": float,
    "month_gemini_usd": float,
}


class SchemaViolationError(ValueError):
    """Raised when Worker response contains untrusted strings or schema-violating fields."""


def _load_butler_control_token(env_path: Path = BUTLER_ENV_FILE) -> str:
    env_tok = os.environ.get("WORKER_CONTROL_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if not env_path.is_file():
        return ""
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "WORKER_CONTROL_TOKEN":
            return v.strip().strip('"').strip("'")
    return ""


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def validate_worker_ctl_response(raw_obj: Any) -> dict[str, Any]:
    """Validate and sanitize a Worker `/ctl/*` JSON object against `ALLOWED_STATUS_SCHEMA`.

    Raises `SchemaViolationError` immediately if ANY unknown key, free-form text, or wrong
    type appears in `raw_obj` (100% reverse Prompt Injection block).
    """
    if not isinstance(raw_obj, dict):
        raise SchemaViolationError(f"Expected JSON object from Worker, got {type(raw_obj).__name__}")

    allowed_all = set(ALLOWED_STATUS_SCHEMA.keys()) | set(OPTIONAL_SAFE_FIELDS.keys())
    unknown_keys = set(raw_obj.keys()) - allowed_all
    if unknown_keys:
        raise SchemaViolationError(f"Blocked unexpected response keys: {sorted(unknown_keys)}")

    missing_keys = set(ALLOWED_STATUS_SCHEMA.keys()) - set(raw_obj.keys())
    if missing_keys:
        raise SchemaViolationError(f"Missing required schema keys: {sorted(missing_keys)}")

    clean: dict[str, Any] = {}
    for key, spec in ALLOWED_STATUS_SCHEMA.items():
        val = raw_obj[key]
        if spec is bool:
            if not isinstance(val, bool):
                raise SchemaViolationError(f"Field {key!r} must be bool, got {type(val).__name__}")
            clean[key] = val
        elif isinstance(spec, tuple):
            if not isinstance(val, str) or val not in spec:
                raise SchemaViolationError(f"Field {key!r} failed enum check")
            clean[key] = val
        elif spec is int:
            if not _is_strict_int(val) or val < 0:
                raise SchemaViolationError(f"Field {key!r} must be non-negative int")
            clean[key] = int(val)
        elif spec is float:
            if not _is_strict_number(val):
                raise SchemaViolationError(f"Field {key!r} must be finite float")
            clean[key] = round(float(val), 2)

    for opt_key, opt_spec in OPTIONAL_SAFE_FIELDS.items():
        if opt_key not in raw_obj:
            continue
        val = raw_obj[opt_key]
        if opt_spec is int:
            if not _is_strict_int(val) or val < 0:
                raise SchemaViolationError(f"Optional field {opt_key!r} must be non-negative int")
            clean[opt_key] = int(val)
        elif opt_spec is float:
            if not _is_strict_number(val) or float(val) < 0.0:
                raise SchemaViolationError(f"Optional field {opt_key!r} must be non-negative finite float")
            clean[opt_key] = round(float(val), 4)
        elif isinstance(opt_spec, re.Pattern):
            if not isinstance(val, str) or not opt_spec.fullmatch(val):
                raise SchemaViolationError(f"Optional field {opt_key!r} failed strict ID regex")
            clean[opt_key] = val

    return clean


def sign_ctl_request(token: str, raw_body: bytes, *, ts: int | None = None, nonce: str | None = None) -> dict[str, str]:
    eff_ts = int(ts if ts is not None else time.time())
    eff_nonce = nonce or secrets.token_hex(16)
    body_str = raw_body.decode("utf-8")
    sig = hmac.new(
        token.encode("utf-8"),
        f"{eff_ts}.{eff_nonce}.{body_str}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "Content-Type": "application/json; charset=utf-8",
        "X-Worker-Timestamp": str(eff_ts),
        "X-Worker-Nonce": eff_nonce,
        "X-Worker-Signature": sig,
    }


def call_worker_ctl(
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    host: str = CTL_HOST,
    port: int | None = None,
    token: str | None = None,
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    eff_port = int(port if port is not None else int(os.environ.get("WORKER_CTL_PORT", str(CTL_PORT))))
    eff_token = (token if token is not None else _load_butler_control_token()).strip()
    if not eff_token:
        raise RuntimeError("Missing WORKER_CONTROL_TOKEN in <JARVIS_ROOT>/.env or environment")

    body_bytes = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    headers = sign_ctl_request(eff_token, body_bytes)
    url = f"http://{host}:{eff_port}/ctl/{action}"
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_resp = resp.read(65536).decode("utf-8", errors="strict")
    except urllib.error.HTTPError as he:
        raw_err = he.read(65536).decode("utf-8", errors="replace")
        try:
            parsed_err = json.loads(raw_err)
            return validate_worker_ctl_response(parsed_err)
        except Exception as exc:
            raise RuntimeError(f"Worker /ctl/{action} HTTP {he.code}") from exc
    except urllib.error.URLError as ue:
        if action == "status":
            return _offline_status_payload(ok=False)
        raise ConnectionError("Jarvis-Worker daemon is offline on 127.0.0.1") from ue

    parsed = json.loads(raw_resp)
    return validate_worker_ctl_response(parsed)


def _resolve_ctl_port(port: int | None = None) -> int:
    return int(port if port is not None else int(os.environ.get("WORKER_CTL_PORT", str(CTL_PORT))))


def _offline_status_payload(*, ok: bool) -> dict[str, Any]:
    return validate_worker_ctl_response(
        {
            "ok": bool(ok),
            "state": "stopped",
            "queued_count": 0,
            "running_count": 0,
            "awaiting_boss_count": 0,
            "today_codex_runs": 0,
            "today_neon_runs": 0,
            "month_settled_cny": 0.0,
            "month_pending_cny": 0.0,
            "month_openai_usd": 0.0,
            "month_gemini_usd": 0.0,
            "pushed_to_worker_wechat": False,
        }
    )


def _is_port_open(host: str, port: int, timeout_sec: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_sec):
            return True
    except OSError:
        return False


def _wait_port_closed(host: str, port: int, timeout_sec: float = 4.0) -> bool:
    deadline = time.monotonic() + max(0.2, timeout_sec)
    while time.monotonic() < deadline:
        if not _is_port_open(host, port, timeout_sec=0.25):
            time.sleep(0.15)  # allow SingleInstanceMutex finally-block release
            return True
        time.sleep(0.2)
    return not _is_port_open(host, port, timeout_sec=0.25)


def start_worker_daemon(
    *,
    host: str = CTL_HOST,
    port: int | None = None,
    token: str | None = None,
    wait_timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """Ensure Jarvis-Worker daemon is running; spawn detached via WMI Win32_Process.Create if stopped."""
    eff_port = _resolve_ctl_port(port)
    cur = call_worker_ctl("status", {}, host=host, port=eff_port, token=token, timeout_sec=2.5)
    if cur.get("ok") and cur.get("state") == "running":
        return validate_worker_ctl_response(cur)
    if cur.get("ok") and cur.get("state") == "paused":
        return call_worker_ctl("resume", {}, host=host, port=eff_port, token=token, timeout_sec=5.0)

    port_arg = f" --port {eff_port}" if eff_port != CTL_PORT else ""
    cmd_line = f'"{find_pythonw_gui()}" "{DAEMON_SCRIPT}"{port_arg}'.replace("'", "''")
    cwd_str = str(ROOT_DIR).replace("'", "''")
    # WMI does not inherit PowerShell's startup flags and rejects CREATE_NO_WINDOW
    # on some hosts. Keep the GUI interpreter and explicitly hide the WMI launch.
    ps_cmd = (
        "$si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly "
        "-Property @{ShowWindow=[uint16]0} -ErrorAction Stop; "
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        f"-Arguments @{{ CommandLine = '{cmd_line}'; CurrentDirectory = '{cwd_str}'; ProcessStartupInformation = $si }}; "
        "if ($null -eq $r -or $r.ReturnValue -ne 0) { exit 1 }"
    )
    proc = jarvis_proc.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_cmd],
        capture_output=True,
        timeout=10.0,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if proc.returncode != 0:
        return _offline_status_payload(ok=False)

    deadline = time.monotonic() + max(1.0, float(wait_timeout_sec))
    last_st = _offline_status_payload(ok=False)
    while time.monotonic() < deadline:
        time.sleep(0.4)
        st = call_worker_ctl("status", {}, host=host, port=eff_port, token=token, timeout_sec=2.0)
        last_st = st
        if st.get("ok") and st.get("state") == "running":
            return validate_worker_ctl_response(st)

    return validate_worker_ctl_response({**last_st, "ok": False})


def stop_worker_daemon(
    *,
    host: str = CTL_HOST,
    port: int | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Gracefully stop Worker daemon via `/ctl/stop` and wait for port/mutex release."""
    eff_port = _resolve_ctl_port(port)
    try:
        res = call_worker_ctl("stop", {}, host=host, port=eff_port, token=token, timeout_sec=5.0)
    except ConnectionError:
        return _offline_status_payload(ok=True)
    _wait_port_closed(host, eff_port, timeout_sec=4.0)
    return validate_worker_ctl_response({**res, "ok": True, "state": "stopped"})


def kill_worker_daemon(
    *,
    host: str = CTL_HOST,
    port: int | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Polite `/ctl/stop` (2s) followed by psutil force termination of `worker/daemon.py` and `jw-ssh@` tunnels."""
    import psutil

    eff_port = _resolve_ctl_port(port)
    last_metrics: dict[str, Any] | None = None
    try:
        last_metrics = call_worker_ctl("stop", {}, host=host, port=eff_port, token=token, timeout_sec=2.0)
        time.sleep(0.3)
    except Exception:
        pass

    protected_pids: set[int] = {os.getpid()}
    try:
        for anc in psutil.Process(os.getpid()).parents():
            protected_pids.add(anc.pid)
    except psutil.Error:
        pass

    targets: dict[int, psutil.Process] = {}
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            pid = int(proc.info["pid"])
            if pid in protected_pids:
                continue
            cmdline = proc.info.get("cmdline") or []
            if not cmdline:
                continue
            cmd_low = " ".join(str(x) for x in cmdline).lower()
            is_daemon = (
                "worker\\daemon.py" in cmd_low
                or "worker/daemon.py" in cmd_low
                or "worker.daemon" in cmd_low
            )
            is_tunnel = "jw-ssh@" in cmd_low
            if is_daemon or is_tunnel:
                targets[pid] = proc
                if is_daemon:
                    for child in proc.children(recursive=True):
                        if child.pid not in protected_pids:
                            targets[child.pid] = child
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    if targets:
        proc_list = list(targets.values())
        for p in proc_list:
            try:
                p.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        _gone, alive = psutil.wait_procs(proc_list, timeout=2.5)
        for p in alive:
            try:
                p.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if alive:
            psutil.wait_procs(alive, timeout=1.5)

    _wait_port_closed(host, eff_port, timeout_sec=2.5)
    if last_metrics is not None:
        base = {k: last_metrics[k] for k in ALLOWED_STATUS_SCHEMA if k in last_metrics}
        for opt_float in ("month_openai_usd", "month_gemini_usd"):
            if opt_float in last_metrics:
                base[opt_float] = last_metrics[opt_float]
        base.update({"ok": True, "state": "stopped", "running_count": 0})
        return validate_worker_ctl_response(base)
    return _offline_status_payload(ok=True)


def restart_worker_daemon(
    *,
    host: str = CTL_HOST,
    port: int | None = None,
    token: str | None = None,
    wait_timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """Force-clean any existing Worker daemon/tunnel and start a fresh detached instance."""
    kill_worker_daemon(host=host, port=port, token=token)
    return start_worker_daemon(host=host, port=port, token=token, wait_timeout_sec=wait_timeout_sec)


def sync_dlp_hashes_one_way(
    env_path: Path = BUTLER_ENV_FILE,
    *,
    host: str = CTL_HOST,
    port: int | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Extract salted 12-char BLAKE2b digests from Butler `.env` and push/write one-way to Worker."""
    dlp_payload = build_dlp_hash_payload_from_env_file(env_path)
    hash_count = int(dlp_payload.get("hash_count") or 0)
    try:
        return call_worker_ctl("sync-dlp-hashes", {"dlp_payload": dlp_payload}, host=host, port=port, token=token)
    except (ConnectionError, RuntimeError):
        # Daemon offline or token not yet provisioned -> write irreversible digest manifest directly (write-only!)
        save_dlp_hash_payload(dlp_payload, get_worker_home() / "state" / "dlp_hashes.json")
        return validate_worker_ctl_response(
            {
                "ok": True,
                "state": "stopped",
                "queued_count": 0,
                "running_count": 0,
                "awaiting_boss_count": 0,
                "today_codex_runs": 0,
                "today_neon_runs": 0,
                "month_settled_cny": 0.0,
                "month_pending_cny": 0.0,
                "pushed_to_worker_wechat": False,
                "dlp_hash_count": hash_count,
            }
        )


SAFE_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


def _pipeline_kind(value: str) -> str:
    if not SAFE_KIND_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a 2–41 character lowercase pipeline name")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Jarvis-Worker One-Way Privilege Diode CLI")
    p.add_argument("--port", type=int, default=None, help="Override control port (default 47293)")
    sub = p.add_subparsers(dest="action", required=True)

    sub.add_parser("status", help="Query strictly sanitized numeric Worker metrics")
    sub.add_parser("start", help="Start Worker daemon via detached WMI process and wait until running")
    sub.add_parser("stop", help="Gracefully stop Worker daemon")
    sub.add_parser("restart", help="Force-clean and restart Worker daemon")
    sub.add_parser("kill", help="Force-kill deadlocked Worker daemon and SSH tunnel processes")
    sub.add_parser("pause", help="Pause Worker job execution")
    sub.add_parser("resume", help="Resume Worker job execution")
    sub.add_parser("clear-queue", help="Clear queued Worker jobs")
    sub.add_parser("push-ledger", help="Trigger Worker to push LEDGER directly to Worker WeChat")

    p_disp = sub.add_parser("dispatch", help="Dispatch a new job to Worker")
    p_disp.add_argument("--kind", type=_pipeline_kind, required=True, help="Installed pipeline name")
    p_disp.add_argument("--file", action="append", default=[], help="Pipeline input file (repeatable)")
    p_disp.add_argument("--url", default="", help="Input URL for the pipeline")
    p_disp.add_argument("--title", default="", help="Optional short title")
    p_disp.add_argument("--instructions", default="", help="Additional instructions")
    p_disp.add_argument("--prio", type=int, default=3)

    p_quota = sub.add_parser("set-quota", help="Update Worker daily/hourly model quotas")
    p_quota.add_argument("--codex", type=int, default=None, help="Daily Codex cap")
    p_quota.add_argument("--neon", type=int, default=None, help="Daily Neon cap")
    p_quota.add_argument("--hourly-codex", type=int, default=None, help="Hourly Codex cap")
    p_quota.add_argument("--hourly-neon", type=int, default=None, help="Hourly Neon cap")

    p_app = sub.add_parser("approve", help="Approve a job awaiting Boss decision")
    p_app.add_argument("job_id", help="Job ID (e.g. B261126-01)")
    p_app.add_argument("--note", default="", help="Optional approval note/quote")

    p_rej = sub.add_parser("reject", help="Reject a job and optionally record a PLAYBOOK rule")
    p_rej.add_argument("job_id", help="Job ID (e.g. B261126-01)")
    p_rej.add_argument("--reason", default="", help="Rejection reason (recorded into PLAYBOOK)")

    p_dlp = sub.add_parser("sync-dlp-hashes", help="Sync salted 12-char BLAKE2b hashes from Butler .env")
    p_dlp.add_argument("--env-file", default=str(BUTLER_ENV_FILE), help="Path to Butler .env")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    act = args.action

    if act == "start":
        res = start_worker_daemon(port=args.port)
    elif act == "stop":
        res = stop_worker_daemon(port=args.port)
    elif act == "kill":
        res = kill_worker_daemon(port=args.port)
    elif act == "restart":
        res = restart_worker_daemon(port=args.port)
    elif act == "sync-dlp-hashes":
        res = sync_dlp_hashes_one_way(Path(args.env_file), port=args.port)
    elif act == "dispatch":
        pl: dict[str, Any] = {
            "title": args.title or (Path(args.file[0]).name if args.file else args.url or args.kind),
            "input_files": [str(Path(f).resolve()) for f in args.file],
            "url": args.url,
            "instructions": args.instructions,
            "interactive": True,
        }
        res = call_worker_ctl("dispatch", {"kind": args.kind, "prio": args.prio, "payload": pl}, port=args.port)
    elif act == "set-quota":
        q_pl = {
            k: v
            for k, v in {
                "codex": args.codex,
                "neon": args.neon,
                "hourly_codex": args.hourly_codex,
                "hourly_neon": args.hourly_neon,
            }.items()
            if v is not None
        }
        res = call_worker_ctl("set-quota", q_pl, port=args.port)
    elif act == "approve":
        res = call_worker_ctl("approve", {"job_id": args.job_id, "note": args.note}, port=args.port)
    elif act == "reject":
        res = call_worker_ctl("reject", {"job_id": args.job_id, "reason": args.reason}, port=args.port)
    else:
        res = call_worker_ctl(act, {}, port=args.port)

    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
