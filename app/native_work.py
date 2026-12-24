"""Let the provider handle work in scope. Relay only an actual provider challenge."""
from __future__ import annotations

import asyncio
import json
import secrets
import unicodedata
from threading import Lock

from app import desktop_actions
from app.turn_control import ORIGIN
from app.turn_updates import CURRENT
from core.redaction import redact_secrets


def owner_turn():
    """Eligibility to ASK. Material is data, never an implicit approval."""
    origin, inputs = ORIGIN.get(), CURRENT.get()
    if not (origin and inputs and inputs.accepting and not inputs.inspecting
            and inputs.review_revision is not None
            and not getattr(inputs.handle, "stopped", False)):
        return None
    if ((inputs.channel.name == "desktop" and origin.key == "desktop")
            or (inputs.channel.name == "mobile" and inputs.owner_chat
                and origin.key == "wechat/" + inputs.owner_chat)):
        return inputs
    return None


def automatic_turn():
    """Keep native auto mode separate from the ability to request permission."""
    inputs = owner_turn()
    return bool(inputs and not inputs.prepared.staged and not inputs.received)


class MobileReview:
    """One future on the running task. No queue, stored command or replay after stop."""
    def __init__(self, send):
        self.send = send
        self.pending = None
        self._lock = Lock()

    @property
    def waiting(self):
        with self._lock:
            return self.pending is not None

    async def ask(self, text):
        if (len(text.encode("utf8")) > 1400 or redact_secrets(text) != text
                or redact_secrets(text.replace('"', "")) != text.replace('"', "")):
            return False
        loop = asyncio.get_running_loop()
        token = secrets.token_hex(6).upper()
        answer = loop.create_future()
        pending = (token, loop, answer)
        with self._lock:
            if self.pending is not None:
                return False
            self.pending = pending
        try:
            # Close the gap between validation by the caller and registration.
            inputs = CURRENT.get()
            if inputs and inputs.review is self and inputs.review_revision is None:
                return False
            message = f"{text}\n两分钟内回复「授权 {token}」仅允许这一次，或回复「停止」。"
            async with asyncio.timeout(120):
                if not await asyncio.to_thread(self.send, message):
                    return False
                return await answer
        except (TimeoutError, OSError):
            return False
        finally:
            with self._lock:
                if self.pending is pending:
                    self.pending = None
            answer.cancel()

    def answer(self, token):
        return self._resolve(True, token)

    def revoke(self):
        return self._resolve(False, "")

    def _resolve(self, approved, token):
        # Claim on the HTTP thread, before scheduling the owning event loop.
        with self._lock:
            pending = self.pending
            if not pending or (approved and not secrets.compare_digest(token, pending[0])):
                return False
            self.pending = None
        _, loop, answer = pending

        def settle():
            if not answer.done():
                answer.set_result(approved)
        try:
            loop.call_soon_threadsafe(settle)
            return True
        except RuntimeError:
            return False


async def review(kind, raw):
    """No second decision for work the native agent already accepted."""
    turn = desktop_actions.CURRENT.get()
    inputs = CURRENT.get()
    if not isinstance(raw, dict) or not raw or getattr(inputs, "inspecting", False):
        return False
    revision = inputs.review_revision if inputs else None
    if inputs and (revision is None or not inputs.accepting or
                   (ORIGIN.get() and owner_turn() is not inputs)):
        return False
    try:
        preview = json.dumps(raw, ensure_ascii=False, indent=2, allow_nan=False)
        if len(preview) > 1150 or preview.count("\n") > 22 or any(
                unicodedata.category(c) in ("Cf", "Cs") for c in preview):
            return False
        en = getattr(turn, "lang", "") == "en"
        prefix = ("Allow just this operation? It can run outside the sandbox." if en
                  else "仅允许本次操作？它可能在沙箱外执行。请核对以下参数。")
        text = f"{prefix}\n\n{kind}\n{preview}"
        if inputs and inputs.channel.name == "mobile":
            phone = getattr(inputs, "review", None)
            if owner_turn() is not inputs or not phone:
                return False
            return await phone.ask(text) and owner_turn() is inputs and revision == inputs.review_revision
        approve = getattr(turn, "approve_native", None)
        if not (approve and turn.supervised and not turn.closed):
            return False
        ok = await asyncio.to_thread(approve, text)
        return (ok is True and not turn.closed and not getattr(getattr(turn, "stop", None), "stopped", False)
                and not (inputs and (revision != inputs.review_revision or not inputs.accepting)))
    except Exception:
        return False
