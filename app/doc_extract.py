"""轻量级纯标准库多格式文档文本提取器（供本机多通道 Runner 与云端顶班共享）."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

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

_MAX_DOCX_XML_BYTES = 25 * 1024 * 1024


def sanitize_attachment_filename(raw_name: str, fallback_ext: str = ".bin") -> str:
    """清洗外部传入的文件名，防路径穿越与非法字符，同时保留原始中文/英文名与后缀。"""
    norm = (raw_name or "").replace("\\", "/").strip()
    base = norm.rsplit("/", 1)[-1].strip() if norm else ""
    base = re.sub(r"[^\w.\-\u4e00-\u9fff()（）\[\]【】 ]+", "_", base)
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
    return f"{stem}{final_ext}"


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
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                names = set(zf.namelist())
                if "word/document.xml" in names:
                    return ".docx"
                if "xl/workbook.xml" in names:
                    return ".xlsx"
                if "ppt/presentation.xml" in names:
                    return ".pptx"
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


def extract_docx_bytes(raw_bytes: bytes, max_chars: int = 12000) -> str:
    """使用纯标准库 zipfile + ElementTree 提取 .docx 正文与表格段落。"""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("missing word/document.xml")
        info = zf.getinfo("word/document.xml")
        if info.file_size > _MAX_DOCX_XML_BYTES:
            raise ValueError("word/document.xml exceeds safety limit")
        xml_bytes = zf.read("word/document.xml")

    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    total_len = 0

    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag != "p":
            continue
        parts: list[str] = []
        for sub in elem.iter():
            stag = sub.tag.rsplit("}", 1)[-1]
            if stag == "t" and sub.text:
                parts.append(sub.text)
            elif stag == "tab":
                parts.append("\t")
            elif stag in ("br", "cr"):
                parts.append("\n")
        line = "".join(parts).strip()
        if line:
            paragraphs.append(line)
            total_len += len(line) + 1
            if total_len >= max_chars:
                break

    joined = "\n".join(paragraphs).strip()
    return joined[:max_chars]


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
        ext = sniff_extension_from_bytes(raw_bytes, ext or ".bin")

    if ext in IMAGE_EXTS:
        return None, "image"
    if ext in AUDIO_EXTS:
        return None, "audio"

    if ext == ".docx":
        try:
            txt = extract_docx_bytes(raw_bytes, max_chars=max_chars)
            return (txt or "[空 Word 文档]"), "ok"
        except Exception:
            return None, "binary_unsupported"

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
    """从磁盘附件文件读取可内联文本摘要（支持纯文本/代码/BibTeX/.docx/可选.pdf）。"""
    if not path.is_file():
        return None, "missing"
    suf = path.suffix.lower()
    if suf in IMAGE_EXTS:
        return None, "image"
    if suf in AUDIO_EXTS:
        return None, "audio"
    try:
        raw = path.read_bytes()
    except OSError:
        return None, "io_error"
    return extract_attachment_text_bytes(raw, path.name, max_chars=max_chars)
