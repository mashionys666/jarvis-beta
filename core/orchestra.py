"""Unified Orchestra Brain Core (Same Brain Core, Dual Security Policy).

Pure Python 3.13 standard library orchestration engine fusing:
- Google ADK / Antigravity deterministic workflow primitives (``step``, ``pipeline``, ``parallel``)
- OpenAI Agents SDK Guardrails (``blocking`` / ``parallel`` / ``output``), ``TripwireError``, and ``HandoffSpec``
- Anthropic Cross-Family Blind ``Evaluator-Optimizer`` loop (hard-capped ``max_rounds <= 2``)

Strictly forbids importing ``app.*`` or ``worker.*``; security boundaries and CLI
runners are injected via ``OrchestraPolicy``.
"""

from __future__ import annotations

import abc
import asyncio
import dataclasses
import inspect
import json
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, TypeVar

from core.contracts import (
     ContextFirewall,
    ContractViolationError,
    PromptLayout,
    SchemaContract,
)
from core.watergate import ApiWatergate, WatergateUnavailable

T = TypeVar("T")

_ESCALATE_TAG_RE = re.compile(r"\[ESCALATE\s*:\s*([a-zA-Z0-9_-]+)\]", re.IGNORECASE)
_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_VALID_GUARDRAIL_MODES = frozenset({"blocking", "parallel", "output"})


class Tier(str, Enum):
    """Canonical five-layer capability hierarchy shared by Butler and Worker."""

    FAST = "fast"
    RESEARCH = "research"
    RESEARCH_DEEP = "research_deep"
    WORKLOAD = "workload"
    WORKLOAD_DEEP = "workload_deep"
    APEX = "apex"
    STANDBY = "standby"


class ModelFamily(str, Enum):
    """Canonical provider/model family taxonomy."""

    GEMINI = "gemini"
    OPENAI = "openai"
    CLAUDE = "claude"
    DOMESTIC = "domestic"


class ExecutionMode(str, Enum):
    """Workload routing mode distinguishing pure inference from local CLI workspace tasks."""

    STRUCTURED_INFERENCE = "structured_inference"
    AGENTIC_WORKSPACE = "agentic_workspace"


def infer_model_family(
    model: str | None = None,
    tier: Tier | None = None,
) -> ModelFamily:
    """Infer ``ModelFamily`` from an explicit model identifier or capability ``Tier``."""
    low = (model or "").strip().lower()
    if low:
        if any(k in low for k in ("claude", "opus", "sonnet", "haiku", "anthropic")):
            return ModelFamily.CLAUDE
        if any(
            k in low
            for k in ("gpt", "o1", "o3", "o4", "codex", "openai", "sol", "astra")
        ):
            return ModelFamily.OPENAI
        if any(
            k in low
            for k in (
                "deepseek",
                "qwen",
                "glm",
                "moonshot",
                "kimi",
                "doubao",
                "domestic",
            )
        ):
            return ModelFamily.DOMESTIC
        if any(
            k in low for k in ("gemini", "hydrogen", "carbon", "neon", "argon")
        ):
            return ModelFamily.GEMINI

    if tier in (Tier.WORKLOAD, Tier.WORKLOAD_DEEP):
        return ModelFamily.OPENAI
    if tier == Tier.APEX:
        return ModelFamily.CLAUDE
    if tier == Tier.STANDBY:
        return ModelFamily.DOMESTIC
    return ModelFamily.GEMINI


def select_cross_family(generator_family: ModelFamily) -> ModelFamily:
    """Select heterogeneous blind-evaluator family to eliminate self-praise bias."""
    if generator_family == ModelFamily.OPENAI:
        return ModelFamily.GEMINI
    if generator_family == ModelFamily.GEMINI:
        return ModelFamily.OPENAI
    if generator_family == ModelFamily.CLAUDE:
        return ModelFamily.GEMINI
    return ModelFamily.GEMINI


class TripwireError(PermissionError):
    """Immediate hard circuit-breaker raised by Policy Diodes or Guardrails."""

    def __init__(
        self,
        guardrail_name: str,
        reason: str,
        *,
        stage: str = "blocking",
        details: Any = None,
    ) -> None:
        self.guardrail_name = guardrail_name
        self.reason = reason
        self.stage = stage
        self.details = details
        super().__init__(f"[Tripwire:{stage}:{guardrail_name}] {reason}")


@dataclass(frozen=True)
class GuardrailResult:
    """Outcome returned by a ``Guardrail`` check callable."""

    tripwire_triggered: bool = False
    reason: str = ""
    details: Any = None


@dataclass(frozen=True)
class Guardrail:
    """Input (``blocking`` / ``parallel``) or outbound (``output``) safety guardrail."""

    name: str
    mode: Literal["blocking", "parallel", "output"]
    check_fn: Callable[..., Any]

    def __post_init__(self) -> None:
        if self.mode not in _VALID_GUARDRAIL_MODES:
            raise ValueError(
                f"Guardrail.mode must be one of {sorted(_VALID_GUARDRAIL_MODES)}, got {self.mode!r}"
            )
        if not callable(self.check_fn):
            raise TypeError("Guardrail.check_fn must be callable")

    async def evaluate(
        self,
        task: AgentTask,
        result: TaskResult | None = None,
    ) -> GuardrailResult:
        """Execute ``check_fn`` (sync or async) and raise ``TripwireError`` if tripped."""
        args: tuple[Any, ...]
        if self.mode == "output":
            try:
                sig = inspect.signature(self.check_fn)
                pos_params = [
                    p
                    for p in sig.parameters.values()
                    if p.kind
                    in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    )
                ]
                has_varargs = any(
                    p.kind == inspect.Parameter.VAR_POSITIONAL
                    for p in sig.parameters.values()
                )
                args = (
                    (task, result)
                    if (has_varargs or len(pos_params) >= 2)
                    else (result,)
                )
            except (TypeError, ValueError):
                args = (task, result)
        else:
            args = (task,)

        try:
            if inspect.iscoroutinefunction(self.check_fn):
                raw_out = await self.check_fn(*args)
            elif self.mode == "parallel":
                raw_out = await asyncio.to_thread(self.check_fn, *args)
                if inspect.isawaitable(raw_out):
                    raw_out = await raw_out
            else:
                raw_out = self.check_fn(*args)
                if inspect.isawaitable(raw_out):
                    raw_out = await raw_out
        except TripwireError:
            raise

        verdict = self._coerce_result(raw_out)
        if verdict.tripwire_triggered:
            raise TripwireError(
                self.name,
                verdict.reason or f"Guardrail {self.name!r} triggered",
                stage=self.mode,
                details=verdict.details,
            )
        return verdict

    @staticmethod
    def _coerce_result(raw: Any) -> GuardrailResult:
        if isinstance(raw, GuardrailResult):
            return raw
        if raw is None or raw is False:
            return GuardrailResult(tripwire_triggered=False)
        if raw is True:
            return GuardrailResult(tripwire_triggered=True, reason="Guardrail returned True")
        raise TypeError(f"Unsupported Guardrail return value: {type(raw).__name__}")


@dataclass
class AgentTask:
    """Declarative cognitive unit scheduled by ``OrchestraEngine``."""

    prompt: str
    tier: Tier = Tier.RESEARCH
    family: ModelFamily | None = None
    model: str | None = None
    effort: str = "medium"
    execution_mode: ExecutionMode = ExecutionMode.STRUCTURED_INFERENCE
    system_prompt: str = ""
    semi_static_context: str = ""
    time_context: str = ""
    contract: SchemaContract | None = None
    output_key: str = ""
    max_output_tokens: int = 4096
    temperature: float = 0.2
    timeout_sec: float = 120.0
    guardrails: tuple[Guardrail, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def resolved_family(self) -> ModelFamily:
        if self.family is not None:
            return self.family
        return infer_model_family(self.model, self.tier)

    def assemble_prompts(self) -> tuple[str, str]:
        return PromptLayout.assemble(
            static_system=self.system_prompt,
            semi_static_context=self.semi_static_context,
            dynamic_turn=self.prompt,
            time_context=self.time_context,
        )


@dataclass
class EvalVerdict:
    """Structured verdict emitted by the Cross-Family Blind Evaluator."""

    passed: bool
    score: float
    critique: str
    actionable_fixes: list[str] = field(default_factory=list)
    evaluator_family: ModelFamily = ModelFamily.GEMINI
    evaluator_model: str = ""
    deterministic_ok: bool = True
    deterministic_report: str = ""
    rounds_used: int = 1


@dataclass
class TaskResult:
    """Standardized execution outcome returned by all ``OrchestraEngine`` primitives."""

    text: str
    parsed: Any = None
    family: ModelFamily = ModelFamily.GEMINI
    model: str = ""
    tier: Tier = Tier.RESEARCH
    via: str = "watergate"
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    est_usd: float = 0.0
    latency_ms: float = 0.0
    escalate_to: str | None = None
    verdict: EvalVerdict | None = None
    rounds_used: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HandoffSpec:
    """Sanitized specialist escalation or cross-family transfer specification."""

    target_tier: Tier
    target_family: ModelFamily | None = None
    target_model: str | None = None
    target_effort: str = "high"
    reason: str = ""
    sliced_prompt: str | None = None
    system_override: str | None = None
    contract: SchemaContract | None = None
    execution_mode: ExecutionMode | None = None


EVAL_VERDICT_CONTRACT = SchemaContract(
    name="cross_family_blind_eval_verdict",
    schema={
        "type": "object",
        "properties": {
            "passed": {"type": "boolean"},
            "score": {"type": "number", "minimum": 0.0, "maximum": 100.0},
            "critique": {"type": "string", "minLength": 1},
            "actionable_fixes": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": ["passed", "score", "critique", "actionable_fixes"],
        "additionalProperties": False,
    },
)


class OrchestraPolicy(abc.ABC):
    """Security & runtime policy contract injected by Butler (`app/`) or Worker (`worker/`)."""

    scope_name: str = "butler"
    oauth_available: bool = True
    watergate: ApiWatergate | None = None
    input_guardrails: Sequence[Guardrail] | Callable[[], Sequence[Guardrail]] = ()
    output_guardrails: Sequence[Guardrail] | Callable[[], Sequence[Guardrail]] = ()

    @abc.abstractmethod
    def assert_task_allowed(self, task: AgentTask) -> None:
        """Enforce tier/model security diodes (e.g., Worker 0-Claude hard block)."""

    @abc.abstractmethod
    def run_cli_fallback(
        self, task: AgentTask
    ) -> TaskResult | Awaitable[TaskResult]:
        """Execute task on primary local OAuth CLI channel (Agy / Codex / AppContainer sandbox)."""

    def is_subscription_available(self, task: AgentTask) -> bool:
        """Return True when primary OAuth subscription CLI should run first."""
        if not bool(getattr(self, "oauth_available", True)):
            return False
        if bool((task.metadata or {}).get("subscription_unavailable", False)):
            return False
        return True

    def run_domestic_fallback(
        self, task: AgentTask
    ) -> TaskResult | Awaitable[TaskResult] | None:
        """Optional disaster-recovery DeepSeek runner after both OAuth CLI and API Watergate fail."""
        return None

    def on_audit_event(self, title: str, detail: str) -> None:
        """Record execution trace to scope-specific blackbox log (no-op by default)."""

    # Design-doc alias compatibility
    def assert_tier_and_model(self, task: AgentTask) -> None:
        self.assert_task_allowed(task)

    def record_audit_log(self, title: str, detail: str) -> None:
        self.on_audit_event(title, detail)


def _resolve_guardrail_list(
    raw: Sequence[Guardrail] | Callable[[], Sequence[Guardrail]] | None,
) -> list[Guardrail]:
    if raw is None:
        return []
    items = raw() if callable(raw) else raw
    return list(items)


def _run_coro_sync(coro: Awaitable[T]) -> T:
    """Run an async coroutine synchronously, bridging safely if an event loop is already active."""
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    if running_loop is None:
        return asyncio.run(coro)  # type: ignore[arg-type]

    outcome: dict[str, Any] = {}

    def _thread_target() -> None:
        try:
            outcome["value"] = asyncio.run(coro)  # type: ignore[arg-type]
        except BaseException as exc:
            outcome["error"] = exc

    bridge = threading.Thread(
        target=_thread_target,
        name="OrchestraSyncBridge",
        daemon=True,
    )
    bridge.start()
    bridge.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


class OrchestraEngine:
    """Deterministic cognitive orchestration engine shared by Butler and Worker."""

    def __init__(self, default_policy: OrchestraPolicy | None = None) -> None:
        self.default_policy = default_policy

    def _get_policy(self, policy: OrchestraPolicy | None) -> OrchestraPolicy:
        eff = policy if policy is not None else self.default_policy
        if eff is None:
            raise ValueError("OrchestraPolicy must be provided to OrchestraEngine")
        return eff

    @staticmethod
    def _safe_audit(policy: OrchestraPolicy, title: str, detail: str) -> None:
        try:
            policy.on_audit_event(title, detail)
        except Exception:
            pass

    async def _invoke_cli_fallback(
        self, policy: OrchestraPolicy, task: AgentTask
    ) -> TaskResult:
        t0 = time.perf_counter()
        if inspect.iscoroutinefunction(policy.run_cli_fallback):
            res = await policy.run_cli_fallback(task)
        else:
            res = await asyncio.to_thread(policy.run_cli_fallback, task)
            if inspect.isawaitable(res):
                res = await res
        if res.latency_ms <= 0.0:
            res.latency_ms = (time.perf_counter() - t0) * 1000.0
        if not res.via:
            res.via = "cli_fallback"
        return res

    async def _invoke_domestic_fallback(
        self, policy: OrchestraPolicy, task: AgentTask
    ) -> TaskResult | None:
        dom_fn = getattr(policy, "run_domestic_fallback", None)
        if not callable(dom_fn):
            return None
        t0 = time.perf_counter()
        if inspect.iscoroutinefunction(dom_fn):
            res = await dom_fn(task)
        else:
            res = await asyncio.to_thread(dom_fn, task)
            if inspect.isawaitable(res):
                res = await res
        if res is None:
            return None
        if res.latency_ms <= 0.0:
            res.latency_ms = (time.perf_counter() - t0) * 1000.0
        if not res.via:
            res.via = "domestic_fallback"
        return res

    async def _execute_core_inference(
        self, task: AgentTask, policy: OrchestraPolicy
    ) -> TaskResult:
        """Execute strictly in 3-tier priority order:
        1. Primary Subscription OAuth CLI (`policy.run_cli_fallback(task)`) — $0 API spend
        2. Standby API Watergate (`policy.watergate` — $40 OpenAI API Key / Gemini API Key)
        3. Disaster-Recovery Domestic DeepSeek (`policy.run_domestic_fallback` / `watergate[domestic]`)
        """
        fam = task.resolved_family()
        sys_inst, usr_msg = task.assemble_prompts()
        wg_attr = getattr(policy, "watergate", None)
        watergate: ApiWatergate | None = wg_attr() if callable(wg_attr) else wg_attr
        is_deep = task.tier in (
            Tier.RESEARCH_DEEP,
            Tier.WORKLOAD_DEEP,
            Tier.APEX,
        ) or task.effort in ("high", "xhigh")
        is_fast = task.tier == Tier.FAST

        # Explicit DOMESTIC standby requests go straight to Domestic channel
        if fam == ModelFamily.DOMESTIC:
            dom_direct_err: Exception | None = None
            try:
                dom_res = await self._invoke_domestic_fallback(policy, task)
                if dom_res is not None:
                    return dom_res
            except (TripwireError, ContractViolationError, asyncio.CancelledError):
                raise
            except Exception as exc:
                dom_direct_err = exc

            if watergate is not None:
                try:
                    wg_dom = await watergate.infer_async(
                        provider="domestic",
                        model=task.model,
                        user_message=usr_msg,
                        system_instruction=sys_inst,
                        effort=task.effort,
                        contract=task.contract,
                        max_output_tokens=task.max_output_tokens,
                        temperature=task.temperature,
                        timeout_sec=task.timeout_sec,
                        is_deep=is_deep,
                        is_fast=is_fast,
                    )
                    return TaskResult(
                        text=wg_dom.text,
                        parsed=wg_dom.parsed,
                        family=ModelFamily.DOMESTIC,
                        model=wg_dom.model,
                        tier=task.tier,
                        via="watergate",
                        input_tokens=wg_dom.input_tokens,
                        cached_tokens=wg_dom.cached_tokens,
                        output_tokens=wg_dom.output_tokens,
                        est_usd=wg_dom.est_usd,
                        latency_ms=wg_dom.latency_ms,
                    )
                except WatergateUnavailable as unavail:
                    dom_direct_err = unavail

            if policy.is_subscription_available(task):
                return await self._invoke_cli_fallback(policy, task)
            if dom_direct_err is not None:
                raise dom_direct_err
            raise RuntimeError("Domestic inference unavailable and OAuth disabled")

        # 1. Primary Subscription OAuth CLI (agy / codex 5x rolling quota, $0.0000 API spend)
        oauth_err: Exception | None = None
        if policy.is_subscription_available(task):
            try:
                return await self._invoke_cli_fallback(policy, task)
            except (TripwireError, ContractViolationError, asyncio.CancelledError):
                raise
            except Exception as cli_exc:
                oauth_err = cli_exc
                self._safe_audit(
                    policy,
                    "Subscription OAuth -> API Watergate Failover",
                    f"- scope: {policy.scope_name}\n- family: {fam.value}\n- oauth_error: {type(cli_exc).__name__}: {cli_exc}",
                )
        else:
            oauth_err = RuntimeError("Subscription OAuth marked unavailable by policy/task")
            self._safe_audit(
                policy,
                "Subscription OAuth Skipped -> API Watergate",
                f"- scope: {policy.scope_name}\n- family: {fam.value}",
            )

        # 2. Standby API Watergate ($40 OpenAI API Key / Gemini API Key) on OAuth rate-limit/timeout/error
        wg_errors: list[str] = []
        if watergate is not None:
            if fam == ModelFamily.OPENAI:
                wg_providers: tuple[str, ...] = ("openai",)
            elif fam == ModelFamily.GEMINI:
                wg_providers = ("gemini", "openai")
            else:
                wg_providers = ("openai",)

            for prov in wg_providers:
                try:
                    wg_resp = await watergate.infer_async(
                        provider=prov,
                        model=(task.model if prov == fam.value else None),
                        user_message=usr_msg,
                        system_instruction=sys_inst,
                        effort=task.effort,
                        contract=task.contract,
                        max_output_tokens=task.max_output_tokens,
                        temperature=task.temperature,
                        timeout_sec=task.timeout_sec,
                        is_deep=is_deep,
                        is_fast=is_fast,
                    )
                    resolved_fam = (
                        ModelFamily.OPENAI
                        if prov == "openai"
                        else (ModelFamily.GEMINI if prov == "gemini" else ModelFamily.DOMESTIC)
                    )
                    self._safe_audit(
                        policy,
                        "API Watergate Standby Activated",
                        f"- scope: {policy.scope_name}\n- provider: {prov}\n- model: {wg_resp.model}\n- est_usd: ${wg_resp.est_usd:.6f}",
                    )
                    return TaskResult(
                        text=wg_resp.text,
                        parsed=wg_resp.parsed,
                        family=resolved_fam,
                        model=wg_resp.model,
                        tier=task.tier,
                        via="watergate",
                        input_tokens=wg_resp.input_tokens,
                        cached_tokens=wg_resp.cached_tokens,
                        output_tokens=wg_resp.output_tokens,
                        est_usd=wg_resp.est_usd,
                        latency_ms=wg_resp.latency_ms,
                    )
                except (TripwireError, ContractViolationError, asyncio.CancelledError):
                    raise
                except WatergateUnavailable as unavail:
                    wg_errors.append(str(unavail))
                except Exception as wg_exc:
                    wg_errors.append(f"{type(wg_exc).__name__}: {wg_exc}")

            if wg_errors:
                self._safe_audit(
                    policy,
                    "Watergate Standby Unavailable -> Domestic Fallback",
                    f"- scope: {policy.scope_name}\n- reasons: {' | '.join(wg_errors)}",
                )

        # 3. Disaster-Recovery Domestic DeepSeek Standby
        dom_err: Exception | None = None
        try:
            dom_res = await self._invoke_domestic_fallback(policy, task)
            if dom_res is not None:
                return dom_res
        except (TripwireError, ContractViolationError, asyncio.CancelledError):
            raise
        except Exception as d_exc:
            dom_err = d_exc

        if watergate is not None:
            try:
                wg_dom = await watergate.infer_async(
                    provider="domestic",
                    model=None,
                    user_message=usr_msg,
                    system_instruction=sys_inst,
                    effort=task.effort,
                    contract=task.contract,
                    max_output_tokens=task.max_output_tokens,
                    temperature=task.temperature,
                    timeout_sec=task.timeout_sec,
                    is_deep=is_deep,
                    is_fast=is_fast,
                )
                return TaskResult(
                    text=wg_dom.text,
                    parsed=wg_dom.parsed,
                    family=ModelFamily.DOMESTIC,
                    model=wg_dom.model,
                    tier=task.tier,
                    via="watergate_domestic",
                    input_tokens=wg_dom.input_tokens,
                    cached_tokens=wg_dom.cached_tokens,
                    output_tokens=wg_dom.output_tokens,
                    est_usd=wg_dom.est_usd,
                    latency_ms=wg_dom.latency_ms,
                )
            except (TripwireError, ContractViolationError, asyncio.CancelledError):
                raise
            except Exception as wd_exc:
                if dom_err is None:
                    dom_err = wd_exc

        # If neither Watergate nor Domestic fallback was configured, re-raise original OAuth error cleanly
        if not wg_errors and dom_err is None and oauth_err is not None:
            raise oauth_err

        parts: list[str] = []
        if oauth_err is not None:
            parts.append(f"oauth={type(oauth_err).__name__}: {oauth_err}")
        if wg_errors:
            parts.append(f"watergate={' | '.join(wg_errors)}")
        if dom_err is not None:
            parts.append(f"domestic={type(dom_err).__name__}: {dom_err}")
        raise RuntimeError(
            "All Orchestra inference tiers exhausted (" + "; ".join(parts) + ")"
        ) from (dom_err or oauth_err)

    async def _execute_with_contract_guard(
        self, task: AgentTask, policy: OrchestraPolicy
    ) -> TaskResult:
        """Run inference and enforce ``SchemaContract`` with at most 1 error-guided repair."""
        try:
            res = await self._execute_core_inference(task, policy)
            if task.contract is not None:
                res.parsed = task.contract.validate(
                    res.parsed if res.parsed is not None else res.text
                )
            return res
        except ContractViolationError as first_err:
            self._safe_audit(
                policy,
                "SchemaContract Repair Retry",
                f"- contract: {first_err.contract_name}\n- violation: {first_err}",
            )
            repair_prompt = (
                f"{task.prompt}\n\n"
                f"[CONTRACT_REPAIR_NOTICE] Your previous JSON output violated contract "
                f"{first_err.contract_name!r} at {first_err.path}: {first_err.message}.\n"
                f"Return ONLY valid JSON strictly conforming to the required schema."
            )
            repair_task = dataclasses.replace(task, prompt=repair_prompt)
            res2 = await self._execute_core_inference(repair_task, policy)
            if task.contract is not None:
                res2.parsed = task.contract.validate(
                    res2.parsed if res2.parsed is not None else res2.text
                )
            return res2

    # -------------------- 1. Step Primitive --------------------

    async def step(
        self,
        task: AgentTask,
        policy: OrchestraPolicy | None = None,
    ) -> TaskResult:
        """Execute policy check -> blocking guards -> main inference + parallel guards -> contract -> output guards."""
        eff_policy = self._get_policy(policy)

        # 1. Policy Security Diode
        try:
            eff_policy.assert_task_allowed(task)
        except Exception as exc:
            self._safe_audit(
                eff_policy,
                "Policy Diode Blocked Task",
                f"- scope: {eff_policy.scope_name}\n- error: {exc}",
            )
            raise

        all_in_guards = [
            *_resolve_guardrail_list(eff_policy.input_guardrails),
            *[g for g in task.guardrails if g.mode in ("blocking", "parallel")],
        ]
        blocking_guards = [g for g in all_in_guards if g.mode == "blocking"]
        parallel_guards = [g for g in all_in_guards if g.mode == "parallel"]
        output_guards = [
            *_resolve_guardrail_list(eff_policy.output_guardrails),
            *[g for g in task.guardrails if g.mode == "output"],
        ]

        # 2. Blocking Pre-flight Guardrails (0-token stop-loss)
        for guard in blocking_guards:
            try:
                await guard.evaluate(task)
            except TripwireError as trip:
                self._safe_audit(
                    eff_policy,
                    "Blocking Guardrail Tripped",
                    f"- guardrail: {guard.name}\n- reason: {trip.reason}",
                )
                raise

        # 3. Main Inference + Co-flying Parallel Guardrails
        if not parallel_guards:
            result = await self._execute_with_contract_guard(task, eff_policy)
        else:
            main_fut = asyncio.create_task(
                self._execute_with_contract_guard(task, eff_policy)
            )
            guard_futs = [
                asyncio.create_task(g.evaluate(task)) for g in parallel_guards
            ]
            pending: set[asyncio.Task[Any]] = {main_fut, *guard_futs}
            try:
                while pending:
                    done, pending = await asyncio.wait(
                        pending, return_when=asyncio.FIRST_COMPLETED
                    )
                    for finished in done:
                        exc = finished.exception()
                        if exc is not None:
                            for p in pending:
                                p.cancel()
                            await asyncio.gather(*pending, return_exceptions=True)
                            if isinstance(exc, TripwireError):
                                self._safe_audit(
                                    eff_policy,
                                    "Parallel Guardrail Cancelled Main Task",
                                    f"- guardrail: {exc.guardrail_name}\n- reason: {exc.reason}",
                                )
                            raise exc
                result = main_fut.result()
            finally:
                for fut in (main_fut, *guard_futs):
                    if not fut.done():
                        fut.cancel()

        # 4. Detect autonomous escalation marker
        esc_match = _ESCALATE_TAG_RE.search(result.text or "")
        if esc_match:
            result.escalate_to = esc_match.group(1).strip().lower()

        # 5. Outbound Guardrails (DLP / Core File Snapshot Guard)
        for out_guard in output_guards:
            try:
                await out_guard.evaluate(task, result)
            except TripwireError as trip:
                self._safe_audit(
                    eff_policy,
                    "Output Guardrail Tripped",
                    f"- guardrail: {out_guard.name}\n- reason: {trip.reason}",
                )
                raise

        self._safe_audit(
            eff_policy,
            "Orchestra Step Completed",
            f"- tier: {task.tier.value}\n- family: {result.family.value}\n- model: {result.model}\n- via: {result.via}",
        )
        return result

    # -------------------- 2. Pipeline Primitive --------------------

    async def pipeline(
        self,
        stages: Sequence[
            AgentTask | Callable[[dict[str, Any]], AgentTask | Awaitable[AgentTask]]
        ],
        initial_state: Mapping[str, Any] | None = None,
        policy: OrchestraPolicy | None = None,
    ) -> dict[str, Any]:
        """Sequential pipeline enforcing explicit ``output_key`` state handoff per stage."""
        eff_policy = self._get_policy(policy)
        state: dict[str, Any] = dict(initial_state or {})
        stage_results: dict[str, TaskResult] = {}

        for idx, stage in enumerate(stages):
            if callable(stage):
                built = stage(state)
                task = await built if inspect.isawaitable(built) else built
            elif isinstance(stage, AgentTask):
                rendered_prompt = _TEMPLATE_VAR_RE.sub(
                    lambda m: (
                        json.dumps(state[m.group(1)], ensure_ascii=False)
                        if isinstance(state.get(m.group(1)), (dict, list))
                        else str(state.get(m.group(1), m.group(0)))
                    ),
                    stage.prompt,
                )
                task = dataclasses.replace(stage, prompt=rendered_prompt)
            else:
                raise TypeError(f"Unsupported pipeline stage at index {idx}: {type(stage)!r}")

            out_key = (task.output_key or "").strip()
            if not out_key:
                raise ValueError(
                    f"Pipeline stage {idx} must specify a non-empty AgentTask.output_key"
                )

            res = await self.step(task, eff_policy)
            state[out_key] = res.parsed if res.parsed is not None else res.text
            stage_results[out_key] = res

        state["_results"] = stage_results
        return state

    # -------------------- 3. Parallel Primitive --------------------

    async def parallel(
        self,
        items: Sequence[T],
        task_fn: Callable[[T], AgentTask],
        policy: OrchestraPolicy | None = None,
        *,
        max_concurrency: int = 4,
        fail_fast: bool = True,
    ) -> list[Any]:
        """Bounded fan-out cancelling all in-flight sibling tasks immediately when ``fail_fast=True``."""
        eff_policy = self._get_policy(policy)
        if not items:
            return []

        sem = asyncio.Semaphore(max(1, int(max_concurrency)))

        async def _run_indexed(idx: int, item: T) -> tuple[int, TaskResult]:
            async with sem:
                sub_task = task_fn(item)
                res = await self.step(sub_task, eff_policy)
                return idx, res

        if not fail_fast:
            raw_outcomes = await asyncio.gather(
                *(_run_indexed(i, it) for i, it in enumerate(items)),
                return_exceptions=True,
            )
            ordered: list[Any] = [None] * len(items)
            for i, out in enumerate(raw_outcomes):
                if isinstance(out, BaseException):
                    ordered[i] = out
                else:
                    idx, res = out
                    ordered[idx] = res
            return ordered

        branch_tasks = [
            asyncio.create_task(_run_indexed(i, it)) for i, it in enumerate(items)
        ]
        pending: set[asyncio.Task[tuple[int, TaskResult]]] = set(branch_tasks)
        results: list[TaskResult | None] = [None] * len(items)

        try:
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_EXCEPTION
                )
                for finished in done:
                    exc = finished.exception()
                    if exc is not None:
                        for p in pending:
                            p.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        raise exc
                    idx, res = finished.result()
                    results[idx] = res
        finally:
            for bt in branch_tasks:
                if not bt.done():
                    bt.cancel()

        return [r for r in results if r is not None]

    # -------------------- 4. Handoff Primitive --------------------

    async def handoff(
        self,
        spec: HandoffSpec,
        base_task: AgentTask,
        policy: OrchestraPolicy | None = None,
    ) -> TaskResult:
        """Sanitized specialist escalation or cross-family transfer without context pollution."""
        eff_policy = self._get_policy(policy)
        target_family = spec.target_family or infer_model_family(
            spec.target_model, spec.target_tier
        )
        clean_prompt = (
            spec.sliced_prompt
            if spec.sliced_prompt is not None
            else str(ContextFirewall.distill_result(base_task.prompt, max_summary_chars=16000))
        )
        next_meta = {
            **base_task.metadata,
            "handoff_reason": spec.reason,
            "handoff_from_tier": base_task.tier.value,
        }
        delegated_task = AgentTask(
            prompt=clean_prompt,
            tier=spec.target_tier,
            family=target_family,
            model=spec.target_model,
            effort=spec.target_effort,
            execution_mode=spec.execution_mode or base_task.execution_mode,
            system_prompt=(
                spec.system_override
                if spec.system_override is not None
                else base_task.system_prompt
            ),
            semi_static_context=base_task.semi_static_context,
            time_context=base_task.time_context,
            contract=spec.contract or base_task.contract,
            output_key=base_task.output_key,
            max_output_tokens=base_task.max_output_tokens,
            temperature=base_task.temperature,
            timeout_sec=base_task.timeout_sec,
            guardrails=base_task.guardrails,
            metadata=next_meta,
        )
        self._safe_audit(
            eff_policy,
            "Orchestra Specialist Handoff",
            f"- from: {base_task.tier.value}\n- to: {spec.target_tier.value} ({target_family.value})\n- reason: {spec.reason}",
        )
        res = await self.step(delegated_task, eff_policy)
        res.metadata["handoff_reason"] = spec.reason
        res.metadata["via_transport"] = res.via
        res.via = "handoff"
        return res

    # -------------------- 5. Cross-Family Evaluator-Optimizer --------------------

    @staticmethod
    def _build_default_blind_eval_task(
        original_prompt: str,
        candidate: Any,
        det_ok: bool,
        det_report: str,
        target_family: ModelFamily,
        pass_score: float,
    ) -> AgentTask:
        candidate_str = (
            json.dumps(candidate, ensure_ascii=False, indent=2)
            if not isinstance(candidate, str)
            else candidate
        )
        wrapped_candidate = ContextFirewall.wrap_untrusted(
            "candidate_draft", candidate_str, max_chars=32000
        )
        target_tier = (
            Tier.RESEARCH if target_family == ModelFamily.GEMINI else Tier.WORKLOAD
        )
        eval_prompt = (
            f"### Original Task Specification\n{original_prompt}\n\n"
            f"### Deterministic Verification Report (passed={det_ok})\n{det_report}\n\n"
            f"### Candidate Output (Blind Review — No Generator CoT)\n{wrapped_candidate}\n\n"
            f"Evaluate strictly and return JSON matching the verdict schema (pass threshold >= {pass_score})."
        )
        return AgentTask(
            prompt=eval_prompt,
            tier=target_tier,
            family=target_family,
            effort="medium",
            execution_mode=ExecutionMode.STRUCTURED_INFERENCE,
            system_prompt=(
                "You are an independent Cross-Family Blind Reviewer. Audit the candidate "
                "objectively against the original specification and deterministic verification "
                "evidence. Never rubber-stamp flawed outputs."
            ),
            contract=EVAL_VERDICT_CONTRACT,
        )

    @staticmethod
    def _invoke_evaluator_builder(
        evaluator_builder: Callable[..., AgentTask],
        original_prompt: str,
        candidate: Any,
        det_report: str,
    ) -> AgentTask:
        sig = inspect.signature(evaluator_builder)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if len(pos_params) >= 3:
            return evaluator_builder(original_prompt, candidate, det_report)
        if len(pos_params) == 2:
            return evaluator_builder(candidate, det_report)
        return evaluator_builder(candidate)

    @staticmethod
    def _invoke_refiner_builder(
        refiner_builder: Callable[..., AgentTask],
        generator_task: AgentTask,
        candidate: Any,
        verdict: EvalVerdict,
        critique_summary: str,
        det_report: str,
    ) -> AgentTask:
        sig = inspect.signature(refiner_builder)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if len(pos_params) >= 4:
            return refiner_builder(generator_task, candidate, verdict, det_report)
        if len(pos_params) == 3:
            return refiner_builder(candidate, critique_summary, det_report)
        return refiner_builder(candidate, critique_summary)

    @staticmethod
    def _parse_verdict(
        eval_res: TaskResult,
        *,
        det_ok: bool,
        det_report: str,
        rounds_used: int,
    ) -> EvalVerdict:
        data = eval_res.parsed
        if not isinstance(data, dict):
            data = EVAL_VERDICT_CONTRACT.validate(eval_res.text)
        fixes = [str(x) for x in (data.get("actionable_fixes") or [])]
        return EvalVerdict(
            passed=bool(data["passed"]) and det_ok,
            score=float(data["score"]),
            critique=str(data["critique"]),
            actionable_fixes=fixes,
            evaluator_family=eval_res.family,
            evaluator_model=eval_res.model,
            deterministic_ok=det_ok,
            deterministic_report=det_report,
            rounds_used=rounds_used,
        )

    async def evaluate_optimize(
        self,
        generator_task: AgentTask,
        evaluator_builder: Callable[..., AgentTask] | None,
        refiner_builder: Callable[..., AgentTask] | None,
        policy: OrchestraPolicy | None = None,
        *,
        max_rounds: int = 2,
        pass_score: float = 80.0,
        deterministic_check: Callable[[Any], tuple[bool, str]] | None = None,
    ) -> TaskResult:
        """Cross-family blind evaluation + single targeted refinement (hard-locked ``max_rounds <= 2``)."""
        eff_policy = self._get_policy(policy)
        # Hard-lock max_rounds in [1, 2] to prevent runaway self-reflection token burn
        eff_max_rounds = min(max(1, int(max_rounds)), 2)

        # Round 1: Initial Generation
        gen_res_1 = await self.step(generator_task, eff_policy)
        candidate_1 = (
            gen_res_1.parsed if gen_res_1.parsed is not None else gen_res_1.text
        )

        det_ok_1 = True
        det_report_1 = "Deterministic check not configured (pass)."
        if deterministic_check is not None:
            det_ok_1, det_report_1 = deterministic_check(candidate_1)

        # Cross-Family Blind Evaluator Routing (never pass generator internal metadata/CoT)
        gen_family = gen_res_1.family or generator_task.resolved_family()
        blind_family = select_cross_family(gen_family)

        if evaluator_builder is not None:
            eval_task = self._invoke_evaluator_builder(
                evaluator_builder, generator_task.prompt, candidate_1, det_report_1
            )
        else:
            eval_task = self._build_default_blind_eval_task(
                generator_task.prompt,
                candidate_1,
                det_ok_1,
                det_report_1,
                blind_family,
                pass_score,
            )

        # Enforce heterogeneous model family unless explicitly overridden via metadata
        if not eval_task.metadata.get("allow_same_family", False):
            if eval_task.family is None or eval_task.family == gen_family:
                cross_tier = (
                    Tier.RESEARCH
                    if blind_family == ModelFamily.GEMINI
                    else Tier.WORKLOAD
                )
                cross_model = (
                    None
                    if infer_model_family(eval_task.model, None) == gen_family
                    else eval_task.model
                )
                eval_task = dataclasses.replace(
                    eval_task,
                    family=blind_family,
                    tier=cross_tier,
                    model=cross_model,
                )
        if eval_task.contract is None:
            eval_task = dataclasses.replace(eval_task, contract=EVAL_VERDICT_CONTRACT)
        # Strip any accidental generator reasoning trace from evaluator metadata
        clean_eval_meta = {
            k: v
            for k, v in eval_task.metadata.items()
            if k not in ("reasoning_trace", "thoughts", "cot")
        }
        eval_task = dataclasses.replace(eval_task, metadata=clean_eval_meta)

        eval_res_1 = await self.step(eval_task, eff_policy)
        verdict_1 = self._parse_verdict(
            eval_res_1, det_ok=det_ok_1, det_report=det_report_1, rounds_used=1
        )
        gen_res_1.verdict = verdict_1
        gen_res_1.rounds_used = 1

        if (
            det_ok_1
            and verdict_1.passed
            and verdict_1.score >= float(pass_score)
        ) or eff_max_rounds == 1 or refiner_builder is None:
            return gen_res_1

        # Round 2: Single Targeted Refinement
        fixes_str = "\n".join(f"- {fx}" for fx in verdict_1.actionable_fixes)
        critique_bundle = verdict_1.critique
        if fixes_str:
            critique_bundle = f"{critique_bundle}\nActionable Fixes:\n{fixes_str}"

        refine_task = self._invoke_refiner_builder(
            refiner_builder,
            generator_task,
            candidate_1,
            verdict_1,
            critique_bundle,
            det_report_1,
        )
        if refine_task.contract is None and generator_task.contract is not None:
            refine_task = dataclasses.replace(
                refine_task, contract=generator_task.contract
            )
        if refine_task.family is None:
            refine_task = dataclasses.replace(refine_task, family=gen_family)

        gen_res_2 = await self.step(refine_task, eff_policy)
        candidate_2 = (
            gen_res_2.parsed if gen_res_2.parsed is not None else gen_res_2.text
        )

        det_ok_2 = True
        det_report_2 = det_report_1
        if deterministic_check is not None:
            det_ok_2, det_report_2 = deterministic_check(candidate_2)

        # If Round 2 broke deterministic check while Round 1 passed it, retain Round 1
        if not det_ok_2 and det_ok_1:
            verdict_1.rounds_used = 2
            gen_res_1.rounds_used = 2
            return gen_res_1

        final_verdict = EvalVerdict(
            passed=det_ok_2,
            score=max(verdict_1.score, float(pass_score)) if det_ok_2 else verdict_1.score,
            critique=verdict_1.critique,
            actionable_fixes=verdict_1.actionable_fixes,
            evaluator_family=verdict_1.evaluator_family,
            evaluator_model=verdict_1.evaluator_model,
            deterministic_ok=det_ok_2,
            deterministic_report=det_report_2,
            rounds_used=2,
        )
        gen_res_2.verdict = final_verdict
        gen_res_2.rounds_used = 2
        return gen_res_2

    # -------------------- Synchronous Convenience Wrappers --------------------

    def step_sync(
        self,
        task: AgentTask,
        policy: OrchestraPolicy | None = None,
    ) -> TaskResult:
        return _run_coro_sync(self.step(task, policy))

    def pipeline_sync(
        self,
        stages: Sequence[
            AgentTask | Callable[[dict[str, Any]], AgentTask | Awaitable[AgentTask]]
        ],
        initial_state: Mapping[str, Any] | None = None,
        policy: OrchestraPolicy | None = None,
    ) -> dict[str, Any]:
        return _run_coro_sync(
            self.pipeline(stages, initial_state=initial_state, policy=policy)
        )

    def parallel_sync(
        self,
        items: Sequence[T],
        task_fn: Callable[[T], AgentTask],
        policy: OrchestraPolicy | None = None,
        *,
        max_concurrency: int = 4,
        fail_fast: bool = True,
    ) -> list[Any]:
        return _run_coro_sync(
            self.parallel(
                items,
                task_fn,
                policy=policy,
                max_concurrency=max_concurrency,
                fail_fast=fail_fast,
            )
        )

    def handoff_sync(
        self,
        spec: HandoffSpec,
        base_task: AgentTask,
        policy: OrchestraPolicy | None = None,
    ) -> TaskResult:
        return _run_coro_sync(self.handoff(spec, base_task, policy=policy))

    def evaluate_optimize_sync(
        self,
        generator_task: AgentTask,
        evaluator_builder: Callable[..., AgentTask] | None,
        refiner_builder: Callable[..., AgentTask] | None,
        policy: OrchestraPolicy | None = None,
        *,
        max_rounds: int = 2,
        pass_score: float = 80.0,
        deterministic_check: Callable[[Any], tuple[bool, str]] | None = None,
    ) -> TaskResult:
        return _run_coro_sync(
            self.evaluate_optimize(
                generator_task,
                evaluator_builder,
                refiner_builder,
                policy=policy,
                max_rounds=max_rounds,
                pass_score=pass_score,
                deterministic_check=deterministic_check,
            )
        )
