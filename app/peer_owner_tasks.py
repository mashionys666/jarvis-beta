"""Run authenticated owner WeChat turns through the existing mobile channel."""

from __future__ import annotations

import base64
import os
import threading
import time
from pathlib import Path

from app.doc_extract import AUDIO_EXTS, IMAGE_EXTS, sanitize_attachment_filename
from app.hud_attachments import get_attachment_cache_dir
from app.mobile_gateway import build_wechat_slow_notice, wait_for_wechat_notice, wechat_notice_schedule
from app.turn_feedback import TurnFeedback, submit_tracked
from core.cloud_task_lease import LEASE_RENEW_INTERVAL_SEC, LEASE_TTL_SEC, MAX_LEASE_RUN_SEC
from core.identity import (
    ensure_agent_identity, identity_matches_key, private_json_lock, read_private_json,
    verify_identity_payload, write_private_json,
)
from core.paths import require_plain_path
from core.peer_protocol import ATTACHMENT_LIMIT, ATTACHMENT_TYPES, valid_message_id
from core.render.wechat_fmt import chunk_wechat_text
from core.tenant_media import MAX_CHUNKS, MAX_MESSAGE_BYTES, encode_reply_images


class OwnerTasks:
    def __init__(self, orchestrator, data_dir: Path, on_exchange=None):
        self.orchestrator = orchestrator
        self.data_dir = data_dir
        self.on_exchange = on_exchange
        self.pins = data_dir / "memory" / ".peer_relay_keys.json"
        self.receipts = data_dir / "memory" / ".peer_owner_tasks.json"

    def _verify(self, url: str, poll: dict, task: dict) -> bool:
        if (not isinstance(task, dict) or task.get("origin") != "owner_wecom"
                or not valid_message_id(task.get("task_id")) or type(task.get("expires_at")) is not int
                or task["expires_at"] <= time.time() or not isinstance(task.get("text"), str)
                or ("lease_epoch" in task and (type(task["lease_epoch"]) is not int or task["lease_epoch"] <= 0))
                or task.get("instance_id") != ensure_agent_identity(self.data_dir)["instance_id"]):
            return False
        pubkey, relay_id = poll.get("relay_pubkey_hex"), poll.get("relay_id")
        if not identity_matches_key(relay_id, pubkey):
            return False
        unsigned = {key: value for key, value in task.items() if key != "sig"}
        if not verify_identity_payload(unsigned, task.get("sig"), pubkey):
            return False
        with private_json_lock(self.pins):
            pins = read_private_json(self.pins, {})
            if url in pins:
                return pins[url] == pubkey
            pins[url] = pubkey
            write_private_json(self.pins, pins)
        return True

    def _attachments(self, task: dict) -> list[Path]:
        cache = get_attachment_cache_dir(self.data_dir)
        paths = []
        remaining = ATTACHMENT_LIMIT
        for index, item in enumerate(task.get("attachments", [])):
            name = sanitize_attachment_filename(item["name"])
            encoded = item["data_b64"]
            if len(encoded) > 4 * ((remaining + 2) // 3):
                raise ValueError("Owner attachment too large")
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) > remaining or Path(name).suffix not in IMAGE_EXTS | AUDIO_EXTS | ATTACHMENT_TYPES.keys():
                raise ValueError("Unsupported owner attachment")
            remaining -= len(raw)
            path = require_plain_path(cache / f"peer_{task['task_id']}_{index}_{name}")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
                    stream.write(raw)
            except FileExistsError:
                if not path.is_file() or path.stat().st_size != len(raw) or path.read_bytes() != raw:
                    raise ValueError("Owner attachment path already in use") from None
            paths.append(path)
        return paths

    def _reply(self, client, task: dict, reply: str | dict) -> None:
        task_id, epoch = task["task_id"], task.get("lease_epoch")
        body = {"task_id": task_id}
        if type(epoch) is int and epoch > 0:
            body["lease_epoch"] = epoch
        extra, images = [], []
        if isinstance(reply, str) and len(reply.encode("utf-8")) > MAX_MESSAGE_BYTES:
            reply = {"chunks": chunk_wechat_text(reply), "images": []}
        if isinstance(reply, str):
            body["text"] = reply
            late = {"body": reply}
        else:
            chunks, images = reply["chunks"], reply["images"]
            extra = chunks[MAX_CHUNKS:]
            body.update(chunks=chunks[:MAX_CHUNKS], images=[] if extra else images)
            late = {"chunks": chunks, "images": images}
        timeout = 45 if images else 20
        try:
            result = client.post("/api/tenant/reply", body, timeout=timeout)
        except Exception as exc:
            if getattr(exc, "status", None) != 409 or str(exc) != "lease_expired":
                raise
            pieces = late.get("chunks", [])
            extra = pieces[16:]
            if extra:
                late = {"chunks": pieces[:16]}
            result = client.post("/api/tenant/push", {**late, "late_task_id": task_id}, timeout=timeout)
            if not extra or result.get("pushed") is not True:
                return
        else:
            if not extra or not result.get("wecom_delivered"):
                return
        for index in range(0, len(extra), MAX_CHUNKS):
            if not client.post("/api/tenant/push", {"chunks": extra[index:index + MAX_CHUNKS]}, timeout=20).get("pushed"):
                return
        for image in images:
            if not client.post("/api/tenant/push", {"image": image}, timeout=45).get("pushed"):
                return

    @staticmethod
    def _reply_payload(text: str) -> str | dict:
        delivery = getattr(text, "wechat", None)
        if delivery is None or not delivery.chunks:
            return str(text)
        return {"chunks": delivery.chunks, "images": encode_reply_images(delivery)}

    def handle(self, client, poll: dict, task: dict, *, tenant_bridge: bool) -> None:
        if not self._verify(client.url, poll, task):
            return
        if task.get("reply_to"):
            from app.diplomat_orchestrator import reply_from_owner_task

            reply_from_owner_task(task, data_dir=self.data_dir, relay_url=client.url)
            return
        if not tenant_bridge or self.orchestrator is None:
            return
        task_id, epoch = task["task_id"], task.get("lease_epoch")
        renewable = type(epoch) is int and epoch > 0
        with private_json_lock(self.receipts):
            receipts = {key: receipt for key, receipt in read_private_json(self.receipts, {}).items()
                        if receipt["expires_at"] > time.time()}
            previous = receipts.get(task_id)
            if previous is None:
                attachments = self._attachments(task)
                receipt_expiry = task["expires_at"]
                if renewable:
                    receipt_expiry = max(receipt_expiry, time.time() + MAX_LEASE_RUN_SEC + LEASE_TTL_SEC)
                receipts[task_id] = {"expires_at": receipt_expiry, "text": None}
                write_private_json(self.receipts, receipts)
        if previous is not None:
            if previous["text"] is not None:
                self._reply(client, task, previous["text"])
            return

        def finish(text: str) -> None:
            reply = self._reply_payload(text)
            with private_json_lock(self.receipts):
                receipts = read_private_json(self.receipts, {})
                if task_id not in receipts or receipts[task_id]["text"] is not None:
                    return
                receipts[task_id]["text"] = reply
                write_private_json(self.receipts, receipts)
            try:
                self._reply(client, task, reply)
            except RuntimeError:
                pass
            if self.on_exchange is not None:
                self.on_exchange(task["text"], text)

        finished_flag = threading.Event()
        feedback = TurnFeedback()
        slow_timer = None

        def _renew_loop() -> None:
            while not finished_flag.wait(LEASE_RENEW_INTERVAL_SEC):
                try:
                    client.post("/api/tenant/lease_renew", {"task_id": task_id, "lease_epoch": epoch}, timeout=8)
                except Exception as exc:
                    if getattr(exc, "status", None) in (403, 404, 409):
                        return

        def completed(text: str) -> None:
            finished_flag.set()
            if slow_timer is not None:
                slow_timer.cancel()
            threading.Thread(target=finish, args=(text,), name="JarvisOwnerWeChatReply", daemon=True).start()

        def _push_slow_notice() -> None:
            if not wait_for_wechat_notice(finished_flag, feedback, deadline - first):
                return
            try:
                notice = build_wechat_slow_notice(self.data_dir, feedback=feedback)
                if not finished_flag.is_set():
                    client.post("/api/tenant/push", {"body": notice}, timeout=10)
            except Exception:
                pass

        options = {"voice_without_transcript": True} if task.get("voice_without_transcript") else {}
        first, deadline = wechat_notice_schedule()
        if first > 0:
            slow_timer = threading.Timer(first, _push_slow_notice)
            slow_timer.daemon = True
            slow_timer.start()
        if renewable:
            threading.Thread(target=_renew_loop, name="JarvisLeaseRenew", daemon=True).start()
        try:
            submit_tracked(self.orchestrator, feedback, task["text"], completed, completed, attachments=attachments, channel="mobile", wechat_reply=True, **options)
        except Exception:
            finished_flag.set()
            if slow_timer is not None:
                slow_timer.cancel()
            raise
