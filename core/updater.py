"""Apply public releases to clone and ZIP installations using the same file inventory."""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from core.paths import ROOT_DIR, find_python_cli
from core.release_integrity import (
    ENGINE_DIRS, ENGINE_FILES, MANIFEST_FILENAME, SIG_FILENAME, excluded,
    iter_managed_engine_files, linked, verify_release_manifest,
)

PUBLIC_REPO_SLUG = "mashionys666/jarvis-beta"
PRIVATE_MESSAGE = "当前为作者私有母仓，请通过开发流迭代并向公开仓单向导出。"


def is_private_author_repo(root_dir):
    path = root_dir / ".public-export-excludes"
    return path.is_file() and any(s.strip() and not s.lstrip().startswith("#")
                                  for s in path.read_text(encoding="utf-8").splitlines())


def _slug(value):
    slug = value or os.environ.get("JARVIS_UPDATE_REPO") or PUBLIC_REPO_SLUG
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", slug) or ".." in slug:
        raise ValueError("Invalid repository slug")
    return slug


def _download(url, limit):
    from app.brain_config import build_smart_openers
    last_error = None
    for opener in build_smart_openers(url):
        try:
            with opener.open(url, timeout=8) as response:
                raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Download exceeds size limit")
            return raw
        except OSError as exc:
            last_error = exc
    raise OSError("GitHub unavailable") from last_error


def _metadata(path):
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return {}


def check_for_updates(root_dir: Path = ROOT_DIR, *, repo_slug: str | None = None) -> dict:
    if is_private_author_repo(root_dir):
        return dict(ok=True, is_author_private_repo=True, update_available=False, message=PRIVATE_MESSAGE)
    status = dict(ok=False, update_available=False, release_integrity=verify_release_manifest(root_dir))
    try:
        manifest = _metadata(root_dir / MANIFEST_FILENAME)
        state = _metadata(root_dir / "build/.update_state.json")
        head = ""
        if (root_dir / ".git").exists():
            try:
                proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root_dir, capture_output=True,
                                      timeout=4, text=True, check=True)
                head = proc.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        local = manifest.get("commit") or state.get("remote_sha") or head
        status.update(local_sha=local, git_head=head, version=manifest.get("version"), signed_at=manifest.get("signed_at"))
        slug = _slug(repo_slug)
        remote = json.loads(_download(f"https://api.github.com/repos/{slug}/commits/main", 2 << 20))
        sha = remote["sha"]
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("Invalid commit")
        status.update(ok=True, remote_sha=sha, remote_short_sha=sha[:8], update_available=sha != local,
                      remote_date=remote["commit"]["committer"]["date"], remote_message=remote["commit"]["message"])
    except (ValueError, KeyError, OSError, TypeError) as exc:
        status["error"] = str(exc)
    return status


def _safe_path(root, rel):
    path = root
    for part in Path(rel).parts:
        path = path / part
        if os.path.lexists(path) and linked(path):
            raise ValueError("Linked destination: " + rel)
    if path.resolve() != root / rel or not path.resolve().is_relative_to(root):
        raise ValueError("Aliased destination: " + rel)
    return path


def _reserved(part):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def _extract(raw, stage):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 20000 or sum(e.file_size for e in entries) > 512 << 20:
            raise ValueError("Archive exceeds size limit")
        roots = set()
        seen = set()
        for entry in entries:
            name = entry.filename.rstrip("/")
            parts = name.split("/")
            if (any(p in {"", ".", ".."} or p.endswith((" ", ".")) or _reserved(p)
                    or re.search(r'[<>:"\\|?*~\x00-\x1f]', p) for p in parts)
                    or stat.S_ISLNK(entry.external_attr >> 16) or name.casefold() in seen):
                raise ValueError("Unsafe archive entry")
            seen.add(name.casefold())
            roots.add(parts[0])
        wrapped = len(roots) == 1 and not roots.intersection(ENGINE_DIRS)
        for entry in entries:
            parts = entry.filename.rstrip("/").split("/")[int(wrapped):]
            if entry.is_dir() or not parts or any(excluded(p) for p in parts):
                continue
            rel = "/".join(parts)
            if parts[0] not in ENGINE_DIRS and rel not in (*ENGINE_FILES, MANIFEST_FILENAME, SIG_FILENAME):
                continue
            dest = stage.joinpath(*parts)
            dest.parent.mkdir(exist_ok=True, parents=True)
            with archive.open(entry) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
        comment = archive.comment.decode("ascii", errors="ignore")
        return comment if re.fullmatch("[0-9a-f]{40}", comment) else ""


def _replace(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        shutil.copy2(src, temp)
        os.replace(temp, dst)
    finally:
        temp.unlink(missing_ok=True)


def apply_update(root_dir: Path = ROOT_DIR, *, archive_bytes: bytes | None = None,
                 repo_slug: str | None = None, verify_sig: bool = True, restart_hud: bool = True) -> dict:
    root = root_dir.resolve()
    if is_private_author_repo(root):
        return dict(ok=False, is_author_private_repo=True, error=PRIVATE_MESSAGE)
    try:
        build = _safe_path(root, "build")
        build.mkdir(exist_ok=True)
        with (build / ".updating").open("x") as lock:
            try:
                result = _apply(root, build, archive_bytes, repo_slug, verify_sig)
            finally:
                lock.close()
                (build / ".updating").unlink()
    except (OSError, ValueError, KeyError, RuntimeError, zipfile.BadZipFile) as exc:
        return dict(ok=False, error=str(exc))
    if restart_hud and root == ROOT_DIR:
        from jarvis_ctl import _hud_instance_exists, spawn_detached_hud

        if _hud_instance_exists():
            spawn_detached_hud(force_hud=True)
    return result


def _apply(root, build, raw, repo_slug, verify_sig):
    sha = ""
    if raw is None:
        slug = _slug(repo_slug)
        raw = _download(f"https://codeload.github.com/{slug}/zip/refs/heads/main", 128 << 20)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid4().hex[:8]
    backup = build / ("backup_" + stamp)
    with tempfile.TemporaryDirectory(prefix="update_stage_" + stamp, dir=build) as tmp:
        stage = Path(tmp)
        sha = _extract(raw, stage)
        signed = (stage / SIG_FILENAME).is_file()
        previous = verify_release_manifest(root)
        if verify_sig and (signed or (root / SIG_FILENAME).exists() or (stage / MANIFEST_FILENAME).exists()):
            if verify_release_manifest(stage)["status"] != "official_intact":
                raise ValueError("Release signature or inventory mismatch")
        files = dict(iter_managed_engine_files(stage))
        if not files:
            raise ValueError("No managed files in archive")
        for name in (MANIFEST_FILENAME, SIG_FILENAME):
            if (stage / name).is_file():
                files[name] = stage / name
        metadata = _metadata(stage / MANIFEST_FILENAME)
        state = stage / "state.json"
        state.write_text(json.dumps(dict(remote_sha=sha or metadata.get("commit", ""),
                                         updated_at=datetime.now(timezone.utc).isoformat())), encoding="utf-8")
        files["build/.update_state.json"] = state
        # Only retire files covered by the previous authenticated inventory.
        if signed and previous["status"] in {"official_intact", "local_modified"}:
            old = _metadata(root / MANIFEST_FILENAME)["files"]
            for rel, _ in iter_managed_engine_files(root):
                if rel in old and rel not in files:
                    files[rel] = None
        changes = []
        for rel, src in files.items():
            dst = _safe_path(root, rel)
            if dst.exists():
                if src and src.read_bytes() == dst.read_bytes():
                    continue
                _replace(dst, backup / rel)
            changes.append((rel, src, dst))
        applied = []
        try:
            for rel, src, dst in changes:
                if src is None:
                    dst.unlink()
                else:
                    _replace(src, dst)
                applied.append((rel, dst))
        except OSError:
            for rel, dst in reversed(applied):
                saved = backup / rel
                if saved.is_file():
                    _replace(saved, dst)
                else:
                    dst.unlink(missing_ok=True)
            raise
    rebuilt = _rebuild_cockpit(root)
    return dict(ok=True, status="updated", cockpit_rebuilt=rebuilt,
                backup=str(backup) if backup.exists() else None, remote_sha=sha or metadata.get("commit", ""))


def _rebuild_cockpit(root: Path) -> bool:
    from core.settings import environment_for_jarvis_child

    script = root / "scripts" / "build_cockpit.py"
    if not script.is_file():
        return False
    try:
        return subprocess.run(
            [find_python_cli() or sys.executable, str(script)], cwd=root, env=environment_for_jarvis_child(),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
