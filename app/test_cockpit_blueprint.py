#!/usr/bin/env python3
"""Offline live-data, localhost HTTP, and browser-script tests for the blueprint."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.test_cockpit_arch_and_skills import _NODE_HARNESS, _OfflineBase
from core import proc as jarvis_proc
from core import arch_graph
from core.arch_blueprint import get_process_arch_prefs, reset_process_arch_prefs, update_process_arch_prefs
from core.arch_graph import build_architecture_graph, list_skills_safe
from core.cron_plans import add_plan
from scripts import cockpit_server
from scripts.build_cockpit import build_cockpit_html

EMPTY_PREFS = {"tab": "overview", "scenario": "", "selected_id": "", "unplugged": []}
PART_IDS = {"core", "brain", "voice", "planner", "skills", "channels", "peers", "worker"}
DEVELOPER_IDS = {"protection", "api_tools", "relay_security"}
STRATA = ["l0", "l1", "l2a", "l2b", "l3"]
BANNED = (
    "SQL" "ite", "FT" "S5", "WAL 无锁" "并发", "无锁" "并发", "单向控制" "二极管",
    "NEURAL " "CORE", "AST " "模块", "PBK" "DF2", "App" "Container", "Evaluator-" "Optimizer",
    "盲" "审", "防" "幻觉", "出口 " "DLP", "API 水" "闸", "水" "闸", "冷启动" "预算",
    "/245" " 行", "双脑" "交响", "m" "time", "打开全息" "总览.vbs", "熔" "断", "沙" "箱",
    "已全闭环" "上线", "创世" "血脉", "原初" "血脉", "生" "父", "认" "主", "认" "父",
    "胶" "囊", "Caps" "ules", "V" "PN", "梯" "子", "翻" "墙",
)
PRIVATE = (
    ".py", "arch_card_ref", "contracts", '"tests"', "logs/blackbox", "memory_guard",
    "dashboard/TODAY.md", "memory/cron_plans.json", "memory/vault/", "行 · 上限",
    "core/isolation_guard", "X25519", "AES-GCM", "TOFU", *DEVELOPER_IDS,
)


def as_json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def html_data(html: str) -> dict:
    return json.loads(re.search(r"const DATA = (\{.*?\});\s*\n", html).group(1))


def indexed(rows: list[dict]) -> dict[str, dict]:
    return {row["id"]: row for row in rows}


class BlueprintFixture(_OfflineBase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.env = self.data / ".env"
        self.config = self.data / "brain_config.json"
        self.options = dict(data_dir=self.data, env_path=self.env, config_path=self.config)
        self.env.write_text("", encoding="utf-8")
        self.env_patch = mock.patch.dict(os.environ, {"JARVIS_TEST_MODE": "1"})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        reset_process_arch_prefs()
        self.addCleanup(reset_process_arch_prefs)

    def write_fixture(self, relative: str, content: str) -> Path:
        target = self.data / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def assert_public(self, graph: dict) -> None:
        blueprint = graph["blueprint"]
        self.assertFalse(blueprint["developer_mode"])
        self.assertNotIn("tree", blueprint)
        self.assertEqual(set(indexed(blueprint["parts"])), PART_IDS)
        self.assertEqual([row["id"] for row in blueprint["memory"]["layers"]], STRATA)
        self.assertTrue(blueprint["parts"][0]["fixed"])
        serialized = as_json(graph)
        for needle in PRIVATE:
            self.assertNotIn(needle, serialized)
        self.assertEqual(len(graph["layers"]), 6)
        self.assertEqual(sum(len(layer["cards"]) for layer in graph["layers"]), 13)
        self.assertEqual({edge["style"] for edge in graph["edges"]}, {"solid", "dashed"})


class TestArchitectureProjection(BlueprintFixture):
    def test_deployment_reuses_local_snapshot_and_separates_last_probe_from_configuration(self):
        skills = list_skills_safe("en", **self.options)
        for row in skills:
            if row["id"] == "cloud.relay":
                row.update(state="LIT", last_probe={"ok": True, "detail": "never-export-me"})
            if row["id"] == "mail.sentinel":
                row.update(state="LIT", last_probe=None)
            if row["id"] == "feishu.hub":
                row.update(state="DEGRADED", last_probe={"ok": False})
        options = dict(self.options, developer_mode=True, skills=skills,
                       local_listeners={"desktop": True, "mobile": False, "worker": False})
        with mock.patch("core.arch_blueprint._check_listener", side_effect=AssertionError("extra probe")):
            for live in (False, True):
                graph = build_architecture_graph("en", live_server=live, **options)
                snapshot = graph["blueprint"]["tree"]["deployment"]
                self.assertIs(snapshot["desktop"], True if live else None)
                self.assertIs(snapshot["mobile"], False if live else None)
                self.assertEqual(snapshot["services"]["cloud.relay"], "verified")
                self.assertEqual(snapshot["services"]["mail.sentinel"], "configured")
                self.assertEqual(snapshot["services"]["feishu.hub"], "degraded")
                self.assertNotIn("never-export-me", as_json(snapshot))

    def test_additions_and_rewiring_flow_from_executable_catalogs(self):
        from dataclasses import replace
        from app import composer_actions, tools
        from core import skill_nodes, tool_catalog

        # No page fixtures or blueprint changes. Extend only the input, tool and service registries.
        service = replace(skill_nodes.SKILL_NODES[0], id="lab.example", area="entry",
                          title=("样例服务", "Example service"), depends_on=("cloud.relay",),
                          exposed_tools=("lab_echo",))
        control = replace(composer_actions.COMPOSER_ACTIONS[0], control="example", name=("样例输入", "Example input"),
                          actions={"shape": ("图形", "Shape", "S")})
        spec = replace(tools.TOOL_SPECS["notify_wechat"], label=("回声", "Echo"))
        registry = (*skill_nodes.SKILL_NODES, service)

        def project():
            return build_architecture_graph("en", developer_mode=True, **self.options)["blueprint"]["tree"]

        with (
            mock.patch.object(skill_nodes, "SKILL_NODES", registry),
            mock.patch.object(composer_actions, "COMPOSER_ACTIONS", (*composer_actions.COMPOSER_ACTIONS, control)),
            mock.patch.object(tool_catalog, "CATALOG", {
                **tool_catalog.CATALOG, "lab_echo": tool_catalog.Binding("lab", "service"),
            }),
            mock.patch.dict(tools.TOOL_SPECS, lab_echo=spec),
        ):
            tree = project()
            self.assertEqual(tree["groups"]["lab"][0]["label"], "Echo")
            self.assertEqual(tree["controls"][-1]["actions"][0]["label"], "Shape")
            self.assertEqual(tree["services"][-1]["depends_on"], ["cloud.relay"])
            self.assertEqual(tree["services"][-1]["exposed_tools"], ["lab_echo"])
            self.assertEqual(tree["services"][-1]["area"], "entry")
            self.assertNotIn("trigger_snip", as_json(tree))
            with mock.patch.object(skill_nodes, "SKILL_NODES", (*registry[:-1],
                                   replace(service, depends_on=("core.brain",), area="brain"))):
                moved = project()["services"][-1]
                self.assertEqual((moved["area"], moved["depends_on"]), ("brain", ["core.brain"]))
        restored = project()
        self.assertNotIn("lab_echo", as_json(restored))
        self.assertNotIn("Example input", as_json(restored))

    def test_inventory_does_not_disappear_or_claim_permission_when_policy_is_unavailable(self):
        from app.tools import TOOL_SPECS
        with mock.patch("core.arch_blueprint._tool_states", side_effect=OSError("offline")):
            view = build_architecture_graph("en", developer_mode=True, **self.options)["blueprint"]["tree"]
        entries = [entry for branch in view["groups"].values() for entry in branch]
        self.assertCountEqual([item["id"] for item in entries], list(TOOL_SPECS))
        self.assertTrue(all(item["state"] == "unknown" for item in entries))

    def test_business_tree_is_derived_from_the_same_local_tool_policy(self):
        from app.tools import TOOL_SPECS
        from core.tool_catalog import CATALOG
        with mock.patch("core.skill_registry.disabled_tool_names", return_value={"memory_drawer"}):
            for lang in ("zh-CN", "en"):
                graph = build_architecture_graph(lang, developer_mode=True, **self.options)
                tree = graph["blueprint"]["tree"]
                tools = [entry for branch in tree["groups"].values() for entry in branch]
                self.assertCountEqual([entry["label"] for entry in tools],
                                      [spec.label[int(lang == "en")] for spec in TOOL_SPECS.values()])
                self.assertEqual(set(tree["groups"]), {info.domain for info in CATALOG.values()})
                self.assertEqual(sum(entry["actions"] for entry in tools),
                                 sum(len(spec.actions) for spec in TOOL_SPECS.values()))
                self.assertEqual([t["label"] for t in tools if t["state"] == "restricted"],
                                 [TOOL_SPECS["memory_drawer"].label[int(lang == "en")]])
                self.assertNotIn(".py", as_json(tree))
                self.assertNotIn(str(self.data), as_json(tree))

    def test_bilingual_overview_parts_memory_and_static_navigation(self) -> None:
        update_process_arch_prefs({"tab": "memory", "scenario": "voice", "selected_id": "l2b", "unplugged": ["brain"]})
        for language, expected in (
            ("zh-CN", ("总览", "零件拼装", "记忆分层", "收到请求", "核心管家底座", "伙伴管家传话")),
            ("en", ("Overview", "Parts", "Memory", "Receive the request", "Jarvis core", "Message a paired assistant")),
        ):
            with self.subTest(language=language):
                graph = build_architecture_graph(language, developer_mode=False, **self.options)
                self.assert_public(graph)
                b = graph["blueprint"]
                self.assertEqual(b["prefs"]["tab"], "memory")
                self.assertEqual(b["prefs"]["selected_id"], "l2b")
                self.assertRegex(b["process_boot_id"], r"^[a-f0-9]{12}$")
                self.assertEqual(len(b["overview"]["steps"]), 5)
                self.assertEqual(len({s["id"] for s in b["overview"]["scenarios"]}), 4)
                self.assertTrue(b["memory"]["intro"])
                for text in expected[3:]:
                    self.assertIn(text, as_json(b))

                html = build_cockpit_html(lang=language, theme="sovereign", live_server=False, **self.options)
                self.assertRegex(html, r'<html lang="[^"]+" data-theme="standard">')
                self.assertRegex(html, r'id="bpTabTopology"[^>]+ hidden>')
                self.assertRegex(html, r'id="bpDevBadge"[^>]+ hidden>')
                data = html_data(html)
                for key in ("overview", "parts", "memory"):
                    self.assertIn(data["uiStrings"][language]["blueprint"][key], expected[:3])
                for bundle in (data, data["altBundle"]):
                    self.assert_public(bundle["archGraph"])
                    self.assertFalse(bundle["archGraph"]["blueprint"]["process_boot_id"])
                    self.assertEqual(bundle["archGraph"]["blueprint"]["prefs"], EMPTY_PREFS)
                self.assertNotIn("modules", data)
                self.assertNotIn("memoryStats", data)

    def test_static_agenda_masks_names_from_local_privacy_rules(self) -> None:
        today = self.write_fixture("dashboard/TODAY.md", "## 待办\n- [ ] Follow up with Example Private Contact\n")
        with mock.patch("scripts.privacy_scan.load_local_rules", return_value={}):
            previous = html_data(build_cockpit_html(lang="en", **self.options))
        self.assertEqual(previous["today"]["todos"][0]["text"], "Follow up with Example Private Contact")
        with mock.patch("scripts.privacy_scan.load_local_rules", return_value={"strict_terms": ["Example Private Contact"]}):
            static = html_data(build_cockpit_html(lang="en", **self.options))
            live = html_data(build_cockpit_html(lang="en", live_server=True, theme="standard", **self.options))
        self.assertEqual(static["today"]["todos"][0]["text"], "Follow up with …")
        self.assertEqual(live["today"]["todos"][0]["text"], "Follow up with Example Private Contact")
        self.assertIn("Example Private Contact", today.read_text(encoding="utf-8"))

    def test_verified_resolver_sources_and_memory_only_in_developer_mode(self) -> None:
        today = date.today()
        topic = self.write_fixture("memory/vault/fixture.md", "one\ntwo\nthree\n")
        self.write_fixture("memory/vault/INDEX.md", "fixture\n")
        self.write_fixture("dashboard/TODAY.md", "# Current\n- [ ] One task\n")
        self.write_fixture("memory/profile.md", "First\nSecond\n")
        self.write_fixture("memory/rules.md", "One line\n")
        self.write_fixture(f"logs/{today:%Y-%m}.md", "Saved entry\n")
        day_path = f"logs/blackbox/{today.isoformat()}.md"
        self.write_fixture(day_path, "Entry\n\nSecond\nThird\n")
        add_plan("Review", "mon@08:30", "static_remind", "Review the notes", data_dir=self.data)
        with mock.patch("core.lineage.get_lineage_status", return_value={"creator_verified": False}):
            self.assert_public(build_architecture_graph("zh-CN", **self.options))
        with mock.patch("core.lineage.get_lineage_status", return_value={"creator_verified": True}):
            graph = build_architecture_graph("zh-CN", **self.options)
        b = graph["blueprint"]
        self.assertTrue(b["developer_mode"])
        self.assertEqual(set(indexed(b["parts"])), PART_IDS | DEVELOPER_IDS)
        self.assertTrue(indexed(b["parts"])["protection"]["fixed"])
        strata = b["memory"]["layers"]
        self.assertEqual([row["id"] for row in strata], STRATA)
        self.assertEqual([row["title"].split(" · ", 1)[0] for row in strata], ["L0", "L1", "L2a", "L2b", "L3"])
        files = {file["path"]: file for row in strata for file in row["files"]}
        self.assertEqual(files["dashboard/TODAY.md"]["lines"], 2)
        self.assertEqual(files[topic.relative_to(self.data).as_posix()]["lines"], 3)
        self.assertEqual(files[day_path]["lines"], 4)
        self.assertEqual(files[day_path]["limit"], 400)
        self.assertTrue(files["memory/cron_plans.json"]["exists"])
        self.assertIn("memory/context_ledger.db", files)
        self.assertIn("memory/memory_tree.db", files)
        cleanup = as_json(b["memory"]["flows"])
        for text in ("写前四问", "已完成项归档", "memory_guard.py", "dream_consolidate.py", "blackbox_trim.py"):
            self.assertIn(text, cleanup)

        card_ids = {card["id"] for layer in graph["layers"] for card in layer["cards"]}
        modules = arch_graph._discover_modules(ROOT)
        module_count = 0
        for item in [*b["parts"], *strata]:
            self.assertIn(item["arch_card_ref"], card_ids)
            self.assertTrue(item["contracts"]["inputs"])
            self.assertTrue(item["contracts"]["outputs"])
            for module in item["modules"]:
                module_count += 1
                rel = module["path"]
                self.assertEqual(module["lines"], len((ROOT / rel).read_text(encoding="utf-8").splitlines()))
                self.assertEqual(module["budget"], 1650)
                if modules[rel]["doc"]:
                    self.assertEqual(module["summary"], modules[rel]["doc"])
            for test in item["tests"]:
                self.assertTrue((ROOT / test).is_file())
        self.assertGreater(module_count, 15)

    def test_live_metrics_change_with_slots_skills_jobs_memory_and_pairing(self) -> None:
        skills = list_skills_safe("en", **self.options)
        slots = {"slots": [{"slot": "fast", "primary": {"provider_id": "agy", "model": "Gemini", "unconnected": False}}],
                 "connected_providers": ["agy"]}

        def snapshot(**options) -> dict:
            return build_architecture_graph("en", developer_mode=False, **self.options, **options)["blueprint"]

        before = snapshot(skills=skills)
        scenarios = indexed(before["overview"]["scenarios"])
        self.assertIn("six-digit", scenarios["peer"]["description"])
        self.assertNotIn("directly to the model", scenarios["voice"]["description"])
        self.write_fixture("dashboard/TODAY.md", "# Tasks\n- [ ] Open\n- [x] Done\n- [ ] Also open\n")
        self.write_fixture("memory/vault/INDEX.md", "topic\n")
        self.write_fixture("memory/vault/topic.md", "Example\n")
        add_plan("Review", "mon@08:30", "static_remind", "Review the notes", data_dir=self.data)
        self.write_fixture("memory/peers.json", as_json({"fixture-peer": {"agent_name": "Fixture assistant"}}))
        updated_skills = [{**row, "state": "LIT"} if row["id"] == "core.brain" else row for row in skills]
        after = snapshot(skills=updated_skills, slots_overview=slots)
        scenarios = indexed(after["overview"]["scenarios"])
        self.assertIn("2 open", scenarios["todo"]["description"])
        self.assertIn("1 plans", scenarios["plan"]["description"])
        self.assertIn("directly to the model", scenarios["voice"]["description"])
        self.assertNotIn("six-digit", scenarios["peer"]["description"])
        self.assertIn("1 paired", " ".join(after["overview"]["summary"]))
        self.assertEqual(indexed(after["parts"])["planner"]["status"], "lit")
        self.assertEqual(indexed(after["parts"])["brain"]["status"], "lit")
        self.assertIn("fast · Gemini", indexed(after["parts"])["brain"]["metrics"])
        self.assertEqual(indexed(after["memory"]["layers"])["l2b"]["status"], "lit")
        self.assertNotEqual(indexed(before["parts"])["skills"]["metrics"], indexed(after["parts"])["skills"]["metrics"])

    def test_warm_builds_under_300_ms(self) -> None:
        for developer in (False, True):
            with self.subTest(developer=developer):
                builders = (
                    lambda: build_architecture_graph("en", developer_mode=developer, **self.options),
                    lambda: build_cockpit_html(
                        lang="en", live_server=True, theme="sovereign" if developer else "standard", **self.options,
                    ),
                )
                for build in builders:
                    build()
                    elapsed = []
                    for _ in range(3):
                        start = time.perf_counter()
                        build()
                        elapsed.append(time.perf_counter() - start)
                    self.assertLess(max(elapsed), .300, f"Warm build latencies in seconds: {elapsed}")


class TestPrefsHTTP(BlueprintFixture):
    def test_history_round_trip_no_disk_and_reset(self) -> None:
        auth = cockpit_server.CockpitAuthManager(self.data / "auth.json")
        self.assertTrue(auth.setup_initial_password("test-pass-1234")[0])
        with mock.patch.object(cockpit_server, "maybe_trigger_background_radar_check"):
            server = cockpit_server.CockpitHttpServer(
                (socket.gethostbyname("localhost"), 0), auth_manager=auth, config_path=self.config, env_path=self.env,
                enable_auto_shutdown=False,
            )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        host, port = server.server_address
        base = f"http://{host}:{port}"
        endpoint = "/api/architecture/prefs"

        def request(path=endpoint, *, patch=None, headers=None, secured=True):
            request_headers = {"Content-Type": "application/json"}
            if secured:
                request_headers["X-Cockpit-Req"] = "1"
            request_headers.update(headers or {})
            req = urllib.request.Request(
                base + path, method="GET" if patch is None else "POST",
                headers=request_headers, data=as_json(patch).encode("utf-8") if patch is not None else None,
            )
            try:
                with opener.open(req, timeout=10) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as response:
                return response.code, json.load(response)

        self.assertEqual(request(secured=False)[0], 403)
        self.assertEqual(request(patch={"tab": "parts"}, secured=False)[0], 403)
        self.assertEqual(request(headers={"Origin": "https://outside.invalid"})[0], 403)
        self.assertEqual(request(headers={"Host": "outside.invalid"})[0], 403)
        tasks = "/api/architecture/tasks?since=sample"
        with mock.patch("scripts.cockpit_paths.read_paths", return_value={"turns": []}) as read, \
                mock.patch.object(cockpit_server, "resolve_theme", return_value="standard") as role:
            self.assertEqual(request(tasks)[0], 403)
            role.return_value = "sovereign"
            self.assertEqual(request(tasks, secured=False)[0], 403)
            self.assertEqual(request(tasks, headers={"Origin": "https://outside.invalid"})[0], 403)
            read.assert_not_called()
            self.assertEqual(request(tasks), (200, {"ok": True, "snapshot": {"turns": []}}))
            read.assert_called_once_with(server.effective_data_dir, "sample")
            role.side_effect = ["sovereign", "standard"]
            self.assertEqual(request(tasks), (403, {"ok": False}))
        status, original = request()
        self.assertEqual(status, 200)
        self.assertEqual(original["prefs"], EMPTY_PREFS)
        boot = original["process_boot_id"]
        before = {file.relative_to(self.data) for file in self.data.rglob("*")}
        patch = {"tab": "parts", "scenario": "voice", "selected_id": "brain", "unplugged": ["voice"]}
        self.assertEqual(request(patch=patch, headers={"X-Cockpit-Arch-Boot": boot})[1]["prefs"], patch)
        self.assertEqual(request()[1]["prefs"], patch)
        self.assertEqual(request(patch={"tab": "overview"}, headers={"X-Cockpit-Arch-Boot": "stale"})[0], 409)
        for invalid in (
            {"tab": "admin"}, {"tab": []}, {"scenario": "x" * 33}, {"selected_id": "x" * 65},
            {"unplugged": ["x" * 49]}, {"unplugged": ["x"] * 17}, {"unplugged": [7]}, {"unexpected": True}, [],
        ):
            self.assertEqual(request(patch=invalid)[0], 400, invalid)
        self.assertEqual(request()[1]["prefs"], patch)
        result = get_process_arch_prefs()
        result["unplugged"].clear()
        self.assertEqual(get_process_arch_prefs(), patch)
        self.assertEqual({file.relative_to(self.data) for file in self.data.rglob("*")}, before)

        with mock.patch("core.lineage.get_lineage_status", return_value={"creator_verified": False}):
            graph = request("/api/architecture?lang=en")[1]["graph"]
        self.assert_public(graph)
        self.assertEqual(graph["blueprint"]["prefs"], patch)
        self.assertEqual(graph["blueprint"]["process_boot_id"], boot)
        with mock.patch("core.lineage.get_lineage_status", return_value={"creator_verified": True}):
            developed = request("/api/architecture?lang=en")[1]["graph"]
        self.assertTrue(developed["blueprint"]["developer_mode"])
        reset_process_arch_prefs()
        self.assertEqual(request()[1], original)


_NODE_BLUEPRINT = r"""
const assert = require('node:assert/strict');
function classList() {
  const set = new Set();
  return { add: k => set.add(k), remove: k => set.delete(k), contains: k => set.has(k), toggle: (k, on) => on ? set.add(k) : set.delete(k) };
}
for (const id of ['archMask', 'bpBody', 'drawer', 'drawerMask']) mk(id).classList = classList();
const fixtures = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const session = new Map();
ctx.sessionStorage = { getItem: k => session.get(k) || null, setItem: (k, v) => session.set(k, v) };
ctx.document.documentElement.dataset.theme = 'standard';
vm.createContext(ctx);
vm.runInContext(code, ctx);
const call = source => vm.runInContext(source, ctx);
const posts = [];
const paths = [];
let graph = fixtures.public;
ctx.fetch = async (path, opts = {}) => {
  paths.push(path);
  if (path === '/api/architecture/prefs') posts.push([opts.headers['X-Cockpit-Arch-Boot'], JSON.parse(opts.body)]);
  return { ok: true, status: 200, json: async () => ({ ok: true, graph }) };
};
const click = (action, id) => call(`onBlueprintClick({target:{closest:() => ({dataset:{bpAction:${JSON.stringify(action)}, bpId:${JSON.stringify(id)}}})}})`);
const ready = () => call('blueprintWrites');
(async () => {
  await call('openArchModal()');
  assert.match(store.bpPanelOverview.innerHTML, /Hand off a to-do/);
  assert.equal(store.bpTabTopology.hidden, true);
  assert.equal(store.bpTabPaths.hidden, true);
  assert.equal(store.bpDevBadge.hidden, true);
  click('scenario', 'voice');
  assert.match(store.bpPanelOverview.innerHTML, /bp-scenario-detail/);
  assert.match(store.bpPanelOverview.innerHTML, /bp-step is-active/);
  click('step', 'recall');
  assert.equal(call('blueprintState.tab'), 'memory');
  assert.match(store.bpDrawerTitle.textContent, /Topic notes/);
  assert.doesNotMatch(store.bpDrawerContent.innerHTML, /memory\/vault|Engineering Contracts/);

  ctx.location.protocol = 'http:';
  await call('reloadArchGraph()');
  assert.equal([...session.values()][0], graph.blueprint.process_boot_id);
  call("showBlueprintTab('parts')");
  click('unplug', 'brain');
  assert.equal(store.bpSimulation.hidden, false);
  assert.match(store.bpPanelParts.innerHTML, /bp-link is-affected/);
  assert.match(store.bpPanelParts.innerHTML, /Simulated unplug/);
  assert.equal(call("simulateBlueprintUnplug(bpData().parts, ['brain', 'core']).get('planner').status"), 'dormant');
  assert.equal(call("simulateBlueprintUnplug(bpData().parts, ['brain', 'core']).has('core')"), false);
  assert.equal(call("simulateBlueprintUnplug([{id:'a', fixed:false, status:'lit', depends_on:[]},{id:'b', fixed:false, status:'lit', depends_on:['a'], fallback:{a:'reduced'}},{id:'c', fixed:false, status:'lit', depends_on:['b']}], ['a']).get('c').status"), 'dormant');
  call('restoreBlueprintParts()');
  assert.equal(store.bpSimulation.hidden, true);
  await ready();
  assert.ok(posts.some(([boot, patch]) => boot === graph.blueprint.process_boot_id && patch.unplugged?.includes('brain')));

  const n = paths.length;
  call('applySkillList(DATA.skillMatrix)');
  assert.ok(paths.slice(n).some(path => path.startsWith('/api/architecture?')));
  graph = fixtures.dev;
  const upgrade = paths.length;
  call("applyTheme('sovereign')");
  assert.ok(paths.slice(upgrade).some(path => path.startsWith('/api/architecture?')));
  await call('reloadArchGraph()');
  assert.equal(store.bpTabTopology.hidden, false);
  assert.equal(store.bpDevBadge.hidden, false);
  assert.equal(store.bpTabPaths.hidden, false);
  const oldFetch = ctx.fetch;
  let reads = 0;
  ctx.AbortController = AbortController;
  ctx.fetch = async (url, opts) => {
    if (!url.startsWith('/api/architecture/tasks?')) return oldFetch(url,opts);
    assert.equal(opts.headers['X-Cockpit-Req'], '1');
    ++reads;
    const snapshot = {boot:'dev',rev:'dev-1',turns:[{id:1,at:'10:55:00',ms:1280,channel:'desktop',
      state:'replied',dropped:0,steps:[{phase:'model',provider:'codex',ms:1200,start:0,state:'returned'},
        {phase:'tool',tool:'local_workspace',ms:80,start:1200,state:'blocked'}]}]};
    return {ok:true,status:200,json:async()=>({ok:true,snapshot})};
  };
  call("showBlueprintTab('paths')");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads,1);
  assert.match(store.bpPanelPaths.innerHTML,/Codex CLI/);
  assert.match(store.bpPanelPaths.innerHTML,/Blocked/);
  assert.match(store.bpPanelPaths.innerHTML,/1.28 s/);
  ctx.document.hidden = true;
  call("pathView.sync()");
  assert.equal(store.bpPanelPaths.innerHTML,'');
  assert.equal(reads,1);
  ctx.document.hidden = false;
  ctx.fetch = oldFetch;
  delete ctx.AbortController;
  call("showBlueprintTab('topology')");
  assert.equal(store.archViewport.hidden, false);
  assert.equal(store.bpTree.hidden, true);
  assert.match(store.dmPlot.innerHTML, /Jarvis Core/);
  assert.doesNotMatch(store.dmPlot.innerHTML, /[.]py|arch-card/);
  const beforeSimulation = call('JSON.stringify(bpData())');
  const initialMarkup = store.dmPlot.innerHTML;
  assert.equal((initialMarkup.match(/<canvas /g)||[]).length,1);
  assert.match(initialMarkup, /<svg class="dm-links"/);
  // This VM has no browser layout. Exercise the production geometry instead
  // of counting hidden button labels as visible branches.
  call(`const originalRefresh=neuralScene.refresh;
        let geometry;
        neuralScene.refresh=(state,...rest)=>{
          if(state)geometry=neuralScene.layout(state.index,state.open,false);
          return originalRefresh(state,...rest);
        };
        deploymentMap.render();`);
  const visible=key=>call(`geometry.has(${JSON.stringify(key)})`);
  const point=key=>call(`JSON.stringify(geometry.get(${JSON.stringify(key)}))`);
  assert.ok(visible('@core') && visible('@skills') && !visible('input-snap'));
  const memoryPosition=point('@memory');
  click('node', '@entry');
  assert.ok(visible('input-snap') && !visible('input-snap-attach'));
  click('node', 'input-snap');
  assert.ok(visible('input-snap-attach') && visible('input-snap') && visible('@entry') && visible('@core'));
  assert.equal(point('@memory'),memoryPosition);
  assert.equal(initialMarkup,store.dmPlot.innerHTML);
  click('node','@skills');
  assert.ok(visible('input-snap-attach') && visible('domain-channels_push'));
  click('node','@skills');
  assert.ok(visible('input-snap-attach') && !visible('domain-channels_push'));
  click('node','input-snap');
  assert.ok(visible('input-snap') && !visible('input-snap-attach'));
  click('node','input-snap');
  click('node','input-snap-attach');
  assert.match(store.archInspectorBar.innerHTML, /without sending/);
  click('node','@cloud');
  assert.match(store.archInspectorBar.innerHTML, /Accepted reminders/);
  click('shutdown', '');
  assert.match(store.archInspectorBar.innerHTML, /Requires cloud grant/);
  assert.equal(call('JSON.stringify(bpData())'), beforeSimulation);
  click('shutdown', '');
  click('node','home');
  click('node','@skills');
  click('node','tool-notify_wechat');
  assert.match(store.archInspectorBar.innerHTML, /svc-wechat.duplex/);
  click('node','svc-wechat.duplex');
  assert.match(store.archInspectorBar.innerHTML, /svc-cloud.relay/);
  assert.match(store.archInspectorBar.innerHTML, /tool-notify_wechat/);
  // A new service and tool, a changed dependency and a native action all arrive in the next snapshot.
  call(`bpData().tree.services.push({id:'new.fixture',area:'entry',label:'New fixture',description:'Test capability',depends_on:['cloud.relay'],exposed_tools:['new_tool']});
        bpData().tree.groups.future=[{id:'new_tool',label:'New tool',purpose:'Test operation',actions:2,state:'restricted'}];
        bpData().tree.controls.find(c=>c.id==='snap').actions.push({id:'shape',label:'New shape',shortcut:'S',hint:'New overlay'});
        bpData().parts.push({id:'newPart',area:'Observatory',title:'New part',description:'Changed component',depends_on:['worker']});
        renderBlueprint()`);
  click('node','@entry');
  assert.ok(visible('svc-new.fixture'));
  assert.match(store.dmPlot.innerHTML, /New fixture/);
  click('node','svc-new.fixture');
  assert.match(store.archInspectorBar.innerHTML, /svc-cloud.relay/);
  click('node','tool-new_tool');
  assert.match(store.archInspectorBar.innerHTML, /Restricted/);
  assert.match(store.archInspectorBar.innerHTML, /New fixture/);
  click('node','input-snap-shape');
  assert.ok(visible('input-snap-shape'));
  assert.match(store.dmPlot.innerHTML, /New shape/);
  click('node','home');
  assert.match(store.dmPlot.innerHTML,/Observatory/);
  click('node','@Observatory');
  assert.match(store.dmPlot.innerHTML,/New part/);
  click('node','newPart');
  assert.match(store.archInspectorBar.innerHTML, /data-bp-id="worker"/);
  call(`bpData().parts.at(-1).depends_on=['planner']; renderBlueprint()`);
  assert.doesNotMatch(store.archInspectorBar.innerHTML, /data-bp-id="worker"/);
  assert.match(store.archInspectorBar.innerHTML, /data-bp-id="planner"/);
  call(`bpData().parts.pop();bpData().tree.services.pop();delete bpData().tree.groups.future;
        bpData().tree.controls.find(c=>c.id==='snap').actions.pop();renderBlueprint()`);
  assert.equal(call('JSON.stringify(bpData())'), beforeSimulation);
  click('tree', '');
  assert.match(store.bpTree.innerHTML, /Business map/);
  assert.equal(store.archViewport.hidden, true);
  click('skill', 'bpSkill0');
  assert.match(store.bpTree.innerHTML, /aria-pressed="true"/);
  click('technical', '');
  assert.equal(store.archViewport.hidden, false);
  click('tree', '');
  assert.equal(store.bpTree.hidden, false);
  call("inspectBlueprintItem('parts', 'protection')");
  assert.match(store.bpDrawerContent.innerHTML, /Engineering Contracts/);
  assert.match(store.bpDrawerContent.innerHTML, /Current \d+ lines · Limit 1650 lines/);
  call("inspectBlueprintItem('memory', 'l1')");
  assert.match(store.bpDrawerContent.innerHTML, /dashboard\/TODAY\.md/);
  assert.match(store.bpDrawerContent.innerHTML, /data-bp-action="topology" data-bp-id="l1"/);
  click('topology', 'l1');
  assert.equal(call('blueprintState.tab'), 'topology');
  assert.match(store.archInspectorBar.innerHTML, /Memory/);
  assert.match(store.dmPlot.innerHTML, /data-bp-id="l1"/);

  graph = fixtures.public;
  call("applyTheme('standard')");
  assert.equal(store.bpTabTopology.hidden, true);
  assert.equal(store.bpDevBadge.hidden, true);
  assert.equal(store.bpTree.innerHTML, '');
  assert.equal(store.dmPlot.innerHTML, '');
  assert.equal(store.archInspectorBar.innerHTML, '');
  assert.equal(store.bpPanelPaths.innerHTML, '');
  assert.doesNotMatch(store.bpDrawerContent.textContent, /isolation_guard/);
  await call('reloadArchGraph()');

  call("showBlueprintTab('memory')");
  await ready();
  call('closeArchModal()');
  await call('openArchModal()');
  assert.equal(call('blueprintState.tab'), 'memory');
  const saved = { tab: 'memory', scenario: 'todo', selected_id: 'l2b', unplugged: [] };
  graph = { ...graph, blueprint: { ...graph.blueprint, prefs: saved } };
  call("blueprintState = { ...BLUEPRINT_DEFAULTS }; blueprintBoot = ''; blueprintSynced = false; blueprintEdited = false;");
  await call('openArchModal()');
  assert.equal(call('blueprintState.tab'), 'memory');
  assert.equal(call('blueprintState.scenario'), 'todo');
  assert.match(store.bpDrawerTitle.textContent, /Topic notes/);
  graph = fixtures.restart;
  await call('reloadArchGraph()');
  assert.equal(call('blueprintState.tab'), 'overview');
  assert.equal(call('blueprintState.selected_id'), '');
  assert.equal([...session.values()][0], graph.blueprint.process_boot_id);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


class TestBlueprintFrontend(BlueprintFixture):
    def test_node_vm_simulation_refresh_developer_jump_and_restart(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        html = build_cockpit_html(lang="en", live_server=True, theme="standard", **self.options)
        public = build_architecture_graph("en", developer_mode=False, **self.options)
        dev = build_architecture_graph("en", developer_mode=True, **self.options)
        restart = {**public, "blueprint": {**public["blueprint"], "process_boot_id": "new-process"}}
        fixtures = self.write_fixture("fixtures.json", as_json({"public": public, "dev": dev, "restart": restart}))
        page = self.write_fixture("cockpit.html", html)
        harness = self.write_fixture("view.cjs", _NODE_HARNESS.split("vm.createContext(ctx);", 1)[0] + _NODE_BLUEPRINT)
        result = jarvis_proc.run(
            [node, str(harness), str(page), str(fixtures)], capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_source_and_delivered_copy_pass_word_and_path_guards(self) -> None:
        source_files = [
            "core/arch_blueprint.py", "core/arch_graph.py", "scripts/build_cockpit.py", "scripts/cockpit_inbox_api.py",
            "locales/en/ui.toml", "locales/zh-CN/ui.toml",
            "scripts/cockpit_assets/cockpit_blueprint.css", "scripts/cockpit_assets/cockpit_blueprint.js",
            "scripts/cockpit_assets/cockpit_neural.js",
            "scripts/cockpit_assets/cockpit_deployment.js", "scripts/cockpit_assets/cockpit_deployment.css",
            "scripts/cockpit_assets/cockpit_architecture.html", "scripts/cockpit_assets/cockpit_architecture.css",
            "scripts/cockpit_assets/cockpit_architecture.js", "scripts/cockpit_assets/cockpit_stage.js",
        ]
        rendered = {}
        for lang in ("zh-CN", "en"):
            rendered[lang] = build_cockpit_html(lang=lang, **self.options)
            rendered[lang + "-developer"] = build_cockpit_html(
                lang=lang, theme="sovereign", live_server=True, **self.options,
            )
        sources = {relative: (ROOT / relative).read_text(encoding="utf-8") for relative in source_files}
        for name, contents in {**rendered, **sources}.items():
            for term in BANNED:
                # The platform's stat attribute is an identifier rather than displayed copy.
                haystack = contents.replace("st_m" "time_ns", "") if name.endswith(".py") else contents
                self.assertNotIn(term, haystack, f"{term!r} in {name}")
            for value in ("C:" + "\\Users", "Jarvis_" + "Worker", "id_" + "ed25519"):
                self.assertNotIn(value, contents, f"{value!r} in {name}")
        for html in rendered.values():
            self.assertNotRegex(html, r"/\d+ 行")
            before_script = html.split("<script>", 1)[0]
            self.assertNotIn("2FA", before_script)
            self.assertNotIn("动态口令验证器", before_script)


if __name__ == "__main__":
    unittest.main(verbosity=2)
