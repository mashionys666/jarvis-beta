"""Background coordinator for local workflow pipelines."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import importlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.identity import get_agent_display_name, get_owner_title
from app.config import format_model_signature
from app.transcript import format_turn
from app.context_ledger import ContextLedger
from app.model_sync import get_model_tiers
from app.router import parse_new_topic_intent
from core.watergate import SpendLedger
from worker.config import (
    ALLOWED_WORKER_MODELS,
    CLOUD_TUNNEL_HOST,
    CLOUD_TUNNEL_PORT,
    CTL_HOST,
    CTL_PORT,
    JARVIS_ROOT,
    MAX_RETRIES_PER_JOB,
    OPENSSH_EXE,
    ensure_worker_runtime_dirs,
    get_sandbox_root,
    get_worker_home,
    load_worker_env,
)
from worker.db import WorkerDB, append_worker_blackbox, trim_worker_blackbox
from worker.dlp import save_dlp_hash_payload, scan_text_for_leaks
from worker.notifier import flush_due_outbox, notify_boss
from worker.pipelines import has_pipeline, pipeline_for_role, pipeline_info, run_pipeline_by_kind
from worker.runners import QuotaGovernor, run_codex_sandboxed, run_deepseek_json
from worker.win_sandbox import CREATE_NO_WINDOW, BELOW_NORMAL_PRIORITY_CLASS, self_test

ERROR_ALREADY_EXISTS = 183
NONCE_TTL_SEC = 300.0


def _env_flag_enabled(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")
TS_SKEW_MAX_SEC = 30.0
SANDBOX_GC_AGE_SEC = 72 * 3600.0

RE_CMD_ACCEPT = re.compile(r"^(?:接|接单|批准|approve)\s+#?([A-Za-z0-9_-]+)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
RE_CMD_REJECT = re.compile(r"^(?:拒|拒绝|放弃|reject|drop)\s+#?([A-Za-z0-9_-]+)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
RE_CMD_REVISE = re.compile(r"^(?:改|修改|返工|revise)\s+#?([A-Za-z0-9_-]+)\s+(.+)$", re.IGNORECASE | re.DOTALL)
RE_CMD_DETAIL = re.compile(r"^(?:详情|查看|明细|detail)\s+#?([A-Za-z0-9_-]+)$", re.IGNORECASE)
RE_CMD_SETTLE = re.compile(
    r"^(?:已结|结款|收款|回款|settled)\s+#?([A-Za-z0-9_-]+)\s+([¥￥$]?\s*\d+(?:\.\d+)?)\s*(cny|rmb|usd|元|刀|美金)?$",
    re.IGNORECASE,
)
RE_CMD_LEDGER = re.compile(r"^(?:账本|账单|收益|ledger)(?:\s+(\d{4}-\d{2}))?$", re.IGNORECASE)
RE_CMD_QUOTA = re.compile(r"^(?:配额|限额|quota)\s+(.+)$", re.IGNORECASE)
RE_CMD_PLAYBOOK_ADD = re.compile(r"^(?:品味|规则|偏好|playbook)\s+(.+)$", re.IGNORECASE | re.DOTALL)
RE_TASTE_NOTE_HINT = re.compile(r"(?:以后|不接|拒接|排除|禁止|避开|关注|加个|加上|新增|多推|优先|最低|低于|少于|no\s+|prefer\s+|avoid\s+)", re.IGNORECASE)
RE_GH_ISSUE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/issues/(\d+)", re.IGNORECASE)


def _safe_filename(name: str, fallback: str = "input.pdf") -> str:
    base = Path(urllib.parse.unquote(name or "")).name
    cleaned = re.sub(r"[\x00-\x1f<>:\"|?*]+", "_", base).strip(" .")
    return cleaned[:120] or fallback


class SingleInstanceMutex:
    def __init__(self, name: str = "Local\\JarvisWorker_Daemon_Mutex") -> None:
        self._handle = ctypes.windll.kernel32.CreateMutexW(None, False, name)
        self.already_running = ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS

    def release(self) -> None:
        if self._handle:
            ctypes.windll.kernel32.CloseHandle(self._handle)
            self._handle = None


class NonceReplayGuard:
    """Thread-safe 5-minute sliding window nonce replay cache for `/ctl/*`."""

    def __init__(self, ttl_sec: float = NONCE_TTL_SEC) -> None:
        self.ttl_sec = ttl_sec
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def check_and_record(self, nonce: str, now_ts: float | None = None) -> bool:
        if not nonce or len(nonce) < 16 or len(nonce) > 128:
            return False
        now = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            cutoff = now - self.ttl_sec
            expired = [k for k, exp_ts in self._seen.items() if exp_ts < cutoff]
            for k in expired:
                self._seen.pop(k, None)
            if nonce in self._seen:
                return False
            self._seen[nonce] = now
            return True


def _optional_module(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None


def _opt_business():
    name = getattr(_opt_radar_profile(), "BUSINESS_MODULE", None)
    return _optional_module(name) if name else None


def _opt_radar_profile():
    return _optional_module("worker.radar_profile")


def default_pipeline() -> str:
    configured = os.environ.get("JARVIS_WORKER_DEFAULT_PIPELINE", "").strip()
    if configured:
        return configured
    return pipeline_for_role("attachment") or "custom_template"


class WorkerDaemon(getattr(_opt_business(), 'ChatServices', object)):
    """Core Jarvis-Worker runtime coordinator."""

    def __init__(
        self,
        *,
        db: WorkerDB | None = None,
        ctl_host: str = CTL_HOST,
        ctl_port: int = CTL_PORT,
        tunnel_host: str = CLOUD_TUNNEL_HOST,
        tunnel_port: int = CLOUD_TUNNEL_PORT,
    ) -> None:
        load_worker_env()
        ensure_worker_runtime_dirs()
        self.worker_home = get_worker_home()
        self.sandbox_root = get_sandbox_root()
        self.orders_dir = self.worker_home / "orders"
        self.orders_dir.mkdir(parents=True, exist_ok=True)

        self.db = db or WorkerDB()
        self.spend_ledger = SpendLedger(self.db.db_path)
        self.governor = QuotaGovernor(db=self.db)
        self.ctl_host = ctl_host
        self.ctl_port = int(ctl_port)
        self.tunnel_host = tunnel_host
        if tunnel_port == CLOUD_TUNNEL_PORT:
            self.tunnel_port = int(
                os.environ.get("WORKER_CLOUD_TUNNEL_PORT")
                or os.environ.get("WORKER_CLOUD_LOCAL_PORT")
                or tunnel_port
            )
        else:
            self.tunnel_port = int(tunnel_port)
        self.tunnel_base_url = f"http://{self.tunnel_host}:{self.tunnel_port}"

        self._state_lock = threading.Lock()
        self._state = "running"  # "running" | "paused" | "stopped"
        self._stop_event = threading.Event()
        self._wake_worker_event = threading.Event()
        self._nonce_guard = NonceReplayGuard()
        self._ssh_proc: subprocess.Popen[bytes] | None = None
        self._http_server: ThreadingHTTPServer | None = None
        self._radar_sync_dirty: bool = True

        self._seen_v2ex_path = self.db.state_dir / "seen_v2ex_leads.json"
        self._maint_state_path = self.db.state_dir / ".maint_state.json"
        self._wechat_history: deque[dict[str, Any]] = deque(maxlen=10)
        self.context_ledger = ContextLedger(db_path=self.db.state_dir / "worker_context.db")
        self._last_chat_engine: str = "worker"
        self._last_chat_model: str = ""

    def close(self) -> None:
        try:
            self.context_ledger.close()
        except Exception:
            pass

    def _record_wechat_turn(
        self,
        boss_text: str,
        worker_reply: str,
        *,
        engine: str = "worker",
        model: str = "",
    ) -> None:
        b = (boss_text or "").strip()
        w_clean = re.sub(r"\n?——[^\n]{1,48}\s*$", "", (worker_reply or "").strip()).strip()
        if b and w_clean:
            self._wechat_history.append({"ts": time.time(), "boss": b[:400], "worker": w_clean[:600]})
            try:
                self.context_ledger.append_turn(
                    origin="local",
                    channel="worker_wechat",
                    engine=engine or "worker",
                    model=model or engine or "worker",
                    user_text=b,
                    assistant_text=w_clean,
                )
            except Exception:
                pass

    def _recent_wechat_history_text(self, max_age_sec: float = 7200.0) -> str:
        try:
            seed_txt, _tok = self.context_ledger.build_seed_context("worker_wechat", max_recent_tokens=6000)
            if seed_txt:
                return seed_txt
        except Exception:
            pass
        now = time.time()
        lines: list[str] = []
        for turn in list(self._wechat_history)[-6:]:
            if (now - float(turn.get("ts") or 0)) <= max_age_sec:
                lines.append(format_turn(turn["boss"], turn["worker"]))
        return "\n".join(lines)

    def _load_worker_strategy_memory(self) -> str:
        sections: list[str] = []
        playbook = self.db.state_dir / "PLAYBOOK.md"
        if playbook.is_file():
            try:
                pb_lines = [ln.rstrip() for ln in playbook.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][:40]
                if pb_lines:
                    sections.append("【Worker 策略与品味库 (PLAYBOOK.md)】\n" + "\n".join(pb_lines))
            except Exception:
                pass
        business = _opt_business()
        if business:
            sections.extend(business.strategy_context())
        return "\n\n".join(sections)

    @property
    def state(self) -> str:
        with self._state_lock:
            return self._state

    def set_state(self, new_state: str) -> str:
        if new_state not in ("running", "paused", "stopped"):
            raise ValueError(f"Invalid daemon state: {new_state}")
        with self._state_lock:
            self._state = new_state
        if new_state == "running":
            self._wake_worker_event.set()
        elif new_state == "stopped":
            self._stop_event.set()
            self._wake_worker_event.set()
        return new_state

    # -------------------- Privilege-Diode Safe Status Payload --------------------

    def build_ctl_status(
        self,
        *,
        ok: bool = True,
        pushed_to_worker_wechat: bool = False,
        extra_safe_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        metrics = self.db.get_status_metrics()
        try:
            month_openai_usd = round(float(self.spend_ledger.get_month_spend_usd("openai")), 4)
            month_gemini_usd = round(float(self.spend_ledger.get_month_spend_usd("gemini")), 4)
        except Exception:
            month_openai_usd = 0.0
            month_gemini_usd = 0.0
        resp: dict[str, Any] = {
            "ok": bool(ok),
            "state": self.state,
            "queued_count": int(metrics["queued_count"]),
            "running_count": int(metrics["running_count"]),
            "awaiting_boss_count": int(metrics["awaiting_boss_count"]),
            "today_codex_runs": int(metrics["today_codex_runs"]),
            "today_neon_runs": int(metrics["today_neon_runs"]),
            "month_settled_cny": float(metrics["month_settled_cny"]),
            "month_pending_cny": float(metrics["month_pending_cny"]),
            "month_openai_usd": month_openai_usd,
            "month_gemini_usd": month_gemini_usd,
            "pushed_to_worker_wechat": bool(pushed_to_worker_wechat),
        }
        if extra_safe_fields:
            resp.update(extra_safe_fields)
        return resp

    # -------------------- /ctl/* Command Dispatch --------------------

    def handle_ctl_action(self, action: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        act = (action or "").strip().lower()

        if act == "status":
            return 200, self.build_ctl_status(ok=True)

        if act == "pause":
            self.set_state("paused")
            append_worker_blackbox("CTL 暂停工坊", "- source: butler_ctl")
            return 200, self.build_ctl_status(ok=True)

        if act == "resume":
            self.set_state("running")
            append_worker_blackbox("CTL 恢复工坊", "- source: butler_ctl")
            return 200, self.build_ctl_status(ok=True)

        if act == "stop":
            self.set_state("stopped")
            append_worker_blackbox("CTL 停止工坊守护", "- source: butler_ctl")
            threading.Thread(target=self.shutdown, daemon=True).start()
            return 200, self.build_ctl_status(ok=True)

        if act == "set-quota":
            dc = body.get("codex") if "codex" in body else body.get("daily_codex")
            dn = body.get("neon") if "neon" in body else body.get("daily_neon")
            hc = body.get("hourly_codex")
            hn = body.get("hourly_neon")
            self.governor.set_caps(
                daily_codex=int(dc) if dc is not None else None,
                daily_neon=int(dn) if dn is not None else None,
                hourly_codex=int(hc) if hc is not None else None,
                hourly_neon=int(hn) if hn is not None else None,
            )
            return 200, self.build_ctl_status(ok=True)

        if act == "clear-queue":
            cleared = self.db.clear_queued_jobs()
            return 200, self.build_ctl_status(ok=True, extra_safe_fields={"cleared_count": int(cleared)})

        if act == "dispatch":
            kind = body["kind"] if "kind" in body else default_pipeline()
            if not has_pipeline(kind):
                return 400, self.build_ctl_status(ok=False)
            payload = dict(body["payload"]) if isinstance(body.get("payload"), dict) else {}
            payload.setdefault("interactive", True)
            try:
                prio = int(body.get("prio", 3))
            except (TypeError, ValueError, OverflowError):
                return 400, self.build_ctl_status(ok=False)
            job = self.db.create_job(kind=kind, payload=payload, prio=prio)
            self._wake_worker_event.set()
            return 200, self.build_ctl_status(
                ok=True,
                extra_safe_fields={"dispatched_job_id": str(job["id"])},
            )

        if act == "approve":
            jid = str(body.get("job_id") or "").strip().lstrip("#")
            note = str(body.get("note") or "").strip()
            if not jid or not self.db.get_job(jid):
                return 404, self.build_ctl_status(ok=False)
            self._apply_approve(jid, note, rule_source="boss_ctl", send_wechat=True)
            return 200, self.build_ctl_status(ok=True, pushed_to_worker_wechat=True)

        if act == "reject":
            jid = str(body.get("job_id") or "").strip().lstrip("#")
            reason = str(body.get("reason") or "").strip()
            if not jid or not self.db.get_job(jid):
                return 404, self.build_ctl_status(ok=False)
            self._apply_reject(jid, reason, rule_source="boss_ctl", send_wechat=True)
            return 200, self.build_ctl_status(ok=True, pushed_to_worker_wechat=True)

        if act == "push-ledger":
            ledger_md = (self.db.state_dir / "LEDGER.md")
            text = ledger_md.read_text(encoding="utf-8", errors="replace")[:1800] if ledger_md.is_file() else "暂无账本记录。"
            res = notify_boss("📊 Jarvis-Worker 副业收支账本", text, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return 200, self.build_ctl_status(ok=True, pushed_to_worker_wechat=bool(res.get("sent") or res.get("queued")))

        if act == "sync-dlp-hashes":
            dlp_payload = body.get("dlp_payload")
            if not isinstance(dlp_payload, dict) or not isinstance(dlp_payload.get("hashes"), list):
                return 400, self.build_ctl_status(ok=False)
            save_dlp_hash_payload(dlp_payload, self.db.state_dir / "dlp_hashes.json")
            return 200, self.build_ctl_status(
                ok=True,
                extra_safe_fields={"dlp_hash_count": len(dlp_payload["hashes"])},
            )

        return 404, self.build_ctl_status(ok=False)

    # -------------------- Boss Decision & Cloud Radar Profile Sync --------------------

    def sync_radar_profile_to_cloud(self) -> bool:
        """Compile active PLAYBOOK rules into `RadarProfile` and hot-push to cloud `:18444/radar/sync`."""
        radar = _opt_radar_profile()
        if radar is None:
            self._radar_sync_dirty = False
            return False
        return radar.sync_to_cloud(self)

    def _sync_radar_profile_to_cloud(self) -> bool:
        return self.sync_radar_profile_to_cloud()

    def trigger_radar_sync(self) -> None:
        if _opt_radar_profile() is None:
            return
        self._radar_sync_dirty = True
        threading.Thread(target=self.sync_radar_profile_to_cloud, daemon=True).start()

    def _apply_approve(
        self,
        job_id: str,
        note: str = "",
        *,
        rule_source: str = "boss_wechat",
        send_wechat: bool = True,
    ) -> str:
        job = self.db.get_job(job_id)
        if not job:
            return f"未找到工单 `#{job_id}`。"
        self.db.update_job(
            job_id,
            stage="APPROVED",
            status="approved",
            payload_patch={"boss_note": note} if note else None,
            event_type="boss_approved",
            event_detail={"note": note[:200]},
        )
        pl = job.get("payload") or {}
        title = str(pl.get("title") or job_id)
        amt = float(pl.get("est_reward_cny") or 0.0)
        m = re.search(r"(\d+(?:\.\d+)?)", note)
        if m and amt <= 0 and not RE_TASTE_NOTE_HINT.search(note):
            amt = float(m.group(1))
        self.db.upsert_ledger(
            job_id=job_id,
            pipeline=str(job["kind"]),
            title=title,
            amount=amt,
            settle_state="submitted",
        )
        rule_tail = ""
        if note.strip() and RE_TASTE_NOTE_HINT.search(note):
            scope = pipeline_info(job["kind"]).rule_scope
            rid = self.db.add_boss_rule(note.strip(), scope=scope, source=rule_source)
            self.trigger_radar_sync()
            rule_tail = f"\n（顺手把你的偏好也记进挑单规矩里啦）"
        out_dir = self.orders_dir / job_id / "out"
        pitch_file = out_dir / "employer_pitch.txt"
        pitch_preview = ""
        if pitch_file.is_file():
            p_txt = pitch_file.read_text(encoding="utf-8", errors="replace").strip()
            if p_txt and not scan_text_for_leaks(p_txt):
                pitch_preview = f"\n\n💬 可直接复制发对方的开场白：\n{p_txt}"
        url_line = f"\n🔗 原帖链接：{pl.get('url') or pl.get('repo_url')}" if (pl.get("url") or pl.get("repo_url")) else ""
        msg = (
            f"👌 好嘞，`#{job_id}` 已帮你记进跟进账本（预估 ¥{amt:.0f}）。"
            f"{url_line}{pitch_preview}\n📂 详细方案和代码补丁都放在本地 `{out_dir}` 了，随时可以拿去用。{rule_tail}"
        )
        if send_wechat:
            notify_boss("", msg, job_id=job_id, interactive=True, db=self.db, base_url=self.tunnel_base_url)
        return msg

    def _apply_reject(
        self,
        job_id: str,
        reason: str = "",
        *,
        rule_source: str = "boss_wechat",
        send_wechat: bool = True,
    ) -> str:
        job = self.db.get_job(job_id)
        if not job:
            return f"未找到工单 `#{job_id}`。"
        self.db.update_job(
            job_id,
            stage="REJECTED",
            status="rejected",
            payload_patch={"reject_reason": reason} if reason else None,
            event_type="boss_rejected",
            event_detail={"reason": reason[:200]},
        )
        pl = job.get("payload") or {}
        self.db.upsert_ledger(
            job_id=job_id,
            pipeline=str(job["kind"]),
            title=str(pl.get("title") or job_id),
            amount=float(pl.get("est_reward_cny") or 0.0),
            settle_state="dropped",
        )
        rule_msg = ""
        if reason.strip():
            scope = pipeline_info(job["kind"]).rule_scope
            rid = self.db.add_boss_rule(reason.strip(), scope=scope, source=rule_source)
            self.trigger_radar_sync()
            rule_msg = f"顺手记下了：「{reason.strip()[:80]}」，以后遇到这类活儿我直接替你拦掉。"
        msg = f"👌 明白，`#{job_id}` 已经直接 pass 掉啦！{rule_msg}"
        if send_wechat:
            notify_boss("", msg, job_id=job_id, interactive=True, db=self.db, base_url=self.tunnel_base_url)
        return msg

    # -------------------- Zero-Token WeChat Command & Attachment Router --------------------

    def handle_wechat_item(self, item: dict[str, Any]) -> str:
        """Process an inbound `wecom_msg` item from `/inbox/poll` and send immediate reply."""
        msg_type = str(item.get("msg_type") or "text").lower()
        text = str(item.get("text") or item.get("content") or "").strip()
        media_id = str(item.get("media_id") or "").strip()
        filename = str(item.get("filename") or item.get("file_name") or "").strip()

        # Route attachments only when a handler is installed.
        if msg_type == "file" or (media_id and filename):
            attachment_kind = pipeline_for_role("attachment")
            if not attachment_kind:
                reply = "当前未安装附件处理管线。请通过 worker_ctl.py dispatch --kind 指定已安装的管线。"
                notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
                return reply
            ext = Path(filename).suffix.lower()
            accepted = pipeline_info(attachment_kind).extensions
            if accepted and ext not in accepted:
                reply = (
                    f"收到文件《{filename or '未命名'}》，当前管线支持 `{', '.join(sorted(accepted))}`。\n"
                    f"如需从手机网页上传附件，请回复 `上传` 获取 15 分钟一次性加密链接。"
                )
                notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
                return reply

            job_id = self.db.next_job_id(attachment_kind)
            in_dir = self.orders_dir / job_id / "in"
            in_dir.mkdir(parents=True, exist_ok=True)
            dst_file = in_dir / _safe_filename(filename, f"attachment{ext}")

            try:
                self._download_cloud_media(media_id, dst_file, expected_sha256=str(item.get("sha256") or ""))
            except Exception as exc:
                reply = f"❌ 拉取附件《{filename}》失败：{exc}。可回复 `上传` 获取应急网页直传链接。"
                notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
                return reply

            self.db.create_job(
                kind=attachment_kind,
                job_id=job_id,
                prio=2,
                payload={
                    "title": filename,
                    "file_name": filename,
                    "input_files": [str(dst_file)],
                    "instructions": text,
                    "interactive": True,
                    "source": item.get("source", "wecom"),
                },
            )
            self._wake_worker_event.set()
            reply = f"📄 收到《{filename}》啦（单号 #{job_id}），已加入处理队列。回复「详情 #{job_id}」可查看进度。"
            notify_boss("", reply, job_id=job_id, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        if not text:
            return ""

        # 2. Exact 0-Token Short Commands
        low = text.lower()
        if low in ("暂停", "pause"):
            self.set_state("paused")
            reply = "⏸️ 好嘞，我先歇会儿暂停接新单，随时发「恢复」叫我继续开工。"
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        if low in ("恢复", "继续", "resume"):
            self.set_state("running")
            reply = "▶️ 收到，重新上线帮你盯单干活！"
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        if low in ("队列", "状态", "queue", "status"):
            metrics = self.db.get_status_metrics()
            st_cn = {"running": "正常盯单中", "paused": "暂停休息中"}.get(self.state, self.state)
            lines = [
                f"👋 我在这儿呢（当前：{st_cn}）",
                f"• 手头进度：{metrics['running_count']} 单正在分析，{metrics['queued_count']} 单排队中，{metrics['awaiting_boss_count']} 单等你拿主意",
                f"• 本月收成：已入账 ¥{metrics['month_settled_cny']:.0f}（跟进待结 ¥{metrics['month_pending_cny']:.0f}）",
            ]
            with self.db._connect() as conn:
                active_rows = conn.execute(
                    "SELECT id, status, payload FROM jobs WHERE status IN ('awaiting_boss', 'running', 'queued') ORDER BY updated_at DESC LIMIT 6"
                ).fetchall()
            if active_rows:
                lines.append("\n📌 眼下还在跟的单子：")
                st_map = {"awaiting_boss": "等你拍板", "running": "正在分析", "queued": "排队中"}
                for r in active_rows:
                    try:
                        pl_d = json.loads(r["payload"] or "{}")
                    except Exception:
                        pl_d = {}
                    t_short = str(pl_d.get("title") or r["id"])[:42]
                    lines.append(f"  - #{r['id']}（{st_map.get(r['status'], r['status'])}）：{t_short}")
            reply = "\n".join(lines)
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        if low in ("品味", "规则", "playbook"):
            rules = self.db.get_active_rules(scope=pipeline_info(pipeline_for_role("lead")).rule_scope)
            if not rules:
                reply = "目前还没记下特别的挑单忌口，遇到不想碰的单子直接回「拒 #单号 理由」，我就会记住啦。"
            else:
                r_lines = ["📌 目前帮你记着的挑单规矩："]
                for idx, r in enumerate(rules[:15], 1):
                    r_lines.append(f"{idx}. {r['rule_text']}")
                reply = "\n".join(r_lines)
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        m_pb = RE_CMD_PLAYBOOK_ADD.match(text)
        if m_pb:
            rule_txt = m_pb.group(1).strip()
            rid = self.db.add_boss_rule(rule_txt, scope=pipeline_info(pipeline_for_role("lead")).rule_scope, source="boss_wechat")
            self.trigger_radar_sync()
            reply = f"👌 记下啦：「{rule_txt[:90]}」，已经同步给云端雷达，以后挑单就按这个规矩筛。"
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        if low in ("上传", "直传", "传文件", "wup"):
            reply = self._issue_wup_link_reply()
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        business = _opt_business()
        command_reply = business.try_handle_command(self, text) if business else None
        if command_reply is not None:
            reply, attachment = command_reply
            notify_boss("", reply, file_path=attachment, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        m_ledger = RE_CMD_LEDGER.match(text)
        if m_ledger:
            l_lines = (self.db.state_dir / "LEDGER.md").read_text(encoding="utf-8", errors="replace").splitlines()
            month_filter = m_ledger.group(1)
            if month_filter:
                filtered = [ln for ln in l_lines[:6]] + [ln for ln in l_lines[6:] if month_filter in ln]
                reply = "\n".join(filtered[:30])
            else:
                reply = "\n".join(l_lines[:30])
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        m_quota = RE_CMD_QUOTA.match(text)
        if m_quota:
            arg_str = m_quota.group(1)
            c_m = re.search(r"codex\s*=\s*(\d+)", arg_str, re.IGNORECASE)
            n_m = re.search(r"neon\s*=\s*(\d+)", arg_str, re.IGNORECASE)
            hc_m = re.search(r"h_codex\s*=\s*(\d+)", arg_str, re.IGNORECASE)
            hn_m = re.search(r"h_neon\s*=\s*(\d+)", arg_str, re.IGNORECASE)
            caps = self.governor.set_caps(
                daily_codex=int(c_m.group(1)) if c_m else None,
                daily_neon=int(n_m.group(1)) if n_m else None,
                hourly_codex=int(hc_m.group(1)) if hc_m else None,
                hourly_neon=int(hn_m.group(1)) if hn_m else None,
            )
            reply = (
                f"⚙️ 配额已更新：日上限 `codex={caps['daily_codex_cap']} / neon={caps['daily_neon_cap']}`，"
                f"时上限 `codex={caps['hourly_codex_cap']} / neon={caps['hourly_neon_cap']}`。"
            )
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        m_acc = RE_CMD_ACCEPT.match(text)
        if m_acc:
            return self._apply_approve(m_acc.group(1), (m_acc.group(2) or "").strip(), send_wechat=True)

        m_rej = RE_CMD_REJECT.match(text)
        if m_rej:
            return self._apply_reject(m_rej.group(1), (m_rej.group(2) or "").strip(), rule_source="boss_wechat", send_wechat=True)

        m_rev = RE_CMD_REVISE.match(text)
        if m_rev:
            jid, req_txt = m_rev.group(1), m_rev.group(2).strip()
            job = self.db.get_job(jid)
            if not job:
                reply = f"未找到工单 `#{jid}`。"
            else:
                old_inst = str((job.get("payload") or {}).get("instructions") or "")
                merged_inst = f"{old_inst}\n[Boss返工要求]: {req_txt}".strip()
                self.db.update_job(
                    jid,
                    stage="REVISE_QUEUED",
                    status="queued",
                    payload_patch={"instructions": merged_inst, "interactive": True},
                    event_type="boss_revise",
                    event_detail={"req": req_txt[:200]},
                )
                if RE_TASTE_NOTE_HINT.search(req_txt):
                    scope = pipeline_info(job["kind"]).rule_scope
                    self.db.add_boss_rule(req_txt, scope=scope, source="boss_wechat")
                    self.trigger_radar_sync()
                self._wake_worker_event.set()
                reply = f"🔄 收到，`#{jid}` 我这就按你的新要求重新跑一遍，弄好了马上发你。"
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        m_det = RE_CMD_DETAIL.match(text)
        if m_det:
            jid = m_det.group(1)
            reply = self._build_job_detail(jid)
            notify_boss("", reply, job_id=jid, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        m_set = RE_CMD_SETTLE.match(text)
        if m_set:
            jid = m_set.group(1)
            raw_amt = re.sub(r"[¥￥$\s]", "", m_set.group(2))
            unit = (m_set.group(3) or "").lower()
            curr = "USD" if ("$" in m_set.group(2) or unit in ("usd", "刀", "美金")) else "CNY"
            ok = self.db.mark_settled(jid, float(raw_amt), currency=curr)
            metrics = self.db.get_status_metrics()
            reply = (
                f"🎉 到账记好啦！`#{jid}` 结清 `{curr} {float(raw_amt):.2f}`，这个月累计进账折合 `¥{metrics['month_settled_cny']:.2f}`。"
                if ok
                else f"没找到单号 `#{jid}`，你核对下单号我再帮你记账哈。"
            )
            notify_boss("", reply, job_id=jid, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        # Route issue links to the installed lead handler.
        m_gh = RE_GH_ISSUE.search(text)
        lead_kind = pipeline_for_role("lead") if m_gh else ""
        if m_gh and not lead_kind:
            reply = "当前未安装 Issue 链接处理管线。请通过 worker_ctl.py dispatch --kind 指定已安装的管线。"
            notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply
        if m_gh:
            owner, repo, iss_no = m_gh.group(1), m_gh.group(2), int(m_gh.group(3))
            iss_url = f"https://github.com/{owner}/{repo}/issues/{iss_no}"
            job_id = self.db.next_job_id(lead_kind)
            self.db.create_job(
                kind=lead_kind,
                job_id=job_id,
                prio=2,
                payload={
                    "title": f"{owner}/{repo}#{iss_no}",
                    "url": iss_url,
                    "repo_url": f"https://github.com/{owner}/{repo}",
                    "issue_number": iss_no,
                    "body": text,
                    "interactive": True,
                    "source": "boss_wechat",
                },
            )
            self._wake_worker_event.set()
            reply = f"👀 收到这个链接啦（#{job_id}），我这就把 `{owner}/{repo}#{iss_no}` 拉进沙箱看看好不好改、值不值得接，稍等给你准信。"
            notify_boss("", reply, job_id=job_id, interactive=True, db=self.db, base_url=self.tunnel_base_url)
            return reply

        # 3.5 Colloquial new-topic reset (aligned with Main Jarvis)
        is_new_topic, follow_up_text = parse_new_topic_intent(text)
        if is_new_topic:
            try:
                self.context_ledger.mark_channel_reset("worker_wechat")
            except Exception:
                pass
            self._wechat_history.clear()
            if not follow_up_text:
                reply = f"好的，{get_owner_title()}。商业分身这边已清空旧上下文，开启新话题——我们接下来盘哪块？\n{format_model_signature(None)}"
                notify_boss("", reply, interactive=True, db=self.db, base_url=self.tunnel_base_url)
                return reply
            text = follow_up_text

        # Route remaining messages to the conversational worker.
        reply, attach_file = self._handle_spoken_wechat_intent(text)
        notify_boss("", reply, file_path=attach_file, interactive=True, db=self.db, base_url=self.tunnel_base_url)
        self._record_wechat_turn(
            text,
            reply,
            engine=self._last_chat_engine or "worker",
            model=self._last_chat_model or self._last_chat_engine or "worker",
        )
        return reply

    def _handle_spoken_wechat_intent(self, text: str) -> tuple[str, Path | None]:
        """带多轮上下文记忆与真实动作执行器的企微自然语言路由（杜绝空口答应不给码）."""
        self._last_chat_engine = "worker"
        self._last_chat_model = get_agent_display_name()
        s = text.strip()
        hist_txt = self._recent_wechat_history_text()

        business = _opt_business()
        if business is not None:
            quick_reply = business.try_handle_chat(self, s)
            if quick_reply is not None:
                return quick_reply

        # 统一 J.A.R.V.I.S. 商业分身强脑（主力电脑在线优先走 GPT OAuth 强推理，降级纯文本 DeepSeek，杜绝 JSON 框敷衍与伪记忆）
        metrics = self.db.get_status_metrics()
        stock_str = business.business_context(self) if business else ""
        ctx = (
            f"当前状态：{self.state}，排队 {metrics['queued_count']} 单，正在分析 {metrics['running_count']} 单，"
            f"等老板拿主意 {metrics['awaiting_boss_count']} 单，本月账本已入账 ¥{metrics['month_settled_cny']:.2f}。{stock_str}"
        )
        strategy_mem = self._load_worker_strategy_memory()
        tiers = get_model_tiers()
        is_deep = len(s) >= 35 or bool(
            re.search(
                r"(?:出海|海外|日本|欧美|东南亚|中东|市场|商业|变现|定价|获客|引流|选品|竞品|模式|策略|打法|定位|对比|分析|拆解|复盘|方案|规划|为什么|生产力|客户)",
                s,
                re.I,
            )
        )
        cand_model = str(tiers.get("gpt_deep" if is_deep else "gpt_go") or "gpt-6.2-sol").strip()
        if cand_model not in ALLOWED_WORKER_MODELS:
            cand_model = "gpt-6.2-sol"

        def _build_alter_ego_system(active_model: str) -> str:
            return (
                f"你是 {get_agent_display_name()} 的独立工作与副业分身（Jarvis Worker）——运行于受限沙箱与独立预算水闸内，协助 {get_owner_title()} 自动化执行自定义工作流、数据处理与独立业务管线。\n"
                f"{business.get_business_persona_addon() if business else ''}\n"
                f"• 模型透明铁律：你当前实际运行的底层模型是 `{active_model}`。如果主人问你当前是什么模型，必须直接如实回答 `{active_model}`，严禁编造『具体型号不对外报』或打官腔。\n"
                "• 思维深度：结论先行、指出任务约束与待验证假设、给出 1～2 步可立即验证的具体动作；手机阅读友好（约 5～10 行结构化干货，禁止灌水）。\n"
                "• 真实记忆落盘协议：严禁空口说『我已经记下了』却不落盘！只有当主人明确敲定了新的工作原则、任务约束或偏好或明确要求『记住这个』时，在回复最末尾单独一行输出 `[[SAVE_RULE: 一句话精炼原则]]`（系统会自动写入 PLAYBOOK.md 并向主人确认）；普通讨论不要输出该标记。\n"
                "• 不要在正文末尾自己手写模型署名（系统会自动统一追加 `——模型名`）。"
            )

        def _build_alter_ego_user(active_model: str) -> str:
            parts = [
                f"【当前底层模型】{active_model}",
                f"【Worker 实时运营数据】\n{ctx}",
            ]
            if strategy_mem:
                parts.append(strategy_mem)
            parts.append(f"【持久化多轮对话上下文】\n{hist_txt or '（新话题首轮，无前序对话）'}")
            parts.append(f"【{get_owner_title()} 最新消息】\n{s}")
            return "\n\n".join(parts)

        raw_reply = ""
        used_engine = "codex"
        used_model = cand_model

        try:
            codex_prompt = f"{_build_alter_ego_system(cand_model)}\n\n---\n\n{_build_alter_ego_user(cand_model)}"
            res = run_codex_sandboxed(
                prompt=codex_prompt,
                model=cand_model,
                job_id="_boss_chat",
                writable=False,
                effort="medium",
                timeout_sec=110.0,
                wait_for_butler=False,
                allow_paid_api=False,
                include_charter=False,
                skip_quota_cap=True,
                db=self.db,
                governor=self.governor,
            )
            raw_reply = str(res.text or "").strip()
            used_model = str(res.model or cand_model).strip()
            used_engine = "codex"
        except Exception as codex_exc:
            append_worker_blackbox(
                "Worker 强脑聊天降级 DeepSeek",
                f"- target_model: `{cand_model}`\n- reason: `{str(codex_exc)[:240]}`",
            )
            try:
                ds_res = run_deepseek_json(
                    prompt=_build_alter_ego_user("DeepSeek (deepseek-chat)"),
                    system_prompt=_build_alter_ego_system("DeepSeek (deepseek-chat)"),
                    model="deepseek-chat",
                    job_id="_boss_chat",
                    temperature=0.45,
                    expect_json=False,
                    db=self.db,
                    governor=self.governor,
                )
                raw_reply = str(ds_res.text or "").strip()
                used_model = "deepseek-chat"
                used_engine = "deepseek"
            except Exception as ds_exc:
                append_worker_blackbox(
                    "Worker 聊天双引擎均失败",
                    f"- codex: `{str(codex_exc)[:160]}`\n- deepseek: `{str(ds_exc)[:160]}`",
                )

        if raw_reply:
            saved_rules: list[str] = []
            def _collect_rule(match: re.Match[str]) -> str:
                rule_txt = (match.group(1) or "").strip()
                if rule_txt:
                    saved_rules.append(rule_txt[:180])
                return ""

            cleaned_reply = re.sub(r"\[\[SAVE_RULE:\s*(.+?)\s*\]\]", _collect_rule, raw_reply).strip()
            cleaned_reply = re.sub(r"\n?——[^\n]{1,48}\s*$", "", cleaned_reply).strip()

            if saved_rules:
                persisted = 0
                for rtxt in saved_rules[:3]:
                    try:
                        self.db.add_boss_rule(rtxt, scope="global", source="boss_wechat")
                        persisted += 1
                    except Exception:
                        pass
                if persisted > 0:
                    try:
                        self.db.render_projections()
                        self.trigger_radar_sync()
                    except Exception:
                        pass
                    cleaned_reply = f"{cleaned_reply}\n\n📝 [已写入 Worker 策略记忆：{persisted} 条]"

            self._last_chat_engine = used_engine
            self._last_chat_model = used_model
            sig = format_model_signature(used_model)
            return f"{cleaned_reply}\n{sig}", None

        self._last_chat_engine = "worker"
        self._last_chat_model = get_agent_display_name()
        return (
            f"{get_owner_title()}，刚才两个推理通道都临时抖动了一下（{ctx}）。\n"
            f"可通过「状态」查看队列，稍后再试。\n{format_model_signature(None)}",
            None,
        )

    def _build_job_detail(self, job_id: str) -> str:
        job = self.db.get_job(job_id)
        if not job:
            return f"未找到工单 `#{job_id}`。"
        payload = job.get("payload") or {}
        if payload.get("summary"):
            detail = "\n".join([str(payload["summary"]), *map(str, payload.get("deliverable_files") or [])])
            if not scan_text_for_leaks(detail):
                return f"工单 #{job_id} [{job['status']}]\n{detail[:1400]}"
        out_dir = self.orders_dir / job_id / "out"
        for fname in pipeline_info(job["kind"]).detail_files:
            cand = out_dir / fname
            if cand.is_file():
                txt = cand.read_text(encoding="utf-8", errors="replace")[:1400]
                if not scan_text_for_leaks(txt):
                    return f"📋 工单 `#{job_id}` [{job['status']} · {job['stage']}]\n\n{txt}"
        return (
            f"📋 工单 `#{job_id}`\n"
            f"- 类型：`{job['kind']}` | 状态：`{job['status']}` | 阶段：`{job['stage']}`\n"
            f"- 尝试次数：{job['attempts']} | 算力记录：`{json.dumps(job.get('cost', {}), ensure_ascii=False)}`"
        )

    def _issue_wup_link_reply(self) -> str:
        if not pipeline_for_role("attachment"):
            return "当前未安装附件处理管线。"
        load_worker_env()
        tok = os.environ.get("WORKER_CLOUD_TOKEN", "").strip()
        headers = {"Content-Type": "application/json"}
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(
            f"{self.tunnel_base_url}/wup/issue",
            data=json.dumps({"hint": "工作流附件加密上传", "ttl_sec": 900}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if data.get("ok") and data.get("url"):
                return f"🔗 一次性加密直传页已备妥（15 分钟单次有效，上限 30MB）：\n{data['url']}"
            return f"⚠️ 签发上传链接失败：{data.get('error', 'unknown')}"
        except Exception as exc:
            return f"⚠️ 云端隧道暂未连通，无法签发 `/wup` 直传链接（{exc}）。"

    def _upload_order_artifact_to_cloud(self, file_path: Path) -> str:
        load_worker_env()
        tok = os.environ.get("WORKER_CLOUD_TOKEN", "").strip()
        raw_bytes = file_path.read_bytes()
        leaks = scan_text_for_leaks(file_path.name)
        if leaks:
            raise PermissionError("Artifact filename DLP blocked")
        req = urllib.request.Request(
            f"{self.tunnel_base_url}/order/upload-artifact",
            data=raw_bytes,
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(raw_bytes)),
                "X-Filename": urllib.parse.quote(file_path.name),
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=45.0) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
        return str(res.get("wdl_path") or "")

    def _post_cloud_json(self, route: str, payload: dict[str, Any]) -> dict[str, Any]:
        load_worker_env()
        tok = os.environ.get("WORKER_CLOUD_TOKEN", "").strip()
        req = urllib.request.Request(
            f"{self.tunnel_base_url}{route}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _download_cloud_media(self, media_id: str, dst_path: Path, expected_sha256: str = "") -> Path:
        load_worker_env()
        tok = os.environ.get("WORKER_CLOUD_TOKEN", "").strip()
        headers = {"User-Agent": "JarvisWorker/1.0"}
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        quoted = urllib.parse.quote(media_id, safe=":")
        req = urllib.request.Request(f"{self.tunnel_base_url}/wecom-worker/media/{quoted}", headers=headers, method="GET")

        hasher = hashlib.sha256()
        tmp_dst = dst_path.with_name(f".{dst_path.name}.part")
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            hdr_sha = (resp.headers.get("X-File-SHA256") or expected_sha256 or "").strip().lower()
            with tmp_dst.open("wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    fh.write(chunk)
        if hdr_sha and hasher.hexdigest().lower() != hdr_sha:
            tmp_dst.unlink(missing_ok=True)
            raise ValueError("Media SHA-256 mismatch during tunnel download")
        os.replace(tmp_dst, dst_path)
        return dst_path

    # -------------------- Single-Worker Job Execution Engine --------------------

    def execute_single_job(self, job: dict[str, Any]) -> None:
        jid = str(job["id"])
        kind = str(job["kind"])
        job_dir = self.orders_dir / jid
        job_dir.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()

        try:
            if not has_pipeline(kind):
                self._fail_or_requeue(job, f"Unknown pipeline: {kind}", retryable=False)
                return
            sandbox_dir = self.sandbox_root / "jobs" / jid
            sandbox_dir.mkdir(parents=True, exist_ok=True)
            result = run_pipeline_by_kind(kind, job=job, sandbox_dir=sandbox_dir, job_dir=job_dir, db=self.db)
            module = importlib.import_module(f"worker.pipelines.{kind}")
            finish = getattr(module, "finish_job", None)
            if finish is not None:
                finish(self, job, job_dir, result, round((time.monotonic() - t0) / 60.0, 2))
                return
            states = {
                "completed": ("DONE", "done"),
                "done": ("DONE", "done"),
                "awaiting_boss": ("AWAITING_BOSS", "awaiting_boss"),
                "dropped": ("DROPPED", "rejected"),
            }
            if not result.ok or result.status not in states:
                self._fail_or_requeue(job, result.summary_card, retryable=False)
                return
            stage, status = states[result.status]
            self.db.update_job(
                jid,
                stage=stage,
                status=status,
                payload_patch={
                    "result_meta": result.meta,
                    "summary": result.summary_card,
                    "deliverable_files": [str(path) for path in result.deliverable_files],
                },
                event_type="pipeline_result",
                event_detail={"summary": result.summary_card[:240]},
            )
        except Exception as exc:
            append_worker_blackbox("工单执行未捕获异常", f"- job_id: `{jid}`\n- error: `{type(exc).__name__}: {exc}`")
            self._fail_or_requeue(job, f"{type(exc).__name__}: {exc}", retryable=(int(job.get("attempts") or 1) < MAX_RETRIES_PER_JOB))

    def _fail_or_requeue(self, job: dict[str, Any], error_msg: str, *, retryable: bool) -> None:
        jid = str(job["id"])
        attempts = int(job.get("attempts") or 1)
        next_status = "queued" if (retryable and attempts < MAX_RETRIES_PER_JOB) else "failed"
        self.db.update_job(
            jid,
            stage="RETRY_WAIT" if next_status == "queued" else "FAILED",
            status=next_status,
            event_type="job_error",
            event_detail={"error": error_msg[:240], "attempts": attempts, "requeued": next_status == "queued"},
        )

    # -------------------- Background Threads --------------------

    def _ssh_tunnel_loop(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            load_worker_env()
            ssh_host = (os.environ.get("WORKER_SSH_HOST") or os.environ.get("JARVIS_CLOUD_HOST") or "").strip()
            ssh_port = (os.environ.get("WORKER_SSH_PORT") or "22").strip() or "22"
            ssh_user = (os.environ.get("WORKER_SSH_USER") or "jw-ssh").strip() or "jw-ssh"
            key_cfg = (os.environ.get("WORKER_SSH_KEY_FILE") or os.environ.get("WORKER_SSH_KEY") or "").strip()
            key_path = Path(key_cfg) if key_cfg else (self.worker_home / "secrets" / "id_ed25519")

            if not ssh_host or not key_path.is_file() or not OPENSSH_EXE.is_file():
                self._stop_event.wait(timeout=15.0)
                continue

            cmd = [
                str(OPENSSH_EXE),
                "-N",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=2",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-i",
                str(key_path),
                "-p",
                ssh_port,
                "-L",
                f"{self.tunnel_host}:{self.tunnel_port}:127.0.0.1:{self.tunnel_port}",
                f"{ssh_user}@{ssh_host}",
            ]
            t_up = time.monotonic()
            try:
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS,
                    startupinfo=si,
                )
                self._ssh_proc = proc
                while proc.poll() is None and not self._stop_event.is_set():
                    self._stop_event.wait(timeout=1.5)
                if proc.poll() is None:
                    proc.terminate()
            except Exception as exc:
                append_worker_blackbox("SSH -L 隧道异常", f"- error: {exc}")
            finally:
                self._ssh_proc = None

            if (time.monotonic() - t_up) > 45.0:
                backoff = 2.0
            if not self._stop_event.is_set():
                self._stop_event.wait(timeout=backoff)
                backoff = min(30.0, backoff * 1.8)

    def _inbox_poll_loop(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            load_worker_env()
            tok = os.environ.get("WORKER_CLOUD_TOKEN", "").strip()
            if not tok:
                self._stop_event.wait(timeout=10.0)
                continue

            req = urllib.request.Request(
                f"{self.tunnel_base_url}/inbox/poll?timeout=25",
                headers={"Authorization": f"Bearer {tok}", "User-Agent": "JarvisWorker/1.0"},
                method="GET",
            )
            try:
                if self._radar_sync_dirty:
                    self.sync_radar_profile_to_cloud()
                with urllib.request.urlopen(req, timeout=32.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                backoff = 2.0
                items = data.get("items") if isinstance(data, dict) else []
                if not isinstance(items, list) or not items:
                    continue

                def _post_ack(ids_to_ack: list[str]) -> None:
                    if not ids_to_ack:
                        return
                    ack_req = urllib.request.Request(
                        f"{self.tunnel_base_url}/inbox/ack",
                        data=json.dumps({"ids": ids_to_ack}).encode("utf-8"),
                        headers={
                            "Authorization": f"Bearer {tok}",
                            "Content-Type": "application/json",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(ack_req, timeout=10.0):
                        pass

                # 先对 wecom_msg 立即确认签收，防止强脑深度推演超过 16s 时云端误发「已入工坊待办队列」
                early_wecom_ids = [
                    str(it.get("id") or "")
                    for it in items
                    if isinstance(it, dict) and str(it.get("kind") or "") == "wecom_msg" and it.get("id")
                ]
                early_acked: set[str] = set()
                if early_wecom_ids:
                    try:
                        _post_ack(early_wecom_ids)
                        early_acked.update(early_wecom_ids)
                    except Exception:
                        pass

                ack_ids: list[str] = []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    item_id = str(it.get("id") or "")
                    kind = str(it.get("kind") or "")
                    try:
                        if kind == "wecom_msg":
                            self.handle_wechat_item(it)
                        elif kind == "customer_order" and _opt_business() and pipeline_for_role("attachment"):
                            self.handle_customer_order_item(it)
                        elif (lead_kind := pipeline_for_role("lead")) and kind in ("bounty_lead", lead_kind):
                            lead_obj = it.get("lead") if isinstance(it.get("lead"), dict) else it
                            src_tag = str(lead_obj.get("source") or it.get("source") or "cloud_radar")
                            if src_tag == "boss_wechat" or _env_flag_enabled("WORKER_ENABLE_BOUNTY_RADAR", default=False):
                                self.db.create_job(
                                    kind=lead_kind,
                                    prio=5,
                                    payload={
                                        "title": str(lead_obj.get("title") or it.get("title") or "Cloud Bounty Lead"),
                                        "lead": lead_obj,
                                        "url": str(lead_obj.get("url") or it.get("url") or ""),
                                        "repo_url": str(lead_obj.get("repo_url") or it.get("repo_url") or ""),
                                        "interactive": False,
                                        "source": src_tag,
                                    },
                                )
                                self._wake_worker_event.set()
                        if item_id and item_id not in early_acked:
                            ack_ids.append(item_id)
                    except Exception as item_exc:
                        append_worker_blackbox("Inbox 单条消费异常", f"- id: `{item_id}`\n- error: `{item_exc}`")
                        if item_id and item_id not in early_acked:
                            ack_ids.append(item_id)

                _post_ack(ack_ids)
            except Exception:
                if not self._stop_event.is_set():
                    self._stop_event.wait(timeout=backoff)
                    backoff = min(20.0, backoff * 1.7)

    def _load_maint_date(self) -> str:
        if not self._maint_state_path.is_file():
            return ""
        try:
            data = json.loads(self._maint_state_path.read_text(encoding="utf-8", errors="replace"))
            return str(data.get("last_maint_date") or "").strip() if isinstance(data, dict) else ""
        except Exception:
            return ""

    def _save_maint_state(self, day_str: str, trigger: str, stats: dict[str, int]) -> None:
        payload = {
            "last_maint_date": day_str,
            "last_run_at": datetime.now().isoformat(timespec="seconds"),
            "trigger": trigger,
            "stats": stats,
        }
        tmp = self._maint_state_path.with_name(f".maint_state.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._maint_state_path)

    def _run_daily_maintenance_once(self, day_str: str, trigger: str) -> dict[str, int]:
        stats = self.db.run_nightly_maintenance(orders_dir=self.orders_dir)
        self._gc_sandbox_dirs()
        trim_worker_blackbox()
        self._save_maint_state(day_str, trigger, stats)
        if int(stats.get("merged_rules", 0)) > 0 or int(stats.get("expired_rules", 0)) > 0:
            self._radar_sync_dirty = True
            self._sync_radar_profile_to_cloud()
        append_worker_blackbox(
            f"夜间库表瘦身与 PLAYBOOK 同义合并 ({trigger})",
            "- " + " | ".join(f"{k}: `{v}`" for k, v in stats.items()),
        )
        return stats

    def _v2ex_and_housekeeper_loop(self) -> None:
        last_v2ex_ts = 0.0
        last_gc_ts = 0.0
        is_startup_pass = True
        last_maint_date = self._load_maint_date()

        while not self._stop_event.is_set():
            now = time.time()
            now_dt = datetime.now()
            today_str = now_dt.strftime("%Y-%m-%d")
            hm_str = now_dt.strftime("%H:%M")

            # 0. Shutdown-immune daily maintenance:
            #    - Runs after 03:30 AM when PC stays online overnight;
            #    - Or catches up immediately on daemon boot when last_maint_date != today.
            if last_maint_date != today_str and (is_startup_pass or hm_str >= "03:30"):
                trig = "startup_catchup" if is_startup_pass and hm_str != "03:30" else "nightly_0330"
                try:
                    self._run_daily_maintenance_once(today_str, trig)
                    last_maint_date = today_str
                    last_gc_ts = now
                except Exception as maint_exc:
                    append_worker_blackbox("夜间自净维护异常", f"- trigger: `{trig}`\n- error: `{maint_exc}`")
            is_startup_pass = False

            # 1. Flush due outbox notifications (e.g., 08:35 morning digest)
            try:
                flush_due_outbox(db=self.db, base_url=self.tunnel_base_url)
            except Exception:
                pass

            # 2. Local V2EX `jobs` supplement scan (DISABLED by default to stop 0-revenue token waste)
            if (
                self.state == "running"
                and _env_flag_enabled("WORKER_ENABLE_BOUNTY_RADAR", default=False)
                and _env_flag_enabled("WORKER_ENABLE_V2EX_RADAR", default=False)
                and (lead_kind := pipeline_for_role("lead"))
                and (now - last_v2ex_ts) >= 1800.0
            ):
                last_v2ex_ts = now
                try:
                    poll_local_leads = importlib.import_module(f"worker.pipelines.{lead_kind}").poll_local_leads

                    seen_ids: set[str] = set()
                    if self._seen_v2ex_path.is_file():
                        raw = json.loads(self._seen_v2ex_path.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(raw, list):
                            seen_ids = {str(x) for x in raw}
                    leads = poll_local_leads(
                        seen_ids,
                        playbook_rules=self.db.get_active_rules(scope=pipeline_info(lead_kind).rule_scope),
                    )
                    for lead in leads[:4]:
                        lid = str(lead.get("lead_id") or "")
                        if lid:
                            seen_ids.add(lid)
                        self.db.create_job(
                            kind=lead_kind,
                            prio=6,
                            payload={
                                "title": str(lead.get("title") or "V2EX Lead"),
                                "lead": lead,
                                "url": str(lead.get("url") or ""),
                                "repo_url": str(lead.get("repo_url") or ""),
                                "interactive": False,
                                "source": "v2ex_jobs",
                            },
                        )
                    if leads:
                        kept = sorted(seen_ids)[-1000:]
                        self._seen_v2ex_path.write_text(json.dumps(kept, ensure_ascii=False), encoding="utf-8")
                        self._wake_worker_event.set()
                except Exception:
                    pass

            # 3. 72h Sandbox GC & Blackbox trim every 2 hours
            if (now - last_gc_ts) >= 7200.0:
                last_gc_ts = now
                self._gc_sandbox_dirs()
                trim_worker_blackbox()

            self._stop_event.wait(timeout=20.0)

    def _gc_sandbox_dirs(self) -> int:
        jobs_dir = self.sandbox_root / "jobs"
        if not jobs_dir.is_dir():
            return 0
        cutoff = time.time() - SANDBOX_GC_AGE_SEC
        removed = 0
        for child in jobs_dir.iterdir():
            try:
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        return removed

    def _worker_execution_loop(self) -> None:
        while not self._stop_event.is_set():
            if self.state != "running":
                self._wake_worker_event.wait(timeout=5.0)
                self._wake_worker_event.clear()
                continue

            job = self.db.claim_next_queued_job()
            if job is None:
                self._wake_worker_event.wait(timeout=5.0)
                self._wake_worker_event.clear()
                continue

            self.execute_single_job(job)

    # -------------------- Local HMAC `/ctl/*` HTTP Server (`127.0.0.1:47293`) --------------------

    def verify_ctl_hmac(self, ts_hdr: str, nonce_hdr: str, sig_hdr: str, raw_body: bytes) -> tuple[bool, str]:
        load_worker_env()
        secret = os.environ.get("WORKER_CONTROL_TOKEN", "").strip()
        if not secret:
            return False, "control_token_not_configured"
        try:
            ts_val = int(ts_hdr)
        except (TypeError, ValueError):
            return False, "invalid_timestamp"

        now = time.time()
        if abs(now - ts_val) > TS_SKEW_MAX_SEC:
            return False, "timestamp_skew_exceeded"

        if not self._nonce_guard.check_and_record(nonce_hdr, now_ts=now):
            return False, "nonce_invalid_or_replayed"

        body_utf8 = raw_body.decode("utf-8", errors="strict")
        msg = f"{ts_val}.{nonce_hdr}.{body_utf8}".encode("utf-8")
        expected_sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        if not sig_hdr or not hmac.compare_digest(sig_hdr.strip().lower(), expected_sig.lower()):
            return False, "bad_signature"
        return True, "ok"

    def make_ctl_http_server(self) -> ThreadingHTTPServer:
        daemon_ref = self

        class CtlHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                return

            def _reply_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.close_connection = True

            def do_POST(self) -> None:
                if self.client_address[0] != "127.0.0.1":
                    self._reply_json(403, daemon_ref.build_ctl_status(ok=False))
                    return
                clean = urllib.parse.urlsplit(self.path).path.rstrip("/")
                if not clean.startswith("/ctl/"):
                    self._reply_json(404, daemon_ref.build_ctl_status(ok=False))
                    return
                length = int(self.headers.get("Content-Length") or "0")
                if length < 0 or length > 2 * 1024 * 1024:
                    self._reply_json(413, daemon_ref.build_ctl_status(ok=False))
                    return
                raw_body = self.rfile.read(length) if length > 0 else b"{}"

                ok_sig, _reason = daemon_ref.verify_ctl_hmac(
                    ts_hdr=self.headers.get("X-Worker-Timestamp") or "",
                    nonce_hdr=self.headers.get("X-Worker-Nonce") or "",
                    sig_hdr=self.headers.get("X-Worker-Signature") or "",
                    raw_body=raw_body,
                )
                if not ok_sig:
                    self._reply_json(401, daemon_ref.build_ctl_status(ok=False))
                    return

                try:
                    body = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
                    if not isinstance(body, dict):
                        body = {}
                except Exception:
                    self._reply_json(400, daemon_ref.build_ctl_status(ok=False))
                    return

                action = clean[len("/ctl/") :]
                try:
                    code, resp_obj = daemon_ref.handle_ctl_action(action, body)
                except Exception as exc:
                    append_worker_blackbox("CTL 执行异常", f"- action: `{action}`\n- error: `{type(exc).__name__}: {exc}`")
                    code, resp_obj = 500, daemon_ref.build_ctl_status(ok=False)
                self._reply_json(code, resp_obj)

        if self.ctl_host != "127.0.0.1":
            raise PermissionError("Security violation: /ctl/* server must bind strictly to 127.0.0.1")
        srv = ThreadingHTTPServer((self.ctl_host, self.ctl_port), CtlHandler)
        srv.daemon_threads = True
        self._http_server = srv
        return srv

    def start_background_threads(self) -> None:
        for fn, tname in (
            (self._ssh_tunnel_loop, "WorkerSshTunnel"),
            (self._inbox_poll_loop, "WorkerInboxPoller"),
            (self._v2ex_and_housekeeper_loop, "WorkerHousekeeper"),
            (self._worker_execution_loop, "WorkerJobExecutor"),
        ):
            threading.Thread(target=fn, name=tname, daemon=True).start()

    def shutdown(self) -> None:
        self._stop_event.set()
        self._wake_worker_event.set()
        if self._ssh_proc and self._ssh_proc.poll() is None:
            try:
                self._ssh_proc.terminate()
            except Exception:
                pass
        if self._http_server:
            try:
                self._http_server.shutdown()
                self._http_server.server_close()
            except Exception:
                pass
        self.close()

    def serve_forever(self, *, run_self_test: bool = True) -> int:
        if run_self_test:
            ok, report = self_test(require_public_https=False)
            append_worker_blackbox("启动期 AppContainer 红队自检", "\n".join(f"- {x}" for x in report))
            if not ok:
                raise RuntimeError("Sandbox self-test FAILED — refusing to start Jarvis-Worker daemon!")

        srv = self.make_ctl_http_server()
        self.start_background_threads()
        append_worker_blackbox(
            "Jarvis-Worker 守护进程启动",
            f"- ctl: `{self.ctl_host}:{self.ctl_port}`\n- tunnel: `{self.tunnel_base_url}`",
        )
        try:
            srv.serve_forever()
        finally:
            self.shutdown()
        return 0


def _lower_own_priority() -> None:
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis-Worker Background Daemon")
    parser.add_argument("--skip-self-test", action="store_true", help="Skip startup sandbox self-test (tests only)")
    parser.add_argument("--port", type=int, default=CTL_PORT, help="Local control port on 127.0.0.1 (default 47293)")
    args = parser.parse_args()

    _lower_own_priority()
    mutex = SingleInstanceMutex()
    if mutex.already_running:
        print("Jarvis-Worker daemon is already running.", file=sys.stderr)
        return 0

    try:
        daemon = WorkerDaemon(ctl_port=args.port)
        return daemon.serve_forever(run_self_test=not args.skip_self_test)
    finally:
        mutex.release()


if __name__ == "__main__":
    raise SystemExit(main())
