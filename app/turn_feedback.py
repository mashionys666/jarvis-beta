"""Bind one safe status slot to one submitted turn on the existing event loop."""
from contextvars import ContextVar
from pathlib import Path

from core.turn_feedback import Phase, ToolReturn, TurnFeedback


CURRENT = ContextVar("owner_turn_feedback", default=None)
TURN_EVENT = ContextVar("active_turn_event", default=None)
FINAL_FRAME = object()  # Signal only. Never pass the unvalidated answer to progress consumers.


def submit_tracked(orch, feedback: TurnFeedback, *args, wechat_reply=False, updates=None, **kwargs):
    # run_coroutine_threadsafe captures the submitting context. No event is
    # attached to a global "latest message", including for queued submissions.
    from app import turn_updates, wechat_output
    from app.doc_extract import AUDIO_EXTS
    has_material = wechat_reply and any(
        Path(p).suffix.lower() not in AUDIO_EXTS for p in kwargs.get("attachments") or ()
    )
    slot = wechat_output.CURRENT.set(wechat_output.new_slot() if wechat_reply else None)
    media = wechat_output.MEDIA_INPUT.set(has_material)
    token = CURRENT.set(feedback)
    inputs = turn_updates.CURRENT.set(updates)
    try:
        return orch.submit(*args, **kwargs)
    finally:
        turn_updates.CURRENT.reset(inputs)
        CURRENT.reset(token)
        wechat_output.MEDIA_INPUT.reset(media)
        wechat_output.CURRENT.reset(slot)


_ATTACHMENT_HINT_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
    ".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".txt", ".md", ".zip",
    ".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac",
})


def _agy_operation(frame: dict) -> Phase | None:
    step_type = frame.get("step_type")
    if not isinstance(step_type, str):
        return None
    if step_type in ("agent_response", "assistant", "assistant_response"):
        return Phase.COMPOSE
    if "tool" in step_type or "function" in step_type:
        tool_info = frame.get("tool_info")
        name = str(
            (tool_info.get("name") if isinstance(tool_info, dict) else "")
            or frame.get("tool_name")
            or ""
        ).strip().lower()
        if name in ("read_file", "view_file") and isinstance(tool_info, dict):
            params = tool_info.get("parameters") or tool_info.get("args") or {}
            if isinstance(params, dict):
                raw_path = str(params.get("Path") or params.get("path") or params.get("AbsolutePath") or "")
                if raw_path and (".attachments" in raw_path.lower() or Path(raw_path).suffix.lower() in _ATTACHMENT_HINT_EXTS):
                    return Phase.ATTACHMENT
        return Phase.TOOL
    return None


_LEGACY = {Phase.ATTACHMENT: "正在查看附件…", Phase.TOOL: "正在调用工具…", Phase.COMPOSE: "正在整理答复…"}


def progress_hint(frame: dict) -> str:
    return _LEGACY.get(_agy_operation(frame), "")


_CODEX_PHASES = {
    "web_search": Phase.SEARCH,
    "command_execution": Phase.COMMAND,
    "mcp_tool_call": Phase.TOOL,
}


def _receipt(item):
    status = item.get("status")
    code = item.get("exit_code")
    failed = (status in ("failed", "FAILED", "cancelled", "CANCELLED") or item.get("is_error") is True
              or bool(item.get("error")) or (type(code) is int and code != 0))
    return ToolReturn.FAILED if failed else ToolReturn.RECEIVED


def agy_stage(frame):
    """Both the hot pipe and one-shot CLI send steps, often in the same millisecond."""
    step, state = frame.get("step_type"), frame.get("state")
    if step == "user_input" and state == "DONE":
        return Phase.PROCESSING
    if step == "agent_response" and state == "DONE":
        return Phase.WAIT
    phase = _agy_operation(frame)
    if phase in (Phase.TOOL, Phase.ATTACHMENT) and state == "DONE":
        return _receipt(frame)
    return phase


def observe_event(provider, event):
    """Only structural events cross the boundary. Commentary isn't proof of execution."""
    notify = TURN_EVENT.get()
    if not notify:
        return
    kind = event.get("type")
    if provider == "codex":
        if kind == "turn.started":
            notify(Phase.PROCESSING)
            return
        item = event.get("item")
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            return
        phase = _CODEX_PHASES.get(item["type"])
        if phase and kind == "item.completed":
            notify(_receipt(item))
        elif phase and kind == "item.started":
            notify(phase)
        elif item["type"] == "agent_message" and kind == "item.started" and item.get("phase") == "final_answer":
            notify(Phase.COMPOSE)
    elif provider == "agy" and (event.get("event") or kind) == "step_update":
        frame = event.get("step_update", event)
        if isinstance(frame, dict) and (stage := agy_stage(frame)):
            notify(stage)


def phase_of(hint):
    # Legacy runners publish fixed internal labels. Ignore unrecognized text,
    # including any parameters or arbitrary tool output supplied by a plugin.
    if isinstance(hint, (Phase, ToolReturn)):
        return hint
    if isinstance(hint, str):
        if hint.startswith("正在执行 · "):
            return Phase.TOOL
        return next((phase for phase, label in _LEGACY.items() if hint == label), None)
    return None
