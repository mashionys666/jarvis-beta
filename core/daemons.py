"""Jarvis OS 零空转守护进程门禁（纯标准库 + core.*）：技能未点亮则绝不拉起对应后台服务."""

from __future__ import annotations

import shutil
from urllib.parse import urlsplit
from pathlib import Path

from core.settings import get_cloud_base_url, get_cloud_host, get_setting, get_ssh_key_path
from core.skill_registry import is_skill_lit


def _mobile_token(env_file: Path | None, config_file: Path | None) -> str:
    return get_setting("JARVIS_MOBILE_TOKEN", env_file=env_file, config_file=config_file)


def should_start_mobile_gateway(*, env_file: Path | None = None, config_file: Path | None = None) -> bool:
    return is_skill_lit("mobile.gateway") and bool(_mobile_token(env_file, config_file))


def should_start_ssh_tunnel(*, env_file: Path | None = None, config_file: Path | None = None) -> bool:
    if not is_skill_lit("cloud.relay"):
        return False
    if not get_cloud_host(env_file=env_file, config_file=config_file):
        return False
    key = get_ssh_key_path(env_file=env_file, config_file=config_file)
    return bool(key and key.is_file() and shutil.which("ssh"))


def should_start_wake_sentinel(*, env_file: Path | None = None, config_file: Path | None = None) -> bool:
    return (
        is_skill_lit("cloud.relay")
        and urlsplit(get_cloud_base_url(env_file=env_file, config_file=config_file)).scheme == "https"
        and bool(_mobile_token(env_file, config_file))
    )


def should_start_memory_sync() -> bool:
    return is_skill_lit("memory.sync")


def should_push_notifications() -> bool:
    return is_skill_lit("notify.push") or is_skill_lit("wechat.duplex")


def get_daemon_gates() -> dict[str, bool]:
    return {
        "mobile_gateway": should_start_mobile_gateway(),
        "ssh_tunnel": should_start_ssh_tunnel(),
        "wake_sentinel": should_start_wake_sentinel(),
        "memory_sync": should_start_memory_sync(),
        "push_notifications": should_push_notifications(),
    }
