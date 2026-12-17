"""Shared timing, governance and resource limits for cloud owner tasks."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from core.device_anchor import VALID_DEVICE_FP_RE
from core.identity import private_json_lock, read_private_json, write_private_json
from core.paths import require_plain_path

PRESENCE_ONLINE_SEC = 25.0
FAST_OFFLINE_GRACE_SEC = 5.0
LEASE_TTL_SEC = 45.0
LEASE_RENEW_INTERVAL_SEC = 15.0
MAX_LEASE_RUN_SEC = 600.0
MAX_PENDING_PER_SLOT = 6
DEFAULT_DAILY_OFFLINE_LIMIT = 0
PRIMARY_DAILY_OFFLINE_LIMIT = 40
VALID_TENANT_ROLES = frozenset({"member", "codev"})
OFFLINE_QUOTA_NOTICE = (
    "本机当前离线，且今日云端共享顶班额度已达上限，请开启电脑或为该槽位配置独立离线 API Key。"
)
OFFLINE_KEY_REQUIRED = "电脑当前离线。请开机继续，或在管理面板配置自己的离线 API Key。"
SLOT_PAUSED_NOTICE = "该管家云端槽位已由总部暂停服务。"
MAX_RUN_NOTICE = "任务在本机执行已超过 10 分钟上限，已释放队列；如需继续请在桌面端查看。"


def last_presence_timestamp(record: dict) -> float:
    return max(float(record.get(key, 0)) for key in ("poll_started_ts", "poll_ended_ts", "renew_ts"))


def is_presence_online(
    presence_record: dict | None, now: float, threshold: float = PRESENCE_ONLINE_SEC,
) -> bool:
    record = presence_record or {}
    return int(record.get("inflight", 0)) > 0 or (
        (last := last_presence_timestamp(record)) > 0 and now - last <= threshold
    )


def compute_initial_deadline(now: float, task_timeout: float, *, desktop_online: bool) -> float:
    return now + (task_timeout if desktop_online else min(float(task_timeout), FAST_OFFLINE_GRACE_SEC))


class OfflineQuotaGuard:
    """Persist independent UTC daily counters for shared and tenant-owned credentials."""

    def __init__(self, data_dir: Path):
        self.root = require_plain_path(Path(data_dir) / "memory" / "tenants")

    def charge(self, tenant: dict) -> tuple[bool, str]:
        if tenant.get("paused"):
            return False, SLOT_PAUSED_NOTICE
        slot = "_primary" if tenant.get("primary") else tenant["slot"]
        directory = require_plain_path(self.root / slot)
        if directory.parent != self.root:
            raise ValueError("Invalid offline quota slot")
        path = directory / "offline_quota.json"
        byok = bool(tenant.get("offline_api_key", "").strip())
        if byok:
            limit = 300
        elif tenant.get("primary") is True:
            limit = PRIMARY_DAILY_OFFLINE_LIMIT
        else:
            limit = tenant.get("daily_offline_limit")
            if tenant.get("shared_offline") is not True or type(limit) is not int or not 1 <= limit <= 500:
                return False, OFFLINE_KEY_REQUIRED
        paths = [path]
        device_fp = tenant.get("device_fp")
        if not byok and isinstance(device_fp, str) and VALID_DEVICE_FP_RE.fullmatch(device_fp):
            device_dir = self.root / "_devices" / f"dev_{device_fp[:24]}"
            paths.insert(0, require_plain_path(device_dir / "offline_quota.json"))
        with ExitStack() as locks:
            # Lock and write the device first so a failed slot write cannot undercount device usage.
            for quota_path in paths:
                locks.enter_context(private_json_lock(quota_path))
            today = datetime.now(timezone.utc).date().isoformat()
            key = "byok" if byok else "shared"
            usage = [read_private_json(quota_path, {}) for quota_path in paths]
            usage = [record if record.get("date") == today else {"date": today} for record in usage]
            count = max(int(record.get(key, 0)) for record in usage)
            if count >= limit:
                # Carry forward pre-existing slot usage when a device first appears at the limit.
                if len(paths) == 2 and int(usage[0].get(key, 0)) < count:
                    write_private_json(paths[0], {**usage[0], key: count})
                return False, "该槽位今日独立离线额度已达上限。" if byok else OFFLINE_QUOTA_NOTICE
            for quota_path, record in zip(paths, usage):
                write_private_json(quota_path, {**record, key: count + 1})
        return True, ""


class LatePushDeduplicator:
    """Reserve a delivery ID before sending any part of a late result."""

    def __init__(self, max_entries: int = 512, ttl: float = 3600.0):
        self.max_entries = max_entries
        self.ttl = ttl
        self._claims: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._lock = threading.Lock()

    def claim(self, instance_id: str, task_id: str) -> bool:
        key = (instance_id, task_id)
        with self._lock:
            now = time.monotonic()
            while self._claims and next(iter(self._claims.values())) <= now:
                self._claims.popitem(last=False)
            if key in self._claims:
                return False
            self._claims[key] = now + self.ttl
            if len(self._claims) > self.max_entries:
                self._claims.popitem(last=False)
            return True

    def discard(self, instance_id: str, task_id: str) -> None:
        with self._lock:
            self._claims.pop((instance_id, task_id), None)
