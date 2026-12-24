"""Contextual turn classification for the desktop and mobile orchestrator."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from app import brain_config, config, router
from app.channel_selection import parse_channel_switch, UnavailableSelection
from app.http_providers import _parse_responses_sse_or_json, iter_configured_text_brains
from app.context_ledger import _is_test_runtime
from core.addressing import strip_address_prefix
from core.triage_guard import TriageEnvelope, prepare_triage_envelope, redact_secrets


@dataclass(frozen=True)
class SemanticIntent:
    action: str
    slot: str
    target_mode: str | None = None
    effort: str | None = None
    persistent_lock: bool = False
    via: str = "heuristic"


_SLOTS = ("fast", "research", "research_deep", "workload", "apex")
_ACTIONS = ("continue_prev", "route", "switch_model", "restore_auto", "reset_topic", "query_status")
_DEADLINE_SECONDS = 2.2
_WORKERS = threading.BoundedSemaphore(4)
_NOD_RE = re.compile(
    r"(?:嗯+|好(?:的|啊|呀|吧|嘞)?|行|可以|对|没问题|就这样|那就|照这个|"
    r"继续(?:吧|做|说)?|做吧|搞吧|弄吧|安排|点头|开始吧|执行吧|照办|按你说的(?:来|做)?|就这么办|"
    r"okay|ok|yes|sure|go ahead|do it|proceed|continue|please|sounds good|"
    r"[\s,，.。!！、])+",
    re.IGNORECASE,
)
_LIGHTWEIGHT_RE = re.compile(r"轻量|极速|低档|低配|\b(?:lightweight|fast|low)\b", re.IGNORECASE)
_EXPLICIT_AUTO_RE = re.compile(
    r"^(?:请|麻烦|帮我|先|please\s+)*"
    r"(?:(?:切换?(?:到|成|回)?|换(?:到|成|回)?|改(?:回|用|成)|恢复|设为|开启|用|保持|就用)\s*"
    r"(?:轻量|极速|低档|低配|自动调度|默认路由)(?:模式|模型|档位?|通道)?|"
    r"(?:switch\s+(?:back\s+)?to|use|enable|keep)\s+(?:the\s+)?"
    r"(?:lightweight|fast|low|automatic|default)\s+(?:mode|model|routing)|"
    r"(?:按|照)平时那样省着点用)|"
    r"(?:后面|接下来|之后)[^。.!?\n]{0,18}(?:普通闲聊|日常聊天)[^。.!?\n]{0,24}(?:按平时那样|省着点用)",
    re.IGNORECASE,
)
_NEGATED_SWITCH_RE = re.compile(
    r"(?:不要|别|不必|无需|不用|暂不|不想|不)\s*(?:切|换|用|改|恢复|锁定)|"
    r"\b(?:don't|do not|never|no need to)\s+(?:switch|use|set|restore|revert)\b",
    re.IGNORECASE,
)
_SYSTEM = """Classify the latest utterance. Return only JSON like
{"action":"route","slot":"fast","target_mode":null,"effort":null,"persistent_lock":false}.
continue_prev: ANY follow-up, answer to the assistant's question, game/chat continuation, approval, nudge or refinement within the SAME ongoing topic MUST be continue_prev so the model never jumps mid-topic.
query_status: current model/power. Questions about switches, timeouts or bugs are route/fast.
switch_model: explicit imperative only, target gpt/gemini/claude/sonnet/domestic/orchestra/custom:<id>; Lock only for an ongoing channel change.
restore_auto: return to default/auto or lightweight chat mode (set effort="low" when user asks for lightweight/fast/low model).
effort: low/medium/high/xhigh when requested. reset_topic: start fresh.
route slots (ONLY on a brand-new topic or clear jump to heavy deliverables): fast for chat, Q&A, quick game/web lookups, reminders and ledger; research for structured summaries, emails and translations; research_deep for multi-file research plus slides/reports; workload for actual coding, scripts or debugging; apex for adversarial review, rebuttal or explicit flagship."""


def _mode_cue(header: str, *, require_selection=False) -> tuple[str | None, bool, str | None]:
    if not header or _NEGATED_SWITCH_RE.search(header) or router.is_routing_meta_question(header):
        return None, False, None
    parts = router.switch_clauses(header)
    lead = parts[0].strip()
    if lead.endswith(("?", "？")):
        return None, False, None
    try:
        target, effort, _ = parse_channel_switch(lead)
    except UnavailableSelection:
        if require_selection:
            raise
        return None, False, None
    if not target:
        target, effort = router.parse_standalone_switch(header)
    if target is not None:
        if target == "auto" and _LIGHTWEIGHT_RE.search(header):
            effort = "low"
        if target != "auto" and any(p.strip() for p in parts[1:]):
            # "Use X, do Y" names the worker for Y. Keep the previous selection
            # for the next turn unless the owner also asked to switch.
            command = strip_address_prefix(lead)
            command = re.sub(router._EN_LEAD, "", command, count=1, flags=re.IGNORECASE)
            command = re.sub(router._SWITCH_LEAD, "", command, count=1)
            return target, bool(re.match(router._PERSISTENT_SWITCH_VERB_PREFIX, command, re.IGNORECASE)), effort
        return target, True, effort
    target, persistent, wants_high = router.extract_switch_intent(header)
    effort = router.extract_explicit_effort(header)
    if target == "auto" or (target is None and _EXPLICIT_AUTO_RE.match(strip_address_prefix(header))):
        return "auto", True, "low" if _LIGHTWEIGHT_RE.search(header) else None
    return target, persistent, effort or ("high" if wants_high else None)


def enforce_control_permissions(intent: SemanticIntent, header: str) -> SemanticIntent:
    """Authorize a session mutation against the leading user instruction."""
    if intent.action == "reset_topic":
        if router.parse_new_topic_intent(header)[0]:
            return intent
    elif intent.action in ("switch_model", "restore_auto"):
        target, persistent, effort = _mode_cue(header)
        if intent.action == "restore_auto":
            if target == "auto" and (intent.effort != "low" or effort == "low"):
                return intent
        elif (target and target == intent.target_mode and (not intent.persistent_lock or persistent)
              and (not intent.effort or intent.effort == effort)):
            return intent
    elif not intent.persistent_lock:
        return intent
    return SemanticIntent("route", intent.slot, via=intent.via)


def enforce_triage_permissions(intent: SemanticIntent, env: TriageEnvelope) -> SemanticIntent:
    return enforce_control_permissions(intent, env.trusted_header)


def select_authorized_session_control(
    header: str, *candidates: dict[str, str | None] | None,
) -> dict[str, str | None] | None:
    for candidate in candidates:
        if not candidate:
            continue
        operation = candidate.get("action")
        mode = candidate.get("mode")
        if operation == "reset_topic":
            action = "reset_topic"
        elif operation == "set_mode" and isinstance(mode, str) and mode:
            action = "restore_auto" if mode == "auto" else "switch_model"
        else:
            continue
        proposed = SemanticIntent(action, "fast", mode, candidate.get("effort"), persistent_lock=True)
        if enforce_control_permissions(proposed, header).action == action:
            return candidate
    return None


def _heuristic(
    utterance: str, previous: object, has_attachments: bool, *, trusted_header: str | None = None, daily=False,
) -> SemanticIntent:
    header = utterance if trusted_header is None else trusted_header
    if router.is_model_status_query(header):
        return SemanticIntent("query_status", "fast")
    if router.is_routing_meta_question(header):
        return SemanticIntent("route", "fast", via="daily" if daily else "heuristic")
    reset, remainder = router.parse_new_topic_intent(header)
    # Live conversation starts on the user's configured brain. Only the brain
    # can request more capability before acting. Do not score its input vocabulary.
    cap, deep = ("fast", False) if daily else router._classify_intent(
        (remainder or utterance) if reset else utterance, has_attachments)
    slot = "research_deep" if cap == "research" and deep else cap
    if slot == "orchestra":
        slot = "research_deep"
    if reset:
        return SemanticIntent("reset_topic", slot)
    target, persistent, effort = _mode_cue(header, require_selection=daily)
    if target == "auto":
        return SemanticIntent("restore_auto", "fast", effort=effort, persistent_lock=True)
    if target:
        return SemanticIntent("switch_model", slot, target, effort, persistent)
    if daily:
        return SemanticIntent("route", "fast", via="daily")
    if previous and not has_attachments and utterance.strip(" ，,。.!！") and _NOD_RE.fullmatch(utterance):
        last_slot = previous.get("slot") if isinstance(previous, Mapping) else None
        return SemanticIntent("continue_prev", last_slot if last_slot in _SLOTS else "fast")
    return SemanticIntent("route", slot, effort=effort)


def _candidate_providers() -> Iterator[dict]:
    config.reload_settings_if_changed()
    yield from iter_configured_text_brains("fast")


def _post_json(request, opener, timeout) -> dict:
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read(65536))


def _decode(result: str, previous: object) -> SemanticIntent:
    obj = json.loads(result.strip().removeprefix("```json").removesuffix("```").strip())
    action = obj.get("action")
    slot = obj.get("slot") or "fast"
    if action not in _ACTIONS or slot not in _SLOTS:
        raise ValueError("invalid classification")
    target, effort = obj.get("target_mode"), obj.get("effort")
    if effort not in (None, "low", "medium", "high", "xhigh"):
        raise ValueError("invalid effort")
    if action == "switch_model" and target not in ("gpt", "gemini", "claude", "sonnet", "domestic", "orchestra"):
        if not isinstance(target, str) or not target.startswith("custom:") or not brain_config.find_custom_provider(
            target, only_enabled=True
        ):
            raise ValueError("invalid switch target")
    persistent = obj.get("persistent_lock", False)
    if not isinstance(persistent, bool):
        raise ValueError("invalid persistence")
    if action == "restore_auto":
        return SemanticIntent(action, "fast", effort="low" if effort == "low" else None, persistent_lock=True, via="llm")
    if action == "continue_prev" and not previous:
        action = "route"
    return SemanticIntent(action, slot, target if action == "switch_model" else None,
                          effort if action in ("route", "switch_model") else None,
                          persistent, "llm")


def _remote(context: dict, deadline: float) -> SemanticIntent | None:
    user_text = json.dumps(context, ensure_ascii=False)
    for provider in _candidate_providers():
        if time.monotonic() >= deadline:
            break
        if not all(provider.get(key) for key in ("base_url", "api_key", "model")):
            continue
        proto = provider.get("protocol", "openai")
        try:
            url, headers, payload = brain_config.build_protocol_request(
                proto, provider["base_url"], provider["api_key"], provider["model"],
                system_prompt=_SYSTEM, user_text=user_text, max_tokens=72, temperature=0,
            )
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
            openers = brain_config.build_smart_openers(url, provider.get("use_proxy", "auto"))
        except (OSError, TypeError, ValueError):
            continue
        for opener in openers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                if proto == "openai_responses":
                    with opener.open(req, timeout=remaining) as response:
                        headers = getattr(response, "headers", None) or {}
                        raw = _parse_responses_sse_or_json(
                            response.read(65536), content_type=str(headers.get("Content-Type") or ""),
                        )
                else:
                    raw = _post_json(req, opener, remaining)
                return _decode(brain_config.parse_protocol_response(proto, raw), context["last_route_summary"])
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, IndexError):
                continue
    return None


def classify_turn_intent(
    utterance: str, *, current_mode: str = "auto", last_route_summary=None, recent_dialogue=None,
    has_attachments: bool = False, attachments: Sequence[Path] = (), allow_network_in_test: bool = False,
    desktop_turn: bool = False, mobile_turn: bool = False, local_only: bool = False,
) -> SemanticIntent:
    deadline = time.monotonic() + _DEADLINE_SECONDS
    clean = router._strip_system_wrapper(utterance)
    env = prepare_triage_envelope(clean, attachments, thesis_dir=config.THESIS_DIR)
    from app.doc_extract import IMAGE_EXTS

    has_attachments = has_attachments or bool(attachments)
    image_only = bool(attachments) and all(Path(p).suffix.lower() in IMAGE_EXTS for p in attachments)
    local_text = (env.trusted_header or env.sanitized_text) if env.force_local_only else clean
    daily = (desktop_turn or mobile_turn) and not has_attachments
    fallback = _heuristic(local_text, last_route_summary, has_attachments, trusted_header=env.trusted_header, daily=daily)
    if env.force_local_only or daily or local_only or ((desktop_turn or mobile_turn) and image_only):
        return fallback
    if desktop_turn:
        recent_dialogue = None
        slot = last_route_summary.get("slot") if isinstance(last_route_summary, Mapping) else None
        last_route_summary = {"slot": slot} if slot in _SLOTS else None
    if _is_test_runtime() and not allow_network_in_test:
        return fallback
    if (not env.sanitized_text or env.trusted_header.startswith("/")
            or fallback.action in ("continue_prev", "query_status") or router.is_routing_meta_question(env.trusted_header)):
        return fallback
    # A DNS lookup or a trickling response may exceed urllib's per-operation timeout.
    # Bound caller latency and the number of background requests independently.
    dialogue = "\n".join(
        f"U: {redact_secrets(user, max_chars=140)}\nA: {redact_secrets(assistant, max_chars=180)}"
        for user, assistant in (recent_dialogue or [])[-2:]
    )
    summary = {
        name: redact_secrets(value, max_chars=80) for name, value in last_route_summary.items()
        if name in ("slot", "effort", "model") and isinstance(value, str)
    } if isinstance(last_route_summary, Mapping) else None
    context = dict(current_mode=redact_secrets(current_mode, max_chars=80), last_route_summary=summary,
                   recent_dialogue=dialogue, has_attachments=has_attachments, utterance=env.sanitized_text)
    if not _WORKERS.acquire(blocking=False):
        return fallback
    result = []
    done = threading.Event()

    def fetch():
        try:
            result.append(_remote(context, deadline))
        except Exception:
            pass  # Provider discovery, malformed configuration or transport failure.
        finally:
            _WORKERS.release()
            done.set()

    threading.Thread(target=fetch, name="semantic-router", daemon=True).start()
    if done.wait(max(0., deadline - time.monotonic())) and result and result[0]:
        return enforce_triage_permissions(result[0], env)
    return fallback
