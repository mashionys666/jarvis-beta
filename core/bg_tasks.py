"""Persistent desktop notifications from local background tasks."""

from pathlib import Path

from core.file_store import file_lock, read_json, write_json
from core.paths import get_data_dir, require_plain_path


def _pending_path(data_dir: Path | None) -> Path:
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    return require_plain_path(base / "bg" / "notifications.json")


def enqueue_bg_notification(
    text: str, *, data_dir: Path | None = None, raw_markdown: str = "",
    images: list[Path] | None = None, notification_id: str = "",
) -> None:
    text = text.strip()
    if not text:
        return
    path = _pending_path(data_dir)
    with file_lock(require_plain_path(path.with_suffix(".lock"))):
        pending = read_json(path, [])
        if notification_id and any(isinstance(item, dict) and item.get("id") == notification_id for item in pending):
            return
        if raw_markdown or images or notification_id:
            pending.append({"text": text, "raw_markdown": raw_markdown or text,
                            "images": [str(image) for image in images or []], "id": notification_id})
        else:
            pending.append(text)
        write_json(path, pending)


def drain_bg_notifications(*, data_dir: Path | None = None) -> list[str | dict]:
    path = _pending_path(data_dir)
    if not path.is_file():
        return []
    with file_lock(require_plain_path(path.with_suffix(".lock")), timeout=0):
        pending = read_json(path, [])
        if pending:
            write_json(path, [])
    return [item for item in pending if (isinstance(item, str) and item.strip())
            or (isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip())]


enqueue_bg_task_result = enqueue_bg_notification
pop_pending_bg_notifications = drain_bg_notifications
