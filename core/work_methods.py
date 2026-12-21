"""Reviewed runtime methods. The proposal ledger remains the sole approval record."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from core import skill_governance as skills


def propose_method(slug: str, description: str, body: str, reason: str, *, data_dir=None) -> dict:
    """Only create a review draft. Do not accept a path, role, scope or metadata."""
    skills.validate_skill_slug(slug)
    if slug in skills.PROTECTED_SKILLS or any(
        not isinstance(text, str) or not text.strip() or len(text) > limit
        for text, limit in ((description, skills.MAX_DESCRIPTION_CHARS), (body, 4000), (reason, 300))
    ) or body.lstrip().startswith("---"):
        raise ValueError("请给出适用边界、纯文本步骤与验证依据。")
    skills.validate_method_content(skills.render_skill(slug, description, body, "runtime") + "\n" + reason)
    return skills.propose_skill(slug, description, body, reason=reason, scope="runtime", data_dir=data_dir)


def shared_methods(data_dir=None, *, requested: set[str] | None = None) -> dict[str, str]:
    """Return opt-in labels or explicitly requested bodies. Edits revoke eligibility."""
    base = Path(data_dir) if data_dir is not None else None
    try:
        index = skills.shared_runtime_index(base)
        if not index:
            return {}
        root = skills.skill_roots("runtime", base)[0]
    except (OSError, ValueError):
        return {}
    result = {}
    remaining = skills.SCOPE_BUDGETS["runtime"]
    for slug, digest, description, tokens in index:
        key = "@" + slug
        if tokens > remaining or (requested is not None and key not in requested):
            continue
        try:
            path = skills.skill_target(root, slug)
            info = path.stat()
            if info.st_nlink != 1 or info.st_size > skills.MAX_METHOD_BYTES or not path.is_file():
                continue
            # Check the current bytes even when a file was edited in-place
            # without a timestamp change. Only decode a body at explicit lookup.
            raw = path.read_bytes()
            if sha256(raw).hexdigest() != digest:
                continue
            result[key] = description if requested is None else skills.reviewed_body(raw.decode("utf-8"))
            remaining -= tokens
        except (OSError, ValueError, TypeError):
            continue
    return result
