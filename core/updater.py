"""Apply public releases to clone and ZIP installations using the same file inventory."""
from __future__ import annotations

import hashlib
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

from core import proc as jarvis_proc
from core.paths import HUD_LAUNCHER, LAUNCHER, OVERVIEW_LAUNCHER, RELEASE_MANIFEST, ROOT_DIR, find_python_cli
from core.release_integrity import (
    ENGINE_DIRS, ENGINE_FILES, LEGACY_ENGINE_FILES, LEGACY_RELEASE_FILES, MANIFEST_FILENAME, RELEASE_FILES,
    compute_canonical_sha256, excluded, iter_managed_engine_files, linked, release_paths, verify_release_manifest,
)
from core.toolchain import find_git_exe
from core.user_theme import get_data_dir_for_root, rescue_legacy_theme

PUBLIC_REPO_SLUG = "mashionys666/jarvis-beta"
PRIVATE_MESSAGE = "当前为作者私有母仓，请通过开发流迭代并向公开仓单向导出。"
_RELEASE_BASE_REF = "refs/tags/jarvis-release-base"
_GOLDEN_BASE_REF = "refs/tags/jarvis-golden-init"
_LEGACY_SHORTCUTS = {"启动Jarvis助手.vbs": HUD_LAUNCHER, "打开全息总览.vbs": OVERVIEW_LAUNCHER}
_LEGACY_SETUP_VBS = "一键安装启动_Setup.vbs"
_LEGACY_SETUP_VBS_HASH = "24fce06a756c64aa89d16175c5cc30cef0d7004a212d58ff43fe31067d65ec43"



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


def _remote_manifest(slug, sha):
    base = f"https://raw.githubusercontent.com/{slug}/{sha}"
    try:
        return _download(f"{base}/{MANIFEST_FILENAME}", 2 << 20)
    except OSError:
        return _download(f"{base}/{RELEASE_MANIFEST}", 2 << 20)


def check_for_updates(root_dir: Path = ROOT_DIR, *, repo_slug: str | None = None) -> dict:
    if is_private_author_repo(root_dir):
        return dict(ok=True, is_author_private_repo=True, update_available=False, message=PRIVATE_MESSAGE)
    status = dict(ok=False, update_available=False, release_integrity=verify_release_manifest(root_dir))
    try:
        manifest = _metadata(release_paths(root_dir)[0])
        state = _metadata(root_dir / "build/.update_state.json")
        head = ""
        if (root_dir / ".git").exists():
            try:
                proc = jarvis_proc.run(["git", "rev-parse", "HEAD"], cwd=root_dir, capture_output=True,
                                      timeout=4, text=True, check=True, encoding="utf-8",
                                      creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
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
        update_available = sha != local
        remote_version = None
        if update_available:
            try:
                raw_manifest = _remote_manifest(slug, sha)
                rmeta = json.loads(raw_manifest.decode("utf-8"))
                if isinstance(rmeta, dict):
                    remote_version = rmeta.get("version")
                    if manifest.get("files") and rmeta.get("files") == manifest.get("files") and remote_version == manifest.get("version"):
                        update_available = False
            except (OSError, ValueError, TypeError):
                pass
        status.update(ok=True, remote_sha=sha, remote_short_sha=sha[:8], remote_version=remote_version,
                      update_available=update_available, remote_date=remote["commit"]["committer"]["date"],
                      remote_message=remote["commit"]["message"])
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
            if parts[0] not in ENGINE_DIRS and rel not in (*ENGINE_FILES, *LEGACY_ENGINE_FILES, *RELEASE_FILES, *LEGACY_RELEASE_FILES):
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


def _run_git(executable, root, args, *, data=b"", index=None, check=True):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return jarvis_proc.run(
        [executable, "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args],
        cwd=root, env=env, input=data, capture_output=True, check=check, timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def _git_for_update(root, data_dir):
    if not (root / ".git").exists() or not (git := find_git_exe(data_dir)):
        return None
    worktree = _run_git(git, root, ["rev-parse", "--show-toplevel"], check=False)
    if worktree.returncode == 0 and Path(os.fsdecode(worktree.stdout).rstrip("\r\n")).resolve() == root:
        return git
    return None


def _git_ref(git, root, ref):
    found = _run_git(git, root, ["rev-parse", "--verify", "--quiet", ref], check=False)
    return found.stdout.decode("ascii").strip() if found.returncode == 0 else ""


def _prepare_release_base(git, root, stage, files, previous_ref):
    # Hash the untouched archive bytes without checkout filters or the user's index.
    paths = "".join(f"{path.relative_to(root).as_posix()}\n" for path in files.values())
    blobs = _run_git(git, root, ["hash-object", "-w", "--no-filters", "--stdin-paths"],
                     data=paths.encode("utf-8")).stdout.decode("ascii").splitlines()
    entries = "".join(f"100644 {oid}\t{rel}\0" for rel, oid in zip(files, blobs, strict=True))
    index = stage / "release.index"
    _run_git(git, root, ["update-index", "-z", "--index-info"], data=entries.encode("utf-8"), index=index)
    tree = _run_git(git, root, ["write-tree"], index=index).stdout.decode("ascii").strip()
    if previous_ref and _git_ref(git, root, f"{previous_ref}^{{tree}}") == tree:
        return previous_ref
    args = ["-c", "user.name=Jarvis Updater", "-c", "user.email=local@jarvis.internal",
            "-c", "commit.gpgSign=false", "commit-tree", tree, "-m", "Record official Jarvis release"]
    if previous_ref and (parent := _git_ref(git, root, f"{previous_ref}^{{commit}}")):
        args.extend(["-p", parent])
    return _run_git(git, root, args).stdout.decode("ascii").strip()


def _merge_input(raw):
    if b"\r\n" not in raw or b"\0" in raw:
        return raw
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    return raw.replace(b"\r\n", b"\n")


def _read_ancestor(git, root, refs, rel, expected, scratch):
    if not git or not expected:
        return None
    path = scratch / ("ancestor" + Path(rel).suffix)
    for ref in filter(None, refs):
        try:
            blob = _run_git(git, root, ["cat-file", "blob", f"{ref}:{rel}"], check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if blob.returncode != 0:
            continue
        path.write_bytes(blob.stdout)
        # Older local baselines can contain edits already present when Git was initialized.
        if compute_canonical_sha256(path) == expected:
            return _merge_input(blob.stdout)
    return None


def _merge_file(git, root, rel, scratch, local, ancestor, official):
    from core.self_evolve import scan_python_ast_security

    inputs = [scratch / name for name in ("local", "base", "official")]
    for path, content in zip(inputs, (local, ancestor, official)):
        path.write_bytes(content)
    try:
        merged = _run_git(git, root, ["merge-file", "-p", "--", *map(str, inputs)], check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if merged.returncode != 0:
        return None
    if rel.lower().endswith(".py"):
        try:
            if scan_python_ast_security(merged.stdout.decode("utf-8-sig"), rel):
                return None
        except (UnicodeDecodeError, RecursionError):
            return None
    return merged.stdout


def _preserve_local_edits(root, files, modified, previous_inventory, git, refs, scratch, backup, theme):
    from core.self_evolve import HARD_BLOCKED_RING0_PATHS
    from core.user_theme import THEME_FILES, strip_legacy_palette

    preserved_files = []
    conflict_backups = []
    blocked = {rel.casefold() for rel in (*HARD_BLOCKED_RING0_PATHS, *RELEASE_FILES, *LEGACY_RELEASE_FILES)}
    for rel in modified:
        if rel not in files or rel.casefold() in blocked:
            continue
        destination = _safe_path(root, rel)
        if not destination.is_file():
            continue
        scratch.mkdir(exist_ok=True)
        local = _merge_input(destination.read_bytes())
        official = _merge_input(files[rel].read_bytes())
        expected = previous_inventory.get(rel)
        ancestor = _read_ancestor(git, root, refs, rel, expected, scratch)
        if theme and rel in THEME_FILES:
            reference = ancestor if ancestor is not None else official
            try:
                local = strip_legacy_palette(rel, local.decode("utf-8"), reference.decode("utf-8")).encode("utf-8")
            except UnicodeDecodeError:
                pass
            if local == reference or (ancestor is None and hashlib.sha256(local).hexdigest() == expected):
                continue

        merged = None if ancestor is None else _merge_file(git, root, rel, scratch, local, ancestor, official)
        if merged is None:
            _replace(destination, backup / rel)
            conflict_backups.append(rel)
            continue
        if merged != official:
            path = scratch / "merged" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(merged)
            files[rel] = path
        preserved_files.append(rel)
    return preserved_files, conflict_backups


def apply_update(root_dir: Path = ROOT_DIR, *, archive_bytes: bytes | None = None,
                 repo_slug: str | None = None, verify_sig: bool = True, restart_hud: bool = True,
                 require_signed: bool = False) -> dict:
    root = root_dir.resolve()
    if is_private_author_repo(root):
        return dict(ok=False, is_author_private_repo=True, error=PRIVATE_MESSAGE)
    try:
        build = _safe_path(root, "build")
        build.mkdir(exist_ok=True)
        with (build / ".updating").open("x") as lock:
            try:
                result = _apply(root, build, archive_bytes, repo_slug, verify_sig or require_signed, require_signed)
            finally:
                lock.close()
                (build / ".updating").unlink()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        return dict(ok=False, error=str(exc))
    if restart_hud and root == ROOT_DIR:
        from jarvis_ctl import _hud_instance_exists, spawn_detached_hud

        if _hud_instance_exists():
            spawn_detached_hud(force_hud=True)
    return result


def _apply(root, build, raw, repo_slug, verify_sig, require_signed=False):
    if raw is None:
        slug = _slug(repo_slug)
        raw = _download(f"https://codeload.github.com/{slug}/zip/refs/heads/main", 128 << 20)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid4().hex[:8]
    backup = build / ("backup_" + stamp)
    with tempfile.TemporaryDirectory(prefix="update_stage_" + stamp, dir=build) as tmp:
        stage = Path(tmp)
        sha = _extract(raw, stage)
        stage_manifest, stage_sig = release_paths(stage)
        old_manifest, old_sig = release_paths(root)
        signed = stage_sig.is_file()
        stage_legacy = stage_manifest.parent == stage and not (stage / LAUNCHER).is_file()
        old_legacy = old_manifest.parent == root
        if stage_legacy and not old_legacy:
            raise ValueError("Cannot replace a new release layout with a legacy archive")
        previous = verify_release_manifest(root)
        if verify_sig and (require_signed or signed or old_sig.exists() or stage_manifest.exists() or old_manifest.exists()):
            if verify_release_manifest(stage)["status"] != "official_intact":
                raise ValueError("Release signature or inventory mismatch")
        files = dict(iter_managed_engine_files(stage, legacy=stage_legacy))
        if not files:
            raise ValueError("No managed files in archive")
        for name in LEGACY_RELEASE_FILES if stage_legacy else RELEASE_FILES:
            if (stage / name).is_file():
                files[name] = stage / name
        metadata = _metadata(stage_manifest)
        data_dir = get_data_dir_for_root(root)
        theme = rescue_legacy_theme(root, data_dir)
        git = _git_for_update(root, data_dir)
        previous_ref = _git_ref(git, root, _RELEASE_BASE_REF) if git else ""
        base_commit = _prepare_release_base(git, root, stage, files, previous_ref) if git else None
        old_inventory = {}
        if previous["status"] in {"official_intact", "local_modified"}:
            old_inventory = _metadata(old_manifest)["files"]
        preserved_files, conflict_backups = [], []
        if previous["status"] == "local_modified":
            golden_ref = _git_ref(git, root, _GOLDEN_BASE_REF) if git else ""
            preserved_files, conflict_backups = _preserve_local_edits(
                root, files, previous["modified_files"], old_inventory, git, (previous_ref, golden_ref),
                stage / "merge", build / ("preserved_local_" + stamp), theme,
            )

        state = stage / "state.json"
        state.write_text(json.dumps(dict(remote_sha=sha or metadata.get("commit", ""),
                                         updated_at=datetime.now(timezone.utc).isoformat())), encoding="utf-8")
        files["build/.update_state.json"] = state
        # Only retire files covered by the previous authenticated inventory.
        if signed and previous["status"] in {"official_intact", "local_modified"}:
            for rel, _ in iter_managed_engine_files(root, legacy=old_legacy):
                if rel in old_inventory and rel not in files:
                    files[rel] = None
        if not stage_legacy and old_legacy and (stage / LAUNCHER).is_file():
            _migrate_legacy_layout(root, files, stage, signed)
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
            if base_commit is not None:
                _run_git(git, root, ["update-ref", "--no-deref", _RELEASE_BASE_REF, base_commit, previous_ref])
        except (OSError, RuntimeError, subprocess.SubprocessError):
            for rel, dst in reversed(applied):
                saved = backup / rel
                if saved.is_file():
                    _replace(saved, dst)
                else:
                    dst.unlink(missing_ok=True)
            raise
    rebuilt = _rebuild_cockpit(root)
    return dict(ok=True, status="updated", cockpit_rebuilt=rebuilt,
                backup=str(backup) if backup.exists() else None, remote_sha=sha or metadata.get("commit", ""),
                preserved_files=preserved_files, conflict_backups=conflict_backups)


def _migrate_legacy_layout(root, files, stage, signed):
    # Existing .lnk files and pinned links can retain their old target paths.
    for old, new in _LEGACY_SHORTCUTS.items():
        if (stage / new).is_file() and (root / old).is_file() and not linked(root / old):
            files[old] = stage / new
    if not signed:
        return
    for rel in LEGACY_RELEASE_FILES:
        if (root / rel).is_file() and not linked(root / rel):
            files[rel] = None
    setup = root / _LEGACY_SETUP_VBS
    if setup.is_file() and not linked(setup) and compute_canonical_sha256(setup) == _LEGACY_SETUP_VBS_HASH:
        files[_LEGACY_SETUP_VBS] = None


def _rebuild_cockpit(root: Path) -> bool:
    from core.settings import environment_for_jarvis_child

    script = root / "scripts" / "build_cockpit.py"
    if not script.is_file():
        return False
    env = environment_for_jarvis_child()
    if root != ROOT_DIR:
        env["JARVIS_DATA_DIR"] = str(get_data_dir_for_root(root))
    try:
        return jarvis_proc.run(
            [find_python_cli() or sys.executable, str(script)], cwd=root, env=env,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
