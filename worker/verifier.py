"""Objective deterministic deliverable verifiers (`worker/verifier.py`).

Enforces:
1. `verify_pdf_deliverable`: PyMuPDF openable, page count >= min_pages, non-blank pages,
   no mojibake replacement chars (`\\ufffd`), sane file size, and 0 DLP hits.
2. `verify_git_patch`: Unified diff relative-path & workflow guard, 0 DLP hits, and clean
   `git apply --check` inside an airgapped (`allow_network=False`) Win32 AppContainer.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from worker.config import GIT_EXE, get_sandbox_root
from worker.dlp import scan_file_for_leaks, scan_text_for_leaks, validate_unified_diff_paths
from worker.win_sandbox import run_in_appcontainer


def verify_pdf_deliverable(
    pdf_path: Path,
    min_pages: int = 1,
    *,
    min_chars_per_page: int = 20,
    min_size_bytes: int = 512,
    max_size_bytes: int = 18 * 1024 * 1024,
    hashes_path: Path | None = None,
) -> tuple[bool, str]:
    """Deterministically verify a generated PDF report before outbound delivery."""
    path = Path(pdf_path)
    if not path.is_file():
        return False, f"PDF_MISSING: {path}"

    size = path.stat().st_size
    if size > max_size_bytes:
        return False, f"PDF_TOO_LARGE: {size}B > {max_size_bytes}B"

    # Security-first: scan for DLP leaks even before size/page thresholds
    leaks = scan_file_for_leaks(path, hashes_path=hashes_path)
    if leaks:
        return False, f"PDF_DLP_BLOCKED: {', '.join(leaks)}"

    if size < min_size_bytes:
        return False, f"PDF_TOO_SMALL: {size}B < {min_size_bytes}B"

    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf  # type: ignore[no-redef]

    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:
        return False, f"PDF_CORRUPT: {type(exc).__name__}: {exc}"

    try:
        if doc.is_encrypted:
            return False, "PDF_ENCRYPTED"
        page_count = doc.page_count
        if page_count < min_pages:
            return False, f"PDF_PAGE_COUNT_LOW: {page_count} < {min_pages}"

        for idx in range(page_count):
            txt = doc[idx].get_text("text") or ""
            stripped = txt.strip()
            if len(stripped) < min_chars_per_page:
                return False, f"PDF_BLANK_OR_SPARSE_PAGE: page {idx + 1} has {len(stripped)} chars (<{min_chars_per_page})"
            if "\ufffd\ufffd" in txt or txt.count("\ufffd") > 3:
                return False, f"PDF_MOJIBAKE_DETECTED: replacement char U+FFFD on page {idx + 1}"
    finally:
        doc.close()

    return True, f"OK ({page_count} pages, {size / 1024:.1f} KB, 0 DLP hits)"


def verify_git_patch(
    repo_dir: Path,
    patch_path: Path,
    job_id: str,
    *,
    max_changed_lines: int = 400,
    hashes_path: Path | None = None,
) -> tuple[bool, str]:
    """Verify a unified diff via path guard, DLP, and airgapped AppContainer `git apply --check`."""
    repo = Path(repo_dir)
    patch = Path(patch_path)
    if not repo.is_dir():
        return False, f"REPO_DIR_MISSING: {repo}"
    if not patch.is_file():
        return False, f"PATCH_FILE_MISSING: {patch}"

    try:
        diff_text = patch.read_text(encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        return False, "PATCH_INVALID_UTF8"
    except OSError as exc:
        return False, f"PATCH_READ_ERROR: {exc}"

    path_errors = validate_unified_diff_paths(diff_text, max_changed_lines=max_changed_lines)
    if path_errors:
        return False, f"PATCH_PATH_GUARD_FAILED: {', '.join(path_errors)}"

    leaks = scan_file_for_leaks(patch, hashes_path=hashes_path)
    if leaks:
        return False, f"PATCH_DLP_BLOCKED: {', '.join(leaks)}"

    sb_jobs = get_sandbox_root() / "jobs"
    sb_jobs.mkdir(parents=True, exist_ok=True)
    verify_work = Path(tempfile.mkdtemp(prefix=f"patchchk_{job_id}_", dir=str(sb_jobs)))
    try:
        staged_patch = verify_work / "candidate.patch"
        staged_patch.write_text(diff_text, encoding="utf-8", newline="\n")

        res = run_in_appcontainer(
            [
                str(GIT_EXE),
                "-c",
                "core.symlinks=false",
                "-c",
                "core.protectNTFS=true",
                "-C",
                str(repo.resolve()),
                "apply",
                "--check",
                str(staged_patch.resolve()),
            ],
            job_id=f"{job_id}_patchchk",
            work_dir=verify_work,
            allow_network=False,
            extra_read_dirs=[repo.resolve()],
            timeout_sec=30.0,
        )
        if res.timed_out:
            return False, "GIT_APPLY_CHECK_TIMEOUT"
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"rc={res.returncode}").strip()
            return False, f"GIT_APPLY_CHECK_FAILED: {detail[:240]}"
    finally:
        shutil.rmtree(verify_work, ignore_errors=True)

    return True, "OK (path guard, DLP, and airgapped git apply --check passed)"
