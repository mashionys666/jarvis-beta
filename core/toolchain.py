"""Location, inventory, and cleanup for Jarvis-managed command-line tools."""

from __future__ import annotations

import ntpath
import os
import re
import shutil
import stat
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir, require_plain_path

_ENV_REFERENCE = re.compile(r"%([^%]+)%")


def get_managed_toolchain_dir(data_dir: Path | str | None = None) -> Path:
    return (Path(data_dir) if data_dir else get_data_dir(auto_bootstrap=False)) / "toolchain"


def managed_npm_prefix(data_dir: Path | str | None = None) -> Path:
    return get_managed_toolchain_dir(data_dir) / "npm"


def managed_npm_cache(data_dir: Path | str | None = None) -> Path:
    return get_managed_toolchain_dir(data_dir) / "npm-cache"


def managed_npm_bin_dir(data_dir: Path | str | None = None) -> Path:
    return managed_npm_prefix(data_dir) / "node_modules" / ".bin"


def _windows_registry_paths() -> list[str]:
    import winreg

    paths = []
    for hive, subkey in (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    ):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, _ = winreg.QueryValueEx(key, "Path")
        except OSError:
            continue
        if isinstance(value, str):
            paths.append(value)
    return paths


def _expand_windows_vars(value: str, env: Mapping[str, str]) -> str:
    return _ENV_REFERENCE.sub(lambda match: env.get(match[1].upper(), match[0]), value)


def refresh_windows_path_env(
    env: dict[str, str] | None = None,
    data_dir: Path | str | None = None,
) -> dict[str, str]:
    """Refresh this process and a caller's child environment from live Windows PATH sources."""
    refreshed = dict(os.environ) if env is None else env
    if os.name != "nt":
        return refreshed

    values = {key.upper(): value for key, value in os.environ.items()}
    values.update((key.upper(), value) for key, value in refreshed.items())
    managed: list[str] = []
    try:
        root = _plain_toolchain_dir(data_dir)
        for directory in (root / "node", managed_npm_prefix(root.parent), managed_npm_bin_dir(root.parent)):
            if require_plain_path(directory).is_dir():
                managed.append(str(directory))
    except (OSError, RuntimeError, ValueError):
        pass
    known = (
        r"%ProgramW6432%\nodejs",
        r"%ProgramFiles%\nodejs",
        r"%ProgramFiles(x86)%\nodejs",
        r"%LOCALAPPDATA%\Programs\nodejs",
        r"D:\nodejs",
        r"D:\Program Files\nodejs",
        r"%NVM_SYMLINK%",
        r"%APPDATA%\npm",
    )
    sources = [*managed, values.get("PATH", ""), *_windows_registry_paths()]
    for candidate in known:
        directory = Path(_expand_windows_vars(candidate, values))
        try:
            if directory.is_absolute() and directory.is_dir():
                sources.append(str(directory))
        except OSError:
            continue
    entries: dict[str, str] = {}
    for source in sources:
        for part in _expand_windows_vars(source, values).split(os.pathsep):
            if directory := part.strip().strip('"'):
                entries.setdefault(ntpath.normcase(ntpath.normpath(directory)), directory)

    path = os.pathsep.join(entries.values())
    for key in tuple(refreshed):
        if key != "PATH" and key.upper() == "PATH":
            del refreshed[key]
    refreshed["PATH"] = path
    os.environ["PATH"] = path
    return refreshed


def find_node_exe(data_dir: Path | str | None = None, *, env: dict[str, str] | None = None) -> str | None:
    path = refresh_windows_path_env(env, data_dir).get("PATH", "")
    if os.name == "nt":
        return (
            _find_managed_node_tool("node.exe", data_dir)
            or shutil.which("node.exe", path=path)
            or shutil.which("node", path=path)
        )
    return shutil.which("node", path=path)


def find_npm_cmd(data_dir: Path | str | None = None, *, env: dict[str, str] | None = None) -> str | None:
    path = refresh_windows_path_env(env, data_dir).get("PATH", "")
    if os.name == "nt":
        return (
            _find_managed_node_tool("npm.cmd", data_dir)
            or shutil.which("npm.cmd", path=path)
            or shutil.which("npm", path=path)
        )
    return shutil.which("npm.cmd", path=path) or shutil.which("npm", path=path)


def _plain_toolchain_dir(data_dir: Path | str | None) -> Path:
    # Data-directory discovery resolves its environment override. Check the raw path first.
    override = data_dir or os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        require_plain_path(Path(override))
    path = get_managed_toolchain_dir(data_dir)
    root = require_plain_path(path)
    if root != require_plain_path(path.parent) / "toolchain":
        raise ValueError("Invalid managed toolchain path")
    return root


def _managed_file(root: Path, path: Path) -> Path:
    path = path.expanduser().absolute()
    if not path.is_relative_to(root):
        raise ValueError("Path is outside the managed toolchain")
    require_plain_path(path.parent)
    # npm uses regular shims on Windows and symlinks to package files on Unix.
    target = require_plain_path(path) if os.name == "nt" else path.resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise ValueError("Invalid managed tool file")
    return path


def _find_managed_node_tool(name: str, data_dir: Path | str | None) -> str | None:
    try:
        root = _plain_toolchain_dir(data_dir)
        return str(_managed_file(root, root / "node" / name))
    except (OSError, RuntimeError, ValueError):
        return None


def find_managed_codex_cmd(data_dir: Path | str | None = None) -> list[str] | None:
    try:
        root = _plain_toolchain_dir(data_dir)
        if os.name == "nt":
            entry = managed_npm_prefix(root.parent) / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            if entry.is_file():
                entry = _managed_file(root, entry)
                if node := find_node_exe(data_dir=root.parent):
                    return [node, str(entry)]
        shim = managed_npm_bin_dir(root.parent) / ("codex.cmd" if os.name == "nt" else "codex")
        return [str(_managed_file(root, shim))]
    except (OSError, RuntimeError, ValueError):
        return None


def _toolchain_lock(root: Path):
    # Keep the lock beside the tree so a purge on Windows can remove the tree.
    return file_lock(require_plain_path(root.with_name(".toolchain.lock.tmp")))


def record_managed_tool(name: str, path: Path | str, installer: str,
                        data_dir: Path | str | None = None) -> dict:
    """Record a command in the atomic, instance-local toolchain manifest."""
    with managed_tool_update(data_dir) as inventory:
        return inventory.record(name, Path(path), installer)


class _ManagedToolInventory:
    def __init__(self, root: Path):
        self.root = root

    def record(self, name: str, path: Path, installer: str) -> dict:
        return _record_managed_tool(self.root, name, path, installer)

    def forget(self, *names: str) -> None:
        path = require_plain_path(self.root / "manifest.json")
        if path.exists():
            manifest = read_json(path, {"version": 1, "tools": {}})
            for name in names:
                manifest["tools"].pop(name, None)
            write_json(path, manifest)


@contextmanager
def managed_tool_update(data_dir: Path | str | None = None):
    """Serialize changes to managed files and inventory with other installers and purge."""
    root = _plain_toolchain_dir(data_dir)
    with _toolchain_lock(root):
        yield _ManagedToolInventory(_plain_toolchain_dir(root.parent))


def _record_managed_tool(root: Path, name: str, path: Path, installer: str) -> dict:
    relative = _managed_file(root, path).relative_to(root).as_posix()
    manifest_path = require_plain_path(root / "manifest.json")
    manifest = read_json(manifest_path, {"version": 1, "tools": {}})
    if not isinstance(manifest.get("tools"), dict):
        raise ValueError("Invalid managed toolchain manifest")
    manifest["tools"][name] = {"path": relative, "installer": installer}
    write_json(manifest_path, manifest)
    return manifest


def _tree_size(root: Path, *, for_install: bool = False) -> int:
    size = 0
    pending = [root]
    while pending:
        directory = require_plain_path(pending.pop())
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                symlink = stat.S_ISLNK(info.st_mode)
                reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                if symlink or reparse:
                    if for_install:
                        if os.name == "nt" or not Path(entry.path).resolve().is_relative_to(root):
                            raise ValueError("Unsafe link in managed npm directory")
                    elif reparse and not symlink and info.st_reparse_tag != stat.IO_REPARSE_TAG_MOUNT_POINT:
                        raise ValueError("Unsupported reparse point in managed toolchain")
                elif stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    if for_install and info.st_nlink > 1:
                        raise ValueError("Hard link in managed npm directory")
                    size += info.st_size
    return size


@contextmanager
def managed_npm_install_dirs(data_dir: Path | str | None = None):
    """Hold the toolchain lock while npm writes to its local prefix and cache."""
    root = _plain_toolchain_dir(data_dir)
    with _toolchain_lock(root):
        root = _plain_toolchain_dir(root.parent)
        prefix = require_plain_path(managed_npm_prefix(root.parent))
        cache = require_plain_path(managed_npm_cache(root.parent))
        for directory in (prefix, cache):
            if directory.exists():
                _tree_size(directory, for_install=True)
        for directory in (prefix, cache):
            directory.mkdir(parents=True, exist_ok=True)
        yield prefix, cache
        if cmd := find_managed_codex_cmd(root.parent):
            _record_managed_tool(root, "codex", Path(cmd[-1]), "npm")


def purge_managed_toolchain(data_dir: Path | str | None = None, dry_run: bool = False) -> dict:
    """Preview or delete the one managed subtree, treating junctions and links as leaves."""
    result = {
        "ok": True, "dry_run": dry_run, "path": "",
        "exists": False, "purged": False, "bytes": 0,
    }
    try:
        root = _plain_toolchain_dir(data_dir)
        result.update(path=str(root), exists=root.exists())
        if not result["exists"]:
            return result
        if not root.is_dir():
            raise ValueError("Managed toolchain is not a directory")
        if dry_run:
            result["bytes"] = _tree_size(root)
            return result
        with _toolchain_lock(root):
            root = _plain_toolchain_dir(root.parent)
            if root.exists():
                result["bytes"] = _tree_size(root)
                # Python 3.11+ rmtree unlinks nested Windows junctions without entering them.
                shutil.rmtree(_plain_toolchain_dir(root.parent))
                result["purged"] = True
    except (OSError, RuntimeError, ValueError) as exc:
        result.update(ok=False, error=str(exc))
    return result
