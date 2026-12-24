"""Per-turn telemetry. The renderer gets only phases, elapsed time and receipt counts."""
from __future__ import annotations

from enum import Enum
from threading import Lock
from time import monotonic


def review_token(text: str) -> str:
    """Only accept the one-time protocol token, never a conversational affirmation."""
    import re
    match = re.fullmatch(r"授权\s*([a-fA-F0-9]{12})", text.strip())
    return match[1].upper() if match else ""


def is_turn_stop(text: str) -> bool:
    """Explicit standalone voice/button command. Never search inside content."""
    import unicodedata
    command = unicodedata.normalize("NFKC", text).casefold().strip().rstrip("。.!").strip()
    return command in {"停止", "停止当前任务", "stop", "/stop"}


class Phase(Enum):
    WAIT = ("这次等得有点久，您不用重发。有结果我就告诉您。", "I'm still waiting for the result. No need to resend.")
    ATTACHMENT = ("我在看您发来的附件。", "I'm looking through your attachment.")
    TOOL = ("我正在调用工具处理这件事，结果还没回来。", "I'm waiting for a tool to return its result.")
    SEARCH = ("我在查资料，等结果回来再和您说。", "I'm looking this up. I'll get back to you with what I find.")
    COMMAND = ("操作已经开始，我在等它返回结果。", "The operation has started. I'm waiting for its result.")
    COMPOSE = ("我在整理答复，稍等片刻。", "I'm putting the answer together.")
    PROCESSING = ("这次需要多一点时间，您不用重发。", "I'll need a little longer. No need to resend.")

    def text(self, english=False):
        return self.value[int(bool(english))]


class ToolReturn(Enum):
    RECEIVED = 1
    FAILED = 2

    def text(self, english=False):
        # Also suitable as a checkpoint. A returned call does not prove completion.
        if self is ToolReturn.FAILED:
            return "Operation unsuccessful" if english else "操作未成功"
        return "Tool response received" if english else "已收到操作反馈"


_LABEL = {
    Phase.WAIT: ("等待结果", "Awaiting result"),
    Phase.PROCESSING: ("处理中", "Processing"),
    Phase.ATTACHMENT: ("查看附件", "Reading attachment"),
    Phase.COMMAND: ("执行操作", "Running command"),
    Phase.TOOL: ("等待工具返回", "Waiting for tool"),
    Phase.SEARCH: ("查找资料", "Searching"),
    Phase.COMPOSE: ("整理答复", "Preparing reply"),
}


class TurnFeedback:
    """Count every return before coalescing UI updates, including fast parallel calls."""

    UPDATE_INTERVAL = 4.0

    def __init__(self, clock=monotonic):
        self._clock = clock
        self._lock = Lock()
        self._phase = Phase.WAIT
        self._at = self._start = clock()
        self._returned = self._failed = 0
        self._shown = None
        self._last = float("-inf")
        self._quiet_until = self._last

    def observe(self, phase):
        if not isinstance(phase, (Phase, ToolReturn)):
            return
        with self._lock:
            self._quiet_until = float("-inf")
            if isinstance(phase, ToolReturn):
                self._returned += 1
                self._failed += int(phase is ToolReturn.FAILED)
                phase = Phase.WAIT
            self._phase, self._at = phase, self._clock()

    def finishing(self):
        """Defer a new interruption for one refresh while the host validates a final frame."""
        with self._lock:
            self._phase = Phase.WAIT
            self._quiet_until = self._clock() + self.UPDATE_INTERVAL

    def notice_delay(self):
        with self._lock:
            return max(0.0, self._quiet_until - self._clock())

    def _current(self, now):
        return self._phase if now - self._at <= 20 else Phase.WAIT

    def has_operation_progress(self) -> bool:
        """A started turn alone tells us nothing about the work being done."""
        with self._lock:
            phase = self._current(self._clock())
            # Past receipts are not evidence that an operation is still running.
            return phase in (Phase.ATTACHMENT, Phase.SEARCH, Phase.COMMAND, Phase.TOOL)

    def _summary(self, phase, english):
        parts = []
        if self._returned:
            parts.append(f"Tool responses: {self._returned}" if english else f"收到 {self._returned} 次操作反馈")
        if self._failed:
            parts.append(f"{self._failed} failed" if english else f"{self._failed} 次未成功")
        parts.append(_LABEL[phase][int(bool(english))])
        return " · ".join(parts)

    def mobile(self, *, english=False):
        with self._lock:
            return self._current(self._clock()).text(english)

    def desktop(self, *, english=False):
        with self._lock:
            now = self._clock()
            phase = self._current(now)
            elapsed = int(now - self._start)
            # Keep a single status row alive on quiet transports without fake milestones.
            snapshot = (phase, self._returned, self._failed)
            if elapsed < 8 or now < self._quiet_until or now - self._last < self.UPDATE_INTERVAL:
                return ""
            if snapshot == self._shown and now - self._last < 15:
                return ""
            self._last, self._shown = now, snapshot
            duration = f"{elapsed}s" if english else f"{elapsed} 秒"
            return f"{self._summary(phase, english)} · {duration}"
