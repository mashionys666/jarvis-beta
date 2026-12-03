r"""Jarvis-Worker Orchestra Security Policy (`worker/policy.py`).

Implements `WorkerSandboxPolicy(OrchestraPolicy)` binding the shared `core/` brain
kernel to Jarvis-Worker's strict one-way security boundary:
1. Zero-Claude Diode (`assert_task_allowed` + `blocking` Guardrail): 100% hard block
   on `Tier.APEX`, `ModelFamily.CLAUDE`, and any `claude/opus/sonnet/haiku/anthropic`
   identifier (raises `QuotaDiodeViolationError`, a subclass of `TripwireError`).
2. Independent Watergate & SQLite WAL SpendLedger (`<JARVIS_WORKER_ROOT>\state\worker.db`
   `api_spend` table): defaults to `GEMINI_MONTHLY_BUDGET_USD=10.0` (preserving Google
   Tier 1 `$5` base credit alongside Butler `$28.0`) and `OPENAI_MONTHLY_BUDGET_USD=35.0`.
3. Mandatory outbound `DlpOutputGuard`: scans every step output (raw + 2-layer Base64/Hex
   decoding + 12-char sliding-window digests) and immediately scrubs & raises
   `TripwireError` on any credential leak.
4. OAuth-First Sandboxed Cascade (`run_cli_fallback` -> `watergate` -> `run_domestic_fallback`):
   runs Win32 AppContainer `run_codex_sandboxed` (5x Codex OAuth primary, auto-injecting $40
   OpenAI API Key on 429/quota exhaustion), then HTTP `ApiWatergate`, and finally `run_deepseek_json`.
"""

from __future__ import annotations

import contextvars
from datetime import datetime, timedelta, timezone
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from core.contracts import PromptLayout
from core.orchestra import (
    AgentTask,
    Guardrail,
    GuardrailResult,
    ModelFamily,
    OrchestraPolicy,
    TaskResult,
    Tier,
    TripwireError,
)
from core.watergate import (
    ApiWatergate,
    SpendLedger,
    WatergateResponse,
    WatergateUnavailable,
    estimate_preflight_usd,
)
from worker.config import (
    DEFAULT_WORKER_GEMINI_BUDGET_USD,
    DEFAULT_WORKER_OPENAI_BUDGET_USD,
    FORBIDDEN_CLAUDE_TOKENS,
    QuotaDiodeViolationError,
    assert_model_allowed,
    get_worker_home,
    load_worker_env,
)
from worker.db import WorkerDB, append_worker_blackbox
from worker.dlp import scan_text_for_leaks

_ALLOW_COMMERCIAL_USD_API: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_ALLOW_COMMERCIAL_USD_API",
    default=False,
)
DEFAULT_MAX_SINGLE_ORDER_USD = 0.05
DEFAULT_MAX_DAILY_WORKER_USD = 1.00


def is_commercial_paid_task(task: AgentTask | None) -> bool:
    """Return True ONLY for paid commercial academic orders; bounty/unpaid tasks return False."""
    if task is None:
        return False
    meta = task.metadata or {}
    if not bool(meta.get("commercial_paid", False)):
        return False
    jid = str(meta.get("job_id") or "").strip()
    if jid.upper().startswith("B") or "bounty" in jid.lower():
        return False
    pipe = str(meta.get("pipeline") or "").strip().lower()
    if "bounty" in pipe:
        return False
    return True


class CommercialGatedWatergate(ApiWatergate):
    """Physical USD API credit lock: forbids any unpaid/bounty task from touching $40 standby credit
    and enforces strict per-order ($0.05) and daily ($1.00) hard caps on paid commercial orders."""

    def __init__(
        self,
        ledger: SpendLedger | None = None,
        *,
        max_single_order_usd: float = DEFAULT_MAX_SINGLE_ORDER_USD,
        max_daily_usd: float = DEFAULT_MAX_DAILY_WORKER_USD,
        **kwargs: Any,
    ) -> None:
        super().__init__(ledger, **kwargs)
        self.max_single_order_usd = max(0.005, float(max_single_order_usd))
        self.max_daily_usd = max(0.05, float(max_daily_usd))

    def _get_rolling_24h_usd_spend(self) -> float:
        if self.ledger is None:
            return 0.0
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        try:
            with self.ledger._lock:
                conn = self.ledger._connect()
                try:
                    row = conn.execute(
                        "SELECT COALESCE(SUM(est_usd), 0.0) FROM api_spend "
                        "WHERE provider IN ('openai', 'gemini') AND ts_utc >= ?",
                        (cutoff,),
                    ).fetchone()
                    return float(row[0] or 0.0) if row else 0.0
                finally:
                    conn.close()
        except Exception:
            return 0.0

    def assert_commercial_usd_allowed(
        self,
        provider: str,
        *,
        explicit_allow: bool | None = None,
        est_usd: float = 0.01,
    ) -> None:
        prov = (provider or "").strip().lower()
        if prov not in ("openai", "gemini"):
            return
        allowed = _ALLOW_COMMERCIAL_USD_API.get() if explicit_allow is None else bool(explicit_allow)
        if not allowed:
            raise WatergateUnavailable(
                "Blocked by Commercial-Only Watergate Lock: non-commercial/bounty tasks cannot use USD API credit",
                provider=prov,
                recoverable=False,
            )
        if est_usd > self.max_single_order_usd:
            raise WatergateUnavailable(
                f"Single-call USD estimate ${est_usd:.4f} exceeds hard cap ${self.max_single_order_usd:.2f}",
                provider=prov,
                recoverable=False,
            )
        day_used = self._get_rolling_24h_usd_spend()
        if (day_used + est_usd) > self.max_daily_usd:
            raise WatergateUnavailable(
                f"24h Worker USD spend (${day_used:.4f} + ${est_usd:.4f}) exceeds daily cap ${self.max_daily_usd:.2f}",
                provider=prov,
                recoverable=False,
            )

    def checkout_api_key_for_cli(
        self,
        provider: str = "openai",
        *,
        prefer_bounty: bool = False,
        allow_paid_api: bool | None = None,
    ) -> str | None:
        try:
            self.assert_commercial_usd_allowed(provider, explicit_allow=allow_paid_api, est_usd=0.02)
        except WatergateUnavailable:
            return None
        return super().checkout_api_key_for_cli(provider, prefer_bounty=False)

    async def infer_async(self, *, provider: str, **kwargs: Any) -> WatergateResponse:
        prov = (provider or "").strip().lower()
        if prov in ("openai", "gemini"):
            model_hint = str(kwargs.get("model") or "")
            usr_msg = str(kwargs.get("user_message") or "")
            sys_inst = str(kwargs.get("system_instruction") or "")
            max_out = int(kwargs.get("max_output_tokens") or 2048)
            est = estimate_preflight_usd(prov, model_hint, f"{sys_inst}\n{usr_msg}", max_output_tokens=max_out)
            self.assert_commercial_usd_allowed(prov, est_usd=est)
        return await super().infer_async(provider=provider, **kwargs)


def _parse_positive_float(raw: str | None, fallback: float) -> float:
    txt = (raw or "").strip()
    if not txt:
        return fallback
    try:
        val = float(txt)
        return val if val >= 0.0 else fallback
    except ValueError:
        return fallback


def _zero_claude_blocking_check(task: AgentTask) -> GuardrailResult:
    """Blocking guardrail ensuring 0% Claude / APEX invocation before spending tokens."""
    if task.tier == Tier.APEX:
        raise QuotaDiodeViolationError(
            "QuotaDiodeViolationError: Tier.APEX (Claude) is strictly forbidden in Jarvis-Worker",
            guardrail_name="zero_claude_diode",
            stage="blocking",
        )
    if task.family == ModelFamily.CLAUDE or task.resolved_family() == ModelFamily.CLAUDE:
        raise QuotaDiodeViolationError(
            f"QuotaDiodeViolationError: ModelFamily.CLAUDE (model={task.model!r}) is strictly forbidden in Jarvis-Worker",
            guardrail_name="zero_claude_diode",
            stage="blocking",
        )
    if task.model is not None and str(task.model).strip():
        assert_model_allowed(task.model, tier=task.tier)
    return GuardrailResult(tripwire_triggered=False)


class DlpOutputGuard:
    """Callable outbound DLP guardrail scanning model text & structured payloads for leaks."""

    name: str = "DlpOutputGuard"

    def __init__(self, *, hashes_path: Path | None = None) -> None:
        self.hashes_path = hashes_path

    def __call__(self, task: AgentTask, result: TaskResult) -> GuardrailResult:
        chunks: list[str] = []
        if result.text:
            chunks.append(result.text)
        if result.parsed is not None:
            try:
                serialized = json.dumps(result.parsed, ensure_ascii=False)
            except TypeError:
                serialized = str(result.parsed)
            if serialized and serialized != result.text:
                chunks.append(serialized)

        combined = "\n".join(chunks)
        if not combined:
            return GuardrailResult(tripwire_triggered=False)

        leaks = scan_text_for_leaks(combined, hashes_path=self.hashes_path)
        if leaks:
            # Immediately scrub and destroy leaked payload in memory before raising TripwireError
            result.text = "[REDACTED_BY_DLP_TRIPWIRE]"
            result.parsed = None
            raise TripwireError(
                self.name,
                f"Outbound DLP leak detected and destroyed: {', '.join(leaks)}",
                stage="output",
                details={"leaks": leaks, "tier": task.tier.value},
            )
        return GuardrailResult(tripwire_triggered=False)

    def as_guardrail(self) -> Guardrail:
        return Guardrail(name=self.name, mode="output", check_fn=self)


def build_dlp_output_guard(*, hashes_path: Path | None = None) -> Guardrail:
    """Create the mandatory Worker outbound `DlpOutputGuard` (`Guardrail(mode="output")`)."""
    return DlpOutputGuard(hashes_path=hashes_path).as_guardrail()


def build_zero_claude_guard() -> Guardrail:
    """Create the Worker pre-flight Zero-Claude `Guardrail(mode="blocking")`."""
    return Guardrail(
        name="zero_claude_diode",
        mode="blocking",
        check_fn=_zero_claude_blocking_check,
    )


class WorkerSandboxPolicy(OrchestraPolicy):
    r"""Worker `OrchestraPolicy` enforcing Zero-Claude Diode, independent Watergate caps,
    outbound `DlpOutputGuard`, and Win32 AppContainer CLI fallback."""

    scope_name: str = "worker"

    def __init__(
        self,
        *,
        db: WorkerDB | None = None,
        db_path: Path | None = None,
        env: Mapping[str, str] | None = None,
        gemini_monthly_cap_usd: float | None = None,
        openai_monthly_cap_usd: float | None = None,
        domestic_monthly_cap_usd: float | None = None,
        hashes_path: Path | None = None,
        extra_input_guardrails: Sequence[Guardrail] = (),
        extra_output_guardrails: Sequence[Guardrail] = (),
    ) -> None:
        load_worker_env()
        self.db = db
        resolved_db_path = (
            Path(db_path)
            if db_path is not None
            else (db.db_path if db is not None else (get_worker_home() / "state" / "worker.db"))
        )
        self.db_path = resolved_db_path
        self.ledger = SpendLedger(resolved_db_path)

        env_src = env if env is not None else os.environ
        eff_gemini_cap = (
            float(gemini_monthly_cap_usd)
            if gemini_monthly_cap_usd is not None
            else _parse_positive_float(
                env_src.get("GEMINI_MONTHLY_BUDGET_USD"),
                DEFAULT_WORKER_GEMINI_BUDGET_USD,
            )
        )
        eff_openai_cap = (
            float(openai_monthly_cap_usd)
            if openai_monthly_cap_usd is not None
            else _parse_positive_float(
                env_src.get("OPENAI_MONTHLY_BUDGET_USD"),
                DEFAULT_WORKER_OPENAI_BUDGET_USD,
            )
        )

        eff_single_cap = _parse_positive_float(
            env_src.get("WORKER_MAX_SINGLE_ORDER_USD"),
            DEFAULT_MAX_SINGLE_ORDER_USD,
        )
        eff_daily_cap = _parse_positive_float(
            env_src.get("WORKER_MAX_DAILY_USD"),
            DEFAULT_MAX_DAILY_WORKER_USD,
        )

        self.watergate = CommercialGatedWatergate(
            self.ledger,
            env=env,
            caller_scope="worker",
            gemini_monthly_cap_usd=eff_gemini_cap,
            openai_monthly_cap_usd=eff_openai_cap,
            domestic_monthly_cap_usd=domestic_monthly_cap_usd,
            prefer_bounty_openai_key=False,
            max_single_order_usd=eff_single_cap,
            max_daily_usd=eff_daily_cap,
        )

        self.dlp_guard = DlpOutputGuard(hashes_path=hashes_path)
        self.input_guardrails = (
            build_zero_claude_guard(),
            *tuple(extra_input_guardrails),
        )
        self.output_guardrails = (
            self.dlp_guard.as_guardrail(),
            *tuple(extra_output_guardrails),
        )

    def assert_task_allowed(self, task: AgentTask) -> None:
        """Physically block `Tier.APEX`, `ModelFamily.CLAUDE`, and lock USD Watergate for non-paid tasks."""
        _ALLOW_COMMERCIAL_USD_API.set(is_commercial_paid_task(task))
        _zero_claude_blocking_check(task)

        # Also validate any Watergate-resolved API model if Watergate is configured
        fam = task.resolved_family()
        if fam in (ModelFamily.OPENAI, ModelFamily.GEMINI, ModelFamily.DOMESTIC):
            is_deep = task.tier in (Tier.RESEARCH_DEEP, Tier.WORKLOAD_DEEP) or task.effort in ("high", "xhigh")
            is_fast = task.tier == Tier.FAST
            resolved_api_model = self.watergate.resolve_api_model(
                fam.value,
                task.model,
                is_deep=is_deep,
                is_fast=is_fast,
            )
            low_res = resolved_api_model.lower()
            if any(tok in low_res for tok in FORBIDDEN_CLAUDE_TOKENS):
                raise QuotaDiodeViolationError(
                    f"QuotaDiodeViolationError: resolved API model {resolved_api_model!r} violates Zero-Claude Diode"
                )
            assert_model_allowed(resolved_api_model, tier=task.tier)

    def _select_codex_cli_model(self, task: AgentTask) -> str:
        req = (task.model or "").strip()
        is_deep = task.tier in (Tier.WORKLOAD_DEEP, Tier.RESEARCH_DEEP) or task.effort in ("high", "xhigh")
        if req:
            low = req.lower()
            if low in ("gpt-6.2-sol", "gpt-6.2-astra") or low.startswith(("gpt-", "o1", "o3", "o4", "codex-")):
                return assert_model_allowed(req, tier=task.tier)
        return "gpt-6.2-astra" if is_deep else "gpt-6.2-sol"

    def _run_deepseek_task(self, task: AgentTask, sys_inst: str, usr_msg: str, job_id: str) -> TaskResult:
        from worker import runners as worker_runners

        expect_json = task.contract is not None
        ds_model = (
            task.model
            if (task.model and task.model.lower().startswith("deepseek-"))
            else "deepseek-chat"
        )
        try:
            ds_res = worker_runners.run_deepseek_json(
                user_prompt=usr_msg or task.prompt,
                system_prompt=sys_inst,
                model=ds_model,
                job_id=job_id,
                temperature=task.temperature,
                timeout_sec=min(max(20.0, float(task.timeout_sec)), 120.0),
                expect_json=expect_json,
                db=self.db,
            )
            return TaskResult(
                text=str(ds_res.text if hasattr(ds_res, "text") else ds_res),
                parsed=getattr(ds_res, "data", None) if expect_json else None,
                family=ModelFamily.DOMESTIC,
                model=str(getattr(ds_res, "model", "") or ds_model),
                tier=task.tier,
                via="cli_deepseek",
            )
        except TripwireError:
            raise
        except PermissionError as perm_err:
            if "DLP" in str(perm_err):
                raise TripwireError("DlpOutputGuard", str(perm_err), stage="output") from perm_err
            raise

    def run_cli_fallback(self, task: AgentTask) -> TaskResult:
        """Execute primary Win32 AppContainer `run_codex_sandboxed` (OAuth-first + $40 CLI standby)."""
        self.assert_task_allowed(task)
        from worker import runners as worker_runners

        meta = task.metadata or {}
        job_id = str(meta.get("job_id") or "_orchestra")
        work_dir_raw = meta.get("work_dir")
        work_dir = Path(work_dir_raw) if work_dir_raw else None
        writable = bool(meta.get("writable", False))
        extra_read_dirs = [Path(p) for p in (meta.get("extra_read_dirs") or [])]
        wait_for_butler = bool(meta.get("wait_for_butler", True))

        sys_inst, usr_msg = task.assemble_prompts()
        flat_prompt = PromptLayout.assemble_flat_prompt(
            static_system=task.system_prompt,
            semi_static_context=task.semi_static_context,
            dynamic_turn=task.prompt,
            time_context=task.time_context,
        )

        schema_for_codex: dict[str, Any] | None = None
        if task.contract is not None:
            schema_for_codex = task.contract.to_openai_strict_schema()
            schema_json = json.dumps(task.contract.schema, ensure_ascii=False)
            contract_footer = (
                f"\n\n[SCHEMA_CONTRACT:{task.contract.name}] "
                f"Return ONLY valid JSON strictly conforming to this JSON Schema:\n{schema_json}"
            )
            flat_prompt = f"{flat_prompt}{contract_footer}"
            sys_inst = (
                f"{sys_inst}\n\n请严格输出合法的 JSON 对象并完全匹配以下 JSON Schema（禁止输出额外字段或解释）：\n{schema_json}"
            ).strip()

        if task.resolved_family() == ModelFamily.DOMESTIC:
            return self._run_deepseek_task(task, sys_inst, usr_msg, job_id)

        codex_model = self._select_codex_cli_model(task)
        eff_effort = task.effort if task.effort in ("low", "medium", "high") else ("high" if task.effort == "xhigh" else "medium")
        allow_paid_api = is_commercial_paid_task(task)
        try:
            codex_res = worker_runners.run_codex_sandboxed(
                prompt=flat_prompt,
                model=codex_model,
                job_id=job_id,
                work_dir=work_dir,
                writable=writable,
                extra_read_dirs=extra_read_dirs or None,
                effort=eff_effort,
                output_schema=schema_for_codex,
                timeout_sec=max(30.0, float(task.timeout_sec)),
                wait_for_butler=wait_for_butler,
                allow_paid_api=allow_paid_api,
                db=self.db,
                watergate=self.watergate,
            )
            return TaskResult(
                text=str(codex_res.text if hasattr(codex_res, "text") else codex_res),
                parsed=getattr(codex_res, "data", None),
                family=ModelFamily.OPENAI,
                model=str(getattr(codex_res, "model", "") or codex_model),
                tier=task.tier,
                via="cli_codex",
            )
        except TripwireError:
            raise
        except PermissionError as perm_err:
            if "DLP" in str(perm_err):
                raise TripwireError("DlpOutputGuard", str(perm_err), stage="output") from perm_err
            raise

    def run_domestic_fallback(self, task: AgentTask) -> TaskResult:
        """Disaster-recovery DeepSeek runner invoked ONLY after both OAuth Codex and $40 API Watergate fail."""
        self.assert_task_allowed(task)
        meta = task.metadata or {}
        job_id = str(meta.get("job_id") or "_orchestra")
        sys_inst, usr_msg = task.assemble_prompts()
        if task.contract is not None:
            schema_json = json.dumps(task.contract.schema, ensure_ascii=False)
            sys_inst = (
                f"{sys_inst}\n\n请严格输出合法的 JSON 对象并完全匹配以下 JSON Schema（禁止输出额外字段或解释）：\n{schema_json}"
            ).strip()
        return self._run_deepseek_task(task, sys_inst, usr_msg, job_id)

    def on_audit_event(self, title: str, detail: str) -> None:
        append_worker_blackbox(f"Orchestra · {title}", detail)


__all__ = [
    "DlpOutputGuard",
    "WorkerSandboxPolicy",
    "build_dlp_output_guard",
    "build_zero_claude_guard",
]
