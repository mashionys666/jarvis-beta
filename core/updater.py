"""Apply engine releases to clones, portable ZIPs and installed Windows apps."""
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
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from cryptography.exceptions import InvalidSignature

from core import proc as jarvis_proc
from core import update_recovery as recovery
from core.paths import (
    HUD_LAUNCHER, JARVIS_CTL, LAUNCHER, OVERVIEW_LAUNCHER, RELEASE_MANIFEST, REQUIREMENTS,
    ROOT_DIR, find_python_cli, require_plain_path,
)
from core.release_integrity import (
    ENGINE_DIRS, ENGINE_FILES, LEGACY_ENGINE_FILES, LEGACY_RELEASE_FILES, MANIFEST_FILENAME, RELEASE_FILES,
    SIG_FILENAME, compute_canonical_sha256, excluded, iter_managed_engine_files, linked, release_paths,
    verify_manifest_bytes, verify_release_manifest,
)
from core.toolchain import find_git_exe
from core.user_theme import get_data_dir_for_root, rescue_legacy_theme
from core.windows_install import is_installed_engine, is_private_author_repo

PUBLIC_REPO_SLUG = "mashionys666/jarvis-beta"
PRIVATE_MESSAGE = "当前为作者私有母仓，请通过开发流迭代并向公开仓单向导出。"
_RELEASE_BASE_REF = "refs/tags/jarvis-release-base"
_GOLDEN_BASE_REF = "refs/tags/jarvis-golden-init"
_LEGACY_SHORTCUTS = {"启动Jarvis助手.vbs": HUD_LAUNCHER, "打开全息总览.vbs": OVERVIEW_LAUNCHER}
_LEGACY_SETUP_VBS = "一键安装启动_Setup.vbs"
_LEGACY_SETUP_VBS_HASH = "24fce06a756c64aa89d16175c5cc30cef0d7004a212d58ff43fe31067d65ec43"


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


def _verified_update_notes(slug: str, sha: str, raw: bytes) -> dict[str, str]:
    # Only a newer release with notes needs the small detached signature.
    # An unavailable preview never changes the independent package verification.
    try:
        sig = _download(f"https://raw.githubusercontent.com/{slug}/{sha}/{SIG_FILENAME}", 64)
        notes = verify_manifest_bytes(raw, sig).get("release_notes")
        if isinstance(notes, dict):
            return {lang: text.strip() for lang, text in notes.items()
                    if lang in ("zh", "en") and isinstance(text, str) and 0 < len(text) <= 362}
    except (InvalidSignature, OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def _baseline(root, installed):
    manifest = _metadata(release_paths(root)[0])
    if not manifest and installed:
        return _metadata(_safe_path(root.resolve(), ".setup-baseline.json"))
    return manifest


def check_for_updates(root_dir: Path = ROOT_DIR, *, repo_slug: str | None = None,
                      include_notes: bool = True) -> dict:
    if is_private_author_repo(root_dir):
        return dict(ok=True, is_author_private_repo=True, update_available=False, message=PRIVATE_MESSAGE)
    status = dict(ok=False, update_available=False, release_integrity=verify_release_manifest(root_dir))
    installed = is_installed_engine(root_dir)
    if installed:
        status.update(update_scope="engine", runtime_update="setup")
    try:
        manifest = _baseline(root_dir, installed)
        state = _metadata(root_dir / "build/.update_state.json")
        head = ""
        if not installed and (root_dir / ".git").exists():
            try:
                proc = jarvis_proc.run(["git", "rev-parse", "HEAD"], cwd=root_dir, capture_output=True,
                                      timeout=4, text=True, check=True, encoding="utf-8",
                                      creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                head = proc.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        local = manifest.get("commit") or state.get("remote_sha") or head
        recovery.ensure_ready(_safe_path(root_dir.resolve(), "build"))
        status.update(local_sha=local, git_head=head, version=manifest.get("version"), signed_at=manifest.get("signed_at"))
        slug = _slug(repo_slug)
        remote = json.loads(_download(f"https://api.github.com/repos/{slug}/commits/main", 2 << 20))
        sha = remote["sha"]
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("Invalid commit")
        update_available = sha != local
        remote_version = None
        notes = {}
        if update_available:
            try:
                raw_manifest = _remote_manifest(slug, sha)
                rmeta = json.loads(raw_manifest.decode("utf-8"))
                if not isinstance(rmeta, dict) or not rmeta.get("files"):
                    raise ValueError("缺少发布清单")
                remote_version = rmeta.get("version")
                remote_key = recovery.version_key(remote_version)
                if manifest.get("version") and remote_key <= recovery.version_key(manifest["version"]):
                    update_available = False
                    if remote_version != manifest["version"]:
                        status["message"] = "当前版本较新，已跳过旧版本。"
                if update_available and include_notes and rmeta.get("release_notes"):
                    notes = _verified_update_notes(slug, sha, raw_manifest)
            except (OSError, ValueError, TypeError):
                update_available = False
                status["message"] = "暂时无法核实发布版本，已暂停更新。"
        status.update(ok=True, remote_sha=sha, remote_short_sha=sha[:8], remote_version=remote_version,
                      update_available=update_available, remote_date=remote["commit"]["committer"]["date"],
                      remote_message=notes.get("zh", ""), remote_message_en=notes.get("en", ""))
    except (ValueError, KeyError, OSError, TypeError, RuntimeError) as exc:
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


def _update_target(root_dir: Path) -> tuple[Path, bool]:
    root = root_dir.resolve()
    if ((root / "Jarvis.exe").is_file() and (root / "runtime").is_dir()
            or any(parent.name.casefold() == "runtime" and (parent.parent / "Jarvis.exe").is_file()
                   for parent in (root, *root.parents))):
        raise ValueError("应用和运行时请使用新版安装器更新。")
    installed = is_installed_engine(root) or is_installed_engine(root_dir.absolute())
    if installed:
        require_plain_path(root_dir)
    if installed or os.environ.get("JARVIS_INSTALLED") == "1":
        for key in ("JARVIS_DATA_DIR", "JARVIS_ENV_FILE"):
            if raw := os.environ.get(key, "").strip():
                data = Path(raw).expanduser().resolve()
                if root.is_relative_to(data) or (installed and data.is_relative_to(root)):
                    raise ValueError("用户数据与引擎目录重叠，已停止更新。")
    return root, installed


def _check_runtime_compatibility(root: Path, stage: Path, files: dict) -> None:
    # A signed portable-only release can still predate the Windows launcher.
    entrypoints = (JARVIS_CTL, "launchers/windows_entry.py", "core/windows_install.py", "core/updater.py")
    if any((root / rel).is_file() and rel not in files for rel in entrypoints):
        raise ValueError("该版本不支持当前启动器，请使用新版安装器更新。")

    def requirements(directory):
        path = _safe_path(directory, REQUIREMENTS)
        if not path.is_file():
            return set()
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        return {line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")}

    if requirements(root) != requirements(stage):
        raise ValueError("此版本的运行时依赖已变化，请使用新版安装器更新。")


def rollback_update(root_dir: Path = ROOT_DIR) -> dict:
    """Explicit, offline, latest-only restore. Never expose this as a remote command."""
    try:
        root, _ = _update_target(require_plain_path(root_dir))
        if is_private_author_repo(root):
            raise ValueError(PRIVATE_MESSAGE)
        build = _safe_path(root, "build")
        with recovery.update_lock(build):
            latest = recovery.latest(build)
            if not latest:
                raise ValueError("没有可回退的更新记录。")
            return recovery.restore(root, *latest, _replace)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        return dict(ok=False, error=str(exc))


def _pause_idle_hud():
    from jarvis_ctl import _hud_instance_exists, try_ipc_control_hud

    if not _hud_instance_exists():
        return False
    reply = try_ipc_control_hud("PREPARE_UPDATE", allow_legacy_fallback=False)
    if not reply.get("ok") or (reply.get("result") or {}).get("ok") is not True:
        raise ValueError("助手正在工作或无法确认空闲，请稍后重试。")
    end = time.monotonic() + 5
    while _hud_instance_exists():
        if time.monotonic() >= end:
            raise ValueError("尚未确认桌面助手退出，已暂停更新。")
        time.sleep(0.05)
    return True


def apply_update(root_dir: Path = ROOT_DIR, *, archive_bytes: bytes | None = None,
                 repo_slug: str | None = None, verify_sig: bool = True, restart_hud: bool = True,
                 require_signed: bool = False, expected_sha: str | None = None,
                 protect_custom: bool = False) -> dict:
    paused = False

    def prepare():
        nonlocal paused
        if restart_hud and root == ROOT_DIR:
            paused = _pause_idle_hud()

    try:
        root, installed = _update_target(root_dir)
        if is_private_author_repo(root):
            return dict(ok=False, is_author_private_repo=True, error=PRIVATE_MESSAGE)
        require_signed = require_signed or installed or archive_bytes is None
        build = _safe_path(root, "build")
        with recovery.update_lock(build):
            recovery.ensure_ready(build)
            result = _apply(root, build, archive_bytes, repo_slug, verify_sig or require_signed,
                            require_signed, installed=installed, expected_sha=expected_sha,
                            protect_custom=protect_custom or archive_bytes is None, before_write=prepare)
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        result = dict(ok=False, error=str(exc))
    if paused:
        from jarvis_ctl import spawn_detached_hud
        try:
            recovery.ensure_ready(build)
            spawn_detached_hud()
        except (OSError, RuntimeError, ValueError):
            result["restart_required"] = True
    return result


def _apply(root, build, raw, repo_slug, verify_sig, require_signed=False, *, installed=False,
           expected_sha=None, protect_custom=False, before_write=None):
    online = raw is None
    if raw is None:
        slug = _slug(repo_slug)
        if expected_sha is not None and not re.fullmatch("[0-9a-f]{40}", expected_sha):
            raise ValueError("请重新检查更新并确认版本。")
        offer = check_for_updates(root, repo_slug=slug, include_notes=False)
        if not offer.get("update_available"):
            raise ValueError(offer.get("error") or offer.get("message") or "暂无可安装的新版本。")
        if expected_sha is not None and expected_sha != offer["remote_sha"]:
            raise ValueError("发布版本已变化，请重新检查并确认。")
        expected_sha = offer["remote_sha"]
        raw = _download(f"https://codeload.github.com/{slug}/zip/{expected_sha}", 128 << 20)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid4().hex[:8]
    backup = build / ("backup_" + stamp)
    with tempfile.TemporaryDirectory(prefix="update_stage_" + stamp, dir=build) as tmp:
        stage = Path(tmp)
        sha = _extract(raw, stage)
        if expected_sha is not None and sha != expected_sha:
            raise ValueError("下载内容与确认的提交不一致，已停止更新。")
        stage_manifest, stage_sig = release_paths(stage)
        old_manifest, old_sig = release_paths(root)
        signed = stage_sig.is_file()
        stage_legacy = stage_manifest.parent == stage and not (stage / LAUNCHER).is_file()
        old_legacy = not installed and old_manifest.parent == root
        previous = verify_release_manifest(root)
        if protect_custom and previous["status"] not in {"official_intact", "local_modified", "unsigned_dev"}:
            raise ValueError("无法核实当前版本，请保留原目录并检查签名。")
        if verify_sig and (require_signed or signed or old_sig.exists() or stage_manifest.exists() or old_manifest.exists()):
            status = verify_release_manifest(stage)["status"]
            if status != "official_intact":
                reason = {
                    "unsigned_dev": "未找到更新包签名，可能是版本目录结构不兼容。",
                    "invalid_signature": "更新包签名缺失或验证失败。",
                    "local_modified": "更新包中的程序文件与签名清单不一致。",
                    "forked": "当前程序的发布验证密钥与官方版本不一致。",
                }.get(status, "无法核实更新包来源。")
                raise ValueError(reason + "已停止更新，未替换原文件。请从官方发布页重新获取完整发行包。")
        if (stage_legacy and not old_legacy) or (installed and stage_manifest.parent == stage):
            raise ValueError("Cannot replace a new release layout with a legacy archive")
        files = dict(iter_managed_engine_files(stage, legacy=stage_legacy))
        if not files:
            raise ValueError("No managed files in archive")
        if installed:
            _check_runtime_compatibility(root, stage, files)
        for name in LEGACY_RELEASE_FILES if stage_legacy else RELEASE_FILES:
            if (stage / name).is_file():
                files[name] = stage / name
        metadata = _metadata(stage_manifest)
        baseline = _baseline(root, installed)
        old_version = baseline.get("version")
        if protect_custom and previous["status"] == "unsigned_dev":
            if not installed or not old_version or not baseline.get("files"):
                raise ValueError("旧版缺少可核对的程序清单。请保留原目录，通过安装器导入个人资料。")
            current = {rel: compute_canonical_sha256(path) for rel, path in iter_managed_engine_files(root)}
            if current != baseline["files"]:
                raise ValueError("检测到安装目录存在定制文件，已暂停更新并保留原文件。")
        if online and metadata.get("version") != offer["remote_version"]:
            raise ValueError("发布版本与签名清单不一致，已停止更新。")
        if signed and old_version:
            old_key, target_key = recovery.version_key(old_version), recovery.version_key(metadata.get("version"))
            if target_key < old_key or (protect_custom and target_key == old_key):
                raise ValueError("无法安装相同或更旧的版本。需要撤销更新时请使用 update --rollback。")
        theme = git = None
        if not installed:
            data_dir = get_data_dir_for_root(root)
            theme = rescue_legacy_theme(root, data_dir)
            git = _git_for_update(root, data_dir)
        previous_ref = _git_ref(git, root, _RELEASE_BASE_REF) if git else ""
        base_commit = _prepare_release_base(git, root, stage, files, previous_ref) if git else None
        old_inventory = {}
        if not installed and previous["status"] in {"official_intact", "local_modified"}:
            old_inventory = _metadata(old_manifest)["files"]
        preserved_files, conflict_backups = [], []
        if not installed and previous["status"] == "local_modified":
            golden_ref = _git_ref(git, root, _GOLDEN_BASE_REF) if git else ""
            # A public clone may have neither internal tag. Every candidate blob is
            # checked against the old signed hash before it can be used as a base.
            head = _git_ref(git, root, "HEAD") if git else ""
            preserved_files, conflict_backups = _preserve_local_edits(
                root, files, previous["modified_files"], old_inventory, git, (previous_ref, golden_ref, head),
                stage / "merge", build / ("preserved_local_" + stamp), theme,
            )

        state = stage / "state.json"
        state.write_text(json.dumps(dict(remote_sha=sha or metadata.get("commit", ""),
                                         updated_at=datetime.now(timezone.utc).isoformat())), encoding="utf-8")
        files["build/.update_state.json"] = state
        # Setup owns the managed engine tree even before its first signed update.
        # Portable profiles only retire previously authenticated files.
        if signed and (installed or previous["status"] in {"official_intact", "local_modified"}):
            for rel, _ in iter_managed_engine_files(root, legacy=old_legacy):
                if (installed or rel in old_inventory) and rel not in files:
                    files[rel] = None
        if not stage_legacy and old_legacy and (stage / LAUNCHER).is_file():
            _migrate_legacy_layout(root, files, stage, signed)
        if protect_custom:
            conflicts = set(conflict_backups)
            for rel in previous["modified_files"]:
                if rel in files and rel not in preserved_files:
                    dst = _safe_path(root, rel)
                    if not dst.is_file() or not files[rel] or dst.read_bytes() != files[rel].read_bytes():
                        conflicts.add(rel)
            if conflicts:
                raise ValueError("以下定制无法安全合并，原文件已保留。请先处理 " + "、".join(sorted(conflicts)[:5]))
        changes = []
        for rel, src in files.items():
            dst = _safe_path(root, rel)
            if dst.exists():
                if src and src.read_bytes() == dst.read_bytes():
                    continue
                _replace(dst, backup / rel)
            changes.append((rel, src, dst))
        if before_write:
            before_write()
        record = recovery.begin(backup, changes, old_version, metadata.get("version"))
        try:
            for rel, src, dst in changes:
                if recovery.fingerprint(dst) != record["files"][rel][0]:
                    raise ValueError(f"文件在更新期间发生变化。{rel}")
                if src is None:
                    dst.unlink()
                else:
                    _replace(src, dst)
            if installed and verify_release_manifest(root)["status"] != "official_intact":
                raise RuntimeError("引擎更新后校验失败，已取消更新。")
            recovery.finish(backup, record)
            if base_commit is not None:
                _run_git(git, root, ["update-ref", "--no-deref", _RELEASE_BASE_REF, base_commit, previous_ref])
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            recovery.restore(root, backup, record, _replace)
            raise
    # A separate recovery tool must not launch a customized script in the selected
    # directory or bootstrap that user's profile. The next normal launch rebuilds it.
    external = protect_custom and not online and root != ROOT_DIR
    rebuilt = False if installed or external else _rebuild_cockpit(root)
    result = dict(ok=True, status="updated", cockpit_rebuilt=rebuilt,
                  backup=str(backup) if backup.exists() else None, remote_sha=sha or metadata.get("commit", ""),
                  preserved_files=preserved_files, conflict_backups=conflict_backups)
    if installed:
        result.update(update_scope="engine", runtime_update="setup")
    return result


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
