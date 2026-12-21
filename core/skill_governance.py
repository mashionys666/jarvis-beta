"""Budget, review, and retain the skills visible to each Agy workspace."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from core.file_store import atomic_write_text, file_lock, read_json, write_json
from core.paths import ROOT_DIR, get_butler_runtime_dir, get_data_dir, require_plain_path

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
SCOPE_BUDGETS = {"workshop": 1200, "runtime": 600}
MAX_INDEX_TOKENS = 60
MAX_DESCRIPTION_CHARS = 180
MAX_SKILL_LINES = 120
MAX_METHOD_BYTES = 8192
PROTECTED_SKILLS = frozenset({"memory-consolidation"})
_DEVICES = {"con", "prn", "aux", "nul", *(f"{kind}{n}" for kind in ("com", "lpt") for n in range(1, 10))}
_KEYS = {"name", "description", "protected", "archive_exempt", "scope"}
_FRONTMATTER = re.compile(r"^---[ \t]*\n(.*?)^---[ \t]*(?:\n|$)", re.M | re.S)
_CJK = r"\u4e00-\u9fff"
_STOPWORDS = frozenset("the and for with use using from into this that when skill skills".split())
_OVERLAP_THRESHOLD = 0.70
_UTC = timezone.utc


class SkillBudgetError(ValueError):
    pass


class SkillOverlapError(ValueError):
    pass


class SkillProposalConflictError(ValueError):
    pass


def validate_skill_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug) or slug in _DEVICES:
        raise ValueError(f"非法技能 slug: {slug!r}")
    return slug


def _validate_scope(scope: str) -> str:
    if not isinstance(scope, str) or scope not in SCOPE_BUDGETS:
        raise ValueError(f"未知技能作用域: {scope!r}")
    return scope


def skill_roots(scope: str, data_dir: Path | None = None) -> tuple[Path, Path]:
    _validate_scope(scope)
    base = ROOT_DIR if scope == "workshop" else get_butler_runtime_dir(data_dir)
    return base / ".agents" / "skills", base / ".agents" / "skills_archive"


def ensure_butler_runtime_isolated(data_dir: Path | None = None) -> Path:
    runtime = get_butler_runtime_dir(data_dir)
    git = runtime / ".git"
    for directory in (runtime / ".agents" / "skills", git / "refs" / "heads", git / "objects"):
        require_plain_path(directory).mkdir(parents=True, exist_ok=True)
    for filename, content in (("HEAD", "ref: refs/heads/main\n"), ("config", "[core]\n\trepositoryformatversion = 0\n")):
        path = require_plain_path(git / filename)
        if not path.exists():
            atomic_write_text(path, content)
        elif not path.is_file():
            raise ValueError(f"无效的 Butler Git 边界: {path}")
    return runtime


def _active_skill_paths(root: Path):
    root = require_plain_path(root)
    if root.exists():
        for folder in sorted(root.iterdir()):
            if require_plain_path(folder).is_dir():
                path = require_plain_path(folder / "SKILL.md")
                if path.is_file():
                    yield path


def compute_scope_skill_index_hash(cwd: Path) -> str:
    """Fingerprint every mounted SKILL.md, including body-only pitfall updates."""
    digest = hashlib.sha256()
    for path in _active_skill_paths(Path(cwd) / ".agents" / "skills"):
        try:
            content_digest = hashlib.sha256(path.read_bytes()).digest()
        except FileNotFoundError:
            continue  # Maintenance may have archived the skill since enumeration.
        digest.update(path.parent.name.encode("utf-8") + b"\0" + content_digest)
    return digest.hexdigest()


def _normalize_text(text: str) -> str:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _frontmatter(content: str) -> tuple[dict[str, str], str]:
    import yaml

    content = _normalize_text(content)
    match = _FRONTMATTER.match(content)
    if not match:
        raise ValueError("SKILL.md 缺少 YAML frontmatter")
    header = match[1]
    try:
        if any(isinstance(token, (yaml.AnchorToken, yaml.AliasToken, yaml.TagToken)) for token in yaml.scan(header)):
            raise ValueError("技能 frontmatter 禁止 YAML 锚点、别名与类型标签")
        node = yaml.compose(header, Loader=yaml.BaseLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("无效的技能 YAML frontmatter") from exc
    if not isinstance(node, yaml.MappingNode):
        raise ValueError("技能 frontmatter 必须是键值映射")
    meta = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.value not in _KEYS or key.value in meta:
            raise ValueError("技能 frontmatter 含未知或重复字段")
        if not isinstance(value, yaml.ScalarNode):
            raise ValueError(f"技能 frontmatter 字段必须为标量: {key.value}")
        meta[key.value] = value.value
    for flag in ("protected", "archive_exempt"):
        if flag in meta and meta[flag].lower() not in {"true", "false"}:
            raise ValueError(f"技能 frontmatter 字段必须为 true 或 false: {flag}")
    return meta, content[match.end():]


def estimate_skill_index_tokens(name: str, description: str) -> int:
    words = f"{name} {description}".split()
    normalized = " ".join(words)
    cjk_chars = len(re.findall(f"[{_CJK}]", normalized))
    other_chars = len(normalized) - cjk_chars
    raw_est = max(cjk_chars * 1.15 + other_chars / 3.6, len(words) * 1.35)
    return math.ceil(raw_est * 1.15) + 8


def _features(slug: str, description: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", f"{slug} {description}").casefold()
    features = set(re.findall(r"[a-z0-9]{3,}", normalized)) - _STOPWORDS
    for run in re.findall(f"[{_CJK}]+", normalized):
        features.update(run[i:i + 2] for i in range(len(run) - 1))
    if not features:
        raise ValueError(f"技能缺少可索引的触发词: {slug}")
    return features


def _inspect_skill(slug: str, content: str, scope: str) -> dict:
    validate_skill_slug(slug)
    meta, body = _frontmatter(content)
    description = meta.get("description", "").strip()
    if meta.get("name") != slug or not description or meta.get("scope", scope) != scope or not body.strip():
        raise ValueError(f"{slug} 的 name、description、scope 或正文无效")
    _features(slug, description)
    return {
        "slug": slug, "name": slug, "scope": scope, "description": description,
        "estimated_tokens": estimate_skill_index_tokens(slug, description),
        "lines": len(content.splitlines()),
        "protected": slug in PROTECTED_SKILLS or meta.get("protected", "").lower() == "true",
        "archive_exempt": meta.get("archive_exempt", "").lower() == "true",
    }


def _check_limits(item: dict, *, existing: bool = False) -> None:
    slug = item["slug"]
    if len(item["description"]) > MAX_DESCRIPTION_CHARS:
        raise SkillBudgetError(f"{slug} description 超过 {MAX_DESCRIPTION_CHARS} 字符")
    if item["estimated_tokens"] > MAX_INDEX_TOKENS:
        raise SkillBudgetError(f"{slug} 索引超过 {MAX_INDEX_TOKENS} tokens ({item['estimated_tokens']})")
    if item["lines"] > MAX_SKILL_LINES and not (existing and item["protected"]):
        raise SkillBudgetError(f"{slug} 超过 {MAX_SKILL_LINES} 行 ({item['lines']})")


def render_skill(slug: str, desc: str, body: str, scope: str) -> str:
    validate_skill_slug(slug)
    _validate_scope(scope)
    desc = " ".join(desc.split())
    body = _normalize_text(body).strip()
    if _FRONTMATTER.match(body):
        content = body + "\n"
        inspected = _inspect_skill(slug, content, scope)
        _check_limits(inspected)
        if desc and desc != " ".join(inspected["description"].split()):
            raise ValueError("--desc 与 SKILL.md 中的 description 不一致")
        meta, markdown = _frontmatter(content)
        if "scope" not in meta:
            # Bind the scope to the exact reviewed bytes, including imported Markdown.
            meta["scope"] = scope
            header = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in meta.items())
            content = f"---\n{header}\n---\n{markdown}"
        return content
    if not desc or not body:
        raise ValueError("技能 description 与正文均不能为空")
    return f"---\nname: {slug}\ndescription: {json.dumps(desc, ensure_ascii=False)}\nscope: {scope}\n---\n\n# {slug}\n\n{body}\n"


def _read_skill(path: Path, scope: str) -> dict:
    return dict(_inspect_skill(path.parent.name, path.read_text(encoding="utf-8"), scope), path=path)


def list_active_skills(scope: str, *, skills_root: Path | None = None, data_dir: Path | None = None) -> list[dict]:
    _validate_scope(scope)
    root = skills_root if skills_root is not None else skill_roots(scope, data_dir)[0]
    return [_read_skill(path, scope) for path in _active_skill_paths(root)]


def skill_target(root: Path, slug: str) -> Path:
    return require_plain_path(root / validate_skill_slug(slug) / "SKILL.md")


def skill_mutation_lock(root: Path):
    directory = root.parent if root.name == "skills" and root.parent.name == ".agents" else root
    return file_lock(require_plain_path(directory / ".skill_governance.lock.tmp"))


def skill_archive_dir(root: Path) -> Path:
    return root.parent / "skills_archive" if root.name == "skills" and root.parent.name == ".agents" else root / ".archive"


def _similarity(left: set[str], right: set[str]) -> float:
    return len(left & right) / min(len(left), len(right))


def _active_overlap(slug: str, features: set[str], active: list[dict]) -> None:
    for item in active:
        other = item["slug"]
        if slug != other and _similarity(features, _features(other, item["description"])) >= _OVERLAP_THRESHOLD:
            raise SkillOverlapError(f"{slug} 与现有技能 {other} 触发词重叠，请使用 --patch-pitfall {other}")


def _archive_overlap(root: Path, slug: str, features: set[str], scope: str) -> list[str]:
    archive = require_plain_path(skill_archive_dir(root))
    warnings = []
    if not archive.is_dir():
        return warnings
    for folder in sorted(archive.iterdir()):
        if not require_plain_path(folder).is_dir():
            continue
        for snapshot in sorted(folder.glob("*.SKILL.md"), reverse=True):
            path = require_plain_path(snapshot)
            if slug == folder.name:
                warnings.append(f"已有归档技能 {folder.name}，请检查是否重复。")
                break
            try:
                item = _read_skill(path, scope)
            except ValueError:
                continue
            if _similarity(features, _features(folder.name, item["description"])) >= _OVERLAP_THRESHOLD:
                warnings.append(f"已有归档技能 {folder.name}，请检查是否重复。")
                break
    return warnings


def check_skill_overlap(slug: str, description: str, *, scope: str = "runtime", data_dir: Path | None = None) -> list[str]:
    """Reject overlapping active triggers and report matching archive entries."""
    root, _ = skill_roots(scope, data_dir)
    features = _features(validate_skill_slug(slug), description)
    _active_overlap(slug, features, list_active_skills(scope, skills_root=root))
    return _archive_overlap(root, slug, features, scope)


def validate_skill_write(slug: str, content: str, scope: str, root: Path, *, replace: bool = False) -> tuple[dict, list[str]]:
    target = skill_target(root, slug)
    if target.exists() and not replace:
        raise FileExistsError(f"技能 {slug} 已存在，请使用 --patch-pitfall {slug}")
    if not target.exists() and target.parent.is_dir() and any(target.parent.iterdir()):
        raise ValueError(f"技能目录包含既有文件: {slug}")
    item = _inspect_skill(slug, content, scope)
    _check_limits(item)
    active = [other for other in list_active_skills(scope, skills_root=root) if other["slug"] != slug]
    features = _features(slug, item["description"])
    _active_overlap(slug, features, active)
    total = item["estimated_tokens"] + sum(other["estimated_tokens"] for other in active)
    if total > SCOPE_BUDGETS[scope]:
        raise SkillBudgetError(f"{scope} 技能索引超预算 ({total}/{SCOPE_BUDGETS[scope]} tokens)")
    return item, _archive_overlap(root, slug, features, scope)


def audit_skills(scope: str = "both", *, data_dir: Path | None = None) -> dict[str, dict]:
    report = {}
    for current in SCOPE_BUDGETS if scope == "both" else (_validate_scope(scope),):
        budget = SCOPE_BUDGETS[current]
        items, violations = [], []
        try:
            for path in _active_skill_paths(skill_roots(current, data_dir)[0]):
                try:
                    item = _read_skill(path, current)
                except (ValueError, OSError) as exc:
                    violations.append(f"{path.parent.name}: {exc}")
                    continue
                try:
                    _check_limits(item, existing=True)
                    _active_overlap(item["slug"], _features(item["slug"], item["description"]), items)
                except ValueError as exc:
                    violations.append(str(exc))
                items.append(item)
        except (ValueError, OSError) as exc:
            violations.append(str(exc))
        total = sum(item["estimated_tokens"] for item in items)
        if total > budget:
            violations.append(f"索引超预算 ({total}/{budget} tokens)")
        report[current] = {"skills": len(items), "total_tokens": total, "budget": budget, "violations": violations}
    return report


def _logs(data_dir: Path | None) -> Path:
    return require_plain_path((data_dir if data_dir is not None else get_data_dir(auto_bootstrap=False)) / "logs")


def _state_lock(logs: Path):
    return file_lock(require_plain_path(logs / "skill_governance.lock.tmp"))


def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(_UTC)).astimezone(_UTC).isoformat()


def _digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def list_skill_proposals(*, data_dir: Path | None = None) -> list[dict]:
    logs = _logs(data_dir)
    path = require_plain_path(logs / "skill_proposals.json")
    if not path.exists():
        return []
    with _state_lock(logs):
        return read_json(require_plain_path(path), [])


def propose_skill(slug: str, desc: str, body: str, *, scope: str = "runtime", reason: str = "", data_dir: Path | None = None) -> dict:
    root, _ = skill_roots(scope, data_dir)
    content = render_skill(slug, desc, body, scope)
    logs = _logs(data_dir)
    with _state_lock(logs), skill_mutation_lock(root):
        return _queue_proposal(logs, root, slug, scope, content, reason)


def _queue_proposal(logs: Path, root: Path, slug: str, scope: str, content: str, reason: str) -> dict:
    path = require_plain_path(logs / "skill_proposals.json")
    item, warnings = validate_skill_write(slug, content, scope, root)
    proposals = read_json(path, [])
    sha = _digest(content)
    for pending in proposals:
        if pending["status"] == "pending" and pending["scope"] == scope and pending["slug"] == slug:
            if pending["content_sha256"] == sha:
                return pending
            raise SkillProposalConflictError(f"{slug} 已有待审提案，请先处理该提案。")
    item.update(id=uuid.uuid4().hex, status="pending", content=content, content_sha256=sha,
                created_at_utc=_stamp(), reason=reason, rev=1, warnings=warnings)
    write_json(path, proposals + [item])
    return item


def stage_portable_skill(skill: Path, staged: Path, target: Path) -> None:
    """Queue Markdown in the unpublished profile. Never write to the live runtime here."""
    slug = validate_skill_slug(skill.parent.name)
    if skill.stat().st_size > 256 * 1024:
        raise ValueError("技能文件过大")
    original = skill.read_text(encoding="utf-8")
    meta, body = _frontmatter(original)
    scope = _validate_scope(meta.get("scope", "workshop"))
    _inspect_skill(slug, original, scope)
    # Bind the reviewed Markdown to the installed runtime, without transferring
    # old workshop privileges or mounting companion scripts.
    desc = json.dumps(meta["description"], ensure_ascii=False)
    content = f"---\nname: {slug}\ndescription: {desc}\nscope: runtime\n---\n{body}"
    root = skill_roots("runtime", target)[0]
    reason = "旧版技能迁移。仅在核对预览并批准后启用，原件和配套脚本保存在 portable-overrides。"
    _queue_proposal(_logs(staged), root, slug, "runtime", content, reason)


def validate_method_content(content: str) -> None:
    from core.triage_guard import contains_private_data
    if len(content.encode("utf-8")) > MAX_METHOD_BYTES or contains_private_data(content):
        raise ValueError("方法包含疑似隐私信息或超过 8 KiB，请先精简脱敏。")


@lru_cache(maxsize=8)
def _shared_index(ledger: Path, revision: tuple) -> tuple[tuple[str, str, str, int], ...]:
    """Cache only approved pointers. Drafts, reasons and full pages never enter this cache."""
    latest = {}
    for item in read_json(ledger, []):
        if not isinstance(item, dict) or item.get("scope") != "runtime" or item.get("status") != "approved":
            continue
        slug = item.get("slug")
        if isinstance(slug, str):
            latest[slug] = item
    result = []
    for slug, item in latest.items():
        if item.get("share_with_api") is not True:
            continue
        try:
            content = item["content"]
            if not isinstance(content, str) or _digest(content) != item["content_sha256"]:
                continue
            validate_method_content(content)
            entry = _inspect_skill(slug, content, "runtime")
            _check_limits(entry)
            if not entry["protected"]:
                result.append((slug, item["content_sha256"], entry["description"], entry["estimated_tokens"]))
        except (KeyError, TypeError, ValueError):
            continue
    return tuple(result)


def shared_runtime_index(data_dir: Path | None = None) -> tuple[tuple[str, str, str, int], ...]:
    """Replaced ledgers invalidate the index, including on access revocation."""
    ledger = require_plain_path(_logs(data_dir) / "skill_proposals.json")
    if not ledger.is_file():
        return ()
    info = ledger.stat()
    if info.st_nlink != 1:
        return ()
    return _shared_index(ledger, (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size))


def reviewed_body(content: str) -> str:
    return _frontmatter(content)[1].strip()


def decide_skill_proposal(proposal_id: str, action: str, *, expected_sha256: str | None = None, data_dir: Path | None = None,
                          share_with_api: bool = False) -> dict:
    if os.environ.get("JARVIS_MANAGED_TURN") == "1":
        raise PermissionError("请从管理后台审核工作方法。")
    if action not in {"approve", "reject", "revoke_api"}:
        raise ValueError("未知技能审批操作")
    logs = _logs(data_dir)
    with _state_lock(logs):
        path = require_plain_path(logs / "skill_proposals.json")
        proposals = read_json(path, [])
        item = next((proposal for proposal in proposals if proposal["id"] == proposal_id), None)
        if item is None:
            raise KeyError(proposal_id)
        if action in {"approve", "revoke_api"} or expected_sha256 is not None:
            sha = _digest(item["content"])
            if expected_sha256 != item["content_sha256"] or not hmac.compare_digest(sha, item["content_sha256"]):
                raise SkillProposalConflictError("技能提案内容已变更，请刷新后重试。")
        if action == "revoke_api":
            if item.get("scope") != "runtime" or item.get("status") != "approved":
                raise SkillProposalConflictError("仅已挂载的日常方法可以撤回 API 查看权限。")
            if item.pop("share_with_api", False):
                item["rev"] += 1
                write_json(path, proposals)
            return item
        status = "approved" if action == "approve" else "rejected"
        if item["status"] == status:
            return item
        if item["status"] != "pending":
            raise SkillProposalConflictError("技能提案已审批，请刷新后重试。")
        item.update(status=status, rev=item["rev"] + 1, decided_at_utc=_stamp())
        if action == "reject":
            write_json(path, proposals)
            return item

        root, _ = skill_roots(item["scope"], data_dir)
        with skill_mutation_lock(root):
            target = skill_target(root, item["slug"])
            content = item["content"]
            # An interrupted approval can be retried against the exact same mounted bytes.
            already_mounted = target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == sha
            if _frontmatter(content)[0].get("scope") != item["scope"]:
                raise SkillProposalConflictError("技能提案的作用域已变更，请重新提交。")
            admitted, item["warnings"] = validate_skill_write(
                item["slug"], content, item["scope"], root, replace=already_mounted,
            )
            item.update(admitted)
            item.pop("share_with_api", None)
            if item["scope"] == "runtime":
                for previous in proposals:
                    if previous.get("scope") == "runtime" and previous.get("slug") == item["slug"]:
                        previous.pop("share_with_api", None)
                if share_with_api is True:
                    validate_method_content(content)
                    if item["protected"]:
                        raise ValueError("受保护的技能不允许共享。")
                    item["share_with_api"] = True
                ensure_butler_runtime_isolated(data_dir)
            if not already_mounted:
                atomic_write_text(target, content)
            try:
                write_json(path, proposals)
            except OSError:
                if not already_mounted:
                    target.unlink()
                    target.parent.rmdir()
                raise
        return item


def _created_at(path: Path) -> datetime:
    # Skills imported from the workspace without a ledger entry use their on-disk age.
    return datetime.fromtimestamp(path.stat().st_mtime, tz=_UTC)


def _parse_date(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_UTC)


def record_skill_hit(slug: str, scope: str = "runtime", data_dir: Path | None = None) -> None:
    root, _ = skill_roots(scope, data_dir)
    logs = _logs(data_dir)
    with _state_lock(logs), skill_mutation_lock(root):
        target = skill_target(root, slug)
        path = require_plain_path(logs / "skill_usage.json")
        usage = read_json(path, {})
        entry = usage.setdefault(scope, {}).setdefault(slug, {})
        if "created_at_utc" not in entry:
            entry["created_at_utc"] = _stamp(_created_at(target) if target.is_file() else None)
        entry.update(hit_count=entry.get("hit_count", 0) + 1, last_hit_utc=_stamp())
        write_json(path, usage)


def _archive_skill(source: Path, archive: Path, now: datetime) -> None:
    folder = require_plain_path(archive / source.parent.name)
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    saved = require_plain_path(folder / f"{stamp}.SKILL.md")
    resources = require_plain_path(folder / f"{stamp}.resources")
    if saved.exists() or resources.exists():
        raise FileExistsError(saved)
    folder.mkdir(parents=True, exist_ok=True)
    source.parent.rename(resources)
    try:
        require_plain_path(resources / "SKILL.md").rename(saved)
    except (ValueError, OSError):
        resources.rename(source.parent)
        raise
    if not any(resources.iterdir()):
        resources.rmdir()


def archive_stale_skills(*, scope: str = "both", inactive_days: int = 60, now_utc: datetime | None = None, data_dir: Path | None = None) -> list[str]:
    if inactive_days < 0:
        raise ValueError("inactive_days 不可为负数")
    now = (now_utc or datetime.now(_UTC)).astimezone(_UTC)
    cutoff = now - timedelta(days=inactive_days)
    archived = []
    logs = _logs(data_dir)
    for current in SCOPE_BUDGETS if scope == "both" else (_validate_scope(scope),):
        root, archive = skill_roots(current, data_dir)
        if not require_plain_path(root).exists():
            continue
        with _state_lock(logs), skill_mutation_lock(root):
            path = require_plain_path(logs / "skill_usage.json")
            usage = read_json(path, {})
            scoped_usage = usage.setdefault(current, {})
            changed = False
            for source in _active_skill_paths(root):
                try:
                    item = _read_skill(source, current)
                except ValueError:
                    continue  # The budget audit reports malformed skills.
                slug = item["slug"]
                entry = scoped_usage.get(slug, {})
                if item["protected"] or item["archive_exempt"] or entry.get("hit_count", 0) != 0:
                    continue
                created = _parse_date(entry["created_at_utc"]) if entry.get("created_at_utc") else _created_at(source)
                last_hit = _parse_date(entry["last_hit_utc"]) if entry.get("last_hit_utc") else created
                if max(created, last_hit) <= cutoff:
                    _archive_skill(source, archive, now)
                    archived.append(slug)
                    changed |= scoped_usage.pop(slug, None) is not None
                elif not entry.get("created_at_utc"):
                    scoped_usage[slug] = dict(entry, created_at_utc=_stamp(created), hit_count=0)
                    changed = True
            if changed:
                write_json(path, usage)
    return archived
