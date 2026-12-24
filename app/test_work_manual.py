"""Offline contracts across the desktop, native CLI and HTTP work manual."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from app import api_tool_loop, config, tools, work_manual
from core import proc, skill_governance as governance, work_methods

_FULL = {"todo_manage", "memory_drawer", "timer_remind", "session_ctl", "skill_forge",
         "theme_customize", "persona_customize", "memory_recall", "local_workspace"}
_METHOD = dict(slug="lens-sorting", description="Sort interchangeable equipment for repeat inspections",
               body="Check focus on a reference card. Verify the timestamp. If missing, stop.",
               reason="Verified on two different batches of sample items.")


def _call(protocol, name, args, ident="one"):
    if protocol == "anthropic":
        return {"content": [{"type": "tool_use", "name": name, "id": ident, "input": args}]}
    if protocol == "gemini":
        return {"candidates": [{"content": {"parts": [
            {"functionCall": {"name": name, "args": args, "id": ident}},
        ]}}]}
    if protocol == "openai_responses":
        return {"output": [{"type": "function_call", "name": name, "arguments": json.dumps(args), "call_id": ident}]}
    return {"choices": [{"message": {"tool_calls": [
        {"type": "function", "id": ident, "function": {"name": name, "arguments": json.dumps(args)}},
    ]}}]}


def _definitions(payload):
    schemas = payload.get("tools") or []
    if schemas:
        schemas = schemas[0].get("functionDeclarations", schemas)
    return {d["name"]: d for d in (x.get("function", x) for x in schemas)}


class ManualTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.base), "JARVIS_BUTLER_RUNTIME_DIR": str(self.base / "runtime"),
            "JARVIS_MANAGED_TURN": "", "JARVIS_DISABLED_TOOLS": "",
        }))
        self.enterContext(patch.object(tools, "_paired_peer_aliases", return_value=()))
        self.available = self.enterContext(patch.object(tools, "_api_tool_names", return_value=_FULL.copy()))

    def run_loop(self, responses, *, protocol="openai", text="The room should feel like a rainy harbour.", **kwargs):
        requests = []
        iterator = iter(responses)

        def send(payload):
            requests.append(deepcopy(payload))
            return next(iterator)

        field = {"gemini": "contents", "openai_responses": "input"}.get(protocol, "messages")
        answer = asyncio.run(api_tool_loop.run_api_tool_loop(
            send, {field: []}, endpoint="offline-manual", protocol=protocol, data_dir=self.base, user_text=text, **kwargs,
        ))
        return answer, requests

    def test_hosted_cli_cold_start_resolves_default_and_explicit_data_roots(self):
        from app import turn_control, turn_updates
        from types import SimpleNamespace

        async def build(channel, root):
            inputs = turn_updates.TurnUpdates()
            owner = turn_control.ORIGIN.set(turn_control.Origin(channel))
            active = turn_updates.CURRENT.set(inputs)
            try:
                inputs._open(SimpleNamespace(name=channel), root, SimpleNamespace(staged=()), None)
                prompt = config.build_cold_start_prompt("Compare the two options.", include_agents=False)
                self.assertIn(str((root or self.base) / "workspace"), prompt)
                self.assertIn("jarvis_read", prompt)
            finally:
                inputs.close()
                turn_updates.CURRENT.reset(active)
                turn_control.ORIGIN.reset(owner)

        for channel in ("desktop", "mobile"):
            for root in (None, self.base / "separate"):
                with self.subTest(channel=channel, root=root):
                    asyncio.run(build(channel, root))

    def test_daily_and_project_have_one_role_and_different_memory(self):
        for name, value in {"memory/rules.md": "OWNER-BOUNDARY", "memory/profile.md": "PRIVATE-PROFILE",
                            "memory/vault/INDEX.md": "PERSONAL-INDEX", "dashboard/TODAY.md": "OFFICE-LUNCH"}.items():
            path = self.base / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(value, encoding="utf-8")
        with patch("core.agenda.cold_summary", return_value="PERSONAL-AGENDA") as agenda:
            day, context = config.build_cold_start_sections(include_agents=False)
            project, work = config.build_cold_start_sections(
                include_agents=False, project_mode=True, recent_handoff="HANDOFF", vault_cards=[("module.md", "MODULE")],
            )
        agenda.assert_called_once()
        for word in ("PERSONAL-AGENDA", "OFFICE-LUNCH", "PRIVATE-PROFILE", "PERSONAL-INDEX"):
            self.assertIn(word, context)
            self.assertNotIn(word, work)
        for word in ("MODULE", "HANDOFF", "OWNER-BOUNDARY"):
            self.assertIn(word, work)
        for prompt in (day, project):
            self.assertIn("work_manual.py", prompt)
            self.assertNotIn("skill_forge.py", prompt)
            self.assertIn("session_ctl", prompt)
        self.assertLess(len(project), len(day))

    def test_cli_read_only_bounded_live_pages(self):
        for lang in ("en", "zh-CN"):
            index = work_manual.cli_index(lang)
            self.assertIn("- theme_customize:", index)
            self.assertNotIn("theme_ctl.py", index)
            page = work_manual.cli_pages(["theme_customize"], lang)
            self.assertIn("theme_ctl.py", page)
            self.assertNotIn("skill_forge.py", page)
            self.assertNotIn("-m app.", work_manual.cli_pages(["local_workspace"], lang))
        self.available.return_value.remove("theme_customize")
        for ids in ([], ["../memory/profile.md"], ["session_ctl"], ["notify_wechat"], ["theme_customize"],
                    ["memory_recall"] * 5):
            with self.assertRaises(ValueError):
                work_manual.cli_pages(ids, "en")

    def test_cli_pages_run_from_an_unrelated_cwd_and_admin_options_are_blocked(self):
        env = {**os.environ, "PYTHONUTF8": "1", "JARVIS_MANAGED_TURN": "1"}
        env.pop("PYTHONPATH", None)

        def invoke(script, *args):
            return proc.run([sys.executable, "-B", str(script), *args], env=env, cwd=self.base,
                                  capture_output=True, encoding="utf-8", timeout=15)

        lookup = invoke(Path(work_manual.__file__), "local_workspace")
        self.assertEqual(lookup.returncode, 0, lookup.stderr)
        self.assertIn("local_workspace.py", lookup.stdout)
        forge = Path(work_manual.__file__).resolve().parents[1] / "scripts" / "skill_forge.py"
        proposal = invoke(forge, "--propose-method", _METHOD["slug"], "--desc", _METHOD["description"],
                          "--body", _METHOD["body"], "--reason", _METHOD["reason"])
        self.assertEqual(proposal.returncode, 0, proposal.stderr)
        self.assertFalse(json.loads(proposal.stdout)["active"])
        item, = governance.list_skill_proposals(data_dir=self.base)
        denied = invoke(forge, "--approve", item["id"], "--expected-sha256", item["content_sha256"])
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(governance.list_active_skills("runtime", data_dir=self.base), [])
        scout = forge.with_name("capability_scout.py")
        blocked = invoke(scout, "--task", "example", "--gap", "missing")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("本机草稿", blocked.stderr)

    def test_unfamiliar_request_opens_only_selected_definition_across_protocols(self):
        for proto in ("openai", "gemini", "anthropic", "openai_responses"):
            with self.subTest(protocol=proto), patch.object(api_tool_loop, "execute_structured_tool",
                                                           return_value={"ok": True}) as execute:
                answer, requests = self.run_loop([
                    _call(proto, "work_manual", {"ids": ["theme_customize"]}),
                    _call(proto, "theme_customize", {"action": "set", "color": "#aaaabb"}, "two"),
                    "Applied.",
                ], protocol=proto)
                self.assertEqual(answer, "Applied.")
                first, second, final = map(_definitions, requests)
                self.assertIn("work_manual", first)
                self.assertNotIn("theme_customize", first)
                self.assertEqual(set(second) - set(first), {"theme_customize"})
                self.assertNotIn("persona_customize", second)
                self.assertEqual(second, final)
                execute.assert_called_once()
                self.assertEqual(execute.call_args.args[0], "theme_customize")

    def test_chat_and_known_tool_cost_no_discovery_turn(self):
        _, requests = self.run_loop(["OK"], text="What is a prism?")
        self.assertEqual(len(requests), 1)
        self.assertIn("work_manual", _definitions(requests[0]))
        with patch.object(api_tool_loop, "execute_structured_tool", return_value={"ok": True}) as execute:
            _, requests = self.run_loop([_call("openai", "todo_manage", {"action": "list"}), "OK"], text="今天的待办")
            self.assertEqual(len(requests), 2)
            execute.assert_called_once()
            self.assertNotIn("theme_customize", _definitions(requests[1]))

    def test_mixed_lookup_never_dispatches_writes(self):
        message = _call("openai", "work_manual", {"ids": ["theme_customize"]})
        second = _call("openai", "todo_manage", {"action": "add", "content": "sample"}, "two")
        message["choices"][0]["message"]["tool_calls"].extend(second["choices"][0]["message"]["tool_calls"])
        with patch.object(api_tool_loop, "execute_structured_tool") as execute:
            _, requests = self.run_loop([message])
            self.assertEqual(len(requests), 1)
            execute.assert_not_called()

    def test_bad_pages_do_not_count_as_actions_or_trigger_infinite_retries(self):
        for value in (None, {}, {"ids": ["x"]}, {"ids": [["theme_customize"]]},
                      {"ids": ["theme_customize"] * 5}, {"ids": ["theme_customize"], "force": True}):
            opened, result = work_manual.resolve_lookup(value, {"theme_customize"}, self.base)
            self.assertEqual(opened, set())
            self.assertFalse(result["ok"])
        self.available.return_value.remove("theme_customize")
        self.assertFalse(work_manual.resolve_lookup({"ids": ["theme_customize"]}, {"theme_customize"}, self.base)[1]["ok"])
        repeat = _call("openai", "work_manual", {"ids": ["unknown"]})
        with patch.object(api_tool_loop, "execute_structured_tool") as execute:
            _, requests = self.run_loop([repeat] * 6)
            self.assertEqual(len(requests), 3)
            answer, _ = self.run_loop([_call("openai", "work_manual", {"ids": ["memory_recall"]}), "已添加待办"])
            self.assertNotIn("已添加", answer)
            execute.assert_not_called()

    def test_method_proposal_does_not_self_approve_or_expose_private_material(self):
        args = dict(action="propose", **_METHOD)
        self.assertFalse(tools.execute_structured_tool("skill_forge", args, data_dir=self.base, tainted=True)["ok"])
        for override in (dict(action="approve"), dict(scope="workshop"), dict(body="---\nprotected: true\n---"),
                         dict(reason=""), dict(body="password=synthetic"), dict(slug="../bad")):
            result = tools.execute_structured_tool("skill_forge", {**args, **override}, data_dir=self.base)
            self.assertNotEqual(result.get("status"), "confirmation_required")
        self.assertEqual(governance.list_skill_proposals(data_dir=self.base), [])
        for _ in range(2):
            answer, requests = self.run_loop([_call("openai", "skill_forge", args)], text="保存这套工作流")
            self.assertEqual(len(requests), 1)
            self.assertTrue("审核" in answer or "review" in answer)
        item, = governance.list_skill_proposals(data_dir=self.base)
        self.assertEqual(item["status"], "pending")
        self.assertFalse(work_methods.shared_methods(self.base))
        governance.decide_skill_proposal(item["id"], "approve", data_dir=self.base, expected_sha256=item["content_sha256"])
        self.assertFalse(work_methods.shared_methods(self.base))
        self.assertNotIn(_METHOD["slug"], json.dumps(tools.get_api_tool_schemas(user_text="hello", data_dir=self.base)))

    def test_explicit_sharing_pins_bytes_rechecks_scope_and_revokes(self):
        item = work_methods.propose_method(**_METHOD, data_dir=self.base)
        key = "@" + _METHOD["slug"]
        options = dict(data_dir=self.base, expected_sha256=item["content_sha256"])
        governance.decide_skill_proposal(item["id"], "approve", share_with_api=True, **options)
        with patch.object(governance, "read_json", wraps=governance.read_json) as read:
            for _ in range(2):
                self.assertEqual(work_methods.shared_methods(self.base), {key: _METHOD["description"]})
            self.assertEqual(read.call_count, 1)
        lookup = _call("openai", "work_manual", {"ids": [key]})
        _, requests = self.run_loop([lookup, "OK"])
        self.assertIn(key, json.dumps(requests[0]))
        self.assertNotIn(_METHOD["body"], json.dumps(requests[0]))
        self.assertIn(_METHOD["body"], json.dumps(requests[1]))
        self.assertNotIn(_METHOD["reason"], json.dumps(requests))
        _, restricted = self.run_loop(["OK"], tainted=True)
        self.assertNotIn(key, json.dumps(restricted[0]))
        path = governance.skill_target(governance.skill_roots("runtime", self.base)[0], item["slug"])
        old = path.read_bytes()
        path.write_bytes(old + b"new")
        self.assertFalse(work_methods.shared_methods(self.base))
        path.write_bytes(old)
        governance.decide_skill_proposal(item["id"], "revoke_api", **options)
        self.assertFalse(work_methods.shared_methods(self.base))
        self.assertTrue(path.exists())
        self.assertFalse(work_manual.resolve_lookup({"ids": [key]}, {key}, self.base)[1]["ok"])

    def test_desktop_explanations_keep_discovery_available(self):
        from app import desktop_actions
        self.available.return_value.add("notify_wechat")
        token = desktop_actions.CURRENT.set(desktop_actions.DesktopTurn(self.base, supervised=True))
        try:
            _, requests = self.run_loop(["OK"], text="What is a prism?")
            self.assertIn("work_manual", _definitions(requests[0]))
            _, requests = self.run_loop(["OK"], text="Make this reach my phone.")
            self.assertIn("notify_wechat", _definitions(requests[0]))
        finally:
            desktop_actions.CURRENT.reset(token)

    def test_implicit_and_explicit_instance_roots_agree_outside_engine(self):
        with patch.dict(os.environ, {"JARVIS_BUTLER_RUNTIME_DIR": ""}):
            self.assertEqual(governance.skill_roots("runtime"), governance.skill_roots("runtime", self.base))
            self.assertEqual(governance.ensure_butler_runtime_isolated(), self.base / "butler_runtime")


if __name__ == "__main__":
    unittest.main()
