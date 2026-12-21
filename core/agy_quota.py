"""Read AGY usage in the background and keep provider quota in memory."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
from core import proc as jarvis_proc
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

TTL_SEC = 300.0
MAX_STALE_SEC = 900.0
_UNKNOWN_RESET_SEC = 1800
_BUCKET_FIELDS = {
    "gemini-5h": "gemini_5h",
    "gemini-weekly": "gemini_weekly",
    "3p-5h": "claude_5h",
    "3p-weekly": "claude_weekly",
}
_HTTP_429 = re.compile(
    r"\b(?:https?(?:/\d+(?:\.\d+)?)?(?:[-_ ]*(?:error|status))?|"
    r"status(?:[-_ ]?code)?|(?:error[-_ ]?)?code|(?:api|request)\s+(?:error|failed))"
    r"[\"']?\s*[:=]?\s*[\[(\"']?\s*429\b(?!\.\d)|"
    r"\b429\s*[:\-]?\s*(?:too many requests|resource[_ ]exhausted)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AgyQuotaBucket:
    remaining_fraction: float
    reset_time: datetime
    measured_zero: bool = field(default=False, repr=False, compare=False)


@dataclass(frozen=True)
class AgyQuotaSnapshot:
    gemini_5h: AgyQuotaBucket | None = None
    gemini_weekly: AgyQuotaBucket | None = None
    claude_5h: AgyQuotaBucket | None = None
    claude_weekly: AgyQuotaBucket | None = None
    stale: bool = False
    credential_mtime: float = field(default=0.0, repr=False, compare=False)


class AgyQuotaExhaustedError(RuntimeError):
    status_code = 429

    def __init__(self) -> None:
        super().__init__("Antigravity HTTP 429")


def is_agy_quota_429(diagnostic: str) -> bool:
    """Check provider diagnostics for the numeric rate limit code."""
    return diagnostic.strip() == "429" or _HTTP_429.search(diagnostic) is not None


_cached: tuple[float, AgyQuotaSnapshot] | None = None
_exhausted_until: dict[str, datetime] = {}
_refresh_lock = threading.Lock()
_exhaustion_lock = threading.Lock()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_agy_usage_json(
    raw_json: str | bytes | dict, *, now: datetime | None = None,
) -> AgyQuotaSnapshot | None:
    """Validate all four quota buckets and discard expired readings."""
    try:
        payload = raw_json if isinstance(raw_json, dict) else json.loads(raw_json)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
        return None
    command = payload.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        return None
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None

    now = now if now is not None else _utcnow()
    buckets: dict[str, AgyQuotaBucket | None] = {}
    for group in groups:
        rows = group.get("buckets") if isinstance(group, dict) else None
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict):
                return None
            bucket_id = row.get("id")
            if not isinstance(bucket_id, str) or bucket_id not in _BUCKET_FIELDS or bucket_id in buckets:
                return None
            if row.get("window") != bucket_id.split("-", 1)[1]:
                return None
            fraction = row.get("remaining_fraction")
            if type(fraction) not in (int, float) or (type(fraction) is float and not math.isfinite(fraction)):
                return None
            reset = row.get("reset_time")
            # Unused provider windows may have no reset timestamp. A missing
            # horizon cannot prove any remaining quota for that bucket.
            if reset is None:
                buckets[bucket_id] = None
                continue
            if not isinstance(reset, str) or "T" not in reset or not reset.endswith(("Z", "+00:00")):
                return None
            try:
                reset_time = datetime.fromisoformat(reset[:-1] + "+00:00" if reset.endswith("Z") else reset)
            except ValueError:
                return None
            buckets[bucket_id] = (
                AgyQuotaBucket(float(min(1.0, max(0.0, fraction))), reset_time, measured_zero=fraction == 0)
                if reset_time > now else None
            )
    if buckets.keys() != _BUCKET_FIELDS.keys():
        return None
    return AgyQuotaSnapshot(
        **{field: buckets[bucket_id] for bucket_id, field in _BUCKET_FIELDS.items()},
        stale=any(bucket is None for bucket in buckets.values()),
    )


def _find_agy_exe() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path(os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"))
    return str(candidate) if candidate.is_file() else None


def _fetch_agy_quota(timeout: float) -> AgyQuotaSnapshot | None:
    from core.isolation_guard import CREATE_NO_WINDOW, build_sanitized_agent_env

    try:
        exe = _find_agy_exe()
        if not exe:
            return None
        result = jarvis_proc.run(
            [exe, "usage", "--json"],
            cwd=Path(exe).parent,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            env=build_sanitized_agent_env({"NO_COLOR": "1"}),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return parse_agy_usage_json(result.stdout) if result.returncode == 0 else None


def _refresh_locked(timeout: float) -> AgyQuotaSnapshot | None:
    global _cached
    try:
        from app.game_guard import get_agy_credential_mtime

        stamp = get_agy_credential_mtime()
        snap = _fetch_agy_quota(timeout)
        if snap is not None:
            verified = stamp if stamp and stamp == get_agy_credential_mtime() else 0.0
            _cached = time.monotonic(), replace(snap, credential_mtime=verified)
        return get_cached_agy_quota(allow_background_refresh=False)
    finally:
        _refresh_lock.release()


def _start_background_refresh(expected_cache: tuple[float, AgyQuotaSnapshot] | None) -> None:
    if os.environ.get("JARVIS_TEST_MODE", "").strip() == "1" or not _refresh_lock.acquire(blocking=False):
        return
    if _cached is not expected_cache:
        _refresh_lock.release()
        return
    try:
        threading.Thread(
            target=_refresh_locked, args=(8.0,), name="agy-quota-refresh", daemon=True,
        ).start()
    except RuntimeError:
        _refresh_lock.release()


def _live_bucket(bucket: AgyQuotaBucket | None, now: datetime) -> AgyQuotaBucket | None:
    return bucket if bucket is not None and bucket.reset_time > now else None


def gemini_exhaustion_seconds(credential_mtime: float) -> float | None:
    """Only a fresh zero measured by this account's CLI can trigger paid takeover.

    Read the unmodified snapshot. Synthetic 429 overrides, display clamping,
    stale data and credentials changed during refresh are not authorization.
    """
    cached = _cached
    if cached is None or not credential_mtime:
        return None
    stamp, raw = cached
    age = time.monotonic() - stamp
    if not 0 <= age < TTL_SEC or raw.stale or raw.credential_mtime != credential_mtime:
        return None
    now = _utcnow()
    remaining = [
        (b.reset_time - now).total_seconds() for b in (raw.gemini_5h, raw.gemini_weekly)
        if b and b.measured_zero and b.remaining_fraction == 0 and b.reset_time > now
    ]
    return min(max(remaining), TTL_SEC - age) if remaining else None


def get_cached_agy_quota(*, allow_background_refresh: bool = True) -> AgyQuotaSnapshot | None:
    """Return the current in-memory view without waiting for the CLI."""
    cached = _cached
    age = time.monotonic() - cached[0] if cached is not None else math.inf
    raw = cached[1] if cached is not None and age <= MAX_STALE_SEC else AgyQuotaSnapshot()
    now = _utcnow()
    buckets = {field: _live_bucket(getattr(raw, field), now) for field in _BUCKET_FIELDS.values()}
    stale = age >= TTL_SEC or any(bucket is None for bucket in buckets.values())
    for field, reset in _exhausted_until.items():
        if reset > now:
            buckets[field] = AgyQuotaBucket(0.0, reset)
    # No start date for an unused bucket is not an invitation to launch a
    # new CLI per request. Refresh on TTL or when a known window expires.
    expired = any(getattr(raw, key) is not None and getattr(raw, key).reset_time <= now
                  for key in _BUCKET_FIELDS.values())
    if allow_background_refresh and (age >= TTL_SEC or expired):
        _start_background_refresh(cached)
    if not any(buckets.values()):
        return None
    return AgyQuotaSnapshot(**buckets, stale=stale)


def refresh_agy_quota_sync(timeout: float = 8.0) -> AgyQuotaSnapshot | None:
    """Fetch usage for an explicit one-shot request, sharing any active refresh."""
    if _refresh_lock.acquire(blocking=False):
        return _refresh_locked(timeout)
    if _refresh_lock.acquire(timeout=timeout):
        _refresh_lock.release()
    return get_cached_agy_quota(allow_background_refresh=False)


def mark_agy_bucket_exhausted_429(group_prefix: str) -> None:
    """Apply a 5h quota override that survives concurrent usage responses."""
    global _exhausted_until
    field = _BUCKET_FIELDS.get(f"{group_prefix}-5h")
    if field is None:
        return
    with _exhaustion_lock:
        now = _utcnow()
        cached = _cached
        bucket = _live_bucket(getattr(cached[1], field), now) if cached is not None else None
        reset = bucket.reset_time if bucket is not None else now + timedelta(seconds=_UNKNOWN_RESET_SEC)
        _exhausted_until = {**_exhausted_until, field: reset}


def evaluate_gemini_quota_shift(
    *, currently_shifted: bool = False, snapshot: AgyQuotaSnapshot | None = None,
) -> tuple[bool, str]:
    """Enter on low quota and wait for both Gemini windows to recover."""
    snapshot = snapshot if snapshot is not None else get_cached_agy_quota()
    if snapshot is None:
        return False, ""
    now = _utcnow()
    short = _live_bucket(snapshot.gemini_5h, now)
    weekly = _live_bucket(snapshot.gemini_weekly, now)
    if short is None and weekly is None:
        return False, ""
    if short is not None and short.remaining_fraction < 0.12:
        return True, f"Gemini 5h 剩余 {short.remaining_fraction:.1%}"
    if weekly is not None and weekly.remaining_fraction < 0.05:
        return True, f"Gemini 周额度剩余 {weekly.remaining_fraction:.1%}"
    recovered = (
        short is not None and short.remaining_fraction >= 0.20
        and weekly is not None and weekly.remaining_fraction >= 0.08
    )
    if currently_shifted and not recovered:
        return True, "Gemini 额度待恢复"
    return False, ""


def is_agy_3p_healthy(snap: AgyQuotaSnapshot | None) -> bool:
    if snap is None:
        return False
    now = _utcnow()
    short = _live_bucket(snap.claude_5h, now)
    weekly = _live_bucket(snap.claude_weekly, now)
    return (
        short is not None and short.remaining_fraction >= 0.20
        and weekly is not None and weekly.remaining_fraction >= 0.10
    )


def build_agy_quota_overview(snapshot: AgyQuotaSnapshot | None) -> dict:
    """Expose only remaining percentages and normalized 5h reset times."""
    now = _utcnow()
    overview: dict[str, bool | float | str | None] = {
        "available": False, "stale": bool(snapshot and snapshot.stale),
    }
    for field in _BUCKET_FIELDS.values():
        bucket = _live_bucket(getattr(snapshot, field), now) if snapshot is not None else None
        overview[f"{field}_pct"] = round(bucket.remaining_fraction * 100, 2) if bucket else None
        if field.endswith("_5h"):
            overview[f"{field}_reset"] = bucket.reset_time.isoformat().replace("+00:00", "Z") if bucket else None
        if bucket is not None:
            overview["available"] = True
    return overview
