"""Jarvis OS 实例首次启动引导：从 templates/<lang>/ 幂等生成空白数据目录."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any
from pathlib import Path

from core.identity import get_agent_profile, update_agent_profile, validate_display_text
from core.paths import ROOT_DIR, get_data_dir

_TEMPLATE_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("TODAY.md", ("dashboard", "TODAY.md")),
    ("HEARTBEAT.md", ("dashboard", "HEARTBEAT.md")),
    ("profile.md", ("memory", "profile.md")),
    ("rules.md", ("memory", "rules.md")),
    ("vault/INDEX.md", ("memory", "vault", "INDEX.md")),
    ("config.toml", ("config.toml",)),
)


def _norm_lang(lang: str | None) -> str:
    return "en" if str(lang or "").strip().lower().startswith("en") else "zh-CN"


def is_onboarding_needed(data_dir: Path | str | None = None) -> bool:
    return _instance_flags(data_dir)["needs_onboarding"]


def ensure_instance_initialized(data_dir: Path | str | None = None, lang: str | None = None) -> Path:
    """初始化实例目录；绝不覆盖已存在文件（幂等）."""
    target = Path(data_dir).expanduser().resolve() if data_dir is not None else (ROOT_DIR / "instance")
    if os.environ.get("JARVIS_INSTALLED") != "1" and not (ROOT_DIR / ".git").exists():
        try:
            from core.self_evolve import ensure_local_git_baseline

            ensure_local_git_baseline(ROOT_DIR)
        except (ImportError, OSError, RuntimeError, ValueError):
            # Instance data initialization is useful even when Git is unavailable.
            pass

    if lang:
        eff_lang = _norm_lang(lang)
    elif os.environ.get("JARVIS_LANG", "").strip():
        eff_lang = _norm_lang(os.environ["JARVIS_LANG"])
    else:
        eff_lang = "zh-CN"

    for sub in (
        target / "dashboard",
        target / "memory" / "vault",
        target / "memory" / "drawers",
        target / "logs" / "blackbox",
    ):
        sub.mkdir(parents=True, exist_ok=True)

    tpl_dir = ROOT_DIR / "templates" / eff_lang
    for src_rel, dst_parts in _TEMPLATE_MAP:
        dst = target.joinpath(*dst_parts)
        if dst.exists():
            continue
        src = tpl_dir / src_rel
        if not src.is_file():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")

    persona = target / "memory" / "persona_model.md"
    if not persona.exists():
        persona.write_text("# Persona Model\n", encoding="utf-8", newline="\n")
    inbox = target / "memory" / "inbox.md"
    if not inbox.exists():
        inbox.write_text("", encoding="utf-8", newline="\n")
    lang_file = target / ".jarvis_lang"
    if not lang_file.exists():
        lang_file.write_text(eff_lang + "\n", encoding="utf-8", newline="\n")
    (target / ".initialized").touch(exist_ok=True)
    return target


def _instance_flags(data_dir=None):
    target = Path(data_dir or get_data_dir(auto_bootstrap=False)).resolve()
    owner = target == ROOT_DIR and (ROOT_DIR / "memory/profile.md").is_file()
    onboarded = owner or (target / ".onboarded").is_file()
    return dict(is_owner_repo=owner, onboarded=onboarded, needs_onboarding=not onboarded)


def get_onboarding_status(data_dir=None, *, config_path=None, env_path=None) -> dict:
    from app.brain_config import ENV_FILE, get_connected_provider_ids
    connected = get_connected_provider_ids(config_path=config_path, env_path=env_path or ENV_FILE)
    return dict(**_instance_flags(data_dir), brain_lit=bool(connected))


def _writable_instance(data_dir):
    target = Path(data_dir or get_data_dir(auto_bootstrap=False)).resolve()
    if target == ROOT_DIR or (ROOT_DIR in target.parents and not target.is_relative_to(ROOT_DIR / "instance")
                              and not target.is_relative_to(ROOT_DIR / "build")):
        raise ValueError("Choose a separate instance directory to save onboarding answers")
    return target


def _write_text(path, text):
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", newline="\n", encoding="utf-8") as tmp:
        tmp.write(text)
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def skip_onboarding(*, data_dir: Path | None = None) -> dict:
    from datetime import datetime, timezone
    if _instance_flags(data_dir)["is_owner_repo"]:
        return dict(ok=True)
    target = _writable_instance(data_dir)
    target.mkdir(exist_ok=True, parents=True)
    _write_text(target / ".onboarded", datetime.now(timezone.utc).isoformat() + "\n")
    return dict(ok=True)


def _answer_text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected text for " + field)
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())[:limit]


def _save_profile_fields(
    path: Path, fields: tuple[tuple[str, str, str], ...], lang: str, *, section: tuple[str, str] | None = None,
) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    for value, zh, en in fields:
        if not value:
            continue
        pattern = re.compile(r"^- (" + re.escape(zh) + "|" + re.escape(en) + r")\s*[：:]")
        for i, line in enumerate(lines):
            match = pattern.match(line)
            if match:
                label = match[1] + (": " if match[1] == en else "：")
                lines[i] = f"- {label}{value}"
                break
        else:
            row = (f"- {en}: " if lang == "en" else f"- {zh}：") + value
            if section:
                index = next((i for i, line in enumerate(lines) if line in section), None)
                if index is not None:
                    lines.insert(index + 1, row)
                    continue
                lines.extend(["", section[1 if lang == "en" else 0]])
            lines.append(row)
    _write_text(path, "\n".join(lines) + "\n")


def save_icebreaker_answers(answers: Mapping[str, Any], *, data_dir: Path | None = None) -> dict:
    target = _writable_instance(data_dir)
    for rel in ("memory/profile.md", "memory/rules.md", "dashboard/TODAY.md", ".jarvis_lang", ".onboarded"):
        if not (target / rel).resolve().is_relative_to(target):
            raise ValueError("Linked instance data")

    title = _answer_text(answers.get("owner_title", answers.get("address", "")), "owner_title", 16)
    name = validate_display_text(answers.get("agent_name", answers.get("butler_name", "")), 24, allow_empty=True)
    focus_value = answers.get("focus_areas", answers.get("role", ""))
    if isinstance(focus_value, (list, tuple)):
        focus_value = " / ".join(filter(None, (_answer_text(item, "focus_areas", 80) for item in focus_value)))
    focus = _answer_text(focus_value, "focus_areas", 80)
    style = _answer_text(answers.get("style", ""), "style", 60)
    todo = _answer_text(answers.get("priority_todo", ""), "priority_todo", 120)

    lang_file = target / ".jarvis_lang"
    lang = _norm_lang(lang_file.read_text(encoding="utf-8")) if lang_file.is_file() else None
    ensure_instance_initialized(target, lang)
    lang = _norm_lang(lang_file.read_text(encoding="utf-8"))
    if name or title:
        identity = update_agent_profile(agent_name=name or None, owner_title=title or None, data_dir=target)
    else:
        identity = get_agent_profile(target)

    if title or name or focus or style:
        _save_profile_fields(target / "memory/profile.md", (
            (title, "偏好称呼", "Preferred Address"),
            (name, "管家名字", "Butler Name"),
            (focus, "角色 / 当前重心", "Role / Current Focus"),
            (style, "工作风格", "Working Style"),
        ), lang)
    if style:
        _save_profile_fields(
            target / "memory/rules.md", ((style, "个人沟通偏好", "Personal Communication Preference"),), lang,
            section=("## 回复纪律", "## Reply Discipline"),
        )
    if todo:
        today = target / "dashboard/TODAY.md"
        lines = today.read_text(encoding="utf-8").splitlines()
        if not any(line in (f"- [ ] {todo}", f"- [x] {todo}") for line in lines):
            headings = ("## 近期待办", "## Active Todos", "## Upcoming Tasks")
            index = next((i for i, line in enumerate(lines) if line in headings), None)
            if index is None:
                lines.extend(["", headings[1 if lang == "en" else 0]])
                index = len(lines) - 1
            lines.insert(index + 1, "- [ ] " + todo)
            _write_text(today, "\n".join(lines) + "\n")
    skip_onboarding(data_dir=target)
    return dict(ok=True, agent_name=identity["agent_name"], owner_title=identity["owner_title"])
