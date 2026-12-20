"""Per-request reservations in the existing SpendLedger, for opted-in API takeover."""

from __future__ import annotations

import asyncio
import hashlib
import re
import socket
import sqlite3
import ssl
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Callable, Mapping
from urllib.error import HTTPError, URLError

from core.watergate import SpendLedger, _format_utc_iso, _month_bounds_in_tz


class FailoverDenied(RuntimeError):
    """An actionable reason safe to display. Never pass through a provider's body."""


def _positive(value) -> Decimal:
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 < amount <= 1_000_000_000:
            return amount
    except (ValueError, InvalidOperation):
        pass
    raise FailoverDenied("请先核对备用 API 的月限额、任务限额和模型单价。")


@dataclass(frozen=True)
class _Budget:
    ledger: SpendLedger
    provider: str
    model: str
    task: str
    monthly: Decimal
    per_task: Decimal
    input_rate: Decimal
    output_rate: Decimal
    credential_tag: str
    effort: str
    revalidate: Callable[[], bool] | None

    def cost(self, inputs: int, outputs: int) -> Decimal:
        # Use the approved maximum rates, including for cached and reasoning tokens.
        total = (inputs * self.input_rate + outputs * self.output_rate) / 1_000_000
        return total.quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)

    def prepare(self, protocol, url, headers, payload, model, api_key):
        """Recheck the final wire destination, key, requested model and chargeable features."""
        tag = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
        if model != self.model or protocol != self.provider or tag != self.credential_tag:
            raise FailoverDenied("备用 API 连接或模型已更改，请重新确认。")
        if self.provider == "gemini":
            name = model.removeprefix("models/")
            valid = (
                headers.get("x-goog-api-key") == api_key
                and url == f"https://generativelanguage.googleapis.com/v1beta/models/{name}:generateContent"
                and all(set(tool) == {"functionDeclarations"} for tool in payload.get("tools", ()))
                and all("fileData" not in part and "inlineData" not in part
                        for turn in payload["contents"] for part in turn["parts"])
            )
            gen = payload["generationConfig"] = dict(payload["generationConfig"])
            valid = valid and gen.get("candidateCount", 1) == 1 and not gen.get("responseModalities")
            gen.pop("thinkingConfig", None)
            if self.effort:
                gen["thinkingConfig"] = {"thinkingLevel": self.effort.upper()}
            return_limit = gen.get("maxOutputTokens")
        else:
            valid = (
                url == "https://api.openai.com/v1/chat/completions"
                and headers.get("Authorization") == f"Bearer {api_key}" and payload.get("model") == model
                and payload.get("n", 1) == 1 and not payload.get("modalities")
                and all(tool.get("type") == "function" for tool in payload.get("tools", ()))
                and all(not isinstance(turn.get("content"), list) for turn in payload["messages"])
            )
            payload.pop("reasoning_effort", None)
            if self.effort:
                payload["reasoning_effort"] = self.effort
            return_limit = payload.get("max_completion_tokens", payload.get("max_tokens"))
        if not valid or type(return_limit) is not int or return_limit <= 0:
            raise FailoverDenied("备用 API 地址、能力或输出上限无法核实，已暂停接管。")
        return return_limit


_CURRENT: ContextVar[_Budget | None] = ContextVar("subscription_api_budget", default=None)


def current_budget() -> _Budget | None:
    return _CURRENT.get()


@contextmanager
def metered_failover(*, ledger, provider, model, task_id, monthly_usd, task_usd,
                     input_per_million, output_per_million, credential_tag, effort="", revalidate=None):
    """Wrap a single runner attempt. asyncio.to_thread carries this across tool iterations."""
    pattern = r"(?:models/)?[A-Za-z0-9][A-Za-z0-9._-]*" if provider == "gemini" else r"[A-Za-z0-9][A-Za-z0-9._-]*"
    if (provider not in ("openai", "gemini") or not isinstance(ledger, SpendLedger)
            or not task_id or not re.fullmatch(pattern, model or "")
            or not re.fullmatch("[0-9a-f]{12}", credential_tag or "")):
        raise FailoverDenied("备用 API 的授权或本机费用账本不可用。")
    if effort not in ("", "minimal", "low", "medium", "high", "xhigh"):
        raise FailoverDenied("备用 API 无法确认支持当前思考档位。")
    value = _Budget(ledger, provider, model, hashlib.sha256(str(task_id).encode("utf-8")).hexdigest(),
                    _positive(monthly_usd), _positive(task_usd), _positive(input_per_million),
                    _positive(output_per_million), credential_tag, effort, revalidate)
    token = _CURRENT.set(value)
    try:
        yield value
    finally:
        _CURRENT.reset(token)


@contextmanager
def _write(ledger):
    # Same SQLite file and transaction for both the reserve and its spend entry.
    try:
        with closing(ledger._connect()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
    except sqlite3.Error as exc:
        raise FailoverDenied("本机费用账本不可用，已暂停自动接管。") from exc


def _reserve(budget, amount):
    with _write(budget.ledger) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS api_failover (
                  spend_id INTEGER PRIMARY KEY REFERENCES api_spend(id),
                  task TEXT NOT NULL, state TEXT NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_api_failover_task ON api_failover(task)")
        now = datetime.now(timezone.utc)
        windows = [_month_bounds_in_tz(now, tz) for tz in (timezone.utc, budget.ledger._pacific_tz)]
        # A process crash can leave an in-flight hold. Never assume a timeout was free.
        if db.execute("""SELECT 1 FROM api_spend s JOIN api_failover f ON s.id=f.spend_id
                WHERE s.provider=? AND s.ts_utc>=? AND (f.state='unknown' OR
                (f.state='pending' AND s.ts_utc<?)) LIMIT 1""",
                (budget.provider, min(w[0] for w in windows), _format_utc_iso(now - timedelta(minutes=5)))).fetchone():
            raise FailoverDenied("备用 API 上次请求的费用待核对，已暂停自动接管。")
        monthly = max(db.execute("""SELECT COALESCE(SUM(est_usd),0) FROM api_spend
                WHERE provider=? AND ts_utc>=? AND ts_utc<?""", (budget.provider, *window)).fetchone()[0]
                      for window in windows)
        task = db.execute("""SELECT COALESCE(SUM(s.est_usd),0) FROM api_spend s
                JOIN api_failover f ON s.id=f.spend_id WHERE s.provider=? AND f.task=?""",
                (budget.provider, budget.task)).fetchone()[0]
        if Decimal(str(round(monthly, 8))) + amount > budget.monthly:
            raise FailoverDenied("备用 API 本月剩余额度不足以完成本次请求。")
        if Decimal(str(round(task, 8))) + amount > budget.per_task:
            raise FailoverDenied("本次请求可能超出单任务费用上限，已暂停接管。")
        row_id = db.execute("""INSERT INTO api_spend(ts_utc, provider, model, est_usd)
                VALUES (?, ?, ?, ?)""",
                (_format_utc_iso(now), budget.provider, budget.model, float(amount))).lastrowid
        db.execute("INSERT INTO api_failover VALUES (?, ?, 'pending')", (row_id, budget.task))
        return row_id


def _usage(provider, data):
    """Reject partial usage. Gemini may bill tool prompt and thinking separately."""
    if not isinstance(data, Mapping):
        return None
    gemini = provider == "gemini"
    counts = data.get("usageMetadata" if gemini else "usage")
    if not isinstance(counts, Mapping):
        return None
    if gemini:
        inputs, outputs = counts.get("promptTokenCount"), counts.get("candidatesTokenCount")
        extra, thoughts = counts.get("toolUsePromptTokenCount", 0), counts.get("thoughtsTokenCount", 0)
        total = counts.get("totalTokenCount")
        # Gemini can omit a zero candidatesTokenCount when a response is filtered.
        if (outputs is None and all(type(n) is int for n in (inputs, extra, thoughts, total))
                and total == inputs + extra + thoughts):
            outputs = 0
    else:
        inputs, outputs = counts.get("prompt_tokens"), counts.get("completion_tokens")
        extra, thoughts, total = 0, 0, counts.get("total_tokens")
    if not all(type(n) is int and 0 <= n <= 2**31 for n in (inputs, outputs, extra, thoughts)) or not inputs:
        return None
    if total is not None and total != inputs + outputs + extra + thoughts:
        return None
    return inputs + extra, outputs + thoughts


def _settle(budget, row_id, usage):
    """Each terminal receipt can settle its original spend entry at most once."""
    with _write(budget.ledger) as db:
        changed = db.execute("UPDATE api_failover SET state=? WHERE spend_id=? AND state='pending'",
                             ("settled" if usage else "unknown", row_id)).rowcount
        if changed and usage:
            db.execute("UPDATE api_spend SET input_tokens=?,output_tokens=?,est_usd=? WHERE id=?",
                       (*usage, float(budget.cost(*usage)), row_id))


@contextmanager
def metered_request(budget, body_bytes, max_tokens, check_cancel):
    # Text only. Include serialized tool definitions and previous tool results.
    # Byte length plus framing is intentionally conservative, never a fixed per-turn fee.
    row_id = _reserve(budget, budget.cost(len(body_bytes) + 512, max_tokens))
    try:
        check_cancel()
        if budget.revalidate is not None and budget.revalidate() is not True:
            raise FailoverDenied("备用 API 授权已变更，请在「我的模型」重新确认。")
        check_cancel()
    except (Exception, asyncio.CancelledError) as exc:
        _settle(budget, row_id, (0, 0))
        if isinstance(exc, (asyncio.CancelledError, FailoverDenied)):
            raise
        raise FailoverDenied("无法确认备用 API 授权，未发送请求。") from None
    try:
        yield lambda data: _settle(budget, row_id, _usage(budget.provider, data))
    except HTTPError as exc:
        exc.close()
        rejected = exc.code in (400, 401, 403, 404, 405, 413, 415, 422, 429)
        _settle(budget, row_id, (0, 0) if rejected else None)
        raise FailoverDenied(f"备用 API 返回 HTTP {exc.code}，未重试。") from None
    except (Exception, asyncio.CancelledError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)):
            _settle(budget, row_id, (0, 0))
            raise FailoverDenied("备用 API 未能建立连接，请检查网络。") from None
        _settle(budget, row_id, None)
        if isinstance(exc, (asyncio.CancelledError, FailoverDenied)):
            raise
        raise FailoverDenied("备用 API 请求结果不明，已保留预估费用并暂停自动接管。") from None
