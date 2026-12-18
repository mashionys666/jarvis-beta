"""Windows install layout and pre-bootstrap migration of portable user data.

Keep this module independent of app imports. Loading settings or starting the
HUD before migration could initialize the target and mask the old profile.
"""
from __future__ import annotations

import os
import shutil
import stat
import tempfile
import time
from pathlib import Path

from core.paths import JARVIS_CTL, ROOT_DIR, require_plain_path

_OWNER_MARKER = ".jarvis-data-root"
_PENDING = ".jarvis-import-pending"
_ORIGINALS = "portable-overrides"


def is_private_author_repo(root_dir: Path) -> bool:
    """The sanitized export includes a comment-only exclusions file."""
    path = root_dir / ".public-export-excludes"
    return path.is_file() and any(line.strip() and not line.lstrip().startswith("#")
                                  for line in path.read_text(encoding="utf-8").splitlines())


def is_installed_engine(root: Path) -> bool:
    """Also recognize an installation updated offline by a different process."""
    if os.environ.get("JARVIS_INSTALLED") == "1" and root == ROOT_DIR:
        return True
    return (root.name.casefold() == "engine"
            and (root.parent / "Jarvis.exe").is_file()
            and (root.parent / "runtime").is_dir())


def _local_directory(path: Path) -> Path:
    if not path.is_absolute() or path.as_posix().startswith("//"):
        raise ValueError("请选择本机磁盘上的完整目录路径。")
    return require_plain_path(path)


def _plain_entry(path: Path) -> os.stat_result:
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
            or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
        raise ValueError(f"无法迁移链接或特殊文件，请先检查旧目录中的 {path.name}。")
    return info


def _available(target: Path) -> bool:
    if not target.exists():
        return True
    if not target.is_dir():
        return False
    for entry in target.iterdir():
        # Portable builds already used this parent for the browser profile,
        # skill runtime and device anchor. Leave those entries in place.
        name = entry.name.casefold()
        if name in {"cockpitappwindow", "butler_runtime"} and stat.S_ISDIR(_plain_entry(entry).st_mode):
            continue
        if name == "identity_anchor.json" and stat.S_ISREG(_plain_entry(entry).st_mode):
            continue
        if entry.name != _OWNER_MARKER:
            return False
        info = _plain_entry(entry)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 64:
            return False
        if entry.read_bytes().removeprefix(b"\xef\xbb\xbf").rstrip() != b"JarvisOS v1":
            return False
    return True


def _legacy_settings(source: Path) -> list[tuple[Path, str]]:
    """Only import known profile files that older versions stored beside code."""
    app = source / "app"
    if not os.path.lexists(app):
        return []
    if not stat.S_ISDIR(_plain_entry(app).st_mode):
        raise ValueError("旧版 app 必须是普通目录。")
    settings = []
    for old, name in ((".cockpit_auth.json", ".cockpit_auth.json"), (".brain_config.json", "brain_config.json"),
                      (".eq_state.json", ".eq_state.json")):
        path = app / old
        if os.path.lexists(path):
            if not stat.S_ISREG(_plain_entry(path).st_mode):
                raise ValueError(f"旧版 {old} 必须是普通文件。")
            settings.append((path, name))
    return settings


def _custom_entries(source: Path):
    for name in ("AGENTS.local.md", "workspace", ".agents"):
        path = source / name
        if not os.path.lexists(path):
            continue
        if stat.S_ISDIR(_plain_entry(path).st_mode) != (name != "AGENTS.local.md"):
            raise ValueError(f"旧版 {name} 类型异常，请先检查旧目录。")
        if name == ".agents":
            for sub in ("skills", "skills_archive"):
                folder = path / sub
                if os.path.lexists(folder):
                    if not stat.S_ISDIR(_plain_entry(folder).st_mode):
                        raise ValueError(f"旧版 {sub} 必须是普通目录。")
                    yield folder
        else:
            yield path


def _portable_root(source: Path, target: Path) -> Path:
    source = _local_directory(source)
    if target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError("旧版目录和新数据目录不能互相包含。")
    if not (source / JARVIS_CTL).is_file():
        raise ValueError("请选择含 jarvis_ctl.py 的旧便携包根目录。")
    _plain_entry(source / JARVIS_CTL)
    exclusions = source / ".public-export-excludes"
    if os.path.lexists(exclusions):
        _plain_entry(exclusions)
    if is_private_author_repo(source) or (source / "memory/profile.md").is_file():
        raise ValueError("请仅选择便携版目录，开发仓库的数据无法直接迁移。")
    instance, env = source / "instance", source / ".env"
    if os.path.lexists(instance) and not stat.S_ISDIR(_plain_entry(instance).st_mode):
        raise ValueError("旧版 instance 必须是普通目录。")
    if os.path.lexists(env) and not stat.S_ISREG(_plain_entry(env).st_mode):
        raise ValueError("旧版 .env 必须是普通文件。")
    if (not env.is_file() and not (instance.is_dir() and any(instance.iterdir()))
            and not _legacy_settings(source) and not any(_custom_entries(source))):
        raise ValueError("旧便携包中没有找到可迁移的数据或配置。")
    return source


def _find_portable_roots(home: Path, target: Path) -> list[Path]:
    """Bound discovery to the user's usual extract locations, never entire drives."""
    matches = []

    def scan(directory: Path, *, wrappers: bool) -> None:
        try:
            for path in _local_directory(directory).iterdir():
                if "jarvis" not in path.name.casefold():
                    continue
                try:
                    # Explorer's default ZIP extraction may add a wrapper folder.
                    if wrappers and _local_directory(path).is_dir() and not (path / JARVIS_CTL).exists():
                        scan(path, wrappers=False)
                        continue
                    matches.append(_portable_root(path, target))
                except (OSError, ValueError):
                    continue
        except (OSError, ValueError):
            pass

    for base in (home / "Desktop", home / "Downloads", home / "Documents", home):
        scan(base, wrappers=True)
    return matches


def _copy_entry(src: Path, dst: Path) -> None:
    info = _plain_entry(src)
    if stat.S_ISDIR(info.st_mode):
        dst.mkdir()
        for child in src.iterdir():
            _copy_entry(child, dst / child.name)
        after = _plain_entry(src)
        if not os.path.samestat(info, after) or info.st_mtime_ns != after.st_mtime_ns:
            raise ValueError("迁移时源目录发生变化，请先关闭旧版再重试。")
        return
    with src.open("rb") as source, dst.open("xb") as output:
        if not os.path.samestat(info, os.fstat(source.fileno())):
            raise ValueError("迁移时源文件发生变化，请先关闭旧版再重试。")
        shutil.copyfileobj(source, output)
        after = os.fstat(source.fileno())
        if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
            raise ValueError("迁移时源文件发生变化，请先关闭旧版再重试。")


def _env_entries(path: Path) -> dict[bytes, tuple[bytes, bytes]]:
    entries = {}
    for line in path.read_bytes().removeprefix(b"\xef\xbb\xbf").splitlines():
        key, sep, value = line.strip().removeprefix(b"export ").partition(b"=")
        if sep and key.strip() and not key.startswith(b"#"):
            entries[key.strip().upper()] = (value.strip().strip(b"'\""), line)
    return entries


def _add_root_env(root_env: Path, staged: Path) -> None:
    active = staged / ".env"
    if not active.exists():
        _copy_entry(root_env, active)
        return
    # Portable settings prefer nonempty instance values over root defaults.
    fallback = staged.parent / "fallback.env"
    _copy_entry(root_env, fallback)
    instance = _env_entries(active)
    extra = [line for key, (_, line) in _env_entries(fallback).items()
             if key not in instance or not instance[key][0]]
    if extra:
        with active.open("ab") as stream:
            stream.write(b"\n" + b"\n".join(extra) + b"\n")


def _stage_customizations(source: Path, staged: Path, target: Path) -> None:
    originals = staged / _ORIGINALS
    if originals.exists():
        raise FileExistsError("旧实例已含迁移原件，请先核对 portable-overrides。")
    if (staged / "butler_runtime").exists() or (staged / _PENDING).exists():
        raise ValueError("旧实例包含运行时或未完成的迁移，请先检查旧目录。")
    # The CLI may discover skills in an ancestor directory. Keep all imported
    # skill trees outside those search paths until explicitly reviewed.
    if (staged / ".agents").exists():
        (originals / "instance").mkdir(parents=True)
        (staged / ".agents").rename(originals / "instance/.agents")
    for entry in _custom_entries(source):
        relative = entry.relative_to(source)
        dest = staged / relative
        if entry.parent != source or dest.exists():
            dest = originals / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        _copy_entry(entry, dest)
    if not originals.is_dir():
        return
    notes = ["旧版定制原件保存在此目录，旧便携包也保持原样。"]
    if (originals / "AGENTS.local.md").exists():
        notes.append("已按旧版顺序加载本目录规则，再加载实例规则。")
    if (originals / "workspace").exists():
        notes.append("实例已有 workspace。旧根工作区另存于此，未覆盖实例文件。")
    for base in (originals, originals / "instance"):
        for skill in (base / ".agents/skills").glob("*/SKILL.md"):
            from core.skill_governance import stage_portable_skill

            name = skill.relative_to(originals).as_posix()
            builtin = ROOT_DIR / ".agents/skills" / skill.parent.name / "SKILL.md"
            if not skill.is_file():
                continue
            if (builtin.is_file() and skill.stat().st_size <= 256 * 1024
                    and builtin.read_bytes().replace(b"\r\n", b"\n") == skill.read_bytes().replace(b"\r\n", b"\n")):
                continue
            try:
                stage_portable_skill(skill, staged, target)
            except (ValueError, FileExistsError, TypeError, KeyError):
                notes.append(f"{name} 已保留原件。格式、名称、预算或现有提案冲突，未启用。")
            else:
                notes.append(f"{name} 已加入总览技能提案。只在批准后启用 Markdown。")
    (originals / "README.txt").write_text("\n".join(notes) + "\n", encoding="utf-8")


def _publish_directory(staged: Path, target: Path) -> None:
    # Windows may briefly hold a handle just after the last staged file is closed.
    for delay in (0.05, 0.15, 0.4, None):
        if os.path.lexists(_local_directory(target)):
            raise FileExistsError("迁移目标已出现，请核对目录。")
        try:
            _local_directory(staged).rename(target)
            return
        except PermissionError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def _publish(staged: Path, target: Path) -> None:
    if not _available(_local_directory(target)):
        raise FileExistsError("数据目录已有内容，已停止迁移以免覆盖。")
    if not target.exists():
        _publish_directory(staged, target)
        return
    if any(os.path.lexists(target / path.name) for path in staged.iterdir()):
        raise FileExistsError("旧包与本地应用数据有同名条目，已停止迁移。")
    # The installer's directory retains its ACL, ownership marker and live runtime.
    # A process interruption leaves one discoverable folder of uncommitted items.
    pending = target / _PENDING
    if os.path.lexists(pending):
        raise FileExistsError("请先完成上次迁移。")
    _publish_directory(staged, pending)
    _finish_publish(pending, target, rollback=staged)


def _finish_publish(pending: Path, target: Path, *, rollback: Path | None = None) -> None:
    moved = []
    try:
        for path in list(pending.iterdir()):
            dest = target / path.name
            if os.path.lexists(dest):
                raise FileExistsError("发现同名文件，已停止迁移。")
            path.rename(dest)
            moved.append(dest)
        pending.rmdir()
    except OSError:
        for dest in reversed(moved):
            dest.rename(pending / dest.name)
        # If rollback itself is interrupted, leave the pending folder visible.
        if rollback is not None:
            pending.rename(rollback)
        raise


def migration_pending(target: Path) -> bool:
    return os.path.lexists(target / _PENDING)


def _resume_publish(target: Path) -> bool:
    from tkinter import messagebox

    pending = _local_directory(target / _PENDING)
    if not messagebox.askyesno("继续迁移", f"上次迁移未完成。确认继续将 {pending} 中的文件导入个人数据目录？"
                               "\n如未发起过迁移，请取消并检查该目录。", default=messagebox.NO):
        return False

    def validate(path: Path) -> None:
        if stat.S_ISDIR(_plain_entry(path).st_mode):
            for child in path.iterdir():
                validate(child)

    validate(pending)
    for path in pending.iterdir():
        if path.name.casefold() in {_OWNER_MARKER, _PENDING, ".agents", "butler_runtime"}:
            raise ValueError("未完成迁移中包含不应导入的运行时文件。")
    _finish_publish(pending, target)
    return True


def migrate_portable(source: Path, target: Path) -> None:
    """Copy a confirmed portable profile. Never merge into an existing profile."""
    target = _local_directory(target)
    if not _available(target):
        raise FileExistsError("新数据目录已有内容，不能覆盖。")
    source = _portable_root(source, target)
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix=".jarvis-migration-", dir=target.parent) as directory:
        staged = Path(directory) / "data"
        instance = source / "instance"
        if instance.is_dir():
            if os.path.lexists(instance / _OWNER_MARKER):
                raise ValueError("旧目录包含安装器标记，已停止迁移。")
            _copy_entry(instance, staged)
        else:
            staged.mkdir()
        for path, name in _legacy_settings(source):
            if not (staged / name).exists():
                _copy_entry(path, staged / name)
        if (source / ".env").is_file():
            _add_root_env(source / ".env", staged)
        _stage_customizations(source, staged, target)
        _publish(staged, target)


def _select_directory(initial: Path) -> str:
    from tkinter import filedialog

    return filedialog.askdirectory(title="选择旧便携包所在目录", initialdir=str(initial), mustexist=True)


def _confirm(source: Path | None, target: Path) -> bool | None:
    from tkinter import messagebox

    origin = f"旧目录为 {source}" if source else "检测到多个旧便携包，可选择其中一个。"
    return messagebox.askyesnocancel(
        "迁移旧版数据",
        f"{origin}\n\n是否将记忆、设置、.env 密钥、本地规则、工作区和技能复制到 {target}？\n"
        "请先退出旧版，只导入你信任的目录。旧文件将保留。\n\n"
        "总览认证和模型配置同名时优先采用实例设置，原配置仍在旧包 app 目录。旧根规则仍生效。"
        "技能原件和同名工作区保存在 portable-overrides，"
        "可迁入的技能请在总览审批。\n\n"
        "选“是”迁移，选“否”使用全新配置，选“取消”退出并下次再选。",
        default=messagebox.CANCEL,
    )


def maybe_migrate_portable(source: str | Path | None = None) -> bool:
    """Return whether startup may continue. An empty source opens the folder picker."""
    target = _local_directory(Path(os.environ.get("JARVIS_DATA_DIR", "")))
    if migration_pending(target):
        return _resume_publish(target)
    if not _available(target):
        if source is not None:
            raise FileExistsError("已存在用户数据，无法覆盖。")
        return True
    if source is None:
        candidates = _find_portable_roots(Path.home(), target)
        if not candidates:
            return True
        if len(candidates) == 1:
            source = candidates[0]
        else:
            answer = _confirm(None, target)
            if not answer:
                return answer is False
    if not source:
        source = _select_directory(Path.home())
        if not source:
            return False
    root = _portable_root(Path(source), target)
    answer = _confirm(root, target)
    if answer:
        migrate_portable(root, target)
    return answer is not None
