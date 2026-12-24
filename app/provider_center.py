"""Status and explicit refresh for the local cockpit. No model inference or routing edits."""
from __future__ import annotations

import threading
import time
from urllib.parse import urlsplit

from core import api_catalog

_OFFICIAL = {"api.openai.com", "generativelanguage.googleapis.com", "api.deepseek.com", "api.anthropic.com",
             "api.moonshot.cn", "api.moonshot.ai", "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"}
_BUILTINS = {"domestic", "watergate_openai", "watergate_gemini"}
_busy = set()
_lock = threading.Lock()
REENTER = "接口地址或协议已更改，请重新输入该接口的密钥。"


def origin(base):
    try:
        url = urlsplit(base)
        if (not url.hostname or url.username is not None or url.query or url.fragment or "\\" in base
                or any(ch.isspace() for ch in base)):
            return "invalid"
        if url.hostname in ("127.0.0.1", "::1", "localhost") and url.scheme in ("http", "https"):
            return "localApi"
        if url.scheme == "https":
            return "official" if url.hostname in _OFFICIAL and url.port in (None, 443) else "custom"
    except (TypeError, ValueError):
        pass
    return "invalid"


def _changed(old, new):
    return any(str(old.get(k, "")).rstrip("/") != str(new.get(k, "")).rstrip("/")
               for k in ("base_url", "protocol"))


def check_draft(raw, spec, config_path, env_path):
    from app import brain_config as bc
    if spec.get("api_key") and bc.is_masked_or_keep(str(raw.get("api_key") or "__KEEP__")):
        saved = bc._resolve_api_credentials_for_spec(spec["provider_id"], config_path=config_path, env_path=env_path)
        if _changed(saved, spec):
            return REENTER
    if spec.get("api_key") and origin(spec.get("base_url", "")) == "invalid":
        return "请填写 HTTPS 或本机接口地址，密钥单独填写。"
    return ""


def check_save(body, config_path, env_path):
    from app import brain_config as bc
    action = str(body.get("action") or "").strip().lower()
    if action in ("toggle_custom", "delete_custom"):
        return ""
    builtin = action == "save_builtin"
    if builtin:
        pid = str(body.get("id") or body.get("provider_id") or "").strip()
        if pid not in _BUILTINS:
            return "未知 API 渠道"
        saved = bc._resolve_api_credentials_for_spec(pid, config_path=config_path, env_path=env_path)
        body["base_url"] = str(body.get("base_url") or saved["base_url"]).strip().rstrip("/")
        target = dict(saved, base_url=body["base_url"])
    else:
        target = bc._sanitize_custom_provider(body)
        saved = bc.find_custom_provider(target["id"], config_path=config_path)
    key = str(body.get("api_key") or "").strip()
    if saved and saved.get("api_key") and _changed(saved, target):
        if not key or bc.is_masked_or_keep(key) or body.get("clear_key"):
            return REENTER
    if origin(target.get("base_url", "")) == "invalid" and (key or (saved and saved.get("api_key"))):
        if not saved or _changed(saved, target) or (key and not bc.is_masked_or_keep(key)):
            return "请填写 HTTPS 或本机接口地址，密钥单独填写。"
    return ""


def enrich(providers, keys, cache_path):
    from app import model_sync
    for item in providers:
        pid = item["id"]
        if item.get("kind") == "oauth":
            item["source"] = "cli_api" if item.get("cli_api") else "subscription"
            if not item["connected"]:
                continue
            agy, saved, stamp = model_sync._read_catalog(cache_path, model_sync._stamp(cache_path))
            names = agy
            if pid == "codex":
                path = model_sync.codex_home() / "models_cache.json"
                info = model_sync._stamp(path)
                live = model_sync._read_codex(path, info) if info else None
                names = saved if live is None else live
                stamp = info[0] / 1e9 if live else 0
            item["catalog_models"] = list(names)
            item["directory"] = {"status": "local" if names else "unknown",
                                 "updated": int(stamp) if 0 < stamp <= time.time() else 0,
                                 "stale": not stamp or time.time() - stamp > model_sync.TTL_SEC}
        else:
            item["source"] = origin(item["base_url"])
            ref = item.get("provider_ref", pid)
            if item["source"] != "official" and pid in _BUILTINS:
                item["name"] = {"domestic": "DeepSeek / OpenAI", "watergate_openai": "OpenAI",
                                "watergate_gemini": "Gemini"}[pid] + " · " + (urlsplit(item["base_url"]).hostname
                                                                         if item["source"] != "invalid" else "API")
            if keys.get(ref) and item.get("enabled", True):
                item["directory"] = api_catalog.directory_status(item["base_url"], keys[ref], item["protocol"])


def refresh_saved(raw, *, config_path, env_path):
    """A refresh accepts only a saved ID, never an endpoint, prompt or key from a form."""
    from app import brain_config as bc, http_providers, model_sync
    pid = str(raw.get("provider_id") or "").strip()
    if set(raw) != {"refresh_saved", "provider_id"} or not pid:
        return {"ok": False, "error": "请先保存渠道。"}
    with _lock:
        if pid in _busy or len(_busy) >= 4:
            return {"ok": False, "error": "正在刷新，请稍后查看。"}
        _busy.add(pid)
    try:
        if pid in ("agy", "codex"):
            inspect = bc.inspect_agy_status if pid == "agy" else bc.inspect_codex_auth_status
            if not inspect().get("logged_in"):
                return {"ok": False, "error": "请先登录账号。"}
            ok = model_sync.refresh_cli_directory(pid, bc.MODEL_CACHE_FILE)
        else:
            if pid not in _BUILTINS and not (pid.startswith("custom:") and
                    bc.find_custom_provider(pid, config_path=config_path, only_enabled=True)):
                return {"ok": False, "error": "渠道未保存或已停用。"}
            spec = bc._resolve_api_credentials_for_spec(pid, config_path=config_path, env_path=env_path)
            if not spec.get("api_key"):
                return {"ok": False, "error": "请先保存密钥。"}
            ok = api_catalog.refresh_one(spec, http_providers.query_model_list)
        return {"ok": ok, "error": "" if ok else "本次无法更新目录，原有设置已保留。"}
    except (OSError, ValueError, RuntimeError, TypeError):
        return {"ok": False, "error": "目录刷新失败，原有设置已保留。"}
    finally:
        with _lock:
            _busy.discard(pid)
