"""Offline regression checks for quota routing and the evolution radar."""

from __future__ import annotations

import asyncio
import io
import json
import multiprocessing
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

ROOT_DIR = Path(__file__).resolve().parent.parent
RADAR_NOW = datetime(2026, 12, 4, 4, tzinfo=timezone.utc)
CHANGELOG = """\x1b[32m## [1.5.23]\x1b[0m
- Add `overwriteResult` for PostToolUse hooks.
- Add quota command `usage --json`.
## [1.5.22]
- Add `--stream-json` for persistent sessions.
## [1.5.21]
- Add permission sandbox for local files.
## [1.5.20]
- Add persistent `stream-json` session pool.
"""


def _usage(now: datetime, *, gemini_5h=0.79, gemini_weekly=0.37, claude_5h=0.96, claude_weekly=0.98) -> dict:
    def bucket(group: str, window: str, remaining: float, until: timedelta) -> dict:
        return {"id": f"{group}-{window}", "window": window, "remaining_fraction": remaining,
                "reset_time": (now + until).isoformat().replace("+00:00", "Z")}

    groups = [
        {"name": "Gemini Models", "buckets": [
            bucket("gemini", "weekly", gemini_weekly, timedelta(days=4)),
            bucket("gemini", "5h", gemini_5h, timedelta(hours=2)),
        ]},
        {"name": "Claude and GPT models", "buckets": [
            bucket("3p", "weekly", claude_weekly, timedelta(days=7)),
            bucket("3p", "5h", claude_5h, timedelta(hours=3)),
        ]},
    ]
    return {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}}


def _agy_cli(tool: str, *args: str) -> str | None:
    if tool != "agy":
        return None
    return {
        ("--version",): "agy 1.5.23",
        ("changelog",): CHANGELOG,
        ("--help",): "Commands:\n  usage  Display remaining quota\nOptions:\n  --json  Machine readable\nHooks: PostToolUse overwriteResult",
    }.get(args)


def _repo(repo_id: int, *, slug: str = "document-extractor", now: datetime = RADAR_NOW, **overrides) -> dict:
    return {
        "id": repo_id,
        "name": slug,
        "full_name": f"fixtures/{slug}",
        "description": "Zero dependency docx pptx xlsx zip document archive extract and office parsing",
        "topics": ["docx", "xlsx", "archive", "extract"],
        "stargazers_count": 200,
        "created_at": (now - timedelta(days=10)).isoformat(),
        "html_url": f"https://github.com/fixtures/{slug}",
        "fork": False,
        "archived": False,
        "is_template": False,
        "license": {"spdx_id": "MIT"},
        **overrides,
    }


def _race_decision(data_dir: Path, item_id: str, action: str, rev: int) -> str:
    from core import upstream_radar as radar

    try:
        return radar.decide_radar_item(item_id, action, expected_rev=rev, data_dir=data_dir)["status"]
    except radar.RadarConflictError:
        return "conflict"


class _IsolatedTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name)
        self.env_file = self.data_dir / ".env"
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.data_dir),
            "JARVIS_ENV_FILE": str(self.env_file),
        }))


class TestAgyQuota(_IsolatedTest):
    def setUp(self) -> None:
        super().setUp()
        from core import agy_quota

        with agy_quota._refresh_lock:
            pass
        self.quota = agy_quota
        self.now = datetime.now(timezone.utc)

    def _snapshot(self, **fractions):
        snapshot = self.quota.parse_agy_usage_json(json.dumps(_usage(self.now, **fractions)))
        self.assertIsNotNone(snapshot)
        return snapshot

    def test_parse_live_schema_and_sanitize_overview(self) -> None:
        snap = self._snapshot(gemini_5h=1.1, gemini_weekly=-0.1)
        self.assertEqual(snap.gemini_5h.remaining_fraction, 1.0)
        self.assertEqual(snap.gemini_weekly.remaining_fraction, 0.0)
        self.assertEqual(snap.claude_5h.remaining_fraction, 0.96)
        self.assertEqual(snap.gemini_5h.reset_time, self.now + timedelta(hours=2))
        view = self.quota.build_agy_quota_overview(snap)
        self.assertEqual(set(view), {
            "available", "gemini_5h_pct", "gemini_weekly_pct", "claude_5h_pct", "claude_weekly_pct",
            "gemini_5h_reset", "claude_5h_reset", "stale",
        })
        self.assertTrue(view["available"])
        self.assertEqual(view["gemini_5h_pct"], 100.0)
        self.assertEqual(view["claude_weekly_pct"], 98.0)

    def test_invalid_buckets_and_duplicate_ids_are_rejected(self) -> None:
        parse = self.quota.parse_agy_usage_json
        self.assertIsNone(parse("{malformed"))
        self.assertIsNone(parse('{"status":"FAILED"}'))
        for bad in (True, False, "0.4", float("nan"), float("inf"), float("-inf"), None):
            with self.subTest(remaining=bad):
                self.assertIsNone(parse(json.dumps(_usage(self.now, gemini_5h=bad))))
        payload = _usage(self.now)
        buckets = payload["command"]["data"]["groups"][0]["buckets"]
        original = buckets[1].copy()
        for bad_reset in ("2026-12-04T06:42:37", "bad", 42):
            with self.subTest(reset=bad_reset):
                buckets[1] = dict(original, reset_time=bad_reset)
                self.assertIsNone(parse(json.dumps(payload)))
        buckets[1] = original
        buckets.append(original.copy())
        self.assertIsNone(parse(json.dumps(payload)))

    def test_unstarted_provider_windows_do_not_erase_gemini_usage(self):
        payload = _usage(self.now, gemini_5h=0.04)
        for bucket in payload["command"]["data"]["groups"][1]["buckets"]:
            bucket.pop("reset_time")
        snap = self.quota.parse_agy_usage_json(payload)
        self.assertIsNotNone(snap)
        self.assertTrue(snap.stale)
        self.assertEqual(snap.gemini_5h.remaining_fraction, 0.04)
        self.assertIsNone(snap.claude_weekly)
        self.assertFalse(self.quota.is_agy_3p_healthy(snap))
        self.assertTrue(self.quota.evaluate_gemini_quota_shift(snapshot=snap)[0])
        with (
            mock.patch.object(self.quota, "_cached", (self.quota.time.monotonic(), snap)),
            mock.patch.object(self.quota, "_start_background_refresh") as refresh,
        ):
            self.assertTrue(self.quota.get_cached_agy_quota().stale)
            self.assertIsNotNone(self.quota.get_cached_agy_quota().gemini_5h)
            refresh.assert_not_called()

    def test_reset_bucket_is_unknown_and_other_buckets_remain_usable(self) -> None:
        payload = _usage(self.now, gemini_5h=0.0)
        buckets = payload["command"]["data"]["groups"][0]["buckets"]
        buckets[1]["reset_time"] = self.now.isoformat()
        snap = self.quota.parse_agy_usage_json(json.dumps(payload))
        self.assertIsNotNone(snap)
        self.assertIsNone(snap.gemini_5h)
        self.assertTrue(self.quota.is_agy_3p_healthy(snap))
        with mock.patch.object(self.quota, "get_cached_agy_quota", return_value=snap):
            self.assertEqual(self.quota.evaluate_gemini_quota_shift(), (False, ""))

    def test_hysteresis_and_fail_open(self) -> None:
        cases = (
            (0.11, 0.20, False, True),
            (0.15, 0.20, False, False),
            (0.15, 0.20, True, True),
            (0.20, 0.08, True, False),
            (0.75, 0.049, False, True),
            (0.75, 0.079, True, True),
        )
        for short, weekly, shifted, expected in cases:
            with self.subTest(short=short, weekly=weekly, shifted=shifted):
                snap = self._snapshot(gemini_5h=short, gemini_weekly=weekly)
                with mock.patch.object(self.quota, "get_cached_agy_quota", return_value=snap):
                    should_shift, reason = self.quota.evaluate_gemini_quota_shift(currently_shifted=shifted)
                self.assertEqual(should_shift, expected)
                if should_shift:
                    self.assertTrue(reason)
        with mock.patch.object(self.quota, "get_cached_agy_quota", return_value=None):
            self.assertEqual(self.quota.evaluate_gemini_quota_shift(currently_shifted=True), (False, ""))

    def test_429_override_wins_across_refresh_until_reset(self) -> None:
        cached = self._snapshot()
        with (
            mock.patch.object(self.quota, "_cached", None),
            mock.patch.object(self.quota, "_exhausted_until", {}),
            mock.patch.object(self.quota, "_utcnow", return_value=self.now) as clock,
            mock.patch.object(self.quota, "_fetch_agy_quota", return_value=cached),
        ):
            self.quota.mark_agy_bucket_exhausted_429("3p")
            short = self.quota.get_cached_agy_quota().claude_5h
            self.assertEqual(short.remaining_fraction, 0.0)
            self.assertEqual(short.reset_time, self.now + timedelta(minutes=30))
            self.quota.refresh_agy_quota_sync()
            self.quota.mark_agy_bucket_exhausted_429("gemini")
            refreshed = self.quota.refresh_agy_quota_sync()
            self.assertEqual(refreshed.gemini_5h.remaining_fraction, 0.0)
            self.assertEqual(refreshed.gemini_5h.reset_time, cached.gemini_5h.reset_time)
            self.assertTrue(self.quota.evaluate_gemini_quota_shift()[0])
            self.assertFalse(self.quota.is_agy_3p_healthy(refreshed))
            clock.return_value = cached.gemini_5h.reset_time
            recovered = self.quota.get_cached_agy_quota()
            self.assertIsNone(recovered.gemini_5h)
            self.assertEqual(recovered.claude_5h.remaining_fraction, 0.96)

    def test_stale_return_is_nonblocking_and_only_one_refresh_starts(self) -> None:
        quota = self.quota
        snap = self._snapshot()
        with (
            mock.patch.object(quota, "_cached", (quota.time.monotonic() - quota.TTL_SEC - 1, snap)),
            mock.patch.object(quota, "_exhausted_until", {}),
            mock.patch.object(quota, "_refresh_lock", threading.Lock()),
            mock.patch.object(quota, "_fetch_agy_quota", return_value=snap),
            mock.patch.object(quota.threading, "Thread") as thread,
        ):
            self.assertTrue(quota.get_cached_agy_quota().stale)
            thread.assert_not_called()
            with mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "0"}):
                for _ in range(4):
                    self.assertTrue(quota.get_cached_agy_quota().stale)
                thread.assert_called_once()
                worker = thread.call_args.kwargs
                self.assertTrue(worker["daemon"])
                worker["target"](*worker["args"])
                self.assertFalse(quota.get_cached_agy_quota().stale)
            with mock.patch.object(quota, "_cached", (quota.time.monotonic() - quota.MAX_STALE_SEC - 1, snap)):
                self.assertEqual(quota.evaluate_gemini_quota_shift(currently_shifted=True), (False, ""))

    def test_quota_cli_uses_utf8_and_short_timeout(self) -> None:
        quota = self.quota
        raw = json.dumps(_usage(self.now))
        with (
            mock.patch.object(quota, "_find_agy_exe", return_value="agy.exe"),
            mock.patch.object(quota.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=raw)) as run,
        ):
            self.assertIsNotNone(quota._fetch_agy_quota(8.0))
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["agy.exe", "usage", "--json"])
        self.assertEqual(kwargs["timeout"], 8.0)
        self.assertEqual((kwargs["encoding"], kwargs["errors"]), ("utf-8", "replace"))
        self.assertEqual(kwargs["env"]["NO_COLOR"], "1")
        if os.name == "nt":
            self.assertTrue(kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW)

    def test_auto_route_shifts_and_preserves_explicit_or_native_media_routes(self) -> None:
        from app import router
        from app.model_sync import DEFAULT_TIERS

        snap = self._snapshot(gemini_5h=0.11)
        session = SimpleNamespace(mode="AUTO", quota_shifted=False)
        target = router.RouteDecision("agy", "Gemini 4 Neon (Medium)", "medium", "Neon·M", "fixture")
        with (
            mock.patch.object(self.quota, "get_cached_agy_quota", return_value=snap),
            mock.patch.object(router, "get_model_tiers", return_value=DEFAULT_TIERS),
            mock.patch.object(router, "_has_domestic_key", return_value=(False, "")),
            mock.patch.object(router, "resolve_configured_slot_route", return_value=target),
        ):
            kwargs = {"preclassified_slot": "research", "session": session}
            route = router.decide_route("调研文档", **kwargs)
            self.assertEqual((route.provider, route.model), ("agy", "Claude Sonnet 5.5 (Medium)"))
            self.assertIn("[额度预警前置切流]", route.reason)
            self.assertTrue(session.quota_shifted)
            media = router.decide_route("识别图表", has_attachments=True, has_image=True, **kwargs)
            self.assertEqual((media.provider, media.model), (target.provider, target.model))
            session.mode = "gemini"
            self.assertEqual(router.decide_route("调研文档", **kwargs), target)
            locked = router.decide_route("调研文档", mode="gemini", **kwargs)
            self.assertEqual(locked.provider, "agy")
            self.assertIn("gemini", locked.model.lower())
            self.assertNotIn("[额度预警前置切流]", locked.reason)

    def test_codex_takes_over_when_third_party_quota_is_low(self) -> None:
        from app import router
        from app.model_sync import DEFAULT_TIERS

        target = router.RouteDecision("agy", "Gemini 4 Neon (High)", "high", "Neon·H", "fixture")
        session = SimpleNamespace(mode="AUTO", quota_shifted=False)
        snap = self._snapshot(gemini_5h=0.11, claude_5h=0.19)
        with (
            mock.patch.object(self.quota, "get_cached_agy_quota", return_value=snap),
            mock.patch.object(router, "get_model_tiers", return_value=DEFAULT_TIERS),
            mock.patch.object(router, "_has_domestic_key", return_value=(False, "")),
            mock.patch.object(router, "resolve_configured_slot_route", return_value=target),
            mock.patch.object(router, "inspect_codex_auth_status", return_value={"logged_in": True, "models": ["gpt-6.2-astra"]}) as codex,
        ):
            kwargs = {"preclassified_slot": "workload", "session": session}
            available = router.decide_route("处理工程任务", **kwargs)
            self.assertEqual((available.provider, available.model, available.effort), ("codex", "gpt-6.2-astra", "high"))
            self.assertIn("[额度预警前置切流]", available.reason)
            codex.return_value = {"logged_in": False}
            self.assertEqual(router.decide_route("处理工程任务", **kwargs), target)

    def test_execution_marks_the_429_group_before_falling_back(self) -> None:
        from app import backends, orchestrator_execution as execution
        from app.router import RouteDecision

        fallback = RouteDecision("codex", "gpt-6.2-sol", "medium", "GPT", "fixture fallback")
        orchestrator = execution._OrchestratorExecution()
        orchestrator._lineage_seal_path = self.data_dir / "seal"
        orchestrator._emit_status = mock.Mock()
        for model, group in (("Gemini 4 Neon (High)", "gemini"), ("Claude Opus 5.5 (High)", "3p")):
            with self.subTest(model=model):
                primary = RouteDecision("agy", model, "high", "AGY", "fixture primary", (fallback,))
                get_runner = mock.Mock(side_effect=(
                    SimpleNamespace(ask=mock.AsyncMock(side_effect=self.quota.AgyQuotaExhaustedError())),
                    SimpleNamespace(ask=mock.AsyncMock(return_value="fixture reply")),
                ))
                channel = SimpleNamespace(name="desktop", orchestra_handoff=[], get_runner=get_runner)
                with (
                    mock.patch.object(orchestrator, "_build_execution_chain", return_value=(primary, fallback)),
                    mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                    mock.patch.object(backends, "_active_creator_prompt_block", return_value=""),
                    mock.patch.object(backends, "append_blackbox"),
                    mock.patch.object(execution, "mark_agy_bucket_exhausted_429") as mark,
                ):
                    reply = asyncio.run(orchestrator._execute_with_fallback(channel, "fixture", primary, [], [], [], "handoff"))
                self.assertEqual(reply, ("fixture reply", fallback))
                mark.assert_called_once_with(group)


class TestUpstreamRadar(_IsolatedTest):
    def setUp(self) -> None:
        super().setUp()
        from core import upstream_radar

        self.radar = upstream_radar
        self.actual_cli = upstream_radar._run_cli
        self.actual_http = upstream_radar._github_json
        self.clock = self.enterContext(mock.patch.object(upstream_radar, "_now", return_value=RADAR_NOW))
        self.cli = self.enterContext(mock.patch.object(upstream_radar, "_run_cli", side_effect=_agy_cli))
        self.http = self.enterContext(mock.patch.object(upstream_radar, "_github_json", return_value=(
            {"items": [], "incomplete_results": False}, {},
        )))

    def _scan(self, **kwargs):
        return self.radar.scan_upstream_radar(data_dir=self.data_dir, **kwargs)

    def _items(self):
        return self.radar.list_radar_items(data_dir=self.data_dir)

    def _state(self):
        return json.loads((self.data_dir / "logs" / "radar_state.json").read_text(encoding="utf-8"))

    def test_changelog_matches_shims_and_verifies_local_help(self) -> None:
        self.assertEqual(self._scan(include_github=False)["source_a"], "success")
        items = self._items()
        hook = next(item for item in items if "overwriteResult" in item["raw_ref"])
        self.assertEqual(hook["source_kind"], "upstream_cli")
        self.assertTrue(hook["verified_local"])
        self.assertIn("core/triage_guard.py", hook["impact_zh"])
        self.assertRegex(hook["summary_zh"], r"[\u4e00-\u9fff]")
        stream = next(item for item in items if "--stream-json" in item["raw_ref"])
        self.assertFalse(stream["verified_local"])
        self.assertFalse(any("1.5.20" in item["raw_ref"] or "\x1b" in item["raw_ref"] for item in items))
        self.assertFalse(any("usage --json" in item["raw_ref"] for item in items))
        self.assertEqual(self._state()["last_agy_version"], "1.5.23")
        self.cli.assert_any_call("agy", "--help")
        self.http.assert_not_called()

    def test_cli_strips_ansi_before_parsing_version_and_help(self) -> None:
        result = subprocess.CompletedProcess([], 0, stdout="\x1b[32magy 1.5.23\x1b[0m", stderr="")
        with (
            mock.patch.object(self.radar, "_cli_command", return_value=["agy.exe"]),
            mock.patch.object(self.radar.subprocess, "run", return_value=result) as run,
        ):
            self.assertEqual(self.actual_cli("agy", "--version"), "agy 1.5.23")
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["agy.exe", "--version"])
        self.assertEqual((kwargs["encoding"], kwargs["errors"], kwargs["timeout"]), ("utf-8", "replace", 12))
        self.assertEqual(kwargs["env"]["NO_COLOR"], "1")

    def test_github_token_is_scoped_to_exact_https_api_host(self) -> None:
        valid_url = "https://api.github.com/search/repositories"
        response = io.BytesIO(b'{"items": []}')
        response.headers = {"ETag": '"next"'}
        with (
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "fixture-scoped-token"}),
            mock.patch("app.game_guard.resolve_working_proxy_env", return_value={}),
            mock.patch.object(self.radar, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = response
            result, headers = self.actual_http(valid_url, etag='"old"')
            self.assertEqual((result, headers["ETag"]), ({"items": []}, '"next"'))
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.get_header("Authorization"), "Bearer fixture-scoped-token")
            self.assertEqual(req.get_header("If-none-match"), '"old"')
            self.assertEqual(req.get_header("User-agent"), "JarvisOS-EvolutionRadar/1.0")
            handler = opener.call_args.args[-1]
            for untrusted in ("https://api.github.com.evil.invalid", "".join(("https://api.github.com", "@evil.invalid")),
                              "https://github.com/fixtures/repo", "http://api.github.com/search/repositories"):
                with self.subTest(url=untrusted):
                    with self.assertRaises(ValueError):
                        self.actual_http(untrusted)
                    self.assertIsNone(handler.redirect_request(Request(valid_url), None, 302, "redirect", {}, untrusted))
            opener.return_value.open.assert_called_once()

    def test_failed_upstream_scan_does_not_advance_baselines(self) -> None:
        self._scan(include_github=False)
        previous = self._state()
        self.clock.return_value += timedelta(days=6)
        self.cli.side_effect = lambda tool, *args: "agy 1.5.24" if tool == "agy" and args == ("--version",) else None
        self.assertEqual(self._scan(include_github=False)["source_a"], "failed")
        self.assertEqual(self._state(), previous)

    def test_version_change_scans_before_five_day_interval(self) -> None:
        self._scan(include_github=False)
        self.clock.return_value += timedelta(days=1)
        self.cli.reset_mock()
        self.assertEqual(self._scan(include_github=False)["source_a"], "not_due")
        self.assertNotIn(mock.call("agy", "changelog"), self.cli.call_args_list)

        def upgraded(tool, *args):
            output = _agy_cli(tool, *args)
            return output.replace("1.5.23", "1.5.24") if output else None

        self.cli.side_effect = upgraded
        self.assertEqual(self._scan(include_github=False)["source_a"], "success")
        self.assertEqual(self._state()["last_agy_version"], "1.5.24")

    def test_github_filter_cap_deduplication_and_velocity_by_id(self) -> None:
        picks = [_repo(i, slug=f"document-extractor-{i}", stargazers_count=550 - i) for i in (1, 2, 3)]
        old_repo = _repo(40, slug="office-extract-old", created_at=(RADAR_NOW - timedelta(days=60)).isoformat())
        noise = [
            _repo(11, slug="awesome-docx"), _repo(12, fork=True), _repo(13, archived=True),
            _repo(14, html_url="https://github.com.invalid/fixtures/docx"), _repo(15, is_template=True),
            _repo(16, stargazers_count=119), _repo(17, license={"spdx_id": "NOASSERTION"}),
        ]
        self.http.return_value = ({"items": [*picks, picks[0], old_repo, *noise], "incomplete_results": False}, {})
        self.assertEqual(self._scan(scan_github=True)["source_b"], "success")
        state = self._state()
        self.assertEqual(set(state["repo_star_baselines"]), {"1", "2", "3", "40"})
        github = [item for item in self._items() if item["source_kind"] == "github_darkhorse"]
        self.assertEqual(len(github), 2)
        self.assertEqual(len({item["id"] for item in github}), 2)
        self.assertTrue(all(item["source_url"].startswith("https://github.com/") for item in github))

        self.clock.return_value += timedelta(days=6)
        renamed = _repo(40, slug="office-extract-renamed", created_at=old_repo["created_at"], stargazers_count=248)
        self.http.return_value = ({"items": [renamed], "incomplete_results": False}, {})
        self._scan(scan_github=True)
        self.assertEqual(self._state()["repo_star_baselines"]["40"]["full_name"], renamed["full_name"])
        self.assertEqual(self._state()["repo_star_baselines"]["40"]["stars"], 248)
        card = next(item for item in self._items() if item.get("source_url") == renamed["html_url"])
        self.assertEqual(card["star_velocity"], 8.0)

    def test_github_requires_detail_confirmation_when_search_omits_template_flag(self) -> None:
        public = _repo(52, slug="docx-extractor")
        template = _repo(53, slug="office-starter", is_template=True)
        private = _repo(54, slug="office-private", private=True)
        search_rows = [{field: value for field, value in repo.items() if field != "is_template"}
                       for repo in (public, template, private)]

        def github(url, **kwargs):
            parsed = urlsplit(url)
            if parsed.path == "/search/repositories":
                query = parse_qs(parsed.query)["q"][0]
                self.assertIn("template:false", query)
                self.assertIn("is:public", query)
                return {"items": search_rows, "incomplete_results": False}, {}
            return {f"/repos/{repo['full_name']}": repo for repo in (public, template)}.get(parsed.path, []), {}

        self.http.side_effect = github
        self.assertEqual(self._scan(scan_github=True)["source_b"], "success")
        cards = [item for item in self._items() if item["source_kind"] == "github_darkhorse"]
        self.assertEqual([card["repo_id"] for card in cards], [public["id"]])
        self.assertEqual(set(self._state()["repo_star_baselines"]), {"52"})

    def test_rate_limit_backoff_and_incomplete_search_keep_last_success(self) -> None:
        self._scan(scan_github=True)
        previous = self._state()["source_b_last_success_utc"]
        self.clock.return_value += timedelta(days=6)
        self.http.return_value = ({"items": [], "incomplete_results": True}, {})
        self.assertEqual(self._scan(scan_github=True)["source_b"], "failed")
        self.assertEqual(self._state()["source_b_last_success_utc"], previous)
        for code in (403, 429):
            with self.subTest(code=code):
                reset = int((self.clock.return_value + timedelta(seconds=100)).timestamp())
                self.http.side_effect = HTTPError(
                    "https://api.github.com/search/repositories", code, "fixture rate limit",
                    {"Retry-After": "120", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)}, None,
                )
                self._scan(scan_github=True)
                self.assertEqual(self._state()["source_b_last_success_utc"], previous)
                calls = self.http.call_count
                self.clock.return_value += timedelta(seconds=119)
                self.assertEqual(self._scan(scan_github=True)["source_b"], "backoff")
                self.assertEqual(self.http.call_count, calls)
                self.clock.return_value += timedelta(minutes=5)

    def test_inbox_snooze_expiry_and_terminal_decisions_survive_rescan(self) -> None:
        self._scan(include_github=False)
        snoozed, accepted, ignored = self._items()[:3]
        action = self.radar.decide_radar_item
        opts = {"data_dir": self.data_dir}
        hidden = action(snoozed["id"], "snooze", expected_rev=snoozed["rev"], **opts)
        self.assertEqual(hidden["status"], "snoozed")
        self.assertEqual(datetime.fromisoformat(hidden["snoozed_until"]), RADAR_NOW + timedelta(days=7))
        action(accepted["id"], "accept", expected_rev=accepted["rev"], **opts)
        action(ignored["id"], "ignore", expected_rev=ignored["rev"], **opts)
        self.clock.return_value += timedelta(days=6)
        self._scan(include_github=False)
        statuses = {item["id"]: item["status"] for item in self._items()}
        self.assertEqual(statuses[snoozed["id"]], "snoozed")
        self.assertEqual(statuses[accepted["id"]], "accepted")
        self.assertEqual(statuses[ignored["id"]], "ignored")
        self.clock.return_value += timedelta(days=1)
        restored = next(item for item in self._items() if item["id"] == snoozed["id"])
        self.assertEqual(restored["status"], "unread")
        self.assertEqual(restored["rev"], hidden["rev"] + 1)
        with self.assertRaises(self.radar.RadarConflictError):
            action(restored["id"], "accept", expected_rev=hidden["rev"], **opts)

    def test_cross_process_decisions_compare_rev_under_lock(self) -> None:
        self._scan(include_github=False)
        item = self._items()[0]
        with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context("spawn")) as pool:
            decisions = [pool.submit(_race_decision, self.data_dir, item["id"], action, item["rev"])
                         for action in ("accept", "ignore")]
            states = [future.result(timeout=15) for future in decisions]
        self.assertEqual(states.count("conflict"), 1)
        self.assertIn(next(status for status in states if status != "conflict"), ("accepted", "ignored"))
        decided = next(candidate for candidate in self._items() if candidate["id"] == item["id"])
        self.assertEqual(decided["rev"], item["rev"] + 1)

    def test_scan_and_accept_record_work_without_running_it(self) -> None:
        from scripts import notify_wechat

        today = self.data_dir / "dashboard" / "TODAY.md"
        today.parent.mkdir()
        original = "# 当前看板\r\n- [ ] 原待办\r\n".encode("utf-8")
        today.write_bytes(original)
        real_today = ROOT_DIR / "dashboard" / "TODAY.md"
        real_bytes = real_today.read_bytes() if real_today.is_file() else None
        self.http.return_value = ({"items": [_repo(77)], "incomplete_results": False}, {})
        with (
            mock.patch.object(notify_wechat, "send_wechat") as wechat,
            mock.patch.object(notify_wechat, "send_wecom_app") as wecom,
            mock.patch.object(self.radar, "get_data_dir", side_effect=AssertionError("fixture override lost")),
        ):
            result = self._scan(scan_github=True)
            self.assertEqual((result["source_a"], result["source_b"]), ("success", "success"))
            item = self._items()[0]
            with mock.patch.object(self.radar, "_run_cli", side_effect=AssertionError("decision ran a CLI")):
                decided = self.radar.decide_radar_item(item["id"], "accept", data_dir=self.data_dir)
            self.assertEqual(decided["status"], "accepted")
            wechat.assert_not_called()
            wecom.assert_not_called()
        self.assertTrue(today.read_bytes().startswith(original))
        self.assertEqual(today.read_text(encoding="utf-8").count(decided["work_order_id"]), 1)
        if real_bytes is not None:
            self.assertEqual(real_today.read_bytes(), real_bytes)

    def test_cli_no_github_lists_the_same_inbox(self) -> None:
        from jarvis_ctl import main

        stream = io.StringIO()
        with redirect_stdout(stream):
            self.assertEqual(main(["radar", "--scan", "--no-github", "--list"]), 0)
        response = json.loads(stream.getvalue())
        self.assertEqual(response["scan"]["source_b"], "disabled")
        self.assertEqual(response["items"], self._items())
        self.http.assert_not_called()


class TestRadarHttp(_IsolatedTest):
    def test_local_request_gate_decision_conflict_and_locked_auth(self) -> None:
        from core import agy_quota, upstream_radar as radar
        from scripts import cockpit_inbox_api
        from scripts.cockpit_server import COOKIE_NAME, CockpitAuthManager, CockpitHttpServer

        with mock.patch.object(radar, "_run_cli", side_effect=_agy_cli):
            radar.scan_upstream_radar(data_dir=self.data_dir, include_github=False)
        auth = CockpitAuthManager(self.data_dir / "auth.json")
        server = CockpitHttpServer(
            ("127.0.0.1", 0), auth_manager=auth, env_path=self.env_file,
            data_dir=self.data_dir, enable_auto_shutdown=False,
        )
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)

        def request(method: str, path: str, body=None, *, csrf=True, **headers):
            if csrf:
                headers["X-Cockpit-Req"] = "1"
            if body is not None:
                headers["Content-Type"] = "application/json"
            client = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                client.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
                res = client.getresponse()
                return res.status, json.loads(res.read())
            finally:
                client.close()

        inbox_path = "/api/radar/inbox"
        decide_path = "/api/radar/decide"
        quota_path = "/api/overview?quota=1"
        snap = agy_quota.parse_agy_usage_json(json.dumps(_usage(datetime.now(timezone.utc))))
        with (
            mock.patch.object(cockpit_inbox_api, "get_cached_agy_quota", return_value=snap),
            mock.patch.object(cockpit_inbox_api, "resolve_effective_slots_summary", side_effect=AssertionError("quota-only loaded settings")),
        ):
            self.assertEqual(request("GET", quota_path, csrf=False)[0], 403)
            code, overview = request("GET", quota_path)
            self.assertEqual(code, 200)
            self.assertEqual(overview["overview"], {"agy_quota": agy_quota.build_agy_quota_overview(snap)})
        self.assertEqual(request("GET", inbox_path, csrf=False)[0], 403)
        self.assertEqual(request("GET", inbox_path, Origin="https://foreign.invalid")[0], 403)
        self.assertEqual(request("GET", inbox_path, Host="foreign.invalid")[0], 403)
        status, inbox = request("GET", inbox_path)
        self.assertEqual(status, 200)
        self.assertEqual(inbox["unread_count"], len(inbox["items"]))
        item, next_item = inbox["items"][:2]
        body = {"id": item["id"], "action": "accept", "expected_rev": item["rev"]}
        self.assertEqual(request("POST", decide_path, body, csrf=False)[0], 403)
        self.assertEqual(request("POST", decide_path, dict(body, expected_rev=True))[0], 400)
        code, decided = request("POST", decide_path, body)
        self.assertEqual(code, 200)
        self.assertEqual(decided["item"]["status"], "accepted")
        self.assertEqual(request("POST", decide_path, body)[0], 409)
        self.assertEqual(request("GET", inbox_path)[1]["unread_count"], inbox["unread_count"] - 1)

        ok, sid, error = auth.setup_initial_password("fixture-radar-pass")
        self.assertTrue(ok, error)
        body = {"id": next_item["id"], "action": "ignore", "expected_rev": next_item["rev"]}
        self.assertEqual(request("POST", decide_path, body)[0], 401)
        self.assertEqual(request("POST", "/api/radar/scan", {})[0], 401)
        self.assertEqual(request("GET", inbox_path)[0], 200)
        self.assertEqual(request("POST", decide_path, body, Cookie=f"{COOKIE_NAME}={sid}")[0], 200)

        started, finish = threading.Event(), threading.Event()

        def scan(**kwargs):
            started.set()
            finish.wait(5)
            return {"source_a": "not_due", "source_b": "disabled"}

        with mock.patch.object(radar, "scan_upstream_radar", side_effect=scan) as scan_job:
            try:
                headers = {"Cookie": f"{COOKIE_NAME}={sid}"}
                scan_url = "/api/radar/scan"
                self.assertEqual(request("POST", scan_url, {"scan_github": False}, **headers)[0], 202)
                self.assertTrue(started.wait(3))
                self.assertTrue(request("GET", inbox_path)[1]["scanning"])
                self.assertEqual(request("POST", scan_url, {}, **headers)[0], 202)
                scan_job.assert_called_once_with(data_dir=self.data_dir, scan_github=False, include_github=False, force=True)
            finally:
                finish.set()

    def test_python_module_line_budgets(self) -> None:
        limits = {"scripts/cockpit_server.py": 1579, "scripts/cockpit_inbox_api.py": 1650,
                  "core/agy_quota.py": 319, "core/upstream_radar.py": 649}
        for name, limit in limits.items():
            with self.subTest(module=name):
                lines = (ROOT_DIR / name).read_text(encoding="utf-8").splitlines()
                self.assertLessEqual(len(lines), limit)


if __name__ == "__main__":
    unittest.main()
