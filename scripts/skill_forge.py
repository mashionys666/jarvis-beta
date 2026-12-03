#!/usr/bin/env python3
r"""
Jarvis OS — 技能自结晶与实战踩坑自愈引擎（Skill Forge）

吸收 Hermes / OpenJarvis / CowAgent 的「从执行轨迹结晶可复用技能 + 实战踩坑原地补丁」闭环：
- 将已跑通的多步工作流沉淀为 `.agents/skills/<slug>/SKILL.md`（强制 YAML frontmatter、<= 150 行精炼约束）。
- 保护手写核心技能与标记为 `protected: true` 的技能（覆盖需显式 `--force`）。
- 支持 `--patch-pitfall` 向任意现有技能追加去重后的实战踩坑与自愈条目（最多保留最新 10 条）。

用法：
  py -3 scripts/skill_forge.py --list
  py -3 scripts/skill_forge.py --create "my-workflow" --desc "触发词与用途" --body "步骤正文"
  py -3 scripts/skill_forge.py --patch-pitfall "my-workflow" --note "避坑经验"
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.memory_guard import atomic_write_text  # noqa: E402

SKILLS_DIR = ROOT_DIR / ".agents" / "skills"
PROTECTED_SKILLS = frozenset({"memory-consolidation"})
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
MAX_SKILL_LINES = 150
PITFALL_HEADING = "## 实战踩坑与自愈记录"
MAX_PITFALL_BULLETS = 10


def _parse_frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\s*\n(.*?)\n---", text, flags=re.DOTALL)
    if not m:
        return {}
    meta: dict[str, str] = {}
    lines = m.group(1).splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        if ":" in raw and not raw.startswith((" ", "\t")):
            k, v = raw.split(":", 1)
            key = k.strip()
            val = v.strip()
            if val in (">-", ">", "|-", "|"):
                block: list[str] = []
                i += 1
                while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                    if lines[i].strip():
                        block.append(lines[i].strip())
                    i += 1
                meta[key] = " ".join(block)
                continue
            meta[key] = val.strip("\"'")
        i += 1
    return meta


def list_skills(skills_root: Path | None = None) -> list[dict]:
    root = skills_root or SKILLS_DIR
    if not root.exists():
        return []
    out: list[dict] = []
    for p in sorted(root.iterdir()):
        if p.name.startswith(".") or not p.is_dir():
            continue
        skill_md = p / "SKILL.md"
        if not skill_md.is_file():
            continue
        raw = skill_md.read_text(encoding="utf-8", errors="replace")
        meta = _parse_frontmatter(raw)
        out.append(
            {
                "slug": p.name,
                "name": meta.get("name", p.name),
                "description": meta.get("description", ""),
                "lines": len(raw.splitlines()),
                "protected": p.name in PROTECTED_SKILLS or meta.get("protected", "").lower() == "true",
                "path": skill_md,
            }
        )
    return out


def _backup_skill_version(slug: str, target_md: Path, root: Path, max_keep: int = 10) -> Path | None:
    """在覆盖或更新技能前保存快照到 `.archive/<slug>/`（最多保留 max_keep 份）。"""
    if not target_md.is_file():
        return None
    arch_dir = root / ".archive" / slug
    arch_dir.mkdir(parents=True, exist_ok=True)
    snap = arch_dir / f"{datetime.now():%Y%m%d_%H%M%S_%f}.SKILL.md"
    atomic_write_text(snap, target_md.read_text(encoding="utf-8", errors="replace"))
    existing = sorted(arch_dir.glob("*.SKILL.md"))
    for old in existing[:-max_keep]:
        old.unlink(missing_ok=True)
    return snap


def create_skill(
    slug: str,
    desc: str,
    body: str,
    *,
    force: bool = False,
    skills_root: Path | None = None,
) -> Path:
    clean_slug = (slug or "").strip().lower()
    if not SLUG_RE.match(clean_slug):
        raise ValueError(f"非法技能 slug（需符合 ^[a-z0-9][a-z0-9-]{{1,40}}$）：{slug}")
    clean_desc = re.sub(r"\s+", " ", (desc or "").strip())
    if not clean_desc:
        raise ValueError("技能 description 不能为空")
    clean_body = (body or "").strip()
    if not clean_body:
        raise ValueError("技能正文不能为空")

    root = skills_root or SKILLS_DIR
    skill_dir = root / clean_slug
    target = skill_dir / "SKILL.md"

    if target.exists() and not force:
        meta = _parse_frontmatter(target.read_text(encoding="utf-8"))
        if clean_slug in PROTECTED_SKILLS or meta.get("protected", "").lower() == "true":
            raise PermissionError(f"受保护核心技能 `{clean_slug}` 禁止直接覆盖（如需覆盖请显式传 --force）")
        raise FileExistsError(f"技能 `{clean_slug}` 已存在（如需覆盖请传 --force，追加经验请用 --patch-pitfall）")

    safe_desc = clean_desc.replace('"', "'")
    content = (
        f"---\n"
        f"name: {clean_slug}\n"
        f'description: "{safe_desc}"\n'
        f"---\n\n"
        f"# {clean_slug}\n\n"
        f"{clean_body}\n"
    )
    lines = content.splitlines()
    if len(lines) > MAX_SKILL_LINES:
        raise ValueError(f"技能总行数 {len(lines)} 超过硬上限 {MAX_SKILL_LINES} 行，请提炼精简后再写入")

    skill_dir.mkdir(parents=True, exist_ok=True)
    if target.exists():
        _backup_skill_version(clean_slug, target, root)
    atomic_write_text(target, content)
    if skills_root is None:
        append_blackbox("技能自结晶写入", f"- slug: {clean_slug}\n- lines: {len(lines)}\n- desc: {clean_desc}")
    return target


def patch_pitfall(
    slug: str,
    note: str,
    *,
    skills_root: Path | None = None,
) -> tuple[bool, Path]:
    clean_slug = (slug or "").strip().lower()
    clean_note = re.sub(r"\s+", " ", (note or "").strip())
    if not clean_note:
        raise ValueError("踩坑经验 --note 不能为空")

    root = skills_root or SKILLS_DIR
    target = root / clean_slug / "SKILL.md"
    if not target.is_file():
        raise FileNotFoundError(f"未找到技能：{target}")

    raw = target.read_text(encoding="utf-8", errors="replace").rstrip()
    bullet_line = f"- [{date.today().isoformat()}] {clean_note}"
    norm_note = re.sub(r"[\s，,。\.！!？?]+", "", clean_note.lower())

    if PITFALL_HEADING in raw:
        before, after = raw.split(PITFALL_HEADING, 1)
        # 若后续还有其他二级标题，仅操作踩坑节内部
        m_next = re.search(r"\n(?=##\s+)", after)
        if m_next:
            sec_body = after[: m_next.start()]
            tail = after[m_next.start() :]
        else:
            sec_body = after
            tail = ""
        bullets = [ln.strip() for ln in sec_body.splitlines() if ln.strip().startswith("- ")]
        for existing in bullets:
            ex_body = re.sub(r"^- \[\d{4}-\d{2}-\d{2}\]\s*", "", existing)
            if re.sub(r"[\s，,。\.！!？?]+", "", ex_body.lower()) == norm_note:
                return False, target
        bullets.append(bullet_line)
        bullets = bullets[-MAX_PITFALL_BULLETS:]
        new_raw = before.rstrip() + "\n\n" + PITFALL_HEADING + "\n\n" + "\n".join(bullets) + tail
    else:
        new_raw = raw + "\n\n" + PITFALL_HEADING + "\n\n" + bullet_line

    new_content = new_raw.rstrip() + "\n"
    _backup_skill_version(clean_slug, target, root)
    atomic_write_text(target, new_content)
    if skills_root is None:
        append_blackbox("技能踩坑自愈补丁", f"- slug: {clean_slug}\n- note: {clean_note}")
    return True, target


def rollback_skill(slug: str, *, skills_root: Path | None = None) -> Path:
    """从 `.archive/<slug>/` 恢复最近一次技能快照并移除该已消费快照。"""
    clean_slug = (slug or "").strip().lower()
    if not SLUG_RE.match(clean_slug):
        raise ValueError(f"非法技能 slug：{slug}")
    root = skills_root or SKILLS_DIR
    arch_dir = root / ".archive" / clean_slug
    snaps = sorted(arch_dir.glob("*.SKILL.md")) if arch_dir.exists() else []
    if not snaps:
        raise FileNotFoundError(f"未找到技能 `{clean_slug}` 的历史快照")
    latest = snaps[-1]
    target_dir = root / clean_slug
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "SKILL.md"
    atomic_write_text(target, latest.read_text(encoding="utf-8", errors="replace"))
    latest.unlink(missing_ok=True)
    if skills_root is None:
        append_blackbox("技能快照回滚", f"- slug: {clean_slug}\n- restored_from: {latest.name}")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 技能自结晶与实战踩坑自愈引擎")
    parser.add_argument("--list", action="store_true", help="列出所有工作区技能")
    parser.add_argument("--create", metavar="SLUG", help="创建新技能（kebab-case slug）")
    parser.add_argument("--desc", default="", help="技能触发条件与用途描述")
    parser.add_argument("--body", default="", help="技能 Markdown 正文")
    parser.add_argument("--body-file", default="", help="从文件读取技能 Markdown 正文")
    parser.add_argument("--force", action="store_true", help="强制覆盖已有技能")
    parser.add_argument("--patch-pitfall", metavar="SLUG", help="向指定技能追加一条实战踩坑自愈记录")
    parser.add_argument("--note", default="", help="踩坑经验正文")
    parser.add_argument("--rollback", metavar="SLUG", help="回滚指定技能到上一快照版本")
    args = parser.parse_args()

    if args.list:
        items = list_skills()
        if not items:
            print("SKILLS_EMPTY")
            return 0
        for it in items:
            prot = " [protected]" if it["protected"] else ""
            print(f"- {it['slug']} ({it['lines']} lines){prot}: {it['description']}")
        return 0

    if args.create:
        body_text = args.body
        if args.body_file:
            body_text = Path(args.body_file).read_text(encoding="utf-8", errors="replace")
        path = create_skill(args.create, args.desc, body_text, force=args.force)
        print(f"skill_created={path}")
        return 0

    if args.patch_pitfall:
        added, path = patch_pitfall(args.patch_pitfall, args.note)
        print(f"pitfall_patched={added} path={path}")
        return 0

    if args.rollback:
        path = rollback_skill(args.rollback)
        print(f"skill_rolled_back={path}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
