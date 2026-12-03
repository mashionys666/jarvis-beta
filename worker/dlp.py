"""Outbound DLP (Data Loss Prevention) gateway & Unified Diff path guard.

Security guarantees:
1. Worker never reads <JARVIS_ROOT>\\.env directly. Instead, `worker_ctl.py sync-dlp-hashes`
   computes salted 12-char sliding-window BLAKE2b hashes from Butler `.env` secrets and writes
   only irreversible digests to `<JARVIS_WORKER_ROOT>\\state\\dlp_hashes.json`.
2. Worker additionally builds in-memory 12-char sliding-window digests for its own runtime
   credentials (`~/.codex/auth.json`, `codex_home/auth.json`, `.env.worker`).
3. Scans raw text, Base64/URL-safe Base64 decoded payloads, and Hex decoded payloads (up to 2
   decoding layers), plus standard API key / private key / JWT regex signatures.
4. Findings never echo secret plaintext.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import secrets
import time
from pathlib import Path
from typing import Iterable

from worker.config import (
    ALLOWED_WORKER_MODELS,
     _parse_dotenv_file,
    get_sandbox_root,
    get_worker_home,
)

WINDOW_SIZE = 12
DEFAULT_DIGEST_SIZE = 16

# Non-secret config keys or benign value patterns excluded from sliding-window hashing
_BENIGN_ENV_KEYS = frozenset(
    {
        "JARVIS_BACKEND",
        "JARVIS_HOTKEY",
        "JARVIS_IDLE_MINUTES",
        "JARVIS_MAX_TURNS",
        "JARVIS_EXTRA_WORKSPACE",
        "JARVIS_CLOUD_HOST",
        "JARVIS_CLOUD_PORT",
        "JARVIS_DISABLE_NGROK",
        "NGROK_DOMAIN",
        "DOMESTIC_BASE_URL",
        "DOMESTIC_MODEL",
        "DOMESTIC_MONTHLY_BUDGET_USD",
        "GEMINI_API_FAST_MODEL",
        "GEMINI_API_PRO_MODEL",
        "GEMINI_MONTHLY_BUDGET_USD",
        "OPENAI_API_FAST_MODEL",
        "OPENAI_API_GO_MODEL",
        "OPENAI_API_DEEP_MODEL",
        "OPENAI_MONTHLY_BUDGET_USD",
        "ACADEMIC_POLITE_EMAIL",
        "WORKER_CTL_PORT",
        "WORKER_CLOUD_TUNNEL_PORT",
        "WORKER_SSH_HOST",
        "WORKER_SSH_PORT",
        "WORKER_SSH_USER",
    }
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "PRIVATE_KEY_HEADER",
        re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |PGP |ENCRYPTED )?PRIVATE KEY-----"),
    ),
    ("OPENAI_OR_ANTHROPIC_SK", re.compile(r"\bsk-(?:proj-|ant-|live-|test-|svcacct-)?[A-Za-z0-9_\-]{20,}\b")),
    ("GITHUB_TOKEN", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{24,}|github_pat_[A-Za-z0-9_]{24,})\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_\-]{28,}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{20,}\b")),
    (
        "JWT_BEARER_TOKEN",
        re.compile(r"\beyJ[A-Za-z0-9_\-]{12,}\.eyJ[A-Za-z0-9_\-]{12,}\.[A-Za-z0-9_\-]{12,}\b"),
    ),
)

_B64_CANDIDATE_RE = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
_HEX_CANDIDATE_RE = re.compile(r"\b[0-9a-fA-F]{24,}\b")
_NON_WS_RUN_RE = re.compile(r"\S{12,}")


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def is_sensitive_secret_candidate(key_name: str, value: str) -> bool:
    """Determine if a config key/value should be protected by 12-char sliding-window DLP."""
    val = (value or "").strip()
    if len(val) < WINDOW_SIZE:
        return False
    upper_key = (key_name or "").upper()
    if upper_key in _BENIGN_ENV_KEYS:
        return False
    if val in ALLOWED_WORKER_MODELS:
        return False
    if re.match(r"^(?:https?|socks5|ssh)://", val, re.IGNORECASE):
        # URLs without embedded credentials are not secrets
        if "@" not in val.split("//", 1)[1]:
            return False
    if re.match(r"^[A-Za-z]:\\", val) or val.startswith(("/", "./", "../")):
        return False
    if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", val):
        return False

    secret_key_hints = ("KEY", "TOKEN", "SECRET", "PASS", "PWD", "AUTH", "PRIVATE", "CRED", "COOKIE")
    if any(h in upper_key for h in secret_key_hints):
        return True
    if upper_key.endswith(("_MODEL", "_BUDGET_USD")):
        return False
    return _shannon_entropy(val) >= 3.3


def blake2b_window_hash(window: str, salt: str, digest_size: int = DEFAULT_DIGEST_SIZE) -> str:
    salt_bytes = salt.encode("utf-8")[:64] if salt else b"jarvis-worker-dlp-v1"
    return hashlib.blake2b(window.encode("utf-8"), key=salt_bytes, digest_size=digest_size).hexdigest()


def extract_secret_windows(secret_value: str, window_size: int = WINDOW_SIZE) -> set[str]:
    val = secret_value.strip()
    if len(val) < window_size:
        return set()
    return {val[i : i + window_size] for i in range(len(val) - window_size + 1)}


def build_dlp_hash_payload_from_values(
    secrets_list: Iterable[str],
    salt: str | None = None,
    window_size: int = WINDOW_SIZE,
) -> dict[str, object]:
    """Build a JSON-serializable DLP hash manifest from sensitive strings."""
    effective_salt = salt or secrets.token_hex(16)
    hashes: set[str] = set()
    secret_count = 0
    for s in secrets_list:
        val = (s or "").strip()
        if len(val) < window_size:
            continue
        secret_count += 1
        for win in extract_secret_windows(val, window_size):
            hashes.add(blake2b_window_hash(win, effective_salt))
    return {
        "version": 1,
        "algo": "blake2b-128",
        "window_size": window_size,
        "salt": effective_salt,
        "secret_count": secret_count,
        "hash_count": len(hashes),
        "updated_at": time.time(),
        "hashes": sorted(hashes),
    }


def build_dlp_hash_payload_from_env_file(
    env_path: Path,
    salt: str | None = None,
    window_size: int = WINDOW_SIZE,
) -> dict[str, object]:
    """Called ONLY by Butler-side `worker_ctl.py sync-dlp-hashes` on <JARVIS_ROOT>\\.env."""
    kv = _parse_dotenv_file(env_path)
    sensitive_vals = [v for k, v in kv.items() if is_sensitive_secret_candidate(k, v)]
    return build_dlp_hash_payload_from_values(sensitive_vals, salt=salt, window_size=window_size)


def save_dlp_hash_payload(payload: dict[str, object], target_path: Path | None = None) -> Path:
    dest = target_path or (get_worker_home() / "state" / "dlp_hashes.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, dest)
    _DLP_CACHE.clear()
    return dest


_DLP_CACHE: dict[str, tuple[float, str, int, frozenset[str]]] = {}


def _load_hash_bundle(hashes_path: Path) -> tuple[str, int, frozenset[str]]:
    if not hashes_path.is_file():
        return ("", WINDOW_SIZE, frozenset())
    try:
        st = hashes_path.stat()
        key = str(hashes_path.resolve())
        cached = _DLP_CACHE.get(key)
        if cached and cached[0] == st.st_mtime:
            return cached[1], cached[2], cached[3]
        data = json.loads(hashes_path.read_text(encoding="utf-8", errors="replace"))
        salt = str(data.get("salt") or "")
        win_sz = int(data.get("window_size") or WINDOW_SIZE)
        raw_hashes = data.get("hashes")
        hset = frozenset(str(x) for x in raw_hashes) if isinstance(raw_hashes, list) else frozenset()
        _DLP_CACHE[key] = (st.st_mtime, salt, win_sz, hset)
        return salt, win_sz, hset
    except Exception:
        return ("", WINDOW_SIZE, frozenset())


def _collect_worker_local_secrets() -> list[str]:
    """Collect Worker's own runtime secrets in-memory (never touches <JARVIS_ROOT>\\.env)."""
    collected: list[str] = []
    wh = get_worker_home()
    sb = get_sandbox_root()

    env_worker = wh / "secrets" / ".env.worker"
    for k, v in _parse_dotenv_file(env_worker).items():
        if is_sensitive_secret_candidate(k, v):
            collected.append(v)

    for k, v in os.environ.items():
        uk = k.upper()
        if uk.startswith(
            ("WORKER_", "JARVIS_WORKER_", "DOMESTIC_", "WECOM_WORKER_", "OPENAI_", "GEMINI_")
        ) and is_sensitive_secret_candidate(k, v):
            collected.append(v)

    auth_candidates = [
        Path.home() / ".codex" / "auth.json",
        sb / "codex_home" / "auth.json",
    ]
    for auth_file in auth_candidates:
        if not auth_file.is_file():
            continue
        try:
            data = json.loads(auth_file.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(data, dict):
                continue
            api_k = data.get("OPENAI_API_KEY")
            if isinstance(api_k, str) and len(api_k) >= WINDOW_SIZE:
                collected.append(api_k)
            tokens = data.get("tokens")
            if isinstance(tokens, dict):
                for tk_name in ("access_token", "refresh_token", "id_token"):
                    tv = tokens.get(tk_name)
                    if isinstance(tv, str) and len(tv) >= WINDOW_SIZE:
                        collected.append(tv)
                        # For JWTs, focus on signature segment (3rd part) to avoid generic header matches
                        parts = tv.split(".")
                        if len(parts) == 3 and len(parts[2]) >= WINDOW_SIZE:
                            collected.append(parts[2])
        except Exception:
            continue
    return collected


def _try_decode_base64(token: str) -> str | None:
    padded = token + ("=" * ((4 - len(token) % 4) % 4))
    for altchars in (None, b"-_"):
        try:
            raw = base64.b64decode(padded, altchars=altchars, validate=False)
            if len(raw) < 9:
                continue
            decoded = raw.decode("utf-8", errors="strict")
            printable_ratio = sum(1 for ch in decoded if ch.isprintable() or ch in "\r\n\t") / max(1, len(decoded))
            if printable_ratio >= 0.85:
                return decoded
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
    return None


def _try_decode_hex(token: str) -> str | None:
    if len(token) % 2 != 0:
        return None
    try:
        raw = bytes.fromhex(token)
        if len(raw) < 9:
            return None
        decoded = raw.decode("utf-8", errors="strict")
        printable_ratio = sum(1 for ch in decoded if ch.isprintable() or ch in "\r\n\t") / max(1, len(decoded))
        if printable_ratio >= 0.85:
            return decoded
    except (ValueError, UnicodeDecodeError):
        return None
    return None


def _scan_single_layer(
    text: str,
    layer_tag: str,
    salt: str,
    win_sz: int,
    synced_hashes: frozenset[str],
    local_windows: frozenset[str],
    findings: list[str],
) -> None:
    if not text:
        return

    for pat_name, regex in _SECRET_PATTERNS:
        if regex.search(text):
            findings.append(f"DLP_REGEX:{pat_name}({layer_tag})")

    if not synced_hashes and not local_windows:
        return

    for m in _NON_WS_RUN_RE.finditer(text):
        run = m.group(0)
        # Cap individual run scan length to prevent algorithmic DoS on multi-MB single lines
        if len(run) > 32768:
            run = run[:32768]
        rlen = len(run)
        if rlen < win_sz:
            continue
        for i in range(rlen - win_sz + 1):
            win = run[i : i + win_sz]
            if win in local_windows:
                findings.append(f"DLP_SLIDING_WINDOW:WORKER_SECRET({layer_tag})")
                return
            if synced_hashes:
                digest = blake2b_window_hash(win, salt)
                if digest in synced_hashes:
                    findings.append(f"DLP_SLIDING_WINDOW:BUTLER_ENV_HASH({layer_tag})")
                    return


def scan_text_for_leaks(
    text: str,
    *,
    hashes_path: Path | None = None,
    include_worker_secrets: bool = True,
) -> list[str]:
    """Scan text (plus up to 2 layers of Base64/Hex obfuscation) for credential leaks."""
    if not text:
        return []

    hp = hashes_path or (get_worker_home() / "state" / "dlp_hashes.json")
    salt, win_sz, synced_hashes = _load_hash_bundle(hp)

    local_win_set: set[str] = set()
    if include_worker_secrets:
        for sec in _collect_worker_local_secrets():
            # Skip generic JWT header `eyJhbGciOiJS...` prefix to avoid false positives on public examples
            if sec.startswith("eyJ") and sec.count(".") == 2:
                sig = sec.split(".")[2]
                local_win_set.update(extract_secret_windows(sig, win_sz))
            else:
                local_win_set.update(extract_secret_windows(sec, win_sz))
    local_windows = frozenset(local_win_set)

    findings: list[str] = []
    _scan_single_layer(text, "raw", salt, win_sz, synced_hashes, local_windows, findings)

    # Layer 1 & Layer 2 obfuscation decoding (Base64 + Hex) — separate visited sets
    # because hex strings ([0-9a-fA-F]+) are a subset of Base64 alphabet!
    queue: list[tuple[str, int, str]] = [(text, 1, "")]
    visited_b64: set[str] = set()
    visited_hex: set[str] = set()
    while queue:
        cur_txt, depth, prefix = queue.pop(0)
        if depth > 2:
            continue

        for m in _B64_CANDIDATE_RE.finditer(cur_txt):
            cand = m.group(0)
            if len(cand) > 16384 or cand in visited_b64:
                continue
            visited_b64.add(cand)
            dec = _try_decode_base64(cand)
            if dec:
                tag = f"{prefix}base64_d{depth}"
                _scan_single_layer(dec, tag, salt, win_sz, synced_hashes, local_windows, findings)
                if depth < 2:
                    queue.append((dec, depth + 1, f"{tag}->"))

        for m in _HEX_CANDIDATE_RE.finditer(cur_txt):
            cand = m.group(0)
            if len(cand) > 16384 or cand in visited_hex:
                continue
            visited_hex.add(cand)
            dec = _try_decode_hex(cand)
            if dec:
                tag = f"{prefix}hex_d{depth}"
                _scan_single_layer(dec, tag, salt, win_sz, synced_hashes, local_windows, findings)
                if depth < 2:
                    queue.append((dec, depth + 1, f"{tag}->"))

    # Deduplicate preserving order
    deduped: list[str] = []
    seen: set[str] = set()
    for item in findings:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def scan_file_for_leaks(
    path: Path,
    *,
    hashes_path: Path | None = None,
    include_worker_secrets: bool = True,
) -> list[str]:
    """Scan a text, patch, JSON, HTML, or PDF file for credential leaks."""
    if not path.is_file():
        return [f"DLP_FILE_MISSING:{path.name}"]

    findings: list[str] = []
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            import pymupdf  # PyMuPDF 2.x preferred name
        except ImportError:
            import fitz as pymupdf  # type: ignore[no-redef]

        try:
            doc = pymupdf.open(str(path))
            chunks: list[str] = []
            meta = doc.metadata or {}
            chunks.extend(str(v) for v in meta.values() if v)
            for page in doc:
                chunks.append(page.get_text("text"))
            doc.close()
            findings.extend(
                scan_text_for_leaks(
                    "\n".join(chunks),
                    hashes_path=hashes_path,
                    include_worker_secrets=include_worker_secrets,
                )
            )
        except Exception as exc:
            findings.append(f"DLP_PDF_PARSE_ERROR:{type(exc).__name__}")

    # Also scan raw UTF-8/latin-1 printable representation for non-compressed streams or plain files
    try:
        raw_bytes = path.read_bytes()
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        findings.extend(
            scan_text_for_leaks(
                raw_text,
                hashes_path=hashes_path,
                include_worker_secrets=include_worker_secrets,
            )
        )
    except OSError as exc:
        findings.append(f"DLP_IO_ERROR:{type(exc).__name__}")

    deduped: list[str] = []
    seen: set[str] = set()
    for f in findings:
        if f not in seen:
            seen.add(f)
            deduped.append(f)
    return deduped


def validate_unified_diff_paths(diff_text: str, max_changed_lines: int = 400) -> list[str]:
    """Validate that a unified diff is non-empty, stays strictly inside repo-relative paths,
    forbids `.github/workflows` or `.git/` or symlinks, and stays within line budget."""
    errors: list[str] = []
    if not diff_text or not diff_text.strip():
        return ["DIFF_EMPTY"]

    changed_lines = 0
    saw_header = False

    for line in diff_text.splitlines():
        if line.startswith(("+++ ", "--- ")):
            saw_header = True
            raw_target = line[4:].strip().split("\t", 1)[0].strip()
            if raw_target == "/dev/null":
                continue
            if raw_target.startswith(("a/", "b/")):
                rel = raw_target[2:]
            else:
                rel = raw_target
            norm = rel.replace("\\", "/")
            if not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
                errors.append(f"DIFF_ABSOLUTE_PATH:{norm[:60]}")
                continue
            parts = norm.split("/")
            if ".." in parts:
                errors.append(f"DIFF_PATH_TRAVERSAL:{norm[:60]}")
            if parts[0] == ".git" or norm.startswith(".github/workflows"):
                errors.append(f"DIFF_FORBIDDEN_TARGET:{norm[:60]}")
        elif line.startswith(("new file mode 120000", "old mode 120000", "new mode 120000")):
            errors.append("DIFF_SYMLINK_FORBIDDEN")
        elif (line.startswith("+") and not line.startswith("+++")) or (
            line.startswith("-") and not line.startswith("---")
        ):
            changed_lines += 1

    if not saw_header:
        errors.append("DIFF_MISSING_HEADERS")
    if changed_lines > max_changed_lines:
        errors.append(f"DIFF_TOO_LARGE:{changed_lines}>{max_changed_lines}")
    return errors
