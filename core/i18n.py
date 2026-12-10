"""Jarvis OS 双语引擎（zh-CN / en）：语言解析、UI 文案与人格提示词加载（纯标准库）."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from core.paths import ROOT_DIR, get_data_dir
from core.settings import tomllib

SUPPORTED_LANGS = ("zh-CN", "en")
LOCALES_DIR = ROOT_DIR / "locales"

_CACHE: dict[tuple[str, str], tuple[int, int, dict[str, Any]]] = {}


def normalize_lang(lang: str | None) -> str:
    return "en" if str(lang or "").strip().lower().startswith("en") else "zh-CN"


def get_lang(data_dir: Path | None = None) -> str:
    env = os.environ.get("JARVIS_LANG", "").strip()
    if env:
        return normalize_lang(env)
    dd = Path(data_dir) if data_dir else get_data_dir(auto_bootstrap=False)
    try:
        lf = dd / ".jarvis_lang"
        if lf.is_file():
            return normalize_lang(lf.read_text(encoding="utf-8").strip())
        cf = dd / "config.toml"
        if cf.is_file():
            data = tomllib.loads(cf.read_text(encoding="utf-8"))
            val = data.get("lang") or (data.get("general") or {}).get("lang")
            if val:
                return normalize_lang(str(val))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        pass
    return "zh-CN"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def set_lang(lang: str, data_dir: Path | None = None) -> str:
    norm = normalize_lang(lang)
    dd = Path(data_dir) if data_dir else get_data_dir(auto_bootstrap=False)
    _atomic_write(dd / ".jarvis_lang", norm + "\n")
    cf = dd / "config.toml"
    if cf.is_file():
        text = cf.read_text(encoding="utf-8")
        new_line = f'lang = "{norm}"'
        pat = re.compile(r"^lang\s*=.*$", re.MULTILINE)
        if pat.search(text):
            text = pat.sub(new_line, text, count=1)
        else:
            text = new_line + "\n" + text
        _atomic_write(cf, text)
    return norm


def _load(lang: str, filename: str) -> dict[str, Any]:
    key = (lang, filename)
    cached = _CACHE.get(key)
    path = LOCALES_DIR / lang / filename
    try:
        stat = path.stat()
        version = (stat.st_mtime_ns, stat.st_size)
        if cached and cached[:2] == version:
            return cached[2]
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return cached[2] if cached else {}
    _CACHE[key] = (*version, data)
    return data


def _walk(data: dict[str, Any], parts: list[str]) -> Any:
    node: Any = data
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def format_text(value: str, fields: dict[str, Any], data_dir: Path | None = None) -> str:
    if "{agent_name}" in value and "agent_name" not in fields:
        from core.identity import get_agent_display_name

        fields = {**fields, "agent_name": get_agent_display_name(data_dir)}
    if "{owner_title}" in value and "owner_title" not in fields:
        from core.identity import get_owner_title

        fields = {**fields, "owner_title": get_owner_title(data_dir)}
    if fields:
        try:
            return value.format(**fields)
        except (KeyError, IndexError, ValueError):
            pass
    return value


def t(key: str, lang: str | None = None, *, data_dir: Path | None = None, **kwargs: Any) -> str:
    """查找 UI 文案（点号路径）；缺失时回退 zh-CN，仍缺失则返回 key 本身."""
    eff = normalize_lang(lang) if lang else get_lang(data_dir)
    parts = key.split(".")
    val = _walk(_load(eff, "ui.toml"), parts)
    if not isinstance(val, str):
        val = _walk(_load("zh-CN", "ui.toml"), parts)
    if not isinstance(val, str):
        return key
    return format_text(val, kwargs, data_dir)


def get_persona_prompt(kind: str, lang: str | None = None, *, data_dir: Path | None = None,
                       include_identity: bool = True, **kwargs: Any) -> str:
    """加载人格提示词；缺失时回退 zh-CN，仍缺失返回空串."""
    eff = normalize_lang(lang) if lang else get_lang(data_dir)

    def _lookup(l: str) -> str | None:
        data = _load(l, "prompts.toml")
        for node in (
            (data.get("prompts") or {}).get(kind) if isinstance(data.get("prompts"), dict) else None,
            data.get(kind),
            (data.get("personas") or {}).get(kind) if isinstance(data.get("personas"), dict) else None,
        ):
            if isinstance(node, str):
                return node
            if isinstance(node, dict) and isinstance(node.get("text"), str):
                return node["text"]
        return None

    prompt_lang = eff
    val = _lookup(prompt_lang)
    if val is None:
        prompt_lang = "zh-CN"
        val = _lookup(prompt_lang)
    if val is None:
        return ""
    val = format_text(val, kwargs, data_dir)
    if kind in {"cold_start_style", "continuation_reminder"}:
        if prompt_lang == "en":
            val += ("\nSpeak in everyday language. Keep developer terms, internal file and script paths, "
                    "CSS variables, and tool-call markup out of user-facing replies.")
        else:
            val += ("\n对用户说日常话。回复正文严禁出现内部开发术语，如「原子工具」、"
                    "capability_scout.py、dashboard/、CSS 变量、<tool_call>，以及内部文件或脚本路径。")
    if include_identity:
        from core.identity import get_persona_override

        if override := get_persona_override(data_dir):
            return f"{override}\n{val}"
    return val
