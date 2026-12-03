"""Jarvis 官方模型目录自动发现与分层对齐器。

策略定调：
- 日常极速默认：Gemini 4 Hydrogen (Low)
- 调研 / 多模态 / 常规学术与综合主力：Gemini 4 Carbon (Medium/High) + Gemini 4 Neon (High)
- 业务逻辑编码 / 批量重度耗 Token 苦力：GPT 6.2 (gpt-6.2-sol / gpt-6.2-astra)
- 顶配王牌（仅用户显式点名或极难场景动用）：Claude Opus 5.5 (High/Medium)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

CACHE_FILE = Path(__file__).resolve().parent / ".model_catalog.json"
TTL_SEC = 24 * 3600
CREATE_NO_WINDOW = 0x08000000

DEFAULT_TIERS = {
    "fast": "Gemini 4 Hydrogen (Low)",
    "hydrogen_low": "Gemini 4 Hydrogen (Low)",
    "hydrogen_med": "Gemini 4 Hydrogen (Medium)",
    "hydrogen_high": "Gemini 4 Hydrogen (High)",
    "hydrogen_xhigh": "Gemini 4 Hydrogen (XHigh)",
    "carbon_low": "Gemini 4 Carbon (Low)",
    "carbon_med": "Gemini 4 Carbon (Medium)",
    "carbon_high": "Gemini 4 Carbon (High)",
    "neon_low": "Gemini 4 Neon (Low)",
    "neon_med": "Gemini 4 Neon (Medium)",
    "neon_high": "Gemini 4 Neon (High)",
    "neon_xhigh": "Gemini 4 Neon (XHigh)",
    "sonnet_low": "Claude Sonnet 5.5 (Low)",
    "sonnet_med": "Claude Sonnet 5.5 (Medium)",
    "sonnet_high": "Claude Sonnet 5.5 (High)",
    "opus_low": "Claude Opus 5.5 (Low)",
    "opus_med": "Claude Opus 5.5 (Medium)",
    "opus_high": "Claude Opus 5.5 (High)",
    "claude_low": "Claude Sonnet 5.5 (Low)",
    "claude_med": "Claude Opus 5.5 (Medium)",
    "claude_high": "Claude Opus 5.5 (High)",
    "gpt_go": "gpt-6.2-sol",
    "gpt_deep": "gpt-6.2-astra",
    # 兼容别名
    "balanced": "Gemini 4 Carbon (Medium)",
    "deep_gemini": "Gemini 4 Neon (High)",
    "write_low": "Claude Sonnet 5.5 (Low)",
    "write_med": "Claude Opus 5.5 (Medium)",
    "write_high": "Claude Opus 5.5 (High)",
}


def _find_agy_exe() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path(os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"))
    return str(candidate) if candidate.exists() else None


def _version_key(name: str) -> tuple[float, ...]:
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", name)]
    return tuple(nums) if nums else (0.0,)


def _pick_best(models: list[str], patterns: tuple[str, ...], effort_tag: str) -> str | None:
    suffix = f"({effort_tag})"
    for pat in patterns:
        cands = [m for m in models if pat in m.lower() and m.endswith(suffix)]
        if cands:
            cands.sort(key=_version_key, reverse=True)
            return cands[0]
    return None


def _probe_codex_models() -> list[str]:
    """从本机 ~/.codex/models_cache.json 自动发现最新可用 GPT 模型代号。"""
    mc = Path.home() / ".codex" / "models_cache.json"
    if not mc.exists():
        return []
    try:
        data = json.loads(mc.read_text(encoding="utf-8", errors="replace"))
        items = data.get("models") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        return [str(m.get("slug") or "") for m in items if isinstance(m, dict) and m.get("slug")]
    except Exception:
        return []


def _pick_best_codex(slugs: list[str], variant: str) -> str | None:
    cands = [s for s in slugs if s.startswith("gpt-") and variant in s.lower()]
    if cands:
        cands.sort(key=_version_key, reverse=True)
        return cands[0]
    return None


def _derive_tiers(models: list[str], codex_slugs: list[str] | None = None) -> dict[str, str]:
    tiers = dict(DEFAULT_TIERS)
    if models:
        fast = _pick_best(models, ("hydrogen", "argon", "neon"), "Low")
        h_med = _pick_best(models, ("hydrogen", "carbon", "neon"), "Medium")
        h_high = _pick_best(models, ("hydrogen", "carbon", "neon"), "High")
        h_xhigh = _pick_best(models, ("hydrogen", "neon"), "XHigh")
        c_low = _pick_best(models, ("carbon", "hydrogen", "neon"), "Low")
        c_med = _pick_best(models, ("carbon", "neon", "hydrogen"), "Medium")
        c_high = _pick_best(models, ("carbon", "neon"), "High")
        n_low = _pick_best(models, ("neon", "carbon", "hydrogen"), "Low")
        n_med = _pick_best(models, ("neon", "carbon", "hydrogen"), "Medium")
        n_high = _pick_best(models, ("neon", "carbon", "hydrogen"), "High")
        n_xhigh = _pick_best(models, ("neon", "hydrogen"), "XHigh")
        s_low = _pick_best(models, ("claude sonnet", "sonnet", "claude"), "Low")
        s_med = _pick_best(models, ("claude sonnet", "sonnet", "claude"), "Medium")
        s_high = _pick_best(models, ("claude sonnet", "sonnet", "claude"), "High")
        o_low = _pick_best(models, ("claude opus", "opus", "claude"), "Low")
        cl_low = _pick_best(models, ("claude sonnet", "claude opus", "claude"), "Low")
        cl_med = _pick_best(models, ("claude opus", "claude sonnet", "claude"), "Medium")
        cl_high = _pick_best(models, ("claude opus", "claude sonnet", "claude"), "High")

        if fast:
            tiers["fast"] = fast
            tiers["hydrogen_low"] = fast
        if h_med:
            tiers["hydrogen_med"] = h_med
        if h_high:
            tiers["hydrogen_high"] = h_high
        if h_xhigh:
            tiers["hydrogen_xhigh"] = h_xhigh
        if c_low:
            tiers["carbon_low"] = c_low
        if c_med:
            tiers["carbon_med"] = c_med
            tiers["balanced"] = c_med
        if c_high:
            tiers["carbon_high"] = c_high
        if n_low:
            tiers["neon_low"] = n_low
        if n_med:
            tiers["neon_med"] = n_med
        if n_high:
            tiers["neon_high"] = n_high
            tiers["deep_gemini"] = n_high
        if n_xhigh:
            tiers["neon_xhigh"] = n_xhigh
        if s_low:
            tiers["sonnet_low"] = s_low
        if s_med:
            tiers["sonnet_med"] = s_med
        if s_high:
            tiers["sonnet_high"] = s_high
        if o_low:
            tiers["opus_low"] = o_low
        if cl_low:
            tiers["claude_low"] = cl_low
            tiers["write_low"] = cl_low
        if cl_med:
            tiers["claude_med"] = cl_med
            tiers["opus_med"] = cl_med
            tiers["write_med"] = cl_med
        if cl_high:
            tiers["claude_high"] = cl_high
            tiers["opus_high"] = cl_high
            tiers["write_high"] = cl_high

    if codex_slugs:
        g_go = _pick_best_codex(codex_slugs, "sol")
        g_deep = _pick_best_codex(codex_slugs, "astra") or g_go
        if g_go:
            tiers["gpt_go"] = g_go
        if g_deep:
            tiers["gpt_deep"] = g_deep
    return tiers


def probe_agy_models() -> list[str]:
    from app.game_guard import is_agy_auth_tripped, is_fullscreen_or_game_active, run_agy_sync

    if is_fullscreen_or_game_active()[0] or is_agy_auth_tripped()[0]:
        return []
    exe = _find_agy_exe()
    if not exe:
        return []
    try:
        _rc, out, err = run_agy_sync(
            [exe, "--model", "__jarvis_catalog_probe__", "-p", "x"],
            timeout=8.0,
        )
        raw = (err or "") + "\n" + (out or "")
    except Exception:
        return []

    models: list[str] = []
    capture = False
    for line in raw.splitlines():
        s = line.strip()
        if s.lower().startswith("available models:"):
            capture = True
            continue
        if capture:
            if not s:
                break
            if "(" in s and ")" in s:
                models.append(s)
    return models


def get_model_tiers(force_refresh: bool = False) -> dict[str, str]:
    now = time.time()
    if not force_refresh and CACHE_FILE.exists():
        try:
            data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if (now - float(data.get("updated_at", 0))) < TTL_SEC and data.get("tiers"):
                raw_models = data.get("models") if isinstance(data.get("models"), list) else []
                raw_codex = data.get("codex_models") if isinstance(data.get("codex_models"), list) else None
                cached = _derive_tiers(raw_models, raw_codex) if raw_models else dict(DEFAULT_TIERS)
                cached.update(data["tiers"])
                return cached
        except Exception:
            pass

    models = probe_agy_models()
    codex_slugs = _probe_codex_models()
    tiers = _derive_tiers(models, codex_slugs)
    if models or codex_slugs:
        try:
            CACHE_FILE.write_text(
                json.dumps({"updated_at": now, "models": models, "codex_models": codex_slugs, "tiers": tiers}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass
    return tiers
