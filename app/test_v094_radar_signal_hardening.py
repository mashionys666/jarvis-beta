"""Regression suite for v0.9.4 Evolution Radar strict signal hardening."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from core import radar_filter, upstream_radar

REAL_TEN_FALSE_POSITIVES = (
    "Added multimodal audio, video, and PDF prompt support in `agy acp`, advertising `promptCapabilities.audio` in `initialize`.",
    "Fixed `PreToolUse` hooks in `hooks.json` returning `ask`, `force_ask`, `deny_unless_prior_grant`, or `deny` being silently allowed.",
    "Fixed potential crashes in `/usage` and `agy usage` when a quota bucket has no reset timestamp or no account client is configured.",
    "Fixed `agy acp` persisting client-provided MCP server environment variables, HTTP headers, and tokens into saved conversations.",
    "Changed client-configured MCP servers in `agy acp` to load tools lazily through `call_mcp_tool` by default.",
    "Changed `Permission Preset` on the `Remote Agent` tab of `/config` in `--remote-agent` sessions to consolidate options.",
    "Added `autoReview` metadata in `agy acp` (advertised via `agentCapabilities._meta.antigravity.autoReview` in `initialize`).",
    "Fixed an in-flight background permissions fetch overwriting newly saved global permission rules in `--remote-agent` sessions.",
    "Improved multimodal requests on consumer and Vertex AI pay-as-you-go accounts by including video, audio, spreadsheet, Office document, and tool-response media processing and resolution metadata that external builds previously dropped.",
    'Fixed Remote Control sending repeated or spurious `"Agent finished"` push notifications when a conversation ends in an error (such as quota exhaustion).',
)


class RadarSignalHardeningTests(unittest.TestCase):
    def test_all_ten_real_world_false_positives_are_rejected(self) -> None:
        for line in REAL_TEN_FALSE_POSITIVES:
            with self.subTest(line=line[:64]):
                self.assertFalse(
                    radar_filter.passes_signal_gate(
                        line,
                        ["multimodal requests", "Office document", "spreadsheet", "quota", "permission rules"],
                        help_text="Commands:\n  usage\nOptions:\n  --model\n",
                        verified_local_token=False,
                    ),
                    msg=f"Expected false positive to be blocked: {line}",
                )

    def test_pending_cards_purges_existing_unread_false_positives_but_keeps_real_upgrades(self) -> None:
        now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            logs = Path(tmp)
            cards = [
                {
                    "id": f"noise-{idx}",
                    "source_kind": "upstream_cli",
                    "shim_id": "headless_exec_protocol",
                    "status": "unread",
                    "verified_local": True,
                    "raw_snippet": raw,
                    "raw_ref": f"agy 1.5.27 · {raw}",
                }
                for idx, raw in enumerate(REAL_TEN_FALSE_POSITIVES)
            ]
            real_card = {
                "id": "real-stream-json-flag",
                "source_kind": "upstream_cli",
                "shim_id": "headless_exec_protocol",
                "status": "unread",
                "verified_local": True,
                "raw_snippet": "Added `--session-ttl` flag to `stream-json` headless conversations for deterministic server disconnect.",
                "raw_ref": "agy 1.5.29 · Added `--session-ttl` flag to `stream-json` headless conversations for deterministic server disconnect.",
            }
            kept = radar_filter.pending_cards([*cards, real_card], logs, now)
            self.assertEqual([c["id"] for c in kept], ["real-stream-json-flag"])

    def test_genuine_breaking_or_new_flag_signals_pass(self) -> None:
        genuine = (
            "Added `--disconnect-on-eof` flag to `--input-format stream-json` headless runs.",
            "Breaking: removed legacy `--print-timeout` option from headless CLI invocations.",
            "Security: fix sandbox escape and support `--strict-sandbox` flag in `codex exec`.",
        )
        for line in genuine:
            with self.subTest(line=line[:60]):
                self.assertTrue(radar_filter.passes_signal_gate(line, ["stream-json", "sandbox"]))

    def test_upstream_radar_line_ceiling_untouched(self) -> None:
        lines = len(Path(upstream_radar.__file__).read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(lines, 649)


if __name__ == "__main__":
    unittest.main()
