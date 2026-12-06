"""Cross-process locking and atomic UTF-8 writes for local stores."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


class FileLockBusy(TimeoutError):
    pass


@contextmanager
def file_lock(path: Path, *, timeout: float = 5):
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with path.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            lock, args = msvcrt.locking, (handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            lock, args = fcntl.flock, (handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            try:
                lock(*args)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise FileLockBusy(path.name) from None
                time.sleep(0.025)
        yield


def sha256_file(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(128 * 1024), b""):
            digest.update(block)
    return digest.digest()


def read_json(path: Path, default: dict | list) -> dict | list:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    if type(value) is not type(default):
        raise ValueError(f"{path.name} 数据结构无效")
    return value


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
            delete=False, encoding="utf-8", newline="\n",
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(4):
            try:
                os.replace(temp_path, path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 3:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def write_json(path: Path, value: dict | list) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
