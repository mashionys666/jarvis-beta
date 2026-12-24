"""Regression coverage for the v0.8.8 Cockpit settings and particle interaction."""

import json
from pathlib import Path
import shutil
import tempfile
import tomllib
import unittest

from app.brain_config import BRAIN_SLOT_DEFINITIONS
from app.hud_orbits import cockpit_orbits
from app.orchestrator_helpers import brain_not_ready_message
from core import proc as jarvis_proc
from core.skill_nodes import SKILL_NODES
from scripts.build_cockpit import build_cockpit_html


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "scripts/cockpit_assets"
SLOTS = ("fast", "research", "research_deep", "workload", "apex", "fallback")
SLOT_NAMES = {
    "zh-CN": ("日常沟通", "细致调研", "深度分析", "工程编码", "复杂工程", "异常保底"),
    "en": ("Daily Chat", "Detailed Research", "Deep Analysis", "Engineering & Coding",
           "Complex Engineering", "Fallback & Recovery"),
}
NODE = shutil.which("node")

VM_SETUP = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));
const noop = () => {};
function element() {
  return {
    textContent: '', innerHTML: '', dataset: {}, events: {},
    classList: {contains: () => false, toggle: noop},
    addEventListener(name, handler) { this.events[name] = handler; },
    focus: noop, scrollIntoView: noop,
  };
}

function probeContainer(prebuilt) {
  const row = element();
  const parts = new Map([
    ['button', element()], ['[role=status]', element()], ['.cfg-net-results', element()],
  ]);
  row.querySelector = selector => (prebuilt || row.innerHTML) ? parts.get(selector) : null;
  return row;
}

const stage = element();
stage.getBoundingClientRect = () => ({left: 40, top: 60, width: 1000, height: 720});
const brain = element();
brain.dataset.node = 'brain';
brain.getBoundingClientRect = () => ({left: 100, top: 150, width: 200, height: 92});
let auraDraws = 0, filaments = 0;
const canvas = {
  setTransform: noop, clearRect: noop, save: noop, restore: noop, scale: noop,
  rotate: noop, translate: () => auraDraws++,
  createRadialGradient: () => ({addColorStop: noop}),
  beginPath: noop, arc: noop, fill: noop, moveTo: noop, lineTo: noop, setLineDash: noop,
  stroke() { if (this.lineWidth > 0.75 && this.globalCompositeOperation === 'lighter') filaments++; },
};
const elements = {
  stage, coreCanvas: {getContext: () => canvas}, linkCanvas: {getContext: () => ({...canvas})},
  brandTitle: {...element(), textContent: 'J.A.R.V.I.S.'},
  tabBtnRouting: {...element(), dataset: {ui: 'overview.routing'}},
  cfgMask: {...element(), classList: {contains: name => name === 'open'}},
  cfgBody: element(), cfgAccountConnections: element(), cfgNetProbe: probeContainer(true),
  cfgApiKeys: element(), bi_dom_key: element(), responseStyleSelect: element(), tres_codex: element(),
};
const inputHandlers = {};
const document = {
  title: '', hidden: false, documentElement: {dataset: {}},
  addEventListener(name, fn, options) { if (options?.passive) inputHandlers[name] = fn; },
  getElementById: id => elements[id] || null,
  querySelector: () => null,
  querySelectorAll: selector => ({
    '.node-card': [brain], '[data-ui]': [elements.tabBtnRouting],
  }[selector] || []),
};
const motion = {...element(), matches: false};
const context = vm.createContext({
  document, elements, fixture, location: {protocol: 'file:'},
  window: {addEventListener: noop, devicePixelRatio: 1, matchMedia: () => motion},
  getComputedStyle: () => ({getPropertyValue: () => '150, 200, 255'}),
  requestAnimationFrame: () => 1, cancelAnimationFrame: noop, translateTour: noop,
});
const evaluate = source => vm.runInContext(source, context);
function loadAsset(name) {
  vm.runInContext(fs.readFileSync('scripts/cockpit_assets/' + name, 'utf8'), context, {filename: name});
}
loadAsset('cockpit_stage.js');
evaluate('DATA.uiStrings = fixture.ui;');
loadAsset('cockpit_config.js');
loadAsset('cockpit_identity.js');
loadAsset('cockpit_architecture.js');
"""


class CockpitV088Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ui = {
            lang: tomllib.loads((ROOT / "locales" / lang / "ui.toml").read_text(encoding="utf-8"))
            for lang in SLOT_NAMES
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cls.html = {
                lang: build_cockpit_html(
                    lang=lang, data_dir=root, config_path=root / "brain.json", env_path=root / ".env",
                )
                for lang in SLOT_NAMES
            }

    def test_console_title_and_brand(self):
        window_source = (ROOT / "app/cockpit_window.py").read_text(encoding="utf-8")
        self.assertEqual(window_source.count('f"{get_agent_display_name()} 后台"'), 2)
        self.assertNotIn('f"{get_agent_display_name()} 全息总览舱"', window_source)
        for lang, label, menu in (("zh-CN", "后台", "打开后台"), ("en", "Console", "Open Console")):
            with self.subTest(lang=lang):
                ui = self.ui[lang]
                self.assertEqual(ui["cockpit"]["topbar"]["title"], "{agent_name} " + label)
                self.assertEqual(ui["hud"]["open_cockpit"], menu)
                self.assertEqual(ui["tray"]["open_cockpit"], menu)
                self.assertIn(f"<title>J.A.R.V.I.S. {label}</title>", self.html[lang])
                self.assertIn('<span class="brand-title" id="brandTitle">J.A.R.V.I.S.</span>', self.html[lang])
                self.assertIn(
                    f'<span class="brand-console-tag" data-ui="topbar.console_tag">{label}</span>', self.html[lang],
                )

    def test_both_surfaces_load_the_desktop_orbits(self):
        design = json.dumps(cockpit_orbits(), separators=(",", ":"))
        for lang, page in self.html.items():
            with self.subTest(lang=lang):
                self.assertEqual(page.count(design), 1)
                self.assertLess(page.index(design), page.index("const overviewPlay"))
                self.assertIn("orbitField?.bind(document.querySelector('.core-hotspot')", page)
                self.assertIn("orbitField?.bind(items.get('@core')", page)

    @unittest.skipUnless(NODE, "Node.js is needed to execute Cockpit JavaScript")
    def test_star_core_holds_dont_steal_navigation(self):
        self.run_js(r"""
const source = fs.readFileSync('scripts/cockpit_assets/cockpit_orbits.js','utf8');
evaluate(source.replace('/*__ORB_DESIGN__*/null', JSON.stringify(fixture.orbits)));
let now = 0;
context.performance = {now: () => now};
const key = element(), ev = {button:0, pointerId:1, clientX:10, clientY:10};
const sample = context.window.orbitField.bind(key);
function click(detail=1) {
  let stopped = false;
  key.events.click({detail, preventDefault:noop, stopImmediatePropagation:() => stopped=true});
  return stopped;
}
for (let i=0; i<=fixture.orbits.shapes.length; i++) {
  key.events.pointerdown(ev);
  now += 1000*fixture.orbits.hold + 1;
  key.events.pointerup(ev);
  assert.ok(click());
  now += 1000*fixture.orbits.gather;
  assert.equal(sample().form, i%fixture.orbits.shapes.length);
  assert.equal(sample().blend, 1);
  now += 1000*(fixture.orbits.glow + fixture.orbits.release);
  assert.equal(sample().blend, 0);
  key.events.pointerdown(ev);
  key.events.pointerup(ev);
  assert.ok(!click());
}
key.events.pointerdown(ev);
key.events.pointermove({...ev, clientX:50});
now += 1000;
key.events.pointerup({...ev, clientX:50});
assert.ok(click());
key.events.pointerdown(ev);
key.events.pointercancel(ev);
now += 2000;
assert.equal(sample().blend, 0);
motion.matches = true;
key.events.pointerdown(ev);
now += 1000;
key.events.pointerup(ev);
assert.ok(!click());
assert.ok(!click(0));
""")

    def test_six_bilingual_slots_and_model_management(self):
        self.assertEqual(tuple(slot["slot"] for slot in BRAIN_SLOT_DEFINITIONS), SLOTS)
        self.assertEqual(tuple(slot["title"] for slot in BRAIN_SLOT_DEFINITIONS), SLOT_NAMES["zh-CN"])
        for lang, label in (("zh-CN", "模型管理"), ("en", "Model Management")):
            with self.subTest(lang=lang):
                overview = self.ui[lang]["cockpit"]["overview"]
                self.assertEqual(overview["routing"], label)
                self.assertEqual(tuple(overview["slot_" + slot] for slot in SLOTS), SLOT_NAMES[lang])
                self.assertTrue(all(overview["slot_sub_" + slot] for slot in SLOTS))
                self.assertIn('id="tabBtnRouting" data-ui="overview.routing"', self.html[lang])
                self.assertNotIn("六档模型分配", self.html[lang])
        zh = self.ui["zh-CN"]["cockpit"]["overview"]
        for slot in BRAIN_SLOT_DEFINITIONS:
            self.assertEqual(zh["slot_sub_" + slot["slot"]], slot["subtitle"])

    def test_butler_activation_copy(self):
        brain = next(node for node in SKILL_NODES if node.id == "core.brain")
        self.assertEqual(brain.title, ("管家激活", "Butler Activation"))
        guide = (ROOT / "core/skill_guides.py").read_text(encoding="utf-8")
        for lang, label, locator in (
            ("zh-CN", "管家激活", "后台 ▸ 能力矩阵 ▸ 管家激活 ▸ 自检并点亮"),
            ("en", "Butler Activation", "Console ▸ Skills ▸ Butler Activation ▸ Verify & Light Up"),
        ):
            with self.subTest(lang=lang):
                self.assertIn(label, brain_not_ready_message(lang))
                self.assertIn(locator, guide)
                self.assertIn(label, self.html[lang])

    def run_js(self, source):
        fixture = {
            "ui": {lang: ui["cockpit"] for lang, ui in self.ui.items()},
            "slots": BRAIN_SLOT_DEFINITIONS,
            "orbits": cockpit_orbits(),
        }
        result = jarvis_proc.run(
            [NODE, "-e", VM_SETUP + source],
            cwd=ROOT, input=json.dumps(fixture), encoding="utf-8", capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    @unittest.skipUnless(NODE, "Node.js is needed to execute Cockpit JavaScript")
    def test_account_settings_layout_actions_and_language_switch(self):
        self.run_js(r"""
evaluate('CFG_STATE = {builtin_providers: [{id:"codex", connected:true, healthy:true, name:"Codex", ' +
  'models:["gpt-test"], detail:"Subscription is active"}], cli_installed:{agy:true}, slot_definitions:fixture.slots}');
evaluate('renderProvidersTab()');
const accounts = elements.cfgAccountConnections;
const row = elements.cfgNetProbe;
const netButton = row.querySelector('button');
const merged = elements.cfgBody.innerHTML.replace('<div id="cfgAccountConnections"></div>', accounts.innerHTML);
function before(first, second) {
  assert(merged.includes(first) && merged.includes(second) && merged.indexOf(first) < merged.indexOf(second),
    first + ' should appear before ' + second);
}
before('onboarding.network_probe">一键环境与网络体检', 'id="cfgNetProbeBtn"');
before('id="cfgNetProbeBtn"', 'id="cfgNetProbeResults"');
before('id="cfgNetProbeResults"', 'response_style.title">回复风格');
before('response_style.title">回复风格', 'id="responseStyleSelect"');
before('id="responseStyleSelect"', '已绑定账号');
before('已绑定账号', 'data-oauth-target="agy"');
before('data-oauth-target="agy"', 'class="cfg-account-guide"');
before('accounts.subscription_hint', 'accounts.api_key_action');
before('accounts.api_key_action', 'id="cfgApiKeys"');
assert.equal(netButton.textContent, '运行自检');
assert.match(merged, /<select[^>]+id="responseStyleSelect"[^>]*>\s*<option value="adaptive" selected>自适应/);
assert.match(merged, /<option value="concise"[^>]*>极简/);
assert.match(merged, /<option value="detailed"[^>]*>详尽/);
assert.match(accounts.innerHTML, /data-bound-toggle="codex"\s+[^>]*aria-expanded="false"[^>]*>\s+详情/);
assert.match(accounts.innerHTML, /id="cfgBoundDrawer_codex" hidden/);
evaluate("toggleBoundAccountDetail('codex')");
assert.match(accounts.innerHTML, /data-bound-toggle="codex"\s+[^>]*aria-expanded="true"[^>]*>\s+收起/);
assert.match(accounts.innerHTML, /id="cfgBoundDrawer_codex"\s*>/);
assert.match(accounts.innerHTML, /class="mdl-pill">gpt-test/);
assert.match(accounts.innerHTML, /切换账号 \/ 重登/);
assert.match(accounts.innerHTML, /连通测试/);

(async () => {
  context.button = element();
  evaluate("apiCall = async () => ({data:{ok:true, detail:'Connection verified'}})");
  await evaluate("runQuickTest(button, 'tres_codex', {provider_id:'codex'})");
  assert.match(elements.tres_codex.textContent, /Connection verified/);
  assert.match(accounts.innerHTML, /aria-expanded="true"/);
  evaluate("toggleBoundAccountDetail('codex')");
  assert.match(accounts.innerHTML, /id="cfgBoundDrawer_codex" hidden/);
  evaluate('focusApiKeyForm()');
  assert.equal(elements.cfgApiKeys.open, true);

  evaluate('showCfgToast = () => {}');
  evaluate("apiCall = async () => ({ok:false, data:{error:'Problem'}})");
  await evaluate("saveResponseStyle('detailed', elements.responseStyleSelect)");
  assert.equal(elements.responseStyleSelect.value, 'adaptive');
  assert.equal(elements.responseStyleSelect.disabled, false);
  evaluate("apiCall = async () => ({ok:true, data:{state:{...CFG_STATE, response_style:'detailed'}}})");
  await evaluate("saveResponseStyle('detailed', elements.responseStyleSelect)");
  assert.equal(elements.responseStyleSelect.value, 'detailed');
  assert.equal(evaluate('CFG_STATE.response_style'), 'detailed');

  context.tour = probeContainer(false);
  evaluate("mountNetProbe(tour, 'all', uiT('onboarding.network_probe'))");
  assert.equal(context.tour.querySelector('button').textContent, '一键环境与网络体检');
  evaluate("apiCall = async () => ({ok:true, data:{checks:[{label:'Test', message:'Success', status:'ok'}]}})");
  for (const probe of [row, context.tour]) {
    probe.querySelector('button').events.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(probe.querySelector('[role=status]').textContent, '自检完成');
    assert.equal(probe.querySelector('button').textContent, '重新检测');
    assert.match(probe.querySelector('.cfg-net-results').innerHTML, /cfg-net-check cfg-net-ok/);
  }

  evaluate("setCockpitBrand('Nova')");
  assert.equal(document.title, 'Nova 后台');
  evaluate("switchCfgTab('routing')");
  for (const name of fixture.slots.map(slot => slot.title)) assert(elements.cfgBody.innerHTML.includes(name));
  await evaluate('toggleCockpitLang()');
  assert.equal(document.title, 'Nova Console');
  assert.equal(elements.brandTitle.textContent, 'Nova');
  assert.equal(elements.tabBtnRouting.textContent, 'Model Management');
  for (const slot of fixture.slots) {
    const label = fixture.ui.en.overview['slot_' + slot.slot].replaceAll('&', '&amp;');
    assert(elements.cfgBody.innerHTML.includes(label), label);
    assert(elements.cfgBody.innerHTML.includes(fixture.ui.en.overview['slot_sub_' + slot.slot]));
  }

  evaluate("switchCfgTab('providers')");
  assert.match(accounts.innerHTML, /Connected Accounts/);
  assert.match(accounts.innerHTML, /Details/);
  assert.match(elements.cfgBody.innerHTML, /Response style/);
  assert.equal(row.querySelector('button').textContent, 'Run check');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    @unittest.skipUnless(NODE, "Node.js is needed to execute Cockpit JavaScript")
    def test_live_theme_preserves_form_keeps_partial_and_resets_on_empty(self):
        self.run_js(r"""
document.documentElement.dataset.theme = 'sovereign';
elements['user-theme'] = element();
elements.bi_dom_key.value = 'unfinished sample';
let redraws = 0;
context.window.syncStageAnimation = () => redraws++;
const css = ':root[data-theme="sovereign"] { --c-g1: 215,132,69; }';
context.getComputedStyle = () => ({
  getPropertyValue: () => elements['user-theme'].textContent === css ? '215,132,69' : '245,166,35'
});
const sync = payload => evaluate('syncOverviewTheme(' + JSON.stringify(payload) + ')');
sync({user_theme_css: css});
assert.equal(evaluate('palette.g1'), '215,132,69');
sync({user_theme_css: css});
sync({recent_tool_calls: []});
assert.equal(redraws, 1);
assert.equal(elements['user-theme'].textContent, css);
sync({user_theme_css: ''});
assert.equal(redraws, 2);
assert.equal(evaluate('palette.g1'), '245,166,35');
assert.equal(elements.bi_dom_key.value, 'unfinished sample');
assert.equal(document.documentElement.dataset.theme, 'sovereign');
""")

    @unittest.skipUnless(NODE, "Node.js is needed to execute Cockpit JavaScript")
    def test_idle_frame_pacing_preserves_time_and_wakes_on_next_frame(self):
        self.run_js(r"""
evaluate('DATA.overview = {any_provider_connected: true}');
const intervals = [];
context.drawStage = (animate, dt) => { if (animate) intervals.push(dt); };
for (const hz of [60, 120, 144]) {
  evaluate('lastStageTime = null');
  intervals.length = 0;
  for (let tick = 0; tick < 5 * hz; tick++) context.renderFrame(tick * 1000 / hz);
  const idle = intervals.length - 3 * hz;
  assert(idle >= 2 * 24 && idle <= 2 * 30, 'idle count ' + idle + ' at ' + hz + 'Hz');
  const elapsed = intervals.reduce((sum, dt) => sum + dt, 0);
  assert(Math.abs(elapsed - 5) < .05, 'time advanced ' + elapsed);
  let now = 5000;
  for (const event of ['pointerover', 'pointermove', 'pointerdown', 'keydown', 'focusin', 'wheel']) {
    // Wait for idle again, then require an immediate draw even one vsync after the last.
    now += 3100;
    context.renderFrame(now);
    const count = intervals.length;
    inputHandlers[event]();
    context.renderFrame(now + 1000 / hz);
    assert.equal(intervals.length, count + 1, event);
  }
}
""")

    @unittest.skipUnless(NODE, "Node.js is needed to execute Cockpit JavaScript")
    def test_overlays_and_reduced_motion_pause_the_stage_until_visible(self):
        self.run_js(r"""
let requests = 0, cancellations = 0;
context.requestAnimationFrame = () => ++requests;
context.cancelAnimationFrame = () => ++cancellations;
const sync = () => evaluate('syncStageAnimation()');
evaluate('DATA.overview = {any_provider_connected: true}');
sync();
sync();
assert.equal(requests, 1);
document.querySelector = selector => selector.includes('.cfg-mask.open') ? elements.cfgMask : null;
sync();
assert.equal(cancellations, 1);
assert.equal(evaluate('animReq'), null);
motion.matches = true;
motion.events.change();
document.querySelector = () => null;
sync();
assert.equal(requests, 1);
assert.equal(evaluate('stageFrameDrawn'), true);
motion.matches = false;
motion.events.change();
assert.equal(requests, 2);
document.hidden = true;
sync();
assert.equal(cancellations, 2);
""")

    @unittest.skipUnless(NODE, "Node.js is needed to execute Cockpit JavaScript")
    def test_outer_ring_streams_gently_near_four_cards_while_inner_net_stays_anchored(self):
        self.run_js(r"""
// 1. Baseline idle state: measure far-side (bottom-right) ring particle count, and verify center mouse does not twitch
stage.events.mousemove({clientX: 540, clientY: 430});
evaluate('for (let i = 0; i < 20; i++) drawStage(true)');
assert(evaluate('ringStream.active') < 0.01, 'Center cursor should not trigger card siphon');
const idleFarCount = evaluate('STARDUST.filter(p => p.wx > 530 && p.wy > 360).length');
assert(idleFarCount > 90, 'Idle ring should have balanced far-side particles: ' + idleFarCount);

// 2. Hovering the top-left brain card siphons a river of stardust all the way to the card and thins out the rest of the ring
brain.events.mouseenter();
evaluate('for (let i = 0; i < 65; i++) drawStage(true)');
const maxTravel = evaluate('Math.max(...STARDUST.map(p => Math.hypot(p.ox, p.oy)))');
const nearCardCount = evaluate('STARDUST.filter(p => Math.hypot(p.wx - 160, p.wy - 136) < 170).length');
const siphonedFarCount = evaluate('STARDUST.filter(p => p.wx > 530 && p.wy > 360).length');
assert(maxTravel > 200, 'Stardust river must flow all the way across the gap to the card: ' + maxTravel);
assert(nearCardCount > 110, 'Substantial particle stream should gather at/around the hovered card: ' + nearCardCount);
assert(siphonedFarCount < idleFarCount * 0.42, 'Other sides of the ring must visibly thin out: ' + siphonedFarCount + ' vs ' + idleFarCount);
assert.equal(evaluate('Math.max(...NET_NODES.map(p => Math.hypot(p.ox, p.oy)))'), 0, 'Inner network must stay anchored');
assert.equal(evaluate('Math.max(...CORE_DOTS.map(p => Math.hypot(p.ox, p.oy)))'), 0, 'Inner core must stay anchored');

// 3. Releasing hover smoothly refills the rings and restores far-side density
brain.events.mouseleave();
stage.events.mouseleave();
evaluate('for (let i = 0; i < 160; i++) drawStage(true)');
assert(evaluate('Math.max(...STARDUST.map(p => Math.hypot(p.ox, p.oy)))') < 1.5);
const restoredFarCount = evaluate('STARDUST.filter(p => p.wx > 530 && p.wy > 360).length');
assert(restoredFarCount > idleFarCount * 0.8, 'Ring density should restore after release: ' + restoredFarCount);
""")
