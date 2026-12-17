"""Local HUD probes for configured HTTP text brains."""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import suppress
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request

from app.style.brain_health import (
    CONFIG_FAILURE_CATEGORIES, BrainKey, brain_key, record_brain_result,
)
from app.style import text_brain
from core.paths import get_data_dir

PROBE_PROMPT = "回复：好"
PROBE_MAX_TOKENS = 8
PROBE_TIMEOUT_SECONDS = 8
DEBOUNCE_SECONDS = 60
STARTUP_DELAY_SECONDS = 20
REFRESH_SECONDS = 30 * 60
CONFIG_POLL_SECONDS = 1

_LOCK = Lock()
_LAST_STARTED: dict[Path, float] = {}
_RUNNING: set[Path] = set()
_WAKE = Event()
_REQUESTED: set[Path | None] = set()
_BACKGROUND: Thread | None = None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _probe_http(spec: dict) -> bool:
    from app import brain_config
    from app.http_providers import _parse_responses_sse_or_json

    protocol = spec["protocol"]
    url, headers, payload = brain_config.build_protocol_request(
        protocol, spec["base_url"], spec["api_key"], spec["model"],
        user_text=PROBE_PROMPT, max_tokens=PROBE_MAX_TOKENS, effort="low",
    )
    # The normal request builder raises token limits for some protocols.
    if protocol == "gemini":
        payload["generationConfig"]["maxOutputTokens"] = PROBE_MAX_TOKENS
    else:
        for field in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            if field in payload:
                payload[field] = PROBE_MAX_TOKENS
    request = Request(url, json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers, method="POST")
    opener = brain_config.build_smart_openers(spec["base_url"], spec["use_proxy"])[0]
    opener.add_handler(_NoRedirect())
    with opener.open(request, timeout=PROBE_TIMEOUT_SECONDS) as response:
        if protocol == "openai_responses":
            data = _parse_responses_sse_or_json(response, content_type=response.headers.get("Content-Type", ""))
        else:
            data = json.load(response)
    return bool(brain_config.parse_protocol_response(protocol, data).strip())


def _observe(spec: dict, future: Future) -> None:
    started = time.monotonic()
    success, category = False, ""
    try:
        success = _probe_http(spec)
    except HTTPError as exc:
        if 400 <= exc.code < 500:
            category = CONFIG_FAILURE_CATEGORIES.get(exc.code, "http_client_error")
        with suppress(Exception):
            exc.close()
    except Exception:
        pass
    finally:
        finished = time.monotonic()
        future.set_result((finished, finished - started, success, category))


def probe_configured_brains(data_dir: Path | None = None) -> bool:
    """Probe each distinct configured HTTP brain, at most once per minute per store."""
    from app.brain_config import enabled_api_specs
    from core.api_catalog import schedule

    schedule(enabled_api_specs, data_dir=data_dir)
    # Health/latency still learns from actual requests. Synthetic inference is opt-in.
    if os.environ.get("JARVIS_LIVE_LATENCY_PROBE") != "1":
        return True
    scope = Path(data_dir if data_dir is not None else get_data_dir(auto_bootstrap=False)).resolve()
    with _LOCK:
        now = time.monotonic()
        if scope in _RUNNING or now - _LAST_STARTED.get(scope, float("-inf")) < DEBOUNCE_SECONDS:
            return False
        _RUNNING.add(scope)
        _LAST_STARTED[scope] = now
    try:
        specs = {brain_key(spec): spec for spec in text_brain.configured_http_brains() if "command" not in spec}
        attempts: dict[Future, tuple[BrainKey, float]] = {}
        for key, spec in specs.items():
            future = Future()
            deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
            Thread(target=_observe, args=(spec, future), daemon=True, name="style-brain-probe-http").start()
            attempts[future] = key, deadline
        while attempts:
            nearest_deadline = min(deadline for _, deadline in attempts.values())
            wait(attempts, timeout=max(0, nearest_deadline - time.monotonic()), return_when=FIRST_COMPLETED)
            now = time.monotonic()
            for future, (key, deadline) in list(attempts.items()):
                if not future.done() and now < deadline:
                    continue
                finished, elapsed, success, category = (
                    future.result() if future.done() else (now, PROBE_TIMEOUT_SECONDS, False, "")
                )
                if finished > deadline:
                    elapsed, success, category = PROBE_TIMEOUT_SECONDS, False, ""
                del attempts[future]
                record_brain_result(
                    key, elapsed, success=success, data_dir=data_dir, probe=True,
                    failure_category=category,
                )
        return True
    finally:
        with _LOCK:
            _RUNNING.remove(scope)


def _safe_probe(data_dir: Path | None = None) -> bool:
    try:
        return probe_configured_brains(data_dir)
    except Exception:
        return True


def _config_stamp() -> tuple[int, int, int] | None:
    try:
        from app.brain_config import resolve_brain_config_path

        stat = resolve_brain_config_path().stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino
    except Exception:
        return None


def _background_loop() -> None:
    # save_brain_config atomically replaces this file, also when called in the cockpit process.
    stamp = _config_stamp()
    next_refresh = time.monotonic() + STARTUP_DELAY_SECONDS
    startup = True
    refresh_pending = False
    while True:
        _WAKE.wait(min(CONFIG_POLL_SECONDS, max(0, next_refresh - time.monotonic())))
        with _LOCK:
            _WAKE.clear()
            requested = _REQUESTED.copy()
            _REQUESTED.clear()
        current_stamp = _config_stamp()
        refresh_pending |= current_stamp != stamp
        stamp = current_stamp
        now = time.monotonic()
        if now >= next_refresh:
            startup = False
            refresh_pending = True
            next_refresh = now + REFRESH_SECONDS
        if refresh_pending and not startup and _safe_probe():
            refresh_pending = False
            requested.discard(None)
        for data_dir in requested:
            _safe_probe(data_dir)


def start_background_probe() -> None:
    """Start the local HUD's daemon once."""
    global _BACKGROUND
    with _LOCK:
        if _BACKGROUND is None:
            try:
                worker = Thread(target=_background_loop, daemon=True, name="style-brain-probe")
                worker.start()
            except Exception:
                return
            _BACKGROUND = worker


def request_background_probe(data_dir: Path | None = None) -> None:
    """Queue a rescue probe when the local HUD owns the background worker."""
    with _LOCK:
        if _BACKGROUND is not None:
            _REQUESTED.add(data_dir)
            _WAKE.set()
