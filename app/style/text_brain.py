"""One-shot configured text calls for editing and offline-driven evaluation."""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, TimeoutError
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Lock, Thread
from urllib.error import URLError

from app.style.brain_health import (
    UNKNOWN_LATENCY,
    BrainKey,
    brain_health_snapshot as brain_health_snapshot,
    brain_id,
    brain_key,
    load_brain_health,
    record_brain_result,
)

from core import proc
from core.isolation_guard import build_sanitized_agent_env
from core.reply_details import private_style_dir

CLI_MIN_BUDGET = 8.0
GENERATION_TOKENS_PER_SECOND = 120
MIN_BUDGET_WINDOW = 1.0
_ACTIVE_LOCK = Lock()
_ACTIVE: set[BrainKey] = set()


def configured_http_brains() -> list[dict]:
    from app.http_providers import iter_configured_text_brains

    return list(iter_configured_text_brains("fast"))


def call_http(spec: dict, prompt: str, system: str, *, max_tokens: int, timeout_sec: float) -> str:
    from app.brain_config import execute_protocol_call_sync

    answer, _ = execute_protocol_call_sync(
        **{key: spec[key] for key in ("protocol", "base_url", "api_key", "model", "use_proxy")},
        user_text=prompt, system_prompt=system, effort="low", max_tokens=max_tokens, timeout_sec=timeout_sec,
    )
    return answer.strip() if isinstance(answer, str) else ""


def configured_cli_brain() -> dict | None:
    from app.brain_config import _find_codex_cmd, get_brain_config, inspect_codex_auth_status

    if not inspect_codex_auth_status().get("logged_in") or not (command := _find_codex_cmd()):
        return None
    target = (get_brain_config().get("routing_slots", {}).get("fast", {}).get("primary") or {})
    model = target.get("model") if target.get("provider_id") == "codex" else None
    return {"provider_id": "codex", "command": command, "model": model or ""}


def call_cli(spec: dict, prompt: str, system: str, *, max_tokens: int, timeout_sec: float) -> str:
    from app.context_ledger import estimate_tokens

    # Use the account without inheriting project instructions or changing CLI configuration.
    base = private_style_dir()
    base.mkdir(parents=True, exist_ok=True)
    cli_system = (
        system + f"\nUse at most {max_tokens} output tokens. Read only the supplied input. "
        "Do not use any tools, access files, or perform actions."
    )
    with tempfile.TemporaryDirectory(prefix="text-", dir=base) as isolated:
        command = [
            *spec["command"], "-c", 'approval_policy="never"', "-c", 'personality="none"',
            "-c", "project_doc_max_bytes=0", "-c", 'model_reasoning_effort="low"',
            "-c", f"developer_instructions={json.dumps(cli_system, ensure_ascii=False)}",
            "exec", "--json", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "-C", isolated,
        ]
        if spec["model"]:
            command.extend(("-m", spec["model"]))
        result = proc.run(
            [*command, "-"], input=prompt, cwd=isolated, env=build_sanitized_agent_env(),
            capture_output=True, check=True, encoding="utf-8", errors="replace", timeout=timeout_sec,
        )
    answer = ""
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "agent_message":
            answer = item.get("text", "").strip()
    return answer if estimate_tokens(answer) <= max_tokens else ""


def configured_text_brains(timeout_sec: float) -> list[dict]:
    brains = configured_http_brains()
    if timeout_sec >= CLI_MIN_BUDGET and (cli := configured_cli_brain()):
        brains.append(cli)
    return brains


def _attempt(
    spec: dict, key: BrainKey, prompt: str, system: str, *, max_tokens: int,
    deadline: float, timeout_sec: float, min_budget_window: float,
) -> tuple[str, float, bool] | None:
    with _ACTIVE_LOCK:
        if key in _ACTIVE:
            return None
        _ACTIVE.add(key)
    future = Future()
    call = call_cli if "command" in spec else call_http
    started = time.monotonic()
    expires = min(deadline, started + timeout_sec)
    short_window = deadline < started + timeout_sec and expires - started < min_budget_window

    def work() -> None:
        answer = ""
        timed_out = False
        try:
            remaining = expires - time.monotonic()
            if remaining > 0:
                answer = call(spec, prompt, system, max_tokens=max_tokens, timeout_sec=remaining)
            else:
                timed_out = True
        except (TimeoutError, TimeoutExpired):
            timed_out = True
        except URLError as exc:
            timed_out = isinstance(exc.reason, TimeoutError)
        except Exception:
            pass
        finally:
            finished = time.monotonic()
            with _ACTIVE_LOCK:
                _ACTIVE.discard(key)
            future.set_result((answer, finished, timed_out))

    # HTTP connection/read timeouts can be applied independently across retries.
    # Bound the caller's wait and suppress duplicate work while the request winds down.
    try:
        Thread(target=work, daemon=True, name="style-text-call").start()
    except RuntimeError:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(key)
        return "", 0.0, True
    try:
        answer, finished, timed_out = future.result(timeout=max(0.0, expires - time.monotonic()))
        if finished < expires or (finished == expires and answer):
            return answer, max(0.0, finished - started), not (short_window and timed_out)
    except TimeoutError:
        pass
    return "", max(0.0, expires - started), not short_window


def call_configured_text_with_source(
    prompt: str, system: str, *, max_tokens: int, timeout_sec: float,
    candidates: Sequence[dict] | None = None, prefer: Callable[[dict], bool] | None = None,
    data_dir: Path | None = None, generation_tokens: int = 0, first_attempt_share: float = 0.0,
) -> tuple[str, dict | None]:
    """Return the text and its actual source after up to two eligible attempts."""
    deadline = time.monotonic() + timeout_sec
    if timeout_sec <= 0:
        return "", None
    uses_config = candidates is None
    if candidates is None:
        candidates = configured_text_brains(timeout_sec)
    health = load_brain_health(data_dir)
    now = time.time()
    generation_timeout = generation_tokens / GENERATION_TOKENS_PER_SECOND + 0.5
    first_attempt_share = min(1.0, max(0.0, first_attempt_share))
    ranked = []
    seen = set()
    for spec in candidates:
        if "command" in spec and timeout_sec < CLI_MIN_BUDGET:
            continue
        key = brain_key(spec)
        if key in seen:
            continue
        seen.add(key)
        record = health.get(brain_id(key))
        if record and (record.open_until > now or record.ewma_sec > timeout_sec * 1.5):
            continue
        latency = record.ewma_sec if record else UNKNOWN_LATENCY
        attempt_timeout = max(1.2, 2 * record.ewma_sec) if record else 1.5
        preferred = prefer is None or prefer(spec)
        min_budget_window = max(MIN_BUDGET_WINDOW, latency) if record else MIN_BUDGET_WINDOW
        ranked.append((not preferred, latency, spec, key, max(attempt_timeout, generation_timeout), min_budget_window))

    if uses_config and not ranked:
        from app.style.brain_probe import request_background_probe

        request_background_probe(data_dir)
        return "", None

    ranked.sort(key=lambda item: item[:2])
    attempts = 0
    for index, (_, _, spec, key, attempt_timeout, min_budget_window) in enumerate(ranked):
        started = time.monotonic()
        remaining = deadline - started
        if attempts == 2 or remaining <= 0:
            break
        attempt_deadline = deadline
        if attempts == 0 and first_attempt_share:
            first_window = remaining * first_attempt_share
            attempt_timeout = max(attempt_timeout, first_window)
            if index + 1 < len(ranked):
                # Keep time for the fallback even when the generation estimate could use the full budget.
                attempt_deadline = min(deadline, started + max(first_window, remaining - MIN_BUDGET_WINDOW))
        result = _attempt(
            spec, key, prompt, system, max_tokens=max_tokens, deadline=attempt_deadline,
            timeout_sec=attempt_timeout, min_budget_window=min_budget_window,
        )
        if result is None:
            continue
        attempts += 1
        answer, elapsed, record_health = result
        answer = answer.strip() if isinstance(answer, str) else ""
        if record_health:
            record_brain_result(key, elapsed, success=bool(answer), data_dir=data_dir)
        if answer and time.monotonic() <= deadline:
            return answer, spec
    return "", None


def call_configured_text(
    prompt: str, system: str, *, max_tokens: int, timeout_sec: float, data_dir: Path | None = None,
    generation_tokens: int = 0, first_attempt_share: float = 0.0,
) -> str:
    answer, _ = call_configured_text_with_source(
        prompt, system, max_tokens=max_tokens, timeout_sec=timeout_sec, data_dir=data_dir,
        generation_tokens=generation_tokens, first_attempt_share=first_attempt_share,
    )
    return answer
