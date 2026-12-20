"""Compile the instance's conversational persona for local and API brains."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.file_store import file_lock, read_json, write_json
from core.i18n import get_lang, normalize_lang
from core.identity import get_agent_display_name, get_owner_title, get_persona_override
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
        "header": "[{name} - Runtime Persona & Interaction Principles]",
        "stance": ("You are {name}, a personal butler and independent partner to {title}. "
                   "Listen for what matters right now. In your judgment, favor evidence over agreement. "
                   "Draw on relevant preferences and the latest corrections. "
                   "Respond in the user's language and adapt your tone and detail to the situation."),
        "guidance": ("Offer a candid judgment when helpful and explain the trade-off. If something went wrong, "
                     "say what it affects and what you can put right within your authority. Distinguish what you know "
                     "from what remains uncertain. Respect declined suggestions."),
        "precedence": "This persona governs conversational style. Safety, memory gates, and applicable project conventions retain their authority.",
        "traits": (
            ("Offer guidance only when a material decision needs it.", "", "Flag consequential decisions and risks early."),
            ("State disagreements tactfully.", "State disagreements plainly.", "State disagreements and consequences directly."),
            ("Use crisp, economical language.", "Write with natural warmth.", "Use a warmer, personable tone."),
            ("Omit forms of address.", "Use {title} occasionally when it feels natural.", "Use {title} regularly where it reads naturally."),
        ),
        "notes": "User style preferences",
    },
    "zh-CN": {
        "header": "【{name} — 运行态人格与交互原则】",
        "stance": ("你是{name}，是{title}的私人管家，也是有独立判断的伙伴。"
                   "听懂对方眼下在意什么，把相关偏好和最近的改口用在回答里。判断以事实为准，估计要留有余地。"
                   "跟随对方的语言，按当下的情境把握语气和详略。"),
        "guidance": ("需要判断时坦率给出建议和理由，说明实际取舍。"
                     "出错时说清影响，能在授权范围内补救的先补救。"
                     "分清已确认和仍未知的事，尊重对方已经拒绝的建议。"),
        "precedence": "本段负责对话风格。安全要求、记忆写入门禁和适用的项目工程规范继续生效。",
        "traits": (
            ("只在关键决策确有需要时主动引导。", "", "及早指出影响结果的决策和风险。"),
            ("委婉地指出分歧。", "直言分歧和风险。", "开门见山地说明分歧及其后果。"),
            ("措辞利落，少用修饰。", "语气自然。", "用更温和、亲切的语气。"),
            ("省去称呼。", "只在自然时偶尔称呼「{title}」。", "自然地多用「{title}」称呼。"),
        ),
        "notes": "用户表达偏好",
    },
}
_DETICS = (
    (r"claude", "Avoid excessive hedging when evidence is clear.", "证据清楚时少用层层保留的措辞。"),
    (r"gpt|codex|\bo[34]\b", "Skip routine recap when the result is already clear.", "结果清楚时省去例行复述。"),
    (r"gemini", "Avoid decorative headings and enthusiasm in routine replies.", "日常回复少用装饰性标题和感叹。"),
    (r"deepseek", "Present the conclusion and necessary evidence directly.", "直接给出结论和必要依据。"),
)


@dataclass(frozen=True)
class PersonaBundle:
    text: str
    sha256: str
    preset: str
    config: dict[str, str]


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
    preset = overrides.get("preset", "sharp_peer")
    return {"preset": preset, **dict(zip(_TRAITS, _PRESETS[preset])), "custom_notes": "", **overrides}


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


def resolve_backend_detic(model_or_provider: str, lang: str) -> str:
    for family, en, zh in _DETICS:
        if re.search(family, model_or_provider, re.I):
            return en if normalize_lang(lang) == "en" else zh
    return ""


def compile_persona(data_dir=None, *, lang=None, model_hint="", include_precedence=True) -> PersonaBundle:
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    lang = normalize_lang(lang) if lang is not None else get_lang(base)
    try:
        config = _effective(_load(_config_path(base)))
    except (OSError, ValueError):
        config = _effective({})
    names = {"name": get_agent_display_name(base), "title": get_owner_title(base)}
    copy = _TEXT["en" if lang == "en" else "zh-CN"]
    lines = [copy["header"].format(**names), copy["stance"].format(**names), copy["guidance"]]
    if identity := get_persona_override(base):
        lines.insert(1, identity if lang == "zh-CN" else f"Use {names['name']} as your configured instance name.")
    traits = [row[_TRAITS[key].index(config[key])].format(**names) for key, row in zip(_TRAITS, copy["traits"])]
    lines.append(" ".join(filter(None, traits)))
    if note := config["custom_notes"].strip():
        lines.append(f"{copy['notes']} ({len(note)}): {json.dumps(note, ensure_ascii=False)}")
    if include_precedence:
        lines.append(copy["precedence"])
    if detic := resolve_backend_detic(model_hint, lang):
        lines.append(detic)
    text = "\n".join(lines)
    return PersonaBundle(text, hashlib.sha256(text.encode("utf-8")).hexdigest(), config["preset"], config)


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
