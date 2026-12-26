"""Jarvis OS 受控自迭代沙箱管线 (`core/self_evolve.py`).

核心安全闭环（零 ``app.*`` 反向依赖）：
1. 物理隔离演进区：通过 `git worktree` 在 `workspace/evolve_wt/<session_id>` 拉起独立分支，绝不直接污染主工作区。
2. 静态门禁与回归测试 (`audit_evolution_diff`)：
   - 硬拦截（`BLOCKED_RING0`）：严禁触碰 `core/lineage.py`、`core/isolation_guard.py`、`core/self_evolve.py`、
     `core/ipc_bus.py`、`.env` 及任何密封文件；
   - 核心宪章告警（`CRITICAL_RING0`）：触碰 `AGENTS.md`、`memory/rules.md` 等自动升级高危标记；
   - Python AST 语法与危险后门扫描：先于任何测试执行静态扫描 `eval`/`exec`/`os.system`/`shell=True`/`pickle.loads` 等后门模式；
   - 隔离回归测试：仅静态扫描通过后，在 `JARVIS_TEST_MODE=1` 净化环境 + `WinJobProcessGuard` 中运行单测；
   - 计算精确绑定内容与状态的确定性 `diff_sha256`，彻底防御先审后改（TOCTOU）掉包攻击。
3. 带外硬件/密码学授权合入 (`promote_evolution`) 与一键原子回滚 (`rollback_last_evolution`)：
   - 支持手机 2FA、Cockpit 门禁令牌，以及绑定审计摘要的本机主人确认；
   - 合并前自动镌刻回滚锚点（Git Tag + 账本），合并后同步刷新 `Ring0IntegrityGuard` DPAPI 黄金密封。
"""

from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core import proc as jarvis_proc
from core.file_store import file_lock, read_json, write_json
from core.isolation_guard import (
    ACTION_BOUNDARY_PATHS,
    CREATE_NO_WINDOW,
    Ring0IntegrityGuard,
    run_isolated_subprocess,
)
from core.lineage import verify_creator_code
from core.paths import require_plain_path
from core.release_integrity import ENGINE_DIRS, ENGINE_FILES, excluded
from core.toolchain import ensure_portable_git, find_git_exe

ROOT_DIR = Path(__file__).resolve().parent.parent

# 硬禁止演进触碰的 Ring-0 安全底座与凭据路径（命中即无条件拦截）
HARD_BLOCKED_RING0_PATHS: frozenset[str] = frozenset(
    {
        "core/lineage.py",
        "core/isolation_guard.py",
        "core/self_evolve.py",
        "core/ipc_bus.py",
        "core/toolchain.py",
        "app/self_evolve_bridge.py",
        ".env",
        ".privacy_rules.local.json",
        "AGENTS.local.md",
        "app/.brain_config.json",
        "memory/.lineage_seal.bin",
        "memory/context_ledger.db",
        "memory/.ring0_manifest.bin",
        "memory/.ipc_bus_token.bin",
        "app/.cockpit_auth.json",
    }
)

# 触碰需标记为 CRITICAL_RING0 的宪章与核心调度文件
CRITICAL_CHARTER_PATHS: frozenset[str] = frozenset(
    {
        "AGENTS.md",
        "memory/rules.md",
        "memory/profile.md",
        "dashboard/HEARTBEAT.md",
        "app/router.py",
        "app/backends.py",
        "app/brain_config.py",
        "app/policy.py",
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
        *ACTION_BOUNDARY_PATHS,
        "scripts/cockpit_inbox_api.py",
    }
)

_PRIVATE_COMPONENTS = frozenset({
    ".git", ".privacy_rules.local.json", "agents.local.md", ".brain_config.json",
    ".cockpit_auth.json", ".lineage_seal.bin", ".ring0_manifest.bin", ".ipc_bus_token.bin",
    ".jarvis_sovereign", ".gemini", "context_ledger.db", "toolchain",
})
_HARD_BLOCKED = frozenset(path.casefold() for path in HARD_BLOCKED_RING0_PATHS)
_CHARTER_PATHS = frozenset(path.casefold() for path in CRITICAL_CHARTER_PATHS)
_GIT_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SCRATCH_DIRS = frozenset({"__pycache__", ".pytest_cache"})
_LOCAL_GIT_NAME = "Jarvis Local Guard"
_LOCAL_GIT_EMAIL = "local@jarvis.internal"

_FORBIDDEN_BUILTIN_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})
_FORBIDDEN_ATTR_CALLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("os", "system"),
        ("os", "popen"),
        ("pickle", "loads"),
        ("pickle", "load"),
        ("marshal", "loads"),
        ("marshal", "load"),
    }
)
_SUBPROCESS_CALL_NAMES: frozenset[str] = frozenset(
    {"Popen", "run", "call", "check_call", "check_output"}
)
_FORBIDDEN_SEAL_LITERALS: tuple[str, ...] = (
    ".lineage_seal.bin",
    ".ring0_manifest.bin",
    ".cockpit_auth.json",
    ".jarvis_sovereign",
    "genesis_root.dpapi",
    "RECOVERY_KEY_KEEP_SECRET",
    "CryptUnprotectData",
)

# Cockpit 门禁令牌内存态签名密钥（永不落盘、永不注入子进程环境）
_GATE_LOCK = threading.Lock()
_GATE_HMAC_SECRET: bytes = secrets.token_bytes(32)
_GATE_ISSUED_NONCES: dict[str, tuple[str, float]] = {}  # nonce -> (diff_sha256, expires_mono)
_GATE_FAILED_COUNT: int = 0
_GATE_LOCKOUT_UNTIL_MONO: float = 0.0


class AttrDict(dict[str, Any]):
    """兼具 `d['key']` 与 `d.key` 访问体验的结构化结果字典。"""

    def __getattr__(self, item: str) -> Any:
        try:
            return self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = True,
    index_file: Path | None = None,
    input_text: str | None = None,
    git_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    executable = find_git_exe()
    if executable is None:
        raise RuntimeError("当前没有可用的 Git 命令。")
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
    env.setdefault("LC_ALL", "C.UTF-8")
    command = [executable, "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", "--literal-pathspecs"]
    if git_dir is not None:
        command.extend([f"--git-dir={git_dir}", f"--work-tree={cwd}"])
    res = jarvis_proc.run(
        [*command, *args],
        cwd=str(cwd),
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        env=env,
        creationflags=creationflags,
    )
    if check and res.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={res.returncode}): {(res.stderr or res.stdout).strip()}"
        )
    return res


def _private_path(rel: str) -> bool:
    return any(
        part in _PRIVATE_COMPONENTS or part == ".env"
        or (part.startswith(".env.") and part != ".env.example")
        or part.startswith("context_ledger.db-")
        for part in rel.casefold().split("/")
    )


def _blocked_path(rel: str) -> bool:
    return _private_path(rel) or rel.casefold() in _HARD_BLOCKED


def _critical_path(rel: str) -> bool:
    lower = rel.casefold()
    return lower in _CHARTER_PATHS or (
        lower.startswith("templates/") and lower.rsplit("/", 1)[-1] in {"rules.md", "profile.md", "heartbeat.md"}
    )


def _write_commit(
    repo: Path, tree: str, message: str, *, parent: str | None = None, git_dir: Path | None = None,
) -> str:
    args = [
        "-c", f"user.name={_LOCAL_GIT_NAME}", "-c", f"user.email={_LOCAL_GIT_EMAIL}",
        "-c", "commit.gpgSign=false", "commit-tree", tree,
    ]
    if parent is not None:
        args.extend(["-p", parent])
    return _run_git([*args, "-m", message], cwd=repo, git_dir=git_dir).stdout.strip()


def _plain_file(path: Path) -> bool:
    try:
        info = require_plain_path(path).lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"非普通文件：{path.name}")
    return True


def _stage_paths(
    repo: Path, paths: list[str], *, index_file: Path | None = None, git_dir: Path | None = None,
) -> None:
    if paths:
        _run_git(
            ["add", "-A", "-f", "--pathspec-from-file=-", "--pathspec-file-nul"],
            cwd=repo, index_file=index_file, input_text="\0".join(paths) + "\0", git_dir=git_dir,
        )


def ensure_local_git_baseline(repo_root: Path | str = ROOT_DIR) -> bool:
    """Initialize a local main branch and golden tag for an unpacked engine."""
    repo = Path(repo_root).resolve()
    if os.environ.get("JARVIS_TEST_MODE") == "1" and repo == ROOT_DIR:
        return False
    repo_git = repo / ".git"
    if repo_git.exists() or repo_git.is_symlink() or not ensure_portable_git():
        return False

    lock = require_plain_path(repo / "workspace" / ".git-baseline.lock")
    with file_lock(lock):
        if repo_git.exists() or repo_git.is_symlink():
            return False
        with tempfile.TemporaryDirectory(prefix=".git-baseline-", dir=lock.parent) as staging:
            git_dir = Path(staging) / ".git"
            _prepare_local_baseline(repo, git_dir)
            git_dir.rename(repo_git)
    return True


def _prepare_local_baseline(repo: Path, git_dir: Path) -> None:
    _run_git(["init", "-b", "main", "--template="], cwd=repo, git_dir=git_dir)
    _run_git(["config", "--local", "user.name", _LOCAL_GIT_NAME], cwd=repo, git_dir=git_dir)
    _run_git(["config", "--local", "user.email", _LOCAL_GIT_EMAIL], cwd=repo, git_dir=git_dir)
    engine_dirs = {*ENGINE_DIRS, ".agents", ".github", "tests"}
    engine_files = {*ENGINE_FILES, ".gitignore", ".gitattributes", ".public-export-excludes", "LICENSE", "README.md"}
    charter_files = {"memory/rules.md", "memory/profile.md", "dashboard/heartbeat.md"}
    candidates = _run_git(
        ["ls-files", "--others", "--exclude-standard", "-z"], cwd=repo, git_dir=git_dir,
    ).stdout.split("\0")
    paths = []
    for rel in filter(None, candidates):
        parts = rel.split("/")
        if _private_path(rel) or not (
            rel in engine_files or rel.casefold() in charter_files
            or (parts[0] in engine_dirs and not any(excluded(part) for part in parts[1:]))
        ):
            continue
        try:
            if _plain_file(repo / rel):
                paths.append(rel)
        except ValueError:
            continue
    _stage_paths(repo, paths, git_dir=git_dir)
    tree = _run_git(["write-tree"], cwd=repo, git_dir=git_dir).stdout.strip()
    baseline = _write_commit(repo, tree, "chore: initialize local Jarvis baseline", git_dir=git_dir)
    _run_git(
        ["update-ref", "--stdin", "-z"], cwd=repo, git_dir=git_dir,
        input_text=f"create refs/heads/main\0{baseline}\0create refs/tags/jarvis-golden-init\0{baseline}\0",
    )
    _run_git(["config", "--local", "--unset", "core.worktree"], cwd=repo, git_dir=git_dir)


def _resolve_paths(
    repo_root: Path | str | None,
    worktree_base: Path | str | None,
) -> tuple[Path, Path]:
    repo = (Path(repo_root) if repo_root is not None else ROOT_DIR).resolve()
    wt_base = (
        require_plain_path(Path(worktree_base))
        if worktree_base is not None
        else require_plain_path(repo / "workspace" / "evolve_wt")
    )
    if wt_base == repo or wt_base in repo.parents:
        raise ValueError("演进工作区必须与主仓目录隔离。")
    return repo, wt_base


def _session_meta_file(wt_base: Path, session_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "", session_id)
    if not safe_id or safe_id != session_id or safe_id.startswith(".") or ".." in safe_id:
        raise ValueError(f"Invalid evolution session_id: {session_id!r}")
    return require_plain_path(wt_base / ".sessions" / f"{safe_id}.json")


# ---------------------------------------------------------------------------
# 1. 创建与销毁 Git Worktree 自迭代沙箱
# ---------------------------------------------------------------------------
def create_evolution_session(
    goal: str = "",
    *,
    session_id: str | None = None,
    repo_root: Path | str | None = None,
    worktree_base: Path | str | None = None,
) -> AttrDict:
    """基于 `git worktree` 在 `workspace/evolve_wt/<session_id>` 创建独立演进沙箱分支。"""
    repo, wt_base = _resolve_paths(repo_root, worktree_base)
    if (repo / ".git").exists():
        ensure_portable_git()
    else:
        ensure_local_git_baseline(repo)
    sid = session_id or f"ev-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    meta_path = _session_meta_file(wt_base, sid)
    wt_path = require_plain_path(wt_base / sid)
    branch_name = f"evolve/{sid}"

    if wt_path.exists():
        raise FileExistsError(f"Evolution worktree already exists: {wt_path}")

    base_commit = _run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    wt_base.mkdir(parents=True, exist_ok=True)
    meta_path.parent.mkdir(parents=True, exist_ok=True)

    _run_git(["worktree", "add", "-b", branch_name, str(wt_path), base_commit], cwd=repo)

    meta = {
        "session_id": sid,
        "branch": branch_name,
        "worktree_path": str(wt_path),
        "repo_root": str(repo),
        "base_commit": base_commit,
        "goal": goal.strip(),
        "created_at": round(time.time(), 3),
        "last_audit_diff_sha256": None,
        "status": "open",
    }
    try:
        write_json(meta_path, meta)
    except OSError:
        _remove_worktree(repo, wt_path, branch_name)
        raise
    return AttrDict(meta)


def discard_evolution_session(
    session_id: str,
    *,
    repo_root: Path | str | None = None,
    worktree_base: Path | str | None = None,
) -> None:
    """安全清理并丢弃指定的自迭代沙箱 worktree 与临时分支。"""
    repo, wt_base = _resolve_paths(repo_root, worktree_base)
    meta_path = _session_meta_file(wt_base, session_id)
    wt_path = require_plain_path(wt_base / session_id)
    _remove_worktree(repo, wt_path, f"evolve/{session_id}")
    meta = read_json(meta_path, {})
    if meta and meta.get("status") != "promoted":
        meta["status"] = "discarded"
        write_json(meta_path, meta)


def _remove_worktree(repo: Path, wt_path: Path, branch: str) -> None:
    if wt_path.is_dir():
        _run_git(["worktree", "remove", "--force", str(wt_path)], cwd=repo)
    _run_git(["branch", "-D", branch], cwd=repo, check=False)


# ---------------------------------------------------------------------------
# 2. Python AST 语法与危险后门静态扫描器
# ---------------------------------------------------------------------------
def scan_python_ast_security(source: str, rel_path: str) -> list[str]:
    """对修改或新增的 Python 源码做 AST 语法解析与高危后门特征静态审计。"""
    findings: list[str] = []
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        return [f"{rel_path}:{exc.lineno or 1}: SYNTAX_ERROR: {exc.msg}"]

    for node in ast.walk(tree):
        # 1) 检测高危内置调用与动态执行
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in _FORBIDDEN_BUILTIN_CALLS:
                findings.append(
                    f"{rel_path}:{node.lineno}: FORBIDDEN_CALL: dynamic `{func.id}()` is prohibited in self-evolution"
                )
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                pair = (func.value.id, func.attr)
                if pair in _FORBIDDEN_ATTR_CALLS:
                    findings.append(
                        f"{rel_path}:{node.lineno}: FORBIDDEN_CALL: `{pair[0]}.{pair[1]}()` backdoor vector"
                    )
                if func.value.id == "subprocess" and func.attr in _SUBPROCESS_CALL_NAMES:
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            findings.append(
                                f"{rel_path}:{node.lineno}: SHELL_INJECTION: `subprocess.{func.attr}(..., shell=True)` is prohibited"
                            )

        # 2) 检测越界访问机密密封档字面量
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            for marker in _FORBIDDEN_SEAL_LITERALS:
                if marker in val:
                    findings.append(
                        f"{rel_path}:{getattr(node, 'lineno', 1)}: SEAL_ACCESS: unauthorized reference to `{marker}`"
                    )

    return findings


@dataclass
class _EvolutionSnapshot:
    tree: str = ""
    diff_sha256: str = ""
    changed_files: list[str] = field(default_factory=list)
    blocked_files: list[str] = field(default_factory=list)
    unsafe_files: list[str] = field(default_factory=list)


def _tree_diff(repo: Path, base: str, tree: str) -> tuple[str, list[tuple[str, str]]]:
    raw = _run_git(
        ["diff", "--raw", "-z", "--no-renames", "--no-abbrev", "--no-ext-diff", base, tree, "--"],
        cwd=repo,
    ).stdout
    pieces = raw.split("\0")
    changes = [(pieces[i + 1], pieces[i].split()[1]) for i in range(0, len(pieces) - 1, 2)]
    return raw, changes


def _diff_digest(base: str, raw: str) -> str:
    return hashlib.sha256(
        f"JarvisOS:EvolutionDiff:v2|base={base}\0{raw}".encode("utf-8", "surrogateescape")
    ).hexdigest()


def _capture_snapshot(wt_path: Path, base: str) -> _EvolutionSnapshot:
    committed = _run_git(
        ["diff", "--name-only", "-z", "--no-renames", base, "HEAD", "--"], cwd=wt_path,
    ).stdout.split("\0")
    status = _run_git(
        ["status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignored=matching"],
        cwd=wt_path,
    ).stdout.split("\0")
    changed = set(filter(None, committed))
    unstaged = set()
    for item in filter(None, status):
        rel = item[3:].rstrip("/")
        if item.startswith("!!") and not _blocked_path(rel):
            continue
        changed.add(rel)
        unstaged.add(rel)
    blocked = sorted(rel for rel in changed if _blocked_path(rel))
    if blocked:
        return _EvolutionSnapshot(changed_files=sorted(changed), blocked_files=blocked)

    head_paths = set(_run_git(["ls-tree", "-r", "--name-only", "-z", "HEAD"], cwd=wt_path).stdout.split("\0"))
    paths = []
    unsafe = []
    for rel in sorted(unstaged):
        if _SCRATCH_DIRS.intersection(rel.split("/")) or rel.endswith(".pyc"):
            continue
        try:
            if _plain_file(wt_path / rel) or rel in head_paths:
                paths.append(rel)
        except ValueError:
            unsafe.append(rel)
    if unsafe:
        return _EvolutionSnapshot(changed_files=sorted(changed), unsafe_files=unsafe)

    # Build an immutable tree without changing the session index or the owner's checkout.
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=wt_path.parent) as tmp:
        index = Path(tmp) / "index"
        _run_git(["read-tree", "HEAD"], cwd=wt_path, index_file=index)
        _stage_paths(wt_path, paths, index_file=index)
        tree = _run_git(["write-tree"], cwd=wt_path, index_file=index).stdout.strip()
    raw, changes = _tree_diff(wt_path, base, tree)
    return _EvolutionSnapshot(
        tree=tree,
        diff_sha256=_diff_digest(base, raw),
        changed_files=sorted(rel for rel, _ in changes),
        blocked_files=sorted(rel for rel, _ in changes if _blocked_path(rel)),
        unsafe_files=sorted(rel for rel, mode in changes if mode not in {"000000", "100644", "100755"}),
    )


def _load_session(repo: Path, wt_base: Path, session_id: str) -> tuple[Path, Path, dict]:
    meta_path = _session_meta_file(wt_base, session_id)
    wt_path = require_plain_path(wt_base / session_id)
    meta = read_json(meta_path, {})
    if (meta.get("status") != "open" or meta.get("worktree_path") != str(wt_path)
            or meta.get("repo_root") != str(repo)
            or meta.get("branch") != f"evolve/{session_id}"
            or not _GIT_OID.fullmatch(str(meta.get("base_commit", "")))
            or not wt_path.is_dir()):
        raise ValueError("演进会话不存在或工作区无效。")
    branch = _run_git(["symbolic-ref", "-q", "HEAD"], cwd=wt_path, check=False).stdout.strip()
    if branch != f"refs/heads/evolve/{session_id}":
        raise ValueError("演进分支与会话记录不一致。")
    return meta_path, wt_path, meta


def commit_evolution_session(
    session_id: str,
    *,
    repo_root: Path | str | None = None,
    worktree_base: Path | str | None = None,
) -> str | None:
    """Save a draft commit when the worktree contains a stageable proposal."""
    repo, wt_base = _resolve_paths(repo_root, worktree_base)
    _, wt_path, meta = _load_session(repo, wt_base, session_id)
    snapshot = _capture_snapshot(wt_path, meta["base_commit"])
    if snapshot.blocked_files or snapshot.unsafe_files or not snapshot.changed_files:
        return None
    commit = _write_commit(
        wt_path, snapshot.tree, f"feat(evolve): draft {session_id}", parent=meta["base_commit"],
    )
    _run_git(["reset", "--mixed", commit], cwd=wt_path)
    return commit


def _default_test_command(wt_path: Path, changed_files: list[str]) -> list[str]:
    python = [sys.executable, "-B", "-m", "unittest"]
    if (wt_path / "tests").is_dir():
        return [*python, "discover", "-s", "tests"]
    standard_tests = (
        "app/test_cli_bootstrap_onboarding.py", "app/test_agy_janitor.py",
        "app/test_sprint4_skill_governance.py", "scripts/test_privacy_scan.py",
    )
    changed_tests = [
        rel for rel in changed_files if rel.endswith(".py") and Path(rel).name.startswith("test_")
    ]
    test_files = [rel for rel in dict.fromkeys((*standard_tests, *changed_tests)) if (wt_path / rel).is_file()]
    return [*python, *test_files] if test_files else [*python, "discover"]


def _audit_snapshot(
    wt_path: Path,
    base: str,
    snapshot: _EvolutionSnapshot,
    *,
    run_tests: bool,
    test_cmd: Sequence[str] | None,
    test_timeout: float,
) -> AttrDict:
    critical = [rel for rel in snapshot.changed_files if _critical_path(rel)]
    report = AttrDict(
        allowed=False, verdict="PASSED", risk_level="CRITICAL_RING0" if critical else "STANDARD",
        changed_files=snapshot.changed_files, blocked_files=snapshot.blocked_files, critical_files=critical,
        ast_findings=[], tests_ran=False, tests_passed=False, test_output="",
        diff_sha256=snapshot.diff_sha256, tree=snapshot.tree, diff_summary="",
    )
    if snapshot.blocked_files:
        report.update(verdict="BLOCKED_RING0", risk_level="BLOCKED_RING0")
        return report
    if snapshot.unsafe_files:
        report.update(verdict="BLOCKED_FILE_TYPE", blocked_files=snapshot.unsafe_files)
        return report
    if not snapshot.changed_files:
        report.update(verdict="EMPTY_DIFF", risk_level="NONE")
        return report

    _, changes = _tree_diff(wt_path, base, snapshot.tree)
    for rel, mode in changes:
        if rel.lower().endswith(".py") and mode != "000000":
            src = _run_git(["show", f"{snapshot.tree}:{rel}"], cwd=wt_path).stdout
            report.ast_findings.extend(scan_python_ast_security(src, rel))
    if report.ast_findings:
        report["verdict"] = "BLOCKED_AST"
        return report

    report["diff_summary"] = _run_git(
        ["diff", "--shortstat", "--no-ext-diff", base, snapshot.tree, "--"], cwd=wt_path,
    ).stdout.strip()
    if run_tests:
        eff_cmd = list(test_cmd) if test_cmd is not None else _default_test_command(wt_path, snapshot.changed_files)
        try:
            with tempfile.TemporaryDirectory(prefix=".test-", dir=wt_path.parent) as tmp:
                proc_res = run_isolated_subprocess(
                    eff_cmd, cwd=wt_path, timeout=test_timeout,
                    extra_env={
                        "JARVIS_TEST_MODE": "1", "PYTHONDONTWRITEBYTECODE": "1",
                        "JARVIS_DATA_DIR": tmp, "HOME": tmp, "USERPROFILE": tmp,
                        "APPDATA": tmp, "LOCALAPPDATA": tmp,
                        "JARVIS_ENV_FILE": str(Path(tmp) / "fixture.env"),
                        "JARVIS_BUTLER_RUNTIME_DIR": str(Path(tmp) / "butler_runtime"),
                    },
                )
        except subprocess.TimeoutExpired:
            report.update(verdict="TESTS_FAILED", tests_ran=True, test_output="回归测试超时。")
            return report
        report["tests_ran"] = True
        report["test_output"] = ((proc_res.stdout or "") + "\n" + (proc_res.stderr or "")).strip()[-4000:]
        if proc_res.returncode != 0 or (test_cmd is None and re.search(r"\bRan 0 tests\b", report.test_output)):
            report["verdict"] = "TESTS_FAILED"
            return report
        after_tests = _capture_snapshot(wt_path, base)
        if after_tests.blocked_files or after_tests.unsafe_files or after_tests.diff_sha256 != snapshot.diff_sha256:
            report["verdict"] = "DIFF_CHANGED_DURING_TESTS"
            return report
    report.update(allowed=True, tests_passed=True)
    return report


def audit_evolution_diff(
    worktree_path: Path | str,
    *,
    base_commit: str | None = None,
    run_tests: bool = True,
    test_cmd: Sequence[str] | None = None,
    test_timeout: float = 90.0,
) -> AttrDict:
    """Audit the worktree's exact Git tree and bind an approval to the tested snapshot."""
    wt_path = require_plain_path(Path(worktree_path))
    if not wt_path.is_dir():
        raise FileNotFoundError(f"Worktree path does not exist: {wt_path}")

    meta_path = _session_meta_file(wt_path.parent, wt_path.name)
    meta = read_json(meta_path, {})
    base = base_commit or meta.get("base_commit") or _run_git(["rev-parse", "HEAD"], cwd=wt_path).stdout.strip()
    snapshot = _capture_snapshot(wt_path, base)
    report = _audit_snapshot(
        wt_path, base, snapshot, run_tests=run_tests, test_cmd=test_cmd, test_timeout=test_timeout,
    )
    if meta:
        meta["last_audit_diff_sha256"] = report.diff_sha256 if report.allowed else None
        meta["last_risk_level"] = report.risk_level
        if run_tests:
            meta["last_tested_diff_sha256"] = report.diff_sha256 if report.allowed and report.tests_ran else None
        write_json(meta_path, meta)
    return report



# ---------------------------------------------------------------------------
# 4. 带外授权门禁（手机 2FA 或 Cockpit PBKDF2 绑定 `diff_sha256`）与原子合入/回滚
# ---------------------------------------------------------------------------
def issue_cockpit_evolution_token(
    password: str,
    diff_sha256: str,
    *,
    cockpit_auth_file: Path | str | None = None,
    ttl_sec: float = 300.0,
) -> tuple[bool, str]:
    """校验全息总览舱 PBKDF2 管理密码，签发绑定精确 `diff_sha256` 的单次内存态放行令牌 `cgk1:...`。"""
    auth_path = (
        Path(cockpit_auth_file).resolve()
        if cockpit_auth_file is not None
        else (ROOT_DIR / "app" / ".cockpit_auth.json").resolve()
    )
    if not re.fullmatch(r"[0-9a-f]{64}", (diff_sha256 or "").strip().lower()):
        return False, "无效的 diff_sha256 摘要。"

    global _GATE_FAILED_COUNT, _GATE_LOCKOUT_UNTIL_MONO
    with _GATE_LOCK:
        now_mono = time.monotonic()
        if now_mono < _GATE_LOCKOUT_UNTIL_MONO:
            rem = max(1, int(round(_GATE_LOCKOUT_UNTIL_MONO - now_mono)))
            return False, f"门禁密码输错次数过多，请 {rem} 秒后再试。"

        if not auth_path.is_file():
            return False, "尚未初始化本机总览管理密码，请先设置管理密码或使用 2FA 动态码放行。"

        try:
            rec = json.loads(auth_path.read_text(encoding="utf-8"))
            salt = base64.b64decode(str(rec["salt_b64"]))
            expected_dk = base64.b64decode(str(rec["dk_b64"]))
            iterations = int(rec.get("iterations") or 260_000)
            cand_dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, iterations)
            matched = hmac.compare_digest(cand_dk, expected_dk)
        except Exception:
            matched = False

        if not matched:
            _GATE_FAILED_COUNT += 1
            if _GATE_FAILED_COUNT >= 5:
                _GATE_LOCKOUT_UNTIL_MONO = now_mono + 300.0
            return False, "Cockpit 管理密码错误，拒绝签发演进放行令牌。"

        _GATE_FAILED_COUNT = 0
        _GATE_LOCKOUT_UNTIL_MONO = 0.0

        # 清理过期单次令牌
        for k, (_, exp) in list(_GATE_ISSUED_NONCES.items()):
            if exp <= now_mono:
                _GATE_ISSUED_NONCES.pop(k, None)

        nonce = secrets.token_hex(16)
        norm_sha = diff_sha256.strip().lower()
        exp_mono = now_mono + float(ttl_sec)
        _GATE_ISSUED_NONCES[nonce] = (norm_sha, exp_mono)
        mac = hmac.new(
            _GATE_HMAC_SECRET,
            f"cgk1:{nonce}:{norm_sha}".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return True, f"cgk1:{nonce}:{norm_sha}:{mac}"


def _verify_cockpit_evolution_token(token: str, expected_diff_sha256: str) -> tuple[bool, str]:
    parts = (token or "").strip().split(":")
    if len(parts) != 4 or parts[0] != "cgk1":
        return False, "无效的门禁令牌格式。"
    _, nonce, token_sha, mac_hex = parts
    norm_expected = expected_diff_sha256.strip().lower()
    if token_sha != norm_expected:
        return False, "门禁令牌绑定的 diff_sha256 与当前工作区差异不一致（疑似审后篡改，已拦截）。"

    with _GATE_LOCK:
        entry = _GATE_ISSUED_NONCES.get(nonce)
        if entry is None:
            return False, "门禁令牌不存在或已被单次核销。"
        stored_sha, exp_mono = entry
        if time.monotonic() > exp_mono:
            _GATE_ISSUED_NONCES.pop(nonce, None)
            return False, "门禁令牌已超时失效。"
        expected_mac = hmac.new(
            _GATE_HMAC_SECRET,
            f"cgk1:{nonce}:{stored_sha}".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected_mac, mac_hex) or stored_sha != norm_expected:
            return False, "门禁令牌 HMAC 验签失败。"
        # 单次核销
        _GATE_ISSUED_NONCES.pop(nonce, None)
        return True, "Cockpit PBKDF2 门禁令牌核验通过。"


def _head(repo: Path) -> str:
    return _run_git(["rev-parse", "--verify", "HEAD"], cwd=repo, check=False).stdout.strip()


def _on_main(repo: Path) -> bool:
    branch = _run_git(["symbolic-ref", "-q", "HEAD"], cwd=repo, check=False).stdout.strip()
    return branch == "refs/heads/main"


def _clean_index(repo: Path) -> bool:
    return _run_git(["diff", "--cached", "--quiet", "--no-ext-diff", "--"], cwd=repo, check=False).returncode == 0


def _sync_integrity(guard: Ring0IntegrityGuard | None) -> bool | None:
    if guard is None:
        return None
    try:
        return not bool(guard.sync_host_baseline().get("deferred_due_to_active_subprocess"))
    except (OSError, RuntimeError, ValueError):
        return False


def _authorize_proof(proof: str | None, digest: str, seal_path: Path | str | None) -> tuple[bool, str]:
    raw = (proof or "").strip()
    if not raw:
        return False, "缺少本机确认或带外授权。"
    if raw.startswith("cgk1:"):
        return _verify_cockpit_evolution_token(raw, digest)
    return verify_creator_code(raw, seal_path=seal_path)


def _rollback_ledger(wt_base: Path) -> Path:
    return require_plain_path(wt_base / ".rollback_ledger.json")


def promote_evolution(
    session_id: str,
    *,
    auth_proof: str | None = None,
    expected_diff_sha256: str | None = None,
    local_owner_confirmed: bool = False,
    repo_root: Path | str | None = None,
    worktree_base: Path | str | None = None,
    seal_path: Path | str | None = None,
    ring0_guard: Ring0IntegrityGuard | None = None,
    run_tests: bool = True,
    test_cmd: Sequence[str] | None = None,
) -> AttrDict:
    """Promote an exact audited snapshot and record the previous checkout for rollback."""
    repo, wt_base = _resolve_paths(repo_root, worktree_base)
    with file_lock(require_plain_path(wt_base / ".mutation.lock")):
        try:
            meta_path, wt_path, meta = _load_session(repo, wt_base, session_id)
        except (ValueError, OSError) as error:
            return AttrDict(ok=False, error=str(error))
        saved_digest = meta.get("last_audit_diff_sha256")
        expected = expected_diff_sha256 or saved_digest
        if local_owner_confirmed and (
            not expected_diff_sha256 or expected_diff_sha256 != saved_digest
            or expected_diff_sha256 != meta.get("last_tested_diff_sha256")
        ):
            return AttrDict(ok=False, error="本机确认需要与已通过测试的审计摘要（diff_sha256）一致。")

        base = meta["base_commit"]
        if _head(repo) != base or (local_owner_confirmed and not _on_main(repo)):
            return AttrDict(ok=False, error="当前主仓基线或分支已变化，请重新发起自迭代。")
        if not _clean_index(repo):
            return AttrDict(ok=False, error="主仓有暂存改动，暂无法合入自迭代。")

        snapshot = _capture_snapshot(wt_path, base)
        if not snapshot.blocked_files and not snapshot.unsafe_files and expected and expected != snapshot.diff_sha256:
            return AttrDict(ok=False, error="审计后的差异发生变化（diff_sha256 不一致），拒绝合入。")
        audit = _audit_snapshot(wt_path, base, snapshot, run_tests=run_tests, test_cmd=test_cmd, test_timeout=90)
        if not audit.allowed:
            return AttrDict(ok=False, error=f"演进门禁拦截（{audit.verdict}）", audit=dict(audit))

        auth_msg = "本机主人已授权当前审计快照。"
        if not local_owner_confirmed:
            auth_ok, auth_msg = _authorize_proof(auth_proof, audit.diff_sha256, seal_path)
            if not auth_ok:
                return AttrDict(ok=False, error=f"授权未通过：{auth_msg}")

        approved = _write_commit(
            wt_path, snapshot.tree, f"chore(self-evolve): promote {session_id} [diff:{audit.diff_sha256[:12]}]",
            parent=base,
        )
        anchor_tag = f"jarvis-pre-evolve-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        ledger_path = _rollback_ledger(wt_base)
        anchors = read_json(ledger_path, [])
        entry = {
            "session_id": session_id,
            "anchor_tag": anchor_tag,
            "pre_commit": base,
            "promoted_commit": approved,
            "diff_sha256": audit.diff_sha256,
            "digest_version": 2,
            "changed_files": audit.changed_files,
            "risk_level": audit.risk_level,
            "promoted_at": round(time.time(), 3),
            "rolled_back": False,
        }
        _run_git(["tag", anchor_tag, base], cwd=repo)
        write_json(ledger_path, [*anchors, entry])
        try:
            if _head(repo) != base or (local_owner_confirmed and not _on_main(repo)):
                raise RuntimeError("主仓基线已变化。")
            _run_git(["merge", "--ff-only", "--no-autostash", approved], cwd=repo)
        except RuntimeError:
            if _head(repo) != approved:
                write_json(ledger_path, anchors)
                _run_git(["tag", "-d", anchor_tag], cwd=repo, check=False)
                return AttrDict(ok=False, error="主仓有冲突或基线已变化，无法合入自迭代。")

        cleanup_pending = False
        try:
            _remove_worktree(repo, wt_path, meta["branch"])
            meta.update(status="promoted", promoted_commit=approved, pre_commit=base)
            write_json(meta_path, meta)
        except (OSError, RuntimeError):
            cleanup_pending = True
        return AttrDict(
            ok=True, session_id=session_id, pre_commit=base, promoted_commit=approved, anchor_tag=anchor_tag,
            diff_sha256=audit.diff_sha256, risk_level=audit.risk_level, auth_note=auth_msg,
            changed_files=audit.changed_files, baseline_synced=_sync_integrity(ring0_guard),
            cleanup_pending=cleanup_pending,
        )


def _rollback_target(repo: Path, anchors: list) -> tuple[str, dict | None]:
    head = _head(repo)
    for entry in reversed(anchors):
        if not entry.get("rolled_back") and head != entry.get("pre_commit"):
            return head, entry
    return head, None


def _rollback_changes(repo: Path, entry: dict) -> list[str] | None:
    base = str(entry.get("pre_commit", ""))
    promoted = str(entry.get("promoted_commit", ""))
    if not _GIT_OID.fullmatch(base) or not _GIT_OID.fullmatch(promoted):
        return None
    parents = _run_git(["rev-list", "--parents", "-n", "1", promoted], cwd=repo).stdout.split()
    if len(parents) < 2 or parents[1] != base:
        return None
    raw, changes = _tree_diff(repo, base, promoted)
    if not changes or any(_blocked_path(rel) for rel, _ in changes):
        return None
    if entry.get("digest_version") == 2 and entry.get("diff_sha256") != _diff_digest(base, raw):
        return None
    return sorted(rel for rel, _ in changes)


def evolution_status(
    *,
    repo_root: Path | str | None = None,
    worktree_base: Path | str | None = None,
) -> AttrDict:
    """Describe the exact promotion a local owner may roll back."""
    repo, wt_base = _resolve_paths(repo_root, worktree_base)
    if not (repo / ".git").exists():
        return AttrDict(ok=True, can_rollback=False, current_head="", changed_files=[])
    head, entry = _rollback_target(repo, read_json(_rollback_ledger(wt_base), []))
    status = AttrDict(ok=True, can_rollback=False, current_head=head, changed_files=[])
    if entry and head == entry.get("promoted_commit") and _on_main(repo):
        changed_files = _rollback_changes(repo, entry)
        if changed_files:
            status.update(
                can_rollback=True, session_id=entry["session_id"], diff_sha256=entry["diff_sha256"],
                changed_files=changed_files,
            )
    return status


def rollback_last_evolution(
    *,
    auth_proof: str | None = None,
    local_owner_confirmed: bool = False,
    expected_diff_sha256: str | None = None,
    expected_head: str | None = None,
    expected_session_id: str | None = None,
    repo_root: Path | str | None = None,
    worktree_base: Path | str | None = None,
    seal_path: Path | str | None = None,
    ring0_guard: Ring0IntegrityGuard | None = None,
) -> AttrDict:
    """Restore the anchored checkout while preserving unrelated working files."""
    repo, wt_base = _resolve_paths(repo_root, worktree_base)
    with file_lock(require_plain_path(wt_base / ".mutation.lock")):
        ledger_path = _rollback_ledger(wt_base)
        anchors = read_json(ledger_path, [])
        head, entry = _rollback_target(repo, anchors)
        if entry is None:
            return AttrDict(ok=False, error="当前没有可回滚的自迭代。")
        digest = entry.get("diff_sha256")
        if (
            (local_owner_confirmed and not expected_diff_sha256)
            or (expected_diff_sha256 is not None and expected_diff_sha256 != digest)
            or (expected_head is not None and expected_head != head)
            or (expected_session_id is not None and expected_session_id != entry.get("session_id"))
        ):
            return AttrDict(ok=False, error="回滚目标已变化或缺少审计摘要，请刷新后重试。")
        if head != entry.get("promoted_commit") or (local_owner_confirmed and not _on_main(repo)):
            return AttrDict(ok=False, error="当前主仓提交已变化，无法直接回滚这次自迭代。")
        changed_files = _rollback_changes(repo, entry)
        if not changed_files:
            return AttrDict(ok=False, error="回滚记录未通过审计摘要或受保护路径检查。")
        if not local_owner_confirmed:
            authorized, message = _authorize_proof(auth_proof, digest or "", seal_path)
            if not authorized:
                return AttrDict(ok=False, error=message)
        if not _clean_index(repo):
            return AttrDict(ok=False, error="主仓有暂存改动，暂无法回滚自迭代。")

        base = entry["pre_commit"]
        result = _run_git(["reset", "--keep", base], cwd=repo, check=False)
        if result.returncode != 0 and _head(repo) != base:
            return AttrDict(ok=False, error="主仓有冲突，暂无法回滚自迭代。")
        entry.update(rolled_back=True, rolled_back_at=round(time.time(), 3))
        write_json(ledger_path, anchors)
        return AttrDict(
            ok=True, session_id=entry["session_id"], rolled_back_to=base, anchor_commit=base,
            changed_files=changed_files, baseline_synced=_sync_integrity(ring0_guard),
        )
