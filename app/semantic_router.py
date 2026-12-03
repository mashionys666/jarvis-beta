"""Contextual turn classification for the desktop and mobile orchestrator."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from app import brain_config, router
from app.session_ctl import _is_test_runtime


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
_SYSTEM = """Classify the latest utterance. Return only JSON like
{"action":"route","slot":"fast","target_mode":null,"effort":null,"persistent_lock":false}.
continue_prev: approval, nudge or refinement of the preceding proposal. query_status: current model/power.
Questions about switches, timeouts or bugs are route/fast. switch_model: explicit imperative only,
target gpt/gemini/claude/sonnet/domestic/orchestra/custom:<id>. Lock only for an ongoing channel change.
effort: low/medium/high/xhigh when requested. restore_auto: return to default. reset_topic: start fresh.
route slots: fast for chat, Q&A, reminders and ledger; research for summaries, emails and translations;
research_deep for extensive research plus slides/reports; workload for actual coding, scripts or debugging;
apex for adversarial review, rebuttal or explicit flagship."""


def _heuristic(utterance: str, previous: object, has_attachments: bool) -> SemanticIntent:
    if router.is_model_status_query(utterance):
        return SemanticIntent("query_status", "fast")
    if router.is_routing_meta_question(utterance):
        return SemanticIntent("route", "fast")
    reset, remainder = router.parse_new_topic_intent(utterance)
    cap, deep = router._classify_intent(remainder if reset else utterance, has_attachments)
    slot = "research_deep" if cap == "research" and deep else cap
    if slot == "orchestra":
        slot = "research_deep"
    if reset:
        return SemanticIntent("reset_topic", slot)
    target, effort = router.parse_standalone_switch(utterance)
    persistent = target is not None
    if not target:
        target, persistent, wants_high = router.extract_switch_intent(utterance)
        effort = router.extract_explicit_effort(utterance)
        if wants_high and effort is None:
            effort = "high"
    if target == "auto":
        return SemanticIntent("restore_auto", slot, persistent_lock=True)
    if target:
        return SemanticIntent("switch_model", slot, target, effort, persistent)
    if previous and not has_attachments and utterance.strip(" ，,。.!！") and _NOD_RE.fullmatch(utterance):
        last_slot = previous.get("slot") if isinstance(previous, Mapping) else None
        return SemanticIntent("continue_prev", last_slot if last_slot in _SLOTS else "fast")
    return SemanticIntent("route", slot, effort=effort)


def _candidate_providers() -> Iterator[dict]:
    yield dict(protocol="openai", provider_id="domestic", use_proxy="direct",
               base_url=os.getenv("DOMESTIC_API_BASE") or os.getenv("DOMESTIC_BASE_URL") or "https://api.deepseek.com/v1",
               api_key=os.getenv("DOMESTIC_API_KEY"), model=os.getenv("DOMESTIC_MODEL") or "deepseek-chat")
    for provider in brain_config.get_brain_config().get("custom_providers", []):
        if provider.get("enabled", True) and provider.get("protocol", "openai") == "openai":
            yield dict(provider, provider_id="custom:" + provider["id"], model=provider.get("default_model"))
    yield dict(protocol="openai", provider_id="watergate_openai", use_proxy="auto",
               base_url=os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1",
               api_key=os.getenv("OPENAI_API_KEY"), model="gpt-4o-mini")
    yield dict(protocol="openai", provider_id="watergate_gemini", use_proxy="auto",
               base_url="https://generativelanguage.googleapis.com/v1beta/openai",
               api_key=os.getenv("GEMINI_API_KEY"), model="gemini-2.5-flash")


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
        return SemanticIntent(action, slot, persistent_lock=True, via="llm")
    if action == "continue_prev" and not previous:
        action = "route"
    return SemanticIntent(action, slot, target if action == "switch_model" else None,
                          effort if action in ("route", "switch_model") else None,
                          action == "switch_model" and persistent, "llm")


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
            payload["temperature"] = 0
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
            openers = brain_config.build_smart_openers(url, provider.get("use_proxy", "auto"))
        except (OSError, TypeError, ValueError):
            continue
        for opener in openers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                raw = _post_json(req, opener, remaining)
                return _decode(brain_config.parse_protocol_response(proto, raw), context["last_route_summary"])
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
                continue
    return None


def classify_turn_intent(
    utterance: str, *, current_mode: str = "auto", last_route_summary=None, recent_dialogue=None,
    has_attachments: bool = False, allow_network_in_test: bool = False,
) -> SemanticIntent:
    deadline = time.monotonic() + _DEADLINE_SECONDS
    clean = router._strip_system_wrapper(utterance)
    fallback = _heuristic(clean, last_route_summary, has_attachments)
    if _is_test_runtime() and not allow_network_in_test:
        return fallback
    if (not clean or clean.startswith("/") or fallback.action in ("continue_prev", "query_status")
            or router.is_routing_meta_question(clean)):
        return fallback
    # A DNS lookup or a trickling response may exceed urllib's per-operation timeout.
    # Bound caller latency and the number of background requests independently.
    dialogue = "\n".join(f"U: {user[:160]}\nA: {assistant[:200]}" for user, assistant in (recent_dialogue or [])[-2:])
    context = dict(current_mode=current_mode, last_route_summary=last_route_summary,
                   recent_dialogue=dialogue, has_attachments=has_attachments, utterance=clean)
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
        return result[0]
    return fallback
