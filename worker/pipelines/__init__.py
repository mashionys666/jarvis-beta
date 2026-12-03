"""Jarvis-Worker workflow pipelines package (Track 2)."""

from __future__ import annotations

import ast
import importlib
import re
from functools import lru_cache
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class PipelineResult:
    """Unified return contract for all Jarvis-Worker workflow pipelines."""

    ok: bool
    status: str  # "awaiting_boss" | "completed" | "dropped" | "failed"
    summary_card: str
    deliverable_files: list[Path] = field(default_factory=list)
    est_reward_cny: float = 0.0
    confidence: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)


_SAFE_KIND = re.compile(r"[a-z][a-z0-9_]{1,40}", re.ASCII)


@dataclass(frozen=True)
class PipelineInfo:
    runnable: bool = False
    role: str = ""
    rule_scope: str = "global"
    extensions: tuple[str, ...] = ()
    detail_files: tuple[str, ...] = ()


@lru_cache(maxsize=256)
def _read_entry(source: Path, modified: int, size: int) -> PipelineInfo:
    """Read literal integration settings without importing optional dependencies."""
    tree = ast.parse(source.read_text(encoding="utf-8"))
    runnable = False
    settings = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "run_pipeline":
            runnable = True
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "PIPELINE_SETTINGS" for target in node.targets
        ):
            settings = ast.literal_eval(node.value)
    return PipelineInfo(runnable=runnable, **settings)


def pipeline_info(kind: str) -> PipelineInfo:
    if not isinstance(kind, str) or not _SAFE_KIND.fullmatch(kind):
        return PipelineInfo()
    source = Path(__file__).with_name(kind + ".py")
    try:
        stat = source.stat()
        return _read_entry(source, stat.st_mtime_ns, stat.st_size)
    except (OSError, UnicodeError, SyntaxError, TypeError, ValueError):
        return PipelineInfo()


def has_pipeline(kind: str) -> bool:
    return pipeline_info(kind).runnable


def discover_pipelines() -> list[str]:
    """Find local entry points without executing pipeline code."""
    return sorted(path.stem for path in Path(__file__).parent.glob("*.py") if has_pipeline(path.stem))


def run_pipeline_by_kind(kind: str, **kwargs: Any) -> PipelineResult:
    if not has_pipeline(kind):
        raise ValueError(f"Unknown pipeline: {kind!r}")
    module = importlib.import_module(f"{__name__}.{kind}")
    result = module.run_pipeline(**kwargs)
    if not isinstance(result, PipelineResult):
        raise TypeError(f"{kind}.run_pipeline must return PipelineResult")
    return result


def pipeline_for_role(role: str) -> str:
    """Resolve optional inbox routes declared by installed pipeline modules."""
    return next((kind for kind in discover_pipelines() if pipeline_info(kind).role == role), "")
