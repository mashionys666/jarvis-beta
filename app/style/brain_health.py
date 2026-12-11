"""Local latency and circuit-breaker state for configured text brains."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from core.file_store import file_lock, read_json, write_json
from core.paths import require_plain_path
from core.reply_details import private_style_dir

EWMA_ALPHA = 0.3
FAILURE_LIMIT = 2
CIRCUIT_SECONDS = 90
FAILURE_LATENCY_FLOOR = 8.0
UNKNOWN_LATENCY = 4.0
CONFIG_CIRCUIT_SECONDS = 30 * 60
CONFIG_FAILURE_CATEGORIES = {
    401: "authentication",
    403: "permission",
    404: "model_unsupported",
    429: "rate_limit_or_quota",
}
_CONFIG_FAILURES = {*CONFIG_FAILURE_CATEGORIES.values(), "http_client_error"}
MAX_ENTRIES = 128
MAX_FILE_BYTES = 128 * 1024

BrainKey = tuple[str, str, str, str]


@dataclass(frozen=True)
class BrainHealth:
    protocol: str
    endpoint: str
    model: str
    ewma_sec: float
    consecutive_failures: int
    open_until: float
    failure_category: str = ""


_LOCK = Lock()
_PENDING: dict[Path | None, dict[str, BrainHealth]] = {}


def brain_key(spec: dict) -> BrainKey:
    return (
        "cli" if "command" in spec else spec["protocol"],
        spec.get("base_url") or "",
        spec.get("model") or "",
        hashlib.sha256((spec.get("api_key") or "").encode("utf-8")).hexdigest(),
    )


def brain_id(key: BrainKey) -> str:
    # Hash the full URL as well: userinfo, path and query can all contain credentials.
    return hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()


def _endpoint(base_url: str) -> str:
    try:
        url = urlsplit(base_url)
        return url.hostname or ""
    except ValueError:
        return ""


def _state_path(data_dir: Path | None) -> Path | None:
    try:
        return private_style_dir(data_dir) / "brain_health.json"
    except (OSError, ValueError, RuntimeError):
        return None


def _load(path: Path | None) -> dict[str, BrainHealth]:
    if path is None:
        return {}
    try:
        path = require_plain_path(path)
        if path.stat().st_size > MAX_FILE_BYTES:
            return {}
        rows = read_json(path, {})
    except (OSError, ValueError, RuntimeError):
        return {}

    entries = {}
    for ident, row in rows.items():
        if not re.fullmatch(r"[a-f0-9]{64}", ident) or not isinstance(row, dict):
            continue
        try:
            record = BrainHealth(**row)
        except TypeError:
            continue
        if (
            all(isinstance(value, str) for value in (record.protocol, record.endpoint, record.model))
            and type(record.ewma_sec) in (int, float) and 0 <= record.ewma_sec <= 1e9
            and type(record.open_until) in (int, float) and 0 <= record.open_until < 1e12
            and type(record.consecutive_failures) is int and record.consecutive_failures >= 0
            and isinstance(record.failure_category, str)
            and (not record.failure_category or record.failure_category in _CONFIG_FAILURES)
        ):
            entries[ident] = record
    return dict(list(entries.items())[-MAX_ENTRIES:])


def load_brain_health(data_dir: Path | None = None) -> dict[str, BrainHealth]:
    path = _state_path(data_dir)
    with _LOCK:
        return {**_load(path), **_PENDING.get(path, {})}


def brain_health_snapshot(data_dir: Path | None = None) -> dict[str, dict]:
    """Read diagnostics without writing state or exposing keys or endpoint URLs."""
    return {ident: asdict(record) for ident, record in load_brain_health(data_dir).items()}


def record_brain_result(
    key: BrainKey, elapsed: float, *, success: bool, data_dir: Path | None = None,
    probe: bool = False, failure_category: str = "",
) -> None:
    path = _state_path(data_dir)
    ident = brain_id(key)

    category = failure_category if not success and failure_category in _CONFIG_FAILURES else ""

    def update(previous: BrainHealth | None) -> BrainHealth:
        now = time.time()
        active_config_circuit = previous and previous.failure_category and previous.open_until > now
        if active_config_circuit and not probe:
            return previous  # An in-flight rewrite cannot clear a configuration circuit.
        failures = 0 if success else 1 + (previous.consecutive_failures if previous else 0)
        if category:
            latency = previous.ewma_sec if previous else UNKNOWN_LATENCY
            open_until = now + CONFIG_CIRCUIT_SECONDS
        else:
            sample = elapsed if success else max(elapsed * 2, FAILURE_LATENCY_FLOOR)
            latency = sample
            if previous is not None and not (success and probe):
                latency = previous.ewma_sec + EWMA_ALPHA * (sample - previous.ewma_sec)
            open_until = now + CIRCUIT_SECONDS if failures >= FAILURE_LIMIT else 0.0
        reason = category
        if active_config_circuit and not success and not category:
            open_until = max(open_until, previous.open_until)
            reason = previous.failure_category
        return BrainHealth(key[0], _endpoint(key[1]), key[2], latency, failures, open_until, reason)

    with _LOCK:
        pending = _PENDING.setdefault(path, {})
        record = None
        if path is not None:
            try:
                path = require_plain_path(path)
                lock = require_plain_path(path.with_suffix(".lock"))
                with file_lock(lock, timeout=0):
                    entries = {**_load(path), **pending}
                    record = update(entries.pop(ident, None))
                    entries[ident] = record
                    rows = list(entries.items())[-MAX_ENTRIES:]
                    write_json(path, {stored_id: asdict(entry) for stored_id, entry in rows})
                _PENDING.pop(path, None)
                return
            except (OSError, ValueError, RuntimeError):
                pass
        # Keep the in-process observation if the sidecar is busy or unwritable.
        pending[ident] = record or update(pending.get(ident) or _load(path).get(ident))
