"""Jarvis 动态大脑供应池、多协议通用 API 运行器与热重载路由配置中心。

核心职责：
1. 管理 `app/.brain_config.json`（原子写入 + `<0.05ms` mtime 热重载缓存，改完下一轮对话零重启生效）；
2. 统一管理 5 大内置渠道（`agy` / `codex` / `watergate_openai` / `watergate_gemini` / `domestic`）
   与无限个自定义第三方 API 渠道（支持 `openai` / `anthropic` / `gemini` 三大原生协议）；
3. 提供安全 `.env` 键值原子更新器（100% 保留原有注释、空行与无关配置）及 API Key 严密脱敏；
4. 提供 `CustomApiRunner`（支持多模态 Base64 看图、文档附件提取、按域名分流代理）与实测连通器。
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import ENV_FILE, build_cold_start_prompt, load_dotenv  # noqa: E402
from app.doc_extract import extract_attachment_file  # noqa: E402
from app.game_guard import (  # noqa: E402
    clear_agy_auth_breaker,
    detect_local_proxy_url,
    inspect_agy_credential_metadata,
    is_agy_auth_tripped,
    resolve_working_proxy_env,
    run_agy_sync,
    win_subprocess_kwargs,
)
from app.model_sync import CACHE_FILE as MODEL_CACHE_FILE, DEFAULT_TIERS, _derive_tiers, get_model_tiers  # noqa: E402
from core.paths import get_data_dir  # noqa: E402
from core.settings import get_cloud_host  # noqa: E402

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
        "models": ["deepseek-chat", "deepseek-reasoner"],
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
)

BRAIN_SLOT_DEFINITIONS: tuple[dict[str, str], ...] = (
    {
        "slot": "fast",
        "title": "日常秒回档",
        "subtitle": "短句问答、日常寒暄与快速响应（遇难题支持自动升档）",
    },
    {
        "slot": "research",
        "title": "调研与多模态档",
        "subtitle": "看图识屏、查资料、文档理解与常规方案梳理",
    },
    {
        "slot": "research_deep",
        "title": "深度分析与报告写作档",
        "subtitle": "长文综述、长篇学术与技术报告精修、严谨方案推演",
    },
    {
        "slot": "workload",
        "title": "编码工程与重度吞吐档",
        "subtitle": "业务逻辑编码、批处理脚本、Debug 与超长上下文",
    },
    {
        "slot": "apex",
        "title": "顶配王牌档",
        "subtitle": "仅显式点名 Claude 或极难审稿博弈（Rebuttal）才动用",
    },
    {
        "slot": "fallback",
        "title": "断网 / 游戏静音 / 保底档",
        "subtitle": "远端服务断联或全屏游戏零打扰时直连纯 HTTPS 兜底",
    },
)

VALID_SLOT_NAMES: frozenset[str] = frozenset(d["slot"] for d in BRAIN_SLOT_DEFINITIONS)
VALID_PROTOCOLS: frozenset[str] = frozenset({"openai", "anthropic", "gemini"})
VALID_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh"})
VALID_PROXY_MODES: frozenset[str] = frozenset({"auto", "direct", "proxy"})

_CONFIG_LOCK = threading.Lock()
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


def read_dotenv_map(env_path: Path = ENV_FILE) -> dict[str, str]:
    """实时解析 `.env` 最新键值（不受进程旧 `os.environ` 缓存遮蔽）。"""
    result: dict[str, str] = {}
    if not env_path.is_file():
        return result
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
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
        for k, v in normalized.items():
            if v:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)


# ---------------------------------------------------------------------------
# 2. 热重载配置存储 (app/.brain_config.json)
# ---------------------------------------------------------------------------
def _default_config_dict() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": 0.0,
        "active_preset": "system_default",
        "builtin_overrides": {},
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
    return {"provider_id": prov, "model": model, "effort": effort}


def _sanitize_routing_slots(raw_slots: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_slots, Mapping):
        return {}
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
        cfg["routing_slots"] = _sanitize_routing_slots(raw.get("routing_slots"))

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
    payload["builtin_overrides"] = (
        dict(cfg["builtin_overrides"]) if isinstance(cfg.get("builtin_overrides"), Mapping) else {}
    )
    raw_list = cfg.get("custom_providers")
    if isinstance(raw_list, list):
        payload["custom_providers"] = [
            _sanitize_custom_provider(item, str(item.get("api_key") or ""))
            for item in raw_list
            if isinstance(item, Mapping)
        ]
    payload["routing_slots"] = _sanitize_routing_slots(cfg.get("routing_slots"))

    with _CONFIG_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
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
                if len(p) >= 2 and p not in ("api", "custom", "official", "官方", "渠道", "中转"):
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
# 3. 智能代理选择与三大协议通用 HTTP 引擎 (OpenAI / Anthropic / Gemini)
# ---------------------------------------------------------------------------
def should_use_proxy(base_url: str, use_proxy: str = "auto") -> bool:
    mode = (use_proxy or "auto").strip().lower()
    if mode == "direct":
        return False
    if mode == "proxy":
        return True
    try:
        host = (urllib.parse.urlsplit(base_url).hostname or "").strip().lower()
    except Exception:
        host = ""
    if not host:
        return False
    if any(k in host for k in DOMESTIC_HOST_KEYWORDS):
        return False
    if host.startswith(("10.", "192.168.", "172.")):
        return False
    return True


def build_smart_openers(base_url: str, use_proxy: str = "auto") -> list[urllib.request.OpenerDirector]:
    """根据目标域名与代理模式选择直连或本地代理的 urllib Opener 序列。"""
    if not should_use_proxy(base_url, use_proxy):
        return [urllib.request.build_opener(urllib.request.ProxyHandler({}))]

    proxy_env = resolve_working_proxy_env(os.environ)
    px = detect_local_proxy_url(proxy_env)
    if px:
        return [
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": px, "https": px})),
            urllib.request.build_opener(urllib.request.ProxyHandler({})),
        ]
    return [urllib.request.build_opener(urllib.request.ProxyHandler({}))]


def _normalize_openai_chat_url(base_url: str) -> str:
    b = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if b.endswith("/chat/completions"):
        return b
    parsed = urllib.parse.urlsplit(b)
    if not parsed.path or parsed.path == "/":
        return f"{b}/v1/chat/completions"
    return f"{b}/chat/completions"


def _normalize_openai_models_url(base_url: str) -> str:
    b = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if b.endswith("/chat/completions"):
        b = b[: -len("/chat/completions")]
    if b.endswith("/models"):
        return b
    parsed = urllib.parse.urlsplit(b)
    if not parsed.path or parsed.path == "/":
        return f"{b}/v1/models"
    return f"{b}/models"


def _normalize_anthropic_messages_url(base_url: str) -> str:
    b = (base_url or "https://api.anthropic.com").strip().rstrip("/")
    if b.endswith("/v1/messages") or b.endswith("/messages"):
        return b
    if b.endswith("/v1"):
        return f"{b}/messages"
    return f"{b}/v1/messages"


def _normalize_anthropic_models_url(base_url: str) -> str:
    b = (base_url or "https://api.anthropic.com").strip().rstrip("/")
    if b.endswith("/v1/messages"):
        b = b[: -len("/messages")]
    if b.endswith("/models"):
        return b
    if b.endswith("/v1"):
        return f"{b}/models"
    return f"{b}/v1/models"


def _normalize_gemini_generate_url(base_url: str, model: str) -> str:
    b = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    clean_model = (model or "gemini-2.5-flash").strip()
    if clean_model.startswith("models/"):
        clean_model = clean_model[len("models/") :]
    if ":generateContent" in b:
        url = b
    elif re.search(r"/v1(?:beta)?$", b):
        url = f"{b}/models/{clean_model}:generateContent"
    else:
        url = f"{b}/v1beta/models/{clean_model}:generateContent"
    if "key=" in url.lower():
        raise ValueError("Security violation: Gemini API key must NEVER appear in URL")
    return url


def _normalize_gemini_models_url(base_url: str) -> str:
    b = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
    if b.endswith("/models"):
        url = b
    elif re.search(r"/v1(?:beta)?$", b):
        url = f"{b}/models"
    else:
        url = f"{b}/v1beta/models"
    if "key=" in url.lower():
        raise ValueError("Security violation: Gemini API key must NEVER appear in URL")
    return url


def build_protocol_request(
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    *,
    system_prompt: str = "",
    history: Sequence[tuple[str, str]] = (),
    user_text: str = "",
    image_parts: Sequence[tuple[str, str]] = (),
    max_tokens: int = 4096,
    temperature: float = 0.3,
    effort: str = "medium",
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """构造三大标准协议（`openai` / `anthropic` / `gemini`）的 `(url, headers, payload)`。"""
    proto = (protocol or "openai").strip().lower()
    key = (api_key or "").strip()
    eff_model = (model or "").strip()

    if proto == "anthropic":
        url = _normalize_anthropic_messages_url(base_url)
        headers = {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "JarvisCore/1.0",
        }
        messages: list[dict[str, Any]] = []
        for u_txt, a_txt in history:
            if u_txt:
                messages.append({"role": "user", "content": u_txt})
            if a_txt:
                messages.append({"role": "assistant", "content": a_txt})
        if image_parts:
            content_blocks: list[dict[str, Any]] = [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime, "data": b64},
                }
                for mime, b64 in image_parts
            ]
            content_blocks.append({"type": "text", "text": user_text or "请查看附带的图片。"})
            messages.append({"role": "user", "content": content_blocks})
        else:
            messages.append({"role": "user", "content": user_text})

        payload: dict[str, Any] = {
            "model": eff_model or "claude-sonnet-4-20250514",
            "max_tokens": max(16, int(max_tokens)),
            "temperature": float(temperature),
            "messages": messages,
        }
        if system_prompt.strip():
            payload["system"] = system_prompt.strip()
        return url, headers, payload

    if proto == "gemini":
        eff_gem_model = eff_model or "gemini-2.5-flash"
        url = _normalize_gemini_generate_url(base_url, eff_gem_model)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": key,
            "User-Agent": "JarvisCore/1.0",
        }
        contents: list[dict[str, Any]] = []
        for u_txt, a_txt in history:
            if u_txt:
                contents.append({"role": "user", "parts": [{"text": u_txt}]})
            if a_txt:
                contents.append({"role": "model", "parts": [{"text": a_txt}]})
        user_parts: list[dict[str, Any]] = [
            {"inlineData": {"mimeType": mime, "data": b64}}
            for mime, b64 in image_parts
        ]
        user_parts.append({"text": user_text or "请查看附带的图片。"})
        contents.append({"role": "user", "parts": user_parts})

        payload = {
            "contents": contents,
            "generationConfig": {
                "maxOutputTokens": max(16, int(max_tokens)),
                "temperature": float(temperature),
            },
        }
        if system_prompt.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_prompt.strip()}]}
        return url, headers, payload

    # Default: OpenAI-compatible /chat/completions
    url = _normalize_openai_chat_url(base_url)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
        "User-Agent": "JarvisCore/1.0",
    }
    if "openrouter.ai" in (base_url or "").lower():
        headers["HTTP-Referer"] = "https://jarvis-os.local"
        headers["X-Title"] = "JarvisOS"

    oai_messages: list[dict[str, Any]] = []
    if system_prompt.strip():
        oai_messages.append({"role": "system", "content": system_prompt.strip()})
    for u_txt, a_txt in history:
        if u_txt:
            oai_messages.append({"role": "user", "content": u_txt})
        if a_txt:
            oai_messages.append({"role": "assistant", "content": a_txt})

    if image_parts:
        u_content: Any = [
            {"type": "text", "text": user_text or "请查看附带的图片。"},
            *[
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
                for mime, b64 in image_parts
            ],
        ]
    else:
        u_content = user_text
    oai_messages.append({"role": "user", "content": u_content})

    low_m = eff_model.lower()
    is_reasoning_model = low_m.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6"))
    payload = {
        "model": eff_model or "gpt-4.1-mini",
        "messages": oai_messages,
    }
    if is_reasoning_model:
        payload["max_completion_tokens"] = max(16, int(max_tokens))
    else:
        payload["max_tokens"] = max(16, int(max_tokens))
        payload["temperature"] = float(temperature)
    return url, headers, payload


def parse_protocol_response(protocol: str, resp_data: Mapping[str, Any]) -> str:
    """从三大协议响应 JSON 中提取纯净文本回复。"""
    proto = (protocol or "openai").strip().lower()
    if proto == "anthropic":
        blocks = resp_data.get("content")
        if isinstance(blocks, list):
            texts = [
                str(b.get("text") or "")
                for b in blocks
                if isinstance(b, Mapping) and b.get("type") == "text"
            ]
            joined = "".join(texts).strip()
            if joined:
                return joined
        err = resp_data.get("error")
        if isinstance(err, Mapping) and err.get("message"):
            raise RuntimeError(str(err["message"]))
        return ""

    if proto == "gemini":
        candidates = resp_data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            fb = resp_data.get("promptFeedback")
            reason = fb.get("blockReason") if isinstance(fb, Mapping) else "empty_candidates"
            raise RuntimeError(f"Gemini 无候选输出 ({reason})")
        first = candidates[0] if isinstance(candidates[0], Mapping) else {}
        content = first.get("content") if isinstance(first.get("content"), Mapping) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        chunks = [
            str(p.get("text") or "")
            for p in parts
            if isinstance(p, Mapping) and not p.get("thought") and isinstance(p.get("text"), str)
        ]
        return "".join(chunks).strip()

    choices = resp_data.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], Mapping) else {}
        msg = first.get("message") if isinstance(first.get("message"), Mapping) else {}
        raw_content = msg.get("content")
        if isinstance(raw_content, str) and raw_content.strip():
            return raw_content.strip()
        if isinstance(raw_content, list):
            parts_txt = [
                str(it.get("text") or "")
                for it in raw_content
                if isinstance(it, Mapping) and isinstance(it.get("text"), str)
            ]
            if "".join(parts_txt).strip():
                return "".join(parts_txt).strip()
        reasoning = msg.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning.strip():
            return reasoning.strip()
    if isinstance(resp_data.get("output_text"), str) and resp_data["output_text"].strip():
        return str(resp_data["output_text"]).strip()
    raise RuntimeError("接口未返回有效 choices 内容")


def execute_protocol_call_sync(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str = "",
    history: Sequence[tuple[str, str]] = (),
    user_text: str = "",
    image_parts: Sequence[tuple[str, str]] = (),
    use_proxy: str = "auto",
    max_tokens: int = 4096,
    temperature: float = 0.3,
    effort: str = "medium",
    timeout_sec: float = 90.0,
) -> tuple[str, float]:
    """同步执行通用多协议 HTTP 调用，返回 `(reply_text, latency_ms)`。"""
    if not api_key or not api_key.strip():
        raise RuntimeError("未配置 API Key。")
    url, headers, payload = build_protocol_request(
        protocol=protocol,
        base_url=base_url,
        api_key=api_key,
        model=model,
        system_prompt=system_prompt,
        history=history,
        user_text=user_text,
        image_parts=image_parts,
        max_tokens=max_tokens,
        temperature=temperature,
        effort=effort,
    )
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    openers = build_smart_openers(base_url, use_proxy)

    t0 = time.perf_counter()
    last_err: Exception | None = None
    for idx, opener in enumerate(openers):
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        attempt_timeout = min(timeout_sec, 12.0) if (idx == 0 and len(openers) > 1) else timeout_sec
        try:
            with opener.open(req, timeout=attempt_timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            data = json.loads(raw_text)
            if not isinstance(data, Mapping):
                raise RuntimeError("响应 JSON 非对象格式")
            reply = parse_protocol_response(protocol, data)
            return reply, elapsed_ms
        except urllib.error.HTTPError as he:
            try:
                err_body = he.read().decode("utf-8", errors="replace")[:260]
            except Exception:
                err_body = str(he)
            clean_err = scrub_secret(err_body, api_key)
            raise RuntimeError(f"HTTP {he.code}: {clean_err}") from he
        except (urllib.error.URLError, TimeoutError, OSError) as net_exc:
            last_err = net_exc
            continue
        except Exception as exc:
            raise RuntimeError(scrub_secret(str(exc), api_key)) from exc

    raise RuntimeError(scrub_secret(f"网络不可达 ({last_err})", api_key))


def _encode_image_attachment(path: Path) -> tuple[str, str] | None:
    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        if size <= 0 or size > MAX_VISION_IMAGE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    mime, _ = mimetypes.guess_type(path.name)
    if not mime or not mime.startswith("image/"):
        suf = path.suffix.lower()
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".bmp": "image/bmp",
        }.get(suf, "image/jpeg")
    return mime, base64.b64encode(raw).decode("ascii")


class CustomApiRunner:
    """支持 OpenAI / Anthropic / Gemini 全协议、多模态看图与文档提取的通用 API 运行器。"""

    def __init__(self, provider_id: str, *, config_path: Path | None = None) -> None:
        self.provider_id = provider_id
        self._config_path = config_path
        self._recent_turns: list[tuple[str, str]] = []

    @property
    def is_alive(self) -> bool:
        return bool(self._recent_turns)

    def _resolve_runtime_spec(self, requested_model: str | None) -> dict[str, str]:
        pid = self.provider_id
        cfg = get_brain_config(self._config_path)
        env_map = read_dotenv_map()
        load_dotenv()

        if pid == "watergate_gemini":
            ov = (cfg.get("builtin_overrides") or {}).get("watergate_gemini") or {}
            base_url = str(ov.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").strip()
            api_key = (env_map.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()
            models = ov.get("models") if isinstance(ov.get("models"), list) else []
            default_m = models[0] if models else "gemini-2.5-flash"
            return {
                "name": "Gemini 官方 API 水闸",
                "protocol": "gemini",
                "base_url": base_url,
                "api_key": api_key,
                "model": (requested_model or default_m).strip(),
                "use_proxy": "proxy",
            }

        if pid in ("watergate_openai", "watergate"):
            ov = (cfg.get("builtin_overrides") or {}).get("watergate_openai") or {}
            base_url = str(
                ov.get("base_url")
                or env_map.get("OPENAI_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or "https://api.openai.com/v1"
            ).strip()
            api_key = (
                env_map.get("OPENAI_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or env_map.get("OPENAI_BOUNTY_API_KEY")
                or os.environ.get("OPENAI_BOUNTY_API_KEY")
                or ""
            ).strip()
            default_m = (
                env_map.get("OPENAI_API_GO_MODEL")
                or os.environ.get("OPENAI_API_GO_MODEL")
                or "gpt-4.1-mini"
            ).strip()
            return {
                "name": "OpenAI 官方 API 水闸",
                "protocol": "openai",
                "base_url": base_url,
                "api_key": api_key,
                "model": (requested_model or default_m).strip(),
                "use_proxy": "auto",
            }

        cprov = find_custom_provider(pid, config_path=self._config_path, only_enabled=True)
        if cprov is None:
            raise RuntimeError(f"自定义 API 渠道 `{pid}` 未找到或已被停用。")
        eff_model = (
            (requested_model or "").strip()
            or str(cprov.get("default_model") or "").strip()
            or (cprov["models"][0] if cprov.get("models") else "")
        )
        if not eff_model:
            raise RuntimeError(f"自定义渠道「{cprov['name']}」尚未配置模型名称。")
        return {
            "name": str(cprov["name"]),
            "protocol": str(cprov["protocol"]),
            "base_url": str(cprov["base_url"]),
            "api_key": str(cprov["api_key"]),
            "model": eff_model,
            "use_proxy": str(cprov.get("use_proxy") or "auto"),
        }

    async def ask(
        self,
        prompt: str,
        route: Any,
        vault_cards: list[tuple[str, str]],
        guard_alerts: list[str],
        attachments: list[Path] | None = None,
        recent_handoff: str = "",
    ) -> str:
        spec = self._resolve_runtime_spec(getattr(route, "model", None))
        image_parts: list[tuple[str, str]] = []
        att_notes: list[str] = []

        for p in attachments or []:
            suf = p.suffix.lower()
            if suf in IMAGE_EXTS:
                encoded = _encode_image_attachment(p)
                if encoded is not None:
                    image_parts.append(encoded)
                    att_notes.append(f"\n[已附带多模态原图：{p.name}]")
                else:
                    att_notes.append(f"\n[图片附件 {p.name} 无法读取或超出 12MB 限制]")
            else:
                snippet, status = extract_attachment_file(p, max_chars=6000)
                if status == "ok" and snippet is not None:
                    att_notes.append(f"\n--- 附件 {p.name} ---\n{snippet}")
                else:
                    att_notes.append(f"\n[附件：{p.name}（格式 {suf or 'unknown'}）]")

        identity_note = (
            f"\n[本轮真实执行引擎（代码注入，严禁虚报其他模型）："
            f"model={spec['model']} | tag={getattr(route, 'tag', spec['name'])} | 通道={spec['name']}]"
        )
        sys_prompt, user_turn_msg = build_cold_start_prompt(
            prompt + "".join(att_notes) + identity_note,
            vault_cards=vault_cards,
            guard_alerts=guard_alerts,
            include_agents=False,
            recent_handoff=recent_handoff,
            split_layout=True,
        )
        history = () if recent_handoff else tuple(self._recent_turns[-3:])
        reply, _ms = await asyncio.to_thread(
            execute_protocol_call_sync,
            protocol=spec["protocol"],
            base_url=spec["base_url"],
            api_key=spec["api_key"],
            model=spec["model"],
            system_prompt=sys_prompt,
            history=history,
            user_text=user_turn_msg,
            image_parts=image_parts,
            use_proxy=spec["use_proxy"],
            max_tokens=4096,
            temperature=0.3,
            effort=str(getattr(route, "effort", "medium") or "medium"),
            timeout_sec=110.0,
        )
        clean_reply = reply.strip() or "已完成。"
        self._recent_turns.append((prompt, clean_reply))
        if len(self._recent_turns) > 3:
            self._recent_turns = self._recent_turns[-3:]
        return clean_reply

    async def destroy(self, reason: str) -> None:
        self._recent_turns.clear()


# ---------------------------------------------------------------------------
# 4. 实时测通 (test_provider_connectivity) 与模型列表自动拉取 (fetch_provider_models)
# ---------------------------------------------------------------------------
def _find_agy_exe() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path(os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"))
    return str(candidate) if candidate.exists() else None


def _find_codex_cmd() -> list[str] | None:
    npm_root = Path(os.path.expandvars(r"%APPDATA%\npm"))
    codex_js = npm_root / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    node_exe = shutil.which("node") or (
        r"C:\Program Files\nodejs\node.exe" if Path(r"C:\Program Files\nodejs\node.exe").exists() else None
    )
    if node_exe and codex_js.exists():
        return [node_exe, str(codex_js)]
    for name in ("codex.cmd", "codex"):
        found = shutil.which(name)
        if found:
            return [found]
    candidate = npm_root / "codex.cmd"
    return [str(candidate)] if candidate.exists() else None


def inspect_codex_auth_status() -> dict[str, Any]:
    """零密钥泄露检查本机 Codex OAuth 登录状态与缓存模型列表。"""
    cmd = _find_codex_cmd()
    if not cmd:
        return {"installed": False, "logged_in": False, "auth_mode": "", "models": []}
    auth_file = Path.home() / ".codex" / "auth.json"
    models_cache = Path.home() / ".codex" / "models_cache.json"
    models: list[str] = []
    if models_cache.is_file():
        try:
            mc = json.loads(models_cache.read_text(encoding="utf-8", errors="replace"))
            if isinstance(mc, Mapping) and isinstance(mc.get("models"), list):
                models = [
                    str(m.get("slug"))
                    for m in mc["models"]
                    if isinstance(m, Mapping) and m.get("slug")
                ]
        except Exception:
            pass
    if not models and MODEL_CACHE_FILE.is_file():
        try:
            cat = json.loads(MODEL_CACHE_FILE.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cat, Mapping) and isinstance(cat.get("codex_models"), list):
                models = [str(x) for x in cat["codex_models"] if x]
        except Exception:
            pass
    if not models:
        models = ["gpt-6.2-sol", "gpt-6.2-astra"]

    has_auth = False
    auth_mode = ""
    if auth_file.is_file():
        try:
            data = json.loads(auth_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, Mapping):
                auth_mode = str(data.get("auth_mode") or "")
                toks = data.get("tokens")
                has_auth = bool(
                    (isinstance(toks, Mapping) and (toks.get("access_token") or toks.get("refresh_token")))
                    or data.get("OPENAI_API_KEY")
                )
        except Exception:
            pass

    return {
        "installed": cmd is not None,
        "logged_in": bool(cmd is not None and has_auth),
        "auth_mode": auth_mode or ("chatgpt" if has_auth else ""),
        "models": models,
    }


def inspect_agy_status() -> dict[str, Any]:
    """零密钥泄露检查本机 Antigravity (`agy.exe`) 登录态、熔断态与缓存模型。"""
    exe = _find_agy_exe()
    if not exe:
        return {"installed": False, "logged_in": False, "tripped": False, "trip_reason": "", "models": []}
    meta = inspect_agy_credential_metadata()
    tripped, reason = is_agy_auth_tripped()
    models: list[str] = []
    if MODEL_CACHE_FILE.is_file():
        try:
            cat = json.loads(MODEL_CACHE_FILE.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cat, Mapping) and isinstance(cat.get("models"), list):
                models = [str(x) for x in cat["models"] if x]
        except Exception:
            pass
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
    logged_in = bool(exe and meta.get("has_refresh_token") and not tripped)
    return {
        "installed": exe is not None,
        "logged_in": logged_in,
        "tripped": tripped,
        "trip_reason": reason if tripped else "",
        "models": models,
    }


def _resolve_api_credentials_for_spec(
    provider_spec: str | Mapping[str, Any],
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """统一解析已保存渠道 ID 或前端弹窗草稿（未填新 Key 时自动回退读取已保存 Key，实现『免重输直接测通』）。"""
    cfg = get_brain_config(config_path)
    env_map = read_dotenv_map(env_path)
    if isinstance(provider_spec, str):
        raw: dict[str, Any] = {"provider_id": provider_spec}
    else:
        raw = dict(provider_spec)

    pid = str(raw.get("provider_id") or raw.get("id") or "").strip()
    if pid in ("agy", "codex"):
        return {"provider_id": pid}

    if pid == "domestic":
        raw_key = raw.get("api_key")
        key = (
            (env_map.get("DOMESTIC_API_KEY") or os.environ.get("DOMESTIC_API_KEY") or "")
            if is_masked_or_keep(str(raw_key) if raw_key is not None else None)
            else str(raw_key or "").strip()
        )
        base_url = str(
            raw.get("base_url")
            or env_map.get("DOMESTIC_BASE_URL")
            or os.environ.get("DOMESTIC_BASE_URL")
            or "https://api.deepseek.com/v1"
        ).strip()
        model = str(
            raw.get("model")
            or raw.get("default_model")
            or env_map.get("DOMESTIC_MODEL")
            or os.environ.get("DOMESTIC_MODEL")
            or "deepseek-chat"
        ).strip()
        return {
            "provider_id": "domestic",
            "protocol": "openai",
            "base_url": base_url,
            "api_key": key,
            "model": model,
            "use_proxy": "direct",
        }

    if pid in ("watergate_openai", "watergate"):
        ov = (cfg.get("builtin_overrides") or {}).get("watergate_openai") or {}
        raw_key = raw.get("api_key")
        key = (
            (
                env_map.get("OPENAI_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or env_map.get("OPENAI_BOUNTY_API_KEY")
                or os.environ.get("OPENAI_BOUNTY_API_KEY")
                or ""
            )
            if is_masked_or_keep(str(raw_key) if raw_key is not None else None)
            else str(raw_key or "").strip()
        )
        base_url = str(
            raw.get("base_url")
            or ov.get("base_url")
            or env_map.get("OPENAI_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.openai.com/v1"
        ).strip()
        model = str(
            raw.get("model")
            or env_map.get("OPENAI_API_GO_MODEL")
            or os.environ.get("OPENAI_API_GO_MODEL")
            or "gpt-4.1-mini"
        ).strip()
        return {
            "provider_id": "watergate_openai",
            "protocol": "openai",
            "base_url": base_url,
            "api_key": key,
            "model": model,
            "use_proxy": "auto",
        }

    if pid == "watergate_gemini":
        ov = (cfg.get("builtin_overrides") or {}).get("watergate_gemini") or {}
        raw_key = raw.get("api_key")
        key = (
            (env_map.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "")
            if is_masked_or_keep(str(raw_key) if raw_key is not None else None)
            else str(raw_key or "").strip()
        )
        base_url = str(
            raw.get("base_url")
            or ov.get("base_url")
            or "https://generativelanguage.googleapis.com/v1beta"
        ).strip()
        models = ov.get("models") if isinstance(ov.get("models"), list) else []
        model = str(raw.get("model") or (models[0] if models else "gemini-2.5-flash")).strip()
        return {
            "provider_id": "watergate_gemini",
            "protocol": "gemini",
            "base_url": base_url,
            "api_key": key,
            "model": model,
            "use_proxy": "proxy",
        }

    # Custom provider (either saved or unsaved draft)
    saved = find_custom_provider(pid, config_path=config_path, only_enabled=False) if pid else None
    raw_key = raw.get("api_key")
    if is_masked_or_keep(str(raw_key) if raw_key is not None else None):
        key = str(saved.get("api_key") or "") if saved else ""
    else:
        key = str(raw_key or "").strip()

    protocol = str(raw.get("protocol") or (saved.get("protocol") if saved else "openai")).strip().lower()
    if protocol not in VALID_PROTOCOLS:
        protocol = "openai"
    base_url = str(raw.get("base_url") or (saved.get("base_url") if saved else "")).strip()
    use_proxy = str(raw.get("use_proxy") or (saved.get("use_proxy") if saved else "auto")).strip().lower()

    raw_models = raw.get("models")
    parsed_models: list[str] = []
    if isinstance(raw_models, str):
        parsed_models = [x.strip() for x in re.split(r"[,，\n;]+", raw_models) if x.strip()]
    elif isinstance(raw_models, Sequence):
        parsed_models = [str(x).strip() for x in raw_models if str(x).strip()]
    elif saved and saved.get("models"):
        parsed_models = list(saved["models"])

    model = (
        str(raw.get("model") or "").strip()
        or str(raw.get("default_model") or "").strip()
        or (parsed_models[0] if parsed_models else "")
        or (str(saved.get("default_model") or "") if saved else "")
    )
    return {
        "provider_id": pid or "draft",
        "protocol": protocol,
        "base_url": base_url,
        "api_key": key,
        "model": model,
        "use_proxy": use_proxy,
    }


def test_provider_connectivity(
    provider_spec: str | Mapping[str, Any],
    model: str | None = None,
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """一键实测任意订阅账号或 API 渠道（含弹窗中尚未保存的草稿凭据）。"""
    spec = _resolve_api_credentials_for_spec(provider_spec, config_path=config_path, env_path=env_path)
    pid = spec["provider_id"]

    if pid == "agy":
        exe = _find_agy_exe()
        if not exe:
            return {"ok": False, "latency_ms": 0, "model": "agy", "detail": "", "error": "本机未找到 agy.exe"}
        t0 = time.perf_counter()
        try:
            rc, out, err = run_agy_sync([exe, "models"], timeout=12.0)
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            if rc != 0:
                return {
                    "ok": False,
                    "latency_ms": elapsed_ms,
                    "model": "agy",
                    "detail": "",
                    "error": (err or out or f"exit={rc}")[:200],
                }
            models: list[str] = []
            for ln in out.splitlines():
                s = ln.strip()
                if not s:
                    continue
                parts = s.split("\t")
                models.append(parts[-1].strip() if len(parts) >= 2 else s)
            clear_agy_auth_breaker()
            return {
                "ok": True,
                "latency_ms": elapsed_ms,
                "model": model or (models[0] if models else "Gemini 4"),
                "reply_preview": f"在线 · 可用模型 {len(models)} 个",
                "detail": f"在线 · 可用模型 {len(models)} 个",
                "sample_models": models[:10],
                "error": "",
            }
        except Exception as exc:
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            return {"ok": False, "latency_ms": elapsed_ms, "model": "agy", "detail": "", "error": str(exc)[:220]}

    if pid == "codex":
        cmd = _find_codex_cmd()
        if not cmd:
            return {"ok": False, "latency_ms": 0, "model": "codex", "detail": "", "error": "本机未安装 codex CLI"}
        t0 = time.perf_counter()
        try:
            child_env = resolve_working_proxy_env(os.environ)
            proc = subprocess.run(
                [*cmd, "login", "status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8.0,
                env=child_env,
                **win_subprocess_kwargs(),
            )
            status_txt = ((proc.stdout or "") + " " + (proc.stderr or "")).strip()
            c_info = inspect_codex_auth_status()
            if proc.returncode != 0 or ("not logged in" in status_txt.lower() and not c_info["logged_in"]):
                elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
                return {
                    "ok": False,
                    "latency_ms": elapsed_ms,
                    "model": "codex",
                    "detail": "",
                    "error": status_txt[:180] or "Codex 尚未登录，请点击「换号/重登」完成授权",
                }
            # 进一步验证代理至 OpenAI 端点网络连通
            px = detect_local_proxy_url(child_env)
            net_note = "直连/TUN"
            if px:
                ep = urllib.parse.urlsplit(px)
                with socket.create_connection((ep.hostname or "127.0.0.1", ep.port or 7890), timeout=2.5):
                    net_note = f"代理 {ep.hostname}:{ep.port}"
            else:
                with socket.create_connection(("api.openai.com", 443), timeout=2.5):
                    pass
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            models = c_info["models"]
            detail = f"在线 · {status_txt or 'OAuth 已登录'} ({net_note} · 模型 {len(models)} 个)"
            return {
                "ok": True,
                "latency_ms": elapsed_ms,
                "model": model or (models[0] if models else "gpt-6.2-sol"),
                "reply_preview": detail,
                "detail": detail,
                "sample_models": models[:10],
                "error": "",
            }
        except Exception as exc:
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            return {
                "ok": False,
                "latency_ms": elapsed_ms,
                "model": "codex",
                "detail": "",
                "error": f"Codex 网络或认证检测异常：{exc}"[:220],
            }

    eff_model = (model or spec.get("model") or "").strip()
    api_key = str(spec.get("api_key") or "").strip()
    base_url = str(spec.get("base_url") or "").strip()
    protocol = str(spec.get("protocol") or "openai").strip().lower()
    use_proxy = str(spec.get("use_proxy") or "auto").strip().lower()

    if not api_key:
        return {"ok": False, "latency_ms": 0, "model": eff_model, "reply_preview": "", "detail": "", "error": "未填写 API Key"}
    if not base_url or base_url == "https://":
        return {"ok": False, "latency_ms": 0, "model": eff_model, "reply_preview": "", "detail": "", "error": "未填写接口 Base URL"}
    if not eff_model:
        return {
            "ok": False,
            "latency_ms": 0,
            "model": "",
            "reply_preview": "",
            "detail": "",
            "error": "请先填写或拉取至少一个测试模型名称",
        }

    t0 = time.perf_counter()
    try:
        # OpenAI 官方默认地址的 gpt-6.2-* / responses 专属模型优先兼容 Responses API
        if (
            pid == "watergate_openai"
            and "api.openai.com" in base_url.lower()
            and ("6.2" in eff_model.lower() or "5." in eff_model.lower())
        ):
            from core.watergate import OpenAIResponsesTransport

            tr = OpenAIResponsesTransport(proxy_url=detect_local_proxy_url() or None)
            wg_res = tr.call(
                model=eff_model,
                user_message="Reply with OK only.",
                api_key=api_key,
                prefer_bounty_key=False,
                effort="low",
                max_output_tokens=64,
                timeout_sec=20.0,
            )
            ms = int(round(wg_res.latency_ms))
            prev = (wg_res.text or "OK").strip()[:60]
            return {
                "ok": True,
                "latency_ms": ms,
                "model": wg_res.model or eff_model,
                "reply_preview": prev,
                "detail": f"连通正常 ({ms} ms) · 回复: {prev}",
                "error": "",
            }

        reply, elapsed_ms = execute_protocol_call_sync(
            protocol=protocol,
            base_url=base_url,
            api_key=api_key,
            model=eff_model,
            user_text="Reply with OK only.",
            use_proxy=use_proxy,
            max_tokens=16,
            temperature=0.0,
            timeout_sec=20.0,
        )
        ms = int(round(elapsed_ms))
        prev = (reply or "OK").strip()[:60]
        return {
            "ok": True,
            "latency_ms": ms,
            "model": eff_model,
            "reply_preview": prev,
            "detail": f"连通正常 ({ms} ms) · 回复: {prev}",
            "error": "",
        }
    except Exception as exc:
        ms = int(round((time.perf_counter() - t0) * 1000))
        clean_err = scrub_secret(str(exc), api_key)[:240]
        return {
            "ok": False,
            "latency_ms": ms,
            "model": eff_model,
            "reply_preview": "",
            "detail": "",
            "error": clean_err,
        }


def fetch_provider_models(
    provider_spec: str | Mapping[str, Any],
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """一键向目标 API 供应商请求 `/models` 自动发现可用模型 ID 列表。"""
    spec = _resolve_api_credentials_for_spec(provider_spec, config_path=config_path, env_path=env_path)
    pid = spec["provider_id"]
    if pid == "agy":
        st = inspect_agy_status()
        return {"ok": True, "models": st["models"], "error": ""}
    if pid == "codex":
        st = inspect_codex_auth_status()
        return {"ok": True, "models": st["models"], "error": ""}

    api_key = str(spec.get("api_key") or "").strip()
    base_url = str(spec.get("base_url") or "").strip()
    protocol = str(spec.get("protocol") or "openai").strip().lower()
    use_proxy = str(spec.get("use_proxy") or "auto").strip().lower()

    if not api_key:
        return {"ok": False, "models": [], "error": "请先填写 API Key 再拉取模型列表"}
    if not base_url or base_url == "https://":
        return {"ok": False, "models": [], "error": "请先填写接口 Base URL"}

    if protocol == "gemini":
        url = _normalize_gemini_models_url(base_url)
        headers = {"x-goog-api-key": api_key, "User-Agent": "JarvisCore/1.0"}
    elif protocol == "anthropic":
        url = _normalize_anthropic_models_url(base_url)
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "JarvisCore/1.0",
        }
    else:
        url = _normalize_openai_models_url(base_url)
        headers = {"Authorization": f"Bearer {api_key}", "User-Agent": "JarvisCore/1.0"}

    openers = build_smart_openers(base_url, use_proxy)
    last_err: Exception | None = None
    for idx, opener in enumerate(openers):
        req = urllib.request.Request(url, headers=headers, method="GET")
        t_out = 10.0 if (idx == 0 and len(openers) > 1) else 15.0
        try:
            with opener.open(req, timeout=t_out) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw_text)
            models: list[str] = []
            if isinstance(data, Mapping):
                if isinstance(data.get("data"), list):
                    for it in data["data"]:
                        if isinstance(it, Mapping) and it.get("id"):
                            models.append(str(it["id"]).strip())
                elif isinstance(data.get("models"), list):
                    for it in data["models"]:
                        if isinstance(it, Mapping):
                            mid = str(it.get("name") or it.get("id") or "").strip()
                            if mid.startswith("models/"):
                                mid = mid[len("models/") :]
                            if mid:
                                models.append(mid)
            deduped = list(dict.fromkeys(models))
            if not deduped:
                return {"ok": False, "models": [], "error": "接口返回成功但未解析到模型列表，请手动添加模型名"}
            return {"ok": True, "models": deduped[:120], "error": ""}
        except urllib.error.HTTPError as he:
            try:
                body = he.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                body = str(he)
            return {"ok": False, "models": [], "error": scrub_secret(f"HTTP {he.code}: {body}", api_key)}
        except Exception as exc:
            last_err = exc
            continue

    return {"ok": False, "models": [], "error": scrub_secret(f"拉取失败: {last_err}", api_key)}


# ---------------------------------------------------------------------------
# 5. 一键路由预设生成与脱敏状态组装 (供 Cockpit Web API 读取)
# ---------------------------------------------------------------------------
def build_routing_preset(
    preset_name: str,
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, dict[str, Any]]:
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
        return build_routing_preset("default_dual_oauth", config_path=config_path, env_path=env_path)
    tiers = _derive_tiers(connected.get("agy", {}).get("models", []), connected.get("codex", {}).get("models", []))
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
                targets.append({"provider_id": pid, "model": model, "effort": effort})
        if slot == "fallback":
            targets.sort(key=lambda target: target["provider_id"] != "domestic")
        if targets:
            slots[slot] = dict(zip(("primary", "fallback_1", "fallback_2"), [*targets, None, None]))
    return slots


def build_connected_default_slots(*, config_path: Path | None = None, env_path: Path = ENV_FILE) -> dict:
    connected = _load_connected_catalog(config_path, env_path)
    return _connected_slots(connected, config_path, env_path)


def resolve_auto_default_slots(*, config_path: Path | None = None, env_path: Path = ENV_FILE) -> dict | None:
    """Preserve explicit routing and the dynamic dual-CLI policy, otherwise select connected targets."""
    cfg = get_brain_config(config_path)
    if cfg.get("routing_slots"):
        return None
    connected = _connected_catalog(*_provider_catalog(cfg, read_dotenv_map(env_path)))
    if "agy" in connected and "codex" in connected:
        return None
    return _connected_slots(connected, config_path, env_path)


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
        for key, lbl in (
            ("hydrogen", "Hydro"),
            ("carbon", "Carbon"),
            ("neon", "Neon"),
            ("argon", "Argon"),
            ("opus", "Opus"),
            ("sonnet", "Sonnet"),
        ):
            if key in mlow:
                return f"{lbl}·{eff_short}"
        return f"AGY·{eff_short}"
    if provider_id == "codex":
        if "astra" in mlow:
            return f"Astra·{eff_short}"
        if "sol" in mlow:
            return f"Sol·{eff_short}"
        return f"Codex·{eff_short}"
    if provider_id == "domestic":
        return "DeepSeek"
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
    default_preview = _connected_slots(connected, config_path, env_path)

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

    slots_out: list[dict[str, Any]] = []
    effective_slots_raw: dict[str, Any] = {}
    for sdef in BRAIN_SLOT_DEFINITIONS:
        sk = sdef["slot"]
        raw_slot = saved_slots.get(sk) or default_preview.get(sk) or {}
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


def _provider_catalog(cfg: dict, env_map: dict) -> tuple[list[dict], list[dict]]:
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
    dom_key = env_map.get("DOMESTIC_API_KEY") or ""
    dom_base = env_map.get("DOMESTIC_BASE_URL") or "https://api.deepseek.com/v1"
    dom_default = env_map.get("DOMESTIC_MODEL") or "deepseek-chat"
    dom_models = list(
        dict.fromkeys(
            [
                dom_default,
                *(dom_ov.get("models") if isinstance(dom_ov.get("models"), list) else []),
                "deepseek-chat",
                "deepseek-reasoner",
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

    return builtin_providers, masked_customs


def get_masked_cockpit_state(
    *,
    config_path: Path | None = None,
    env_path: Path = ENV_FILE,
) -> dict[str, Any]:
    """生成供前端配置中心渲染的全量脱敏状态（100% 零明文密钥、零密码哈希）。"""
    cfg = get_brain_config(config_path)
    env_map = read_dotenv_map(env_path)
    builtin_providers, masked_customs = _provider_catalog(cfg, env_map)
    saved_slots = cfg.get("routing_slots") or {}
    overview = _slots_summary(cfg, builtin_providers, masked_customs, config_path, env_path)
    effective_slots = overview["effective_slots"]

    cloud_host = (env_map.get("JARVIS_CLOUD_HOST") or (get_cloud_host(env_file=env_path) if env_path == ENV_FILE else "")).strip()
    return {
        "active_preset": cfg.get("active_preset") or "system_default",
        "has_custom_routing": bool(saved_slots),
        "slot_definitions": list(BRAIN_SLOT_DEFINITIONS),
        "routing_slots": saved_slots,
        "effective_slots": effective_slots,
        "overview": overview,
        "builtin_providers": builtin_providers,
        "custom_providers": masked_customs,
        "templates": list(PROVIDER_TEMPLATES),
        "ecs_host": cloud_host,
    }
