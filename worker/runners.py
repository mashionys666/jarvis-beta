"""QuotaGovernor, cross-process `~/.codex/auth.json` exclusive refresh sync,
AppContainer-sandboxed Codex runner, and pure-stdlib DeepSeek JSON/text runner.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.orchestra import OrchestraEngine
from core.watergate import ApiWatergate
from worker.config import (
    AGENT_WORKSPACE_DIR,
    BUTLER_ACTIVE_COOLDOWN_SEC,
    BUTLER_BLACKBOX_DIR,
    BUTLER_MOBILE_PORT,
    DEFAULT_DAILY_CODEX_CAP,
    DEFAULT_DAILY_NEON_CAP,
    DEFAULT_HOURLY_CODEX_CAP,
    DEFAULT_HOURLY_NEON_CAP,
    JARVIS_ROOT,
    NODE_EXE,
    QuotaDiodeViolationError,
    assert_model_allowed,
    get_sandbox_root,
    get_worker_home,
    load_worker_env,
)
from worker.db import WorkerDB, append_worker_blackbox
from worker.dlp import scan_text_for_leaks
from worker.win_sandbox import run_in_appcontainer

if TYPE_CHECKING:
    from worker.policy import WorkerSandboxPolicy


class QuotaExceededError(RuntimeError):
    """Raised when hourly or daily Worker model quota is exhausted."""


class RunnerTextResult(str):
    """String subclass that also exposes `.ok`, `.text`, `.data`, and `.model` for pipeline adapters."""

    ok: bool
    text: str
    data: dict[str, Any] | None
    model: str

    def __new__(
        cls,
        value: str,
        *,
        ok: bool = True,
        data: dict[str, Any] | None = None,
        model: str = "",
    ) -> "RunnerTextResult":
        obj = super().__new__(cls, value)
        obj.ok = ok
        obj.text = value
        obj.data = data
        obj.model = model
        return obj


class RunnerJsonResult(dict):  # type: ignore[type-arg]
    """Dict subclass that also exposes `.ok`, `.data`, `.text`, and `.model` for pipeline adapters."""

    ok: bool
    text: str
    data: dict[str, Any]
    model: str

    def __init__(
        self,
        mapping: dict[str, Any],
        *,
        ok: bool = True,
        text: str = "",
        model: str = "",
    ) -> None:
        super().__init__(mapping)
        self.ok = ok
        self.data = dict(mapping)
        self.text = text or json.dumps(mapping, ensure_ascii=False)
        self.model = model


_CODEX_THREAD_LOCK = threading.Lock()
_ORCHESTRA_LOCK = threading.Lock()
_ORCHESTRA_SINGLETON: tuple[Path, OrchestraEngine, "WorkerSandboxPolicy"] | None = None
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)

# OAuth rolling-quota cooldown guard (avoids wasting 1 failed OAuth spawn per job while 5x cap resets)
_OAUTH_COOLDOWN_SEC = 1800.0
_OAUTH_COOLDOWN_LOCK = threading.Lock()
_oauth_cooldown_until: float = 0.0
_OAUTH_QUOTA_OR_AUTH_RE = re.compile(
    r"(?:usage[\s_-]*limit|rate[\s_-]*limit|\b429\b|quota|too\s+many\s+requests|"
    r"try\s+again\s+(?:later|in)|token\s+expired|invalid_grant|refresh_token|"
    r"authentication\s+(?:required|failed)|not\s+logged\s+in|login\s+required|"
    r"unauthorized|\b401\b|missing\s+auth)",
    re.IGNORECASE,
)


def is_codex_oauth_exhausted_error(detail: str) -> bool:
    """Return True when Codex OAuth output/stderr indicates rolling quota exhaustion, 429, or expired auth."""
    return bool(detail and _OAUTH_QUOTA_OR_AUTH_RE.search(detail))


def get_codex_oauth_cooldown_remaining(now_mono: float | None = None) -> float:
    now = time.monotonic() if now_mono is None else float(now_mono)
    with _OAUTH_COOLDOWN_LOCK:
        return max(0.0, _oauth_cooldown_until - now)


def _mark_codex_oauth_cooldown(duration_sec: float = _OAUTH_COOLDOWN_SEC) -> float:
    global _oauth_cooldown_until
    until = time.monotonic() + max(0.0, float(duration_sec))
    with _OAUTH_COOLDOWN_LOCK:
        _oauth_cooldown_until = max(_oauth_cooldown_until, until)
        return _oauth_cooldown_until


def reset_codex_oauth_cooldown() -> None:
    global _oauth_cooldown_until
    with _OAUTH_COOLDOWN_LOCK:
        _oauth_cooldown_until = 0.0


def get_worker_orchestra(
    *,
    db: WorkerDB | None = None,
    refresh: bool = False,
) -> tuple[OrchestraEngine, "WorkerSandboxPolicy"]:
    """Return shared `(OrchestraEngine, WorkerSandboxPolicy)` bound to current Worker DB."""
    global _ORCHESTRA_SINGLETON
    from worker.policy import WorkerSandboxPolicy

    target_db_path = (db.db_path if db is not None else (get_worker_home() / "state" / "worker.db")).resolve()
    with _ORCHESTRA_LOCK:
        if (
            not refresh
            and db is None
            and _ORCHESTRA_SINGLETON is not None
            and _ORCHESTRA_SINGLETON[0] == target_db_path
        ):
            return _ORCHESTRA_SINGLETON[1], _ORCHESTRA_SINGLETON[2]

        policy = WorkerSandboxPolicy(db=db, db_path=target_db_path)
        engine = OrchestraEngine(default_policy=policy)
        if db is None:
            _ORCHESTRA_SINGLETON = (target_db_path, engine, policy)
        return engine, policy


def classify_model_family(model: str) -> str:
    validated = assert_model_allowed(model)
    low = validated.lower()
    if low.startswith(("gpt-", "o1", "o3", "o4", "codex-")):
        return "codex"
    if low.startswith(("gemini ", "gemini-", "models/gemini-")):
        return "neon"
    if low.startswith("deepseek-"):
        return "deepseek"
    raise QuotaDiodeViolationError(f"Unclassified model blocked by diode: {model!r}")


class QuotaGovernor:
    """Enforces hourly/daily Codex & Neon caps and yields politely when Butler is active."""

    def __init__(
        self,
        db: WorkerDB | None = None,
        *,
        hourly_codex_cap: int | None = None,
        hourly_neon_cap: int | None = None,
        daily_codex_cap: int | None = None,
        daily_neon_cap: int | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.db = db or WorkerDB()
        self.config_path = config_path or (self.db.state_dir / "quota_config.json")
        saved = self._load_saved()
        self.hourly_codex_cap = int(hourly_codex_cap if hourly_codex_cap is not None else saved.get("hourly_codex_cap", DEFAULT_HOURLY_CODEX_CAP))
        self.hourly_neon_cap = int(hourly_neon_cap if hourly_neon_cap is not None else saved.get("hourly_neon_cap", DEFAULT_HOURLY_NEON_CAP))
        self.daily_codex_cap = int(daily_codex_cap if daily_codex_cap is not None else saved.get("daily_codex_cap", DEFAULT_DAILY_CODEX_CAP))
        self.daily_neon_cap = int(daily_neon_cap if daily_neon_cap is not None else saved.get("daily_neon_cap", DEFAULT_DAILY_NEON_CAP))

    def _load_saved(self) -> dict[str, int]:
        if not self.config_path.is_file():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            return {k: int(v) for k, v in data.items() if isinstance(v, (int, float))} if isinstance(data, dict) else {}
        except Exception:
            return {}

    def set_caps(
        self,
        *,
        daily_codex: int | None = None,
        daily_neon: int | None = None,
        hourly_codex: int | None = None,
        hourly_neon: int | None = None,
    ) -> dict[str, int]:
        if daily_codex is not None:
            self.daily_codex_cap = max(0, int(daily_codex))
        if daily_neon is not None:
            self.daily_neon_cap = max(0, int(daily_neon))
        if hourly_codex is not None:
            self.hourly_codex_cap = max(0, int(hourly_codex))
        if hourly_neon is not None:
            self.hourly_neon_cap = max(0, int(hourly_neon))

        payload = {
            "hourly_codex_cap": self.hourly_codex_cap,
            "hourly_neon_cap": self.hourly_neon_cap,
            "daily_codex_cap": self.daily_codex_cap,
            "daily_neon_cap": self.daily_neon_cap,
        }
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_name(f".{self.config_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)
        return payload

    @staticmethod
    def is_butler_active(
        cooldown_sec: float = BUTLER_ACTIVE_COOLDOWN_SEC,
        *,
        butler_blackbox_dir: Path | None = None,
        now_ts: float | None = None,
    ) -> tuple[bool, str]:
        """Check whether main Butler J.A.R.V.I.S. had interaction within the last 90 seconds
        or Desktop HUD / Mobile Gateway reports active busy state."""
        now = float(now_ts if now_ts is not None else time.time())
        bb_dir = butler_blackbox_dir or BUTLER_BLACKBOX_DIR
        today_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        today_bb = bb_dir / f"{today_str}.md"
        if today_bb.is_file():
            try:
                age = now - today_bb.stat().st_mtime
                if 0 <= age < cooldown_sec:
                    return True, f"butler_blackbox_active({age:.0f}s<{cooldown_sec:.0f}s)"
            except OSError:
                pass

        # Check HUD recent interaction state file without waking HUD window
        eq_state = JARVIS_ROOT / "app" / ".eq_state.json"
        if eq_state.is_file():
            try:
                age_eq = now - eq_state.stat().st_mtime
                if 0 <= age_eq < min(45.0, cooldown_sec):
                    return True, f"butler_hud_recent({age_eq:.0f}s)"
            except OSError:
                pass

        # Optional non-intrusive probe to MobileGateway /health if listening
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{BUTLER_MOBILE_PORT}/health", method="GET")
            with urllib.request.urlopen(req, timeout=0.25) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and data.get("busy") is True:
                    return True, "butler_mobile_gateway_busy"
        except Exception:
            pass

        return False, "idle"

    def wait_if_butler_active(
        self,
        *,
        cooldown_sec: float = BUTLER_ACTIVE_COOLDOWN_SEC,
        max_wait_sec: float = 180.0,
        poll_sec: float = 5.0,
        stop_event: threading.Event | None = None,
    ) -> float:
        """Politely suspend Worker inference while Boss is actively using main Butler."""
        waited = 0.0
        logged = False
        while waited < max_wait_sec:
            active, reason = self.is_butler_active(cooldown_sec=cooldown_sec)
            if not active:
                break
            if not logged:
                append_worker_blackbox("QuotaGovernor 礼貌退避", f"- reason: {reason}\n- max_wait_sec: {max_wait_sec}")
                logged = True
            step = min(poll_sec, max_wait_sec - waited)
            if stop_event is not None:
                if stop_event.wait(timeout=step):
                    break
            else:
                time.sleep(step)
            waited += step
        return round(waited, 2)

    def check_and_consume(
        self,
        model: str,
        *,
        job_id: str = "_adhoc",
        wait_for_butler: bool = True,
        est_usd: float = 0.0,
        bypass_caps: bool = False,
    ) -> str:
        """Enforce Zero-Claude Diode + hourly/daily caps + polite Butler backoff, then record usage."""
        family = classify_model_family(model)
        now = time.time()
        dt = datetime.fromtimestamp(now)
        day_start = datetime(dt.year, dt.month, dt.day).timestamp()
        hour_ago = now - 3600.0

        if not bypass_caps:
            if family == "codex":
                h_used = self.db.count_recent_model_runs("codex", hour_ago)
                d_used = self.db.count_recent_model_runs("codex", day_start)
                if h_used >= self.hourly_codex_cap:
                    raise QuotaExceededError(f"Codex hourly cap reached ({h_used}/{self.hourly_codex_cap})")
                if d_used >= self.daily_codex_cap:
                    raise QuotaExceededError(f"Codex daily cap reached ({d_used}/{self.daily_codex_cap})")
            elif family == "neon":
                h_used = self.db.count_recent_model_runs("neon", hour_ago)
                d_used = self.db.count_recent_model_runs("neon", day_start)
                if h_used >= self.hourly_neon_cap:
                    raise QuotaExceededError(f"Neon hourly cap reached ({h_used}/{self.hourly_neon_cap})")
                if d_used >= self.daily_neon_cap:
                    raise QuotaExceededError(f"Neon daily cap reached ({d_used}/{self.daily_neon_cap})")

        if wait_for_butler and family in ("codex", "neon"):
            self.wait_if_butler_active()

        self.db.record_model_call(job_id=job_id, model=model, family=family, est_usd=est_usd)
        return family


# -------------------- Cross-Process `~/.codex/auth.json` Lock & Atomic Sync --------------------


@contextlib.contextmanager
def codex_auth_sync_guard(
    host_auth_path: Path | None = None,
    sandbox_codex_home: Path | None = None,
    lock_timeout_sec: float = 60.0,
):
    """Acquire exclusive `msvcrt.locking` lock on `~/.codex/.jarvis_auth.lock`, stage `auth.json`
    into `<JARVIS_SANDBOX_ROOT>\\codex_home\\auth.json`, and atomically write back if refreshed."""
    host_auth = host_auth_path or (Path.home() / ".codex" / "auth.json")
    sb_home = sandbox_codex_home or (get_sandbox_root() / "codex_home")
    sb_home.mkdir(parents=True, exist_ok=True)
    sb_auth = sb_home / "auth.json"

    lock_dir = host_auth.parent
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / ".jarvis_auth.lock"

    with _CODEX_THREAD_LOCK:
        fh = lock_file.open("a+b")
        locked = False
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if lock_file.stat().st_size == 0:
                    fh.write(b"0")
                    fh.flush()
                deadline = time.monotonic() + lock_timeout_sec
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out waiting for Codex auth lock: {lock_file}")
                        time.sleep(0.1)

            before_bytes = host_auth.read_bytes() if host_auth.is_file() else b""
            before_sha = hashlib.sha256(before_bytes).hexdigest() if before_bytes else ""
            before_refresh = ""
            if before_bytes:
                try:
                    before_refresh = str(json.loads(before_bytes.decode("utf-8")).get("last_refresh") or "")
                except Exception:
                    before_refresh = ""
                tmp_sb = sb_home / f".auth.{os.getpid()}.tmp"
                tmp_sb.write_bytes(before_bytes)
                os.replace(tmp_sb, sb_auth)

            try:
                yield sb_home
            finally:
                # Compare sandbox auth.json for OAuth refresh token rotation and write back atomically
                if sb_auth.is_file():
                    try:
                        after_bytes = sb_auth.read_bytes()
                        after_sha = hashlib.sha256(after_bytes).hexdigest()
                        if after_bytes and after_sha != before_sha:
                            parsed = json.loads(after_bytes.decode("utf-8"))
                            if isinstance(parsed, dict) and ("tokens" in parsed or "OPENAI_API_KEY" in parsed):
                                after_refresh = str(parsed.get("last_refresh") or "")
                                if after_refresh != before_refresh or not before_bytes:
                                    tmp_host = host_auth.with_name(f".auth.json.{os.getpid()}.tmp")
                                    tmp_host.write_bytes(after_bytes)
                                    os.replace(tmp_host, host_auth)
                                    append_worker_blackbox(
                                        "Codex auth.json 刷新回写",
                                        f"- before_refresh: `{before_refresh}`\n- after_refresh: `{after_refresh}`",
                                    )
                    except Exception as exc:
                        append_worker_blackbox("Codex auth.json 回写校验跳过", f"- error: {type(exc).__name__}: {exc}")
                    finally:
                        # Remove staged token from sandbox once turn completes
                        sb_auth.unlink(missing_ok=True)
        finally:
            if locked and os.name == "nt":
                import msvcrt

                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            fh.close()


def _resolve_worker_codex_cmd() -> list[str]:
    wh = get_worker_home()
    # Prefer direct native Rust binary `codex.exe` inside isolated Worker tools tree:
    # avoids Node's `realpathSync` lstat on drive root `D:\` inside AppContainer and saves 1 process.
    native_candidates = [
        wh
        / "tools"
        / "codex"
        / "node_modules"
        / "@openai"
        / "codex-win32-x64"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "bin"
        / "codex.exe",
        wh
        / "tools"
        / "codex"
        / "node_modules"
        / "@openai"
        / "codex"
        / "node_modules"
        / "@openai"
        / "codex-win32-x64"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "bin"
        / "codex.exe",
    ]
    for exe in native_candidates:
        if exe.is_file():
            return [str(exe)]

    js_candidates = [
        wh / "tools" / "codex" / "bin" / "codex.js",
        wh / "tools" / "codex" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js",
    ]
    for cjs in js_candidates:
        if cjs.is_file() and NODE_EXE.is_file():
            return [str(NODE_EXE), str(cjs)]
    raise FileNotFoundError(
        f"Isolated Codex installation not found under {wh / 'tools' / 'codex'} (never falls back to host %APPDATA%)"
    )


def run_codex_sandboxed(
    prompt: str = "",
    *,
    user_prompt: str = "",
    model: str = "gpt-6.2-sol",
    job_id: str = "_adhoc",
    work_dir: Path | None = None,
    writable: bool = True,
    extra_read_dirs: list[Path] | None = None,
    effort: str = "medium",
    output_schema: dict[str, Any] | Path | None = None,
    output_schema_path: Path | None = None,
    timeout_sec: float = 240.0,
    wait_for_butler: bool = True,
    allow_paid_api: bool = False,
    include_charter: bool = True,
    skip_quota_cap: bool = False,
    db: WorkerDB | None = None,
    governor: QuotaGovernor | None = None,
    watergate: ApiWatergate | None = None,
) -> RunnerTextResult:
    """Execute Codex inside Win32 AppContainer (`internetClient`, Loopback blocked).

    Priority strictly enforces OAuth-First + Commercial-Only API Watergate Lock:
    1. Attempt 1 runs 100% via `codex_auth_sync_guard()` (5x Codex OAuth rolling subscription
       quota + polite Butler backoff) spending $0.0000 of API credit.
    2. Non-commercial/bounty tasks (`allow_paid_api=False` or `B*` job_id) are PHYSICALLY
       FORBIDDEN from checking out any USD API standby key ($0.00 guaranteed).
    3. ONLY commercial paid verification tasks (`allow_paid_api=True`) may failover to
       `watergate` under strict per-order ($0.05) and daily ($1.00) caps.
    """
    validated_model = assert_model_allowed(model)
    if not validated_model.lower().startswith(("gpt-", "o1", "o3", "o4", "codex-")):
        raise QuotaDiodeViolationError(
            f"run_codex_sandboxed only accepts OpenAI/GPT Codex models, got {model!r}"
        )

    load_worker_env()
    jid_clean = str(job_id or "").strip()
    can_use_paid_api = bool(
        allow_paid_api
        and not jid_clean.upper().startswith("B")
        and "bounty" not in jid_clean.lower()
    )
    eff_watergate = watergate if watergate is not None else get_worker_orchestra(db=db)[1].watergate
    in_cooldown = get_codex_oauth_cooldown_remaining() > 0.0
    cooldown_api_key: str | None = None
    if can_use_paid_api and in_cooldown and eff_watergate is not None:
        try:
            cooldown_api_key = eff_watergate.checkout_api_key_for_cli(
                "openai", prefer_bounty=False, allow_paid_api=True
            )
        except TypeError:
            cooldown_api_key = eff_watergate.checkout_api_key_for_cli("openai", prefer_bounty=False)
    use_api_directly = bool(cooldown_api_key)
    eff_wait_for_butler = False if use_api_directly else wait_for_butler

    eff_prompt = prompt or user_prompt
    gov = governor or QuotaGovernor(db=db)
    gov.check_and_consume(
        validated_model,
        job_id=job_id,
        wait_for_butler=eff_wait_for_butler,
        bypass_caps=skip_quota_cap,
    )

    base_cmd = _resolve_worker_codex_cmd()
    sb_jobs = get_sandbox_root() / "jobs"
    sb_jobs.mkdir(parents=True, exist_ok=True)

    read_dirs = list(extra_read_dirs or [])
    if work_dir is not None and not writable:
        # Kernel-enforced read-only mount on target repo_dir while scratch dir holds temp outputs
        owns_work_dir = True
        eff_work_dir = Path(tempfile.mkdtemp(prefix=f"codex_ro_{job_id}_", dir=str(sb_jobs)))
        codex_cwd = Path(work_dir).resolve()
        if codex_cwd not in read_dirs:
            read_dirs.append(codex_cwd)
    else:
        owns_work_dir = work_dir is None
        eff_work_dir = (
            Path(work_dir)
            if work_dir is not None
            else Path(tempfile.mkdtemp(prefix=f"codex_{job_id}_", dir=str(sb_jobs)))
        )
        eff_work_dir.mkdir(parents=True, exist_ok=True)
        codex_cwd = eff_work_dir.resolve()

    # Inject worker charter prefix if present (disabled for Boss interactive alter-ego chat)
    charter_prefix = ""
    if include_charter:
        charter_file = get_worker_home() / "agent_workspace" / "AGENTS.md"
        if not charter_file.is_file() and (AGENT_WORKSPACE_DIR / "AGENTS.md").is_file():
            charter_file = AGENT_WORKSPACE_DIR / "AGENTS.md"
        if charter_file.is_file():
            charter_prefix = charter_file.read_text(encoding="utf-8", errors="replace").strip() + "\n\n---\n\n"

    full_prompt = f"{charter_prefix}{eff_prompt}".encode("utf-8")
    out_msg_file = eff_work_dir / "_codex_last_msg.txt"

    resolved_schema_path: Path | None = None
    temp_schema_file: Path | None = None
    if isinstance(output_schema, dict):
        temp_schema_file = eff_work_dir / "_codex_schema.json"
        temp_schema_file.write_text(json.dumps(output_schema, ensure_ascii=False), encoding="utf-8")
        resolved_schema_path = temp_schema_file
    elif isinstance(output_schema, Path) and output_schema.is_file():
        resolved_schema_path = output_schema
    elif output_schema_path is not None and output_schema_path.is_file():
        resolved_schema_path = output_schema_path

    if resolved_schema_path is not None and resolved_schema_path.parent != eff_work_dir:
        if resolved_schema_path.parent not in read_dirs:
            read_dirs.append(resolved_schema_path.parent)

    def _build_codex_cmd() -> list[str]:
        built = [
            *base_cmd,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--dangerously-bypass-approvals-and-sandbox",  # Outer Win32 AppContainer enforces kernel isolation
            "--color",
            "never",
            "-m",
            validated_model,
            "-c",
            f'model_reasoning_effort="{effort}"',
            "-C",
            str(codex_cwd),
            "-o",
            str(out_msg_file),
        ]
        if resolved_schema_path is not None:
            built.extend(["--output-schema", str(resolved_schema_path.resolve())])
        built.append("-")
        return built

    api_codex_home: Path | None = None
    used_api_key = False

    def _run_with_api_key(active_key: str):
        nonlocal api_codex_home, used_api_key
        used_api_key = True
        out_msg_file.unlink(missing_ok=True)
        api_codex_home = eff_work_dir / "_codex_api_home"
        api_codex_home.mkdir(parents=True, exist_ok=True)
        return run_in_appcontainer(
            _build_codex_cmd(),
            job_id=job_id,
            work_dir=eff_work_dir,
            allow_network=True,
            extra_read_dirs=read_dirs,
            extra_write_dirs=[api_codex_home],
            env={
                "CODEX_HOME": str(api_codex_home),
                "CODEX_MANAGED_BY_NPM": "1",
                "CODEX_MANAGED_PACKAGE_ROOT": str(get_worker_home() / "tools" / "codex"),
                "OPENAI_API_KEY": active_key,
            },
            input_bytes=full_prompt,
            timeout_sec=timeout_sec,
        )

    try:
        if use_api_directly and cooldown_api_key:
            res = _run_with_api_key(cooldown_api_key)
        else:
            with codex_auth_sync_guard() as sb_codex_home:
                res = run_in_appcontainer(
                    _build_codex_cmd(),
                    job_id=job_id,
                    work_dir=eff_work_dir,
                    allow_network=True,
                    extra_read_dirs=read_dirs,
                    extra_write_dirs=[sb_codex_home],
                    env={
                        "CODEX_HOME": str(sb_codex_home),
                        "CODEX_MANAGED_BY_NPM": "1",
                        "CODEX_MANAGED_PACKAGE_ROOT": str(get_worker_home() / "tools" / "codex"),
                    },
                    input_bytes=full_prompt,
                    timeout_sec=timeout_sec,
                )

            if not res.timed_out:
                oauth_file_msg = (
                    out_msg_file.read_text(encoding="utf-8", errors="replace").strip()
                    if out_msg_file.is_file()
                    else ""
                )
                oauth_diag = "\n".join(
                    part for part in (res.stderr or "", res.stdout or "", oauth_file_msg) if part
                ).strip()
                oauth_failed = (res.returncode != 0 and not oauth_file_msg) or (
                    res.returncode != 0 and is_codex_oauth_exhausted_error(oauth_diag)
                )
                if oauth_failed and is_codex_oauth_exhausted_error(oauth_diag):
                    _mark_codex_oauth_cooldown(_OAUTH_COOLDOWN_SEC)
                    standby_key: str | None = None
                    if can_use_paid_api and eff_watergate is not None:
                        try:
                            standby_key = eff_watergate.checkout_api_key_for_cli(
                                "openai", prefer_bounty=False, allow_paid_api=True
                            )
                        except TypeError:
                            standby_key = eff_watergate.checkout_api_key_for_cli("openai", prefer_bounty=False)
                    if standby_key:
                        append_worker_blackbox(
                            "商业付费单 Codex OAuth 限流切受控 API 顶班",
                            f"- job_id: `{job_id}`\n- model: `{validated_model}`\n"
                            f"- cooldown_sec: `{int(_OAUTH_COOLDOWN_SEC)}`",
                        )
                        res = _run_with_api_key(standby_key)
                    elif not can_use_paid_api:
                        append_worker_blackbox(
                            "非商业任务物理阻断 $40 API 备用金故障转移",
                            f"- job_id: `{job_id}`\n- model: `{validated_model}`",
                        )

        if res.timed_out:
            raise TimeoutError(f"Sandboxed Codex ({validated_model}) timed out after {timeout_sec}s")

        msg_from_file = ""
        if out_msg_file.is_file():
            msg_from_file = out_msg_file.read_text(encoding="utf-8", errors="replace").strip()
            out_msg_file.unlink(missing_ok=True)
        reply = msg_from_file or (res.stdout or "").strip()

        if res.returncode != 0 and not msg_from_file:
            detail = (res.stderr or res.stdout or f"rc={res.returncode}").strip()
            raise RuntimeError(f"Sandboxed Codex ({validated_model}) failed: {detail[:300]}")

        if used_api_key and eff_watergate is not None and eff_watergate.ledger is not None:
            in_est = max(1, len(full_prompt) // 3)
            out_est = max(1, len(reply.encode("utf-8")) // 3)
            eff_watergate.ledger.record_spend(
                provider="openai",
                model=validated_model,
                input_tokens=in_est,
                cached_tokens=0,
                output_tokens=out_est,
                caller_scope="worker",
            )

        leaks = scan_text_for_leaks(reply)
        if leaks:
            raise PermissionError(f"DLP blocked Codex output leak: {', '.join(leaks)}")

        parsed_data: dict[str, Any] | None = None
        cleaned = _JSON_FENCE_RE.sub("", reply).strip()
        if cleaned.startswith("{"):
            try:
                cand = json.loads(cleaned)
                if isinstance(cand, dict):
                    parsed_data = cand
            except Exception:
                parsed_data = None

        return RunnerTextResult(reply, ok=True, data=parsed_data, model=validated_model)
    finally:
        if api_codex_home is not None:
            shutil.rmtree(api_codex_home, ignore_errors=True)
        if temp_schema_file is not None:
            temp_schema_file.unlink(missing_ok=True)
        if owns_work_dir:
            shutil.rmtree(eff_work_dir, ignore_errors=True)


# -------------------- DeepSeek Pure-Stdlib HTTPS Runner --------------------


def run_deepseek_json(
    prompt: str = "",
    *,
    user_prompt: str = "",
    system_prompt: str = "",
    model: str = "deepseek-chat",
    job_id: str = "_adhoc",
    temperature: float = 0.2,
    timeout_sec: float = 90.0,
    expect_json: bool = True,
    api_key: str | None = None,
    base_url: str | None = None,
    db: WorkerDB | None = None,
    governor: QuotaGovernor | None = None,
) -> RunnerJsonResult | RunnerTextResult:
    """Invoke DeepSeek (`deepseek-chat`) via pure `urllib.request` with Zero-Claude Diode & DLP."""
    validated_model = assert_model_allowed(model)
    load_worker_env()
    eff_prompt = prompt or user_prompt

    gov = governor or QuotaGovernor(db=db)
    gov.check_and_consume(validated_model, job_id=job_id, wait_for_butler=False, est_usd=0.002)

    eff_key = (api_key or os.environ.get("DOMESTIC_API_KEY", "")).strip()
    if not eff_key:
        raise RuntimeError("DOMESTIC_API_KEY is not configured in .env.worker or environment")

    eff_base = (base_url or os.environ.get("DOMESTIC_BASE_URL", "https://api.deepseek.com/v1")).rstrip("/")
    url = f"{eff_base}/chat/completions"

    sys_msg = system_prompt.strip() or (
        "你是 Jarvis-Worker 工坊总工程师。结论先行、客观严谨；"
        + ("请严格输出合法的 JSON 对象，禁止附带任何额外 Markdown 解释。" if expect_json else "请用 2~4 行精炼中文直接作答。")
    )
    payload: dict[str, Any] = {
        "model": validated_model,
        "messages": [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": eff_prompt},
        ],
        "temperature": float(temperature),
    }
    if expect_json:
        payload["response_format"] = {"type": "json_object"}

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {eff_key}",
            "User-Agent": "JarvisWorker/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            resp_data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="replace")[:240]
        raise RuntimeError(f"DeepSeek HTTP {he.code}: {err_body}") from he

    content = str(resp_data["choices"][0]["message"]["content"] or "").strip()
    leaks = scan_text_for_leaks(content)
    if leaks:
        raise PermissionError(f"DLP blocked DeepSeek output leak: {', '.join(leaks)}")

    if not expect_json:
        return RunnerTextResult(content, ok=True, data=None, model=validated_model)

    cleaned = _JSON_FENCE_RE.sub("", content).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        parsed = {"items": parsed}
    return RunnerJsonResult(parsed, ok=True, text=content, model=validated_model)
