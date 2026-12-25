"""Bounded text and document operations in explicitly permitted workspaces."""

from __future__ import annotations

import csv
import io
import os
import re
import stat
import tempfile
from itertools import chain, islice
from collections.abc import Callable
from pathlib import Path, PureWindowsPath

if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.file_store import atomic_write_text
from core.isolation_guard import RING0_PROTECTED_REL_PATHS
from core.paths import ROOT_DIR, get_data_dir, installed_state_dir, require_plain_path, safe_project_workspace_dirs
from core.self_evolve import HARD_BLOCKED_RING0_PATHS
from core.settings import get_setting
from core.redaction import redact_secrets

WORKSPACE_ACTIONS = ("list", "read", "grep", "write", "edit", "export_doc")
_TEXT_LIMIT = 256_000
_BLOCKED = frozenset(p.casefold() for p in (*HARD_BLOCKED_RING0_PATHS, *RING0_PROTECTED_REL_PATHS))
_FORBIDDEN = frozenset(".key .pem .pfx .p12 .kdbx .env .db .sqlite .sqlite3 .bin .dpapi".split())
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]|conin\$|conout\$)$", re.I)


def _path_input(raw: str) -> Path:
    if not isinstance(raw, str) or not raw or not raw.isprintable():
        raise ValueError("无效的工作区路径。")
    windows_path = PureWindowsPath(raw)
    path = Path(raw.replace("\\", "/"))
    if raw.replace("\\", "/").startswith("//") or (windows_path.drive and not path.is_absolute()):
        raise ValueError("工作区不支持网络路径或非绝对驱动器路径。")
    for part in path.parts[bool(path.anchor):]:
        if (part.startswith(".") or part.endswith((" ", ".")) or Path(part).suffix.casefold() in _FORBIDDEN
                or _DEVICE.fullmatch(part.split(".", 1)[0].rstrip()) or any(c in part for c in ':<>"|?*')):
            raise ValueError("路径包含受保护或无效的名称。")
    return path


def _confined_path(path: Path, root: Path, *, blocked: frozenset[str], must_exist: bool) -> Path:
    def check(candidate: Path) -> None:
        if not candidate.is_relative_to(root):
            raise ValueError("路径超出允许的工作区。")
        relative = candidate.relative_to(root)
        _path_input(relative.as_posix())
        if any(p.as_posix().casefold() in blocked for p in (relative, *relative.parents)):
            raise ValueError("无权访问受保护路径。")

    check(path)
    resolved = require_plain_path(path)
    check(resolved)
    try:
        info = resolved.stat()
    except FileNotFoundError:
        if must_exist:
            raise
    else:
        if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError("工作区仅支持普通文件和目录。")
    return resolved


def _resolve_workspace_path(
    raw_path: str, *, data_dir: Path | None, must_exist: bool, allow_external: bool = True,
    projects: tuple[Path, ...] = (),
) -> tuple[Path, bool]:
    raw = _path_input(raw_path)
    if projects:
        # A project turn has its own working directory, including for list/grep.
        # Never fall through to another configured workspace on a miss.
        candidate = raw if raw.is_absolute() else projects[0] / raw
        for root in projects:
            if allow_external and candidate.is_relative_to(root):
                return _confined_path(candidate, root, blocked=_BLOCKED, must_exist=must_exist), True
        raise ValueError("路径超出当前项目。")
    primary = require_plain_path((Path(data_dir) if data_dir else get_data_dir(auto_bootstrap=False)) / "workspace")
    primary.mkdir(parents=True, exist_ok=True)
    if not raw.is_absolute():
        if raw.parts and raw.parts[0].casefold() == "workspace":
            raw = Path(*raw.parts[1:])
        return _confined_path(primary / raw, primary, blocked=_BLOCKED, must_exist=must_exist), False
    secondary = installed_state_dir(ROOT_DIR) / "workspace"
    for internal in (primary, secondary):
        if raw.is_relative_to(internal):
            return _confined_path(raw, require_plain_path(internal), blocked=_BLOCKED, must_exist=must_exist), False
    if allow_external:
        for key in ("JARVIS_THESIS_DIR", "JARVIS_EXTRA_WORKSPACE"):
            for value in get_setting(key).split(";" if os.name == "nt" else os.pathsep):
                try:
                    root = require_plain_path(_path_input(value.strip()))
                except (OSError, ValueError):
                    continue
                if root.parent == root or root == Path.home() or ROOT_DIR.is_relative_to(root) or not root.is_dir():
                    continue
                if raw.is_relative_to(root):
                    if raw.is_relative_to(ROOT_DIR):
                        _confined_path(raw, ROOT_DIR, blocked=_BLOCKED, must_exist=must_exist)
                    return _confined_path(raw, root, blocked=_BLOCKED, must_exist=must_exist), True
    raise ValueError("路径超出允许的工作区。")


def _entries(directory: Path, resolve: Callable[[Path], Path]):
    for entry in sorted(directory.iterdir(), key=lambda item: item.name.casefold()):
        try:
            yield resolve(entry)
        except (OSError, ValueError):
            continue


def _read(path: Path, start_line: int, max_lines: int) -> str:
    with path.open(encoding="utf-8") as source:
        for _ in range(max(1, start_line) - 1):
            line = source.readline(64_000)
            while len(line) == 64_000 and not line.endswith(("\n", "\r")):
                line = source.readline(64_000)
            if not line:
                return ""
        lines, remaining = [], 40_000
        for _ in range(min(160, max(1, max_lines))):
            if remaining <= 0 or not (line := source.readline(remaining)):
                break
            remaining -= len(line)
            lines.append(line)
    return redact_secrets("".join(lines))[:32_000]


def _grep(directory: Path, query: str, resolve: Callable[[Path], Path]) -> list[dict]:
    if not query:
        raise ValueError("搜索词不能为空。")
    matches = []
    needle = query.casefold()
    pending = [directory]
    while pending:
        for path in _entries(pending.pop(), resolve):
            if path.is_dir():
                pending.append(path)
                continue
            try:
                with path.open(encoding="utf-8") as source:
                    content = source.read(_TEXT_LIMIT + 1)
            except (OSError, UnicodeError):
                continue
            if "\0" in content:
                continue
            for number, line in enumerate(content.splitlines(), 1):
                if needle in line.casefold():
                    matches.append({"path": str(path.relative_to(directory)), "line": number,
                                    "text": redact_secrets(line)[:1200]})
                    if len(matches) == 50:
                        return matches
    return matches


def _export(path: Path, content: str, title: str) -> None:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md"}:
        prefix = f"# {title}" if suffix == ".md" else title
        atomic_write_text(path, f"{prefix}\n\n{content}" if title else content)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".export-", dir=path.parent) as temp:
        staged = Path(temp) / path.name
        if suffix == ".docx":
            from docx import Document

            document = Document()
            if title:
                document.add_heading(title, level=1)
            for line in content.splitlines():
                document.add_paragraph(line)
            document.save(staged)
        elif suffix == ".xlsx":
            from openpyxl import Workbook
            from openpyxl.cell import WriteOnlyCell

            book = Workbook(write_only=True)
            sheet = book.create_sheet(title="Document")
            delimiter = "\t" if "\t" in content else ","
            rows = csv.reader(io.StringIO(content), delimiter=delimiter)
            for row in chain([[title]] if title else [], rows):
                cells = [WriteOnlyCell(sheet, value=value) for value in row]
                for cell in cells:
                    cell.data_type = "s"
                sheet.append(cells)
            book.save(staged)
        elif suffix == ".pdf":
            from fpdf import FPDF

            pdf = FPDF()
            fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
            font = next((p for p in (fonts / "msyh.ttc", fonts / "arial.ttf",
                                     Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
                                     Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")) if p.is_file()), None)
            family = "Helvetica"
            text = f"{title}\n\n{content}" if title else content
            if font:
                family = "Document"
                pdf.add_font(family, fname=str(font))
            else:
                text = text.encode("latin-1", errors="replace").decode("latin-1")
            pdf.add_page()
            pdf.set_font(family, size=11)
            pdf.multi_cell(0, 6, text.replace("\t", "    "))
            pdf.output(str(staged))
        else:
            raise ValueError("导出格式仅支持 TXT、Markdown、DOCX、PDF 和 XLSX。")
        staged.replace(path)


def _operate(action: str, path: Path, resolve: Callable[[Path], Path], **args) -> dict:
    if action == "list":
        return {"entries": [{"name": p.name, "kind": "directory" if p.is_dir() else "file", "size": p.stat().st_size}
                            for p in islice(_entries(path, resolve), 100)]}
    if action == "read":
        return {"text": _read(path, args.get("start_line", 1), args.get("max_lines", 160))}
    if action == "grep":
        return {"matches": _grep(path, args["query"], resolve)}
    content = args.get("content", "")
    if action == "edit":
        with path.open(encoding="utf-8", newline="") as source:
            content = source.read(_TEXT_LIMIT + 1)
        target = args["target"]
        if len(content) > _TEXT_LIMIT:
            raise ValueError("文件超过允许的编辑长度。")
        if not target or target not in content:
            raise ValueError("未找到要替换的原文。")
        content = content.replace(target, args["replacement"], 1)
    if len(content) > _TEXT_LIMIT:
        raise ValueError("内容超过允许的写入长度。")
    if action == "export_doc":
        _export(path, content, args.get("title", ""))
    else:
        atomic_write_text(path, content)
    return {"bytes": path.stat().st_size}


def _turn_projects(data_dir: Path | None) -> tuple[Path, ...]:
    from app.desktop_actions import CURRENT

    turn = CURRENT.get()
    supplied = getattr(turn, "project_dirs", ())
    if not supplied:
        return ()
    base = Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)
    if (turn.closed or not turn.supervised or require_plain_path(base) != require_plain_path(turn.base)
            or tuple(safe_project_workspace_dirs(supplied)) != supplied):
        raise ValueError("本轮项目目录已不可用。")
    return tuple(map(Path, supplied))


def run_local_workspace(action: str, *, data_dir: Path | None = None, **kwargs) -> dict:
    if action not in WORKSPACE_ACTIONS:
        raise ValueError("无效的工作区操作。")
    projects = _turn_projects(data_dir)
    path, external = _resolve_workspace_path(
        kwargs.pop("path", "."), data_dir=data_dir, must_exist=action not in {"write", "export_doc"}, projects=projects,
    )

    def resolve(child: Path) -> Path:
        return _resolve_workspace_path(str(child), data_dir=data_dir, must_exist=True, projects=projects)[0]

    return {"path": str(path), "external": external, **_operate(action, path, resolve, **kwargs)}


if __name__ == "__main__":
    import json
    import sys

    print(json.dumps(run_local_workspace(data_dir=None, **json.loads(sys.argv[1])), ensure_ascii=False))
