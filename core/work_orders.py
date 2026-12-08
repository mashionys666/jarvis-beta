"""Persist accepted radar work and add it to the existing dashboard."""

from __future__ import annotations

from core.file_store import atomic_write_text, read_json, write_json
from core.paths import require_plain_path
from core.radar_filter import card_keys


def accept_work_order(data_dir, card: dict, now) -> str:
    """Called under the radar inbox lock, including when retrying a partial write."""
    directory = require_plain_path(data_dir / "memory" / "work_orders")
    key, _, raw = card_keys(card)
    orders = sorted(directory.glob("WO-*.json"))
    title = card.get("title_zh") or card.get("title") or raw
    targets = card.get("target_files", [])
    for path in orders:
        existing = read_json(path, {})
        if existing.get("radar_item_id") == card["id"] or existing.get("mute_key") == key:
            order_id = existing["work_order_id"]
            break
    else:
        prefix = f"WO-{now:%Y%m%d}-"
        sequence = max((int(path.stem[len(prefix):]) for path in orders
                        if path.stem.startswith(prefix) and path.stem[len(prefix):].isdigit()), default=0)
        order_id = f"{prefix}{sequence + 1:03d}"
        stamp = now.isoformat().replace("+00:00", "Z")
        write_json(directory / f"{order_id}.json", {
            "schema_version": 1, "work_order_id": order_id, "radar_item_id": card["id"],
            "mute_key": key, "title": title, "source": card.get("source_kind", ""),
            "category": card.get("shim_id", ""), "target_files": targets,
            "summary": card.get("summary_zh", ""), "raw_snippet": raw,
            "recommended_action": card.get("recommended_action", "核对上游能力与改动范围"),
            "status": "accepted", "created_at": stamp, "updated_at": stamp,
        })
    today = require_plain_path(data_dir / "dashboard" / "TODAY.md")
    if today.is_file():
        with today.open(encoding="utf-8", newline="") as stream:
            current = stream.read()
        if order_id not in current:
            newline = "\r\n" if "\r\n" in current else "\n"
            lines = current.splitlines()
            heading = next((i for i, line in enumerate(lines) if line.strip() == "## 近期待办"), None)
            insertion = len(lines) if heading is None else next(
                (i for i in range(heading + 1, len(lines)) if lines[i].startswith(("## ", "# "))), len(lines),
            )
            while insertion and not lines[insertion - 1].strip():
                insertion -= 1
            target_text = "、".join(targets) or "待核对"
            lines.insert(insertion, f"- [ ] [雷达工单 {order_id}] {title}（关联 {target_text}） [tier:soft]")
            atomic_write_text(today, newline.join(lines) + newline)
    return order_id
