"""Real call envelopes with a synthetic large registry. No network or private files."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock

from app import api_tool_loop, manual_index, tools, turn_control, turn_updates, work_manual
from app.test_work_manual import _call, _definitions
from core import tool_catalog


class OwnerManual(TestCase):
    def setUp(self):
        from app.test_owner_control import Channels
        self.ctx = Channels()
        self.addCleanup(self.ctx.doCleanups)
        self.ctx.setUp()

    def test_hosted_discovery_needs_no_shell_and_cannot_authorize_actions(self):
        self.ctx.answers = [
            {"jarvis_manual": {"ids": ["group.system_worker"]}},
            {"jarvis_manual": {"ids": ["theme_customize"]}},
            "checked",
        ]
        with mock.patch.object(tools, "execute_structured_tool") as execute:
            self.assertIn("checked", self.ctx.desktop("核对一下主题配色的用法，什么也别改。"))
            execute.assert_not_called()
        self.assertIn("theme_customize", self.ctx.calls[1])
        self.assertNotIn("--accent", self.ctx.calls[1])
        self.assertIn("--accent", self.ctx.calls[2])
        self.ctx.ctx.orch.approve_native.assert_not_called()

    def test_repeated_mixed_and_unavailable_requests_stop_at_the_host(self):
        read = {"jarvis_manual": {"ids": ["group.system_worker"]}}
        for batch in ([read, read], [dict(read, jarvis_tool="butler_name")],
                      [{"jarvis_manual": {"ids": ["../private"]}}]):
            self.ctx.answers = list(batch)
            count = len(self.ctx.calls)
            with mock.patch.object(tools, "execute_structured_tool") as execute:
                reply = self.ctx.desktop("核对一下主题配色的用法。")
                execute.assert_not_called()
                self.assertNotIn("jarvis_manual", reply)
                self.assertEqual(len(self.ctx.calls) - count, len(batch))


class Scale(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.available = set(tool_catalog.CATALOG)
        self.enterContext(mock.patch.object(tools, "_api_tool_names", return_value=self.available))
        self.enterContext(mock.patch.object(tools, "_paired_peer_aliases", return_value=()))
        self.enterContext(mock.patch.object(tools, "is_skill_lit", return_value=False))
        self.enterContext(mock.patch("core.work_methods.shared_methods", return_value={}))
        self.enterContext(mock.patch.dict(tools.TOOL_SPECS))
        self.entries = {t.name: t for t in tools.ATOMIC_TOOLS}
        self.catalog = dict(tool_catalog.CATALOG)
        self.enterContext(mock.patch.object(manual_index, "CATALOG", self.catalog))
        self.enterContext(mock.patch.object(tools, "ATOMIC_TOOLS", self.entries.values()))
        for ctx, value in ((turn_control.ORIGIN, turn_control.Origin("desktop")),
                           (turn_updates.CURRENT, SimpleNamespace(accepting=True, inspecting=False, data_dir=self.base,
                                                                  prepared=SimpleNamespace(staged=())))):
            self.addCleanup(ctx.reset, ctx.set(value))

    def expand(self, count):
        for i in range(count):
            key = f"fixture_{i:05d}"
            self.available.add(key)
            self.catalog[key] = tool_catalog.Binding("desk_schedule", "local")
            self.entries[key] = replace(self.entries["todo_manage"], name=key)
            tools.TOOL_SPECS[key] = replace(tools.TOOL_SPECS["todo_manage"], label=(f"示例{i}", f"Sample{i}"))

    def test_root_size_constant_and_every_entry_reachable(self):
        def root():
            return (work_manual.cli_index("zh-CN"), work_manual.cli_index("en", project=True),
                    tools.get_api_tool_schemas("en", user_text="Hello", opened=set()))
        self.expand(100)
        before = root()
        self.assertIn("butler_name", before[0])
        self.assertIn("rename(name)", before[0])
        self.assertIn("butler_name", {v["function"]["name"] for v in before[2]})
        self.expand(10000)
        self.assertEqual(before, root())
        self.assertNotIn("fixture_", before[0])
        self.assertIn("fixture_09999", work_manual.cli_pages(["group.desk_schedule"], "zh-CN", page=1250))
        self.assertIn("fixture_09999", work_manual.cli_pages(["group.desk_schedule"], "zh-CN", query="示例9999"))
        self.assertIn("jarvis_read", work_manual.cli_pages(["fixture_09999"], "en", owner=True))
        with mock.patch.object(tools, "prefetch_for_turn", return_value=self.available):
            hints = tools.get_api_tool_schemas("en", user_text="Unfamiliar", opened=set())
            self.assertLessEqual(len(hints), manual_index.PREFETCH_LIMIT + 1)
        # Keep exceptions reviewable even if a future registration asks for direct exposure.
        self.assertLessEqual(len(tool_catalog.CLI_INLINE | tool_catalog.CLI_QUICK), 6)
        self.assertLessEqual(len(tool_catalog.OWNER_DIRECT), 9)

    def test_browse_only_then_open_then_execute(self):
        self.expand(41)
        for proto in ("gemini", "openai", "openai_responses", "anthropic"):
            calls = []
            def send(payload):
                calls.append(payload)
                responses = [
                    _call(proto, "work_manual", {"ids": ["group.desk_schedule"], "query": "Sample40"}),
                    _call(proto, "work_manual", {"ids": ["fixture_00040"]}, "two"),
                    _call(proto, "fixture_00040", {"action": "list"}, "three"),
                    "OK",
                ]
                return responses[len(calls) - 1]
            field = {"gemini": "contents", "openai_responses": "input"}.get(proto, "messages")
            with mock.patch.object(api_tool_loop, "execute_structured_tool", return_value={"ok": True}) as execute:
                reply = asyncio.run(api_tool_loop.run_api_tool_loop(
                    send, {field: []}, protocol=proto, data_dir=self.base, endpoint="offline", user_text="Hello"))
                self.assertEqual(reply, "OK")
                first, branch, opened, last = map(_definitions, calls)
                self.assertNotIn("fixture_", json.dumps(first))
                self.assertIn("fixture_00040", json.dumps(branch["work_manual"]))
                self.assertNotIn("fixture_00040", branch)
                self.assertEqual(opened.keys() - first.keys(), {"fixture_00040"})
                self.assertEqual(last, opened)
                execute.assert_called_once()

    def test_revocation_bad_pages_and_guides(self):
        self.expand(30)
        group = "group.desk_schedule"
        args = {"ids": [group]}
        _, page = work_manual.resolve_lookup(args, {group}, self.base)
        self.assertEqual(len(page["items"]), manual_index.PAGE_SIZE)
        self.assertEqual(page["next_page"], 2)
        key = next(iter(page["items"]))
        self.available.remove(key)
        self.assertFalse(work_manual.resolve_lookup({"ids": [key]}, page["items"], self.base)[1]["ok"])
        for extra in ({"page": False}, {"page": -1}, {"query": ["bad"]}, {"query": "x"*97}, {"force": True}):
            self.assertFalse(work_manual.resolve_lookup(args | extra, {group}, self.base)[1]["ok"])
        guides = {f"@method-{n}": f"description-{n}" for n in range(10000)}
        desc = work_manual.lookup_schema(self.available, "en", methods=guides)
        self.assertIn("group.methods", desc["description"])
        self.assertNotIn("description-", desc["description"])
        with mock.patch.object(work_manual, "shared_methods", return_value=guides):
            _, page = work_manual.resolve_lookup({"ids": ["group.methods"]}, {"group.methods"}, self.base, tainted=True)
            self.assertEqual(page["items"], {})
