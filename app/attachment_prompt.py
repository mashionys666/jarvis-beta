"""Shared CLI attachment references and untrusted document previews."""
from collections.abc import Sequence
from pathlib import Path

from app.doc_extract import extract_attachment_file
from core.contracts import ContextFirewall


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".amr", ".ogg", ".flac", ".aac"}
TEXT_EXTS = {
    ".txt", ".md", ".py", ".kt", ".java", ".json", ".yaml", ".yml", ".toml",
    ".xml", ".csv", ".log", ".tex", ".bib", ".sql", ".sh", ".ps1", ".bat", ".ini",
}

_ARCHIVE_PREVIEW_LABELS = {
    ".docx": "Word 附件正文预提取",
    ".pptx": "PowerPoint 附件正文预提取",
    ".xlsx": "Excel 附件正文预提取",
    ".zip": "ZIP 附件清单与文本预览",
}


def _format_attachment_prompt(attachments: list[Path], project_dirs: Sequence[str] = ()) -> str:
    workspaces = ""
    if project_dirs:
        workspaces = "\n[本地项目工作区]\n" + "\n".join(f"- {directory}" for directory in project_dirs) + "\n"
    if not attachments:
        return workspaces
    lines = ["\n[老板附带的本地媒体/文件（请直接读取处理）]"]
    previews: list[str] = []
    for p in attachments:
        suf = p.suffix.lower()
        kind = "图片" if suf in IMAGE_EXTS else ("语音音频" if suf in AUDIO_EXTS else "文件")
        lines.append(f"- ({kind}) {p}")
        label = _ARCHIVE_PREVIEW_LABELS.get(suf)
        if label:
            txt, status = extract_attachment_file(p, max_chars=8000)
            if status == "ok" and txt:
                preview = ContextFirewall.wrap_untrusted(f"attachment:{p.name}", txt, max_chars=8000)
                previews.append(f"\n--- [{label}：{p.name}] ---\n{preview}")
    return workspaces + "\n".join(lines) + "\n" + "".join(previews)
