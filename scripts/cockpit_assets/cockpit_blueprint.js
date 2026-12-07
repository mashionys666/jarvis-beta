/* Live blueprint views and process-scoped navigation. */
const BLUEPRINT_TABS = { overview: 'Overview', parts: 'Parts', memory: 'Memory', topology: 'Topology' };
const BLUEPRINT_DEFAULTS = { tab: 'overview', scenario: '', selected_id: '', unplugged: [] };
const BLUEPRINT_BOOT_KEY = 'jarvis.architecture.boot';
const BLUEPRINT_ICONS = { receive: '↳', route: '◇', recall: '▤', execute: '⚙', reply: '↗' };
let blueprintState = { ...BLUEPRINT_DEFAULTS };
let blueprintBoot = '';
let blueprintSynced = false;
let blueprintEdited = false;
let blueprintWrites = Promise.resolve();
let blueprintReadState = '';
let blueprintDrawerOrigin = '';

function bpElement(id) { return document.getElementById(id); }
function bpText(key, vars) { return uiT('blueprint.' + key, vars); }
function bpData() { return archGraphCur?.blueprint; }
function blueprintDeveloper() {
  return bpData()?.developer_mode === true && document.documentElement.dataset.theme === 'sovereign';
}
function blueprintModuleCatalog() {
  const graph = DATA.archGraph;
  if (graph?.blueprint?.developer_mode !== true || document.documentElement.dataset.theme !== 'sovereign') return [];
  return archAllCards(graph).flatMap(card => card.children || [])
    .filter(item => item.kind === 'module' || item.kind === 'pipeline')
    .map(item => ({ name: item.path, desc: item.detail }));
}
function blueprintTabs() {
  return Object.keys(BLUEPRINT_TABS).filter(tab => tab !== 'topology' || blueprintDeveloper());
}

function readBlueprintBoot() {
  try { return sessionStorage.getItem(BLUEPRINT_BOOT_KEY) || ''; } catch (_) { return ''; }
}
function storeBlueprintBoot(boot) {
  try { sessionStorage.setItem(BLUEPRINT_BOOT_KEY, boot); } catch (_) {}
}

function clearBlueprintEngineering() {
  for (const bundle of [...Object.values(BUNDLES), DATA, DATA.altBundle]) {
    if (bundle?.archGraph?.blueprint?.developer_mode) bundle.archGraph = null;
  }
  if (archGraphCur?.blueprint?.developer_mode) archGraphCur = null;
  archExpandedCards = null;
  archFocusedCard = null;
  archSelChild = null;
  for (const id of ['bpPanelParts', 'bpPanelMemory', 'bpDrawerContent', 'bpDrawerTitle']) {
    const el = bpElement(id);
    if (el) el.textContent = '';
  }
  if (capTab === 'modules') {
    capTab = 'tools';
    if (inDrawer('capabilities')) closeDrawer();
  }
  renderArch();
}

function syncBlueprintGraph(graph, fresh = false) {
  if (graph?.blueprint?.developer_mode && document.documentElement.dataset.theme !== 'sovereign') graph = null;
  archGraphCur = graph;
  const b = bpData();
  if (!blueprintTabs().includes(blueprintState.tab)) blueprintState.tab = 'overview';
  if (!b) return;
  if (fresh && isLive() && b.process_boot_id) {
    const previous = blueprintBoot || readBlueprintBoot();
    const restarted = previous && previous !== b.process_boot_id;
    if (restarted) {
      blueprintState = { ...BLUEPRINT_DEFAULTS };
      blueprintDrawerOrigin = '';
      archExpandedCards = null;
      archFocusedCard = null;
      archSelChild = null;
    } else if (!blueprintSynced && !blueprintEdited) {
      blueprintState = { ...BLUEPRINT_DEFAULTS, ...b.prefs };
    }
    blueprintSynced = true;
    blueprintBoot = b.process_boot_id;
    storeBlueprintBoot(blueprintBoot);
  }
  if (!blueprintTabs().includes(blueprintState.tab)) blueprintState.tab = 'overview';
  if (!b.overview.scenarios.some(s => s.id === blueprintState.scenario)) blueprintState.scenario = '';
  if (![...b.parts, ...b.memory.layers].some(item => item.id === blueprintState.selected_id)) blueprintState.selected_id = '';
  const pluggable = new Set(b.parts.filter(part => !part.fixed).map(part => part.id));
  blueprintState.unplugged = blueprintState.unplugged.filter(id => pluggable.has(id));
}

function persistBlueprintPreferences(patch) {
  const boot = blueprintBoot || bpData()?.process_boot_id;
  if (!isLive() || !boot) return;
  blueprintWrites = blueprintWrites.then(async () => {
    if (boot !== (blueprintBoot || bpData()?.process_boot_id)) return;
    const response = await fetch('/api/architecture/prefs', {
      method: 'POST', credentials: 'same-origin', keepalive: true,
      headers: { 'X-Cockpit-Req': '1', 'Content-Type': 'application/json', 'X-Cockpit-Arch-Boot': boot },
      body: JSON.stringify(patch)
    });
    if (response.status === 409) void reloadArchGraph();
  }).catch(() => {});
}
function changeBlueprintPreferences(patch) {
  Object.assign(blueprintState, patch);
  blueprintEdited = true;
  persistBlueprintPreferences(patch);
  renderBlueprint();
}

function refreshBlueprintTheme() {
  if (document.documentElement.dataset.theme !== 'sovereign') {
    clearBlueprintEngineering();
    syncBlueprintGraph(DATA.archGraph);
    renderBlueprint();
  }
  if (isLive()) void reloadArchGraph();
}

function showBlueprintTab(tab, focusTab = false) {
  if (!blueprintTabs().includes(tab)) return;
  if (tab !== blueprintState.tab) {
    blueprintDrawerOrigin = '';
    archFocusedCard = null;
    changeBlueprintPreferences({ tab });
    if (tab === 'topology') archFitView();
  }
  if (focusTab) bpElement('bpTab' + BLUEPRINT_TABS[tab])?.focus();
}

function blueprintStatus(status, simulated = false) {
  const label = bpText(status);
  return `<span class="bp-status" data-status="${esc(status)}">${esc(simulated ? bpText('simulated', {status: label}) : label)}</span>`;
}
function blueprintMetrics(metrics) {
  if (!metrics?.length) return '';
  return '<ul class="bp-metrics">' + metrics.map(value => `<li>${esc(value)}</li>`).join('') + '</ul>';
}
function blueprintCapacity(row) {
  if (typeof row.lines !== 'number') return '';
  if (!row.limit) return `<span class="bp-capacity">${esc(bpText('lines', row))}</span>`;
  const label = bpText('capacity', row);
  const title = row.title ? `<span>${esc(row.title)}</span>` : '';
  return `<span class="bp-capacity${row.lines > row.limit ? ' over-limit' : ''}">${title}${esc(label)}
    <progress max="${row.limit}" value="${Math.min(row.lines, row.limit)}" aria-label="${esc(label)}"></progress></span>`;
}

function renderBlueprintOverview(overview) {
  const scenario = overview.scenarios.find(item => item.id === blueprintState.scenario);
  const active = new Set(scenario?.steps || []);
  const pills = overview.summary.map(value => `<span>${esc(value)}</span>`).join('');
  const pipeline = overview.steps.map((step, index) => `<li>
    <button type="button" id="bpStep-${esc(step.id)}" class="bp-step${active.has(step.id) ? ' is-active' : ''}"
      data-bp-action="step" data-bp-id="${esc(step.id)}">
      <span class="bp-step-icon" aria-hidden="true">${BLUEPRINT_ICONS[step.id] || '·'}</span>
      <strong>${index + 1}. ${esc(step.title)}</strong>
      <span class="bp-step-description">${esc(step.description)}</span>
      <span class="bp-step-metric">${esc(step.metric)}</span>
      <span class="bp-step-link">${esc(bpText(step.target_tab === 'memory' ? 'inspect_memory' : 'inspect_part'))}</span>
    </button></li>`).join('');
  const scenarios = overview.scenarios.map(item => `<button type="button" id="bpScenario-${esc(item.id)}"
    data-bp-action="scenario" data-bp-id="${esc(item.id)}"
    aria-pressed="${scenario?.id === item.id}">${esc(item.title)}</button>`).join('');
  return `<p class="bp-definition">${esc(overview.definition)}</p>
    <div class="bp-summary">${pills}</div><ol class="bp-pipeline">${pipeline}</ol>
    <h2 class="bp-section-title" id="bpScenarioTitle">${esc(bpText('scenarios'))}</h2>
    <div class="bp-scenarios" role="group" aria-labelledby="bpScenarioTitle">${scenarios}</div>
    <div aria-live="polite">${scenario ? `<p class="bp-scenario-detail">${esc(scenario.description)}</p>` : ''}</div>`;
}

function simulateBlueprintUnplug(parts, unplugged) {
  const removable = parts.filter(part => !part.fixed);
  const direct = new Set(removable.filter(part => unplugged.includes(part.id)).map(part => part.id));
  const affected = new Set(direct);
  // Close over dependencies before assigning outcomes, including cycles and converging branches.
  for (let round = 0; round < removable.length; round++) {
    const previousSize = affected.size;
    for (const part of removable) {
      if (part.depends_on.some(id => affected.has(id))) affected.add(part.id);
    }
    if (previousSize === affected.size) break;
  }
  const effects = new Map();
  for (const part of removable) {
    if (!affected.has(part.id)) continue;
    const dependencies = part.depends_on.filter(id => affected.has(id));
    const blocked = dependencies.some(id => !part.fallback?.[id]);
    const status = direct.has(part.id) ? 'unplugged' : (blocked || part.status === 'dormant' ? 'dormant' : 'degraded');
    effects.set(part.id, { status, dependencies });
  }
  return effects;
}

function blueprintImpact(part, effect, parts) {
  if (!effect || effect.status === 'unplugged') return [];
  return effect.dependencies.map(id => part.fallback?.[id] ||
    bpText('blocked', { title: parts.find(other => other.id === id)?.title || id }));
}

function renderBlueprintParts(parts, effects) {
  const titles = new Map(parts.map(part => [part.id, part.title]));
  const cards = parts.map(part => {
    const effect = effects.get(part.id);
    const removed = effect?.status === 'unplugged';
    const selected = blueprintState.selected_id === part.id;
    const linkLabels = part.depends_on.map(id => `<span class="bp-link${effect?.dependencies.includes(id) ? ' is-affected' : ''}">
      ↳ ${esc(titles.get(id) || id)}</span>`).join('');
    const action = part.fixed
      ? `<button type="button" class="bp-fixed" data-bp-action="unplug" data-bp-id="${esc(part.id)}">
          ${esc(bpText(part.id === 'core' ? 'fixed' : 'protected'))}</button>`
      : `<button type="button" id="bpUnplug-${esc(part.id)}" class="arch-btn" data-bp-action="unplug"
          data-bp-id="${esc(part.id)}" aria-pressed="${removed}" aria-label="${esc(bpText(removed ? 'replug' : 'unplug') + ' · ' + part.title)}"
          >${esc(bpText(removed ? 'replug' : 'unplug'))}</button>`;
    const note = blueprintImpact(part, effect, parts)[0];
    return `<article class="bp-part${effect ? ' is-affected' : ''}${selected ? ' is-selected' : ''}" data-part="${esc(part.id)}">
      <button type="button" id="bpInspect-${esc(part.id)}" class="bp-part-open" data-bp-action="inspect" data-bp-id="${esc(part.id)}"
        aria-expanded="${selected}" aria-controls="bpDrawer">
        <strong>${esc(part.title)}</strong>${blueprintStatus(effect?.status || part.status, Boolean(effect && !removed))}
        ${part.id === 'core' ? `<span class="bp-muted">${esc(part.description)}</span>` : ''}
      </button>
      ${note ? `<p class="bp-muted">${esc(note)}</p>` : ''}
      <div class="bp-part-controls">${action}<span class="bp-links">${linkLabels}</span></div>
    </article>`;
  }).join('');
  const remaining = parts.filter(part => ['lit', 'degraded'].includes(effects.get(part.id)?.status || part.status)).length;
  const impact = effects.size ? `<p class="bp-impact" role="status">${esc(bpText('impact', { remaining, affected: effects.size }))}</p>` : '';
  return impact + `<div class="bp-board">${cards}</div>`;
}

function renderBlueprintMemory(memory, developer) {
  const layers = memory.layers.map((layer, depth) => {
    const selected = blueprintState.selected_id === layer.id;
    const capacity = developer ? (layer.capacity || []).slice(0, 2).map(blueprintCapacity).join('') : '';
    return `<article class="bp-layer${selected ? ' is-selected' : ''}" style="--depth:${depth}">
      <button type="button" id="bpInspect-${esc(layer.id)}" class="bp-layer-open" data-bp-action="inspect" data-bp-id="${esc(layer.id)}"
        aria-controls="bpDrawer" aria-expanded="${selected}">
        <span class="bp-layer-row"><strong>${esc(layer.title)}</strong>${blueprintStatus(layer.status)}</span>
        <span class="bp-layer-description">${esc(layer.description)}</span>${capacity}
      </button></article>`;
  }).join('');
  const flows = developer && memory.flows?.length ? `<details class="bp-flows"><summary>${esc(bpText('cleanup'))}</summary>
    <dl>${memory.flows.map(flow => `<dt>${esc(flow.title)}</dt><dd>${esc(flow.description)}</dd>`).join('')}</dl></details>` : '';
  return `<p class="bp-definition">${esc(memory.intro)}</p><div class="bp-strata">${layers}</div>${flows}`;
}

function blueprintFiles(rows) {
  if (!rows?.length) return '';
  return `<ul class="bp-files">${rows.map(row => `<li><code>${esc(row.path)}</code>
    ${row.exists === false ? `<p class="bp-muted">${esc(bpText('missing'))}</p>` : ''}
    ${row.summary ? `<p class="bp-muted">${esc(row.summary)}</p>` : ''}
    ${blueprintCapacity(row)}</li>`).join('')}</ul>`;
}

function renderBlueprintEngineering(item, parts) {
  const { contracts, depends_on, modules, tests, arch_card_ref: ref } = item;
  const dependencies = (depends_on || []).flatMap(id => {
    const target = parts.find(part => part.id === id);
    return target ? [`<button type="button" data-bp-action="dependency" data-bp-id="${esc(id)}">${esc(target.title)}</button>`] : [];
  });
  const inputsOutputs = contracts ? `<dl class="bp-contract">
    <dt>${esc(bpText('input'))}</dt><dd>${esc(contracts.inputs)}</dd>
    <dt>${esc(bpText('output'))}</dt><dd>${esc(contracts.outputs)}</dd></dl>` : '';
  return `<section class="bp-engineering">
    <h3>${esc(bpText('engineering'))}</h3>${inputsOutputs}
    ${dependencies.length ? `<section><h3>${esc(bpText('dependencies'))}</h3><div class="bp-deps">${dependencies.join('')}</div></section>` : ''}
    ${modules?.length ? `<section><h3>${esc(bpText('sources'))}</h3>${blueprintFiles(modules.map(row => ({ ...row, limit: row.budget })))}</section>` : ''}
    ${tests?.length ? `<section><h3>${esc(bpText('tests'))}</h3>${blueprintFiles(tests.map(path => ({ path })))}</section>` : ''}
    ${ref ? `<button type="button" class="arch-btn" data-bp-action="topology" data-bp-id="${esc(ref)}">${esc(bpText('locate'))}</button>` : ''}
  </section>`;
}

function renderBlueprintDrawer(b, effects) {
  const drawer = bpElement('bpDrawer');
  const title = bpElement('bpDrawerTitle');
  const body = bpElement('bpDrawerContent');
  if (!drawer || !title || !body) return;
  const options = blueprintState.tab === 'parts' ? b?.parts : (blueprintState.tab === 'memory' ? b?.memory.layers : []);
  const selected = options?.find(item => item.id === blueprintState.selected_id);
  drawer.hidden = !selected;
  bpElement('bpBody')?.classList.toggle('with-inspector', Boolean(selected));
  if (!selected) { title.textContent = ''; body.textContent = ''; return; }
  const developer = blueprintDeveloper();
  const effect = effects.get(selected.id);
  const impact = blueprintImpact(selected, effect, b.parts);
  title.textContent = selected.title;
  body.innerHTML =
    `<p>${esc(selected.description)}</p>
    <section><h3>${esc(bpText('current'))}</h3>${blueprintStatus(selected.status)}${blueprintMetrics(selected.metrics)}
      ${effect ? `<div class="bp-impact">${blueprintStatus(effect.status, effect.status !== 'unplugged')}
        ${impact.map(message => `<p>${esc(message)}</p>`).join('')}</div>` : ''}</section>
    <section><h3>${esc(bpText('effect'))}</h3><p class="bp-muted">${esc(selected.unplugged_description)}</p></section>
    ${developer ? blueprintFiles(selected.files) + renderBlueprintEngineering(selected, b.parts) : ''}
    ${selected.action ? `<button type="button" class="arch-btn" data-bp-action="open" data-bp-id="${esc(selected.action)}">${esc(bpText('action_' + selected.action))}</button>` : ''}`;
}

function renderBlueprintReadState() {
  const status = bpElement('bpLive');
  if (!status) return;
  const time = archGraphCur?.generated_at?.slice(11, 19);
  const state = blueprintReadState || (isLive() ? 'updated' : 'snapshot');
  status.dataset.state = state;
  status.textContent = state === 'scanning' ? bpText('scanning')
    : (time ? bpText(state, { time }) : (state === 'stale' ? bpText('unavailable') : ''));
}

function renderBlueprint() {
  const b = bpData();
  const tab = blueprintState.tab;
  const developer = blueprintDeveloper();
  const effects = simulateBlueprintUnplug(b?.parts || [], blueprintState.unplugged);
  const active = document.activeElement;
  for (const [key, name] of Object.entries(BLUEPRINT_TABS)) {
    const button = bpElement('bpTab' + name);
    const panel = bpElement('bpPanel' + name);
    if (!button || !panel) continue;
    const visible = key !== 'topology' || developer;
    button.hidden = !visible;
    button.setAttribute('aria-selected', String(key === tab));
    button.tabIndex = key === tab ? 0 : -1;
    panel.hidden = key !== tab || !visible;
  }
  const badge = bpElement('bpDevBadge');
  const simulation = bpElement('bpSimulation');
  if (badge) badge.hidden = !developer;
  if (simulation) simulation.hidden = !effects.size;
  renderBlueprintReadState();
  const panel = bpElement('bpPanel' + BLUEPRINT_TABS[tab]);
  if (!panel) return;
  if (!b) panel.textContent = bpText('unavailable');
  else if (tab === 'overview') panel.innerHTML = renderBlueprintOverview(b.overview);
  else if (tab === 'parts') panel.innerHTML = renderBlueprintParts(b.parts, effects);
  else if (tab === 'memory') panel.innerHTML = renderBlueprintMemory(b.memory, developer);
  else if (developer) {
    if (archFocusedCard) centerArchCard(archFocusedCard);
    else renderArch();
  }
  renderBlueprintDrawer(b, effects);
  if (active?.id?.startsWith('bp')) {
    const replacement = bpElement(active.id);
    if (replacement && replacement !== active) replacement.focus({ preventScroll: true });
  }
}

function inspectBlueprintItem(tab, id, origin = '') {
  if (!blueprintTabs().includes(tab)) return;
  blueprintDrawerOrigin = origin;
  changeBlueprintPreferences({ tab, selected_id: id });
  bpElement('bpDrawerTitle')?.focus({ preventScroll: true });
}
function dismissBlueprintDrawer() {
  const drawer = bpElement('bpDrawer');
  if (!drawer || drawer.hidden) return false;
  const origin = blueprintDrawerOrigin || 'bpInspect-' + blueprintState.selected_id;
  changeBlueprintPreferences({ selected_id: '' });
  const point = bpElement(origin);
  if (point && point.offsetParent) point.focus({ preventScroll: true });
  else bpElement('bpTab' + BLUEPRINT_TABS[blueprintState.tab])?.focus();
  return true;
}
function toggleBlueprintPart(id) {
  const part = bpData()?.parts.find(item => item.id === id);
  if (!part) return;
  if (part.fixed) { inspectBlueprintItem('parts', id); return; }
  const unplugged = blueprintState.unplugged;
  changeBlueprintPreferences({ unplugged: unplugged.includes(id) ? unplugged.filter(value => value !== id) : [...unplugged, id] });
}
function restoreBlueprintParts() {
  changeBlueprintPreferences({ unplugged: [] });
  bpElement('bpTab' + BLUEPRINT_TABS[blueprintState.tab])?.focus();
}

function blueprintQuickAction(id) {
  if (id === 'config') { closeArchModal(false); void openConfigCenter(); return; }
  const groups = { skills: 'kit', memory: 'agenda', links: 'links', brain: 'brain', worker: 'worker' };
  if (Object.hasOwn(groups, id)) {
    closeArchModal(false);
    openDrawer(groups[id]);
    bpElement('drawerTitle')?.setAttribute('tabindex', '-1');
    bpElement('drawerTitle')?.focus();
  }
}

function onBlueprintClick(event) {
  const target = event.target.closest?.('[data-bp-action]');
  if (!target) return;
  const id = target.dataset.bpId;
  switch (target.dataset.bpAction) {
    case 'scenario':
      changeBlueprintPreferences({ scenario: id === blueprintState.scenario ? '' : id });
      break;
    case 'step': {
      const step = bpData()?.overview.steps.find(item => item.id === id);
      if (step) inspectBlueprintItem(step.target_tab, step.target_id, target.id);
      break;
    }
    case 'inspect': inspectBlueprintItem(blueprintState.tab, id, target.id); break;
    case 'dependency': inspectBlueprintItem('parts', id); break;
    case 'unplug': toggleBlueprintPart(id); break;
    case 'open': blueprintQuickAction(id); break;
    case 'topology':
      if (blueprintDeveloper()) {
        showBlueprintTab('topology');
        centerArchCard(id);
        bpElement('archSvg')?.focus({ preventScroll: true });
      }
      break;
  }
}

bpElement('bpBody')?.addEventListener('click', onBlueprintClick);
bpElement('bpTabs')?.addEventListener('keydown', event => {
  const tabs = blueprintTabs();
  const index = tabs.indexOf(blueprintState.tab);
  const jumps = { ArrowRight: (index + 1) % tabs.length, ArrowLeft: (index + tabs.length - 1) % tabs.length, Home: 0, End: tabs.length - 1 };
  if (!Object.hasOwn(jumps, event.key)) return;
  event.preventDefault();
  showBlueprintTab(tabs[jumps[event.key]], true);
});
