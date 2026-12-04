"""轻量级纯标准库多格式文档文本提取器（供本机多通道 Runner 与云端顶班共享）."""

from __future__ import annotations

import io
import re
import stat
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator

READABLE_TEXT_EXTS: set[str] = {
    ".txt",
    ".md",
    ".markdown",
    ".rst",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".py",
    ".kt",
    ".kts",
    ".java",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".cs",
    ".go",
    ".rs",
    ".rb",
    ".php",
    ".swift",
    ".scala",
    ".xml",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".tex",
    ".bib",
    ".cls",
    ".sty",
    ".log",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".sql",
    ".sh",
    ".bash",
    ".ps1",
    ".bat",
    ".cmd",
}

IMAGE_EXTS: set[str] = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic"}
AUDIO_EXTS: set[str] = {".wav", ".mp3", ".m4a", ".amr", ".ogg", ".flac", ".aac"}
ARCHIVE_EXTS = frozenset({".docx", ".pptx", ".xlsx", ".zip"})

_MAX_CENTRAL_DIRECTORY_BYTES = 1024 * 1024
_MAX_ARCHIVE_ENTRIES = 10_000
_MAX_XML_PART_BYTES = 25 * 1024 * 1024
_MAX_OFFICE_XML_BYTES = 32 * 1024 * 1024
_MAX_OFFICE_PARTS = 80
_MAX_ZIP_PREVIEW_BYTES = 64 * 1024
_ZIP_SIGNATURES = (b"PK\x03\x04", b"PK\x05\x06")
_SLIDE_NAME = re.compile(r"ppt/slides/slide([0-9]{1,9})\.xml")
_SHEET_NAME = re.compile(r"xl/worksheets/sheet([0-9]{1,9})\.xml")
_OFFICE_MAIN_PARTS = (
    ("word/document.xml", ".docx"),
    ("xl/workbook.xml", ".xlsx"),
    ("ppt/presentation.xml", ".pptx"),
)
_EMPTY_ARCHIVE_TEXT = {
    ".docx": "[空 Word 文档]",
    ".pptx": "[空 PowerPoint 演示文稿]",
    ".xlsx": "[空 Excel 工作簿]",
    ".zip": "[ZIP 压缩包无可预览条目]",
}


def sanitize_attachment_filename(raw_name: str, fallback_ext: str = ".bin") -> str:
    """清洗外部传入的文件名，防路径穿越与非法字符，同时保留原始中文/英文名与后缀。"""
    norm = (raw_name or "").replace("\\", "/").strip()
    base = norm.rsplit("/", 1)[-1].strip() if norm else ""
    base = re.sub(r"[^\w.\-\u4e00-\u9fff()（）\[\]【】 ]+", "_", base)
    prefix = "." if base.casefold().startswith(".env") else ""
    base = re.sub(r"\s+", "_", base).strip("._")

    ext_hint = (fallback_ext or "").strip()
    if ext_hint and not ext_hint.startswith("."):
        ext_hint = "." + ext_hint
    ext_hint = re.sub(r"[^.a-zA-Z0-9]", "", ext_hint)[:10].lower()

    if not base:
        return f"attachment{ext_hint or '.bin'}"

    p = Path(base)
    suf = re.sub(r"[^.a-zA-Z0-9]", "", p.suffix)[:10].lower()
    stem = p.stem[:80].strip("._") or "attachment"
    final_ext = suf or ext_hint or ".bin"
    return f"{prefix}{stem}{final_ext}"


def sniff_extension_from_bytes(raw_bytes: bytes, default_ext: str = ".bin") -> str:
    """当企微回调未带文件名后缀时，通过文件魔数兜底识别常见格式。"""
    head = raw_bytes[:16]
    if head.startswith(b"%PDF-"):
        return ".pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return ".wav"
    if head.startswith(b"#!AMR"):
        return ".amr"
    if head.startswith(_ZIP_SIGNATURES):
        try:
            with _open_bounded_zip(io.BytesIO(raw_bytes)) as archive:
                return _archive_extension(archive)
        except Exception:
            pass
        return ".zip"
    return default_ext


def _decode_text_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def decode_readable_preview(raw_bytes: bytes) -> str | None:
    """Decode a small text preview, skipping members with binary control characters."""
    try:
        if raw_bytes.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            text = raw_bytes.decode("utf-32")
        elif raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw_bytes.decode("utf-16")
        else:
            text = _decode_text_bytes(raw_bytes)
    except UnicodeDecodeError:
        return None
    if re.search(r"[\x00-\x08\x0e-\x1f\x7f]", text):
        return None
    return text.strip() or None


def _open_bounded_zip(source: BinaryIO) -> zipfile.ZipFile:
    # Inspect ZIP64 or standard metadata before ZipFile allocates the central directory.
    record = zipfile._EndRecData(source)
    if record is None:
        raise zipfile.BadZipFile("missing ZIP central directory")
    if (
        record[zipfile._ECD_SIZE] > _MAX_CENTRAL_DIRECTORY_BYTES
        or record[zipfile._ECD_ENTRIES_TOTAL] > _MAX_ARCHIVE_ENTRIES
    ):
        raise ValueError("ZIP central directory exceeds preview limits")
    archive = zipfile.ZipFile(source)
    if len(archive.filelist) > _MAX_ARCHIVE_ENTRIES:
        archive.close()
        raise ValueError("ZIP contains too many entries")
    return archive


def _archive_extension(archive: zipfile.ZipFile) -> str:
    return next((ext for part, ext in _OFFICE_MAIN_PARTS if part in archive.NameToInfo), ".zip")


def _safe_zip_entry(info: zipfile.ZipInfo) -> bool:
    name = info.orig_filename
    return (
        not re.search(r"[\\:\x00-\x1f\x7f]", name)
        and all(part.rstrip(". ") for part in name.rstrip("/").split("/"))
        and not stat.S_ISLNK(info.external_attr >> 16)
        and not info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _zip_ratio_exceeded(info: zipfile.ZipInfo) -> bool:
    return info.file_size > max(64 * 1024, info.compress_size * 200)


def _read_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int) -> bytes:
    if (
        not _safe_zip_entry(info)
        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        or info.file_size > max_bytes
        or info.compress_size > max_bytes
        or _zip_ratio_exceeded(info)
    ):
        raise ValueError("ZIP member exceeds preview limits")
    with archive.open(info) as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) != info.file_size or len(raw) > max_bytes:
        raise ValueError("invalid ZIP member size")
    return raw


class _OfficeXmlBuilder(ET.TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self._depth = 0
        self._nodes = 0

    def start(self, tag, attrs):
        self._depth += 1
        self._nodes += 1
        if self._depth > 128 or self._nodes > 250_000:
            raise ValueError("Office XML exceeds preview complexity limits")
        return super().start(tag, attrs)

    def end(self, tag):
        self._depth -= 1
        return super().end(tag)

    def doctype(self, name, pubid, system) -> None:
        raise ValueError("DOCTYPE is unsupported in Office XML previews")


class _OfficeXml:
    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.archive = archive
        self._bytes_left = _MAX_OFFICE_XML_BYTES

    def read(self, member: zipfile.ZipInfo) -> ET.Element:
        raw = _read_zip_member(self.archive, member, min(_MAX_XML_PART_BYTES, self._bytes_left))
        self._bytes_left -= len(raw)
        return ET.fromstring(raw, parser=ET.XMLParser(target=_OfficeXmlBuilder()))


def _tag_name(elem: ET.Element) -> str:
    return elem.tag.rsplit("}", 1)[-1]


def _text_runs(elem: ET.Element) -> str:
    return "".join(node.text for node in elem.iter() if _tag_name(node) == "t" and node.text)


def _paragraphs(root: ET.Element) -> Iterator[str]:
    for elem in root.iter():
        if _tag_name(elem) != "p":
            continue
        parts: list[str] = []
        for sub in elem.iter():
            stag = _tag_name(sub)
            if stag == "t" and sub.text:
                parts.append(sub.text)
            elif stag == "tab":
                parts.append("\t")
            elif stag in ("br", "cr"):
                parts.append("\n")
        line = "".join(parts).strip()
        if line:
            yield line


def _numbered_parts(archive: zipfile.ZipFile, pattern: re.Pattern[str]) -> list[tuple[int, zipfile.ZipInfo]]:
    parts = []
    for info in archive.infolist():
        match = pattern.fullmatch(info.orig_filename)
        if match is not None:
            parts.append((int(match.group(1)), info))
    parts.sort(key=lambda part: part[0])
    return parts[:_MAX_OFFICE_PARTS]


def _powerpoint_lines(office: _OfficeXml) -> Iterator[str]:
    for number, info in _numbered_parts(office.archive, _SLIDE_NAME):
        slide = office.read(info)
        yield f"[Slide {number}]"
        paragraphs = _paragraphs(slide)
        first = next(paragraphs, None)
        if first is None:
            yield _text_runs(slide)
        else:
            yield first
            yield from paragraphs


def _excel_cell(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.get("t")
    if cell_type == "inlineStr":
        return _text_runs(cell)
    value = next((child.text or "" for child in cell if _tag_name(child) == "v"), "")
    if cell_type == "s":
        index = int(value) if value.isascii() and value.isdigit() and len(value) <= 9 else -1
        return shared_strings[index] if 0 <= index < len(shared_strings) else ""
    if cell_type == "b":
        return {"0": "FALSE", "1": "TRUE"}.get(value, value)
    return value


def _excel_lines(office: _OfficeXml, max_chars: int) -> Iterator[str]:
    shared_strings = []
    if "xl/sharedStrings.xml" in office.archive.NameToInfo:
        root = office.read(office.archive.getinfo("xl/sharedStrings.xml"))
        shared_strings = [_text_runs(elem) for elem in root if _tag_name(elem) == "si"]
    for number, info in _numbered_parts(office.archive, _SHEET_NAME):
        sheet = office.read(info)
        yield f"[Sheet {number}]"
        for row in sheet.iter():
            if _tag_name(row) == "row":
                cells = (_excel_cell(cell, shared_strings) for cell in row if _tag_name(cell) == "c")
                line = _bounded_join(cells, " | ", max_chars)
                if line.strip(" |"):
                    yield line


def _zip_lines(archive: zipfile.ZipFile) -> Iterator[str]:
    entries = archive.infolist()
    if not entries:
        return
    if any(not _safe_zip_entry(info) or _zip_ratio_exceeded(info) for info in entries):
        raise ValueError("ZIP contains an unsafe member")
    listed = entries[:80]
    yield "[ZIP 文件清单]"
    for info in listed:
        name = info.filename if len(info.filename) <= 240 else f"{info.filename[:239]}…"
        yield f"- {name} ({info.file_size} B)"
    if len(entries) > len(listed):
        yield f"…（另有 {len(entries) - len(listed)} 项）"

    previews = 0
    for info in listed:
        if previews >= 5:
            break
        if info.is_dir() or Path(info.filename).suffix.lower() not in READABLE_TEXT_EXTS:
            continue
        try:
            text = decode_readable_preview(_read_zip_member(archive, info, _MAX_ZIP_PREVIEW_BYTES))
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
            continue
        if text:
            yield f"\n--- {info.filename[:240]} ---"
            yield text[:1000]
            previews += 1


def _bounded_join(parts: Iterable[str], separator: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    chunks = []
    remaining = max_chars
    for part in parts:
        chunks.append(part[:remaining])
        remaining -= len(part) + len(separator)
        if remaining <= 0:
            break
    return separator.join(chunks)


def _archive_lines(archive: zipfile.ZipFile, extension: str, max_chars: int) -> Iterator[str]:
    if extension == ".zip":
        yield from _zip_lines(archive)
        return
    office = _OfficeXml(archive)
    if extension == ".docx":
        yield from _paragraphs(office.read(archive.getinfo("word/document.xml")))
    elif extension == ".pptx":
        yield from _powerpoint_lines(office)
    elif extension == ".xlsx":
        yield from _excel_lines(office, max_chars)


def extract_docx_bytes(raw_bytes: bytes, max_chars: int = 12000) -> str:
    """使用纯标准库提取 .docx 正文与表格段落。"""
    with _open_bounded_zip(io.BytesIO(raw_bytes)) as archive:
        paragraphs = _archive_lines(archive, ".docx", max_chars)
        return _bounded_join(paragraphs, "\n", max_chars).strip()


def _extract_archive(source: BinaryIO, extension: str, max_chars: int) -> tuple[str | None, str]:
    try:
        with _open_bounded_zip(source) as archive:
            effective_ext = extension if extension in ARCHIVE_EXTS else _archive_extension(archive)
            lines = _archive_lines(archive, effective_ext, max_chars)
            text = _bounded_join(lines, "\n", max_chars).strip()
        return (text or _EMPTY_ARCHIVE_TEXT[effective_ext]), "ok"
    except Exception:
        return None, "binary_unsupported"


def _try_extract_pdf_bytes(raw_bytes: bytes, max_chars: int = 12000) -> str | None:
    """可选使用本机/云端已安装的 fitz (PyMuPDF) 或 pypdf 提取文本型 PDF，未装则优雅降级。"""
    try:
        import fitz  # type: ignore

        doc = fitz.open(stream=raw_bytes, filetype="pdf")
        chunks: list[str] = []
        cur = 0
        try:
            for page in doc:
                txt = (page.get_text("text") or "").strip()
                if txt:
                    chunks.append(txt)
                    cur += len(txt) + 1
                    if cur >= max_chars:
                        break
        finally:
            doc.close()
        out = "\n".join(chunks).strip()
        if len(re.sub(r"\s+", "", out)) >= 10:
            return out[:max_chars]
    except Exception:
        pass

    for mod_name in ("pypdf", "PyPDF2"):
        try:
            mod = __import__(mod_name)
            reader = mod.PdfReader(io.BytesIO(raw_bytes))
            chunks = []
            cur = 0
            for page in reader.pages:
                txt = (page.extract_text() or "").strip()
                if txt:
                    chunks.append(txt)
                    cur += len(txt) + 1
                    if cur >= max_chars:
                        break
            out = "\n".join(chunks).strip()
            if len(re.sub(r"\s+", "", out)) >= 10:
                return out[:max_chars]
        except Exception:
            continue
    return None


def extract_attachment_text_bytes(
    raw_bytes: bytes,
    filename: str,
    max_chars: int = 12000,
) -> tuple[str | None, str]:
    """提取附件纯文本内容。

    返回 `(extracted_text, kind_status)`:
    - 成功时返回 `(non_empty_str, "ok")`（或空文本文件返回 `("[空文件]", "ok")`）；
    - 无法离线解析时返回 `(None, reason_code)`，其中 `reason_code` 为
      `"image"` | `"audio"` | `"pdf_unreadable"` | `"binary_unsupported"`。
    """
    ext = Path(filename or "").suffix.lower()
    if not ext or ext == ".bin":
        if raw_bytes.startswith(_ZIP_SIGNATURES):
            return _extract_archive(io.BytesIO(raw_bytes), ext, max_chars)
        ext = sniff_extension_from_bytes(raw_bytes, ext or ".bin")

    if ext in IMAGE_EXTS:
        return None, "image"
    if ext in AUDIO_EXTS:
        return None, "audio"

    if ext in ARCHIVE_EXTS:
        return _extract_archive(io.BytesIO(raw_bytes), ext, max_chars)

    if ext in READABLE_TEXT_EXTS:
        txt = _decode_text_bytes(raw_bytes).strip()
        return (txt[:max_chars] if txt else "[空文件]"), "ok"

    if ext == ".pdf":
        pdf_txt = _try_extract_pdf_bytes(raw_bytes, max_chars=max_chars)
        if pdf_txt:
            return pdf_txt, "ok"
        return None, "pdf_unreadable"

    return None, "binary_unsupported"


def extract_attachment_file(path: Path, max_chars: int = 8000) -> tuple[str | None, str]:
    """从磁盘提取文本、代码、Office、ZIP 清单及可读 PDF 的摘要。"""
    if not path.is_file():
        return None, "missing"
    suf = path.suffix.lower()
    if suf in IMAGE_EXTS:
        return None, "image"
    if suf in AUDIO_EXTS:
        return None, "audio"
    try:
        with path.open("rb") as stream:
            if suf in ARCHIVE_EXTS:
                return _extract_archive(stream, suf, max_chars)
            if suf in ("", ".bin"):
                head = stream.read(4)
                stream.seek(0)
                if head in _ZIP_SIGNATURES:
                    return _extract_archive(stream, suf, max_chars)
            raw = stream.read()
    except OSError:
        return None, "io_error"
    return extract_attachment_text_bytes(raw, path.name, max_chars=max_chars)
