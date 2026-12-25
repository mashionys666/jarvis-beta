"""Compile the instance's conversational persona for local and API brains."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.file_store import file_lock, read_json, write_json
from core.i18n import get_lang, get_persona_prompt, normalize_lang
from core.identity import get_display_identity
from core.paths import get_data_dir, require_plain_path

_PRESETS = {
    "sharp_peer": ("balanced", "candid", "crisp", "occasional"),
    "executive_brief": ("low", "candid", "crisp", "never"),
    "deep_partner": ("high", "candid", "warm", "occasional"),
    "classic_butler": ("balanced", "gentle", "natural", "frequent"),
}
_TRAITS = {
    "proactivity": ("low", "balanced", "high"),
    "directness": ("gentle", "candid", "blunt"),
    "warmth": ("crisp", "natural", "warm"),
    "honorific_freq": ("never", "occasional", "frequent"),
}
PERSONA_CHOICES = {"preset": tuple(_PRESETS), **_TRAITS}
_FIELDS = (*PERSONA_CHOICES, "custom_notes")
_TEXT = {
    "en": {
        "fallback": "You are a personal butler to {title}. Verify outcomes before claiming success.",
        "precedence": "Style preferences do not override permissions, memory safeguards or project rules.",
        "traits": (
            ("Offer guidance only when a material decision needs it.", "", "Flag consequential decisions and risks early."),
            ("State disagreements tactfully.", "State disagreements plainly.", "State disagreements and consequences directly."),
            ("Use crisp, economical language.", "Write with natural warmth.", "Use a warmer, personable tone."),
            ("Omit forms of address.", "Use {title} occasionally when it feels natural.", "Use {title} regularly where it reads naturally."),
        ),
        "notes": "User style preferences",
    },
    "zh-CN": {
        "fallback": "你是{title}的私人管家。核实结果后再声称完成。",
        "precedence": "表达偏好不改变权限、记忆写入门禁或项目规范。",
        "traits": (
            ("只在关键决策确有需要时主动引导。", "", "及早指出影响结果的决策和风险。"),
            ("委婉地指出分歧。", "直言分歧和风险。", "开门见山地说明分歧及其后果。"),
            ("措辞利落，少用修饰。", "语气自然。", "用更温和、亲切的语气。"),
            ("省去称呼。", "只在自然时偶尔称呼「{title}」。", "自然地多用「{title}」称呼。"),
        ),
        "notes": "用户表达偏好",
    },
}


@dataclass(frozen=True)
class PersonaBundle:
    text: str
    sha256: str
    preset: str
    config: dict[str, str]
    session_text: str
    session_hash: str
    agent_name: str


def _config_path(data_dir) -> Path:
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    return base / "instance" / "custom_persona.json"


def _validated(overrides: dict) -> dict:
    if overrides.keys() - set(_FIELDS):
        raise ValueError("Unknown persona trait")
    for field, value in overrides.items():
        if not isinstance(value, str) or (field in PERSONA_CHOICES and value not in PERSONA_CHOICES[field]):
            raise ValueError(f"Invalid persona trait: {field}")
        if field == "custom_notes" and (len(value) > 600 or any(ord(ch) < 32 and ch not in "\n\t\r" for ch in value)):
            raise ValueError("Invalid persona notes")
    return overrides


@lru_cache(maxsize=16)
def _read_overrides(path: Path, mtime_ns: int, size: int) -> dict:
    return _validated(read_json(require_plain_path(path), {}))


def _load(path: Path) -> dict:
    try:
        stat = path.stat()
        return _read_overrides(path, stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        return {}


def _effective(overrides: dict) -> dict[str, str]:
    # Missing fields leave those choices to the current model. Keep the status
    # schema stable and expand only a preset explicitly selected by the owner.
    preset = _PRESETS.get(overrides.get("preset"), ())
    return {**dict.fromkeys(_FIELDS, ""), **dict(zip(_TRAITS, preset)), **overrides}


def customize_persona(action: str, *, data_dir=None, **traits) -> dict[str, str]:
    path = _config_path(data_dir)
    if action == "status" and not traits:
        return _effective(_load(path))
    if action not in {"set", "reset"} or (action == "reset" and traits) or (action == "set" and not traits):
        raise ValueError("Invalid persona customization")
    _validated(traits)
    path = require_plain_path(path)
    with file_lock(require_plain_path(path.with_suffix(".lock"))):
        if action == "reset":
            path.unlink(missing_ok=True)
            return _effective({})
        updates = {**_load(path), **traits}
        write_json(path, updates)
        return _effective(updates)


def compile_persona(data_dir=None, *, lang=None, model_hint="", include_precedence=True) -> PersonaBundle:
    """One role for all transports. The legacy model_hint never implies a style preference."""
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    lang = normalize_lang(lang) if lang is not None else get_lang(base)
    try:
        config = _effective(_load(_config_path(base)))
    except (OSError, ValueError):
        config = _effective({})
    agent_name, owner_title, instance_id = get_display_identity(base)
    names = {"name": agent_name, "title": owner_title}
    copy = _TEXT["en" if lang == "en" else "zh-CN"]

    def prompt(key: str) -> str:
        return get_persona_prompt(key, lang, data_dir=base, include_identity=False,
                                  agent_name=names["name"], owner_title=names["title"])

    lines = [prompt("cold_start_style") or copy["fallback"].format(**names)]
    traits = [row[_TRAITS[key].index(config[key])].format(**names)
              for key, row in zip(_TRAITS, copy["traits"]) if config[key]]
    if traits:
        lines.append(" ".join(filter(None, traits)))
    if note := config["custom_notes"].strip():
        lines.append(f"{copy['notes']} ({len(note)}): {json.dumps(note, ensure_ascii=False)}")
    if include_precedence:
        lines.append(copy["precedence"])
    # A running CLI can retain its instructions for many turns. The name is
    # a live fact, while the instance, workspace and owner preferences bind it.
    session_text = "\n".join(filter(None, lines))
    scope = json.dumps([str(base), instance_id, session_text], ensure_ascii=False)
    header = prompt("cold_start_header") or json.dumps({"agent_name": agent_name}, ensure_ascii=False)
    text = f"{header}\n{session_text}"
    return PersonaBundle(text, hashlib.sha256(text.encode("utf-8")).hexdigest(), config["preset"], config,
                         session_text, hashlib.sha256(scope.encode("utf-8")).hexdigest(), agent_name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "set", "reset"))
    for field, values in PERSONA_CHOICES.items():
        parser.add_argument("--" + field.replace("_", "-"), choices=values)
    parser.add_argument("--custom-notes")
    args = vars(parser.parse_args())
    action = args.pop("action")
    print(json.dumps(customize_persona(action, **{key: value for key, value in args.items() if value is not None}),
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
