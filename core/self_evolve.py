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
   - 必须通过手机 2FA (`core.lineage.verify_creator_code`) 或绑定精确 `diff_sha256` 的 Cockpit PBKDF2 门禁令牌验真；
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
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from core.isolation_guard import (
    CREATE_NO_WINDOW,
    Ring0IntegrityGuard,
    run_isolated_subprocess,
)
from core.lineage import verify_creator_code

ROOT_DIR = Path(__file__).resolve().parent.parent

# 硬禁止演进触碰的 Ring-0 安全底座与凭据路径（命中即无条件拦截）
HARD_BLOCKED_RING0_PATHS: frozenset[str] = frozenset(
    {
        "core/lineage.py",
        "core/isolation_guard.py",
        "core/self_evolve.py",
        "core/ipc_bus.py",
        ".env",
        "memory/.lineage_seal.bin",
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
    }
)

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


def _norm_rel(path_str: str) -> str:
    return path_str.replace("\\", "/").strip().lstrip("./")


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("LC_ALL", "C.UTF-8")
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=creationflags,
    )
    if check and res.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={res.returncode}): {(res.stderr or res.stdout).strip()}"
        )
    return res


def _resolve_paths(
    repo_root: Path | str | None,
    worktree_base: Path | str | None,
) -> tuple[Path, Path]:
    repo = (Path(repo_root) if repo_root is not None else ROOT_DIR).resolve()
    wt_base = (
        Path(worktree_base).resolve()
        if worktree_base is not None
        else (repo / "workspace" / "evolve_wt").resolve()
    )
    return repo, wt_base


def _session_meta_file(wt_base: Path, session_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "", session_id)
    if not safe_id or safe_id != session_id:
        raise ValueError(f"Invalid evolution session_id: {session_id!r}")
    return wt_base / ".sessions" / f"{safe_id}.json"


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
    sid = session_id or f"ev-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    meta_path = _session_meta_file(wt_base, sid)
    wt_path = (wt_base / sid).resolve()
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
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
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
    wt_path = (wt_base / session_id).resolve()
    branch_name = f"evolve/{session_id}"

    if wt_path.exists():
        _run_git(["worktree", "remove", "--force", str(wt_path)], cwd=repo, check=False)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    _run_git(["worktree", "prune"], cwd=repo, check=False)
    _run_git(["branch", "-D", branch_name], cwd=repo, check=False)
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["status"] = "discarded"
            meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass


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


def _collect_worktree_changes(wt_path: Path, base_commit: str) -> dict[str, str]:
    """收集 worktree 相对于 `base_commit` 的全部变更文件（含已提交、暂存、未暂存与未跟踪文件）。"""
    changes: dict[str, str] = {}

    # 1) base_commit..HEAD 已提交差异
    diff_committed = _run_git(["diff", "--name-status", f"{base_commit}..HEAD"], cwd=wt_path)
    for line in diff_committed.stdout.splitlines():
        parts = line.strip().split("\t")
        if len(parts) >= 2:
            status_code = parts[0][0]
            if status_code == "R" and len(parts) >= 3:
                changes[_norm_rel(parts[1])] = "D"
                changes[_norm_rel(parts[2])] = "M"
            else:
                changes[_norm_rel(parts[-1])] = status_code

    # 2) 工作区与暂存区（含未跟踪新文件）
    porcelain = _run_git(["status", "--porcelain", "-uall"], cwd=wt_path)
    for raw in porcelain.stdout.splitlines():
        if len(raw) < 4:
            continue
        xy = raw[:2]
        rest = raw[3:].strip()
        if " -> " in rest:
            old_p, new_p = rest.split(" -> ", 1)
            changes[_norm_rel(old_p)] = "D"
            changes[_norm_rel(new_p)] = "M"
        else:
            code = "A" if xy == "??" else (xy.strip()[0] if xy.strip() else "M")
            changes[_norm_rel(rest)] = code

    # 排除内部临时字节码
    return {
        k: v
        for k, v in sorted(changes.items())
        if "__pycache__/" not in k and not k.endswith(".pyc")
    }


def _compute_canonical_diff_sha256(
    wt_path: Path,
    base_commit: str,
    changes: dict[str, str],
) -> str:
    """对基准提交 + 全部变更文件相对路径 + 实时内容字节计算防篡改 SHA-256。"""
    hasher = hashlib.sha256()
    hasher.update(f"JarvisOS:EvolutionDiff:v1|base={base_commit}\n".encode("utf-8"))
    for rel, status in sorted(changes.items()):
        abs_p = (wt_path / rel).resolve()
        if abs_p.is_file():
            file_sha = hashlib.sha256(abs_p.read_bytes()).hexdigest()
            hasher.update(f"{status}|{rel}|{file_sha}\n".encode("utf-8"))
        else:
            hasher.update(f"D|{rel}|DELETED\n".encode("utf-8"))
    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# 3. 静态门禁与隔离回归测试入口 `audit_evolution_diff`
# ---------------------------------------------------------------------------
def audit_evolution_diff(
    worktree_path: Path | str,
    *,
    base_commit: str | None = None,
    run_tests: bool = True,
    test_cmd: Sequence[str] | None = None,
    test_timeout: float = 90.0,
) -> AttrDict:
    """对演进沙箱执行静态安全门禁、AST 后门扫描与 `JARVIS_TEST_MODE=1` 回归单测。"""
    wt_path = Path(worktree_path).resolve()
    if not wt_path.is_dir():
        raise FileNotFoundError(f"Worktree path does not exist: {wt_path}")

    meta_candidate = wt_path.parent / ".sessions" / f"{wt_path.name}.json"
    meta_obj: dict[str, Any] | None = None
    if meta_candidate.is_file():
        try:
            meta_obj = json.loads(meta_candidate.read_text(encoding="utf-8"))
        except Exception:
            meta_obj = None

    eff_base = (
        base_commit
        or (str(meta_obj["base_commit"]) if meta_obj and meta_obj.get("base_commit") else None)
        or _run_git(["rev-parse", "HEAD"], cwd=wt_path).stdout.strip()
    )

    changes = _collect_worktree_changes(wt_path, eff_base)
    diff_sha256 = _compute_canonical_diff_sha256(wt_path, eff_base, changes)

    blocked_ring0: list[str] = []
    critical_ring0: list[str] = []
    ast_findings: list[str] = []

    for rel in changes:
        norm_low = rel.lower()
        if (
            rel in HARD_BLOCKED_RING0_PATHS
            or norm_low == ".env"
            or (norm_low.startswith(".env.") and norm_low != ".env.example")
        ):
            blocked_ring0.append(rel)
            continue
        if rel in CRITICAL_CHARTER_PATHS:
            critical_ring0.append(rel)

        if rel.endswith(".py"):
            abs_py = (wt_path / rel).resolve()
            if abs_py.is_file():
                src = abs_py.read_text(encoding="utf-8", errors="replace")
                ast_findings.extend(scan_python_ast_security(src, rel))

    if not changes:
        return AttrDict(
            {
                "allowed": False,
                "verdict": "EMPTY_DIFF",
                "risk_level": "NONE",
                "changed_files": [],
                "blocked_files": [],
                "critical_files": [],
                "ast_findings": [],
                "tests_ran": False,
                "tests_passed": True,
                "test_output": "",
                "diff_sha256": diff_sha256,
            }
        )

    if blocked_ring0:
        return AttrDict(
            {
                "allowed": False,
                "verdict": "BLOCKED_RING0",
                "risk_level": "BLOCKED_RING0",
                "changed_files": list(changes.keys()),
                "blocked_files": blocked_ring0,
                "critical_files": critical_ring0,
                "ast_findings": ast_findings,
                "tests_ran": False,
                "tests_passed": False,
                "test_output": "Static Gatekeeper halted before test execution due to Ring-0 tamper attempt.",
                "diff_sha256": diff_sha256,
            }
        )

    if ast_findings:
        return AttrDict(
            {
                "allowed": False,
                "verdict": "BLOCKED_AST",
                "risk_level": "BLOCKED_AST",
                "changed_files": list(changes.keys()),
                "blocked_files": [],
                "critical_files": critical_ring0,
                "ast_findings": ast_findings,
                "tests_ran": False,
                "tests_passed": False,
                "test_output": "Static Gatekeeper halted before test execution due to AST security/syntax violation.",
                "diff_sha256": diff_sha256,
            }
        )

    risk_level = "CRITICAL_RING0" if critical_ring0 else "STANDARD"
    tests_ran = False
    tests_passed = True
    test_output = ""

    if run_tests:
        eff_cmd: list[str] | None = list(test_cmd) if test_cmd is not None else None
        if eff_cmd is None:
            if (wt_path / "tests").is_dir():
                eff_cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
            elif (wt_path / "app").is_dir() and any((wt_path / "app").glob("test_*.py")):
                # 优先跑沙箱内被改动或轻量的单测集合
                changed_tests = [
                    rel for rel in changes if rel.endswith(".py") and Path(rel).name.startswith("test_")
                ]
                if changed_tests:
                    eff_cmd = [sys.executable, "-m", "unittest", *changed_tests]
                else:
                    eff_cmd = [sys.executable, "-m", "compileall", "-q", str(wt_path)]
            else:
                eff_cmd = [sys.executable, "-m", "compileall", "-q", str(wt_path)]

        tests_ran = True
        proc_res = run_isolated_subprocess(
            eff_cmd,
            cwd=wt_path,
            extra_env={
                "JARVIS_TEST_MODE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            timeout=test_timeout,
        )
        tests_passed = proc_res.returncode == 0
        test_output = ((proc_res.stdout or "") + "\n" + (proc_res.stderr or "")).strip()[-4000:]

    allowed = tests_passed
    verdict = "PASSED" if allowed else "TESTS_FAILED"

    if meta_obj is not None and meta_candidate.is_file():
        meta_obj["last_audit_diff_sha256"] = diff_sha256
        meta_obj["last_risk_level"] = risk_level
        meta_candidate.write_text(json.dumps(meta_obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return AttrDict(
        {
            "allowed": allowed,
            "verdict": verdict,
            "risk_level": risk_level,
            "changed_files": list(changes.keys()),
            "blocked_files": [],
            "critical_files": critical_ring0,
            "ast_findings": [],
            "tests_ran": tests_ran,
            "tests_passed": tests_passed,
            "test_output": test_output,
            "diff_sha256": diff_sha256,
        }
    )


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


def promote_evolution(
    session_id: str,
    *,
    auth_proof: str,
    expected_diff_sha256: str | None = None,
    repo_root: Path | str | None = None,
    worktree_base: Path | str | None = None,
    seal_path: Path | str | None = None,
    ring0_guard: Ring0IntegrityGuard | None = None,
    run_tests: bool = True,
    test_cmd: Sequence[str] | None = None,
) -> AttrDict:
    """在带外硬件/密码学验真通过且精确匹配 `diff_sha256` 后，原子合入主仓并打下回滚锚点。"""
    repo, wt_base = _resolve_paths(repo_root, worktree_base)
    meta_path = _session_meta_file(wt_base, session_id)
    if not meta_path.is_file():
        return AttrDict({"ok": False, "error": f"演进会话不存在：{session_id}"})

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    wt_path = Path(meta["worktree_path"]).resolve()
    if not wt_path.is_dir():
        return AttrDict({"ok": False, "error": f"演进沙箱目录缺失：{wt_path}"})

    # 1. 合入前强制重跑静态审计与回归单测，粉碎 TOCTOU 竞态掉包
    live_audit = audit_evolution_diff(
        wt_path,
        base_commit=str(meta["base_commit"]),
        run_tests=run_tests,
        test_cmd=test_cmd,
    )
    if not live_audit["allowed"]:
        return AttrDict(
            {
                "ok": False,
                "error": f"演进门禁拦截 ({live_audit['verdict']})",
                "audit": dict(live_audit),
            }
        )

    recorded_sha = expected_diff_sha256 or meta.get("last_audit_diff_sha256")
    if recorded_sha and recorded_sha != live_audit["diff_sha256"]:
        return AttrDict(
            {
                "ok": False,
                "error": "检测到审计后工作区内容发生变动（diff_sha256 不一致），拒绝合入。",
                "audit": dict(live_audit),
            }
        )

    # 2. 硬件/带外授权验真（手机 2FA / jseal1: 创世印章 / 绑定 diff_sha256 的 Cockpit 门禁令牌）
    raw_proof = (auth_proof or "").strip()
    if not raw_proof:
        return AttrDict({"ok": False, "error": "缺少带外授权凭证 (auth_proof)，严禁大模型自行放行合入。"})

    if raw_proof.startswith("cgk1:"):
        # 本机主人（Boss）通过总览管理密码签发的门禁令牌与 2FA 拥有同等最高审批权
        auth_ok, auth_msg = _verify_cockpit_evolution_token(raw_proof, live_audit["diff_sha256"])
    else:
        auth_ok, auth_msg = verify_creator_code(raw_proof, seal_path=seal_path)

    if not auth_ok:
        return AttrDict(
            {
                "ok": False,
                "error": f"带外授权未通过，拒绝合入主仓：{auth_msg}",
                "audit": dict(live_audit),
            }
        )

    # 3. 检查主仓不存在冲突的未提交追踪改动，并记录回滚锚点
    pre_commit = _run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    anchor_tag = f"evolve-anchor/{session_id}"
    _run_git(["tag", "-f", anchor_tag, pre_commit], cwd=repo)

    # 4. 在演进 worktree 分支内提交未暂存改动，然后原子合并回主仓
    wt_status = _run_git(["status", "--porcelain", "-uall"], cwd=wt_path).stdout.strip()
    if wt_status:
        _run_git(["add", "-A"], cwd=wt_path)
        _run_git(
            [
                "-c",
                "user.name=Jarvis Self-Evolve Gatekeeper",
                "-c",
                "user.email=gatekeeper@jarvis.local",
                "commit",
                "-m",
                f"feat(evolve): {meta.get('goal') or session_id} [sha256:{live_audit['diff_sha256'][:12]}]",
            ],
            cwd=wt_path,
        )

    branch_name = str(meta["branch"])
    _run_git(
        [
            "-c",
            "user.name=Jarvis Self-Evolve Gatekeeper",
            "-c",
            "user.email=gatekeeper@jarvis.local",
            "merge",
            "--no-ff",
            "-m",
            f"chore(self-evolve): promote {session_id} [diff:{live_audit['diff_sha256'][:12]}]",
            branch_name,
        ],
        cwd=repo,
    )
    promoted_commit = _run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # 5. 写入持久化回滚锚点账本
    ledger_path = wt_base / ".rollback_ledger.json"
    anchors: list[dict[str, Any]] = []
    if ledger_path.is_file():
        try:
            loaded = json.loads(ledger_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                anchors = loaded
        except Exception:
            anchors = []
    anchors.append(
        {
            "session_id": session_id,
            "anchor_tag": anchor_tag,
            "pre_commit": pre_commit,
            "promoted_commit": promoted_commit,
            "diff_sha256": live_audit["diff_sha256"],
            "risk_level": live_audit["risk_level"],
            "promoted_at": round(time.time(), 3),
            "rolled_back": False,
        }
    )
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(json.dumps(anchors, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # 6. 清理 worktree 并同步刷新 Ring-0 DPAPI 黄金密封
    _run_git(["worktree", "remove", "--force", str(wt_path)], cwd=repo, check=False)
    _run_git(["worktree", "prune"], cwd=repo, check=False)
    _run_git(["branch", "-D", branch_name], cwd=repo, check=False)

    meta["status"] = "promoted"
    meta["promoted_commit"] = promoted_commit
    meta["pre_commit"] = pre_commit
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if ring0_guard is not None:
        ring0_guard.seal_golden_state(_internal_gate_bypass=True)

    return AttrDict(
        {
            "ok": True,
            "session_id": session_id,
            "pre_commit": pre_commit,
            "promoted_commit": promoted_commit,
            "anchor_tag": anchor_tag,
            "diff_sha256": live_audit["diff_sha256"],
            "risk_level": live_audit["risk_level"],
            "auth_note": auth_msg,
        }
    )


def rollback_last_evolution(
    *,
    repo_root: Path | str | None = None,
    worktree_base: Path | str | None = None,
    ring0_guard: Ring0IntegrityGuard | None = None,
) -> AttrDict:
    """一键将主仓原子回滚至最近一次自迭代合入前的黄金锚点，并刷新 Ring-0 密封。"""
    repo, wt_base = _resolve_paths(repo_root, worktree_base)
    ledger_path = wt_base / ".rollback_ledger.json"
    if not ledger_path.is_file():
        return AttrDict({"ok": False, "error": "未找到可回滚的自迭代锚点账本。"})

    try:
        anchors: list[dict[str, Any]] = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return AttrDict({"ok": False, "error": f"回滚账本读取失败：{exc}"})

    target_idx: int | None = None
    for idx in range(len(anchors) - 1, -1, -1):
        if not anchors[idx].get("rolled_back"):
            target_idx = idx
            break

    if target_idx is None:
        return AttrDict({"ok": False, "error": "当前没有尚未回滚的演进记录。"})

    entry = anchors[target_idx]
    pre_commit = str(entry["pre_commit"])
    head_now = _run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    if head_now == str(entry.get("promoted_commit")):
        _run_git(["reset", "--hard", pre_commit], cwd=repo)
    else:
        _run_git(
            [
                "-c",
                "user.name=Jarvis Self-Evolve Gatekeeper",
                "-c",
                "user.email=gatekeeper@jarvis.local",
                "revert",
                "-m",
                "1",
                "--no-edit",
                str(entry["promoted_commit"]),
            ],
            cwd=repo,
        )

    restored_head = _run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    anchors[target_idx]["rolled_back"] = True
    anchors[target_idx]["rolled_back_at"] = round(time.time(), 3)
    ledger_path.write_text(json.dumps(anchors, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if ring0_guard is not None:
        ring0_guard.seal_golden_state(_internal_gate_bypass=True)

    return AttrDict(
        {
            "ok": True,
            "session_id": entry["session_id"],
            "rolled_back_to": restored_head,
            "anchor_commit": pre_commit,
        }
    )
