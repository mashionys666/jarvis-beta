"""Offline acceptance tests for installed capabilities. No live account required."""
from __future__ import annotations

from graphlib import TopologicalSorter
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from app import desktop_actions, tools, wechat_output, work_manual
from core import tool_catalog as catalog
from core.skill_nodes import SKILL_NODES
from core.tool_tree import prefetch_for_turn


class ContractTests(unittest.TestCase):
    def test_all_owner_queries_work_in_both_request_forms_without_expanding_access(self):
        from app import owner_skills, turn_control
        origin = turn_control.ORIGIN.set(turn_control.Origin("desktop"))
        self.addCleanup(turn_control.ORIGIN.reset, origin)
        with patch.object(tools, "_api_tool_names", return_value=set(tools.TOOL_SPECS)):
            for name, spec in tools.TOOL_SPECS.items():
                for action, op in spec.actions.items():
                    with self.subTest(tool=name, action=action):
                        if op.effect != "read":
                            self.assertNotIn(action, owner_skills.READS.get(name, ()))
                            continue
                        args = dict(action=action, **{field: "example" for field in op.required})
                        forms = (dict(jarvis_read=[dict(tool=name, **args)]),
                                 dict(jarvis_tool=name, arguments=args))
                        for form in forms:
                            if op.owner == "query":
                                self.assertEqual(owner_skills.parse(json.dumps(form), None), ([(name, args)], None))
                            else:
                                with self.assertRaises(ValueError):
                                    owner_skills.parse(json.dumps(form), None)

    def test_native_activity_cannot_silently_grant_any_registered_write(self):
        from app import owner_skills, turn_control, turn_updates
        origin = turn_control.ORIGIN.set(turn_control.Origin("desktop"))
        self.addCleanup(turn_control.ORIGIN.reset, origin)
        turn = turn_updates.TurnUpdates()
        turn.prepared = SimpleNamespace(staged=())
        turn.native_activity = True
        # Even a clean second inference does not erase earlier activity.
        for turn.routing_only in (False, True):
            for name, spec in tools.TOOL_SPECS.items():
                for action, op in spec.actions.items():
                    with self.subTest(tool=name, action=action):
                        proposal = name, dict(action=action)
                        gated = tools.prepares_pc_review(name, action) or tools.requires_approval(name, action, {})
                        self.assertEqual(owner_skills.can_submit(turn, proposal, 0), gated)
                        self.assertFalse(owner_skills.can_submit(turn, proposal, 1))
                        turn.prepared.staged = ("untrusted",)
                        self.assertFalse(owner_skills.can_submit(turn, proposal, 0))
                        turn.prepared.staged = ()
        for cloud in (True, False):
            proposal = "timer_remind", dict(action="add", content="test", at="+15m", cloud=cloud)
            self.assertEqual(owner_skills.can_submit(turn, proposal, 0), cloud)
            proposal[1]["confirmation_code"] = "A123"
            self.assertFalse(owner_skills.can_submit(turn, proposal, 0))

    def test_registry_matches_executables_and_manual(self):
        keys = set(catalog.CATALOG)
        self.assertEqual(keys, set(tools.TOOL_SPECS))
        self.assertEqual(keys, set(tools.PURPOSE_EN))
        self.assertCountEqual(keys, [t.name for t in tools.ATOMIC_TOOLS])
        self.assertNotIn(work_manual.LOOKUP, keys)
        root = Path(__file__).resolve().parents[1]
        for cli in tools.ATOMIC_TOOLS:
            with self.subTest(tool=cli.name):
                spec = tools.TOOL_SPECS[cli.name]
                binding = catalog.CATALOG[cli.name]
                self.assertIn(binding.source, {"local", "service", "primary", "paired", "brain"})
                self.assertIn(binding.cli, {"inline", "quick", "page"})
                self.assertTrue(binding.domain)
                self.assertTrue(cli.name.isidentifier() and cli.name.isascii())
                self.assertEqual(cli.tier, spec.tier)
                self.assertEqual((len(spec.label), len(spec.description)), (2, 2))
                for text in (*spec.label, *spec.description, cli.purpose, tools.PURPOSE_EN[cli.name]):
                    self.assertTrue(text.strip())
                file = (root / spec.file).resolve()
                self.assertIn(file.relative_to(root).parts[0], {"core", "scripts", "app"})
                self.assertTrue(file.is_file() and file.suffix == ".py")
                module = spec.file.removesuffix(".py").replace("/", ".")
                self.assertTrue(spec.file in cli.command or f"-m {module}" in cli.command)

    def test_service_graph_is_acyclic_and_only_grants_registered_peripherals(self):
        graph = {node.id: node.depends_on for node in SKILL_NODES}
        self.assertEqual(len(graph), len(SKILL_NODES))
        self.assertEqual(set(TopologicalSorter(graph).static_order()), set(graph))
        self.assertEqual({name for node in SKILL_NODES for name in node.exposed_tools},
                         catalog.PERIPHERAL_TOOLS)
        self.assertFalse(catalog.BASE_LOCAL_TOOLS & catalog.PERIPHERAL_TOOLS)
        self.assertLessEqual(catalog.API_STARTERS, catalog.BASE_LOCAL_TOOLS)
        self.assertLessEqual(catalog.CLI_QUICK, catalog.BASE_LOCAL_TOOLS)

    def test_every_advertised_operation_round_trips_through_validation(self):
        examples = {"schedule": "daily@08:00", "date": "2026-06-15", "period": "2026-06", "code": "ABCD"}
        for name, spec in tools.TOOL_SPECS.items():
            used = set()
            self.assertTrue(spec.actions)
            for action, op in spec.actions.items():
                with self.subTest(tool=name, action=action):
                    self.assertIsInstance(op, tools.Action)
                    fields = op.required + op.optional
                    self.assertEqual(len(fields), len(set(fields)))
                    self.assertLessEqual(set(fields), spec.fields.keys())
                    used.update(fields)
                    args = {"action": action.replace("-", "_") if name == "pc_control" else action}
                    for key in op.required:
                        field = spec.fields[key]
                        args[key] = (field["enum"][0] if "enum" in field
                                     else field.get("minimum", examples.get(key, "demo")))
                    self.assertEqual(tools._call_arguments(name, args)[0], action)
                    with self.assertRaises(ValueError):
                        tools._call_arguments(name, dict(args, unregistered_field="bad"))
                    for required in op.required:
                        with self.assertRaises(ValueError):
                            tools._call_arguments(name, {k: v for k, v in args.items() if k != required})
            self.assertEqual(used, set(spec.fields))
            self.assertNotIn("action", used)
            with self.assertRaises(ValueError):
                tools._call_arguments(name, {"action": "not-registered"})
        for name, action in tools._DEFAULT_ACTIONS.items():
            self.assertIn(action, tools.TOOL_SPECS[name].actions)
        for pair, mapping in tools._FIELD_ALIASES.items():
            op = tools.TOOL_SPECS[pair[0]].actions[pair[1]]
            self.assertLessEqual(set(mapping.values()), set(op.required + op.optional))
        for name, action in tools._TRUSTED_READ_ACTIONS:
            self.assertEqual(tools.TOOL_SPECS[name].actions[action].effect, "read")

    def test_undeclared_access_and_missing_handlers_fail_closed(self):
        for bad in (("", ()), ("write", ("confirmation_code",)), ("confirm", ())):
            with self.assertRaises(ValueError):
                tools.Action(bad[0], optional=bad[1])
        with self.assertRaises(ValueError):
            tools.Action("write", ("confirmation_code",))
        with self.assertRaises(ValueError):
            tools._tool_argv("unknown", "send-text", {"text": "test"}, Path.cwd(), {})
        self.assertFalse(tools.is_read_action("unknown", "list", {}))
        self.assertTrue(tools.is_read_action("pc_control", "proxy", {"value": "status"}))
        self.assertFalse(tools.is_read_action("pc_control", "proxy", {"value": "on"}))
        for name in ("feishu_doc", "feishu_send_or_drive"):
            for action, op in tools.TOOL_SPECS[name].actions.items():
                if action != "doc-read":
                    self.assertEqual(op.effect, "confirm")

    def test_peer_receipt_must_correspond_to_the_requested_operation(self):
        markers = {"stage": '[PEER_SEND:{"target":"demo","text":"sample"}]',
                   "confirm": "[PEER_CONFIRM]", "cancel": "[PEER_CANCEL]"}
        for action in markers:
            for reported, marker in markers.items():
                proc = SimpleNamespace(stdout=marker, stderr="", returncode=0)
                result = tools._process_output("peer_send", action, proc, False)
                expected = "confirmation_required" if action == reported else "error"
                self.assertEqual(result["status"], expected)
                self.assertFalse(result["ok"])

    def test_inventory_and_runtime_apply_the_same_disable_list(self):
        from core.arch_blueprint import _api_tool_stats, _tool_states
        from core.skill_registry import disabled_tool_names

        with (tempfile.TemporaryDirectory() as tmp,
              patch("core.skill_registry.get_setting", return_value=" PEER_SEND, worker_ctl, unknown ")):
            base = Path(tmp)
            skills = {"core.brain": {"state": "LIT"}, "jarvis.worker": {"state": "DEGRADED"}}
            states = _tool_states(base, base / ".env", skills, 1, False, True)
            stats = _api_tool_stats(states)
            self.assertEqual(states["peer_send"], "restricted")
            self.assertEqual(states["peer_ping"], "enabled")
            with (patch.object(tools, "list_peers", return_value=[{}]),
                  patch.object(tools, "get_exposed_tool_names", return_value=set()),
                  patch.object(tools, "is_skill_lit", return_value=True),
                  patch.object(tools, "get_relay_settings", return_value=("https://relay.invalid", False))):
                names = tools._api_tool_names(base)
            self.assertEqual(disabled_tool_names(base), {"peer_send", "worker_ctl", "unknown"})
            self.assertEqual(stats, (len(catalog.CATALOG), len(names), 2))
            self.assertEqual(names - catalog.BASE_LOCAL_TOOLS, {"peer_ping", "plan_schedule", "cloud_standby_ctl"})


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(tools, "get_data_dir", return_value=self.base))
        self.enterContext(patch.object(tools, "get_exposed_tool_names", return_value=set()))
        self.enterContext(patch.object(tools, "is_skill_lit", return_value=False))
        self.enterContext(patch.object(tools, "_paired_peer_aliases", return_value=()))
        self.peers = self.enterContext(patch.object(tools, "list_peers", return_value=[]))
        self.route = self.enterContext(patch.object(tools, "get_relay_settings", return_value=("", False)))
        self.disabled = self.enterContext(patch.object(tools, "_disabled_tools", return_value=set()))

    def test_sources_do_not_grant_each_other(self):
        base = catalog.BASE_LOCAL_TOOLS
        self.assertEqual(tools._api_tool_names(), base)
        self.route.return_value = ("", True)
        self.assertEqual(tools._api_tool_names(), base)
        self.peers.return_value = [{}]
        self.assertEqual(tools._api_tool_names() - base, {"peer_send", "peer_ping"})
        self.route.return_value = ("https://relay.invalid", True)
        self.assertEqual(tools._api_tool_names() - base, {"peer_send", "peer_ping", "notify_wechat"})
        self.assertFalse(tools.build_unlit_skill_hint("发我微信", "zh-CN"))
        self.route.return_value = ("https://relay.invalid", False)
        self.assertEqual(tools._api_tool_names() - base, {"peer_send", "peer_ping", "cloud_standby_ctl"})
        self.assertEqual(tools._api_tool_names(base_only=True), base)
        self.assertEqual(catalog.available_tools({"unknown", "peer_send"}, brain=True, paired=False,
                                                primary=False, owner_route=False), base | {"plan_schedule"})

    def test_screenshot_and_delivery_are_separate(self):
        self.assertEqual(tools._pc_argv("screen", {}, self.base), ["screen"])
        with self.assertRaises(ValueError):
            tools._call_arguments("pc_control", {"action": "screen", "send_wechat": True})
        for lang in ("zh-CN", "en"):
            page = work_manual.cli_pages(["pc_control"], lang)
            self.assertNotIn("screen --send-wechat", page)

    def test_native_protocols_preserve_the_same_actions_and_only_expand_on_demand(self):
        with patch.object(tools, "_api_tool_names", return_value=set(catalog.CATALOG)):
            for protocol in ("openai", "openai_responses", "gemini", "anthropic"):
                with self.subTest(protocol=protocol):
                    all_tools = tools.get_api_tool_schemas("en", format=protocol)
                    self.assertEqual(len(all_tools), len(catalog.CATALOG))
                    for schema in all_tools:
                        entry = schema.get("function", schema)
                        name = entry["name"]
                        params = entry.get("parameters", entry.get("input_schema"))
                        actions = params["properties"]["action"]["enum"]
                        expected = [k.replace("-", "_") if name == "pc_control" else k
                                    for k in tools.TOOL_SPECS[name].actions]
                        self.assertCountEqual(actions, expected)
                    turn = tools.get_api_tool_schemas("en", format=protocol, user_text="Something unfamiliar",
                                                      opened=set(), allow_guides=False)
                    names = {s.get("function", s)["name"] for s in turn}
                    self.assertEqual(names, catalog.API_STARTERS | {work_manual.LOOKUP})

    def test_primary_discovery_needs_supervision_and_pin_but_never_creates_identity(self):
        self.route.return_value = ("https://relay.invalid", False)
        turn = SimpleNamespace(supervised=True, approve=lambda _: False)
        token = desktop_actions.CURRENT.set(turn)
        self.addCleanup(desktop_actions.CURRENT.reset, token)
        with (patch("app.config.load_dotenv"), patch("app.owner_wechat._is_primary_route", return_value=True),
              patch("core.identity.ensure_agent_identity") as create, patch("core.secure_relay.pinned_key") as pin):
            pin.return_value = None
            self.assertNotIn("notify_wechat", tools._api_tool_names())
            pin.return_value = "fixture"
            self.assertIn("notify_wechat", tools._api_tool_names())
            self.assertFalse(tools.build_unlit_skill_hint("WeChat", "en"))
            turn.approve = None
            self.assertNotIn("notify_wechat", tools._api_tool_names())
            create.assert_not_called()

    def test_wechat_reply_does_not_request_credentials_or_offer_second_send(self):
        token = wechat_output.CURRENT.set(object())
        self.addCleanup(wechat_output.CURRENT.reset, token)
        self.assertFalse(tools.build_unlit_skill_hint("微信", "zh-CN"))
        self.route.return_value = ("https://relay.invalid", True)
        self.assertNotIn("notify_wechat", tools._api_tool_names())
        self.assertNotIn("notify_wechat", work_manual.cli_index("en"))

    def test_competing_recipients_are_candidates_not_an_address_decision(self):
        self.peers.return_value = [{}]
        self.route.return_value = ("https://relay.invalid", True)
        for language, text in (("zh-CN", "给我微信发个消息"), ("en", "Send the file to WeChat or a paired assistant")):
            schemas = tools.get_api_tool_schemas(language, format="gemini", user_text=text, allow_guides=False)
            self.assertLessEqual({"notify_wechat", "peer_send"}, {s["name"] for s in schemas})
        self.assertIsNone(prefetch_for_turn("画个图"))
        self.assertEqual(prefetch_for_turn("What is a prism?"), set())

    def test_revocation_after_discovery_blocks_every_path(self):
        self.route.return_value = ("https://relay.invalid", True)
        before = tools._api_tool_names()
        self.assertIn("notify_wechat", before)
        self.disabled.return_value = {"notify_wechat"}
        self.assertNotIn("notify_wechat", work_manual.cli_index("en"))
        self.assertFalse(work_manual.resolve_lookup({"ids": ["notify_wechat"]}, before, self.base)[1]["ok"])
        schemas = tools.get_api_tool_schemas("en", format="gemini", user_text="WeChat", opened=before,
                                             allow_guides=False)
        self.assertNotIn("notify_wechat", {s["name"] for s in schemas})
        with patch.object(tools.jarvis_proc, "run") as launch:
            result = tools.execute_structured_tool("notify_wechat", {"title": "", "body": "fixture"})
            self.assertEqual(result["status"], "blocked")
            launch.assert_not_called()
