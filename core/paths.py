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
from pathlib import Path

ROOT_DIR: Path = Path(__file__).resolve().parent.parent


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


def get_butler_runtime_dir(data_dir: Path | None = None) -> Path:
    """Return the resolved Butler runtime directory outside the engine tree."""
    root = ROOT_DIR.resolve()
    override = os.environ.get("JARVIS_BUTLER_RUNTIME_DIR", "").strip()
    if override:
        target = Path(override)
    else:
        base = require_plain_path(data_dir) if data_dir is not None else None
        if base is not None and not base.is_relative_to(root):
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
                from core.bootstrap import ensure_instance_initialized

                ensure_instance_initialized(target)
        return target

    inst = ROOT_DIR / "instance"
    if is_instance_initialized(inst):
        return inst

    if (ROOT_DIR / "memory" / "profile.md").is_file():
        return ROOT_DIR

    if auto_bootstrap:
        from core.bootstrap import ensure_instance_initialized

        ensure_instance_initialized(inst)
    return inst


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


def find_pythonw_gui() -> str:
    """发现无控制台 GUI 解释器（pythonw），失败时回退到 CLI 解释器."""
    p = _env_exe("JARVIS_PYTHONW_EXE")
    if p:
        return str(p)

    if sys.platform == "win32":
        candidates: list[Path] = [ROOT_DIR / ".venv" / "Scripts" / "pythonw.exe"]
        if sys.executable:
            candidates.append(Path(sys.executable).with_name("pythonw.exe"))
        for c in candidates:
            if _is_valid_win_python(c):
                return str(c)
        for name in ("pythonw", "pyw"):
            found = shutil.which(name)
            if found and _is_valid_win_python(Path(found)):
                return found

    return find_python_cli()
