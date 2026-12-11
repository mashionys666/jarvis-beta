"""Find upstream alternatives for local shims and queue them for review."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from core.file_store import FileLockBusy as _LockBusy, file_lock as _file_lock
from core.file_store import read_json as _read_json, write_json as _write_json
from core import proc as jarvis_proc, radar_filter
from core.work_orders import accept_work_order
from core.paths import get_data_dir
from core.settings import tomllib


_INTERVAL = timedelta(days=5)
_CODEX_ETAG_INTERVAL = timedelta(hours=24)
_SNOOZE = timedelta(days=7)
_UTC = timezone.utc
_RELEASES_URL = "https://api.github.com/repos/openai/codex/releases?per_page=3"
_SEARCH_URL = "https://api.github.com/search/repositories?"
_MAP_FILE = Path(__file__).with_name("self_capability_map.toml")
_VERSION = r"v?(\d+\.\d+\.\d+(?:-[\da-z.-]+)?(?:\+[\da-z.-]+)?)"
_VERSION_TOKEN = re.compile(rf"(?<![\w.]){_VERSION}(?![\w.])", re.I)
_SECTION = re.compile(rf"^(?:#{{1,6}}\s+)?(?:(?:agy|antigravity cli|version|release)\s+)?\[?{_VERSION}(?=$|[\s\])：:])", re.I)
_BULLET = re.compile(r"^\s*(?:[-*+•·]|\d+\.)\s+(.+)")
_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_WORDS = re.compile(r"[^\w]+|_")
_REPO_URL = re.compile(r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]+")
_EXCLUDED = re.compile(
    r"\b(?:awesome |tutorials?\b|courses?\b|roadmaps?\b|interviews?\b|leetcode\b|cheat ?sheets?\b|prompts?\b|"
    r"crypto\b|trading bot\b|casino\b|free tokens\b|\d+\s+free models\b|templates?\b|boilerplates?\b|starter[- ]kits?\b|curated list\b)"
)
_LICENSES = frozenset("""
    0BSD AGPL-3.0 APACHE-1.1 APACHE-2.0 BSD-2-CLAUSE BSD-3-CLAUSE BSL-1.0 CC0-1.0
    EPL-1.0 EPL-2.0 EUPL-1.1 EUPL-1.2 GPL-2.0 GPL-3.0 ISC LGPL-2.0 LGPL-2.1 LGPL-3.0
    MIT MIT-0 MPL-2.0 MUPL-1.0 PYTHON-2.0 UNLICENSE WTFPL ZLIB
""".split())


class RadarConflictError(RuntimeError):
    """The card changed after the caller last read it."""

    def __init__(self, item: dict):
        super().__init__(f"雷达卡片已更新到版本 {item['rev']}，请刷新后重试。")
        self.item = item


def _now() -> datetime:
    return datetime.now(_UTC)


def _stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _date(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return date if date.tzinfo else date.replace(tzinfo=_UTC)


def _logs(data_dir: Path | str | None) -> Path:
    return (Path(data_dir) if data_dir is not None else get_data_dir(auto_bootstrap=False)) / "logs"


def _wake_snoozed(cards: list[dict], now: datetime) -> bool:
    changed = False
    for card in cards:
        if card["status"] == "snoozed" and (until := _date(card.get("snoozed_until"))) and now >= until:
            card.update(status="unread", snoozed_until="", rev=card["rev"] + 1)
            changed = True
    return changed


def _load_inbox(path: Path, now: datetime) -> list[dict]:
    cards = _read_json(path, [])
    woke = _wake_snoozed(cards, now)
    filtered = radar_filter.pending_cards(cards, path.parent, now)
    if woke or len(filtered) != len(cards):
        _write_json(path, filtered)
    return filtered


def list_radar_items(*, status: str | None = None, data_dir: Path | str | None = None) -> list[dict]:
    logs = _logs(data_dir)
    path = logs / "radar_inbox.json"
    with _file_lock(logs / "radar_inbox.lock"):
        cards = _load_inbox(path, _now())
    return cards if status is None else [card for card in cards if card["status"] == status]


def get_radar_item(item_id: str, *, data_dir: Path | str | None = None) -> dict | None:
    return next((card for card in list_radar_items(data_dir=data_dir) if card["id"] == item_id), None)


def decide_radar_item(
    item_id: str, action: str, *, expected_rev: int | None = None, data_dir: Path | str | None = None,
) -> dict:
    """Apply a review decision against the current revision of a card."""
    statuses = {"accept": "accepted", "ignore": "ignored", "snooze": "snoozed"}
    if action not in statuses:
        raise ValueError("无效的雷达操作")
    desired = statuses[action]
    logs = _logs(data_dir)
    path = logs / "radar_inbox.json"
    with _file_lock(logs / "radar_inbox.lock"):
        now = _now()
        cards = _load_inbox(path, now)
        card = next((card for card in cards if card["id"] == item_id), None)
        if card is None:
            raise KeyError(item_id)
        if expected_rev is not None and expected_rev != card["rev"]:
            raise RadarConflictError(card)
        if card["status"] in ("accepted", "ignored"):
            if card["status"] != desired:
                raise RadarConflictError(card)
            if action == "accept":
                order_id = accept_work_order(logs.parent, card, now)
                if card.get("work_order_id") != order_id:
                    card["work_order_id"] = order_id
                    _write_json(path, cards)
            elif action == "ignore":
                radar_filter.persist_mute(logs / "radar_mutes.json", card, now.timestamp(), existing=True)
            return card
        if action == "accept":
            card["work_order_id"] = accept_work_order(logs.parent, card, now)
        elif action == "ignore":
            radar_filter.persist_mute(logs / "radar_mutes.json", card, now.timestamp())
        card.update(status=desired, rev=card["rev"] + 1)
        card["snoozed_until"] = _stamp(now + _SNOOZE) if action == "snooze" else ""
        if action == "accept":
            card["accepted_at"] = _stamp(now)
        _write_json(path, cards)
        return card


def _cli_command(tool: str) -> list[str] | None:
    if tool == "codex" and (appdata := os.environ.get("APPDATA")):
        npm = Path(appdata) / "npm"
        entry = npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        if (node := shutil.which("node")) and entry.is_file():
            return [node, str(entry)]
        if (exe := shutil.which(tool)) or (exe := shutil.which(str(npm / "codex.cmd"))):
            return [exe]
    if exe := shutil.which(tool):
        return [exe]
    if tool == "agy" and (appdata := os.environ.get("LOCALAPPDATA")):
        exe = Path(appdata) / "agy" / "bin" / "agy.exe"
        if exe.is_file():
            return [str(exe)]
    return None


def _run_cli(tool: str, *args: str) -> str | None:
    command = _cli_command(tool)
    if not command:
        return None
    from app.game_guard import win_subprocess_kwargs
    from core.isolation_guard import build_sanitized_agent_env

    env = build_sanitized_agent_env()
    env.pop("CODEX_HOME", None)
    env.update(NO_COLOR="1", FORCE_COLOR="0", PYTHONUTF8="1", PYTHONIOENCODING="utf-8", AGY_CLI_DISABLE_AUTO_UPDATE="1")
    try:
        result = jarvis_proc.run(
            [*command, *args], stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=12, env=env, cwd=sys.base_prefix,
            **win_subprocess_kwargs(below_normal=True),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return _ANSI.sub("", result.stdout or "").strip() or _ANSI.sub("", result.stderr or "").strip()


def _words(value: str) -> str:
    return f" {_WORDS.sub(' ', value.casefold()).strip()} "


def _matching_keywords(shim: dict, text: str) -> list[str]:
    return [keyword for keyword in shim["keywords"] if _words(keyword) in text]


def _bullets(text: str, version: str, source_url: str | None = None):
    sections = 0
    for line in _ANSI.sub("", text).splitlines():
        if source_url is None and (heading := _SECTION.match(line.strip())):
            sections += 1
            if sections > 3:
                break
            version = heading[1]
        elif bullet := _BULLET.match(line):
            yield version, " ".join(bullet[1].split()), source_url


def _card(key: str, source: str, shim: dict, now: datetime, **fields) -> dict:
    files = "、".join(shim["files"])
    impact = f"预计改动 {shim['change_scope_zh']} · 风险 {shim['risk_zh']} · 命中模块 {files}。{shim['pain_point_zh']}"
    return {
        "id": hashlib.sha1(key.encode("utf-8"), usedforsecurity=False).hexdigest()[:16],
        "source_kind": source, "shim_id": shim["id"], "status": "unread", "rev": 1,
        "target_files": shim["files"], "recommended_action": shim["replacement_zh"],
        "snoozed_until": "", "created_at": _stamp(now), "impact_zh": impact, **fields,
    }


def _semver_tuple(v: str) -> tuple[int, int, int] | None:
    if match := _VERSION_TOKEN.fullmatch(v):
        major, minor, patch = re.split(r"[+-]", match[1], maxsplit=1)[0].split(".")
        return int(major), int(minor), int(patch)
    return None


def _upstream_cards(
    tool: str, notes, help_text: str, shims: list[dict], now: datetime, *,
    low_signal=None, installed_version: str | None = None,
) -> list[dict]:
    matched = {}
    installed = _semver_tuple(installed_version) if installed_version else None
    for version, line, url in notes:
        haystack = _words(line)
        verified = radar_filter.local_evidence(line, help_text, url is None)
        rejected = radar_filter.is_maintenance_noise(line)
        for shim in shims:
            if shim["upstream"] not in (tool, "both") or not (keywords := _matching_keywords(shim, haystack)):
                continue
            if not radar_filter.passes_signal_gate(
                line, keywords, help_text, verified_local_token=verified and bool(radar_filter.extract_cli_tokens(line)),
            ):
                rejected = True
                continue
            adopted = shim.get("adopted_upstream", "").removeprefix(f"{tool} ")
            if adopted and _words(adopted) in haystack:
                continue
            key = f"upstream:{tool}:{version}:{shim['id']}"
            newer = bool(installed and (rel_ver := _semver_tuple(version)) and rel_ver > installed)
            score = radar_filter.upstream_card_score(line, keywords, verified=verified, newer_upstream=newer)
            if key in matched and score <= matched[key][0]:
                continue
            title = f"官方 {tool} {version} 涉及{shim['domain']}"
            if shim["id"] == "triage_dlp_hook" and "overwriteresult" in haystack:
                label = "新增" if verified else "提及"
                title = f"官方 {tool} {version} {label}工具结果原地脱敏钩子（overwriteResult）"
            summary = f"{tool} {version} 的更新条目涉及 {'、'.join(keywords[:3])}。{shim['replacement_zh']}"
            if not verified:
                summary += "待核对本机 CLI 支持情况。"
            if installed and (released := _semver_tuple(version)) and released > installed:
                summary += f"（上游已发布 {version}，本机 CLI 当前 {installed_version}）"
            matched[key] = score, _card(
                key, "upstream_cli", shim, now, title_zh=title, summary_zh=summary,
                raw_ref=f"{tool} {version} · {line[:240]}", raw_snippet=line[:240], tool_or_repo=tool,
                mute_key=radar_filter.mute_key("upstream_cli", tool, shim["id"], line),
                capability_mute_key=f"cap:upstream_cli:{shim['id']}", verified_local=verified, source_url=url,
            )
        if rejected and low_signal is not None:
            low_signal.append(dict(source=tool, version=version, text=line, source_url=url))
    return [card for _, card in matched.values()]


def _github_host(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc.lower() == "api.github.com"


class _GitHubRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _github_host(newurl):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None


def _github_json(url: str, *, etag: str | None = None):
    if not _github_host(url):
        raise ValueError("GitHub API URL 无效")
    from app.game_guard import resolve_working_proxy_env

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "JarvisOS-EvolutionRadar/1.0"}
    if token := os.environ.get("GITHUB_TOKEN", "").strip():
        headers["Authorization"] = f"Bearer {token}"
    if etag:
        headers["If-None-Match"] = etag
    proxy_env = resolve_working_proxy_env(os.environ)
    proxies = {scheme: proxy_env[f"{scheme.upper()}_PROXY"] for scheme in ("http", "https") if proxy_env.get(f"{scheme.upper()}_PROXY")}
    opener = build_opener(ProxyHandler(proxies), _GitHubRedirect())
    try:
        with opener.open(Request(url, headers=headers), timeout=8) as response:
            return json.load(response), response.headers
    except HTTPError as error:
        if error.code == 304 and etag:
            error.close()
            return None, error.headers
        raise


def _note_limit(state: dict, headers, *, throttled: bool = False) -> None:
    headers = {key.lower(): value for key, value in (headers or {}).items()}
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    if not (throttled or exhausted):
        return
    now = _now()
    retry = headers.get("retry-after", "").strip()
    deadline = now
    try:
        deadline = now + timedelta(seconds=int(retry)) if retry.isdecimal() else parsedate_to_datetime(retry)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=_UTC)
    except (ValueError, OverflowError):
        pass
    if exhausted:
        try:
            reset = datetime.fromtimestamp(int(headers.get("x-ratelimit-reset", "")), tz=_UTC)
            deadline = max(deadline, reset)
        except (OSError, ValueError, OverflowError):
            pass
    state["github_backoff_until_utc"] = _stamp(deadline if deadline > now else now + timedelta(minutes=1))


def _in_backoff(state: dict) -> bool:
    deadline = _date(state.get("github_backoff_until_utc"))
    return deadline is not None and deadline > _now()


def _request_github(url: str, state: dict, *, etag: str | None = None):
    try:
        payload, headers = _github_json(url, etag=etag)
    except HTTPError as error:
        _note_limit(state, error.headers, throttled=error.code in (403, 429))
        error.close()
        raise
    _note_limit(state, headers)
    return payload, headers


def _codex_notes(state: dict) -> list[tuple[str, str, str]]:
    if _in_backoff(state):
        return []
    try:
        etag = state["etags"].get(_RELEASES_URL) if "cached_codex_notes" in state else None
        payload, headers = _request_github(_RELEASES_URL, state, etag=etag)
    except (OSError, ValueError, HTTPException):
        return []
    if payload is None:
        state["codex_releases_last_checked_utc"] = _stamp(_now())
        return [tuple(item) for item in state.get("cached_codex_notes", [])
                if isinstance(item, (list, tuple)) and len(item) == 3]
    if not isinstance(payload, list):
        return []
    state["codex_releases_last_checked_utc"] = _stamp(_now())
    etag = next((value for key, value in (headers or {}).items() if key.lower() == "etag"), None)
    state["etags"] = dict(state["etags"])
    if etag:
        state["etags"][_RELEASES_URL] = etag
    else:
        state["etags"].pop(_RELEASES_URL, None)
    notes = []
    for release in payload[:3]:
        tag = release.get("tag_name") if isinstance(release, dict) else None
        if not isinstance(tag, str) or not (version := _VERSION_TOKEN.search(tag)):
            continue
        body = str(release.get("body") or "")
        url = "https://github.com/openai/codex/releases"
        if re.fullmatch(r"[A-Za-z0-9_.+-]+", tag):
            url += f"/tag/{tag}"
        notes.extend(_bullets(body, version[1], url))
    notes = notes[:250]
    state["cached_codex_notes"] = [list(note) for note in notes]
    return notes


def _is_due_interval(state: dict, key: str, now: datetime, interval: timedelta = _INTERVAL) -> bool:
    return (last := _date(state.get(key))) is None or now - last >= interval


def _scan_upstream(
    state: dict, shims: list[dict], now: datetime, include_github: bool, *, force=False, low_signal=None,
) -> tuple[str, list[dict]]:
    versions = {}
    probe_failed = False
    for tool in ("agy", "codex"):
        if (output := _run_cli(tool, "--version")) is not None:
            if version := _VERSION_TOKEN.search(output):
                versions[tool] = version[1]
            else:
                probe_failed = True
    changed = any(state.get(f"last_{tool}_version") != version for tool, version in versions.items())
    scan_local = bool(versions) and (force or changed or _is_due_interval(state, "source_a_last_success_utc", now))
    scan_releases = force or include_github and _is_due_interval(
        state, "codex_releases_last_checked_utc", now, _CODEX_ETAG_INTERVAL,
    )
    cards = []
    status = "failed" if probe_failed else "not_due" if versions else "unavailable"
    if scan_local:
        if "agy" in versions:
            changelog, help_text = _run_cli("agy", "changelog"), _run_cli("agy", "--help")
            if changelog and help_text:
                cards.extend(_upstream_cards(
                    "agy", _bullets(changelog, versions["agy"]), help_text, shims, now,
                    low_signal=low_signal, installed_version=versions["agy"],
                ))
            else:
                probe_failed = True
        if probe_failed:
            status = "failed"
        else:
            state.update({f"last_{tool}_version": version for tool, version in versions.items()})
            state["source_a_last_success_utc"] = _stamp(_now())
            status = "success"
    if scan_releases:
        notes = _codex_notes(state)
        if notes:
            help_text = _run_cli("codex", "--help") if "codex" in versions else None
            cards.extend(_upstream_cards(
                "codex", notes, help_text or "", shims, now,
                low_signal=low_signal, installed_version=versions.get("codex"),
            ))
            if not probe_failed:
                status = "success"
    return status, cards


def _eligible_repo(repo: dict, *, from_search: bool = False) -> bool:
    return (
        type(repo.get("id")) is int and repo["id"] > 0
        and repo.get("private") is not True
        and all(repo.get(key) is False for key in ("fork", "archived"))
        and (repo.get("is_template") is False or (from_search and "is_template" not in repo))
        and type(repo.get("stargazers_count")) is int and repo["stargazers_count"] >= 120
        and isinstance(repo.get("license"), dict)
        and str(repo["license"].get("spdx_id")).upper().removesuffix("-ONLY").removesuffix("-OR-LATER") in _LICENSES
        and _REPO_URL.fullmatch(str(repo.get("html_url", ""))) is not None
        and repo["html_url"].split("/", 3)[-1].casefold() == str(repo.get("full_name", "")).casefold()
        and repo["html_url"].rsplit("/", 1)[-1] not in (".", "..")
    )


def _star_velocity(repo: dict, baseline: dict, now: datetime) -> float:
    stars = repo["stargazers_count"]
    if (previous := _date(baseline.get("ts"))) and previous <= now and type(baseline.get("stars")) is int:
        return (stars - baseline["stars"]) / max(1, (now - previous) / timedelta(days=1))
    created = _date(repo.get("created_at"))
    if created is not None and timedelta() <= now - created < timedelta(days=45):
        return stars / max(1, (now - created) / timedelta(days=1))
    return 0


def _github_candidates(repos: dict, baselines: dict, shims: list[dict], now: datetime) -> list[dict]:
    candidates = []
    for repo_id, repo in repos.items():
        topics = repo.get("topics")
        topics = " ".join(str(topic) for topic in topics) if isinstance(topics, list) else ""
        description = " ".join(str(repo.get("description") or "").split())
        searchable = _words(f"{repo['full_name']} {description} {topics}")
        if _EXCLUDED.search(searchable):
            continue
        velocity = _star_velocity(repo, baselines.get(repo_id, {}), now)
        shim = max(shims, key=lambda entry: len(_matching_keywords(entry, searchable)))
        keywords = _matching_keywords(shim, searchable)
        # Match distinct capability terms and cap the momentum contribution.
        score = 2 * len(keywords) + min(6, velocity)
        stars = repo["stargazers_count"]
        baselines[repo_id] = {"stars": stars, "ts": _stamp(now), "full_name": repo["full_name"]}
        if not keywords or velocity < 0.5 or score < 4:
            continue
        candidates.append(_card(
            f"github:{repo_id}", "github_darkhorse", shim, now,
            title_zh=f"GitHub 黑马 {repo['full_name']} · {shim['domain']}",
            summary_zh=f"仓库匹配 {'、'.join(keywords[:3])}，当前 {stars} 星，日均新增 {velocity:.1f} 星。{shim['replacement_zh']}",
            raw_ref=f"{repo['license']['spdx_id']} · {description[:180]}",
            source_url=repo["html_url"], verified_local=False, repo_id=repo["id"],
            tool_or_repo=repo["full_name"], mute_key=radar_filter.mute_key("github_darkhorse", repo["full_name"], shim["id"], description),
            capability_mute_key=f"cap:github_darkhorse:{shim['id']}",
            stars=stars, star_velocity=round(velocity, 2), fit_score=round(score, 2),
        ))
    return sorted(candidates, key=lambda c: (-c["fit_score"], -c["star_velocity"], c["repo_id"]))


def _scan_dark_horses(state: dict, shims: list[dict], now: datetime, force: bool, known: set[str]) -> tuple[str, list[dict]]:
    if not force and not _is_due_interval(state, "source_b_last_success_utc", now):
        return "not_due", []
    if _in_backoff(state):
        return "backoff", []
    repos = {}
    incomplete = False
    qualifiers = "in:name,description,readme stars:>=120 fork:false archived:false template:false is:public"
    for query in dict.fromkeys(shim["github_query"] for shim in shims):
        params = {"q": f"{query} {qualifiers}", "sort": "updated", "per_page": 20}
        try:
            payload, _ = _request_github(_SEARCH_URL + urlencode(params), state)
        except (OSError, ValueError, HTTPException):
            return ("backoff" if _in_backoff(state) else "failed"), []
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            return "failed", []
        incomplete |= bool(payload.get("incomplete_results"))
        for repo in payload["items"]:
            if isinstance(repo, dict) and _eligible_repo(repo, from_search=True):
                repos.setdefault(str(repo["id"]), repo)
        if _in_backoff(state):
            incomplete = True
            break
    baselines = dict(state["repo_star_baselines"])
    candidates = _github_candidates(repos, baselines, shims, now)
    selected = []
    detail_checks = 0
    for card in candidates:
        if card["id"] in known:
            continue
        repo_id = str(card["repo_id"])
        repo = repos[repo_id]
        # Search results can omit is_template even with template:false.
        if "is_template" not in repo:
            if detail_checks >= 4 or _in_backoff(state):
                incomplete = True
                break
            detail_checks += 1
            slug = repo["html_url"].removeprefix("https://github.com/")
            try:
                details, _ = _request_github(f"https://api.github.com/repos/{slug}", state)
            except (OSError, ValueError, HTTPException):
                return ("backoff" if _in_backoff(state) else "failed"), []
            if not isinstance(details, dict) or details.get("id") != repo["id"] or not _eligible_repo(details):
                baselines.pop(repo_id, None)
                continue
        selected.append(card)
        if len(selected) == 2:
            break
    if incomplete and not (selected or any(card["id"] in known for card in candidates)):
        return ("backoff" if _in_backoff(state) else "failed"), []
    state["repo_star_baselines"] = baselines
    state["source_b_last_success_utc"] = _stamp(_now())
    return "success", selected


def scan_upstream_radar(
    *, data_dir: Path | str | None = None, scan_github: bool = False, include_github: bool = True,
    force: bool = False,
) -> dict:
    """Probe installed versions, scan due sources and return newly queued cards."""
    logs = _logs(data_dir)
    inbox_path, state_path = logs / "radar_inbox.json", logs / "radar_state.json"
    inbox_lock = logs / "radar_inbox.lock"
    report = {"source_a": "busy", "source_b": "busy" if include_github else "disabled", "added": 0, "items": []}
    try:
        with _file_lock(logs / "radar_scan.lock", timeout=0):
            now = _now()
            with _file_lock(inbox_lock):
                old_state = _read_json(state_path, {})
                known = {card["id"] for card in _read_json(inbox_path, [])}
            state = {
                "source_a_last_success_utc": None, "source_b_last_success_utc": None,
                "last_agy_version": None, "last_codex_version": None,
                "repo_star_baselines": {}, "etags": {}, **old_state,
            }
            shims = tomllib.loads(_MAP_FILE.read_text(encoding="utf-8"))["shims"]
            low_signal = []
            source_a, new_cards = _scan_upstream(state, shims, now, include_github, force=force, low_signal=low_signal)
            radar_filter.record_low_signal(logs / "radar_lowsignal.jsonl", low_signal)
            source_b = "disabled"
            if include_github:
                source_b, more_cards = _scan_dark_horses(state, shims, now, scan_github, known)
                new_cards.extend(more_cards)
            with _file_lock(inbox_lock):
                inbox = _read_json(inbox_path, [])
                now = _now()
                woke = _wake_snoozed(inbox, now)
                filtered = radar_filter.pending_cards(inbox, logs, now)
                mutes = _read_json(logs / "radar_mutes.json", {})
                added = [card for card in new_cards if card["id"] not in known
                         and not radar_filter.is_muted(card, mutes, now.timestamp())]
                if woke or added or len(filtered) != len(inbox):
                    _write_json(inbox_path, filtered + added)
                if state != old_state:
                    _write_json(state_path, state)
            return dict(source_a=source_a, source_b=source_b, added=len(added), items=added)
    except _LockBusy:
        return report


_background_lock = threading.Lock()
_background_thread: threading.Thread | None = None
_background_scanning = False


def is_radar_scan_running() -> bool:
    return _background_scanning


def _is_sovereign_active() -> bool:
    try:
        from core.theme import resolve_theme

        return resolve_theme() == "sovereign"
    except Exception:
        return False


def _background_check(data_dir: Path | str | None) -> None:
    global _background_scanning
    while os.environ.get("JARVIS_TEST_MODE") != "1":
        if not _is_sovereign_active():
            _background_scanning = False
            time.sleep(3600)
            continue
        _background_scanning = True
        try:
            scan_upstream_radar(data_dir=data_dir)
        except (OSError, ValueError):
            # A failed observation can be retried at the next interval.
            pass
        finally:
            _background_scanning = False
        time.sleep(3600)
    _background_scanning = False


def maybe_trigger_background_radar_check(data_dir: Path | str | None = None) -> None:
    """Start the shared daemon and leave all path, CLI and HTTP work to it."""
    global _background_thread, _background_scanning
    if os.environ.get("JARVIS_TEST_MODE") == "1" or not _is_sovereign_active() or not _background_lock.acquire(blocking=False):
        return
    try:
        if _background_thread is None or not _background_thread.is_alive():
            _background_thread = threading.Thread(target=_background_check, args=(data_dir,), name="UpstreamRadar", daemon=True)
            _background_scanning = True
            try:
                _background_thread.start()
            except RuntimeError:
                _background_scanning = False
    finally:
        _background_lock.release()
