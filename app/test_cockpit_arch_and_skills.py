#!/usr/bin/env python3
"""架构蓝图、能力矩阵与双语热切换的离线单元/集成测试（全部本地模拟，不调用任何真实模型或 CLI）。"""

from __future__ import annotations

import http.cookiejar
import json
import re
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import brain_config  # noqa: E402
from core import proc as jarvis_proc
from core import arch_graph  # noqa: E402
from core.arch_graph import (  # noqa: E402
    build_architecture_graph,
    list_skills_safe,
    probe_skill_safe,
    save_skill_config_safe,
)
from scripts import cockpit_server  # noqa: E402
from scripts.build_cockpit import build_cockpit, build_cockpit_html  # noqa: E402
from scripts.cockpit_server import CockpitAuthManager, CockpitHttpServer  # noqa: E402
from scripts.privacy_scan import run_privacy_scan  # noqa: E402

BANNED = (
    "SQLite FTS5", "SQLite", "FTS5", "WAL 无锁并发", "无锁并发", "单向控制二极管", "NEURAL CORE",
    "AST 模块", "PBKDF2", "AppContainer", "Evaluator-Optimizer", "盲审", "防幻觉", "出口 DLP",
    "API 水闸", "水闸", "冷启动预算", "/245 行", "双脑交响", "mtime", "打开全息总览.vbs", "熔断",
    "沙箱", "已全闭环上线", "创世血脉", "原初血脉", "生父", "认主",
)

_NODE_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const html = fs.readFileSync(process.argv[2], 'utf8');
const code = /<script>([\s\S]*)<\/script>/.exec(html)[1];
const store = {};
const gen = () => new Proxy(function () {}, { get: (t, k) => k === Symbol.toPrimitive ? (() => 0) : gen(), apply: () => gen(), set: () => true });
const cl = { add() {}, remove() {}, contains() { return false; }, toggle() {} };
function mk(id) {
  if (store[id]) return store[id];
  const data = { innerHTML: '', textContent: '', style: {}, dataset: {}, value: '', clientWidth: 1400, clientHeight: 800, scrollTop: 0, id };
  const noop = () => {};
  store[id] = new Proxy(function () {}, {
    get(t, k) {
      if (k in data) return data[k];
      if (k === 'classList') return cl;
      if (k === 'getContext') return () => gen();
      if (k === 'getBoundingClientRect') return () => ({ left: 0, top: 0, width: 1400, height: 800, right: 1400, bottom: 800 });
      if (['addEventListener', 'setAttribute', 'getAttribute', 'removeEventListener', 'appendChild', 'scrollIntoView', 'focus', 'select', 'remove'].includes(k)) return noop;
      if (k === 'closest') return () => null;
      if (k === 'querySelectorAll') return () => [];
      if (k === 'querySelector') return () => null;
      return undefined;
    },
    set(t, k, v) { data[k] = v; return true; }
  });
  return store[id];
}
const ctx = {
  console, Math, JSON, Promise, Set, Map, Date, Array, Object, String, Number, Boolean, RegExp, Error, parseInt, parseFloat, isNaN, encodeURIComponent,
  document: { getElementById: mk, querySelector: () => null, querySelectorAll: () => [], addEventListener() {}, documentElement: { lang: '', dataset: {} }, hidden: false, createElement: () => mk('c' + Math.random()), body: mk('body') },
  window: { addEventListener() {}, devicePixelRatio: 1, innerWidth: 1400, innerHeight: 800 },
  location: { protocol: 'file:' }, fetch: () => Promise.reject(new Error('offline')),
  requestAnimationFrame: () => 1, cancelAnimationFrame() {}, setInterval() { return 0; }, setTimeout() { return 0; }, clearTimeout() {}, clearInterval() {},
  performance: { now: () => 0 }, navigator: {}, getComputedStyle: () => ({ getPropertyValue: () => '' })
};
ctx.window.document = ctx.document;
vm.createContext(ctx);
vm.runInContext(code, ctx);
const cnt = (s, re) => (s.match(re) || []).length;
const out = {};
vm.runInContext('archGraphCur = DATA.archGraph; renderArch();', ctx);
out.cards = cnt(store.archCardsGroup.innerHTML, /class="arch-card"/g);
out.children = cnt(store.archCardsGroup.innerHTML, /class="arch-child"/g);
out.solid = cnt(store.archEdgesGroup.innerHTML, /arch-edge solid/g);
out.dashed = cnt(store.archEdgesGroup.innerHTML, /arch-edge dashed/g);
out.layers = cnt(store.archLayersGroup.innerHTML, /rx="16"/g);
vm.runInContext('archExpandAll()', ctx);
out.childrenAll = cnt(store.archCardsGroup.innerHTML, /class="arch-child"/g);
vm.runInContext('archCollapseAll()', ctx);
out.childrenNone = cnt(store.archCardsGroup.innerHTML, /class="arch-child"/g);
vm.runInContext("toggleArchCard('shell_desktop')", ctx);
out.childrenToggle = cnt(store.archCardsGroup.innerHTML, /class="arch-child"/g);
vm.runInContext('archFitView()', ctx);
vm.runInContext("CUR_LANG = 'en'; adoptLangBundle(); applyLang(); archGraphCur = DATA.archGraph; renderArch();", ctx);
out.statsEn = store.archStats.textContent;
out.skillsNode = store.nodeKitMetric.textContent;
out.litSkills = vm.runInContext("DATA.skillMatrix.filter(skill => skill.state === 'LIT').length", ctx);
out.langEn = ctx.document.documentElement.lang;
vm.runInContext("openDrawer('kit')", ctx);
out.skillCards = cnt(store.skillsDrawerBody.innerHTML, /class="sk-card/g);
console.log(JSON.stringify(out));
"""


def _flat_children(graph: dict) -> list[dict]:
    out: list[dict] = []
    for layer in graph["layers"]:
        for card in layer["cards"]:
            out.extend(card["children"])
    return out


def _child_paths(graph: dict) -> set[str]:
    return {c.get("path", "") for c in _flat_children(graph)}


class _OfflineBase(unittest.TestCase):
    """屏蔽任何真实订阅 CLI 探测。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._patches = [
            mock.patch.object(brain_config, "_find_agy_exe", return_value=None),
            mock.patch.object(brain_config, "_find_codex_cmd", return_value=None),
            mock.patch.object(
                brain_config,
                "inspect_agy_status",
                return_value={"installed": False, "logged_in": False, "tripped": False, "trip_reason": "", "models": []},
            ),
            mock.patch.object(
                brain_config,
                "inspect_codex_auth_status",
                return_value={"installed": False, "logged_in": False, "auth_mode": "", "models": []},
            ),
        ]
        for p in cls._patches:
            p.start()

    @classmethod
    def tearDownClass(cls) -> None:
        for p in cls._patches:
            p.stop()


class TestArchGraphLiveIntrospection(_OfflineBase):
    def test_real_repository_graph_in_both_languages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            env = data / "empty.env"
            env.write_text("", encoding="utf-8")
            for lang in ("zh-CN", "en"):
                with self.subTest(lang=lang):
                    graph = build_architecture_graph(lang, root_dir=ROOT_DIR, data_dir=data, env_path=env)
                    self.assertNotIn("error", graph)
                    self.assertGreaterEqual(len(graph["layers"]), 1)
                    self.assertGreaterEqual(sum(len(layer["cards"]) for layer in graph["layers"]), 1)
                    self.assertIsInstance(graph["edges"], list)

    def test_modules_capsules_and_slots_update_in_real_time(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            data = Path(td) / "data"
            for sub in ("core", "app", "scripts", "worker/pipelines"):
                (root / sub).mkdir(parents=True)
            (data / "memory" / "vault").mkdir(parents=True)
            (data / "dashboard").mkdir(parents=True)
            (data / "dashboard" / "TODAY.md").write_text("# today\n", encoding="utf-8")
            env_p = data / ".env"
            env_p.write_text("", encoding="utf-8")
            cfg_p = Path(td) / ".brain_config.json"
            kw = {"root_dir": root, "data_dir": data, "config_path": cfg_p, "env_path": env_p}

            g = build_architecture_graph("zh-CN", **kw)
            self.assertEqual(len(g["layers"]), 6)
            self.assertEqual({e["style"] for e in g["edges"]}, {"solid", "dashed"})
            ids = {c["id"] for layer in g["layers"] for c in layer["cards"]}
            for e in g["edges"]:
                self.assertIn(e["from"], ids)
                self.assertIn(e["to"], ids)

            new_files = {
                "core/custom_telemetry_probe.py": '"""Custom live probe."""\nX = 1\n',
                "app/custom_ui_helper.py": '"""UI helper."""\n',
                "scripts/custom_job.py": '"""Job script."""\n',
                "worker/custom_runner_x.py": '"""Runner."""\n',
                "worker/pipelines/p1.py": '"""Pipeline one."""\n',
            }
            for rel, body in new_files.items():
                (root / rel).write_text(body, encoding="utf-8")
            (root / "core" / "test_ignored.py").write_text('"""x"""\n', encoding="utf-8")
            g2 = build_architecture_graph("zh-CN", **kw)
            paths = _child_paths(g2)
            for rel in new_files:
                self.assertIn(rel, paths)
            self.assertNotIn("core/test_ignored.py", paths)
            probe = next(c for c in _flat_children(g2) if c.get("path") == "core/custom_telemetry_probe.py")
            self.assertIn("2", probe["badge"])
            self.assertIn("Custom live probe", probe["detail"])
            pipe = next(c for c in _flat_children(g2) if c.get("path") == "worker/pipelines/p1.py")
            self.assertEqual(pipe["kind"], "pipeline")

            for rel in new_files:
                (root / rel).unlink()
            self.assertFalse(set(new_files) & _child_paths(build_architecture_graph("zh-CN", **kw)))

            (data / "memory" / "vault" / "travel_plan.md").write_text("a\nb\nc\n", encoding="utf-8")
            g3 = build_architecture_graph("zh-CN", **kw)
            cap = next(c for c in _flat_children(g3) if c["label"] == "vault/travel_plan.md")
            self.assertEqual(cap["kind"], "capsule")
            (data / "memory" / "vault" / "travel_plan.md").unlink()
            self.assertNotIn("vault/travel_plan.md", {c["label"] for c in _flat_children(build_architecture_graph("zh-CN", **kw))})

            cfg = brain_config.get_brain_config(cfg_p)
            cfg["routing_slots"] = {
                "fast": {"primary": {"provider_id": "agy", "model": "Claude Sonnet 5.5 (High)", "effort": "high"}}
            }
            brain_config.save_brain_config(cfg, config_path=cfg_p)
            g4 = build_architecture_graph("zh-CN", **kw)
            fast = next(c for c in _flat_children(g4) if c["id"] == "slot:fast")
            self.assertIn("Claude Sonnet 5.5", fast["detail"])
            slots_card = next(c for layer in g4["layers"] for c in layer["cards"] if c["id"] == "brain_slots")
            self.assertEqual(len([c for c in slots_card["children"] if c["id"].startswith("slot:")]), 6)

            g_en = build_architecture_graph("en", **kw)
            self.assertEqual(g_en["layers"][0]["title"], "Interaction Shell")
            self.assertEqual(g_en["layers"][1]["title"], "Brain & Routing Engine")
            blob = json.dumps(g_en, ensure_ascii=False)
            for term in BANNED:
                self.assertNotIn(term, blob)


class TestSkillHelpers(_OfflineBase):
    def test_twelve_skills_save_mask_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            env_p = data / ".env"
            env_p.write_text("", encoding="utf-8")
            for lg in ("zh-CN", "en"):
                skills = list_skills_safe(lg, data_dir=data, env_path=env_p)
                self.assertEqual(len(skills), 12)
            ids = {s["id"] for s in skills}
            self.assertEqual(
                ids,
                {"core.brain", "notify.push", "mail.sentinel", "feishu.hub", "net.proxy", "brain.orchestra",
                 "memory.sync", "jarvis.worker", "cloud.relay", "wechat.duplex", "cloud.standby", "mobile.gateway"},
            )
            token = "sk-test-pushplus-token"
            res = save_skill_config_safe("notify.push", {"PUSHPLUS_TOKEN": token}, data_dir=data, env_path=env_p, lang="en")
            self.assertTrue(res["ok"])
            self.assertIn(token, env_p.read_text(encoding="utf-8"))
            listed = list_skills_safe("en", data_dir=data, env_path=env_p)
            self.assertNotIn(token, json.dumps(listed))
            push = next(s for s in listed if s["id"] == "notify.push")
            self.assertIn("****", push["fields"][0]["value"])
            self.assertEqual(push["state"], "CONFIGURED")
            # 脱敏值回写不得覆盖真实令牌
            save_skill_config_safe("notify.push", {"PUSHPLUS_TOKEN": push["fields"][0]["value"]}, data_dir=data, env_path=env_p)
            self.assertIn(token, env_p.read_text(encoding="utf-8"))
            self.assertFalse(save_skill_config_safe("no.such.skill", {}, data_dir=data, env_path=env_p)["ok"])

            probe = probe_skill_safe("cloud.standby", "en", data_dir=data, env_path=env_p)
            self.assertFalse(probe["ok"])
            self.assertEqual(probe["state"], "BLOCKED")
            mem = probe_skill_safe("memory.sync", "zh-CN", data_dir=data, env_path=env_p)
            self.assertIn("steps", mem)
            self.assertIn("latency_ms", mem)

    def test_registry_import_error_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            env_p = data / ".env"
            env_p.write_text("", encoding="utf-8")
            with mock.patch.object(arch_graph.importlib, "import_module", side_effect=ImportError("absent")):
                self.assertEqual(len(list_skills_safe("en", data_dir=data, env_path=env_p)), 12)


class TestGeneratedHtml(_OfflineBase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.out_path = build_cockpit()
        cls.disk = cls.out_path.read_text(encoding="utf-8")
        cls.zh = build_cockpit_html(live_server=True)
        cls.en = build_cockpit_html(live_server=True, lang="en")

    def _docs(self) -> tuple[tuple[str, str], ...]:
        return (("disk", self.disk), ("zh", self.zh), ("en", self.en))

    def test_blueprint_skills_lang_and_preserved_core(self) -> None:
        for label, doc in self._docs():
            for term in BANNED:
                self.assertNotIn(term, doc, f"{term!r} in {label}")
            for marker in (
                'id="archSvg"', 'id="archMask"', 'id="archInspectorBar"', 'id="archViewport"', "archExpandAll", "archCollapseAll",
                "archFitView", "reloadArchGraph", "toggleArchCard", "archArrowSolid", "archArrowDashed", "passive: false",
                'id="skillsDrawerBody"', 'id="ignitionBanner"', 'id="archLaunchBtn"', 'id="langToggleBtn"', "toggleCockpitLang",
                'onclick="openArchModal()"', "openDrawer('kit'", "/api/skills/probe", "/api/skills/save", "/api/architecture",
            ):
                self.assertIn(marker, doc, f"{marker} missing in {label}")
            self.assertIn('<canvas id="coreCanvas"></canvas>', doc)
            self.assertIn('<canvas id="linkCanvas"></canvas>', doc)
            self.assertIn('class="core-hotspot"', doc)
            self.assertIn('<aside class="drawer" id="drawer"', doc)
            for node in ("brain", "agenda", "links", "kit"):
                self.assertIn(f'data-node="{node}"', doc)
            self.assertIn('<span class="brand-title" id="brandTitle">J.A.R.V.I.S.</span>', doc)
            self.assertNotIn('id="brandTitle" title=', doc)
            self.assertIn("cursor: default; user-select: none;", doc)
            self.assertIn("brandClickTimes.length >= 7", doc)
            self.assertIn("openDevVerifyModal", doc)
            before = doc.split("<script>", 1)[0]
            self.assertNotIn("2FA", before)
            self.assertNotIn("动态口令验证器", before)
            m = re.search(r"const DATA = (\{.*?\});\s*\n", doc)
            self.assertIsNotNone(m)
            data = json.loads(m.group(1).replace("<\\/", "</"))
            self.assertEqual(len(data["skillMatrix"]), 12)
            self.assertEqual(len(data["archGraph"]["layers"]), 6)
            self.assertIn("en" if label == "en" else "zh-CN", data["uiStrings"])
            self.assertEqual(data["uiStrings"]["en"]["skills"]["verify_btn"], "⚡ Verify & Unlock")
        self.assertIn("中枢配置舱", self.zh)
        self.assertRegex(self.en, r'<html lang="en" data-theme="(?:standard|sovereign)">')
        self.assertIn("Config Center", self.en)
        self.assertIn("Architecture", self.en)

    def test_zero_private_hardcodings_in_html(self) -> None:
        for _label, doc in self._docs():
            for needle in ("Jarvis_" + "Worker", "id_" + "ed25519", "C:" + "\\Users"):
                self.assertNotIn(needle, doc)

    def test_script_syntax_and_runtime_with_stub_dom(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td) / "harness.js"
            harness.write_text(_NODE_HARNESS, encoding="utf-8")
            for label, doc in self._docs():
                m = re.search(r"<script>(.*)</script>", doc, re.DOTALL)
                self.assertIsNotNone(m)
                js_p = Path(td) / f"{label}.js"
                js_p.write_text(m.group(1), encoding="utf-8")
                proc = jarvis_proc.run([node, "--check", str(js_p)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                html_p = Path(td) / f"{label}.html"
                html_p.write_text(doc, encoding="utf-8")
                run = jarvis_proc.run([node, str(harness), str(html_p)], capture_output=True, text=True, timeout=60)
                self.assertEqual(run.returncode, 0, run.stderr)
                out = json.loads(run.stdout.strip().splitlines()[-1])
                self.assertEqual(out["layers"], 6)
                self.assertEqual(out["cards"], 13)
                self.assertGreater(out["solid"], 0)
                self.assertGreater(out["dashed"], 0)
                self.assertEqual(out["childrenNone"], 0)
                self.assertGreater(out["childrenAll"], out["children"])
                self.assertGreater(out["childrenToggle"], 0)
                self.assertEqual(out["skillCards"], 12)
                self.assertEqual(out["langEn"], "en")
                self.assertIn("layers", out["statsEn"])
                self.assertEqual(out["skillsNode"], f"{out['litSkills']}/12 on")


class TestCockpitEndpoints(_OfflineBase):
    def test_endpoints_auth_gate_and_lang(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            env_p = tdp / ".env"
            env_p.write_text("", encoding="utf-8")
            cfg_p = tdp / ".brain_config.json"
            with mock.patch.object(cockpit_server, "maybe_trigger_background_radar_check"):
                srv = CockpitHttpServer(
                    ("127.0.0.1", 0),
                    auth_manager=CockpitAuthManager(tdp / "auth.json"),
                    config_path=cfg_p,
                    env_path=env_p,
                    enable_auto_shutdown=False,
                )
            self.assertEqual(srv.effective_data_dir, tdp.resolve())
            port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))

            def req(path: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict | str]:
                r = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    method=method,
                    data=json.dumps(body).encode("utf-8") if body is not None else None,
                    headers={"X-Cockpit-Req": "1", "Content-Type": "application/json"},
                )
                try:
                    with opener.open(r, timeout=30) as resp:
                        raw = resp.read().decode("utf-8")
                        return resp.status, (json.loads(raw) if resp.headers.get_content_type() == "application/json" else raw)
                except urllib.error.HTTPError as exc:
                    return exc.code, {}

            try:
                for lg in ("zh-CN", "en"):
                    st, arch = req(f"/api/architecture?lang={lg}")
                    self.assertEqual(st, 200)
                    self.assertEqual(len(arch["graph"]["layers"]), 6)
                    self.assertTrue(arch["graph"]["edges"])
                    st, sk = req(f"/api/skills/list?lang={lg}")
                    self.assertEqual(st, 200)
                    self.assertEqual(sk["summary"]["total"], 12)
                    self.assertEqual(sk["lang"], lg)

                self.assertEqual(req("/api/skills/save", "POST", {"skill_id": "notify.push", "values": {}})[0], 401)
                self.assertEqual(req("/api/skills/probe", "POST", {"skill_id": "memory.sync"})[0], 401)
                # 缺少安全请求头必须被拒绝
                bare = urllib.request.Request(f"http://127.0.0.1:{port}/api/skills/list")
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(bare, timeout=10)
                self.assertEqual(cm.exception.code, 403)

                self.assertEqual(req("/api/auth/setup", "POST", {"password": "test-pass-1234"})[0], 200)
                token = "sk-test-pushplus-token"
                st, saved = req("/api/skills/save", "POST", {"skill_id": "notify.push", "values": {"PUSHPLUS_TOKEN": token}, "lang": "en"})
                self.assertEqual(st, 200)
                self.assertTrue(saved["ok"])
                self.assertIn(token, env_p.read_text(encoding="utf-8"))
                self.assertNotIn(token, json.dumps(saved))
                st, sk = req("/api/skills/list?lang=en")
                self.assertNotIn(token, json.dumps(sk))
                push = next(s for s in sk["skills"] if s["id"] == "notify.push")
                self.assertIn("****", push["fields"][0]["value"])
                self.assertEqual(req("/api/skills/save", "POST", {"skill_id": "nope", "values": {}})[0], 400)

                with mock.patch.object(arch_graph, "_tcp_check", return_value=(True, "reachable")):
                    st, pr = req("/api/skills/probe", "POST", {"skill_id": "notify.push", "lang": "en"})
                self.assertEqual(st, 200)
                self.assertTrue(pr["ok"])
                self.assertEqual(pr["state"], "LIT")
                self.assertTrue(pr["steps"])
                self.assertIn("latency_ms", pr)
                self.assertTrue(all({"name", "ok", "ms", "detail"} <= set(s) for s in pr["steps"]))
                self.assertEqual(len(pr["skills"]), 12)

                self.assertEqual(req("/api/i18n/lang", "POST", {"lang": "en"})[1]["lang"], "en")
                self.assertEqual(req("/api/i18n/lang")[1]["lang"], "en")
                self.assertEqual((tdp / ".jarvis_lang").read_text(encoding="utf-8").strip(), "en")
                st, page = req("/?lang=zh-CN")
                self.assertEqual(st, 200)
                self.assertIn("中枢配置舱", page)
                st, page_en = req("/?lang=en")
                self.assertRegex(page_en, r'<html lang="en" data-theme="(?:standard|sovereign)">')
                self.assertEqual(req("/api/i18n/lang", "POST", {"lang": "zh-CN"})[1]["lang"], "zh-CN")
            finally:
                srv.shutdown()
                srv.server_close()


class TestHudNotifyAndSyncGuidance(unittest.TestCase):
    def test_hud_notify_tries_set_lang_then_reload_then_lang(self) -> None:
        calls: list[tuple[str, dict]] = []

        class _Fake:
            def call(self, method: str, params: dict | None = None, *, timeout: float = 5.0):
                calls.append((method, dict(params or {})))
                if len(calls) < 3:
                    raise RuntimeError("unsupported")
                return {"ok": True}

        with mock.patch("core.ipc_bus.IpcBusClient", _Fake):
            self.assertTrue(cockpit_server.notify_hud_lang_changed("en"))
        self.assertEqual(calls[0], ("hud.set_lang", {"lang": "en"}))
        self.assertEqual(calls[1], ("hud.control", {"action": "RELOAD_LANG", "lang": "en"}))
        self.assertEqual(calls[2], ("hud.control", {"action": "LANG", "lang": "en"}))

        class _Dead:
            def call(self, *a, **k):
                raise RuntimeError("no hud")

        with mock.patch("core.ipc_bus.IpcBusClient", _Dead):
            self.assertFalse(cockpit_server.notify_hud_lang_changed("zh-CN"))

    def test_sync_without_cloud_host_gives_guidance_and_never_runs_ssh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_p = Path(td) / ".env"
            env_p.write_text("DOMESTIC_API_KEY=sk-test-domestic-key\n", encoding="utf-8")
            with mock.patch.object(cockpit_server.subprocess, "run") as run_mock, mock.patch(
                "core.settings.get_cloud_host", return_value=""
            ), mock.patch.object(cockpit_server, "get_cloud_host", return_value=""):
                zh = cockpit_server.sync_domestic_to_ecs(env_path=env_p)
                en = cockpit_server.sync_domestic_to_ecs(env_path=env_p, lang="en")
            run_mock.assert_not_called()
            self.assertFalse(zh["ok"])
            self.assertIn("能力矩阵", zh["error"])
            self.assertFalse(en["ok"])
            self.assertIn("Capability Matrix", en["error"])


class TestPrivacyCleanliness(unittest.TestCase):
    def test_touched_files_pass_strict_privacy_scan(self) -> None:
        rels = (
            "core/arch_graph.py",
            "scripts/build_cockpit.py",
            "scripts/cockpit_server.py",
            "locales/zh-CN/ui.toml",
            "locales/en/ui.toml",
            "app/test_cockpit_arch_and_skills.py",
        )
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            for rel in rels:
                dst = tmp_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT_DIR / rel, dst)
            report = run_privacy_scan(tmp_root, strict=True)
        self.assertGreaterEqual(int(report.get("scanned", report.get("scanned_files", 1)) or 1), 1)
        self.assertEqual(report.get("blocking_findings") or [], [])
        self.assertEqual(report.get("deferred_warnings") or [], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
