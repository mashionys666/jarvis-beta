"""Offline v1.1 migration. No Git commands, service calls or ambient data directories."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.identity import identity_matches_key, private_json_lock, validate_instance_id, write_private_json
from core.paths import require_plain_path
from core.peer_protocol import valid_tenant_slot

_LEDGER = "cloud_peer.sqlite3"
_RELAY = {
    _LEDGER, _LEDGER + "-wal", _LEDGER + "-shm", _LEDGER + "-journal",
    "cloud_tenants.json", "relay_box_key.json", "peer_relay/memory/.agent_identity.json",
}
_LIVE = ("relay", "vaults", "runtime")
_LOOSE = ("dashboard/jarvis_cockpit.html", "app/voice_aliases_private.py",
          "dashboard/TODAY.md", "dashboard/todos.md", "dashboard/inbox.md",
          "inbox.md", "scripts/.mail_state.json", "scripts/.mail_state.json.lock")


class MigrationError(ValueError):
    """Errors safe to display without private file names or contents."""


def _check(ok, message: str) -> None:
    if not ok:
        raise MigrationError(message)


def _plain(path: Path) -> Path:
    _check(path.is_absolute() and path != Path(path.anchor), "absolute non-root paths required")
    for part in path.parts[1:]:
        _check(part.casefold() not in ("..", ".git") and part == part.rstrip(" .")
               and not re.search(r'[\\:\x00-\x1f]|~[0-9]', part), "unsafe path component")
    resolved = require_plain_path(path)
    _check(str(resolved) == str(path), "path alias or non-canonical spelling")
    if path.exists():
        info = path.stat()
        _check(stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
               "special file or hard link")
    return path


def _private(path: Path) -> None:
    if _plain(path).exists():
        _check(path.is_dir(), "expected a directory")
        if os.name == "posix":
            info = path.stat()
            _check(info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
                   "use private directories owned by the migration account (0700)")


def _mkdir(path: Path) -> None:
    if not _plain(path).exists():
        if not path.parent.exists():
            _mkdir(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
    _check(path.is_dir(), "expected a directory")


def _walk(path: Path, *, private=False):
    if not _plain(path).exists():
        return
    if path.is_dir():
        if private:
            _private(path)
        for child in sorted(path.iterdir()):
            yield from _walk(child, private=private)
    else:
        yield path


def _digest(path: Path) -> str:
    with _plain(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _copy(source: Path, target: Path, digest: str) -> None:
    """Publish only complete, verified copies. Never replace a pre-existing file."""
    if _plain(target).exists():
        _check(_digest(target) == digest, "existing file differs")
        return
    _mkdir(target.parent)
    fd, name = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out, _plain(source).open("rb") as src:
            shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        _check(_digest(Path(name)) == digest, "source changed during copy")
        os.link(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
    _sync_directory(target.parent)


def _remove_verified(path: Path, digest: str) -> None:
    if _plain(path).exists():
        _check(_digest(path) == digest, "refusing to remove changed data")
        path.unlink()
        _sync_directory(path.parent)


@dataclass(frozen=True)
class Layout:
    sources: dict[str, Path]
    relay_tag: str
    state: Path
    backup: Path

    @classmethod
    def from_args(cls, args):
        code = _plain(args.code_root)
        _check(code.is_dir(), "missing code directory")
        sources = {"code": code, "instance": _plain(code / "instance")}
        if args.legacy_data_dir:
            data = _plain(args.legacy_data_dir)
            _check(data.is_dir(), "missing legacy data directory")
            if data not in sources.values():
                sources["data"] = data

        candidates = {key: root / "cloud_peer" for key, root in sources.items()
                      if _plain(root / "cloud_peer" / "memory").is_dir()}
        if args.legacy_relay_dir:
            relay = _plain(args.legacy_relay_dir)
            _check(relay.is_dir(), "missing legacy relay directory")
        else:
            _check(len(candidates) <= 1, "ambiguous relay roots, specify --legacy-relay-dir")
            relay = next(iter(candidates.values()), (args.legacy_data_dir or code) / "cloud_peer")
        tag = next((key for key, path in sources.items() if path == relay), "relay")
        sources[tag] = relay
        for key, root in candidates.items():
            if root not in sources.values():
                sources["retired-" + key] = root  # Quarantine abandoned relay copies.

        state, backup = _plain(args.state_root), _plain(args.backup_dir)
        for target in (state, backup):
            _private(target)
            _check(not any((p / ".git").exists() for p in (target, *target.parents)),
                   "destination inside a checkout")
            for other in (*sources.values(), backup if target == state else state):
                _check(not target.is_relative_to(other) and not other.is_relative_to(target),
                       "source, state and backup must be disjoint")
        return cls(sources, tag, state, backup)

    def scan(self, *, snapshot=False) -> dict[str, Path]:
        files = {}
        for tag, source in self.sources.items():
            base = self.backup / "files" / tag if snapshot else source
            retired = tag.startswith("retired-")
            paths = ("memory",) if tag == "relay" or retired else ("memory", "logs", *_LOOSE)
            for rel in paths:
                for path in _walk(base / rel):
                    if path.name == ".gitkeep":
                        continue
                    name = path.relative_to(base).as_posix()
                    if not retired and tag != self.relay_tag and name.removeprefix("memory/") in _RELAY:
                        raise MigrationError("unexpected relay file, check --legacy-relay-dir")
                    files[f"{tag}/{name}"] = path
        _check(len(set(files.values())) == len(files), "overlapping legacy source roots")
        _check(len({key.casefold() for key in files}) == len(files), "case collision")
        return files

    def live_files(self) -> dict[str, Path]:
        return {path.relative_to(self.state).as_posix(): path for category in _LIVE
                for path in _walk(self.state / category, private=True)}

    def source(self, name: str) -> Path:
        tag, relative = name.split("/", 1)
        return self.sources[tag] / relative


def _load(path: Path):
    return json.loads(_plain(path).read_text(encoding="utf-8"))


def _primary(files: dict[str, Path]) -> str | None:
    if _LEDGER not in files:
        _check(not any(k.startswith(_LEDGER + "-") for k in files), "missing relay database")
        return None
    # Opening the original SQLite file, even read-only, can create/modify a shared
    # memory sidecar. Read an isolated snapshot including uncheckpointed WAL pages.
    with tempfile.TemporaryDirectory(prefix="relay-snapshot-") as folder:
        database = Path(folder) / _LEDGER
        for suffix in ("", "-wal", "-journal"):
            if path := files.get(_LEDGER + suffix):
                shutil.copyfile(_plain(path), Path(folder) / path.name)
        with closing(sqlite3.connect(database)) as db:
            db.execute("PRAGMA trusted_schema = OFF")
            _check(db.execute("PRAGMA quick_check(1)").fetchone() == ("ok",), "invalid relay database")
            rows = db.execute("SELECT id FROM primary_binding").fetchall()
            _check(not rows or (len(rows) == 1 and validate_instance_id(rows[0][0])),
                   "invalid primary binding")
            return rows[0][0] if rows else None


def _owners(files: dict[str, Path]) -> dict[str, str]:
    primary = _primary(files)
    owners = {"_primary": primary} if primary else {}
    registry = files.get("cloud_tenants.json")
    records = _load(registry) if registry else []
    _check(isinstance(records, list), "invalid tenant registry")
    for record in records:
        _check(isinstance(record, dict), "invalid tenant record")
        slot, owner = record.get("slot"), record.get("instance_id")
        _check(valid_tenant_slot(slot) and validate_instance_id(owner)
               and identity_matches_key(owner, record.get("pubkey_hex")), "invalid tenant binding")
        _check(owner not in owners.values() and slot.casefold() not in {s.casefold() for s in owners},
               "duplicate tenant binding")
        owners[slot] = owner
    return owners


def _target(name: str, files: dict[str, Path], owners: dict[str, str]) -> str | None:
    if name in _RELAY or re.fullmatch(r"tenants/_devices/dev_[0-9a-f]{24}/offline_quota\.json", name):
        return "relay/memory/" + name
    quota = re.fullmatch(r"tenants/([^/]+)/offline_quota\.json", name)
    if quota and (valid_tenant_slot(quota[1]) or quota[1] == "_primary"):
        return "relay/memory/" + name
    task = re.fullmatch(r"tenants/([^/]+)/staging/([0-9a-f]{32})\.(json|bin)", name)
    if not task:
        return None
    slot, task_id, kind = task.groups()
    _check(slot in owners, "staged task has no verified owner")
    owner = owners[slot]
    marker = files.get(f"tenants/{slot}/staging/{task_id}.json")
    if not marker:
        return None  # Never publish an orphan attachment.
    record = _load(marker)
    _check(isinstance(record, dict) and "seen_until" in record, "invalid task marker")
    if "task" in record:
        payload = record["task"]
        _check(isinstance(payload, dict) and payload.get("instance_id") == owner
               and payload.get("task_id") == task_id, "staged task binding mismatch")
    elif kind == "bin":
        return None
    return f"vaults/{owner}/tasks/staging/{task_id}.{kind}"


def _plan(layout: Layout, *, snapshot=False) -> dict:
    files = layout.scan(snapshot=snapshot)
    prefix = layout.relay_tag + "/memory/"
    relay = {key[len(prefix):]: value for key, value in files.items() if key.startswith(prefix)}
    owners = _owners(relay)
    entries = {}
    for key, path in files.items():
        dest = _target(key[len(prefix):], relay, owners) if key.startswith(prefix) else None
        entries[key] = {"sha256": _digest(path), "target": dest}
    targets = [item["target"].casefold() for item in entries.values() if item["target"]]
    _check(len(targets) == len(set(targets)), "duplicate migration destination")
    roots = {**layout.sources, "state": layout.state, "backup": layout.backup}
    return {"version": 1, "roots": {k: str(v) for k, v in roots.items()}, "files": entries}


def _save(layout: Layout, plan: dict, phase: str) -> None:
    write_private_json(_plain(layout.backup / "manifest.json"), {"phase": phase, "plan": plan})
    _sync_directory(layout.backup)


def _inspect(layout: Layout, rollback: bool) -> tuple[str, dict]:
    manifest = _plain(layout.backup / "manifest.json")
    if not manifest.exists():
        _check(not rollback, "rollback requires the original backup")
        _check(not layout.backup.exists() or not any(layout.backup.iterdir()), "backup directory occupied")
        _check(not layout.live_files(), "destination contains data")
        return "new", _plan(layout)

    stored = _load(manifest)
    # Derive every path and destination again. Never treat manifest strings as paths.
    plan = _plan(layout, snapshot=True)
    _check(isinstance(stored, dict) and stored.get("plan") == plan, "backup or root mismatch")
    phase = stored.get("phase")
    _check(phase in ("prepared", "applied", "restoring", "restored"), "invalid migration phase")
    _check(rollback or phase not in ("restoring", "restored"), "use a fresh backup after rollback")
    entries = plan["files"]
    sources = layout.scan()
    _check(sources.keys() <= entries.keys(), "unexpected legacy files")
    if phase == "applied" and not rollback:
        _check(not sources, "legacy files reappeared after migration")
        return phase, plan  # Never replay expired data or replace live keys.
    for key, path in sources.items():
        _check(_digest(path) == entries[key]["sha256"], "legacy data changed")

    live = layout.live_files()
    targets = {item["target"]: item["sha256"] for item in entries.values() if item["target"]}
    _check(live.keys() <= targets.keys(), "new live files, stop and reconcile offline")
    if phase == "applied":
        _check(live.keys() == targets.keys(), "missing live files, stop and reconcile offline")
    for name, path in live.items():
        _check(_digest(path) == targets[name], "live data changed, stop and reconcile offline")
    if phase == "restored":
        _check(not live and sources.keys() == entries.keys(), "legacy state changed after rollback")
    return phase, plan


def _backup(layout: Layout, plan: dict) -> None:
    _mkdir(layout.backup)
    _private(layout.backup)
    for key, item in plan["files"].items():
        _copy(layout.source(key), layout.backup / "files" / key, item["sha256"])
    _check(_plan(layout, snapshot=True) == plan == _plan(layout), "source or backup changed")
    _save(layout, plan, "prepared")


def _transfer(layout: Layout, plan: dict, rollback: bool) -> None:
    if rollback:
        _save(layout, plan, "restoring")
    else:
        for category in _LIVE:
            _mkdir(layout.state / category)
            _private(layout.state / category)

    for key, item in plan["files"].items():
        if rollback or item["target"]:
            dest = layout.source(key) if rollback else layout.state / item["target"]
            _copy(layout.backup / "files" / key, dest, item["sha256"])

    # No removals until the whole copy, backup and pre-existing files are verified.
    _inspect(layout, rollback)
    for key, item in plan["files"].items():
        if rollback and not item["target"]:
            continue
        digest = item["sha256"]
        _check(_digest(layout.backup / "files" / key) == digest, "backup changed")
        if rollback or item["target"]:
            dest = layout.source(key) if rollback else layout.state / item["target"]
            _check(_digest(dest) == digest, "destination changed")
        old = layout.state / item["target"] if rollback else layout.source(key)
        _remove_verified(old, digest)

    _check(not (layout.live_files() if rollback else layout.scan()), "unexpected files after migration")
    _save(layout, plan, "restored" if rollback else "applied")


def _verify_deletions(layout: Layout, plan: dict, listing: Path) -> int:
    """Check a deployer's raw, NUL-delimited Git deletion list against the backup."""
    code = layout.sources["code"]
    allowed = {path.relative_to(code).as_posix().encode("utf-8") for key in plan["files"]
               if (path := layout.source(key)).is_relative_to(code)}
    parts = _plain(listing).read_bytes().split(b"\0")
    _check(parts.pop() == b"" and set(parts) <= allowed and len(parts) == len(set(parts)),
           "deletions include unknown, duplicate or malformed paths")
    return len(parts)


def migrate(args) -> dict:
    layout = Layout.from_args(args)
    rollback = args.rollback
    dry_run = args.dry_run or not (args.apply or rollback)
    phase, plan = _inspect(layout, rollback)
    if args.verify_deletions:
        _check(phase == "applied", "verify deletions only after a successful migration")
        return {"verified_deletions": _verify_deletions(layout, plan, args.verify_deletions)}
    final = "restored" if rollback else "applied"
    if not dry_run and phase != final:
        _mkdir(layout.state)
        _private(layout.state)
        _plain(layout.state / ".migration.lock")
        with private_json_lock(layout.state / ".migration"):
            _check(_inspect(layout, rollback) == (phase, plan), "plan changed, run dry-run again")
            if phase == "new":
                _backup(layout, plan)
            _transfer(layout, plan, rollback)
        phase = final

    items = plan["files"]
    relay = sum((v["target"] or "").startswith("relay/") for v in items.values())
    tasks = sum((v["target"] or "").startswith("vaults/") for v in items.values())
    return {"dry_run": dry_run, "operation": "rollback" if rollback else "migrate", "phase": phase,
            "backup_files": len(items), "relay_files": relay, "task_files": tasks,
            "quarantine_only": len(items) - relay - tasks}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--code-root", type=Path, required=True, help="legacy server checkout")
    parser.add_argument("--state-root", type=Path, required=True, help="parent of relay, vaults and runtime")
    parser.add_argument("--backup-dir", type=Path, required=True, help="private offline quarantine directory")
    parser.add_argument("--legacy-data-dir", type=Path, help="old custom JARVIS_DATA_DIR")
    parser.add_argument("--legacy-relay-dir", type=Path, help="old custom JARVIS_CLOUD_DATA_DIR")
    parser.add_argument("--dry-run", action="store_true", help="preview migration (default) or rollback")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="back up and migrate with all writers stopped")
    mode.add_argument("--rollback", action="store_true", help="restore legacy files from verified backup")
    mode.add_argument("--verify-deletions", type=Path, metavar="NUL_FILE",
                      help="check an external Git deletion list without changing Git or any file")
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("choose either --apply or --dry-run")
    try:
        print(json.dumps(migrate(args), sort_keys=True))
        return 0
    except (OSError, ValueError, sqlite3.Error) as exc:
        # OS and parser exceptions may contain personal paths or data.
        reason = str(exc) if isinstance(exc, MigrationError) else type(exc).__name__
        print(json.dumps({"error": reason}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
