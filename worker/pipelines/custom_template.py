"""Minimal local workflow. Copy this module and replace the processing step."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from worker.pipelines import PipelineResult


def run_pipeline(job: dict, sandbox_dir: Path, **kwargs: Any) -> PipelineResult:
    """Count lines and words in payload.text using only the Python standard library."""
    # 从工单读取输入。Read text or CLI instructions from the queued payload.
    payload = job.get("payload") or {}
    text = payload.get("text", payload.get("instructions", ""))
    if not isinstance(text, str):
        return PipelineResult(ok=False, status="failed", summary_card="payload.text must be a string")

    counts = {"lines": len(text.splitlines()), "words": len(text.split())}
    summary = f"{counts['lines']} lines, {counts['words']} words"
    # 将输出留在工单目录。Keep the deliverable in the job directory.
    out_dir = Path(kwargs.get("job_dir") or sandbox_dir) / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / "word_count.txt"
    report.write_text(summary + "\n", encoding="utf-8")
    return PipelineResult(ok=True, status="completed", summary_card=summary, deliverable_files=[report], meta=counts)
