"""Jarvis OS 统一路径解析与 Python 解释器动态发现（纯标准库，零循环依赖）.

数据目录四级解析：
1. ``JARVIS_DATA_DIR`` 环境变量；
2. 已初始化的 ``<ROOT>/instance``；
3. 老板私有仓库模式（``<ROOT>/memory/profile.md`` 存在）-> ``<ROOT>``；
4. 全新 jarvis-beta 检出 -> ``<ROOT>/instance``（``auto_bootstrap=True`` 时自动初始化）。
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from collections.abc import Iterable
from pathlib import Path

ROOT_DIR: Path = Path(__file__).resolve().parent.parent
JARVIS_CTL = "jarvis_ctl.py"
REQUIREMENTS = "requirements.txt"
ENV_TEMPLATE = "templates/.env.example"
LAUNCHER = "启动 Jarvis.vbs"
LAUNCHERS_DIR = "launchers"
HUD_LAUNCHER = f"{LAUNCHERS_DIR}/hud.vbs"
OVERVIEW_LAUNCHER = f"{LAUNCHERS_DIR}/overview.vbs"
RELEASE_DIR = ".release"
RELEASE_MANIFEST = "RELEASE_MANIFEST.json"
RELEASE_SIGNATURE = "RELEASE_MANIFEST.sig"
RELEASE_SIGNATURE_ALIAS = f"{RELEASE_MANIFEST}.sig"


def require_plain_path(path: Path) -> Path:
    """Resolve a path after rejecting symlinks and reparse points along the entire path."""
    expanded = path.expanduser()
    if ".." in expanded.parts:
        raise ValueError(f"Parent traversal in path: {path}")
    absolute = expanded.absolute()
    for component in (*reversed(absolute.parents), absolute):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"Symlink or reparse point in path: {component}")
    return absolute.resolve()


_PROJECT_CREDENTIAL_DIRS = {".ssh", ".gnupg", ".jarvis_sovereign", ".aws", ".gemini"}
_WINDOWS_SYSTEM_DIRS = ("Windows", "ProgramData")
_WINDOWS_SYSTEM_ENV_VARS = (
    "SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData",
    "APPDATA", "LOCALAPPDATA",
)


class ProjectSelectionError(ValueError):
    """An unresolved workspace choice must never execute in the previous directory."""


def resolve_project_workspace(path: str | Path) -> Path | None:
    """Return an existing local project directory eligible for an explicit CLI grant."""
    try:
        candidate = Path(path)
        if (
            not candidate.is_absolute() or candidate == Path(candidate.anchor) or candidate.as_posix().startswith("//")
            or ".." in candidate.parts or not str(candidate).isprintable()
            or (os.name == "nt" and any(":" in part for part in candidate.parts[1:]))
        ):
            return None

        home = Path.home()
        protected = [ROOT_DIR, home / "AppData", *(home / name for name in _PROJECT_CREDENTIAL_DIRS)]
        if os.name == "nt":
            protected.extend(Path(candidate.anchor) / name for name in _WINDOWS_SYSTEM_DIRS)
            for name in _WINDOWS_SYSTEM_ENV_VARS:
                if (value := os.environ.get(name)) and (directory := Path(value)).is_absolute():
                    protected.append(directory)

        def is_blocked(directory: Path) -> bool:
            if os.name == "nt" and len(directory.parts) > 1 and directory.parts[1].casefold().startswith("program files"):
                return True
            return (
                any(part.casefold() in _PROJECT_CREDENTIAL_DIRS or part.casefold() == "appdata" for part in directory.parts)
                or any(directory.is_relative_to(base) or base.is_relative_to(directory) for base in protected)
            )

        if is_blocked(candidate):
            return None
        resolved = require_plain_path(candidate)
        if not resolved.as_posix().startswith("//") and not is_blocked(resolved) and resolved.is_dir():
            return resolved
    except (OSError, TypeError, RuntimeError, ValueError):
        pass
    return None


def is_safe_project_workspace(path: str | Path) -> bool:
    return resolve_project_workspace(path) is not None


def safe_project_workspace_dirs(paths: Iterable[str | Path]) -> list[str]:
    directories: dict[Path, None] = {}
    for path in paths:
        if (resolved := resolve_project_workspace(path)) is not None:
            directories[resolved] = None
    return [str(path) for path in directories]


def get_butler_runtime_dir(data_dir: Path | None = None) -> Path:
    """Return the resolved Butler runtime directory outside the engine tree."""
    root = ROOT_DIR.resolve()
    override = os.environ.get("JARVIS_BUTLER_RUNTIME_DIR", "").strip()
    if override:
        target = Path(override)
    else:
        # A launched CLI only has the active instance in its environment.
        # Resolve it just like Cockpit does when given the directory explicitly.
        base = require_plain_path(data_dir if data_dir is not None else get_data_dir(auto_bootstrap=False))
        if not base.is_relative_to(root):
            target = base / "butler_runtime"
        else:
            local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
            fallback = "AppData/Local" if sys.platform == "win32" else ".local/share"
            local_dir = Path(local_app_data) if local_app_data else Path.home() / fallback
            target = local_dir / "JarvisOS" / "butler_runtime"

    resolved = require_plain_path(target)
    if resolved.is_relative_to(root) or root.is_relative_to(resolved):
        raise ValueError(f"Butler runtime overlaps the Jarvis OS repository: {resolved}")
    return resolved


def is_instance_initialized(inst_dir: Path) -> bool:
    """实例目录是否已初始化（存在 .initialized 标记或核心记忆/看板文件）."""
    inst_dir = Path(inst_dir)
    if not inst_dir.is_dir():
        return False
    return (
        (inst_dir / ".initialized").is_file()
        or (inst_dir / "memory" / "profile.md").is_file()
        or (inst_dir / "dashboard" / "TODAY.md").is_file()
    )


def get_data_dir(*, auto_bootstrap: bool = True) -> Path:
    """按 4 级优先级解析数据目录."""
    raw = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if raw:
        target = Path(raw).expanduser().resolve()
        if auto_bootstrap and os.environ.get("JARVIS_AUTO_BOOTSTRAP", "").strip() == "1":
            if not is_instance_initialized(target):
                from core.instance_seed import seed_instance

                seed_instance(ROOT_DIR, target)
        return target

    inst = ROOT_DIR / "instance"
    if is_instance_initialized(inst):
        return inst

    if (ROOT_DIR / "memory" / "profile.md").is_file():
        return ROOT_DIR

    if auto_bootstrap:
        from core.instance_seed import seed_instance

        seed_instance(ROOT_DIR, inst)
    return inst


def installed_state_dir(portable_dir: Path) -> Path:
    """Redirect legacy writable paths only for the per-user Windows application."""
    if os.environ.get("JARVIS_INSTALLED") == "1":
        return get_data_dir(auto_bootstrap=False)
    return portable_dir


def get_dashboard_dir(data_dir: Path | None = None) -> Path:
    return (data_dir or get_data_dir()) / "dashboard"


def get_memory_dir(data_dir: Path | None = None) -> Path:
    return (data_dir or get_data_dir()) / "memory"


def get_vault_dir(data_dir: Path | None = None) -> Path:
    return get_memory_dir(data_dir) / "vault"


def get_logs_dir(data_dir: Path | None = None) -> Path:
    return (data_dir or get_data_dir()) / "logs"


def get_blackbox_dir(data_dir: Path | None = None) -> Path:
    return get_logs_dir(data_dir) / "blackbox"


# ---------------------------------------------------------------------------
# Python 解释器动态发现（零硬编码盘符）
# ---------------------------------------------------------------------------


def _is_valid_win_python(p: Path) -> bool:
    try:
        return p.is_file() and "windowsapps" not in str(p).lower() and p.stat().st_size > 0
    except OSError:
        return False


def _env_exe(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_file() else None


def find_python_cli() -> str:
    """发现命令行 Python 解释器（env -> .venv -> 当前解释器 -> PATH -> py 启动器）."""
    win = sys.platform == "win32"

    p = _env_exe("JARVIS_PYTHON_EXE")
    if p:
        return str(p)

    venv_py = ROOT_DIR / ".venv" / ("Scripts/python.exe" if win else "bin/python")
    if (_is_valid_win_python(venv_py) if win else venv_py.is_file()):
        return str(venv_py)

    if sys.executable:
        cur = Path(sys.executable)
        if win:
            if cur.name.lower() == "pythonw.exe":
                alt = cur.with_name("python.exe")
                if _is_valid_win_python(alt):
                    return str(alt)
            if _is_valid_win_python(cur):
                return str(cur)
        elif cur.is_file():
            return sys.executable

    for name in ("python3", "python"):
        found = shutil.which(name)
        if not found:
            continue
        if win and "windowsapps" in found.lower():
            continue
        return found

    if win:
        found = shutil.which("py")
        if found:
            return found
    return shutil.which("python3") or "python3"


def find_pythonw() -> str:
    """Prefer the matching GUI interpreter and fall back to a console interpreter."""
    if sys.platform != "win32":
        return find_python_cli()

    cli = find_python_cli()
    override = _env_exe("JARVIS_PYTHONW_EXE")
    venv = ROOT_DIR / ".venv" / "Scripts" / "pythonw.exe"
    for candidate in (override, venv):
        if candidate and _is_valid_win_python(candidate):
            return str(candidate)
    venv_cli = venv.with_name("python.exe")
    if _is_valid_win_python(venv_cli):
        return str(venv_cli)

    current = Path(sys.executable).with_name("pythonw.exe") if sys.executable else None
    for candidate in (Path(cli).with_name("pythonw.exe"), current):
        if candidate and _is_valid_win_python(candidate):
            return str(candidate)
    for name in ("pythonw", "pyw"):
        found = shutil.which(name)
        if found and _is_valid_win_python(Path(found)):
            return found
    return cli


# Existing callers use this spelling.
find_pythonw_gui = find_pythonw
