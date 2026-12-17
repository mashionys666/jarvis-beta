#!/usr/bin/env python3
"""Privacy & personal-artifact gatekeeper for public exports.

CLI: py -3 scripts/privacy_scan.py [--root <dir>] [--profile public|internal] [--strict] [--json]

Generic structural scanners catch hardcoded user paths, public IP URLs, emails,
phone numbers, API keys, and private keys. Optional owner-specific watchwords
are loaded from a gitignored `.privacy_rules.local.json` when present locally,
keeping this public scanner 100% free of personal identifiers.
"""
from __future__ import annotations

import argparse
import json
import re
import stat
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
LOCAL_RULES_FILE = ".privacy_rules.local.json"

_BS = chr(92)
_PRIV_KEY_RE = re.compile("-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE " + "KEY-----")
_SK_RE = re.compile("sk" + "-[A-Za-z0-9]{20,}")
_GH_RE = re.compile("gh" + "[pousr]_[A-Za-z0-9]{24,}")
_URL_IP_RE = re.compile(r"https?://(\d{1,3}(?:\.\d{1,3}){3})")
_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]Users[/\\](?!(?:Public|Default|All Users|Demo|<)[^/\\\s\"']*)[A-Za-z0-9._-]{2,}[/\\]"
    r"|/Users/(?!(?:Shared|Demo|<))[A-Za-z0-9._-]{2,}/"
    r"|/home/(?!(?:ubuntu|runner|demo|<))[A-Za-z0-9._-]{2,}/)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
_PHONE_RE = re.compile(r"(?<![\w.])1[3-9]\d{9}(?![\w])")

PROFILES = ("public", "internal")
# These are import names in the internal source tree, not personal identifiers.
PUBLIC_ONLY_TERMS = ("voucher_store", "paper_precheck")
DEFAULT_STRICT_TERMS: tuple[str, ...] = (
    *PUBLIC_ONLY_TERMS,
    "\x76pn", "\x63lash", "\x762ray",
    "\u68af\u5b50", "\u7ffb\u5899", "\u79d1\u5b66\u4e0a\u7f51", "\u673a\u573a",
)
DEFAULT_STRICT_WORDS: tuple[str, ...] = ()

_ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "jarvis.local", "users.noreply.github.com"}

EXCLUDE_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", "build", "dist", "workspace",
                          "instance", "logs", "orders", ".tls", "memory", "toolchain", "bg", "task_journal", "tool_results"})
EXCLUDE_REL_PREFIXES = ("app/.attachments/", "app/.outbox/")
EXCLUDE_REL_FILES = frozenset({
    "RELEASE_MANIFEST.sig", "RELEASE_MANIFEST.json.sig",
    ".release/RELEASE_MANIFEST.sig", ".release/RELEASE_MANIFEST.json.sig", "dashboard/TODAY.md", "dashboard/HEARTBEAT.md", "dashboard/COCKPIT.html", "dashboard/todos.md",
    "dashboard/jarvis_cockpit.html", "app/.brain_config.json", "app/.model_catalog.json",
    "app/.eq_state.json", "app/.cockpit_auth.json", "AGENTS.local.md", LOCAL_RULES_FILE,
})
BINARY_EXTS = frozenset({".db", ".sqlite3", ".bin", ".pyc", ".pyo", ".pyd", ".png", ".jpg", ".jpeg",
                         ".gif", ".ico", ".pdf", ".exe", ".dll", ".woff", ".woff2", ".ttf"})

DEFERRED_PHASE_BC_FILES = frozenset({
    "scripts/build_cockpit.py", "scripts/cockpit_server.py", "app/router.py", "app/backends.py",
    "app/brain_config.py", "app/jarvis_hud.py", "app/tools.py", "app/test_v1_integration.py",
})


def load_local_rules(rules_dir: Path = ROOT_DIR) -> dict[str, list[str]]:
    path = Path(rules_dir) / LOCAL_RULES_FILE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {k: [str(x) for x in v if str(x)] for k, v in raw.items() if isinstance(v, list)}
    except (OSError, ValueError):
        pass
    return {}


def _is_private_ip(ip: str) -> bool:
    try:
        a, b, c, d = (int(x) for x in ip.split("."))
    except ValueError:
        return True
    if any(x < 0 or x > 255 for x in (a, b, c, d)):
        return True
    if a == 127 or a == 10 or ip == "0.0.0.0" or ip in ("1.1.1.1", "8.8.8.8"):
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    if a == 192 and b == 168:
        return True
    if a == 100 and 64 <= b <= 127:
        return True
    if (a, b, c) in ((192, 0, 2), (198, 51, 100), (203, 0, 113)):
        return True
    return False


def _excluded(rel: str) -> bool:
    parts = rel.split("/")
    if any(p.casefold() in EXCLUDE_DIRS for p in parts):
        return True
    if rel.startswith(EXCLUDE_REL_PREFIXES) or rel in EXCLUDE_REL_FILES:
        return True
    name = parts[-1]
    if name in {"AGENTS.local.md", LOCAL_RULES_FILE} or name == ".env" or (
        name.startswith(".env.") and name != ".env.example"
    ):
        return True
    if Path(name).suffix.lower() in BINARY_EXTS:
        return True
    return False


def is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def public_files(root: Path, directory: Path, excluded: Callable[[str], bool]) -> Iterator[tuple[str, Path]]:
    for path in sorted(directory.iterdir()):
        rel = path.relative_to(root).as_posix()
        if excluded(rel) or is_link(path):
            continue
        if path.is_dir():
            yield from public_files(root, path, excluded)
        elif path.is_file():
            yield rel, path


def iter_scan_files(root: Path):
    yield from public_files(root, root, _excluded)


def _compile_rule_pack(
    extra_rules: dict[str, list[str]] | None, *, profile: str = "public",
) -> tuple[set[str], list[str], re.Pattern[str] | None]:
    rules = extra_rules if extra_rules is not None else load_local_rules()
    author_ips = set(rules.get("author_ips", []))
    raw_paths = rules.get("path_tokens", [])
    path_tokens = sorted(
        {t.lower() for t in raw_paths}
        | {t.lower().replace(_BS, "/") for t in raw_paths}
        | {t.lower().replace("/", _BS) for t in raw_paths}
    )
    strict_terms = list(dict.fromkeys([*DEFAULT_STRICT_TERMS, *rules.get("strict_terms", [])]))
    if profile == "internal":
        # Older local packs repeat the two public-only import names.
        strict_terms = [term for term in strict_terms if term.casefold() not in PUBLIC_ONLY_TERMS]
    strict_words = list(dict.fromkeys([*DEFAULT_STRICT_WORDS, *rules.get("strict_words", [])]))
    parts: list[str] = []
    if strict_words:
        parts.append(r"\b(?:" + "|".join(map(re.escape, strict_words)) + r")\b")
    if strict_terms:
        parts.append("|".join(map(re.escape, strict_terms)))
    strict_re = re.compile("|".join(parts), re.IGNORECASE) if parts else None
    return author_ips, path_tokens, strict_re


def _scan_line(line: str, author_ips: set[str], path_tokens: list[str]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    norm = line.replace(_BS + _BS, _BS)
    low = norm.lower()
    for aip in author_ips:
        if aip in line:
            hits.append(("author_ip", aip))
    for m in _URL_IP_RE.finditer(line):
        ip = m.group(1)
        if ip not in author_ips and not _is_private_ip(ip):
            hits.append(("public_ip_url", ip))
    if _USER_PATH_RE.search(norm) and "re.compile" not in line and 'r"(?:[A-Za-z]' not in line:
        hits.append(("personal_path", "user_home_path"))
    for tok in path_tokens:
        if tok in low:
            hits.append(("personal_path", tok))
    is_regex_def = "re.compile" in line or "[A-Za-z0-9" in line
    if not is_regex_def:
        for m in _SK_RE.finditer(line):
            s = m.group(0)
            if not s.startswith(("sk-test", "sk-fake", "sk-12345")):
                hits.append(("secret", s[:8] + "..."))
        for m in _GH_RE.finditer(line):
            hits.append(("secret", m.group(0)[:8] + "..."))
        if _PRIV_KEY_RE.search(line):
            hits.append(("secret", "private key block"))
    for m in _EMAIL_RE.finditer(line):
        full, dom = m.group(0).lower(), m.group(1).lower()
        local = full.split("@", 1)[0]
        if dom in _ALLOWED_EMAIL_DOMAINS or local.startswith("noreply") or full == "local@jarvis.internal":
            continue
        if dom.endswith((".png", ".jpg", ".js", ".py", ".md")):
            continue
        hits.append(("email", m.group(0)))
    for m in _PHONE_RE.finditer(line):
        hits.append(("phone", m.group(0)[:3] + "********"))
    return hits


def run_privacy_scan(
    root: Path = ROOT_DIR,
    *,
    strict: bool = False,
    profile: str = "public",
    extra_rules: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    if profile not in PROFILES:
        raise ValueError("unknown privacy profile")
    strict = strict or profile == "internal"
    root = Path(root).resolve()
    merged_rules = load_local_rules(ROOT_DIR)
    for additional in (load_local_rules(root), extra_rules or {}):
        for k, v in additional.items():
            merged_rules[k] = list(dict.fromkeys([*merged_rules.get(k, []), *v]))
    author_ips, path_tokens, strict_re = _compile_rule_pack(merged_rules, profile=profile)
    findings: list[dict[str, Any]] = []
    scanned = 0
    for rel, p in iter_scan_files(root):
        if strict and profile == "public" and rel.casefold().startswith("docs/internal/"):
            findings.append({"file": rel, "line": 0, "rule": "internal_document", "match": "path"})
        check_terms = strict and rel != "scripts/privacy_scan.py" and strict_re is not None
        if check_terms and strict_re.search(rel):
            findings.append({"file": rel, "line": 0, "rule": "private_name", "match": "path"})
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            findings.append({"file": rel, "line": 0, "rule": "read_error", "match": "unreadable file"})
            continue
        scanned += 1
        for i, line in enumerate(text.splitlines(), 1):
            if check_terms and strict_re.search(line):
                findings.append({"file": rel, "line": i, "rule": "private_name", "match": "content"})
            for rule, detail in _scan_line(line, author_ips, path_tokens):
                findings.append({"file": rel, "line": i, "rule": rule, "match": detail})
    blocking, deferred = [], []
    for f in findings:
        if not strict and f["file"] in DEFERRED_PHASE_BC_FILES:
            deferred.append(f)
        else:
            blocking.append(f)
    return {
        "root": str(root),
        "strict": strict,
        "profile": profile,
        "files_scanned": scanned,
        "blocking_findings": blocking,
        "deferred_warnings": deferred,
        "ok": not blocking,
        "rc": 0 if not blocking else 1,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Jarvis OS privacy scan")
    ap.add_argument("--root", default=str(ROOT_DIR))
    ap.add_argument("--profile", choices=PROFILES, default="public")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rep = run_privacy_scan(Path(args.root), strict=args.strict, profile=args.profile)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"scanned {rep['files_scanned']} files: "
              f"{len(rep['blocking_findings'])} blocking, {len(rep['deferred_warnings'])} deferred")
        for tag, key in (("BLOCK", "blocking_findings"), ("DEFER", "deferred_warnings")):
            for f in rep[key]:
                print(f"[{tag}] {f['file']}:{f['line']} {f['rule']}: {f['match']}")
    return rep["rc"]


if __name__ == "__main__":
    sys.exit(main())
