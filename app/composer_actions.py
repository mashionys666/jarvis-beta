"""Desktop composer controls. The HUD and capability inventory consume the same declarations."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class InputAction:
    control: str
    label: str
    tooltip: str
    command: str
    name: tuple[str, str]
    description: tuple[str, str]
    icon: str = ""
    secondary: str = ""
    actions: dict[str, tuple[str, str, str]] | None = None
    hints: dict[str, tuple[str, str]] | None = None


# The two output actions never submit a chat message.
LABELS = {
    "rect": ("矩形", "Box", "R"),
    "arrow": ("箭头", "Arrow", "A"),
    "pen": ("画笔", "Pen", "P"),
    "undo": ("撤销", "Undo", "Ctrl+Z"),
    "save": ("另存为", "Save as", "Ctrl+S"),
    "cancel": ("取消", "Cancel", "Esc"),
    "attach": ("附到对话", "Attach", "Ctrl+Enter"),
    "copy": ("复制", "Copy", "Ctrl+C"),
}

FEEDBACK = {
    "attach": ("放入输入框，不会自动发送", "Add to chat without sending"),
    "copy": ("只复制到剪贴板", "Copy to clipboard only"),
    "copy_error": ("复制失败，请重试或另存为。", "Copy failed. Retry or save as a file."),
    "save_error": ("保存失败，选区已保留。", "Save failed. Your selection is still here."),
    "attach_error": ("添加附件失败，请重试或另存为。", "Could not attach. Retry or save as a file."),
}


COMPOSER_ACTIONS = (
    InputAction("snap", "snip_label", "tip_snapshot", "trigger_snip",
                ("截图工具", "Screen capture"),
                ("框选并标注画面。附到输入框不会自动发送，也可单独复制或保存。",
                 "Select and mark up a region. Add to a draft without sending, copy, or save locally."),
                icon="snip", secondary="capture_active_screen", actions=LABELS, hints=FEEDBACK),
    InputAction("attach", "file_label", "tip_attachments", "pick_files",
                ("文件与附件", "Attachments"),
                ("选择文件加入对话。附件可在发送前移除，外部转发另经确认。",
                 "Select files for the draft. Remove them before sending or confirm external delivery separately."),
                icon="file"),
)
