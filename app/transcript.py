"""Render a stored turn with the current instance's speaker labels."""
from core.identity import get_agent_display_name, get_owner_title


def format_turn(user: str, assistant: str, *, separator: str = "\n", assistant_note: str = "") -> str:
    return f"{get_owner_title()}：{user}{separator}{get_agent_display_name()}{assistant_note}：{assistant}"
