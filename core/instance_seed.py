"""Seed a new instance without loading identity, upgrades or Git tooling."""
from __future__ import annotations

import os
from pathlib import Path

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


def seed_instance(root: Path, target: Path, lang: str | None = None) -> Path:
    """Populate missing templates only. Existing user data takes precedence."""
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

    tpl_dir = root / "templates" / eff_lang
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
