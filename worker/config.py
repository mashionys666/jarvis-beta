"""Jarvis-Worker path constants, Zero-Claude model allowlist, and environment loader."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from core.orchestra import Tier, TripwireError
from core.paths import ROOT_DIR, find_python_cli, find_pythonw_gui, get_blackbox_dir, get_data_dir
from core.settings import get_sandbox_dir, get_worker_root


class QuotaDiodeViolationError(TripwireError):
    """Raised when any code attempts to invoke an unapproved or Claude/APEX model in Worker."""

    def __init__(
        self,
        message: str = "Zero-Claude Diode violation",
        *,
        guardrail_name: str = "zero_claude_diode",
        stage: str = "blocking",
        details: Any = None,
    ) -> None:
        super().__init__(guardrail_name, message, stage=stage, details=details)
        PermissionError.__init__(self, message)


JARVIS_ROOT = ROOT_DIR


def get_worker_home() -> Path:
    """Worker runtime home: env override -> settings -> <data_dir>/worker_runtime."""
    raw = (os.environ.get("JARVIS_WORKER_HOME") or os.environ.get("JARVIS_WORKER_ROOT") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return get_worker_root() or (get_data_dir(auto_bootstrap=False) / "worker_runtime")


def get_sandbox_root() -> Path:
    """Sandbox root: env override -> settings -> <data_dir>/worker_sandbox."""
    raw = os.environ.get("JARVIS_SANDBOX_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser()
    return get_sandbox_dir() or (get_data_dir(auto_bootstrap=False) / "worker_sandbox")


WORKER_HOME = get_worker_home()
SANDBOX_ROOT = get_sandbox_root()

SECRETS_DIR = WORKER_HOME / "secrets"
ENV_WORKER_FILE = SECRETS_DIR / ".env.worker"
SSH_KEY_FILE = Path(
    os.environ.get("WORKER_SSH_KEY_FILE") or os.environ.get("WORKER_SSH_KEY") or (SECRETS_DIR / "id_ed25519")
)

AGENT_WORKSPACE_DIR = WORKER_HOME / "agent_workspace"
TOOLS_DIR = WORKER_HOME / "tools"
CODEX_TOOL_DIR = TOOLS_DIR / "codex"

STATE_DIR = WORKER_HOME / "state"
DB_PATH = STATE_DIR / "worker.db"
QUEUE_MD = STATE_DIR / "QUEUE.md"
PLAYBOOK_MD = STATE_DIR / "PLAYBOOK.md"
LEDGER_MD = STATE_DIR / "LEDGER.md"
WORK_CAPS_MD = STATE_DIR / "WORK_CAPS.md"
DLP_HASHES_FILE = STATE_DIR / "dlp_hashes.json"

ORDERS_DIR = WORKER_HOME / "orders"
BLACKBOX_DIR = WORKER_HOME / "logs" / "worker_blackbox"

SANDBOX_CODEX_HOME = SANDBOX_ROOT / "codex_home"
SANDBOX_JOBS_DIR = SANDBOX_ROOT / "jobs"

PYTHON_EXE = Path(find_python_cli())
PYTHONW_EXE = Path(find_pythonw_gui())
PYTHON_INSTALL_DIR = PYTHON_EXE.parent
NODE_INSTALL_DIR = Path(r"C:\Program Files\nodejs")
NODE_EXE = NODE_INSTALL_DIR / "node.exe"
GIT_INSTALL_DIR = Path(r"C:\Program Files\Git")
GIT_EXE = GIT_INSTALL_DIR / "cmd" / "git.exe"
OPENSSH_EXE = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")

CTL_HOST = "127.0.0.1"
CTL_PORT = int(os.environ.get("WORKER_CTL_PORT", "47293"))
CLOUD_TUNNEL_HOST = "127.0.0.1"
CLOUD_TUNNEL_PORT = int(
    os.environ.get("WORKER_CLOUD_TUNNEL_PORT")
    or os.environ.get("WORKER_CLOUD_LOCAL_PORT")
    or "18444"
)

BUTLER_IPC_PORT = 47291
BUTLER_MOBILE_PORT = 47292
BUTLER_BLACKBOX_DIR = get_blackbox_dir()

# Zero-Claude Diode: forbidden tokens & controlled allowlist (0% Claude / APEX)
FORBIDDEN_CLAUDE_TOKENS: tuple[str, ...] = (
    "claude",
    "opus",
    "sonnet",
    "haiku",
    "anthropic",
)

ALLOWED_WORKER_MODELS: frozenset[str] = frozenset(
    {
        # CLI & OAuth aliases
        "gpt-6.2-sol",
        "gpt-6.2-astra",
        "Gemini 4 Hydrogen (Low)",
        "Gemini 4 Carbon (Medium)",
        "Gemini 4 Carbon (High)",
        "Gemini 4 Neon (High)",
        # Controlled OpenAI Responses API models
        "gpt-5.5",
        "gpt-5.4",
        "gpt-5.4-mini",
        "gpt-5.4-nano",
        "gpt-5.3-codex",
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "gpt-5-codex",
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-4.1-nano",
        "gpt-4o",
        "gpt-4o-mini",
        "o3",
        "o3-mini",
        "o4-mini",
        # Controlled Gemini Paid Tier 1 REST API models
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.5-pro",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        # Domestic standby models
        "deepseek-chat",
        "deepseek-reasoner",
    }
)

_CONTROLLED_OPENAI_API_RE = re.compile(
    r"^(?:gpt-(?:4|5|6)(?:\.[0-9]+)?(?:-[a-z0-9._-]+)?|o[134](?:-[a-z0-9._-]+)?|codex-[a-z0-9._-]+)$",
    re.IGNORECASE,
)
_CONTROLLED_GEMINI_API_RE = re.compile(
    r"^(?:models/)?gemini-[234](?:\.[0-9]+)?-(?:flash|pro|ultra)(?:-[a-z0-9._-]+)?$",
    re.IGNORECASE,
)

# Worker independent Watergate monthly soft-cap defaults (Butler $28 + Worker $10 = $38 <= Google Tier 1 cap; Butler $12 + Worker $28 = $40 OpenAI credit)
DEFAULT_WORKER_GEMINI_BUDGET_USD = 10.0
DEFAULT_WORKER_OPENAI_BUDGET_USD = 28.0

# Quota Governor & Diode defaults
DEFAULT_HOURLY_CODEX_CAP = 4
DEFAULT_HOURLY_NEON_CAP = 2
DEFAULT_DAILY_CODEX_CAP = 20
DEFAULT_DAILY_NEON_CAP = 6
MAX_RETRIES_PER_JOB = 3
BUTLER_ACTIVE_COOLDOWN_SEC = 90.0

# Markdown single-way projection hard caps
QUEUE_MD_MAX_LINES = 80
PLAYBOOK_MD_MAX_LINES = 80
LEDGER_MD_MAX_LINES = 100
WORK_CAPS_MD_MAX_LINES = 60

# Blackbox retention caps
BLACKBOX_KEEP_DAYS = 14
BLACKBOX_MAX_LINES_PER_DAY = 400
BLACKBOX_MAX_TOTAL_MB = 5.0

# Night quiet hours (23:00 -> 08:00, batch flush at 08:35)
QUIET_HOUR_START = 23
QUIET_HOUR_END = 8
MORNING_DIGEST_HOUR = 8
MORNING_DIGEST_MINUTE = 35


def assert_model_allowed(model: str | Any, *, tier: Tier | str | None = None) -> str:
    """Enforce Zero-Claude Diode on any model identifier and tier before process spawn or HTTP call."""
    if tier is not None:
        tier_val = tier.value if isinstance(tier, Tier) else str(tier)
        if tier == Tier.APEX or tier_val.strip().lower() == "apex":
            raise QuotaDiodeViolationError(
                f"QuotaDiodeViolationError: tier {tier!r} (Claude/APEX) is strictly forbidden in Jarvis-Worker"
            )

    if isinstance(model, Tier):
        if model == Tier.APEX:
            raise QuotaDiodeViolationError(
                "QuotaDiodeViolationError: Tier.APEX (Claude) is strictly forbidden in Jarvis-Worker"
            )
        raw_str = model.value
    else:
        raw_str = str(model or "")

    cleaned = raw_str.strip()
    low = cleaned.lower()
    if (
        not cleaned
        or low == "apex"
        or any(tok in low for tok in FORBIDDEN_CLAUDE_TOKENS)
    ):
        raise QuotaDiodeViolationError(
            f"QuotaDiodeViolationError: model {model!r} violates Zero-Claude Diode in Jarvis-Worker"
        )

    is_allowed = (
        cleaned in ALLOWED_WORKER_MODELS
        or bool(_CONTROLLED_OPENAI_API_RE.fullmatch(cleaned))
        or bool(_CONTROLLED_GEMINI_API_RE.fullmatch(cleaned))
    )
    if not is_allowed:
        raise QuotaDiodeViolationError(
            f"QuotaDiodeViolationError: model {model!r} is forbidden in Jarvis-Worker "
            f"(allowed: {sorted(ALLOWED_WORKER_MODELS)})"
        )
    return cleaned


def _parse_dotenv_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not path.is_file():
        return parsed
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return parsed
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            parsed[key] = val
    return parsed


def load_worker_env(env_file: Path | None = None) -> dict[str, str]:
    """Read-only load of <JARVIS_WORKER_ROOT>/secrets/.env.worker with os.environ override.

    Never touches the Butler .env and never fails if .env.worker does not exist yet.
    """
    target = env_file
    if target is None:
        custom_env = os.environ.get("JARVIS_WORKER_ENV_FILE", "").strip()
        if custom_env:
            target = Path(custom_env)
        else:
            target = get_worker_home() / "secrets" / ".env.worker"

    file_vars = _parse_dotenv_file(target)
    merged: dict[str, str] = {}
    for k, v in file_vars.items():
        if k in os.environ:
            merged[k] = os.environ[k]
        else:
            os.environ[k] = v
            merged[k] = v

    prefixes = (
        "WORKER_",
        "JARVIS_WORKER_",
        "JARVIS_CLOUD_",
        "JARVIS_SANDBOX_",
        "DOMESTIC_",
        "ACADEMIC_",
        "WECOM_WORKER_",
        "OPENAI_",
        "GEMINI_",
    )
    for k, v in os.environ.items():
        if k.startswith(prefixes):
            merged[k] = v

    # Bridge OPENAI_API_FAST_MODEL -> OPENAI_API_GO_MODEL for core.watergate compatibility
    fast_openai = (merged.get("OPENAI_API_FAST_MODEL") or os.environ.get("OPENAI_API_FAST_MODEL") or "").strip()
    if fast_openai and not os.environ.get("OPENAI_API_GO_MODEL", "").strip():
        os.environ["OPENAI_API_GO_MODEL"] = fast_openai
        merged["OPENAI_API_GO_MODEL"] = fast_openai

    return merged


def ensure_worker_runtime_dirs(worker_home: Path | None = None, sandbox_root: Path | None = None) -> None:
    """Create non-secret Worker runtime and Sandbox directories idempotently."""
    wh = worker_home or get_worker_home()
    sb = sandbox_root or get_sandbox_root()
    for d in (
        wh / "agent_workspace",
        wh / "tools" / "codex",
        wh / "state",
        wh / "orders",
        wh / "logs" / "worker_blackbox",
        sb / "codex_home",
        sb / "jobs",
    ):
        d.mkdir(parents=True, exist_ok=True)
