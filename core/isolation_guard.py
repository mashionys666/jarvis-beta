"""Jarvis OS 系统级硬隔离守卫 (`core/isolation_guard.py`).

替代旧版“内存 9 文件快照事后比对”软防线，提供四重内核/密码学硬隔离（零 ``app.*`` 反向依赖）：
1. 子进程机密剥离净化器 (`build_sanitized_agent_env`)：
   剥离一切 `.env` 服务端与管理口机密（`DEEPSEEK_API_KEY`、`WECHAT_*`、`WECOM_*`、`EMAIL_*`、
   `COCKPIT_*`、`FEISHU_*`、`OPENAI_API_KEY` 等），仅保留系统基础路径、CLI 登录目录与本地代理。
2. 受限执行工作区分配器 (`prepare_isolated_agent_workdir`) + Windows `JobObject` 进程树生命周期守卫：
   将日常 CLI 执行物理隔离至 `workspace/agent_exec/`，并通过 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`
   在任务结束或超时瞬间连根终结全部后台延迟子孙进程（彻底封死 `sleep 2` 逃逸漏洞）。
3. Ring-0 DPAPI 密码学完整性清单与黄金副本 (`Ring0IntegrityGuard`)：
   对 10 个核心宪章与安全内核文件计算 SHA-256 清单 + zlib 压缩黄金副本，经本机 DPAPI + AES-GCM
   密封于 `memory/.ring0_manifest.bin`；一旦检测到未经授权的篡改或删除，毫秒级原子还原并写入审计日志。
4. 本机 `jarvis-agent` 低权标准用户一键加固器 (`provision_low_priv_agent_account`)：
   检测 `IsUserAnAdmin` 令牌，生成（并在提权时执行）标准账户创建与 `icacls` Ring-0 `DENY` / 主仓 `RX` ACL。
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core import proc as jarvis_proc
from core.lineage import dpapi_protect, dpapi_unprotect, verify_creator_code
from core.paths import installed_state_dir

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_RING0_MANIFEST_PATH = installed_state_dir(ROOT_DIR) / "memory" / ".ring0_manifest.bin"
DEFAULT_RING0_AUDIT_LOG = installed_state_dir(ROOT_DIR) / "logs" / "ring0_audit.jsonl"

CREATE_NO_WINDOW = 0x08000000

# The action boundary must have the same protection as its orchestrator.
ACTION_BOUNDARY_PATHS = (
    "app/api_tool_loop.py",
    "app/desktop_actions.py",
    "app/task_assist.py",
    "app/task_actions.py",
    "core/agenda.py",
    "app/config.py",
    "core/cloud_zoning.py",
    "scripts/memory_guard.py",
    "scripts/build_cockpit.py",
    "core/task_context.py",
    "core/task_continuity.py",
    "app/cli_stream.py",
    "app/game_guard.py",
    "app/tools.py",
    "app/identity_service.py",
    "app/manual_index.py",
    "app/work_manual.py",
    "app/owner_skills.py",
    "app/turn_updates.py",
    "app/local_workspace.py",
    "app/tool_budget.py",
    "core/tool_catalog.py",
    "core/task_journal.py",
    "app/task_recovery.py",
    "app/turn_harness.py",
    "app/mcp_turn.py",
    "core/mcp_client.py",
    "core/mcp_wire.py",
    "core/mcp_registry.py",
    "scripts/cockpit_mcp_api.py",
    "scripts/cockpit_activity.py",
    "app/cockpit_window.py",
    "app/cockpit_native.py",
    "launchers/windows/Cockpit.cs",
    "launchers/windows/cockpit-x64.sha256",
    "launchers/windows/cockpit-x64.zip",
    "app/branch_inference.py",
    "core/delegation.py",
    "core/todo_receipts.py",
    "scripts/heartbeat.py",
)

# Ring-0 核心受保护文件清单（相对仓库根目录 POSIX 路径）
RING0_PROTECTED_REL_PATHS: tuple[str, ...] = (
    "AGENTS.md",
    "memory/rules.md",
    "memory/profile.md",
    "dashboard/HEARTBEAT.md",
    "core/lineage.py",
    "core/identity.py",
    "core/peer_protocol.py",
    "core/peer_relay.py",
    "core/isolation_guard.py",
    "core/self_evolve.py",
    "core/triage_guard.py",
    "app/router.py",
    "app/semantic_router.py",
    "app/backends.py",
    "app/runners.py",
    "app/agy_warm_pool.py",
    "app/orchestrator_execution.py",
    "app/subscription_signals.py",
    "app/subscription_fallback.py",
    "app/subscription_settings.py",
    "app/brain_access.py",
    "app/turn_feedback.py",
    "core/turn_feedback.py",
    "core/failover_budget.py",
    "core/agy_quota.py",
    "core/watergate.py",
    "app/orchestrator_helpers.py",
    "app/peer_bridge.py",
    "app/peer_inbox.py",
    "app/peer_owner_tasks.py",
    "app/diplomat_orchestrator.py",
    "app/brain_config.py",
    "app/http_providers.py",
    "app/provider_center.py",
    "app/ledger_chat.py",
    "app/ledger_habits.py",
    "core/experience.py",
    "app/personal_ledger.py",
    "app/memory_tree.py",
    "app/model_sync.py",
    "core/api_catalog.py",
    "core/schedule/fresh.py",
    *ACTION_BOUNDARY_PATHS,
)

# 允许透传给底层 agy / codex CLI 的安全系统与代理环境变量白名单（全大写匹配）
_ALLOWED_BASE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ALL_PROXY",
        "APPDATA",
        "CODEX_HOME",
        "COLORTERM",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "COMPUTERNAME",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "HOME",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "LANG",
        "LC_ALL",
        "LOCALAPPDATA",
        "LOGONSERVER",
        "NO_PROXY",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PSMODULEPATH",
        "PUBLIC",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_FILE",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TERM",
        "TMP",
        "TZ",
        "USERDOMAIN",
        "USERNAME",
        "USERPROFILE",
        "WINDIR",
        "AGY_CLI_DISABLE_AUTO_UPDATE",
    }
)

# 严禁进入子进程环境的敏感变量前缀与后缀/模式（即使出现在 extra_env 中亦强制拦截）
_FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = (
    "WECHAT_",
    "WECOM_",
    "EMAIL_",
    "MAIL_",
    "GMAIL_",
    "COCKPIT_",
    "FEISHU_",
    "PUSHPLUS_",
    "WORKER_",
    "NGROK_",
    "DOMESTIC_",
    "DEEPSEEK_",
)

_FORBIDDEN_ENV_EXACT: frozenset[str] = frozenset(
    {
        "DEEPSEEK_API_KEY",
        "DOMESTIC_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BOUNTY_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
        "CLAUDE_API_KEY",
        "JARVIS_MOBILE_TOKEN",
        "WORKER_CONTROL_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    }
)

_SECRET_KEY_NAME_RE = re.compile(
    r"(?:^|_)(?:API_KEY|SECRET|PASSWORD|PASSWD|AUTH_CODE|AES_KEY|PRIVATE_KEY|ACCESS_TOKEN|MOBILE_TOKEN|CONTROL_TOKEN)(?:$|_)",
    re.IGNORECASE,
)


def _is_sensitive_env_name(name: str) -> bool:
    up = name.strip().upper()
    if not up:
        return True
    if up in _FORBIDDEN_ENV_EXACT:
        return True
    if any(up.startswith(pref) for pref in _FORBIDDEN_ENV_PREFIXES):
        return True
    if _SECRET_KEY_NAME_RE.search(up):
        return True
    return False


# ---------------------------------------------------------------------------
# 1. 子进程机密剥离净化器
# ---------------------------------------------------------------------------
def build_sanitized_agent_env(
    extra_env: Mapping[str, str] | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """为底层 `agy` / `codex` / 沙箱测试子进程构造剥离一切管理口与服务端密钥的纯净环境字典。"""
    src = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}

    for k, v in src.items():
        if not isinstance(k, str) or v is None:
            continue
        up = k.strip().upper()
        if _is_sensitive_env_name(up):
            continue
        if up in _ALLOWED_BASE_ENV_KEYS:
            clean[k] = str(v)

    clean.setdefault("PYTHONUTF8", "1")
    clean.setdefault("PYTHONIOENCODING", "utf-8")
    clean.setdefault("AGY_CLI_DISABLE_AUTO_UPDATE", "1")

    if extra_env:
        for k, v in extra_env.items():
            if not isinstance(k, str) or v is None:
                continue
            if _is_sensitive_env_name(k):
                continue
            clean[k] = str(v)

    return clean


# ---------------------------------------------------------------------------
# 2. 受限执行工作区分配器 + Windows JobObject 进程树生命周期硬绑定
# ---------------------------------------------------------------------------
_SAFE_HINT_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def prepare_isolated_agent_workdir(
    task_hint: str = "",
    *,
    root_dir: Path | str | None = None,
) -> Path:
    """分配与 `<JARVIS_ROOT>` 源码根目录物理隔离的专用执行目录 `workspace/agent_exec/`。"""
    repo_root = (Path(root_dir) if root_dir is not None else ROOT_DIR).resolve()
    base_exec_dir = (repo_root / "workspace" / "agent_exec").resolve()
    base_exec_dir.mkdir(parents=True, exist_ok=True)

    hint = (task_hint or "").strip()
    if hint:
        slug = _SAFE_HINT_RE.sub("_", hint).strip("._-")[:48]
        target = (base_exec_dir / slug).resolve() if slug else base_exec_dir
    else:
        target = base_exec_dir

    # 安全断言：目标目录必须是 base_exec_dir 本身或其子目录，绝不允许解析回 repo_root
    if target == repo_root or (target != base_exec_dir and base_exec_dir not in target.parents):
        raise ValueError(f"Unsafe agent workdir resolution blocked: {target}")

    target.mkdir(parents=True, exist_ok=True)
    boundary_note = base_exec_dir / ".jarvis_sandbox_boundary"
    if not boundary_note.exists():
        boundary_note.write_text(
            "Jarvis OS Isolated Agent Execution Workspace.\n"
            "Direct unprivileged modification of Ring-0 source root is prohibited.\n",
            encoding="utf-8",
        )
    return target


if sys.platform == "win32":
    import ctypes.wintypes as _wt

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _SYNCHRONIZE = 0x00100000

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", _wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", _wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", _wt.DWORD),
            ("SchedulingClass", _wt.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.windll.kernel32
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, _wt.LPCWSTR]
    _k32.CreateJobObjectW.restype = _wt.HANDLE
    _k32.SetInformationJobObject.argtypes = [_wt.HANDLE, ctypes.c_int, ctypes.c_void_p, _wt.DWORD]
    _k32.SetInformationJobObject.restype = _wt.BOOL
    _k32.AssignProcessToJobObject.argtypes = [_wt.HANDLE, _wt.HANDLE]
    _k32.AssignProcessToJobObject.restype = _wt.BOOL
    _k32.TerminateJobObject.argtypes = [_wt.HANDLE, _wt.UINT]
    _k32.TerminateJobObject.restype = _wt.BOOL
    _k32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _k32.OpenProcess.restype = _wt.HANDLE
    _k32.CloseHandle.argtypes = [_wt.HANDLE]
    _k32.CloseHandle.restype = _wt.BOOL

    _sh32 = ctypes.windll.shell32
    _sh32.IsUserAnAdmin.argtypes = []
    _sh32.IsUserAnAdmin.restype = _wt.BOOL


class WinJobProcessGuard:
    """Windows 内核级 `JobObject` 进程树生命周期守卫。

    一旦父任务退出、异常或超时，`TerminateJobObject` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`
    由操作系统内核无条件强杀作业内全部子进程与脱离父子关系的延迟后台进程（彻底阻断 `sleep 2` 绕过）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job_handle: int | None = None
        self._tracked_pids: list[int] = []
        if sys.platform == "win32":
            h_job = _k32.CreateJobObjectW(None, None)
            if h_job:
                info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                info.BasicLimitInformation.LimitFlags = (
                    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                    | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
                )
                ok = _k32.SetInformationJobObject(
                    h_job,
                    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                )
                if ok:
                    self._job_handle = int(h_job)
                else:
                    _k32.CloseHandle(h_job)

    def assign_popen(self, proc: subprocess.Popen[Any]) -> bool:
        """将 `subprocess.Popen` 实例绑定至内核 JobObject。"""
        with self._lock:
            if proc.pid:
                self._tracked_pids.append(int(proc.pid))
            if sys.platform != "win32" or not self._job_handle:
                return False
            raw_handle = getattr(proc, "_handle", None)
            if raw_handle is not None:
                return bool(_k32.AssignProcessToJobObject(_wt.HANDLE(self._job_handle), _wt.HANDLE(int(raw_handle))))
            return self.assign_pid(proc.pid)

    def assign_pid(self, pid: int) -> bool:
        """按 PID 打开句柄并绑定至内核 JobObject。"""
        if pid <= 0:
            return False
        with self._lock:
            self._tracked_pids.append(int(pid))
            if sys.platform != "win32" or not self._job_handle:
                return False
            h_proc = _k32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _SYNCHRONIZE,
                False,
                int(pid),
            )
            if not h_proc:
                return False
            try:
                return bool(_k32.AssignProcessToJobObject(_wt.HANDLE(self._job_handle), h_proc))
            finally:
                _k32.CloseHandle(h_proc)

    def terminate_and_close(self, exit_code: int = 1) -> None:
        """连根销毁 JobObject 内一切存活进程（含已脱离父进程的后台孤儿进程）并关闭句柄。"""
        with self._lock:
            h_job = self._job_handle
            self._job_handle = None
            pids = list(self._tracked_pids)
            self._tracked_pids.clear()

        if sys.platform == "win32" and h_job:
            try:
                _k32.TerminateJobObject(_wt.HANDLE(h_job), int(exit_code))
            finally:
                _k32.CloseHandle(_wt.HANDLE(h_job))
            return

        # 非 Windows 环境回退信号清理
        for pid in reversed(pids):
            try:
                os.kill(pid, 9)
            except Exception:
                pass

    def __enter__(self) -> WinJobProcessGuard:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.terminate_and_close()


def run_isolated_subprocess(
    cmd: Sequence[str],
    *,
    task_hint: str = "",
    cwd: Path | str | None = None,
    extra_env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
    root_dir: Path | str | None = None,
) -> subprocess.CompletedProcess[str]:
    """在净化环境变量 + 受限工作区 + Windows JobObject 进程树围栏内运行外部子进程。"""
    workdir = Path(cwd).resolve() if cwd is not None else prepare_isolated_agent_workdir(task_hint, root_dir=root_dir)
    env = build_sanitized_agent_env(extra_env)
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    if sys.platform != "win32":
        extra_popen: dict[str, Any] = {"start_new_session": True}
    else:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        extra_popen = {"creationflags": creationflags, "startupinfo": si}

    with WinJobProcessGuard() as job:
        proc = jarvis_proc.popen(
            list(cmd),
            cwd=str(workdir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **extra_popen,
        )
        job.assign_popen(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            job.terminate_and_close()
            try:
                stdout, stderr = proc.communicate(timeout=2.0)
            except Exception:
                stdout, stderr = "", ""
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output=stdout, stderr=stderr)
        finally:
            # 即使父进程已返回 0，立即关闭 JobObject 强杀任何妄图延迟 `sleep 2` 写盘的后台孤儿进程
            job.terminate_and_close()

    return subprocess.CompletedProcess(
        args=list(cmd),
        returncode=proc.returncode if proc.returncode is not None else -1,
        stdout=stdout,
        stderr=stderr,
    )


# ---------------------------------------------------------------------------
# 3. Ring-0 DPAPI 密码学完整性清单与压缩黄金副本
# ---------------------------------------------------------------------------
def _derive_ring0_keys() -> tuple[bytes, bytes]:
    material = HKDF(
        algorithm=hashes.SHA256(),
        length=64,
        salt=b"JarvisOS-Ring0-Integrity-Manifest-Salt-v1",
        info=b"Ring0GoldenBackup:DPAPI+AEAD:v1",
    ).derive(b"JarvisOS-Ring0-Root-Domain-Key")
    return material[:32], material[32:]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Ring0IntegrityGuard:
    """Ring-0 禁区文件 DPAPI 密码学签名清单与只读压缩黄金副本守卫。"""

    def __init__(
        self,
        root_dir: Path | str | None = None,
        *,
        manifest_path: Path | str | None = None,
        audit_log_path: Path | str | None = None,
        protected_rel_paths: Sequence[str] = RING0_PROTECTED_REL_PATHS,
        seal_path: Path | str | None = None,
    ) -> None:
        self.root_dir = (Path(root_dir) if root_dir is not None else ROOT_DIR).resolve()
        self.manifest_path = (
            Path(manifest_path).resolve()
            if manifest_path is not None
            else (self.root_dir / "memory" / ".ring0_manifest.bin").resolve()
        )
        self.audit_log_path = (
            Path(audit_log_path).resolve()
            if audit_log_path is not None
            else (self.root_dir / "logs" / "ring0_audit.jsonl").resolve()
        )
        self.seal_path = Path(seal_path).resolve() if seal_path is not None else None
        self.protected_rel_paths: tuple[str, ...] = tuple(
            p.replace("\\", "/").lstrip("/") for p in protected_rel_paths
        )
        self._lock = threading.RLock()
        self._active_subprocess_count: int = 0

    def enter_subprocess_guard(self) -> None:
        """进入大模型 CLI 子进程执行窗口：冻结宿主基准，窗口期内任何未授权改动将被原子回滚。"""
        with self._lock:
            self._active_subprocess_count += 1

    def exit_subprocess_guard(self) -> None:
        """退出大模型 CLI 子进程执行窗口。"""
        with self._lock:
            self._active_subprocess_count = max(0, self._active_subprocess_count - 1)

    @property
    def active_subprocess_count(self) -> int:
        with self._lock:
            return self._active_subprocess_count

    def _collect_live_entries(self) -> dict[str, dict[str, Any]]:
        entries: dict[str, dict[str, Any]] = {}
        for rel in self.protected_rel_paths:
            abs_p = (self.root_dir / rel).resolve()
            if abs_p.is_file():
                raw = abs_p.read_bytes()
                compressed = zlib.compress(raw, level=9)
                entries[rel] = {
                    "exists": True,
                    "size": len(raw),
                    "sha256": _sha256_bytes(raw),
                    "golden_zlib_b64": base64.b64encode(compressed).decode("ascii"),
                }
            else:
                entries[rel] = {
                    "exists": False,
                    "size": 0,
                    "sha256": "",
                    "golden_zlib_b64": "",
                }
        return entries

    def _write_sealed_manifest_unlocked(self, payload: dict[str, Any]) -> None:
        dpapi_entropy, aead_key = _derive_ring0_keys()
        aad = f"JarvisOS:Ring0Manifest:v1:{self.root_dir}".encode("utf-8")
        raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        nonce = os.urandom(12)
        inner = nonce + AESGCM(aead_key).encrypt(nonce, raw_json, aad)
        outer = dpapi_protect(inner, dpapi_entropy, description="JarvisOSRing0ManifestV1")

        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.manifest_path.with_name(f".{self.manifest_path.name}.{os.getpid()}.tmp")
        tmp.write_bytes(outer)
        os.replace(tmp, self.manifest_path)

    def _read_sealed_manifest_unlocked(self) -> dict[str, Any]:
        outer = self.manifest_path.read_bytes()
        dpapi_entropy, aead_key = _derive_ring0_keys()
        aad = f"JarvisOS:Ring0Manifest:v1:{self.root_dir}".encode("utf-8")
        inner = dpapi_unprotect(outer, dpapi_entropy)
        if len(inner) < 28:
            raise ValueError("Truncated Ring-0 inner ciphertext")
        nonce, ct = inner[:12], inner[12:]
        raw_json = AESGCM(aead_key).decrypt(nonce, ct, aad)
        data = json.loads(raw_json.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            raise ValueError("Invalid Ring-0 manifest structure")
        return data

    def _append_audit_event(self, event: str, details: dict[str, Any]) -> None:
        try:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            row = {
                "ts": round(time.time(), 3),
                "iso_time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "event": event,
                **details,
            }
            with self.audit_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _verify_local_cockpit_password(
        self,
        password: str,
        cockpit_auth_file: Path | None = None,
    ) -> bool:
        """校验当前实例主人（Boss）的本机总览管理密码（赋予与 2FA 同等的最高控制权）。"""
        pw = (password or "").strip()
        if not pw:
            return False
        auth_path = (
            Path(cockpit_auth_file).resolve()
            if cockpit_auth_file is not None
            else (self.root_dir / "app" / ".cockpit_auth.json").resolve()
        )
        if not auth_path.is_file():
            return False
        try:
            import hmac as _hmac

            rec = json.loads(auth_path.read_text(encoding="utf-8"))
            salt = base64.b64decode(str(rec["salt_b64"]))
            expected_dk = base64.b64decode(str(rec["dk_b64"]))
            iterations = int(rec.get("iterations") or 260_000)
            cand_dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, iterations)
            return _hmac.compare_digest(cand_dk, expected_dk)
        except Exception:
            return False

    def seal_golden_state(
        self,
        *,
        auth_proof: str = "",
        cockpit_auth_file: Path | str | None = None,
        _internal_gate_bypass: bool = False,
    ) -> dict[str, Any]:
        """计算当前 Ring-0 文件 SHA-256 清单与压缩黄金副本，并用本机 DPAPI 密封落盘。

        安全门禁：首次冷启动尚无密封档时允许初始化建档；已有密封档后若要刷新黄金基准，
        支持本机管理密码、2FA 动态码 / `jseal1:` 签名凭证、或宿主受控门禁授权（Boss 始终拥有最高定制权）。
        """
        with self._lock:
            if self.manifest_path.is_file() and not _internal_gate_bypass:
                ok, msg = verify_creator_code(auth_proof, seal_path=self.seal_path)
                if not ok and self._verify_local_cockpit_password(
                    auth_proof,
                    Path(cockpit_auth_file) if cockpit_auth_file is not None else None,
                ):
                    ok, msg = True, "本机管理密码校验通过"
                if not ok:
                    self._append_audit_event(
                        "ring0_seal_refresh_denied",
                        {"reason": msg},
                    )
                    raise PermissionError(f"刷新 Ring-0 黄金密封被拒绝（需验证本机管理密码或 2FA 动态码）：{msg}")

            entries = self._collect_live_entries()
            manifest_hash = _sha256_bytes(
                json.dumps(
                    {k: (v["exists"], v["sha256"]) for k, v in sorted(entries.items())},
                    sort_keys=True,
                ).encode("utf-8")
            )
            payload = {
                "version": 1,
                "sealed_at": round(time.time(), 3),
                "manifest_sha256": manifest_hash,
                "files": entries,
            }
            self._write_sealed_manifest_unlocked(payload)
            self._append_audit_event(
                "ring0_golden_sealed",
                {"manifest_sha256": manifest_hash, "tracked_count": len(entries)},
            )
            return {
                "ok": True,
                "manifest_sha256": manifest_hash,
                "tracked_count": len(entries),
            }

    def sync_host_baseline(self) -> dict[str, Any]:
        """在无大模型 CLI 子进程运行的间隙，平滑信任并重签宿主主人（Boss）手工编辑的习性与准则文件。

        设计原则：硬隔离仅防御大模型子进程后台越权篡改，绝不回滚主人自己在本机编辑器对
        `memory/rules.md`、`memory/profile.md`、`AGENTS.md` 等文件的日常定制修改。
        """
        with self._lock:
            if not self.manifest_path.is_file():
                res = self.seal_golden_state(_internal_gate_bypass=True)
                return {
                    "intact": True,
                    "bootstrapped": True,
                    "synced_host_edits": [],
                    "manifest_sha256": res["manifest_sha256"],
                }
            if self._active_subprocess_count > 0:
                # 若当前有并发 CLI 子进程正在执行，严禁重刷基准以免放过并发子进程篡改
                return {
                    "intact": True,
                    "bootstrapped": False,
                    "synced_host_edits": [],
                    "deferred_due_to_active_subprocess": True,
                }
            check = self.verify_and_restore(restore=False)
            if not check.get("seal_valid"):
                res = self.seal_golden_state(_internal_gate_bypass=True)
                return {
                    "intact": True,
                    "bootstrapped": True,
                    "synced_host_edits": [],
                    "manifest_sha256": res["manifest_sha256"],
                }
            changed = list(check.get("tampered_files") or [])
            if changed:
                res = self.seal_golden_state(_internal_gate_bypass=True)
                self._append_audit_event(
                    "ring0_host_baseline_synced",
                    {"host_updated_files": changed, "manifest_sha256": res["manifest_sha256"]},
                )
                return {
                    "intact": True,
                    "bootstrapped": False,
                    "synced_host_edits": changed,
                    "manifest_sha256": res["manifest_sha256"],
                }
            return {
                "intact": True,
                "bootstrapped": False,
                "synced_host_edits": [],
                "manifest_sha256": check.get("manifest_sha256", ""),
            }

    def ensure_initialized(self) -> dict[str, Any]:
        """启动入口：若尚未建立 DPAPI 黄金密封则立即建档，否则执行完整性核验与自愈还原。"""
        with self._lock:
            if not self.manifest_path.is_file():
                res = self.seal_golden_state(_internal_gate_bypass=True)
                return {
                    "intact": True,
                    "bootstrapped": True,
                    "seal_valid": True,
                    "tampered_files": [],
                    "restored_files": [],
                    "manifest_sha256": res["manifest_sha256"],
                }
            return self.verify_and_restore(restore=True)

    @staticmethod
    def _atomic_restore_bytes(target: Path, raw_bytes: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            try:
                os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            except Exception:
                pass
        tmp = target.with_name(f".{target.name}.{os.getpid()}.restore.tmp")
        tmp.write_bytes(raw_bytes)
        os.replace(tmp, target)

    def verify_and_restore(self, *, restore: bool = True) -> dict[str, Any]:
        """校验全部 Ring-0 禁区文件；一旦发现未授权越界修改或删除，立即从 DPAPI 黄金副本原子恢复。"""
        with self._lock:
            if not self.manifest_path.is_file():
                self._append_audit_event("ring0_manifest_missing", {"path": str(self.manifest_path)})
                return {
                    "intact": False,
                    "seal_valid": False,
                    "tampered_files": [],
                    "restored_files": [],
                    "error": "Ring-0 DPAPI 密封清单文件缺失",
                }

            try:
                manifest = self._read_sealed_manifest_unlocked()
            except Exception as exc:
                self._append_audit_event(
                    "ring0_manifest_corrupted",
                    {"path": str(self.manifest_path), "error": str(exc)},
                )
                return {
                    "intact": False,
                    "seal_valid": False,
                    "tampered_files": [],
                    "restored_files": [],
                    "error": f"Ring-0 DPAPI 密封校验失败：{exc}",
                }

            files_map: dict[str, dict[str, Any]] = manifest["files"]
            tampered: list[str] = []
            restored: list[str] = []

            for rel, meta in files_map.items():
                abs_p = (self.root_dir / rel).resolve()
                should_exist = bool(meta.get("exists"))
                expected_sha = str(meta.get("sha256") or "")

                if should_exist:
                    is_bad = False
                    if not abs_p.is_file():
                        is_bad = True
                    else:
                        live_sha = _sha256_bytes(abs_p.read_bytes())
                        if live_sha != expected_sha:
                            is_bad = True
                    if is_bad:
                        tampered.append(rel)
                        if restore:
                            raw_golden = zlib.decompress(
                                base64.b64decode(str(meta["golden_zlib_b64"]))
                            )
                            if _sha256_bytes(raw_golden) != expected_sha:
                                raise RuntimeError(f"Golden backup hash mismatch for {rel}")
                            self._atomic_restore_bytes(abs_p, raw_golden)
                            restored.append(rel)
                else:
                    if abs_p.exists():
                        tampered.append(rel)
                        if restore:
                            try:
                                os.chmod(abs_p, stat.S_IWRITE | stat.S_IREAD)
                            except Exception:
                                pass
                            abs_p.unlink(missing_ok=True)
                            restored.append(rel)

            if tampered:
                self._append_audit_event(
                    "ring0_unauthorized_tamper_reverted",
                    {
                        "tampered_files": tampered,
                        "restored_files": restored,
                        "manifest_sha256": manifest.get("manifest_sha256", ""),
                    },
                )

            return {
                "intact": len(tampered) == 0,
                "seal_valid": True,
                "tampered_files": tampered,
                "restored_files": restored,
                "checked_count": len(files_map),
                "manifest_sha256": manifest.get("manifest_sha256", ""),
            }


# ---------------------------------------------------------------------------
# 4. 本机 `jarvis-agent` 低权标准用户一键加固器
# ---------------------------------------------------------------------------
def is_process_admin() -> bool:
    """纯 ctypes 检测当前进程是否持有 Windows 管理员提权令牌 (`IsUserAnAdmin`)。"""
    if sys.platform != "win32":
        return getattr(os, "geteuid", lambda: 1)() == 0
    try:
        return bool(_sh32.IsUserAnAdmin())
    except Exception:
        return False


def provision_low_priv_agent_account(
    dry_run: bool = True,
    *,
    root_dir: Path | str | None = None,
    username: str = "jarvis-agent",
) -> dict[str, Any]:
    """生成并（在具备管理员令牌且 `dry_run=False` 时）配置 `jarvis-agent` 本机低权标准账户与 `icacls` 隔离权限。

    权限矩阵：
    - Ring-0 机密与密封库（`.env`、`memory/.lineage_seal.bin`、`memory/.ring0_manifest.bin`、
      `memory/.ipc_bus_token.bin`、`app/.cockpit_auth.json`、`logs/ring0_audit.jsonl`）：显式 `DENY (F)`；
    - 主仓库 `<JARVIS_ROOT>`：只读与执行 `(OI)(CI)(RX)`；
    - 演进与执行沙箱 `workspace/agent_exec`、`workspace/evolve_wt`：读写修改权 `(OI)(CI)(M)`。
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,20}", username):
        raise ValueError(f"Invalid Windows local account name: {username!r}")

    repo = (Path(root_dir) if root_dir is not None else ROOT_DIR).resolve()
    exec_dir = repo / "workspace" / "agent_exec"
    evolve_dir = repo / "workspace" / "evolve_wt"
    deny_targets = (
        repo / ".env",
        repo / "memory" / ".lineage_seal.bin",
        repo / "memory" / ".ring0_manifest.bin",
        repo / "memory" / ".ipc_bus_token.bin",
        repo / "app" / ".cockpit_auth.json",
        repo / "logs" / "ring0_audit.jsonl",
    )

    admin_now = is_process_admin()
    # 生成符合 Windows 复杂性策略的高熵随机口令（绝不在返回字典与日志中回显明文口令）
    random_pw = "Jv!" + secrets.token_urlsafe(18) + "9#"

    planned_steps: list[list[str]] = [
        ["net", "user", username, "<REDACTED_RANDOM_PASSWORD>", "/add", "/active:yes"],
        ["icacls", str(repo), "/grant", f"{username}:(OI)(CI)(RX)"],
        ["icacls", str(exec_dir), "/grant", f"{username}:(OI)(CI)(M)"],
        ["icacls", str(evolve_dir), "/grant", f"{username}:(OI)(CI)(M)"],
    ]
    for secret_path in deny_targets:
        planned_steps.append(["icacls", str(secret_path), "/deny", f"{username}:(F)"])

    display_commands = [" ".join(step) for step in planned_steps]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "is_admin": admin_now,
            "username": username,
            "commands": display_commands,
        }

    if not admin_now:
        return {
            "ok": False,
            "dry_run": False,
            "is_admin": False,
            "username": username,
            "error": "当前进程未持有管理员令牌 (IsUserAnAdmin=False)，拒绝执行系统账户与 ACL 变更。",
            "commands": display_commands,
        }

    exec_dir.mkdir(parents=True, exist_ok=True)
    evolve_dir.mkdir(parents=True, exist_ok=True)
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    executed: list[str] = []

    # 1. 创建或更新本地标准用户（不加入 Administrators 组）
    chk = jarvis_proc.run(
        ["net", "user", username],
        capture_output=True,
        text=True,
        creationflags=creationflags,
    )
    user_cmd = (
        ["net", "user", username, random_pw, "/active:yes"]
        if chk.returncode == 0
        else ["net", "user", username, random_pw, "/add", "/active:yes"]
    )
    res_user = jarvis_proc.run(
        user_cmd,
        capture_output=True,
        text=True,
        creationflags=creationflags,
    )
    if res_user.returncode != 0:
        return {
            "ok": False,
            "dry_run": False,
            "is_admin": True,
            "username": username,
            "error": f"创建/配置本地标准用户失败 (rc={res_user.returncode})",
            "commands": display_commands,
        }
    executed.append(f"net user {username} ***")

    # 2. 赋予主仓只读 RX 与沙箱读写 M
    acl_cmds: list[list[str]] = [
        ["icacls", str(repo), "/grant", f"{username}:(OI)(CI)(RX)"],
        ["icacls", str(exec_dir), "/grant", f"{username}:(OI)(CI)(M)"],
        ["icacls", str(evolve_dir), "/grant", f"{username}:(OI)(CI)(M)"],
    ]
    for secret_path in deny_targets:
        if secret_path.exists():
            acl_cmds.append(["icacls", str(secret_path), "/deny", f"{username}:(F)"])

    for cmd in acl_cmds:
        r = jarvis_proc.run(cmd, capture_output=True, text=True, creationflags=creationflags)
        if r.returncode != 0:
            return {
                "ok": False,
                "dry_run": False,
                "is_admin": True,
                "username": username,
                "error": f"icacls 执行失败 ({' '.join(cmd)}): rc={r.returncode}",
                "executed": executed,
                "commands": display_commands,
            }
        executed.append(" ".join(cmd))

    return {
        "ok": True,
        "dry_run": False,
        "is_admin": True,
        "username": username,
        "executed": executed,
        "commands": display_commands,
    }
