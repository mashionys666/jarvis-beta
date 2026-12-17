"""Local engine transaction records. A recovery never resets the user profile or Git checkout."""
from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from core.file_store import sha256_file
from core.paths import require_plain_path
from core.release_integrity import (
    ENGINE_DIRS, ENGINE_FILES, LEGACY_ENGINE_FILES, LEGACY_RELEASE_FILES, RELEASE_FILES,
    excluded, normalize_release_version,
)

_STATE = "build/.update_state.json"
_RECEIPT = ".engine-transaction.json"
_SINGLE_FILES = {*ENGINE_FILES, *LEGACY_ENGINE_FILES, *RELEASE_FILES, *LEGACY_RELEASE_FILES,
                 _STATE, "一键安装启动_Setup.vbs"}
_PENDING = "上次更新未完成。请关闭 Jarvis，使用过渡包的 update --rollback 恢复后再更新。"


def version_key(version):
    """Compare the project's x.y.z[-prerelease] format, including numeric identifiers."""
    main, sep, tail = normalize_release_version(version).partition("-")
    parts = []
    if sep:
        for part in tail.split("."):
            if not part:
                raise ValueError("无效的预发布版本号")
            parts.append((0, int(part)) if part.isdigit() else (1, part))
    return tuple(map(int, main.split("."))), not sep, tuple(parts)


@contextmanager
def update_lock(build):
    """An OS-owned lock also releases if the updating process is terminated."""
    build.mkdir(exist_ok=True)
    if os.name == "nt":
        fd = os.open(build / ".updating", os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY)
    else:
        import fcntl
        fd = os.open(build, os.O_RDONLY)
    try:
        if os.name != "nt":
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if (build / ".updating").exists():
                raise ValueError("检测到旧更新锁，请先确认旧版更新状态。")
        yield
    finally:
        os.close(fd)


def fingerprint(path):
    if path is None or not path.exists():
        return None
    return sha256_file(path).hex()


def _managed(root, rel):
    # Never accept absolute paths, streams, aliases, or private files from a disk receipt.
    parts = rel.split("/")
    if (any(not p or p in (".", "..") or p.endswith((" ", ".")) or
            re.search(r'[<>:"\\|?*\x00-\x1f]', p) or _reserved(p) for p in parts)
            or (rel not in _SINGLE_FILES and (
                len(parts) < 2 or parts[0] not in ENGINE_DIRS or any(excluded(p) for p in parts)))):
        raise ValueError("恢复清单含非程序路径，已停止。")
    path = require_plain_path(root / rel)
    if path != root / rel or not path.is_relative_to(root):
        raise ValueError("恢复路径异常，已停止。")
    return path


def _reserved(part):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def _save(backup, record, status):
    record["status"] = status
    with tempfile.NamedTemporaryFile(dir=backup, mode="w", encoding="utf-8", delete=False) as handle:
        temp = Path(handle.name)
        json.dump(record, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, backup / _RECEIPT)


def begin(backup, changes, old_version, new_version):
    backup.mkdir(exist_ok=True, mode=0o700)
    entries = {}
    for rel, src, dst in changes:
        before = fingerprint(backup / rel)
        if fingerprint(dst) != before:
            raise ValueError(f"备份期间文件发生变化，已停止更新。{rel}")
        entries[rel] = [before, fingerprint(src)]
    record = dict(files=entries, previous=old_version, target=new_version)
    _save(backup, record, "writing")
    return record


def finish(backup, record):
    for rel, (_, after) in record["files"].items():
        if fingerprint(_managed(backup.parent.parent, rel)) != after:
            raise ValueError(f"程序写入后校验失败。{rel}")
    _save(backup, record, "complete")


def latest(build):
    records = []
    for folder in build.glob("backup_*"):
        if not re.fullmatch(r"backup_[0-9]{8}T[0-9]{6}_[0-9a-f]{8}", folder.name):
            continue
        receipt = require_plain_path(folder / _RECEIPT)
        if receipt.is_file():
            records.append((receipt.stat().st_mtime_ns, receipt))
    for _, receipt in sorted(records, reverse=True):
        record = json.loads(receipt.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("status") not in {"writing", "complete", "restoring", "restored"}:
            raise ValueError("更新记录已损坏，请保留备份并停止更新。")
        if record["status"] != "restored":
            return receipt.parent, record
    return None


def ensure_ready(build):
    last = latest(build)
    if last and last[1]["status"] != "complete":
        raise ValueError(_PENDING)


def restore(root, backup, record, replace):
    """Validate the whole plan before any writes. A second run can finish an interrupted restore."""
    changes = record.get("files")
    if not isinstance(changes, dict) or not changes or _STATE not in changes:
        raise ValueError("更新记录不完整。")
    pending = []
    seen = set()
    for rel, pair in changes.items():
        if (not isinstance(pair, list) or len(pair) != 2 or rel.casefold() in seen or
                any(v is not None and (not isinstance(v, str) or not re.fullmatch("[a-f0-9]{64}", v)) for v in pair)):
            raise ValueError("恢复清单格式错误。")
        seen.add(rel.casefold())
        before, after = pair
        dst, saved = _managed(root, rel), _managed(backup, rel)
        if fingerprint(saved) != before:
            raise ValueError(f"备份文件已改变，未覆盖当前文件。{rel}")
        actual = fingerprint(dst)
        if actual == before and record["status"] != "complete":
            continue
        if actual != after:
            raise ValueError(f"更新后程序又有修改，请先保留这些改动。{rel}")
        pending.append((dst, saved, before, after))
    _save(backup, record, "restoring")
    for dst, saved, before, after in reversed(pending):
        if fingerprint(dst) != after or fingerprint(saved) != before:
            raise ValueError(_PENDING)
        if before is None:
            dst.unlink()
        else:
            replace(saved, dst)
        if fingerprint(dst) != before:
            raise ValueError(_PENDING)
    _save(backup, record, "restored")
    return dict(ok=True, status="restored", version=record.get("previous"), backup=str(backup),
                message="已恢复更新前的程序，个人数据保持当前状态。")
