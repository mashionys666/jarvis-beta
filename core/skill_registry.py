"""Jarvis OS 技能树注册表：状态机、安全配置落盘、8s 探针与动态工具暴露（纯标准库 + core.*）.

状态：LIT（点亮）/ CONFIGURED（已配置待验证，保留）/ DORMANT（休眠）/ BLOCKED（依赖未点亮）/ DEGRADED（探针失败）。
所有对外返回的字段值一律脱敏（``****``），绝不回显明文密钥、邮箱、IP 或本机路径。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from core import skill_nodes as _nodes
from core.i18n import get_lang, normalize_lang
from core.paths import ROOT_DIR, get_data_dir
from core.peer_settings import get_relay_settings
from core.settings import LEGACY_PROXY_NAME, environment_for_jarvis_child, get_setting, load_config_toml
from core.skill_nodes import SKILL_NODES, SkillField, SkillNode
from core.tool_catalog import BASE_LOCAL_TOOLS
from core.wecom_recipient import push_hint, validate_update

VALID_SKILL_STATES = ("LIT", "CONFIGURED", "DORMANT", "BLOCKED", "DEGRADED")
PROBE_TIMEOUT_SEC = 8.0
_MASK = "****"
_ENV_KEY_RE = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*=.*)$")
_STATE_LOCK = threading.RLock()


def _is_test_runtime() -> bool:
    return (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or os.environ.get("JARVIS_TEST_MODE", "").strip() == "1"
    )


def _test_tmp_dir() -> Path:
    d = Path(tempfile.gettempdir()) / f"jarvis_skill_test_{os.getpid()}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _node_map() -> dict[str, SkillNode]:
    return {n.id: n for n in SKILL_NODES}


def _find(skill_id: str) -> SkillNode | None:
    return _node_map().get(skill_id)


def _env_target() -> Path:
    raw = os.environ.get("JARVIS_ENV_FILE", "").strip()
    if raw:
        return Path(raw)
    if _is_test_runtime() and not os.environ.get("JARVIS_DATA_DIR", "").strip():
        return _test_tmp_dir() / ".env"
    dd = get_data_dir(auto_bootstrap=False)
    return ROOT_DIR / ".env" if dd == ROOT_DIR else dd / ".env"


def _state_path() -> Path:
    raw = os.environ.get("JARVIS_SKILLS_STATE_FILE", "").strip()
    if raw:
        return Path(raw)
    if _is_test_runtime() and not os.environ.get("JARVIS_DATA_DIR", "").strip():
        return _test_tmp_dir() / ".skills_state.json"
    return get_data_dir(auto_bootstrap=False) / ".skills_state.json"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    last: Exception | None = None
    for _ in range(8):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as e:  # Windows 句柄瞬时竞争
            last = e
            time.sleep(0.05)
    try:
        tmp.unlink()
    except OSError:
        pass
    if last:
        raise last


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("nodes"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"nodes": {}}


def _save_state(data: dict[str, Any]) -> None:
    try:
        _atomic_write(_state_path(), json.dumps(data, ensure_ascii=False, indent=2))
    except OSError:
        pass


def _field_value(f: SkillField) -> str:
    return _nodes.val(f.key, *f.aliases)


def _fingerprint(node: SkillNode) -> str:
    h = hashlib.sha256()
    for f in node.fields:
        key = f.fingerprint_key or f.key
        h.update(key.encode("utf-8") + b"\0" + _field_value(f).encode("utf-8") + b"\n")
    return h.hexdigest()


def _secret_values(node: SkillNode) -> list[str]:
    vals = {_field_value(f) for f in node.fields}
    for f in node.fields:
        vals.update(_nodes.get_setting(k) for k in (f.key, *f.aliases))
    return sorted((v for v in vals if v and len(v) >= 4), key=len, reverse=True)


def _scrub(text: str, secrets: list[str]) -> str:
    out = str(text or "")
    for s in secrets:
        out = out.replace(s, _MASK)
    return out


def _record(node: SkillNode, state: dict[str, Any]) -> dict[str, Any] | None:
    rec = state.get("nodes", {}).get(node.id)
    if isinstance(rec, dict):
        return rec
    return None


def _valid_probe(node: SkillNode, state: dict[str, Any]) -> dict[str, Any] | None:
    rec = _record(node, state)
    probe = rec.get("last_probe") if rec else None
    if isinstance(probe, dict) and probe.get("config_fingerprint") == _fingerprint(node):
        return probe
    return None


def _tenant_push_configured() -> bool:
    try:
        return all(get_relay_settings())
    except (AttributeError, OSError, ValueError):
        return False


def _evaluate(node: SkillNode, state: dict[str, Any], cache: dict[str, tuple[str, list[str]]]) -> tuple[str, list[str]]:
    """返回 (state, missing_deps)。"""
    if node.id in cache:
        return cache[node.id]
    cache[node.id] = ("DORMANT", [])  # 防环
    nm = _node_map()
    missing: list[str] = []
    for dep in node.depends_on:
        dn = nm.get(dep)
        if dn is None or _evaluate(dn, state, cache)[0] != "LIT":
            missing.append(dep)
    if missing:
        res = ("BLOCKED", missing)
    else:
        configured = bool(node.configured())
        probe = _valid_probe(node, state)
        if node.id == "notify.push" and _tenant_push_configured():
            res = ("LIT", [])
        elif node.id == "notify.push" and not configured and push_hint(_nodes.val, "en"):
            res = ("DEGRADED", [])
        elif probe is not None and probe.get("ok") is False and configured:
            res = ("DEGRADED", [])
        elif configured or (probe is not None and probe.get("ok") is True):
            res = ("LIT", [])
        else:
            res = ("DORMANT", [])
    cache[node.id] = res
    return res


def is_skill_lit(skill_id: str) -> bool:
    node = _find(skill_id)
    if node is None:
        return False
    with _STATE_LOCK:
        return _evaluate(node, _load_state(), {})[0] == "LIT"


def _view(node: SkillNode, lang: str, state: dict[str, Any], cache: dict[str, tuple[str, list[str]]]) -> dict[str, Any]:
    idx = 1 if lang == "en" else 0
    st, missing = _evaluate(node, state, cache)
    hint = push_hint(_nodes.val, lang) if node.id in ("notify.push", "wechat.duplex") else ""
    fields: list[dict[str, Any]] = []
    for f in node.fields:
        configured = bool(_field_value(f))
        fields.append(
            {
                "key": f.key,
                "aliases": [alias for alias in f.aliases if LEGACY_PROXY_NAME not in alias.lower().split("_")],
                "label": f.label[idx],
                "placeholder": f.placeholder,
                "secret": f.secret,
                "required": f.required,
                "configured": configured,
                "value_masked": _MASK if configured else "",
            }
        )
    return {
        "id": node.id,
        "tier": node.tier,
        "title": node.title[idx],
        "summary": hint or node.summary[idx],
        "state": st,
        "lit": st == "LIT",
        "depends_on": list(node.depends_on),
        "missing_deps": list(missing),
        "guide_steps": list(node.guide[idx]),
        "fields": fields,
        "exposed_tools": list(node.exposed_tools),
        "last_probe": _valid_probe(node, state),
    }


def list_skills(lang: str | None = None) -> list[dict[str, Any]]:
    eff = normalize_lang(lang) if lang else get_lang()
    with _STATE_LOCK:
        state = _load_state()
        cache: dict[str, tuple[str, list[str]]] = {}
        return [_view(n, eff, state, cache) for n in SKILL_NODES]


def get_skill_detail(skill_id: str, lang: str | None = None) -> dict[str, Any] | None:
    node = _find(skill_id)
    if node is None:
        return None
    eff = normalize_lang(lang) if lang else get_lang()
    with _STATE_LOCK:
        return _view(node, eff, _load_state(), {})


def _quote_env(v: str) -> str:
    v = v.replace("\r", " ").replace("\n", " ").strip()
    if any(c in v for c in (" ", "#", '"', "'")):
        return '"' + v.replace('"', "'") + '"'
    return v


def _update_env_file(path: Path, updates: dict[str, str]) -> None:
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    pending = dict(updates)
    for i, raw in enumerate(lines):
        m = _ENV_KEY_RE.match(raw)
        if m and m.group(2) in updates:
            key = m.group(2)
            lines[i] = f"{m.group(1)}{key}={_quote_env(updates[key])}"
            pending.pop(key, None)
    for k, v in pending.items():
        lines.append(f"{k}={_quote_env(v)}")
    _atomic_write(path, "\n".join(lines) + "\n")


def save_skill_config(skill_id: str, values: dict[str, str], *, lang: str | None = None) -> dict[str, Any]:
    node = _find(skill_id)
    if node is None:
        return {"ok": False, "skill_id": skill_id, "error": "unknown_skill", "updated_keys": []}
    allowed = {f.key for f in node.fields} | {a for f in node.fields for a in f.aliases}
    updates: dict[str, str] = {}
    for k, v in (values or {}).items():
        if k not in allowed or v is None:
            continue
        sv = str(v)
        if sv.strip() == "__KEEP__" or _MASK in sv:
            continue
        updates[k] = sv.replace("\r", " ").replace("\n", " ").strip()
    with _STATE_LOCK:
        before = _fingerprint(node)
        if skill_id in ("notify.push", "wechat.duplex"):
            lang = normalize_lang(lang) if lang else get_lang()
            error = validate_update(_nodes.val, updates, lang)
            # Startup overrides take precedence over all dotenv files, including after IPC reload.
            external = environment_for_jarvis_child()
            if any(key in external and external[key] != updates[key] for key in
                   ("WECOM_TO_USER", "WECOM_PROXY_URL") if key in updates):
                error = ("A startup override controls this WeCom setting." if lang == "en"
                         else "启动环境变量已指定企业微信配置，请先调整该变量。")
            if error:
                return {"ok": False, "skill_id": skill_id, "error": error, "updated_keys": []}
        if updates:
            _update_env_file(_env_target(), updates)
        after = _fingerprint(node)
        state = _load_state()
        rec = state["nodes"].setdefault(node.id, {})
        if updates:
            rec["fingerprint"] = after
            rec["saved_at"] = int(time.time())
            if before != after or rec.get("last_probe", {}).get("config_fingerprint") != after:
                rec.pop("last_probe", None)
            _save_state(state)
        detail = _view(node, get_lang(), _load_state(), {})
    return {
        "ok": True,
        "skill_id": skill_id,
        "updated_keys": sorted(updates),
        "state": detail["state"],
        "lit": detail["lit"],
        "skill": detail,
    }


def probe_skill(skill_id: str, lang: str | None = None) -> dict[str, Any]:
    node = _find(skill_id)
    eff = normalize_lang(lang) if lang else get_lang()
    if node is None:
        return {"ok": False, "state": "DORMANT", "latency_ms": 0, "steps": [], "message": "unknown skill", "skill": None}
    # Prerequisites are declared once on the node. Do not persist a failed
    # provider check when the provider has never actually been contacted.
    prerequisites = []
    if node.depends_on:
        with _STATE_LOCK:
            detail = _view(node, eff, _load_state(), {})
        missing = detail["missing_deps"]
        prerequisites = [
            {"name": dep.replace(".", "_") + "_lit", "ok": dep not in missing,
             "ms": 0, "detail": "not lit" if dep in missing else "lit"}
            for dep in node.depends_on
        ]
        if missing:
            message = ("Missing prerequisites: " if eff == "en" else "缺少前置能力：") + ", ".join(missing)
            return {"ok": False, "state": detail["state"], "latency_ms": 0,
                    "steps": prerequisites, "message": message, "skill": detail}
    secrets = _secret_values(node)
    t0 = time.monotonic()
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="skill-probe")
    steps: list[dict[str, Any]] = []
    try:
        fut = ex.submit(node.probe, eff)
        try:
            ok, steps, message = fut.result(timeout=min(PROBE_TIMEOUT_SEC, 8.0))
            ok = bool(ok)
        except concurrent.futures.TimeoutError:
            ok, message = False, "探针超时（>8s）" if eff != "en" else "Probe timed out (>8s)"
            steps = [{"name": "timeout", "ok": False, "ms": int((time.monotonic() - t0) * 1000), "detail": "wall-clock timeout"}]
        except Exception as e:  # noqa: BLE001 - 探针异常绝不外泄
            ok, message = False, ("探针异常：" if eff != "en" else "Probe error: ") + type(e).__name__
    finally:
        ex.shutdown(wait=False)
    latency = int((time.monotonic() - t0) * 1000)
    clean_steps = prerequisites + [
        {
            "name": str(s.get("name", "")),
            "ok": bool(s.get("ok")),
            "ms": int(s.get("ms", 0) or 0),
            "detail": _scrub(str(s.get("detail", "")), secrets),
        }
        for s in steps
        if isinstance(s, dict)
    ]
    message = _scrub(message, secrets)
    with _STATE_LOCK:
        state = _load_state()
        rec = state["nodes"].setdefault(node.id, {})
        fp = _fingerprint(node)
        rec["fingerprint"] = fp
        rec["last_probe"] = {
            "ok": ok,
            "state": "LIT" if ok else "DEGRADED",
            "latency_ms": latency,
            "steps": clean_steps,
            "message": message,
            "ts": int(time.time()),
            "config_fingerprint": fp,
        }
        _save_state(state)
        detail = _view(node, eff, state, {})
    return {
        "ok": ok,
        "state": detail["state"],
        "latency_ms": latency,
        "steps": clean_steps,
        "message": message,
        "skill": detail,
    }


def disabled_tool_names(data_dir: Path | str | None = None, *, env_file: Path | None = None) -> set[str]:
    """Apply the same per-instance deny list to inventory, discovery and execution."""
    active = get_data_dir(auto_bootstrap=False)
    instance = Path(data_dir).resolve() if data_dir is not None else active
    isolated = instance != active
    raw = get_setting("JARVIS_DISABLED_TOOLS", env_file=env_file or (instance / ".env" if isolated else None))
    if not raw:
        settings = load_config_toml(instance / "config.toml" if isolated else None)
        security = settings.get("security")
        raw = security.get("disabled_tools", []) if isinstance(security, dict) else []
    values = raw.split(",") if isinstance(raw, str) else raw
    return {item.strip().casefold() for item in values if isinstance(item, str)} if isinstance(values, list) else set()


def get_exposed_tool_names() -> set[str]:
    with _STATE_LOCK:
        state = _load_state()
        cache: dict[str, tuple[str, list[str]]] = {}
        tools = set(BASE_LOCAL_TOOLS)
        for node in SKILL_NODES:
            if _evaluate(node, state, cache)[0] == "LIT":
                tools.update(node.exposed_tools)
    return tools
