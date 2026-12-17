"""Per-account, read-only API model discovery. Routing never waits for a provider."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from core.identity import private_json_lock, read_private_json, write_private_json
from core.paths import get_data_dir, require_plain_path

REFRESH = 24 * 3600
RETRY = 30 * 60
MAX_AGE = 14 * REFRESH
DEEPSEEK = "https://api.deepseek.com/v1"
FLASH = "deepseek-flash"
_LEGACY = {"deepseek-chat", "deepseek-reasoner", "deepseek-v4-flash"}
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_:./+-]{0,126}")
_lock = threading.Lock()
_busy = False
_wake = 0.0
_memo = {}


def official_deepseek(base):
    try:
        url = urlsplit(base)
        return (url.scheme == "https" and url.hostname == "api.deepseek.com"
                and url.port in (None, 443) and url.username is None)
    except (TypeError, ValueError):
        return False


def _coordinate(base, protocol, key):
    # Never persist tokens, raw URLs, customer names, or responses.
    return hashlib.sha256(json.dumps([base.rstrip("/"), protocol, key]).encode()).hexdigest()


def _safe_ids(values):
    return list(dict.fromkeys(x for x in values if isinstance(x, str) and _MODEL.fullmatch(x)
                              and ".." not in x and "//" not in x))[:512]


def _path(data_dir):
    base = Path(data_dir) if data_dir else get_data_dir(auto_bootstrap=False)
    return require_plain_path(base / "build" / "api-models.json")


def _read(path):
    try:
        stamp = path.stat()
        version = (stamp.st_mtime_ns, stamp.st_size)
        with _lock:
            saved = _memo.get(path)
            if saved and saved[0] == version:
                return saved[1]
        data = read_private_json(path, {}) if stamp.st_size <= 2_000_000 else {}
        if not isinstance(data, dict):
            return {}
        with _lock:
            if len(_memo) >= 16:
                _memo.clear()
            _memo[path] = (version, data)
        return data
    except (ValueError, OSError, RecursionError):
        return {}


def _entry(base, key, protocol="openai", data_dir=None):
    if not base or not key:
        return {}
    try:
        item = _read(_path(data_dir)).get(_coordinate(base, protocol, key))
        if isinstance(item, dict) and 0 <= time.time() - float(item["ts"]) <= MAX_AGE:
            return item
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {}


def available(base, key, protocol="openai", *, data_dir=None):
    names = _entry(base, key, protocol, data_dir).get("ids")
    return _safe_ids(names) if isinstance(names, list) else []


def _series(name):
    """Only a version number may vary. Never promote between sizes, modalities or release channels."""
    name = name.lower()
    if re.search(r"(?:^|[-_.])(preview|beta|alpha|experimental|exp|rc\d*|test|latest|draft|deprecated|legacy)(?:$|[-_.])", name):
        return None
    # Dated snapshots are pins. Do not mistake dates or context sizes for releases.
    if re.search(r"(?<!\d)20\d{2}[-_.]?\d{2}[-_.]?\d{2}(?!\d)", name):
        return None
    match = re.fullmatch(r"(claude-(?:sonnet|opus|haiku)-)(\d{1,2}-\d{1,2})()", name)
    if not match:
        match = re.fullmatch(r"([a-z][a-z0-9./_-]*?[-_]v?)(\d{1,2}(?:\.\d{1,3})*)([-_][a-z][a-z_-]*)?", name)
    if not match:
        return None
    prefix, version, suffix = match.groups()
    return (prefix, suffix or ""), tuple(map(int, re.split(r"[.-]", version)))


def resolve_model(base, model, key="", *, protocol="openai", policy="", data_dir=None, ids=None):
    """Manual pins win. Migrate retired aliases only on the verified official origin."""
    if not model or policy == "pinned":
        return model
    direct = official_deepseek(base)
    if direct and model in _LEGACY:
        model = FLASH
    parsed = _series(model)
    if not parsed and not (direct and model == FLASH):
        return model
    names = available(base, key, protocol, data_dir=data_dir) if ids is None else _safe_ids(ids)
    if not names or (model in names and policy != "auto"):
        return model
    if direct and model == FLASH:
        if FLASH in names:
            return FLASH
        parsed = _series("deepseek-v4-flash")
    series, old = parsed
    choices = []
    for name in names:
        item = _series(name)
        if item and item[0] == series and item[1] > old:
            choices.append((item[1], name))
    return max(choices)[1] if choices else model


def chat_options(base, model, *, reasoning=False):
    """The official Flash alias defaults to thinking. Keep short/tool calls non-thinking."""
    if official_deepseek(base) and (model == FLASH or re.fullmatch(r"deepseek-v[\d.]+-flash", model or "")):
        return {"thinking": {"type": "enabled" if reasoning else "disabled"}}
    return {}


def _refresh(discover, path, fetch):
    failed = False
    seen = set()
    for spec in discover():
        base, key = spec.get("base_url", ""), spec.get("api_key", "")
        protocol = spec.get("protocol", "openai")
        if not base or not key:
            continue
        ident = _coordinate(base, protocol, key)
        if ident in seen:
            continue
        seen.add(ident)
        if len(seen) > 32:
            break
        try:
            old = _read(path).get(ident)
            stamp = old.get("ts") if isinstance(old, dict) else None
            if (isinstance(stamp, (int, float)) and 0 <= time.time() - stamp < REFRESH
                    and isinstance(old.get("ids"), list) and _safe_ids(old["ids"])):
                continue
            result = fetch(spec)
            names = _safe_ids(result.get("models", [])) if result.get("ok") else []
            if not names:
                failed = True
                continue
            with private_json_lock(path):
                records = dict(_read(path))
                records[ident] = {"ts": time.time(), "ids": names}
                # Bound history even with frequent key rotation.
                if len(records) > 40:
                    records = dict(list(records.items())[-40:])
                write_private_json(path, records)
                with _lock:
                    _memo.pop(path, None)
        except (ValueError, OSError, TypeError, RuntimeError, AttributeError):
            failed = True
    return not failed


def schedule(discover, *, data_dir=None, fetch=None):
    """Start at most one metadata worker per process, without queuing work on each chat."""
    global _busy, _wake
    if fetch is None and os.environ.get("JARVIS_TEST_MODE") == "1":
        return False
    with _lock:
        if _busy or time.monotonic() < _wake:
            return False
        _busy = True

    def run():
        global _busy, _wake
        try:
            from app.http_providers import query_model_list
            _refresh(discover, _path(data_dir), fetch or query_model_list)
        except Exception:
            # Discovery must never break chat, including for unreadable local configuration.
            pass
        finally:
            with _lock:
                _busy = False
                _wake = time.monotonic() + RETRY

    try:
        threading.Thread(target=run, name="JarvisModelList", daemon=True).start()
    except RuntimeError:
        with _lock:
            _busy = False
        return False
    return True
