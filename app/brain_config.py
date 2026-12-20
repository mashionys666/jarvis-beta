"""Jarvis 动态大脑供应池、多协议通用 API 运行器与热重载路由配置中心。

核心职责：
1. 管理 `app/.brain_config.json`（原子写入 + `<0.05ms` mtime 热重载缓存，改完下一轮对话零重启生效）；
2. 统一管理 5 大内置渠道（`agy` / `codex` / `watergate_openai` / `watergate_gemini` / `domestic`）
   与无限个自定义第三方 API 渠道（支持 `openai` / `openai_responses` / `anthropic` / `gemini` 协议）；
3. 提供安全 `.env` 键值原子更新器（100% 保留原有注释、空行与无关配置）及 API Key 严密脱敏；
4. 提供 `CustomApiRunner`（支持多模态 Base64 看图、文档附件提取、按域名分流代理）与实测连通器。
"""

from __future__ import annotations

import asyncio as asyncio
import base64 as base64
import copy
import json
import mimetypes as mimetypes
import os
import re
import shutil
import socket as socket
import subprocess as subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import (  # noqa: E402
    ENV_FILE,
    build_cold_start_prompt as build_cold_start_prompt,
    load_dotenv as load_dotenv,
)
from app.doc_extract import extract_attachment_file as extract_attachment_file  # noqa: E402
from app.game_guard import (  # noqa: E402
    clear_agy_auth_breaker as clear_agy_auth_breaker,
    detect_local_proxy_url as detect_local_proxy_url,
    inspect_agy_credential_metadata,
    is_agy_auth_tripped,
    resolve_working_proxy_env as resolve_working_proxy_env,
    run_agy_sync as run_agy_sync,
    win_subprocess_kwargs as win_subprocess_kwargs,
)
from app.http_providers import (  # noqa: E402
    _encode_image_attachment as _encode_image_attachment,
    _normalize_anthropic_messages_url as _normalize_anthropic_messages_url,
    _normalize_anthropic_models_url as _normalize_anthropic_models_url,
    _normalize_gemini_generate_url as _normalize_gemini_generate_url,
    _normalize_gemini_models_url as _normalize_gemini_models_url,
    _normalize_openai_chat_url as _normalize_openai_chat_url,
    _normalize_openai_models_url as _normalize_openai_models_url,
    _normalize_openai_responses_url as _normalize_openai_responses_url,
    _resolve_api_credentials_for_spec as _resolve_api_credentials_for_spec,
    build_protocol_request as build_protocol_request,
    build_smart_openers as build_smart_openers,
    CustomApiRunner as CustomApiRunner,
    execute_protocol_call_sync as execute_protocol_call_sync,
    fetch_provider_models as fetch_provider_models,
    parse_protocol_response as parse_protocol_response,
    should_use_proxy as should_use_proxy,
    test_provider_connectivity as test_provider_connectivity,
)
from app import model_sync, subscription_settings  # noqa: E402
from app.model_sync import CACHE_FILE as MODEL_CACHE_FILE, DEFAULT_TIERS, _derive_tiers, _version_key, get_model_tiers  # noqa: E402
from core.paths import get_data_dir  # noqa: E402
from core.settings import get_cloud_host  # noqa: E402
from core.toolchain import (  # noqa: E402
    cli_present,
    find_managed_codex_cmd,
    find_node_exe,
    managed_npm_bin_dir,
    refresh_windows_path_env,
)

APP_DIR = Path(__file__).resolve().parent
BRAIN_CONFIG_FILE = APP_DIR / ".brain_config.json"
_INIT_BRAIN_CONFIG_FILE = BRAIN_CONFIG_FILE


def resolve_brain_config_path(config_path: Path | None = None) -> Path:
    """解析 brain_config 路径：显式参数 > 被 patch 的模块常量 > 私有仓库 app/.brain_config.json > 数据目录 brain_config.json。"""
    if config_path is not None:
        return Path(config_path)
    if BRAIN_CONFIG_FILE != _INIT_BRAIN_CONFIG_FILE:
        return BRAIN_CONFIG_FILE
    dd = get_data_dir(auto_bootstrap=False)
    if dd == ROOT_DIR:
        return APP_DIR / ".brain_config.json"
    return dd / "brain_config.json"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_VISION_IMAGE_BYTES = 12 * 1024 * 1024

SAFE_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
ENV_LINE_KEY_RE = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*=.*)$")

DOMESTIC_HOST_KEYWORDS: tuple[str, ...] = (
    ".cn",
    "deepseek",
    "siliconflow",
    "bigmodel",
    "aliyuncs",
    "dashscope",
    "moonshot",
    "volces",
    "baidubce",
    "minimaxi",
    "stepfun",
    "lingyiwanwu",
    "zhipuai",
    "hunyuan",
    "127.0.0.1",
    "localhost",
    "::1",
)

PROVIDER_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "template_id": "siliconflow",
        "id": "custom_siliconflow",
        "name": "硅基流动 SiliconFlow",
        "aliases": ["硅基", "硅基流动", "siliconflow", "sf"],
        "protocol": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "use_proxy": "direct",
        "models": [
            "deepseek-ai/DeepSeek-V3",
            "deepseek-ai/DeepSeek-R1",
            "Qwen/Qwen2.5-72B-Instruct",
        ],
    },
    {
        "template_id": "openrouter",
        "id": "custom_openrouter",
        "name": "OpenRouter",
        "aliases": ["openrouter", "or"],
        "protocol": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "use_proxy": "proxy",
        "models": [
            "openai/gpt-4.1",
            "anthropic/claude-sonnet-4",
            "google/gemini-2.5-pro",
        ],
    },
    {
        "template_id": "dashscope",
        "id": "custom_dashscope",
        "name": "阿里云百炼 DashScope",
        "aliases": ["百炼", "通义", "千问", "dashscope", "qwen"],
        "protocol": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "use_proxy": "direct",
        "models": ["qwen-max", "qwen-plus", "qwen-turbo"],
    },
    {
        "template_id": "kimi",
        "id": "custom_kimi",
        "name": "月之暗面 Kimi",
        "aliases": ["kimi", "月之暗面", "moonshot"],
        "protocol": "openai",
        "base_url": "https://api.moonshot.cn/v1",
        "use_proxy": "direct",
        "models": ["kimi-k2-0711-preview", "moonshot-v1-auto"],
    },
    {
        "template_id": "deepseek_custom",
        "id": "custom_deepseek",
        "name": "DeepSeek 官方",
        "aliases": ["deepseek官方"],
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "use_proxy": "direct",
        "models": ["deepseek-flash", "deepseek-v4-pro"],
    },
    {
        "template_id": "openai_official",
        "id": "custom_openai",
        "name": "OpenAI 官方 API",
        "aliases": ["openai官方"],
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "use_proxy": "proxy",
        "models": ["gpt-4.1", "gpt-4.1-mini", "o4-mini"],
    },
    {
        "template_id": "anthropic_claude",
        "id": "custom_anthropic",
        "name": "Anthropic Claude 官方/兼容",
        "aliases": ["claude中转", "anthropic", "claude-api"],
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com",
        "use_proxy": "proxy",
        "models": ["claude-sonnet-4-20250514", "claude-opus-4-20250514"],
    },
    {
        "template_id": "gemini_studio",
        "id": "custom_gemini_studio",
        "name": "Google Gemini AI Studio API",
        "aliases": ["aistudio", "gemini-api"],
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "use_proxy": "proxy",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
    },
    {
        "template_id": "newapi_relay",
        "id": "custom_relay",
        "name": "自定义中转站 (NewAPI/OneAPI)",
        "aliases": ["中转", "中转站", "relay", "oneapi", "newapi"],
        "protocol": "openai",
        "base_url": "https://",
        "use_proxy": "auto",
        "models": [],
    },
    {
        "template_id": "openai_responses_relay",
        "id": "custom_responses_relay",
        "name": "OpenAI Responses 中转 (Sub2API/Codex)",
        "aliases": ["sub2api", "responses", "codex中转"],
        "protocol": "openai_responses",
        "base_url": "https://",
        "use_proxy": "auto",
        "models": ["gpt-6.2-sol", "gpt-6.2-astra"],
    },
)

BRAIN_SLOT_DEFINITIONS: tuple[dict[str, str], ...] = (
    {
        "slot": "fast",
        "title": "日常沟通",
        "subtitle": "短句问答、日常交流与快速响应（遇难题支持自动升档）",
    },
    {
        "slot": "research",
        "title": "细致调研",
        "subtitle": "看图识屏、资料检索、文档理解与常规方案梳理",
    },
    {
        "slot": "research_deep",
        "title": "深度分析",
        "subtitle": "长文综述、长篇学术与技术报告精修、严谨方案推演",
    },
    {
        "slot": "workload",
        "title": "工程编码",
        "subtitle": "业务逻辑编码、批处理脚本、排错调试与超长上下文",
    },
    {
        "slot": "apex",
        "title": "复杂工程",
        "subtitle": "跨模块架构攻坚、复杂系统重构与高难度深度推演",
    },
    {
        "slot": "fallback",
        "title": "异常保底",
        "subtitle": "远端限流、网络异常或全屏免打扰时的直连兜底",
    },
)

VALID_SLOT_NAMES: frozenset[str] = frozenset(d["slot"] for d in BRAIN_SLOT_DEFINITIONS)
VALID_PROTOCOLS: frozenset[str] = frozenset({"openai", "openai_responses", "anthropic", "gemini"})
VALID_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh"})
VALID_PROXY_MODES: frozenset[str] = frozenset({"auto", "direct", "proxy"})

_CONFIG_LOCK = threading.RLock()
_CACHED_MTIME_NS: int = -1
_CACHED_PATH: Path | None = None
_CACHED_CONFIG: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# 1. 密钥脱敏与安全 .env 原位原子更新
# ---------------------------------------------------------------------------
def mask_api_key(raw_key: str | None) -> str:
    """将任意密钥脱敏为 `sk-****abcd` 格式，绝不暴露完整明文。"""
    k = (raw_key or "").strip()
    if not k:
        return ""
    if len(k) <= 6:
        return "****"
    if len(k) <= 10:
        return f"{k[:2]}****{k[-2:]}"
    low = k.lower()
    if low.startswith("sk-ant-"):
        return f"{k[:7]}****{k[-4:]}"
    if low.startswith("sk-"):
        return f"{k[:3]}****{k[-4:]}"
    return f"{k[:3]}****{k[-4:]}"


def is_masked_or_keep(val: str | None) -> bool:
    if val is None:
        return True
    s = val.strip()
    return s == "__KEEP__" or "****" in s


def scrub_secret(text: str, *secrets_to_hide: str | None) -> str:
    """从异常消息或响应摘要中抹除可能回显的明文密钥。"""
    out = str(text or "")
    for sec in secrets_to_hide:
        s = (sec or "").strip()
        if s and len(s) >= 6 and s in out:
            out = out.replace(s, mask_api_key(s))
    return out


def _parse_single_dotenv(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        ks = k.strip()
        if ks.startswith("export "):
            ks = ks[7:].strip()
        vs = v.strip().strip('"').strip("'")
        if ks:
            result[ks] = vs
    return result


def read_dotenv_map(env_path: Path = ENV_FILE) -> dict[str, str]:
    """实时解析 `.env` 最新键值（兼容开源版 instance/.env 与根目录 .env 合并视图）。"""
    if Path(env_path).resolve() != Path(ENV_FILE).resolve():
        return _parse_single_dotenv(Path(env_path))
    if "JARVIS_ENV_FILE" in os.environ:
        raw = os.environ["JARVIS_ENV_FILE"].strip()
        return _parse_single_dotenv(Path(raw)) if raw else {}
    dd = get_data_dir(auto_bootstrap=False)
    if dd == ROOT_DIR:
        return _parse_single_dotenv(ENV_FILE)
    if dd == ROOT_DIR / "instance":
        merged = _parse_single_dotenv(ENV_FILE)
        for k, v in _parse_single_dotenv(dd / ".env").items():
            if v or k not in merged:
                merged[k] = v
        return merged
    return _parse_single_dotenv(dd / ".env")


def _format_env_value(val: str) -> str:
    clean = re.sub(r"[\r\n\x00]", "", str(val))
    if not clean:
        return ""
    if any(ch in clean for ch in ("#", '"', "'")) or clean != clean.strip():
        escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return clean


def update_dotenv_vars(
    updates: Mapping[str, str | None],
    *,
    env_path: Path = ENV_FILE,
    update_environ: bool = True,
) -> None:
    """原位原子更新 `.env` 指定键值，100% 保留全部注释、空行、顺序与其他无关配置。"""
    if not updates:
        return
    normalized: dict[str, str] = {}
    for k, v in updates.items():
        ks = str(k or "").strip()
        if not ks or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", ks):
            continue
        normalized[ks] = "" if v is None else str(v).strip()
    if not normalized:
        return

    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()

    seen: set[str] = set()
    out_lines: list[str] = []
    for raw_ln in existing_lines:
        m = ENV_LINE_KEY_RE.match(raw_ln)
        if m:
            prefix, key_name, _rest = m.group(1), m.group(2), m.group(3)
            if key_name in normalized:
                if key_name not in seen:
                    out_lines.append(f"{prefix}{key_name}={_format_env_value(normalized[key_name])}")
                    seen.add(key_name)
                continue
        out_lines.append(raw_ln)

    missing = [k for k in normalized if k not in seen]
    if missing:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        for k in missing:
            out_lines.append(f"{k}={_format_env_value(normalized[k])}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = env_path.with_name(f".{env_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    os.replace(tmp_path, env_path)

    if update_environ:
        load_dotenv(env_path)



# ---------------------------------------------------------------------------
# 2. 热重载配置存储 (app/.brain_config.json)
# ---------------------------------------------------------------------------
RESPONSE_STYLES = frozenset({"adaptive", "concise", "detailed"})


def _response_style(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in RESPONSE_STYLES else "adaptive"


def _default_config_dict() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": 0.0,
        "active_preset": "system_default",
        "response_style": "adaptive",
        "builtin_overrides": {},
        "subscription_fallback": {},
        "custom_providers": [],
        "routing_slots": {},
    }


def normalize_provider_slug(raw_id: str, fallback_name: str = "") -> str:
    base = (raw_id or "").strip().lower()
    if base.startswith("custom:"):
        base = base[len("custom:") :]
    base = SAFE_SLUG_RE.sub("_", base).strip("_-")
    if not base and fallback_name:
        ascii_part = SAFE_SLUG_RE.sub("_", fallback_name.lower()).strip("_-")
        base = ascii_part or f"prov_{int(time.time()) % 100000}"
    if not base:
        base = f"prov_{int(time.time()) % 100000}"
    if not base.startswith("custom_"):
        base = f"custom_{base}"
    return base[:48]


def _sanitize_custom_provider(raw: Mapping[str, Any], existing_key: str = "") -> dict[str, Any]:
    name = str(raw.get("name") or "").strip()[:64] or "自定义 API"
    slug = normalize_provider_slug(str(raw.get("id") or ""), name)
    protocol = str(raw.get("protocol") or "openai").strip().lower()
    if protocol not in VALID_PROTOCOLS:
        protocol = "openai"
    base_url = str(raw.get("base_url") or "").strip().rstrip("/")
    use_proxy = str(raw.get("use_proxy") or "auto").strip().lower()
    if use_proxy not in VALID_PROXY_MODES:
        use_proxy = "auto"
    enabled = bool(raw.get("enabled", True))

    raw_key = raw.get("api_key")
    if bool(raw.get("clear_key")):
        api_key = ""
    elif is_masked_or_keep(str(raw_key) if raw_key is not None else None):
        api_key = existing_key
    else:
        api_key = re.sub(r"[\r\n\x00]", "", str(raw_key or "").strip())

    raw_models = raw.get("models")
    models: list[str] = []
    if isinstance(raw_models, str):
        parts = [x.strip() for x in re.split(r"[,，\n;]+", raw_models) if x.strip()]
        models = list(dict.fromkeys(parts))
    elif isinstance(raw_models, Sequence):
        parts = [str(x).strip() for x in raw_models if str(x).strip()]
        models = list(dict.fromkeys(parts))

    default_model = str(raw.get("default_model") or "").strip()
    if not default_model and models:
        default_model = models[0]
    if default_model and default_model not in models:
        models.insert(0, default_model)

    raw_aliases = raw.get("aliases")
    aliases: list[str] = []
    if isinstance(raw_aliases, str):
        aliases = [x.strip() for x in re.split(r"[,，\s;]+", raw_aliases) if x.strip()]
    elif isinstance(raw_aliases, Sequence):
        aliases = [str(x).strip() for x in raw_aliases if str(x).strip()]

    return {
        "id": slug,
        "name": name,
        "aliases": list(dict.fromkeys(aliases))[:12],
        "enabled": enabled,
        "protocol": protocol,
        "base_url": base_url,
        "api_key": api_key,
        "models": models[:60],
        "default_model": default_model,
        "use_proxy": use_proxy,
    }


def _sanitize_slot_target(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, Mapping):
        return None
    prov = str(raw.get("provider_id") or raw.get("provider") or "").strip()
    if not prov or prov.lower() == "none":
        return None
    model = str(raw.get("model") or "").strip()
    effort = str(raw.get("effort") or "medium").strip().lower()
    if prov == "agy" and model:
        m_baked = re.search(r"\(\s*(xhigh|high|medium|low)\s*\)\s*$|-(xhigh|high|medium|low)\s*$", model.lower())
        if m_baked:
            effort = (m_baked.group(1) or m_baked.group(2) or effort).lower()
    if effort not in VALID_EFFORTS:
        effort = "medium"
    target = {"provider_id": prov, "model": model, "effort": effort}
    if raw.get("model_policy") in ("auto", "pinned"):
        target["model_policy"] = raw["model_policy"]
    return target


def _apply_preset_policy(slots, preset):
    """Keep explicit pins. Older generated presets had no policy field."""
    if preset in ("default_dual_oauth", "dec08_post_gpt", "pure_api"):
        for slot in slots.values():
            for target in slot.values():
                if target:
                    target.setdefault("model_policy", "auto")
    return slots


def _sanitize_routing_slots(raw_slots: Any, *, accept_style: bool = True) -> dict[str, Any]:
    if not isinstance(raw_slots, Mapping):
        return {}
    # The existing Cockpit routing handler forwards only this object to the writer.
    if accept_style and set(raw_slots) == {"response_style"}:
        return {"response_style": _response_style(raw_slots["response_style"])}
    cleaned: dict[str, dict[str, Any]] = {}
    for slot_name, slot_cfg in raw_slots.items():
        s_key = str(slot_name or "").strip()
        if s_key not in VALID_SLOT_NAMES or not isinstance(slot_cfg, Mapping):
            continue
        primary = _sanitize_slot_target(slot_cfg.get("primary"))
        if primary is None:
            continue
        fb1 = _sanitize_slot_target(slot_cfg.get("fallback_1"))
        fb2 = _sanitize_slot_target(slot_cfg.get("fallback_2"))
        cleaned[s_key] = {
            "primary": primary,
            "fallback_1": fb1,
            "fallback_2": fb2,
        }
    return cleaned


def get_brain_config(config_path: Path | None = None) -> dict[str, Any]:
    """<0.05ms mtime 热重载读取大脑配置（文件不存在时返回零开销默认空结构）。"""
    global _CACHED_MTIME_NS, _CACHED_PATH, _CACHED_CONFIG
    target = resolve_brain_config_path(config_path)
    with _CONFIG_LOCK:
        try:
            st = target.stat()
        except OSError:
            if _CACHED_PATH == target:
                _CACHED_MTIME_NS = -1
                _CACHED_CONFIG = {}
            return _default_config_dict()

        if _CACHED_PATH == target and st.st_mtime_ns == _CACHED_MTIME_NS and _CACHED_CONFIG:
            return copy.deepcopy(_CACHED_CONFIG)

        try:
            raw = json.loads(target.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            raw = {}

        cfg = _default_config_dict()
        cfg["version"] = int(raw.get("version") or 1)
        cfg["updated_at"] = float(raw.get("updated_at") or 0.0)
        cfg["active_preset"] = str(raw.get("active_preset") or "system_default")
        cfg["builtin_overrides"] = (
            dict(raw["builtin_overrides"]) if isinstance(raw.get("builtin_overrides"), Mapping) else {}
        )
        raw_list = raw.get("custom_providers")
        if isinstance(raw_list, list):
            cfg["custom_providers"] = [
                _sanitize_custom_provider(item, str(item.get("api_key") or ""))
                for item in raw_list
                if isinstance(item, Mapping)
            ]
        cfg["subscription_fallback"] = subscription_settings.normalize(raw.get("subscription_fallback"))
        cfg["routing_slots"] = _sanitize_routing_slots(raw.get("routing_slots"), accept_style=False)
        _apply_preset_policy(cfg["routing_slots"], cfg["active_preset"])
        cfg["response_style"] = _response_style(raw.get("response_style"))

        _CACHED_PATH = target
        _CACHED_MTIME_NS = st.st_mtime_ns
        _CACHED_CONFIG = cfg
        return copy.deepcopy(cfg)


def save_brain_config(cfg: Mapping[str, Any], *, config_path: Path | None = None) -> dict[str, Any]:
    """原子写入 `app/.brain_config.json` 并立即刷新本进程热缓存。"""
    global _CACHED_MTIME_NS, _CACHED_PATH, _CACHED_CONFIG
    target = resolve_brain_config_path(config_path)

    payload = _default_config_dict()
    payload["version"] = 1
    payload["updated_at"] = round(time.time(), 3)
    payload["active_preset"] = str(cfg.get("active_preset") or "custom")
    payload["builtin_overrides"] = dict(cfg["builtin_overrides"]) if isinstance(cfg.get("builtin_overrides"), Mapping) else {}
    raw_list = cfg.get("custom_providers")
    if isinstance(raw_list, list):
        payload["custom_providers"] = [
            _sanitize_custom_provider(item, str(item.get("api_key") or ""))
            for item in raw_list
            if isinstance(item, Mapping)
        ]
    routing = _sanitize_routing_slots(cfg.get("routing_slots"))
    style_update = routing.get("response_style")
    payload["routing_slots"] = _apply_preset_policy(routing, payload["active_preset"]) if not style_update else {}

    with _CONFIG_LOCK:
        if style_update:
            payload = get_brain_config(target)
            payload["updated_at"] = round(time.time(), 3)
            payload["response_style"] = style_update
        else:
            existing = get_brain_config(target)
            policies = cfg.get("subscription_fallback", existing.get("subscription_fallback"))
            payload["subscription_fallback"] = subscription_settings.normalize(policies)
            payload["response_style"] = _response_style(cfg.get("response_style", existing["response_style"]))
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)

        from app.api_tool_loop import clear_tool_availability_cache

        clear_tool_availability_cache()
        st = target.stat()
        _CACHED_PATH = target
        _CACHED_MTIME_NS = st.st_mtime_ns
        _CACHED_CONFIG = payload
        return copy.deepcopy(payload)


def find_custom_provider(
    provider_ref: str,
    *,
    config_path: Path | None = None,
    only_enabled: bool = False,
) -> dict[str, Any] | None:
    """按 `custom:<id>` 或 `<id>` 查找自定义 API 渠道。"""
    slug = (provider_ref or "").strip()
    if slug.startswith("custom:"):
        slug = slug[len("custom:") :]
    slug_low = slug.lower()
    cfg = get_brain_config(config_path)
    for item in cfg.get("custom_providers", []):
        if item["id"].lower() == slug_low:
            if only_enabled and not item.get("enabled", True):
                return None
            return item
    return None


def is_direct_provider_id(provider_id: str) -> bool:
    provider_id = (provider_id or "").strip().lower()
    if provider_id == "domestic":
        return True
    if provider_id in {"", "agy", "codex", "openai_api", "gemini_api", "claude_api"}:
        return False
    provider = find_custom_provider(provider_id, only_enabled=False)
    return bool(provider and str(provider.get("use_proxy") or "auto").strip().lower() == "direct")


def match_custom_provider_in_text(
    text: str,
    *,
    config_path: Path | None = None,
) -> dict[str, Any] | None:
    """在口语指令中匹配已启用的自定义渠道名称或别名（如 `切到 硅基` / `用 OpenRouter 看看`）。"""
    s = (text or "").strip().lower()
    if not s:
        return None
    cfg = get_brain_config(config_path)
    candidates: list[tuple[int, dict[str, Any]]] = []
    for item in cfg.get("custom_providers", []):
        if not item.get("enabled", True):
            continue
        tokens: set[str] = set()
        pid = str(item["id"]).lower()
        tokens.add(pid)
        if pid.startswith("custom_") and len(pid) > 7:
            tokens.add(pid[7:])
        raw_name = str(item.get("name") or "").strip().lower()
        if raw_name:
            tokens.add(raw_name)
            for part in re.split(r"[\s/()（）·\-]+", raw_name):
                p = part.strip()
                if len(p) >= 2 and p not in (
                    "api", "custom", "official", "官方", "渠道", "中转",
                    "claude", "gemini", "gpt", "openai", "anthropic", "google", "codex", "deepseek", "responses",
                ):
                    tokens.add(p)
        for al in item.get("aliases") or []:
            al_s = str(al).strip().lower()
            if len(al_s) >= 2:
                tokens.add(al_s)
        for tok in tokens:
            if tok and tok in s:
                candidates.append((len(tok), item))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


# ---------------------------------------------------------------------------
# 3. Built-in CLI discovery and authentication status
# ---------------------------------------------------------------------------
def _find_agy_exe() -> str | None:
    refresh_windows_path_env()
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path(os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"))
    return str(candidate) if candidate.exists() else None


def _codex_npm_command(path: Path, data_dir: Path | str | None) -> list[str] | None:
    codex_js = path / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    if codex_js.is_file() and (node := find_node_exe(data_dir=data_dir)) and Path(node).is_file():
        return [node, str(codex_js)]
    return None


def _find_codex_cmd(data_dir: Path | str | None = None) -> list[str] | None:
    env = refresh_windows_path_env(data_dir=data_dir)
    managed = find_managed_codex_cmd(data_dir)
    if managed and len(managed) > 1:
        return managed

    path = env.get("PATH", "")
    if managed:
        shim_dir = os.path.normcase(str(managed_npm_bin_dir(data_dir).absolute()))
        path = os.pathsep.join(
            part for part in path.split(os.pathsep) if os.path.normcase(os.path.normpath(part)) != shim_dir
        )
    for name in ("codex.cmd", "codex"):
        found = shutil.which(name, path=path)
        if found:
            shim = Path(found)
            if shim.suffix.lower() in {".cmd", ".bat"} and shim.is_file():
                return _codex_npm_command(shim.parent, data_dir) or [found]
            return [found]
    if appdata := os.environ.get("APPDATA"):
        npm_root = Path(appdata) / "npm"
        if direct := _codex_npm_command(npm_root, data_dir):
            return direct
        candidate = npm_root / "codex.cmd"
        if candidate.is_file():
            return [str(candidate)]
    return managed


def inspect_codex_auth_status() -> dict[str, Any]:
    """零密钥泄露检查本机 Codex OAuth 登录状态与缓存模型列表。"""
    if not cli_present(_find_codex_cmd):
        return {"installed": False, "logged_in": False, "auth_mode": "", "models": []}
    auth_file = model_sync.codex_home() / "auth.json"
    models = model_sync.cli_models("codex", MODEL_CACHE_FILE)
    if not models:
        models = ["gpt-6.2-sol", "gpt-6.2-astra"]

    has_auth = False
    auth_mode = ""
    if auth_file.is_file():
        try:
            data = json.loads(auth_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, Mapping):
                auth_mode = str(data.get("auth_mode") or ("apikey" if data.get("OPENAI_API_KEY") else ""))
                toks = data.get("tokens")
                has_auth = bool(
                    (isinstance(toks, Mapping) and (toks.get("access_token") or toks.get("refresh_token")))
                    or data.get("OPENAI_API_KEY")
                )
        except Exception:
            pass

    return {
        "installed": True,
        "logged_in": has_auth,
        "auth_mode": auth_mode or ("chatgpt" if has_auth else ""),
        "models": models,
    }


def inspect_agy_status() -> dict[str, Any]:
    """零密钥泄露检查本机 Antigravity (`agy.exe`) 登录态、熔断态与缓存模型。"""
    if not cli_present(_find_agy_exe):
        return {"installed": False, "logged_in": False, "tripped": False, "trip_reason": "", "models": []}
    meta = inspect_agy_credential_metadata()
    tripped, reason = is_agy_auth_tripped()
    models = model_sync.cli_models("agy", MODEL_CACHE_FILE)
    if not models:
        models = list(
            dict.fromkeys(
                [
                    DEFAULT_TIERS["fast"],
                    DEFAULT_TIERS.get("hydrogen_med", "Gemini 4 Hydrogen (Medium)"),
                    DEFAULT_TIERS["carbon_med"],
                    DEFAULT_TIERS["carbon_high"],
                    DEFAULT_TIERS["neon_high"],
                    DEFAULT_TIERS.get("sonnet_low", "Claude Sonnet 5.5 (Low)"),
                    DEFAULT_TIERS.get("sonnet_med", "Claude Sonnet 5.5 (Medium)"),
                    DEFAULT_TIERS.get("sonnet_high", "Claude Sonnet 5.5 (High)"),
                    DEFAULT_TIERS["claude_med"],
                    DEFAULT_TIERS["claude_high"],
                ]
            )
        )
    logged_in = bool(meta.get("has_refresh_token") and not tripped)
    return {
        "installed": True,
        "logged_in": logged_in,
        "tripped": tripped,
        "trip_reason": reason if tripped else "",
        "models": models,
    }


# ---------------------------------------------------------------------------
# 4. 一键路由预设生成与脱敏状态组装 (供 Cockpit Web API 读取)
# ---------------------------------------------------------------------------
def build_routing_preset(
    preset_name: str,
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, dict[str, Any]]:
    slots = _preset_targets(preset_name, config_path=config_path, env_path=env_path)
    return _apply_preset_policy(slots, (preset_name or "").strip().lower())


def _preset_targets(preset_name, *, config_path, env_path):
    """生成 6 档大脑路由预设表。`system_default` 返回空字典（交由 `router.py` 动态对齐）。"""
    pname = (preset_name or "").strip().lower()
    if pname in ("system_default", "reset"):
        return {}

    tiers = get_model_tiers(force_refresh=False)
    env_map = read_dotenv_map(env_path)
    cfg = get_brain_config(config_path)
    dom_model = (env_map.get("DOMESTIC_MODEL") or "deepseek-chat").strip()
    oai_go = (env_map.get("OPENAI_API_GO_MODEL") or "gpt-4.1-mini").strip()

    enabled_customs = [c for c in cfg.get("custom_providers", []) if c.get("enabled", True) and c.get("models")]
    first_custom = enabled_customs[0] if enabled_customs else None
    custom_target = (
        {
            "provider_id": f"custom:{first_custom['id']}",
            "model": first_custom.get("default_model") or first_custom["models"][0],
            "effort": "high",
        }
        if first_custom
        else None
    )

    dom_target = {"provider_id": "domestic", "model": dom_model, "effort": "medium"}
    gem_wg_fast = {"provider_id": "watergate_gemini", "model": "gemini-2.5-flash", "effort": "low"}
    gem_wg_pro = {"provider_id": "watergate_gemini", "model": "gemini-2.5-pro", "effort": "high"}
    oai_wg = {"provider_id": "watergate_openai", "model": oai_go, "effort": "high"}

    if pname == "dec08_post_gpt":
        # 未启用 Codex 订阅时，由 Gemini 4 Neon (High) 和自定义备用渠道承接工程任务
        fb_work = custom_target or dom_target
        return {
            "fast": {
                "primary": {"provider_id": "agy", "model": tiers["fast"], "effort": "low"},
                "fallback_1": {"provider_id": "agy", "model": tiers["carbon_med"], "effort": "medium"},
                "fallback_2": dom_target,
            },
            "research": {
                "primary": {"provider_id": "agy", "model": tiers["carbon_med"], "effort": "medium"},
                "fallback_1": {"provider_id": "agy", "model": tiers["neon_high"], "effort": "high"},
                "fallback_2": dom_target,
            },
            "research_deep": {
                "primary": {"provider_id": "agy", "model": tiers["neon_high"], "effort": "high"},
                "fallback_1": fb_work,
                "fallback_2": dom_target,
            },
            "workload": {
                "primary": {"provider_id": "agy", "model": tiers["neon_high"], "effort": "high"},
                "fallback_1": fb_work,
                "fallback_2": dom_target,
            },
            "apex": {
                "primary": {"provider_id": "agy", "model": tiers["claude_high"], "effort": "high"},
                "fallback_1": {"provider_id": "agy", "model": tiers["neon_high"], "effort": "high"},
                "fallback_2": fb_work,
            },
            "fallback": {
                "primary": custom_target or dom_target,
                "fallback_1": dom_target if custom_target else gem_wg_fast,
                "fallback_2": None,
            },
        }

    if pname == "pure_api":
        # 纯 HTTP API 独立运行方案（完全不依赖本机 CLI 子进程）
        main_api = custom_target or gem_wg_pro
        fast_api = (
            {
                "provider_id": f"custom:{first_custom['id']}",
                "model": first_custom.get("default_model") or first_custom["models"][0],
                "effort": "low",
            }
            if first_custom
            else gem_wg_fast
        )
        return {
            "fast": {"primary": fast_api, "fallback_1": dom_target, "fallback_2": None},
            "research": {"primary": main_api, "fallback_1": dom_target, "fallback_2": oai_wg},
            "research_deep": {"primary": main_api, "fallback_1": oai_wg, "fallback_2": dom_target},
            "workload": {"primary": main_api, "fallback_1": oai_wg, "fallback_2": dom_target},
            "apex": {"primary": main_api, "fallback_1": oai_wg, "fallback_2": dom_target},
            "fallback": {"primary": dom_target, "fallback_1": fast_api, "fallback_2": None},
        }

    # default_dual_oauth: 当前双订阅省钱方案显式快照
    return {
        "fast": {
            "primary": {"provider_id": "agy", "model": tiers["fast"], "effort": "low"},
            "fallback_1": {"provider_id": "agy", "model": tiers["carbon_med"], "effort": "medium"},
            "fallback_2": {"provider_id": "codex", "model": tiers["gpt_go"], "effort": "medium"},
        },
        "research": {
            "primary": {"provider_id": "agy", "model": tiers["carbon_med"], "effort": "medium"},
            "fallback_1": {"provider_id": "codex", "model": tiers["gpt_go"], "effort": "medium"},
            "fallback_2": dom_target,
        },
        "research_deep": {
            "primary": {"provider_id": "agy", "model": tiers["neon_high"], "effort": "high"},
            "fallback_1": {"provider_id": "codex", "model": tiers["gpt_deep"], "effort": "high"},
            "fallback_2": dom_target,
        },
        "workload": {
            "primary": {"provider_id": "codex", "model": tiers["gpt_go"], "effort": "high"},
            "fallback_1": {"provider_id": "agy", "model": tiers["neon_high"], "effort": "high"},
            "fallback_2": dom_target,
        },
        "apex": {
            "primary": {"provider_id": "agy", "model": tiers["claude_high"], "effort": "high"},
            "fallback_1": {"provider_id": "agy", "model": tiers["neon_high"], "effort": "high"},
            "fallback_2": {"provider_id": "codex", "model": tiers["gpt_deep"], "effort": "high"},
        },
        "fallback": {
            "primary": dom_target,
            "fallback_1": oai_wg,
            "fallback_2": None,
        },
    }


def _connected_catalog(builtin: list[dict], customs: list[dict]) -> dict[str, dict]:
    return {
        provider.get("provider_ref") or provider["id"]: provider
        for provider in (*builtin, *customs) if provider["connected"]
    }


def _load_connected_catalog(config_path, env_path):
    cfg = get_brain_config(config_path)
    return _connected_catalog(*_provider_catalog(cfg, read_dotenv_map(env_path)))


def get_connected_provider_ids(*, config_path: Path | None = None, env_path: Path = ENV_FILE) -> set[str]:
    return set(_load_connected_catalog(config_path, env_path))


def _connected_slots(connected, config_path, env_path):
    if not connected:
        return {}
    if "agy" in connected and "codex" in connected:
        slots = build_routing_preset("default_dual_oauth", config_path=config_path, env_path=env_path)
        slots["fallback"]["fallback_1"] = None
        return slots
    codex_models = connected.get("codex", {}).get("models", [])
    tiers = _derive_tiers(connected.get("agy", {}).get("models", []), codex_models)
    # Prefer models in the user's live catalog over a hard-coded major-version list.
    codex_fallback = max((m for m in codex_models if model_sync._stable(m) and "terra" not in m.lower()),
                         key=lambda m: (not re.search(r"mini|nano", m, re.I), _version_key(m)), default=None)
    slots = {}
    for definition in BRAIN_SLOT_DEFINITIONS:
        slot = definition["slot"]
        deep = slot in ("apex", "research_deep", "workload")
        effort = "high" if deep else ("low" if slot == "fast" else "medium")
        targets = []
        for pid, provider in connected.items():
            models = provider["models"]
            if pid == "agy":
                tier = {"fast": "fast", "research": "carbon_med", "apex": "claude_high"}.get(slot, "neon_high")
                preferred = tiers.get(tier)
            elif pid == "codex":
                preferred = tiers.get("gpt_deep" if deep else "gpt_go")
                if preferred not in models:
                    preferred = codex_fallback
            elif pid == "watergate_openai":
                preferred = provider["deep_model" if deep else "go_model"]
            elif pid == "watergate_gemini":
                preferred = "gemini-2.5-pro" if deep else "gemini-2.5-flash"
            else:
                preferred = provider.get("default_model")
                if (pid == "domestic" and deep and preferred == "deepseek-chat"
                        and urllib.parse.urlsplit(provider["base_url"]).hostname == "api.deepseek.com"):
                    preferred = "deepseek-reasoner"
                if pid.startswith("custom:") and (deep or slot == "fast"):
                    hints = r"reason(?:er|ing)?|deep|r1|opus|pro|max" if deep else r"fast|flash|mini|lite|haiku"
                    pattern = rf"(?<![a-z])(?:{hints})(?![a-z])"
                    preferred = next((m for m in models if re.search(pattern, m, re.I)), preferred)
            if models:
                model = preferred if preferred in models else models[0]
                targets.append({"provider_id": pid, "model": model, "effort": effort, "model_policy": "auto"})
        if slot == "fallback":
            targets.sort(key=lambda target: target["provider_id"] != "domestic")
        if targets:
            targets = [targets[0], *(t for t in targets[1:] if not t["provider_id"].startswith("watergate_"))]
            slots[slot] = dict(zip(("primary", "fallback_1", "fallback_2"), [*targets, None, None]))
    return slots


def build_connected_default_slots(*, config_path: Path | None = None, env_path: Path = ENV_FILE) -> dict:
    cfg = get_brain_config(config_path)
    connected = subscription_settings.auto_catalog(cfg, *_provider_catalog(cfg, read_dotenv_map(env_path)))
    return _connected_slots(connected, config_path, env_path)


def resolve_auto_default_slots(*, config_path: Path | None = None, env_path: Path | None = None) -> dict | None:
    """Preserve explicit routing and the dynamic dual-CLI policy, otherwise select connected targets."""
    cfg = get_brain_config(config_path)
    if cfg.get("routing_slots"):
        return None
    if env_path is None:
        load_dotenv()
        env_map = os.environ
    else:
        env_map = read_dotenv_map(env_path)
    connected = subscription_settings.auto_catalog(cfg, *_provider_catalog(cfg, env_map))
    if "agy" in connected and "codex" in connected:
        return None
    return _connected_slots(connected, config_path, env_path or ENV_FILE)


def domestic_model_label(model: str | None, tag: str = "") -> str:
    return "DeepSeek" if "deepseek" in f"{model or ''} {tag}".lower() else (tag or model or "国内备用通道")


def get_provider_display_tag(provider_id: str, model: str | None, effort: str = "medium") -> str:
    """为任意内置或自定义渠道生成紧凑状态栏路由徽章（agy 优先读取模型名内嵌真实档位）。"""
    eff_short = {"low": "L", "medium": "M", "high": "H", "xhigh": "XH"}.get(effort.lower(), "M")
    m = (model or "").strip()
    mlow = m.lower()
    if provider_id == "agy":
        m_baked = re.search(r"\(\s*(xhigh|high|medium|low)\s*\)\s*$|-(xhigh|high|medium|low)\s*$", mlow)
        if m_baked:
            baked = (m_baked.group(1) or m_baked.group(2) or "").lower()
            eff_short = {"low": "L", "medium": "M", "high": "H", "xhigh": "XH"}.get(baked, eff_short)
        return f"{model_sync.agy_display_label(m)}·{eff_short}"
    if provider_id == "codex":
        if "astra" in mlow:
            return f"Astra·{eff_short}"
        if "sol" in mlow:
            return f"Sol·{eff_short}"
        return f"Codex·{eff_short}"
    if provider_id == "domestic":
        return domestic_model_label(m)
    if provider_id in ("watergate", "watergate_openai"):
        return f"OAI·API·{eff_short}"
    if provider_id == "watergate_gemini":
        return f"Gem·API·{eff_short}"
    if provider_id.startswith("custom:"):
        cprov = find_custom_provider(provider_id)
        short_name = (cprov["name"][:8] if cprov else provider_id.split(":", 1)[-1][:8]).strip()
        return f"{short_name}·{eff_short}"
    return f"{provider_id}·{eff_short}"


def _format_slot_target_public(
    target: Mapping[str, Any] | None,
    custom_map: Mapping[str, Mapping[str, Any]],
) -> dict[str, str] | None:
    """将单个槽位目标格式化为不含任何密钥的真实展示结构（对 agy 严格对齐模型内嵌档位，杜绝虚标）。"""
    sanitized = _sanitize_slot_target(target)
    if sanitized is None:
        return None
    pid = sanitized["provider_id"]
    model = sanitized["model"]
    effort = sanitized["effort"]
    eff_title = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh"}.get(effort, "Medium")
    short_tag = "" if pid.startswith("custom:") else get_provider_display_tag(pid, model, effort)

    if pid == "agy":
        prov_label = "Google 订阅"
        display_label = model or f"AGY ({eff_title})"
    elif pid == "codex":
        prov_label = "OpenAI 订阅"
        display_label = f"{model} ({eff_title})" if model else f"Codex ({eff_title})"
    elif pid == "domestic":
        prov_label = "直连"
        display_label = model or "deepseek-chat"
    elif pid in ("watergate", "watergate_openai"):
        prov_label = "OpenAI 备用 API"
        display_label = f"{model} (备用 API)" if model else "OpenAI 备用 API"
    elif pid == "watergate_gemini":
        prov_label = "Gemini 备用 API"
        display_label = f"{model} (备用 API)" if model else "Gemini 备用 API"
    elif pid.startswith("custom:"):
        cslug = pid.split(":", 1)[-1].lower()
        cinfo = custom_map.get(cslug)
        cname = str(cinfo.get("name") or cslug) if cinfo else cslug
        suffix = {"Low": "L", "Medium": "M", "High": "H", "XHigh": "XH"}[eff_title]
        short_tag = f"{cname[:8]}·{suffix}"
        prov_label = cname
        display_label = f"{cname} · {model}" if model else cname
    else:
        prov_label = pid
        display_label = f"{model} ({eff_title})" if model else pid

    return {
        "provider_id": pid,
        "provider_label": prov_label,
        "model": model,
        "effort": effort,
        "display_label": display_label,
        "short_tag": short_tag,
    }


def resolve_effective_slots_summary(
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """生成 100% 零密钥的六档真实生效模型概览（供总览主舞台、右侧抽屉、模拟器与免密概览接口统一绑定）。"""
    cfg = get_brain_config(config_path)
    builtin, customs = _provider_catalog(cfg, read_dotenv_map(env_path))
    return _slots_summary(cfg, builtin, customs, config_path, env_path)


def _slots_summary(cfg, builtin, customs, config_path, env_path):
    saved_slots = cfg.get("routing_slots") or {}
    connected = _connected_catalog(builtin, customs)
    default_preview = _connected_slots(subscription_settings.auto_catalog(cfg, builtin, customs), config_path, env_path)

    custom_map: dict[str, Mapping[str, Any]] = {}
    custom_aliases: list[dict[str, str]] = []
    enabled_custom_count = 0
    for cp in cfg.get("custom_providers", []):
        cid = str(cp.get("id") or "").lower()
        if cid:
            custom_map[cid] = cp
        if cp.get("enabled", True):
            enabled_custom_count += 1
        if f"custom:{cid}" in connected:
            aliases = [str(a).strip() for a in (cp.get("aliases") or []) if str(a).strip()]
            custom_aliases.append(
                {
                    "name": str(cp.get("name") or cid),
                    "alias": aliases[0] if aliases else str(cp.get("name") or cid),
                    "all_aliases": aliases,
                    "model": str(cp.get("default_model") or ((cp.get("models") or [""])[0])),
                }
            )

    def effective(target):
        if not target:
            return None
        provider = target["provider_id"]
        if provider not in ("codex", "agy"):
            return _effective_api_target(target, config_path=config_path, env_path=env_path)
        avail = connected.get(provider, {}).get("models", [])
        model = model_sync.resolve_cli_model(provider, target.get("model", ""), target.get("model_policy"),
                                             available=avail)
        return {**target, "model": model}

    slots_out: list[dict[str, Any]] = []
    effective_slots_raw: dict[str, Any] = {}
    for sdef in BRAIN_SLOT_DEFINITIONS:
        sk = sdef["slot"]
        raw_slot = saved_slots.get(sk) or default_preview.get(sk) or {}
        raw_slot = {name: effective(target) for name, target in raw_slot.items()}
        pri_pub = _format_slot_target_public(raw_slot.get("primary"), custom_map)
        if sk in saved_slots and pri_pub:
            pid = pri_pub["provider_id"]
            if ("watergate_openai" if pid == "watergate" else pid) not in connected:
                pri_pub["unconnected"] = True
        fb1_pub = _format_slot_target_public(raw_slot.get("fallback_1"), custom_map)
        fb2_pub = _format_slot_target_public(raw_slot.get("fallback_2"), custom_map)
        effective_slots_raw[sk] = {
            "primary": _sanitize_slot_target(raw_slot.get("primary")),
            "fallback_1": _sanitize_slot_target(raw_slot.get("fallback_1")),
            "fallback_2": _sanitize_slot_target(raw_slot.get("fallback_2")),
        }
        slots_out.append(
            {
                "slot": sk,
                "title": sdef["title"],
                "subtitle": sdef["subtitle"],
                "is_custom": sk in saved_slots,
                "primary": pri_pub,
                "fallback_1": fb1_pub,
                "fallback_2": fb2_pub,
            }
        )

    return {
        "active_preset": cfg.get("active_preset") or ("custom" if saved_slots else "system_default"),
        "has_custom_routing": bool(saved_slots),
        "connected_providers": list(connected),
        "any_provider_connected": bool(connected),
        "custom_provider_count": enabled_custom_count,
        "custom_aliases": custom_aliases,
        "slots": slots_out,
        "effective_slots": effective_slots_raw,
    }


def _effective_api_target(target, *, config_path=None, env_path=None):
    from core.api_catalog import resolve_model

    pid = target.get("provider_id") or target.get("provider")
    if not pid or pid in ("codex", "agy") or not target.get("model"):
        return target
    spec = _resolve_api_credentials_for_spec(pid, config_path=config_path, env_path=env_path or ENV_FILE)
    resolved = resolve_model(spec["base_url"], target["model"], spec["api_key"],
                             protocol=spec["protocol"], policy=target.get("model_policy", ""))
    return dict(target, model=resolved) if resolved != target["model"] else target


def enabled_api_specs():
    """Refresh only saved providers, never credentials from an unsaved setup form."""
    cfg = get_brain_config()
    for pid in ("domestic", "watergate_openai", "watergate_gemini"):
        yield _resolve_api_credentials_for_spec(pid)
    for cp in cfg.get("custom_providers", []):
        if cp.get("enabled", True) and cp.get("api_key"):
            yield {k: cp.get(k, "") for k in ("base_url", "protocol", "api_key", "use_proxy")}


def _provider_catalog(cfg: dict, env_map: Mapping[str, str], *, cockpit=False) -> tuple[list[dict], list[dict]]:
    from core.api_catalog import available, official_deepseek, resolve_model
    agy_st = inspect_agy_status()
    codex_st = inspect_codex_auth_status()
    ov_all = cfg.get("builtin_overrides") or {}

    oai_ov = ov_all.get("watergate_openai") or {}
    oai_key = env_map.get("OPENAI_API_KEY") or env_map.get("OPENAI_BOUNTY_API_KEY") or ""
    oai_base = str(oai_ov.get("base_url") or env_map.get("OPENAI_BASE_URL") or "https://api.openai.com/v1")
    oai_models = list(
        dict.fromkeys(
            [
                *(oai_ov.get("models") if isinstance(oai_ov.get("models"), list) else []),
                env_map.get("OPENAI_API_GO_MODEL") or "gpt-6.2-sol",
                env_map.get("OPENAI_API_DEEP_MODEL") or "gpt-6.2-astra",
                "gpt-4.1",
                "gpt-4.1-mini",
            ]
        )
    )

    gem_ov = ov_all.get("watergate_gemini") or {}
    gem_key = env_map.get("GEMINI_API_KEY") or ""
    gem_base = str(gem_ov.get("base_url") or "https://generativelanguage.googleapis.com/v1beta")
    gem_models = list(
        dict.fromkeys(
            [
                *(gem_ov.get("models") if isinstance(gem_ov.get("models"), list) else []),
                "gemini-2.5-flash",
                "gemini-2.5-pro",
                "gemini-2.0-flash",
            ]
        )
    )

    dom_ov = ov_all.get("domestic") or {}
    dom_key = env_map.get("DOMESTIC_API_KEY") or env_map.get("DEEPSEEK_API_KEY") or ""
    dom_base = dom_ov.get("base_url") or env_map.get("DOMESTIC_BASE_URL") or env_map.get("DOMESTIC_API_BASE") or "https://api.deepseek.com/v1"
    dom_default = env_map.get("DOMESTIC_MODEL") or "deepseek-chat"
    dom_default = resolve_model(dom_base, dom_default, dom_key)
    dom_models = list(
        dict.fromkeys(
            [
                dom_default,
                *(dom_ov.get("models") if isinstance(dom_ov.get("models"), list) else []),
                *(["deepseek-flash", "deepseek-v4-pro"] if official_deepseek(dom_base)
                  else ["deepseek-chat", "deepseek-reasoner"]),
            ]
        )
    )

    builtin_providers = []
    for pid, cli_name, name, status in (
        ("agy", "Antigravity", "Google Antigravity 订阅号", agy_st),
        ("codex", "Codex", "OpenAI Codex 订阅号", codex_st),
    ):
        installed = bool(status["installed"])
        connected = installed and bool(status["logged_in"])
        models = status.get("models", []) if connected else []
        if not installed:
            badge = "未安装 CLI"
            detail = f"未检测到本机 {cli_name} CLI（可选安装或改用 API Key）"
        elif not connected:
            badge = "未登录"
            detail = status.get("trip_reason") or "已安装 CLI · 尚未登录账号"
        else:
            badge = "已登录"
            detail = f"本机 {cli_name} CLI · 缓存模型 {len(models)} 个"
        builtin_providers.append({
            "id": pid, "kind": "oauth", "name": name, "badge": badge,
            "healthy": connected, "connected": connected, "installed": installed,
            "cli_api": status.get("auth_mode", "").lower() in ("apikey", "api_key"),
            "detail": detail, "models": models,
        })

    builtin_providers.extend([
        {
            "id": "domestic",
            "kind": "builtin_api",
            "name": "直连兜底 API (.env)",
            "protocol": "openai",
            "base_url": dom_base,
            "default_model": dom_default,
            "has_key": bool(dom_key),
            "connected": bool(dom_key),
            "api_key_masked": mask_api_key(dom_key),
            "models": dom_models if dom_key else [],
        },
        {
            "id": "watergate_openai",
            "kind": "builtin_api",
            "name": "OpenAI 官方 API 水闸 (.env)",
            "protocol": "openai",
            "base_url": oai_base,
            "monthly_cap_usd": float(env_map.get("OPENAI_MONTHLY_BUDGET_USD") or 12.0),
            "go_model": env_map.get("OPENAI_API_GO_MODEL") or "gpt-6.2-sol",
            "deep_model": env_map.get("OPENAI_API_DEEP_MODEL") or "gpt-6.2-astra",
            "has_key": bool(oai_key),
            "connected": bool(oai_key),
            "api_key_masked": mask_api_key(oai_key),
            "models": oai_models if oai_key else [],
        },
        {
            "id": "watergate_gemini",
            "kind": "builtin_api",
            "name": "Google Gemini 官方 API 水闸 (.env)",
            "protocol": "gemini",
            "base_url": gem_base,
            "monthly_cap_usd": float(env_map.get("GEMINI_MONTHLY_BUDGET_USD") or 28.0),
            "has_key": bool(gem_key),
            "connected": bool(gem_key),
            "api_key_masked": mask_api_key(gem_key),
            "models": gem_models if gem_key else [],
        },
    ])

    masked_customs = []
    for cp in cfg.get("custom_providers", []):
        raw_k = str(cp.get("api_key") or "")
        masked_customs.append(
            {
                "id": cp["id"],
                "provider_ref": f"custom:{cp['id']}",
                "name": cp["name"],
                "aliases": cp.get("aliases") or [],
                "enabled": bool(cp.get("enabled", True)),
                "protocol": cp["protocol"],
                "base_url": cp["base_url"],
                "use_proxy": cp.get("use_proxy") or "auto",
                "models": cp.get("models") or [],
                "default_model": cp.get("default_model") or (cp["models"][0] if cp.get("models") else ""),
                "has_key": bool(raw_k),
                "connected": bool(raw_k and cp.get("enabled", True) and cp.get("models")),
                "api_key_masked": mask_api_key(raw_k),
            }
        )

    keys = {"domestic": dom_key, "watergate_openai": oai_key, "watergate_gemini": gem_key}
    keys.update({f"custom:{p['id']}": p.get("api_key", "") for p in cfg.get("custom_providers", [])})
    for item in builtin_providers + masked_customs:
        ref = item.get("provider_ref", item["id"])
        if not keys.get(ref) or not item.get("enabled", True):
            continue
        discovered = available(item["base_url"], keys[ref], item["protocol"])
        if discovered:
            item["catalog_models"] = discovered
            # A discovered SKU is selectable, never an implicit addition to the user's routing pool.
            if not ref.startswith("custom:"):
                item["models"] = list(dict.fromkeys([*item["models"], *discovered]))
    if cockpit:
        from app.provider_center import enrich
        enrich(builtin_providers + masked_customs, keys, MODEL_CACHE_FILE)
    return builtin_providers, masked_customs


def get_masked_cockpit_state(
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """生成供前端配置中心渲染的全量脱敏状态（100% 零明文密钥、零密码哈希）。"""
    cfg = get_brain_config(config_path)
    env_map = read_dotenv_map(env_path)
    builtin_providers, masked_customs = _provider_catalog(cfg, env_map, cockpit=True)
    saved_slots = cfg.get("routing_slots") or {}
    overview = _slots_summary(cfg, builtin_providers, masked_customs, config_path, env_path)
    effective_slots = overview["effective_slots"]

    cloud_host = (env_map.get("JARVIS_CLOUD_HOST") or (get_cloud_host(env_file=env_path) if env_path == ENV_FILE else "")).strip()
    return {
        "active_preset": cfg.get("active_preset") or "system_default",
        "has_custom_routing": bool(saved_slots),
        "response_style": cfg["response_style"],
        "subscription_fallback": subscription_settings.masked(cfg, env_map),
        "slot_definitions": list(BRAIN_SLOT_DEFINITIONS),
        "routing_slots": saved_slots,
        "effective_slots": effective_slots,
        "overview": overview,
        "daily_choices": model_sync.model_options(
            daily.get("provider_id"), daily.get("model"), daily.get("effort"), MODEL_CACHE_FILE
        ) if (daily := (effective_slots.get("fast") or {}).get("primary")) else {},
        "cli_installed": {p["id"]: p["installed"] for p in builtin_providers if p["kind"] == "oauth"},
        "builtin_providers": builtin_providers,
        "custom_providers": masked_customs,
        "templates": list(PROVIDER_TEMPLATES),
        "ecs_host": cloud_host,
    }
