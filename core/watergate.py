"""API Key Watergate and dual-timezone monthly soft-circuit-breaker ledger.

Pure Python 3.13 standard library implementation:
1. ``SpendLedger``: SQLite ``WAL`` ledger with ``busy_timeout=5000`` and strict
   dual-window monthly aggregation (``max(UTC_month, America/Los_Angeles_month)``)
   protecting Google Paid Tier 1 ``$38/mo`` cap (preserving ``$5`` base credit)
   and OpenAI ``$95/mo`` cap.
2. ``OpenAIResponsesTransport``: ``https://api.openai.com/v1/responses`` via ``urllib``.
3. ``GeminiRestTransport``: ``v1beta`` REST via ``x-goog-api-key`` header ONLY.
4. ``DomesticChatTransport``: OpenAI-compatible ``/chat/completions`` fallback.
5. ``ApiWatergate``: unified pre-flight budget check, system/env HTTP(S) proxy
   compatibility, and clean ``WatergateUnavailable`` signaling for OAuth CLI fallback.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.contracts import SchemaContract

DEFAULT_GEMINI_MONTHLY_CAP_USD = 38.0
DEFAULT_OPENAI_MONTHLY_CAP_USD = 40.0
DEFAULT_DOMESTIC_MONTHLY_CAP_USD = 50.0

_SAFE_SCHEMA_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]")
_VALID_CALLER_SCOPES = frozenset({"butler", "worker"})


class WatergateUnavailable(RuntimeError):
    """Raised when the HTTP API Watergate cannot serve a request and CLI fallback should take over."""

    def __init__(
        self,
        reason: str,
        *,
        provider: str = "",
        status_code: int | None = None,
        recoverable: bool = True,
    ) -> None:
        self.reason = reason
        self.provider = provider
        self.status_code = status_code
        self.recoverable = recoverable
        prefix = f"[{provider}] " if provider else ""
        super().__init__(f"{prefix}{reason}")


@dataclass(frozen=True)
class WatergateResponse:
    """Normalized inference response returned by Watergate transports."""

    text: str
    parsed: Any = None
    provider: str = ""
    model: str = ""
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    est_usd: float = 0.0
    latency_ms: float = 0.0


class _USPacificFallbackTz(tzinfo):
    """Exact US Pacific Time (PST/PDT) fallback when Windows lacks ``tzdata``.

    Follows US Energy Policy Act DST rules (2nd Sunday in March 02:00 PST / 10:00 UTC
    through 1st Sunday in November 02:00 PDT / 09:00 UTC).
    """

    @staticmethod
    def _dst_bounds_utc(year: int) -> tuple[datetime, datetime]:
        # March: 2nd Sunday at 10:00 UTC (02:00 PST)
        mar1_wd = date(year, 3, 1).weekday()  # Mon=0 .. Sun=6
        second_sun_mar = 8 + (6 - mar1_wd) % 7
        start_utc = datetime(year, 3, second_sun_mar, 10, 0, 0, tzinfo=timezone.utc)

        # November: 1st Sunday at 09:00 UTC (02:00 PDT)
        nov1_wd = date(year, 11, 1).weekday()
        first_sun_nov = 1 + (6 - nov1_wd) % 7
        end_utc = datetime(year, 11, first_sun_nov, 9, 0, 0, tzinfo=timezone.utc)
        return start_utc, end_utc

    def fromutc(self, dt: datetime) -> datetime:
        if dt.tzinfo is not self:
            raise ValueError("dt.tzinfo is not self")
        utc_dt = dt.replace(tzinfo=timezone.utc)
        start_utc, end_utc = self._dst_bounds_utc(utc_dt.year)
        offset_hours = -7 if (start_utc <= utc_dt < end_utc) else -8
        return (utc_dt + timedelta(hours=offset_hours)).replace(tzinfo=self)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(hours=-8)
        # Month-level fast path + transition-day exact check
        if dt.month in (1, 2, 12):
            return timedelta(hours=-8)
        if dt.month in (4, 5, 6, 7, 8, 9, 10):
            return timedelta(hours=-7)
        mar1_wd = date(dt.year, 3, 1).weekday()
        second_sun_mar = 8 + (6 - mar1_wd) % 7
        if dt.month == 3:
            naive = dt.replace(tzinfo=None)
            return (
                timedelta(hours=-7)
                if naive >= datetime(dt.year, 3, second_sun_mar, 2, 0, 0)
                else timedelta(hours=-8)
            )
        nov1_wd = date(dt.year, 11, 1).weekday()
        first_sun_nov = 1 + (6 - nov1_wd) % 7
        naive = dt.replace(tzinfo=None)
        return (
            timedelta(hours=-8)
            if naive >= datetime(dt.year, 11, first_sun_nov, 2, 0, 0)
            else timedelta(hours=-7)
        )

    def dst(self, dt: datetime | None) -> timedelta:
        return (
            timedelta(hours=1)
            if self.utcoffset(dt) == timedelta(hours=-7)
            else timedelta(0)
        )

    def tzname(self, dt: datetime | None) -> str:
        return "PDT" if self.dst(dt) else "PST"


def get_pacific_tz() -> tzinfo:
    """Return ``America/Los_Angeles`` tzinfo with pure-stdlib US DST fallback."""
    try:
        return ZoneInfo("America/Los_Angeles")
    except (ZoneInfoNotFoundError, KeyError, Exception):
        return _USPacificFallbackTz()


def _format_utc_iso(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_to_utc(ts: datetime | str | None) -> datetime:
    if ts is None:
        return datetime.now(timezone.utc)
    if isinstance(ts, datetime):
        return ts.astimezone(timezone.utc) if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _month_bounds_in_tz(now_utc: datetime, target_tz: tzinfo) -> tuple[str, str]:
    """Return ``(start_utc_iso, end_utc_iso)`` for the natural month of ``now_utc`` in ``target_tz``."""
    local_now = now_utc.astimezone(target_tz)
    y, m = local_now.year, local_now.month
    next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)

    local_start = datetime(y, m, 1, 0, 0, 0, tzinfo=target_tz)
    local_end = datetime(next_y, next_m, 1, 0, 0, 0, tzinfo=target_tz)
    return _format_utc_iso(local_start), _format_utc_iso(local_end)


def estimate_cost_usd(
    provider: str,
    model: str,
    input_tokens: int,
    cached_tokens: int = 0,
    output_tokens: int = 0,
) -> float:
    """Conservative upper-bound USD cost estimator (thinking tokens billed as output)."""
    prov = (provider or "").strip().lower()
    low_model = (model or "").strip().lower()

    in_tok = max(0, int(input_tokens))
    cache_tok = max(0, min(in_tok, int(cached_tokens)))
    uncached_tok = max(0, in_tok - cache_tok)
    out_tok = max(0, int(output_tokens))

    if prov == "gemini":
        is_pro = any(k in low_model for k in ("pro", "ultra", "neon"))
        if is_pro:
            in_rate, cache_rate, out_rate = 2.50, 0.625, 15.00
        else:
            in_rate, cache_rate, out_rate = 0.30, 0.075, 2.50
    elif prov == "openai":
        is_mini = any(k in low_model for k in ("mini", "nano", "sol"))
        if is_mini:
            in_rate, cache_rate, out_rate = 0.40, 0.10, 1.60
        else:
            in_rate, cache_rate, out_rate = 2.50, 0.625, 12.00
    else:
        # Domestic (DeepSeek / Qwen / GLM)
        in_rate, cache_rate, out_rate = 0.30, 0.07, 1.10

    usd = (
        uncached_tok * in_rate
        + cache_tok * cache_rate
        + out_tok * out_rate
    ) / 1_000_000.0
    return round(usd, 8)


def estimate_preflight_usd(
    provider: str,
    model: str,
    prompt_text: str,
    max_output_tokens: int = 2048,
) -> float:
    """Conservative pre-flight upper-bound USD reserve prior to dispatching HTTP request."""
    est_in_tokens = max(1, len((prompt_text or "").encode("utf-8")) // 3)
    capped_out = max(128, min(int(max_output_tokens), 16384))
    return estimate_cost_usd(
        provider=provider,
        model=model,
        input_tokens=est_in_tokens,
        cached_tokens=0,
        output_tokens=capped_out,
    )


class SpendLedger:
    """SQLite WAL monthly spend tracker with dual UTC / America_Los_Angeles cap guard."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._pacific_tz = get_pacific_tz()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS api_spend (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts_utc TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        model TEXT NOT NULL,
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        cached_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        est_usd REAL NOT NULL DEFAULT 0.0,
                        caller_scope TEXT NOT NULL DEFAULT 'butler'
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_api_spend_provider_ts
                    ON api_spend(provider, ts_utc);
                    """
                )
            finally:
                conn.close()

    def record_spend(
        self,
        *,
        provider: str,
        model: str,
        input_tokens: int,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        est_usd: float | None = None,
        caller_scope: str = "butler",
        ts_utc: datetime | str | None = None,
    ) -> float:
        """Record an API call's token usage and USD cost into ``api_spend``."""
        norm_provider = (provider or "").strip().lower()
        if not norm_provider:
            raise ValueError("provider must be non-empty")
        scope = (caller_scope or "butler").strip().lower()
        if scope not in _VALID_CALLER_SCOPES:
            raise ValueError(
                f"caller_scope must be one of {sorted(_VALID_CALLER_SCOPES)}, got {caller_scope!r}"
            )

        in_tok = max(0, int(input_tokens))
        cache_tok = max(0, int(cached_tokens))
        out_tok = max(0, int(output_tokens))
        usd = (
            float(est_usd)
            if est_usd is not None
            else estimate_cost_usd(norm_provider, model, in_tok, cache_tok, out_tok)
        )
        usd = max(0.0, usd)
        iso_ts = _format_utc_iso(_parse_to_utc(ts_utc))

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO api_spend (
                        ts_utc, provider, model, input_tokens, cached_tokens,
                        output_tokens, est_usd, caller_scope
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        iso_ts,
                        norm_provider,
                        str(model or ""),
                        in_tok,
                        cache_tok,
                        out_tok,
                        usd,
                        scope,
                    ),
                )
            finally:
                conn.close()
        return usd

    def get_month_window_totals_usd(
        self,
        provider: str,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[float, float]:
        """Return ``(utc_month_sum, pacific_month_sum)`` in USD for ``provider``."""
        norm_provider = (provider or "").strip().lower()
        ref_utc = _parse_to_utc(now_utc)
        utc_start, utc_end = _month_bounds_in_tz(ref_utc, timezone.utc)
        pt_start, pt_end = _month_bounds_in_tz(ref_utc, self._pacific_tz)

        with self._lock:
            conn = self._connect()
            try:
                row_utc = conn.execute(
                    "SELECT COALESCE(SUM(est_usd), 0.0) FROM api_spend WHERE provider = ? AND ts_utc >= ? AND ts_utc < ?;",
                    (norm_provider, utc_start, utc_end),
                ).fetchone()
                row_pt = conn.execute(
                    "SELECT COALESCE(SUM(est_usd), 0.0) FROM api_spend WHERE provider = ? AND ts_utc >= ? AND ts_utc < ?;",
                    (norm_provider, pt_start, pt_end),
                ).fetchone()
            finally:
                conn.close()

        utc_sum = float(row_utc[0] if row_utc and row_utc[0] is not None else 0.0)
        pt_sum = float(row_pt[0] if row_pt and row_pt[0] is not None else 0.0)
        return round(utc_sum, 8), round(pt_sum, 8)

    def get_month_spend_usd(
        self,
        provider: str,
        *,
        now_utc: datetime | None = None,
    ) -> float:
        """Strict cross-timezone monthly spend: ``max(utc_month_sum, pt_month_sum)``."""
        utc_sum, pt_sum = self.get_month_window_totals_usd(provider, now_utc=now_utc)
        return max(utc_sum, pt_sum)

    @staticmethod
    def default_cap_for_provider(provider: str) -> float:
        prov = (provider or "").strip().lower()
        if prov == "gemini":
            return DEFAULT_GEMINI_MONTHLY_CAP_USD
        if prov == "openai":
            return DEFAULT_OPENAI_MONTHLY_CAP_USD
        return DEFAULT_DOMESTIC_MONTHLY_CAP_USD

    def can_spend(
        self,
        provider: str,
        reserve_usd: float = 0.0,
        monthly_cap_usd: float | None = None,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[bool, float]:
        """Pre-flight soft-circuit-breaker check returning ``(allowed, current_month_usd)``."""
        cap = (
            float(monthly_cap_usd)
            if monthly_cap_usd is not None
            else self.default_cap_for_provider(provider)
        )
        spent = self.get_month_spend_usd(provider, now_utc=now_utc)
        if cap <= 0.0:
            return False, spent
        eff_reserve = max(0.0, float(reserve_usd))
        allowed = (spent < cap) and ((spent + eff_reserve) <= cap)
        return allowed, spent


def _resolve_proxy_dict(
    *,
    proxy_url: str | None = None,
    env: Mapping[str, str] | None = None,
    overseas: bool = True,
) -> dict[str, str] | None:
    """Resolve explicit/env/system HTTP(S) proxy mapping."""
    src = env if env is not None else os.environ
    if not overseas:
        dom_proxy = (src.get("DOMESTIC_PROXY") or "").strip()
        return {"http": dom_proxy, "https": dom_proxy} if dom_proxy else {}

    explicit = (proxy_url or "").strip()
    if not explicit:
        for key in (
            "HTTPS_PROXY",
            "https_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "ALL_PROXY",
            "all_proxy",
            "GMAIL_PROXY",
        ):
            val = (src.get(key) or "").strip()
            if val:
                explicit = val
                break

    if explicit:
        return {"http": explicit, "https": explicit}

    sys_proxies = urllib.request.getproxies()
    if sys_proxies:
        return sys_proxies
    return None


class _NoModelRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is not permission to send a provider credential to a new endpoint."""

    def redirect_request(self, *args, **kwargs):
        return None


def _post_json_with_proxy_compat(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    provider: str,
    timeout_sec: float = 90.0,
    proxy_url: str | None = None,
    env: Mapping[str, str] | None = None,
    overseas: bool = True,
) -> dict[str, Any]:
    """Execute JSON POST supporting system/env HTTP(S) proxy with direct/proxy fallback."""
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    proxies = _resolve_proxy_dict(proxy_url=proxy_url, env=env, overseas=overseas)

    opener_candidates: list[urllib.request.OpenerDirector] = []
    if proxies is not None:
        opener_candidates.append(
            urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoModelRedirect())
        )
        if proxies:
            # Fallback to direct if local proxy port is closed
            opener_candidates.append(
                urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoModelRedirect())
            )
    else:
        opener_candidates.append(urllib.request.build_opener(_NoModelRedirect()))

    last_net_err: Exception | None = None
    for idx, opener in enumerate(opener_candidates):
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        # Use tight connect/response timeout on primary attempt if a fallback opener exists
        attempt_timeout = (
            min(timeout_sec, 12.0) if (idx == 0 and len(opener_candidates) > 1) else timeout_sec
        )
        try:
            with opener.open(req, timeout=attempt_timeout) as resp:
                raw_bytes = resp.read()
            text = raw_bytes.decode("utf-8", errors="replace")
            try:
                parsed = json.loads(text)
            except Exception as exc:
                raise WatergateUnavailable(
                    f"Malformed JSON response from {provider}: {text[:200]}",
                    provider=provider,
                ) from exc
            if not isinstance(parsed, dict):
                raise WatergateUnavailable(
                    f"Unexpected non-object JSON response from {provider}",
                    provider=provider,
                )
            return parsed
        except urllib.error.HTTPError as he:
            err_body = ""
            try:
                err_body = he.read().decode("utf-8", errors="replace")[:260]
            except Exception:
                err_body = str(he)
            raise WatergateUnavailable(
                f"HTTP {he.code}: {err_body}",
                provider=provider,
                status_code=he.code,
                recoverable=True,
            ) from he
        except (urllib.error.URLError, TimeoutError, OSError) as net_err:
            last_net_err = net_err
            continue

    raise WatergateUnavailable(
        f"Network unreachable ({last_net_err})",
        provider=provider,
        recoverable=True,
    ) from last_net_err


class OpenAIResponsesTransport:
    """Pure ``urllib.request`` client for OpenAI ``POST /v1/responses``."""

    DEFAULT_ENDPOINT = "https://api.openai.com/v1/responses"

    def __init__(
        self,
        *,
        endpoint: str = DEFAULT_ENDPOINT,
        proxy_url: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.proxy_url = proxy_url
        self.env = env

    @staticmethod
    def resolve_key(
        api_key: str | None = None,
        *,
        env: Mapping[str, str] | None = None,
        prefer_bounty: bool = True,
    ) -> str:
        if api_key and api_key.strip():
            return api_key.strip()
        src = env if env is not None else os.environ
        order = (
            ("OPENAI_BOUNTY_API_KEY", "OPENAI_API_KEY")
            if prefer_bounty
            else ("OPENAI_API_KEY", "OPENAI_BOUNTY_API_KEY")
        )
        for key_name in order:
            val = (src.get(key_name) or "").strip()
            if val:
                return val
        return ""

    @staticmethod
    def build_payload(
        *,
        model: str,
        user_message: str,
        system_instruction: str = "",
        effort: str = "medium",
        contract: SchemaContract | None = None,
        max_output_tokens: int = 4096,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "input": user_message,
            "max_output_tokens": max(64, int(max_output_tokens)),
        }
        if system_instruction.strip():
            payload["instructions"] = system_instruction.strip()

        eff_norm = (effort or "").strip().lower()
        if eff_norm:
            # OpenAI /v1/responses accepts low | medium | high
            mapped_effort = "high" if eff_norm == "xhigh" else eff_norm
            if mapped_effort in ("low", "medium", "high"):
                payload["reasoning"] = {"effort": mapped_effort}

        if contract is not None:
            safe_name = _SAFE_SCHEMA_NAME_RE.sub("_", contract.name)[:64] or "response"
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": safe_name,
                    "strict": True,
                    "schema": contract.to_openai_strict_schema(),
                }
            }
        return payload

    @staticmethod
    def parse_response(
        resp_data: dict[str, Any],
        *,
        fallback_model: str = "",
    ) -> tuple[str, str, int, int, int]:
        """Return ``(output_text, model, input_tokens, cached_tokens, output_tokens)``."""
        chunks: list[str] = []
        output_items = resp_data.get("output")
        if isinstance(output_items, list):
            for item in output_items:
                if not isinstance(item, dict):
                    continue
                content_list = item.get("content")
                if not isinstance(content_list, list):
                    continue
                for part in content_list:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type", "")
                    if ptype == "refusal":
                        refusal_msg = str(part.get("refusal") or "Model refused request")
                        raise WatergateUnavailable(
                            f"OpenAI model refusal: {refusal_msg}",
                            provider="openai",
                        )
                    if ptype in ("output_text", "text") and isinstance(part.get("text"), str):
                        chunks.append(part["text"])

        if chunks:
            text = "".join(chunks).strip()
        elif isinstance(resp_data.get("output_text"), str):
            text = resp_data["output_text"].strip()
        else:
            text = ""

        usage = resp_data.get("usage") if isinstance(resp_data.get("usage"), dict) else {}
        in_tok = int(usage.get("input_tokens", 0) or 0)
        in_details = (
            usage.get("input_tokens_details")
            if isinstance(usage.get("input_tokens_details"), dict)
            else {}
        )
        cached_tok = int(in_details.get("cached_tokens", 0) or 0)
        out_tok = int(usage.get("output_tokens", 0) or 0)
        resolved_model = str(resp_data.get("model") or fallback_model or "")
        return text, resolved_model, in_tok, cached_tok, out_tok

    def call(
        self,
        *,
        model: str,
        user_message: str,
        system_instruction: str = "",
        api_key: str | None = None,
        prefer_bounty_key: bool = True,
        effort: str = "medium",
        contract: SchemaContract | None = None,
        max_output_tokens: int = 4096,
        timeout_sec: float = 90.0,
        ledger: SpendLedger | None = None,
        caller_scope: str = "butler",
    ) -> WatergateResponse:
        key = self.resolve_key(api_key, env=self.env, prefer_bounty=prefer_bounty_key)
        if not key:
            raise WatergateUnavailable("Missing OpenAI API key", provider="openai")

        payload = self.build_payload(
            model=model,
            user_message=user_message,
            system_instruction=system_instruction,
            effort=effort,
            contract=contract,
            max_output_tokens=max_output_tokens,
        )
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": "JarvisCore/1.0",
        }
        t0 = time.perf_counter()
        resp_data = _post_json_with_proxy_compat(
            self.endpoint,
            headers,
            payload,
            provider="openai",
            timeout_sec=timeout_sec,
            proxy_url=self.proxy_url,
            env=self.env,
            overseas=True,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        text, resp_model, in_tok, cached_tok, out_tok = self.parse_response(
            resp_data, fallback_model=model
        )
        est_usd = estimate_cost_usd("openai", resp_model, in_tok, cached_tok, out_tok)
        if ledger is not None:
            est_usd = ledger.record_spend(
                provider="openai",
                model=resp_model,
                input_tokens=in_tok,
                cached_tokens=cached_tok,
                output_tokens=out_tok,
                est_usd=est_usd,
                caller_scope=caller_scope,
            )

        parsed = contract.validate(text) if contract is not None else None
        return WatergateResponse(
            text=text,
            parsed=parsed,
            provider="openai",
            model=resp_model,
            input_tokens=in_tok,
            cached_tokens=cached_tok,
            output_tokens=out_tok,
            est_usd=est_usd,
            latency_ms=elapsed_ms,
        )


class GeminiRestTransport:
    """Pure ``urllib.request`` client for Gemini ``v1beta/models/{model}:generateContent``."""

    DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
    _EFFORT_BUDGETS: dict[str, int] = {
        "minimal": 0,
        "low": 512,
        "medium": 2048,
        "high": 8192,
        "xhigh": 16384,
    }

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        proxy_url: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.proxy_url = proxy_url
        self.env = env

    def build_url(self, model: str) -> str:
        clean_model = model.strip()
        if clean_model.startswith("models/"):
            clean_model = clean_model[len("models/") :]
        url = f"{self.base_url}/models/{clean_model}:generateContent"
        if "key=" in url.lower():
            raise ValueError("Security violation: Gemini API key must NEVER appear in URL")
        return url

    @staticmethod
    def build_headers(api_key: str) -> dict[str, str]:
        """Build HTTP headers placing ``x-goog-api-key`` strictly in headers (never URL)."""
        return {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key.strip(),
            "User-Agent": "JarvisCore/1.0",
        }

    @classmethod
    def build_payload(
        cls,
        *,
        user_message: str,
        system_instruction: str = "",
        effort: str = "medium",
        contract: SchemaContract | None = None,
        max_output_tokens: int = 4096,
        temperature: float = 0.2,
        thinking_budget: int | None = None,
    ) -> dict[str, Any]:
        gen_cfg: dict[str, Any] = {
            "maxOutputTokens": max(64, int(max_output_tokens)),
            "temperature": float(temperature),
        }
        budget = (
            thinking_budget
            if thinking_budget is not None
            else cls._EFFORT_BUDGETS.get((effort or "").strip().lower())
        )
        if budget is not None:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": int(budget)}

        if contract is not None:
            gen_cfg["responseMimeType"] = "application/json"
            gen_cfg["responseSchema"] = contract.to_gemini_response_schema()

        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_message}],
                }
            ],
            "generationConfig": gen_cfg,
        }
        if system_instruction.strip():
            payload["systemInstruction"] = {
                "parts": [{"text": system_instruction.strip()}]
            }
        return payload

    @staticmethod
    def parse_response(resp_data: dict[str, Any]) -> tuple[str, int, int, int]:
        """Return ``(text, input_tokens, cached_tokens, output_plus_thought_tokens)``."""
        candidates = resp_data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            block_reason = (resp_data.get("promptFeedback") or {}).get("blockReason")
            raise WatergateUnavailable(
                f"Gemini returned no candidates (blockReason={block_reason!r})",
                provider="gemini",
            )

        first = candidates[0] if isinstance(candidates[0], dict) else {}
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []

        text_chunks: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("thought") is True:
                continue
            if isinstance(part.get("text"), str):
                text_chunks.append(part["text"])

        text = "".join(text_chunks).strip()
        usage_meta = (
            resp_data.get("usageMetadata")
            if isinstance(resp_data.get("usageMetadata"), dict)
            else {}
        )
        prompt_tok = int(usage_meta.get("promptTokenCount", 0) or 0)
        cached_tok = int(usage_meta.get("cachedContentTokenCount", 0) or 0)
        cand_tok = int(usage_meta.get("candidatesTokenCount", 0) or 0)
        thought_tok = int(usage_meta.get("thoughtsTokenCount", 0) or 0)
        # Conservatively bill both candidatesTokenCount and thoughtsTokenCount as output
        total_out_tok = cand_tok + thought_tok
        return text, prompt_tok, cached_tok, total_out_tok

    def call(
        self,
        *,
        model: str,
        user_message: str,
        system_instruction: str = "",
        api_key: str | None = None,
        effort: str = "medium",
        contract: SchemaContract | None = None,
        max_output_tokens: int = 4096,
        temperature: float = 0.2,
        thinking_budget: int | None = None,
        timeout_sec: float = 90.0,
        ledger: SpendLedger | None = None,
        caller_scope: str = "butler",
    ) -> WatergateResponse:
        src = self.env if self.env is not None else os.environ
        key = (api_key or src.get("GEMINI_API_KEY") or "").strip()
        if not key:
            raise WatergateUnavailable("Missing GEMINI_API_KEY", provider="gemini")

        url = self.build_url(model)
        headers = self.build_headers(key)
        payload = self.build_payload(
            user_message=user_message,
            system_instruction=system_instruction,
            effort=effort,
            contract=contract,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            thinking_budget=thinking_budget,
        )

        t0 = time.perf_counter()
        resp_data = _post_json_with_proxy_compat(
            url,
            headers,
            payload,
            provider="gemini",
            timeout_sec=timeout_sec,
            proxy_url=self.proxy_url,
            env=self.env,
            overseas=True,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        text, in_tok, cached_tok, out_tok = self.parse_response(resp_data)
        est_usd = estimate_cost_usd("gemini", model, in_tok, cached_tok, out_tok)
        if ledger is not None:
            est_usd = ledger.record_spend(
                provider="gemini",
                model=model,
                input_tokens=in_tok,
                cached_tokens=cached_tok,
                output_tokens=out_tok,
                est_usd=est_usd,
                caller_scope=caller_scope,
            )

        parsed = contract.validate(text) if contract is not None else None
        return WatergateResponse(
            text=text,
            parsed=parsed,
            provider="gemini",
            model=model,
            input_tokens=in_tok,
            cached_tokens=cached_tok,
            output_tokens=out_tok,
            est_usd=est_usd,
            latency_ms=elapsed_ms,
        )


class DomesticChatTransport:
    """Pure ``urllib.request`` OpenAI-compatible ``/chat/completions`` standby client."""

    DEFAULT_BASE_URL = "https://api.deepseek.com/v1"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        proxy_url: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._explicit_base_url = base_url
        self.proxy_url = proxy_url
        self.env = env

    def _resolve_endpoint(self) -> str:
        src = self.env if self.env is not None else os.environ
        base = (
            self._explicit_base_url
            or src.get("DOMESTIC_BASE_URL")
            or self.DEFAULT_BASE_URL
        ).rstrip("/")
        return f"{base}/chat/completions"

    def call(
        self,
        *,
        model: str = "deepseek-chat",
        user_message: str,
        system_instruction: str = "",
        api_key: str | None = None,
        contract: SchemaContract | None = None,
        max_output_tokens: int = 4096,
        temperature: float = 0.2,
        timeout_sec: float = 90.0,
        ledger: SpendLedger | None = None,
        caller_scope: str = "butler",
    ) -> WatergateResponse:
        src = self.env if self.env is not None else os.environ
        key = (api_key or src.get("DOMESTIC_API_KEY") or "").strip()
        if not key:
            raise WatergateUnavailable("Missing DOMESTIC_API_KEY", provider="domestic")

        eff_model = (model or src.get("DOMESTIC_MODEL") or "deepseek-chat").strip()
        from core.api_catalog import chat_options, resolve_model
        url = self._resolve_endpoint()
        reasoning = eff_model == "deepseek-reasoner"
        eff_model = resolve_model(url.removesuffix("/chat/completions"), eff_model, key)
        sys_msg = system_instruction.strip()
        if contract is not None:
            schema_hint = json.dumps(contract.schema, ensure_ascii=False)
            json_guard = (
                f"请严格输出合法的 JSON 对象并完全匹配以下 JSON Schema（禁止输出额外字段或解释）：\n{schema_hint}"
            )
            sys_msg = f"{sys_msg}\n\n{json_guard}".strip()

        messages: list[dict[str, str]] = []
        if sys_msg:
            messages.append({"role": "system", "content": sys_msg})
        messages.append({"role": "user", "content": user_message})

        payload: dict[str, Any] = {
            "model": eff_model,
            "messages": messages,
            "temperature": float(temperature),
            "max_tokens": max(64, int(max_output_tokens)),
            **chat_options(url, eff_model, reasoning=reasoning),
        }
        if contract is not None:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": "JarvisCore/1.0",
        }
        t0 = time.perf_counter()
        resp_data = _post_json_with_proxy_compat(
            url,
            headers,
            payload,
            provider="domestic",
            timeout_sec=timeout_sec,
            proxy_url=self.proxy_url,
            env=self.env,
            overseas=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        choices = resp_data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise WatergateUnavailable(
                "Domestic endpoint returned empty choices", provider="domestic"
            )
        msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
        text = str((msg or {}).get("content") or "").strip()

        usage = resp_data.get("usage") if isinstance(resp_data.get("usage"), dict) else {}
        in_tok = int(usage.get("prompt_tokens", 0) or 0)
        cached_tok = int(
            usage.get("prompt_cache_hit_tokens")
            or (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            or 0
        )
        out_tok = int(usage.get("completion_tokens", 0) or 0)

        est_usd = estimate_cost_usd("domestic", eff_model, in_tok, cached_tok, out_tok)
        if ledger is not None:
            est_usd = ledger.record_spend(
                provider="domestic",
                model=eff_model,
                input_tokens=in_tok,
                cached_tokens=cached_tok,
                output_tokens=out_tok,
                est_usd=est_usd,
                caller_scope=caller_scope,
            )

        parsed = contract.validate(text) if contract is not None else None
        return WatergateResponse(
            text=text,
            parsed=parsed,
            provider="domestic",
            model=eff_model,
            input_tokens=in_tok,
            cached_tokens=cached_tok,
            output_tokens=out_tok,
            est_usd=est_usd,
            latency_ms=elapsed_ms,
        )


_CLI_ONLY_ALIASES = frozenset(
    {
        "gpt-6.2-sol",
        "gpt-6.2-astra",
        "hydrogen",
        "carbon",
        "neon",
        "argon",
    }
)


class ApiWatergate:
    """Unified API Watergate with soft-cap precheck and clean CLI fallback handoff."""

    def __init__(
        self,
        ledger: SpendLedger | None = None,
        *,
        env: Mapping[str, str] | None = None,
        caller_scope: str = "butler",
        gemini_monthly_cap_usd: float | None = None,
        openai_monthly_cap_usd: float | None = None,
        domestic_monthly_cap_usd: float | None = None,
        prefer_bounty_openai_key: bool | None = None,
        proxy_url: str | None = None,
        openai_transport: OpenAIResponsesTransport | None = None,
        gemini_transport: GeminiRestTransport | None = None,
        domestic_transport: DomesticChatTransport | None = None,
    ) -> None:
        self.ledger = ledger
        self._env = env
        self.caller_scope = (caller_scope or "butler").strip().lower()
        self.prefer_bounty_openai_key = (
            prefer_bounty_openai_key
            if prefer_bounty_openai_key is not None
            else (self.caller_scope == "worker")
        )
        self._gemini_cap = gemini_monthly_cap_usd
        self._openai_cap = openai_monthly_cap_usd
        self._domestic_cap = domestic_monthly_cap_usd

        self.openai_transport = openai_transport or OpenAIResponsesTransport(
            proxy_url=proxy_url, env=env
        )
        self.gemini_transport = gemini_transport or GeminiRestTransport(
            proxy_url=proxy_url, env=env
        )
        self.domestic_transport = domestic_transport or DomesticChatTransport(
            proxy_url=proxy_url, env=env
        )

    def _env_map(self) -> Mapping[str, str]:
        return self._env if self._env is not None else os.environ

    def get_monthly_cap_usd(self, provider: str) -> float:
        prov = (provider or "").strip().lower()
        env_src = self._env_map()
        if prov == "gemini":
            if self._gemini_cap is not None:
                return float(self._gemini_cap)
            raw = (env_src.get("GEMINI_MONTHLY_BUDGET_USD") or "").strip()
            return float(raw) if raw else DEFAULT_GEMINI_MONTHLY_CAP_USD
        if prov == "openai":
            if self._openai_cap is not None:
                return float(self._openai_cap)
            raw = (env_src.get("OPENAI_MONTHLY_BUDGET_USD") or "").strip()
            return float(raw) if raw else DEFAULT_OPENAI_MONTHLY_CAP_USD
        if self._domestic_cap is not None:
            return float(self._domestic_cap)
        raw = (env_src.get("DOMESTIC_MONTHLY_BUDGET_USD") or "").strip()
        return float(raw) if raw else DEFAULT_DOMESTIC_MONTHLY_CAP_USD

    def resolve_api_key(
        self,
        provider: str,
        *,
        prefer_bounty: bool | None = None,
    ) -> str:
        prov = (provider or "").strip().lower()
        env_src = self._env_map()
        if prov == "openai":
            bounty = (
                prefer_bounty
                if prefer_bounty is not None
                else self.prefer_bounty_openai_key
            )
            return OpenAIResponsesTransport.resolve_key(
                env=env_src, prefer_bounty=bounty
            )
        if prov == "gemini":
            return (env_src.get("GEMINI_API_KEY") or "").strip()
        if prov == "domestic":
            return (env_src.get("DOMESTIC_API_KEY") or "").strip()
        return ""

    def checkout_api_key_for_cli(
        self,
        provider: str = "openai",
        *,
        reserve_usd: float = 0.05,
        prefer_bounty: bool | None = None,
    ) -> str | None:
        """Return an active API key for local agentic CLI injection if within monthly cap."""
        key = self.resolve_api_key(provider, prefer_bounty=prefer_bounty)
        if not key:
            return None
        if self.ledger is not None:
            cap = self.get_monthly_cap_usd(provider)
            allowed, _spent = self.ledger.can_spend(provider, reserve_usd, cap)
            if not allowed:
                return None
        return key

    def resolve_api_model(
        self,
        provider: str,
        requested_model: str | None = None,
        *,
        is_deep: bool = False,
        is_fast: bool = False,
    ) -> str:
        """Map abstract tier or CLI-only model aliases to valid REST API model IDs."""
        prov = (provider or "").strip().lower()
        env_src = self._env_map()
        req = (requested_model or "").strip()
        low = req.lower()

        is_cli_alias = (not req) or (low in _CLI_ONLY_ALIASES) or any(
            alias in low for alias in ("hydrogen", "carbon", "neon", "argon", "6.2-sol", "6.2-astra")
        )

        if not is_cli_alias:
            return req

        if prov == "gemini":
            if is_fast and not is_deep:
                return (env_src.get("GEMINI_API_FAST_MODEL") or "gemini-2.5-flash").strip()
            return (env_src.get("GEMINI_API_PRO_MODEL") or "gemini-2.5-pro").strip()

        if prov == "openai":
            if is_deep or "astra" in low:
                return (env_src.get("OPENAI_API_DEEP_MODEL") or "gpt-6.2-astra").strip()
            return (env_src.get("OPENAI_API_GO_MODEL") or "gpt-6.2-sol").strip()

        return (env_src.get("DOMESTIC_MODEL") or "deepseek-chat").strip()

    def infer(
        self,
        *,
        provider: str,
        model: str | None = None,
        user_message: str,
        system_instruction: str = "",
        effort: str = "medium",
        contract: SchemaContract | None = None,
        max_output_tokens: int = 4096,
        temperature: float = 0.2,
        timeout_sec: float = 90.0,
        is_deep: bool = False,
        is_fast: bool = False,
        prefer_bounty_key: bool | None = None,
    ) -> WatergateResponse:
        """Execute synchronous HTTP inference with pre-flight soft-cap protection."""
        prov = (provider or "").strip().lower()
        if prov not in ("openai", "gemini", "domestic"):
            raise WatergateUnavailable(
                f"Provider {prov!r} is not served by HTTP Watergate",
                provider=prov,
            )

        api_key = self.resolve_api_key(prov, prefer_bounty=prefer_bounty_key)
        if not api_key:
            raise WatergateUnavailable(
                f"No API key configured for {prov}", provider=prov
            )

        eff_model = self.resolve_api_model(
            prov, model, is_deep=is_deep, is_fast=is_fast
        )
        combined_prompt = f"{system_instruction}\n{user_message}"
        reserve_usd = estimate_preflight_usd(
            prov, eff_model, combined_prompt, max_output_tokens=max_output_tokens
        )

        if self.ledger is not None:
            cap = self.get_monthly_cap_usd(prov)
            allowed, spent = self.ledger.can_spend(prov, reserve_usd, cap)
            if not allowed:
                raise WatergateUnavailable(
                    f"Monthly soft cap triggered for {prov}: spent=${spent:.4f} + reserve=${reserve_usd:.4f} > cap=${cap:.2f}",
                    provider=prov,
                )

        if prov == "openai":
            return self.openai_transport.call(
                model=eff_model,
                user_message=user_message,
                system_instruction=system_instruction,
                api_key=api_key,
                prefer_bounty_key=(
                    prefer_bounty_key
                    if prefer_bounty_key is not None
                    else self.prefer_bounty_openai_key
                ),
                effort=effort,
                contract=contract,
                max_output_tokens=max_output_tokens,
                timeout_sec=timeout_sec,
                ledger=self.ledger,
                caller_scope=self.caller_scope,
            )

        if prov == "gemini":
            return self.gemini_transport.call(
                model=eff_model,
                user_message=user_message,
                system_instruction=system_instruction,
                api_key=api_key,
                effort=effort,
                contract=contract,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                timeout_sec=timeout_sec,
                ledger=self.ledger,
                caller_scope=self.caller_scope,
            )

        return self.domestic_transport.call(
            model=eff_model,
            user_message=user_message,
            system_instruction=system_instruction,
            api_key=api_key,
            contract=contract,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            timeout_sec=timeout_sec,
            ledger=self.ledger,
            caller_scope=self.caller_scope,
        )

    async def infer_async(self, **kwargs: Any) -> WatergateResponse:
        """Non-blocking async wrapper dispatching ``infer`` onto a worker thread."""
        return await asyncio.to_thread(self.infer, **kwargs)
