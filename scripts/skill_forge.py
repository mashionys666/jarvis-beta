#!/usr/bin/env python3
"""Review skill proposals and maintain Workshop and Butler skill scopes."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import warnings
from datetime import date, datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import skill_governance as governance  # noqa: E402
from core.file_store import atomic_write_text  # noqa: E402
from core.paths import get_blackbox_dir, require_plain_path  # noqa: E402
from scripts.blackbox_trim import append_blackbox  # noqa: E402

SKILLS_DIR = ROOT_DIR / ".agents" / "skills"
PITFALL_HEADING = "## 实战踩坑与自愈记录"
MAX_PITFALL_BULLETS = 10


def _skills_root(skills_root: Path | None, scope: str, data_dir: Path | None) -> Path:
    if skills_root is not None:
        return skills_root
    return SKILLS_DIR if scope == "workshop" else governance.skill_roots(scope, data_dir)[0]


def list_skills(skills_root: Path | None = None, *, scope: str = "workshop", data_dir: Path | None = None) -> list[dict]:
    return governance.list_active_skills(scope, skills_root=_skills_root(skills_root, scope, data_dir))


def _versions(root: Path, slug: str) -> Path:
    return require_plain_path(governance.skill_archive_dir(root) / ".versions" / slug)


def _backup_skill_version(slug: str, target: Path, root: Path) -> None:
    if not target.is_file():
        return
    arch_dir = _versions(root, slug)
    snap = require_plain_path(arch_dir / f"{datetime.now():%Y%m%d_%H%M%S_%f}.SKILL.md")
    atomic_write_text(snap, target.read_text(encoding="utf-8").removeprefix("\ufeff"))
    for old in sorted(arch_dir.glob("*.SKILL.md"))[:-10]:
        require_plain_path(old).unlink(missing_ok=True)


def create_skill(
    slug: str,
    desc: str,
    body: str,
    *,
    force: bool = False,
    skills_root: Path | None = None,
    scope: str = "workshop",
    data_dir: Path | None = None,
) -> Path:
    content = governance.render_skill(slug, desc, body, scope)
    root = _skills_root(skills_root, scope, data_dir)
    with governance.skill_mutation_lock(root):
        target = governance.skill_target(root, slug)
        if target.is_file() and not force:
            existing = next(item for item in list_skills(root, scope=scope) if item["slug"] == slug)
            if existing["protected"]:
                raise PermissionError(f"受保护核心技能 {slug} 禁止直接覆盖（如需覆盖请显式传 --force）")
        meta, notices = governance.validate_skill_write(slug, content, scope, root, replace=force)
        for notice in notices:
            warnings.warn(notice, stacklevel=2)
        if skills_root is None and scope == "runtime":
            governance.ensure_butler_runtime_isolated(data_dir)
        _backup_skill_version(slug, target, root)
        atomic_write_text(target, content)
    if skills_root is None:
        append_blackbox("技能自结晶写入", f"- scope: {scope}\n- slug: {slug}\n- lines: {meta['lines']}", get_blackbox_dir(data_dir))
    return target


def _patch_note(raw: str, note: str) -> str | None:
    bullet = f"- [{date.today().isoformat()}] {note}"
    if PITFALL_HEADING not in raw:
        return f"{raw}\n\n{PITFALL_HEADING}\n\n{bullet}\n"

    before, after = raw.split(PITFALL_HEADING, 1)
    next_heading = re.search(r"\n(?=##\s+)", after)
    end = next_heading.start() if next_heading else len(after)
    bullets = [line.strip() for line in after[:end].splitlines() if line.strip().startswith("- ")]
    normalize = re.compile(r"[\s，,。.!！?？]+")
    for existing in bullets:
        text = re.sub(r"^- \[\d{4}-\d{2}-\d{2}\]\s*", "", existing)
        if normalize.sub("", text.lower()) == normalize.sub("", note.lower()):
            return None
    bullets = (bullets + [bullet])[-MAX_PITFALL_BULLETS:]
    return (before.rstrip() + "\n\n" + PITFALL_HEADING + "\n\n" + "\n".join(bullets) + after[end:]).rstrip() + "\n"


def patch_pitfall(
    slug: str,
    note: str,
    *,
    skills_root: Path | None = None,
    scope: str = "workshop",
    data_dir: Path | None = None,
) -> tuple[bool, Path]:
    clean_note = " ".join(note.split())
    if not clean_note:
        raise ValueError("踩坑经验 --note 不能为空")
    root = _skills_root(skills_root, scope, data_dir)
    with governance.skill_mutation_lock(root):
        target = governance.skill_target(root, slug)
        raw = target.read_text(encoding="utf-8").removeprefix("\ufeff").rstrip()
        content = _patch_note(raw, clean_note)
        if content is None:
            return False, target
        governance.validate_skill_write(slug, content, scope, root, replace=True)
        _backup_skill_version(slug, target, root)
        atomic_write_text(target, content)
    if skills_root is None:
        append_blackbox("技能踩坑自愈补丁", f"- scope: {scope}\n- slug: {slug}\n- note: {clean_note}", get_blackbox_dir(data_dir))
    return True, target


def rollback_skill(
    slug: str, *, skills_root: Path | None = None, scope: str = "workshop", data_dir: Path | None = None,
) -> Path:
    """Restore and consume the latest version snapshot, including pre-Sprint-4 backups."""
    root = _skills_root(skills_root, scope, data_dir)
    with governance.skill_mutation_lock(root):
        target = governance.skill_target(root, slug)
        versions = _versions(root, slug)
        legacy = require_plain_path(root / ".archive" / slug)
        snapshots = [p for directory in (versions, legacy) for p in directory.glob("*.SKILL.md")]
        if not snapshots:
            raise FileNotFoundError(f"未找到技能 {slug} 的历史快照")
        latest = require_plain_path(max(snapshots, key=lambda p: p.name))
        content = latest.read_text(encoding="utf-8").removeprefix("\ufeff")
        governance.validate_skill_write(slug, content, scope, root, replace=True)
        if skills_root is None and scope == "runtime":
            governance.ensure_butler_runtime_isolated(data_dir)
        atomic_write_text(target, content)
        latest.unlink()
    if skills_root is None:
        append_blackbox("技能快照回滚", f"- scope: {scope}\n- slug: {slug}\n- restored_from: {latest.name}", get_blackbox_dir(data_dir))
    return target


def _run(args: argparse.Namespace) -> int:
    if os.environ.get("JARVIS_MANAGED_TURN") == "1":
        if args.scope not in (None, "runtime") or not (args.propose_method or args.record_hit):
            raise PermissionError("管家会话仅可提交日常方法提案或记录命中，审批请使用本机管理后台。")
    if args.audit:
        report = governance.audit_skills(args.scope or "both")
        for scope, detail in report.items():
            print(f"{scope} {detail['skills']} skills {detail['total_tokens']}/{detail['budget']} tokens "
                  f"violations={len(detail['violations'])}")
            for violation in detail["violations"]:
                print(f"  {violation}")
        return int(any(detail["violations"] for detail in report.values()))

    scope = args.scope or "workshop"
    if args.list:
        items = list_skills(scope=scope)
        if not items:
            print("SKILLS_EMPTY")
        for item in items:
            protected = " [protected]" if item["protected"] else ""
            print(f"- {item['slug']} ({item['lines']} lines, {item['estimated_tokens']} tokens){protected}: {item['description']}")
    elif args.list_proposals:
        proposals = governance.list_skill_proposals()
        print(json.dumps([p for p in proposals if args.scope is None or p["scope"] == args.scope], ensure_ascii=False, indent=2))
    elif proposal_id := args.approve or args.reject:
        expected = args.expected_sha256
        if args.approve and expected is None:
            # Give the local --approve ID command the same under-lock compare as the HTTP endpoint.
            item = next((p for p in governance.list_skill_proposals() if p["id"] == proposal_id), None)
            if item is None:
                raise KeyError(proposal_id)
            expected = item["content_sha256"]
        item = governance.decide_skill_proposal(
            proposal_id, "approve" if args.approve else "reject", expected_sha256=expected,
        )
        print(json.dumps(item, ensure_ascii=False, indent=2))
    elif args.propose_method is not None:
        from core.work_methods import propose_method
        if args.body_file or args.force or args.scope not in (None, "runtime"):
            raise ValueError("工作方法只接受管家域的文本提案。")
        item = propose_method(args.propose_method, args.desc, args.body, args.reason)
        print(json.dumps({"status": item["status"], "slug": item["slug"], "active": False}))
    elif args.propose is not None or args.create is not None:
        body = require_plain_path(Path(args.body_file)).read_text(encoding="utf-8") if args.body_file else args.body
        if args.propose is not None:
            item = governance.propose_skill(args.propose, args.desc, body, scope=args.scope or "runtime", reason=args.reason)
            print(json.dumps(item, ensure_ascii=False, indent=2))
        else:
            print(f"skill_created={create_skill(args.create, args.desc, body, force=args.force, scope=scope)}")
    elif args.patch_pitfall:
        added, path = patch_pitfall(args.patch_pitfall, args.note, scope=scope)
        print(f"pitfall_patched={added} path={path}")
    elif args.rollback:
        print(f"skill_rolled_back={rollback_skill(args.rollback, scope=scope)}")
    elif args.record_hit:
        governance.record_skill_hit(args.record_hit, scope=args.scope or "runtime")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jarvis 技能索引审计、提案审批与版本维护")
    operations = parser.add_mutually_exclusive_group(required=True)
    operations.add_argument("--list", action="store_true", help="列出作用域技能")
    operations.add_argument("--create", metavar="SLUG", help="手动安装技能")
    operations.add_argument("--propose-method", metavar="SLUG", help="提交已验证、脱敏的日常方法供用户审核")
    operations.add_argument("--propose", metavar="SLUG", help="提交待审技能提案")
    operations.add_argument("--list-proposals", action="store_true", help="查看提案内容与状态")
    operations.add_argument("--approve", metavar="ID", help="审批并挂载提案")
    operations.add_argument("--reject", metavar="ID", help="驳回提案")
    operations.add_argument("--patch-pitfall", metavar="SLUG", help="向技能追加去重踩坑记录")
    operations.add_argument("--rollback", metavar="SLUG", help="恢复上一技能版本")
    operations.add_argument("--audit", action="store_true", help="检查技能索引与预算")
    operations.add_argument("--record-hit", metavar="SLUG", help="记录一次实际技能调用")
    parser.add_argument("--scope", choices=tuple(governance.SCOPE_BUDGETS))
    parser.add_argument("--desc", default="", help="技能触发条件")
    parser.add_argument("--body", default="", help="技能 Markdown 正文")
    parser.add_argument("--body-file", default="", help="UTF-8 Markdown 文件")
    parser.add_argument("--force", action="store_true", help="允许覆盖已有技能")
    parser.add_argument("--note", default="", help="踩坑经验")
    parser.add_argument("--reason", default="", help="提案理由")
    parser.add_argument("--expected-sha256", help="预览内容的 SHA-256")
    raw_args = sys.argv[1:] if argv is None else argv
    if not raw_args:
        parser.print_help()
        return 0
    args = parser.parse_args(raw_args)
    try:
        return _run(args)
    except (ValueError, KeyError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
