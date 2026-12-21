"""Credential masking for user-visible text, independent of the search index."""
import re

_SECRET_REDACT_RE = re.compile(
    r"(?i)(?:sk-[a-zA-Z0-9_-]{12,}|bearer\s+[a-zA-Z0-9._-]{10,}|"
    r"(?:token|secret|password|passwd|api_key)\s*[=:]\s*[\"']?[a-zA-Z0-9._-]{6,}[\"']?)"
)


def redact_secrets(text: str) -> str:
    """脱敏凭据片段，防止密钥或 token 写入 FTS 缓存或回显。"""
    return _SECRET_REDACT_RE.sub("[REDACTED]", text or "")
