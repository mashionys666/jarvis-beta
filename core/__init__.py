"""Jarvis OS Shared Cognitive Brain Core (``core/``).

Pure Python 3.13 standard library package shared by both the main Butler
(``app/``) and the isolated Worker (``worker/``) under the Same-Brain-Core,
Dual-Security-Policy architecture. Never imports ``app.*`` or ``worker.*``.
"""

from __future__ import annotations

from core.contracts import (
    ContextFirewall,
    ContractViolationError,
    PromptLayout,
    SchemaContract,
)
from core.orchestra import (
    EVAL_VERDICT_CONTRACT,
    AgentTask,
    EvalVerdict,
    ExecutionMode,
    Guardrail,
    GuardrailResult,
    HandoffSpec,
    ModelFamily,
    OrchestraEngine,
    OrchestraPolicy,
    TaskResult,
    Tier,
    TripwireError,
    infer_model_family,
    select_cross_family,
)
from core.watergate import (
    DEFAULT_DOMESTIC_MONTHLY_CAP_USD,
    DEFAULT_GEMINI_MONTHLY_CAP_USD,
    DEFAULT_OPENAI_MONTHLY_CAP_USD,
    ApiWatergate,
    DomesticChatTransport,
    GeminiRestTransport,
    OpenAIResponsesTransport,
    SpendLedger,
    WatergateResponse,
    WatergateUnavailable,
    estimate_cost_usd,
    estimate_preflight_usd,
)

__all__ = [
    "AgentTask",
    "ApiWatergate",
    "ContextFirewall",
    "ContractViolationError",
    "DEFAULT_DOMESTIC_MONTHLY_CAP_USD",
    "DEFAULT_GEMINI_MONTHLY_CAP_USD",
    "DEFAULT_OPENAI_MONTHLY_CAP_USD",
    "DomesticChatTransport",
    "EVAL_VERDICT_CONTRACT",
    "EvalVerdict",
    "ExecutionMode",
    "GeminiRestTransport",
    "Guardrail",
    "GuardrailResult",
    "HandoffSpec",
    "ModelFamily",
    "OpenAIResponsesTransport",
    "OrchestraEngine",
    "OrchestraPolicy",
    "PromptLayout",
    "SchemaContract",
    "SpendLedger",
    "TaskResult",
    "Tier",
    "TripwireError",
    "WatergateResponse",
    "WatergateUnavailable",
    "estimate_cost_usd",
    "estimate_preflight_usd",
    "infer_model_family",
    "select_cross_family",
]
