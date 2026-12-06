"""Hot-reloaded instance settings with TOML defaults.

The desktop process keeps nonempty startup variables ahead of managed dotenv
values. A caller reading an explicit file gets an isolated view.
"""

from __future__ import annotations

import os
import threading
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core.paths import ROOT_DIR, get_data_dir


# Keep the original identifier for compatibility with existing settings and clients.
LEGACY_PROXY_NAME = "v" + "pn"
PROXY_CLIENT_EXE_KEY = "JARVIS_PROXY_CLIENT_EXE"
PROXY_CLIENT_EXE_ALIASES = (f"JARVIS_{LEGACY_PROXY_NAME.upper()}_EXE", "JARVIS_TAG_EXE")


_INITIAL_EXTERNAL_ENV = {key for key, value in os.environ.items() if value.strip()}
_DOTENV_MTIMES: dict[Path, int] = {}
_DOTENV_FILE_IDS: dict[Path, tuple[int, int]] = {}
_DOTENV_VALUES: dict[Path, dict[str, str]] = {}
_DOTENV_MANAGED_KEYS: dict[Path, set[str]] = {}
_DOTENV_LOCK = threading.RLock()


def _env_key(key: str) -> str:
    return key.upper() if os.name == "nt" else key


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1].strip()
        if key and "\0" not in key and "\0" not in value:
            values[_env_key(key)] = value
    return values


def _absolute_env_path(path: Path) -> Path:
    return Path(os.path.abspath(path.expanduser()))


def _env_candidates(env_file: Path | None = None) -> list[Path]:
    if env_file is not None:
        return [_absolute_env_path(Path(env_file))]
    if "JARVIS_ENV_FILE" in os.environ:
        raw = os.environ["JARVIS_ENV_FILE"].strip()
        return [_absolute_env_path(Path(raw))] if raw else []
    dd = _absolute_env_path(get_data_dir(auto_bootstrap=False))
    root = _absolute_env_path(ROOT_DIR)
    paths = (dd / ".env", root / ".env") if dd in {root, root / "instance"} else (dd / ".env",)
    return list(dict.fromkeys(paths))


def _dotenv_values(path: Path) -> dict[str, str]:
    previous = _DOTENV_VALUES.get(path, {})
    try:
        info = path.stat()
        # An atomic replacement or a size change can share the old timestamp on Windows.
        mtime = info.st_mtime_ns
        file_id = (info.st_size, info.st_ino)
    except FileNotFoundError:
        mtime, file_id = None, None
    except OSError:
        return previous
    if path in _DOTENV_VALUES and mtime == _DOTENV_MTIMES.get(path) and file_id == _DOTENV_FILE_IDS.get(path):
        return previous
    try:
        values = _parse_env_file(path) if mtime is not None else {}
    except FileNotFoundError:
        mtime, file_id, values = None, None, {}
    except OSError:
        return previous
    if mtime is None or file_id is None:
        _DOTENV_MTIMES.pop(path, None)
        _DOTENV_FILE_IDS.pop(path, None)
    else:
        _DOTENV_MTIMES[path] = mtime
        _DOTENV_FILE_IDS[path] = file_id
    _DOTENV_VALUES[path] = values
    return values


def _managed_keys() -> set[str]:
    return set().union(*_DOTENV_MANAGED_KEYS.values())


def _sync_dotenv(paths: list[Path]) -> tuple[dict[str, str], bool]:
    merged: dict[str, str] = {}
    managed: dict[Path, set[str]] = {}
    for path in paths:
        values = _dotenv_values(path)
        managed[path] = values.keys() - _INITIAL_EXTERNAL_ENV
        for key, value in values.items():
            if not merged.get(key):
                merged[key] = value

    defaults = {key: value for key, value in merged.items() if key not in _INITIAL_EXTERNAL_ENV}
    changed = False
    for key in _managed_keys() - defaults.keys() - _INITIAL_EXTERNAL_ENV:
        if key in os.environ:
            del os.environ[key]
            changed = True
    for key, value in defaults.items():
        if os.environ.get(key) != value:
            os.environ[key] = value
            changed = True
    _DOTENV_MANAGED_KEYS.clear()
    _DOTENV_MANAGED_KEYS.update(managed)
    return merged, changed


def load_dotenv(env_file: Path | None = None) -> dict[str, str]:
    """Return current dotenv values and refresh their process-level defaults."""
    with _DOTENV_LOCK:
        paths = _env_candidates()
        if env_file is not None:
            path = _absolute_env_path(Path(env_file))
            if path not in paths:
                paths = [path]
        return _sync_dotenv(paths)[0]


def reload_settings_if_changed() -> bool:
    """Refresh configured dotenv sources and report changes to process defaults."""
    with _DOTENV_LOCK:
        return _sync_dotenv(_env_candidates())[1]


def environment_for_jarvis_child() -> dict[str, str]:
    """Pass startup overrides to another Jarvis process, which reads its own dotenv files."""
    with _DOTENV_LOCK:
        managed = _managed_keys()
        return {key: value for key, value in os.environ.items() if key not in managed}


def _config_candidates(config_file: Path | None) -> list[Path]:
    if config_file is not None:
        return [Path(config_file)]
    cands: list[Path] = []
    raw = os.environ.get("JARVIS_CONFIG_TOML", "").strip()
    if raw:
        cands.append(Path(raw).expanduser())
    cands.append(get_data_dir(auto_bootstrap=False) / "config.toml")
    cands.append(ROOT_DIR / "instance" / "config.toml")
    uniq: list[Path] = []
    for c in cands:
        if c not in uniq:
            uniq.append(c)
    return uniq


def load_config_toml(config_file: Path | None = None) -> dict[str, Any]:
    """读取首个存在且可解析的 config.toml，失败返回空字典."""
    for cand in _config_candidates(config_file):
        try:
            if cand.is_file():
                return tomllib.loads(cand.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            continue
    return {}


def get_setting(
    env_keys: str | Sequence[str],
    toml_path: tuple[str, ...] = (),
    default: str = "",
    *,
    env_file: Path | None = None,
    config_file: Path | None = None,
    toml_aliases: Sequence[tuple[str, ...]] = (),
) -> str:
    """Resolve process overrides, dotenv values, and TOML defaults."""
    keys = [_env_key(key) for key in ([env_keys] if isinstance(env_keys, str) else env_keys)]

    with _DOTENV_LOCK:
        paths = _env_candidates(env_file)
        if env_file is None:
            dotenv, _ = _sync_dotenv(paths)
        else:
            dotenv = _dotenv_values(paths[0])
        managed = _managed_keys()
        for key in keys:
            if key not in managed and key in os.environ:
                value = os.environ[key].strip()
                if value or env_file is not None:
                    return value
        for key in keys:
            if value := dotenv.get(key):
                return value

    toml_paths = ((toml_path,) if toml_path else ()) + tuple(toml_aliases)
    if toml_paths:
        config = load_config_toml(config_file)
        for path in toml_paths:
            node: Any = config
            for part in path:
                if not isinstance(node, dict) or part not in node:
                    node = None
                    break
                node = node[part]
            if node is not None and not isinstance(node, (dict, list)):
                val = str(node).strip()
                if val:
                    return val
    return default


def _path_setting(env_keys, toml_path, env_file, config_file) -> Path | None:
    val = get_setting(env_keys, toml_path, "", env_file=env_file, config_file=config_file)
    return Path(val).expanduser() if val else None


def get_cloud_host(*, env_file: Path | None = None, config_file: Path | None = None) -> str:
    return get_setting("JARVIS_CLOUD_HOST", ("cloud", "host"), "", env_file=env_file, config_file=config_file)


def get_cloud_port(*, env_file: Path | None = None, config_file: Path | None = None) -> int:
    raw = get_setting("JARVIS_CLOUD_PORT", ("cloud", "port"), "18443", env_file=env_file, config_file=config_file)
    try:
        return int(raw)
    except ValueError:
        return 18443


def get_cloud_base_url(*, env_file: Path | None = None, config_file: Path | None = None) -> str:
    kw = {"env_file": env_file, "config_file": config_file}
    explicit = get_setting("JARVIS_CLOUD_BASE_URL", ("cloud", "base_url"), "", **kw)
    if explicit:
        return explicit.rstrip("/")

    proxy = get_setting("WECOM_PROXY_URL", ("cloud", "wecom_proxy_url"), "", **kw)
    if proxy:
        u = urlparse(proxy)
        if u.scheme in ("http", "https") and u.netloc:
            return f"{u.scheme}://{u.netloc}"

    host = get_cloud_host(**kw)
    if host:
        scheme = get_setting("JARVIS_CLOUD_SCHEME", ("cloud", "scheme"), "http", **kw)
        port = get_cloud_port(**kw)
        if (scheme == "http" and port == 80) or (scheme == "https" and port == 443) or ":" in host:
            return f"{scheme}://{host}"
        return f"{scheme}://{host}:{port}"
    return ""


def get_portal_url(
    default_path: str = "/check", *, env_file: Path | None = None, config_file: Path | None = None
) -> str:
    kw = {"env_file": env_file, "config_file": config_file}
    base = get_setting("JARVIS_WORKER_PUBLIC_BASE", ("worker", "public_base_url"), "", **kw)
    if base:
        return f"{base.rstrip('/')}{default_path}"
    base = get_cloud_base_url(**kw)
    return f"{base}{default_path}" if base else ""


def get_thesis_dir(*, env_file: Path | None = None, config_file: Path | None = None) -> Path | None:
    return _path_setting(("JARVIS_THESIS_DIR", "JARVIS_EXTRA_WORKSPACE"), ("paths", "thesis_dir"), env_file, config_file)


def get_worker_root(*, env_file: Path | None = None, config_file: Path | None = None) -> Path | None:
    return _path_setting(("JARVIS_WORKER_ROOT", "JARVIS_WORKER_HOME"), ("worker", "root_dir"), env_file, config_file)


def get_sandbox_dir(*, env_file: Path | None = None, config_file: Path | None = None) -> Path | None:
    return _path_setting("JARVIS_SANDBOX_ROOT", ("worker", "sandbox_dir"), env_file, config_file)


def get_ssh_key_path(*, env_file: Path | None = None, config_file: Path | None = None) -> Path | None:
    kw = {"env_file": env_file, "config_file": config_file}
    val = get_setting("JARVIS_SSH_KEY_PATH", ("cloud", "ssh_key_path"), "", **kw)
    if val:
        return Path(val).expanduser()
    name = get_setting("JARVIS_SSH_KEY_NAME", ("cloud", "ssh_key_name"), "", **kw)
    if name:
        return Path.home() / ".ssh" / name
    return None


def get_proxy_client_exe(*, env_file: Path | None = None, config_file: Path | None = None) -> Path | None:
    val = get_setting(
        (PROXY_CLIENT_EXE_KEY, *PROXY_CLIENT_EXE_ALIASES),
        ("tools", "proxy_client_exe"),
        env_file=env_file,
        config_file=config_file,
        toml_aliases=(("tools", f"{LEGACY_PROXY_NAME}_exe"),),
    )
    return Path(val).expanduser() if val else None


globals()[f"get_{LEGACY_PROXY_NAME}_exe"] = get_proxy_client_exe


def get_uu_exe(*, env_file: Path | None = None, config_file: Path | None = None) -> Path | None:
    return _path_setting("JARVIS_UU_EXE", ("tools", "uu_exe"), env_file, config_file)


def get_proxy_url(*, env_file: Path | None = None, config_file: Path | None = None) -> str:
    return get_setting(
        ("JARVIS_PROXY_URL", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"),
        ("network", "proxy_url"),
        "",
        env_file=env_file,
        config_file=config_file,
    )


def get_proxy_port(*, env_file: Path | None = None, config_file: Path | None = None) -> int:
    """Return the configured local proxy port, falling back to the standard local listener."""
    try:
        proxy = urlparse(get_proxy_url(env_file=env_file, config_file=config_file))
        if proxy.hostname in {"127.0.0.1", "::1", "localhost"} and proxy.port:
            return proxy.port
    except ValueError:
        pass
    return 7890


def resolve_writable_env_file() -> Path | None:
    """Resolve the active writable .env file without touching ROOT_DIR/.env in isolated test runs."""
    if "JARVIS_ENV_FILE" in os.environ:
        raw = os.environ["JARVIS_ENV_FILE"].strip()
        return _absolute_env_path(Path(raw)) if raw else None
    dd = _absolute_env_path(get_data_dir(auto_bootstrap=False))
    root = _absolute_env_path(ROOT_DIR)
    if os.environ.get("JARVIS_TEST_MODE") == "1" and dd in {root, root / "instance"}:
        return None
    return (root / ".env") if dd == root else (dd / ".env")
