"""Jarvis-Worker outbound WeChat notifier & 23:00-08:00 quiet-hours sluice (`worker/notifier.py`).

Connects to local SSH `-L 127.0.0.1:18444:127.0.0.1:18444` cloud worker tunnel:
- Primary endpoints: `POST /outbox/push` and `POST /outbox/upload` (with automatic 404 fallback
  to `/wecom-worker/send` and `/wecom-worker/upload` for seamless cross-track compatibility).
- Quiet-hours sluice (23:00-08:00): non-urgent background results (bounty radar, routine sweeps)
  are queued in `worker.db/outbox` with `deliver_after = next 08:35` and merged into one crisp
  morning digest card.
- Interactive replies (Boss's active WeChat command, casual question, or fresh PDF precheck order)
  bypass quiet hours and deliver immediately!
- Outbound DLP scan blocks any secret leakage before transmission.
"""

from __future__ import annotations

import json
import mimetypes
import os
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from worker.config import (
    CLOUD_TUNNEL_HOST,
    CLOUD_TUNNEL_PORT,
    MORNING_DIGEST_HOUR,
    MORNING_DIGEST_MINUTE,
    QUIET_HOUR_END,
    QUIET_HOUR_START,
    load_worker_env,
)
from worker.db import WorkerDB, append_worker_blackbox
from worker.dlp import scan_file_for_leaks, scan_text_for_leaks


def is_quiet_hours(now: datetime | None = None) -> bool:
    """Return True during 23:00 - 08:00 quiet window."""
    dt = now or datetime.now()
    return dt.hour >= QUIET_HOUR_START or dt.hour < QUIET_HOUR_END


def compute_morning_digest_ts(now: datetime | None = None) -> float:
    """Compute timestamp for next 08:35 morning digest flush."""
    dt = now or datetime.now()
    if dt.hour >= QUIET_HOUR_START:
        target_day = (dt + timedelta(days=1)).date()
    elif dt.hour < QUIET_HOUR_END:
        target_day = dt.date()
    else:
        return dt.timestamp()
    return datetime(
        target_day.year,
        target_day.month,
        target_day.day,
        MORNING_DIGEST_HOUR,
        MORNING_DIGEST_MINUTE,
        0,
    ).timestamp()


def _tunnel_base_url() -> str:
    host = os.environ.get("WORKER_CLOUD_TUNNEL_HOST", CLOUD_TUNNEL_HOST).strip() or CLOUD_TUNNEL_HOST
    port = int(
        os.environ.get("WORKER_CLOUD_TUNNEL_PORT")
        or os.environ.get("WORKER_CLOUD_LOCAL_PORT")
        or str(CLOUD_TUNNEL_PORT)
    )
    return f"http://{host}:{port}"


def _cloud_auth_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    load_worker_env()
    token = os.environ.get("WORKER_CLOUD_TOKEN", "").strip()
    headers = {"User-Agent": "JarvisWorker/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra:
        headers.update(extra)
    return headers


def push_text_now(
    title: str,
    body: str,
    *,
    job_id: str | None = None,
    base_url: str | None = None,
    timeout_sec: float = 12.0,
) -> dict[str, Any]:
    """Immediately POST a text/card notification over `127.0.0.1:18444/outbox/push`."""
    full_text = f"{title}\n{body}".strip() if title else body.strip()
    leaks = scan_text_for_leaks(full_text)
    if leaks:
        raise PermissionError(f"DLP blocked outbound WeChat push: {', '.join(leaks)}")

    base = (base_url or _tunnel_base_url()).rstrip("/")
    payload_bytes = json.dumps(
        {
            "job_id": job_id or "",
            "title": title,
            "body": body,
            "text": full_text,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    headers = _cloud_auth_headers({"Content-Type": "application/json; charset=utf-8"})
    last_err: Exception | None = None

    for route in ("/outbox/push", "/wecom-worker/send"):
        req = urllib.request.Request(f"{base}{route}", data=payload_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                return json.loads(raw) if raw.startswith("{") else {"ok": True, "status": resp.status}
        except urllib.error.HTTPError as he:
            if he.code == 404 and route == "/outbox/push":
                last_err = he
                continue
            err_detail = he.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"Tunnel {route} HTTP {he.code}: {err_detail}") from he
        except Exception as exc:
            last_err = exc
            break

    raise ConnectionError(f"Cloud worker tunnel unreachable ({base}): {last_err}")


def upload_file_now(
    file_path: Path,
    *,
    caption: str = "",
    job_id: str | None = None,
    base_url: str | None = None,
    timeout_sec: float = 60.0,
) -> dict[str, Any]:
    """Immediately upload a deliverable file (e.g. `precheck_report.pdf`) over `/outbox/upload`."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Deliverable file missing: {path}")

    leaks = scan_file_for_leaks(path)
    if caption:
        leaks.extend(scan_text_for_leaks(caption))
    if leaks:
        raise PermissionError(f"DLP blocked outbound file upload ({path.name}): {', '.join(leaks)}")

    base = (base_url or _tunnel_base_url()).rstrip("/")
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    file_bytes = path.read_bytes()

    headers = _cloud_auth_headers(
        {
            "Content-Type": ctype,
            "Content-Length": str(len(file_bytes)),
            "X-Filename": urllib.request.quote(path.name),
            "X-File-Name": urllib.request.quote(path.name),
            "X-Caption": urllib.request.quote(caption or ""),
            "X-Job-Id": urllib.request.quote(job_id or ""),
        }
    )

    last_err: Exception | None = None
    for route in ("/outbox/upload", "/wecom-worker/upload"):
        req = urllib.request.Request(f"{base}{route}", data=file_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                return json.loads(raw) if raw.startswith("{") else {"ok": True, "status": resp.status}
        except urllib.error.HTTPError as he:
            if he.code == 404 and route == "/outbox/upload":
                last_err = he
                continue
            err_detail = he.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"Tunnel {route} HTTP {he.code}: {err_detail}") from he
        except Exception as exc:
            last_err = exc
            break

    raise ConnectionError(f"Cloud worker file upload unreachable ({base}): {last_err}")


def notify_boss(
    title: str,
    body: str,
    *,
    job_id: str | None = None,
    file_path: Path | str | None = None,
    interactive: bool = False,
    urgent: bool = False,
    db: WorkerDB | None = None,
    now: datetime | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Unified outbound notification entry point with 23:00-08:00 quiet-hours sluice.

    - `interactive=True`: Boss actively initiated this request in WeChat -> send immediately!
    - `urgent=True`: Critical security/high-value zero-competition alert -> send immediately!
    - Otherwise during 23:00-08:00: queue into `outbox` for 08:35 merged morning digest.
    """
    eff_db = db or WorkerDB()
    fpath_str = str(file_path) if file_path else ""

    # Pre-check DLP even before entering outbox queue
    leaks = scan_text_for_leaks(f"{title}\n{body}")
    if fpath_str and Path(fpath_str).is_file():
        leaks.extend(scan_file_for_leaks(Path(fpath_str)))
    if leaks:
        append_worker_blackbox("DLP 拦截外发消息", f"- job_id: `{job_id}`\n- hits: `{leaks}`")
        raise PermissionError(f"DLP blocked notification: {', '.join(leaks)}")

    dt = now or datetime.now()
    if is_quiet_hours(dt) and not interactive and not urgent:
        deliver_ts = compute_morning_digest_ts(dt)
        oid = eff_db.enqueue_outbox(
            title=title,
            body=body,
            deliver_after=deliver_ts,
            job_id=job_id,
            file_path=fpath_str,
        )
        return {
            "sent": False,
            "queued": True,
            "reason": "quiet_hours_sluice",
            "outbox_id": oid,
            "deliver_after": deliver_ts,
        }

    try:
        resp = push_text_now(title, body, job_id=job_id, base_url=base_url)
        if fpath_str and Path(fpath_str).is_file():
            # Caption already sent via push_text_now above; pass empty caption to avoid duplicate text ping
            upload_file_now(Path(fpath_str), caption="", job_id=job_id, base_url=base_url)
        return {"sent": True, "queued": False, "response": resp}
    except Exception as exc:
        # Tunnel temporarily down -> buffer in outbox for automatic retry when tunnel recovers
        retry_ts = time.time() + 30.0
        oid = eff_db.enqueue_outbox(
            title=title,
            body=body,
            deliver_after=retry_ts,
            job_id=job_id,
            file_path=fpath_str,
        )
        append_worker_blackbox("隧道暂不可达·转入 Outbox 待发", f"- error: {exc}\n- outbox_id: {oid}")
        return {
            "sent": False,
            "queued": True,
            "reason": f"tunnel_retry:{type(exc).__name__}",
            "outbox_id": oid,
            "deliver_after": retry_ts,
        }


def flush_due_outbox(
    db: WorkerDB | None = None,
    *,
    now_ts: float | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Flush due `outbox` items; if >=2 items matured together, merge into one concise digest card."""
    eff_db = db or WorkerDB()
    due = eff_db.fetch_due_outbox(now_ts=now_ts)
    if not due:
        return {"flushed": 0, "merged": False}

    if len(due) == 1:
        item = due[0]
        push_text_now(str(item["title"]), str(item["body"]), job_id=item.get("job_id"), base_url=base_url)
        fp = str(item.get("file_path") or "").strip()
        if fp and Path(fp).is_file():
            upload_file_now(Path(fp), caption=str(item["title"]), job_id=item.get("job_id"), base_url=base_url)
        eff_db.mark_outbox_sent([int(item["id"])], sent_ts=now_ts)
        return {"flushed": 1, "merged": False}

    # Merge multiple overnight items into a single morning digest card
    digest_title = f"☀️ 早安！昨晚趁你休息帮你盯了 {len(due)} 条动态，集中汇报一下："
    sections: list[str] = []
    files_to_send: list[tuple[Path, str, str]] = []
    sent_ids: list[int] = []

    for idx, item in enumerate(due, 1):
        sent_ids.append(int(item["id"]))
        jid_tag = f"[{item['job_id']}] " if item.get("job_id") else ""
        snippet = " / ".join(ln.strip() for ln in str(item["body"]).splitlines() if ln.strip())[:180]
        sections.append(f"{idx}. {jid_tag}{item['title']}：{snippet}")
        fp = str(item.get("file_path") or "").strip()
        if fp and Path(fp).is_file():
            files_to_send.append((Path(fp), str(item["title"]), str(item.get("job_id") or "")))

    digest_body = "\n".join(sections[:15])
    if len(sections) > 15:
        digest_body += f"\n…（另有 {len(sections) - 15} 项，回 `队列` 查看完整面板）"

    push_text_now(digest_title, digest_body, base_url=base_url)
    for fp_path, cap, jid in files_to_send:
        upload_file_now(fp_path, caption=cap, job_id=jid, base_url=base_url)

    eff_db.mark_outbox_sent(sent_ids, sent_ts=now_ts)
    return {"flushed": len(sent_ids), "merged": True}
