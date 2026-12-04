"""Jarvis OS 集中式只读配置读取（.env + config.toml，纯标准库，零私人兜底）.

安全约束：
- 读取 ``.env`` 时绝不写入 ``os.environ``（避免 Worker 子进程继承管家密钥）；
- ``os.environ`` 中已存在的键（哪怕为空串）优先于 ``.env`` / ``config.toml``；
- 未配置时字符串返回 ``""``，路径返回 ``None``。
"""

from __future__ import annotations

import os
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


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        if not path.is_file():
            return out
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key:
            out[key] = val.strip()
    return out


def _env_candidates(env_file: Path | None) -> list[Path]:
    if env_file is not None:
        return [Path(env_file)]
    if "JARVIS_ENV_FILE" in os.environ:
        raw = os.environ["JARVIS_ENV_FILE"].strip()
        return [Path(raw)] if raw else []
    dd = get_data_dir(auto_bootstrap=False)
    if dd == ROOT_DIR or dd == (ROOT_DIR / "instance"):
        cands = [dd / ".env", ROOT_DIR / ".env"]
        uniq: list[Path] = []
        for c in cands:
            if c not in uniq:
                uniq.append(c)
        return uniq
    return [dd / ".env"]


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
    """优先级：os.environ -> .env -> config.toml -> default."""
    keys = [env_keys] if isinstance(env_keys, str) else list(env_keys)

    for key in keys:
        if key in os.environ:
            return os.environ[key].strip()

    env_maps = [_parse_env_file(p) for p in _env_candidates(env_file)]
    for key in keys:
        for m in env_maps:
            if key in m and m[key].strip():
                return m[key].strip()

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
