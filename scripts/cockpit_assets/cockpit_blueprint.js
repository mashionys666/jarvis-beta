/* Live blueprint views and process-scoped navigation. */
const BLUEPRINT_TABS = { overview: 'Overview', parts: 'Parts', memory: 'Memory', topology: 'Topology', paths: 'Paths' };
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
let bpDeployment = true;
let bpTreeTimer;
let bpSelection = '';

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
  return Object.keys(BLUEPRINT_TABS).filter(tab => !['topology','paths'].includes(tab) || blueprintDeveloper());
}

function readBlueprintBoot() {
  try { return sessionStorage.getItem(BLUEPRINT_BOOT_KEY) || ''; } catch (_) { return ''; }
}
function storeBlueprintBoot(boot) {
  try { sessionStorage.setItem(BLUEPRINT_BOOT_KEY, boot); } catch (_) {}
}

function clearBlueprintEngineering() {
  pathView.stop();
  bpDeployment = true;
  bpSelection = '';
  clearTimeout(bpTreeTimer);
  const tree = bpElement('bpTree');
  if (tree) { tree.hidden = true; tree.innerHTML = ''; }
  for (const bundle of [...Object.values(BUNDLES), DATA, DATA.altBundle]) {
    if (bundle?.archGraph?.blueprint?.developer_mode) bundle.archGraph = null;
  }
  if (archGraphCur?.blueprint?.developer_mode) archGraphCur = null;
  deploymentMap.reset();
  for (const id of ['bpPanelParts', 'bpPanelMemory', 'bpDrawerContent', 'bpDrawerTitle']) {
    const el = bpElement(id);
    if (el) el.textContent = '';
  }
  if (capTab === 'modules') {
    capTab = 'tools';
    if (inDrawer('capabilities')) closeDrawer();
  }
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
      bpDeployment = true;
      deploymentMap.reset();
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
    changeBlueprintPreferences({ tab });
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
    ${modules?.length || tests?.length || item.files?.length ? `<details class="dm-code">
      <summary>${CUR_LANG === 'en' ? 'Source references' : '查看源码与测试'}</summary>
      ${blueprintFiles(item.files)}
    ${modules?.length ? `<section><h3>${esc(bpText('sources'))}</h3>${blueprintFiles(modules.map(row => ({ ...row, limit: row.budget })))}</section>` : ''}
    ${tests?.length ? `<section><h3>${esc(bpText('tests'))}</h3>${blueprintFiles(tests.map(path => ({ path })))}</section>` : ''}
    </details>` : ''}
    ${ref ? `<button type="button" class="arch-btn" data-bp-action="topology" data-bp-id="${esc(item.id)}">${esc(bpText('locate'))}</button>` : ''}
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
    ${developer ? renderBlueprintEngineering(selected, b.parts) : ''}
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
  clearTimeout(bpTreeTimer);
  const b = bpData();
  const tab = blueprintState.tab;
  const developer = blueprintDeveloper();
  const effects = simulateBlueprintUnplug(b?.parts || [], blueprintState.unplugged);
  const active = document.activeElement;
  for (const [key, name] of Object.entries(BLUEPRINT_TABS)) {
    const button = bpElement('bpTab' + name);
    const panel = bpElement('bpPanel' + name);
    if (!button || !panel) continue;
    const visible = !['topology','paths'].includes(key) || developer;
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
  if (!developer || tab !== 'topology' || !bpDeployment) deploymentMap.leave();
  if (!b) panel.textContent = bpText('unavailable');
  else if (tab === 'overview') panel.innerHTML = renderBlueprintOverview(b.overview);
  else if (tab === 'parts') panel.innerHTML = renderBlueprintParts(b.parts, effects);
  else if (tab === 'memory') panel.innerHTML = renderBlueprintMemory(b.memory, developer);
  else if (tab === 'paths' && developer) { /* Dedicated view below, separate from the service snapshot. */ }
  else if (developer) {
    const business = !bpDeployment && Boolean(b.tree);
    const toggle = bpElement('bpTechLink');
    toggle.textContent = CUR_LANG === 'en' ? 'Anatomy' : '神经全景';
    toggle.setAttribute('aria-pressed', String(!business));
    const back = bpElement('bpBackTree');
    back.hidden = !b.tree;
    back.textContent = CUR_LANG === 'en' ? 'Business map' : '业务全景';
    back.setAttribute('aria-pressed', String(business));
    const tree = bpElement('bpTree');
    tree.hidden = !business;
    for (const id of ['bpShutdown', 'bpMotion', 'bpImmersive', 'archViewport']) bpElement(id).hidden = business;
    if (business) {
      const markup = bpTreeView(b.tree);
      if (tree.innerHTML !== markup) tree.innerHTML = markup;
      scheduleTreeRefresh();
    } else deploymentMap.render();
  }
  renderBlueprintDrawer(b, effects);
  pathView.sync();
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
    case 'skill':
      if (!blueprintDeveloper()) return;
      bpSelection = bpSelection === id ? '' : id;
      renderBlueprint();
      break;
    case 'technical':
    case 'tree':
      if (!blueprintDeveloper()) return;
      bpDeployment = target.dataset.bpAction === 'technical';
      renderBlueprint();
      bpElement(bpDeployment ? 'bpTechLink' : 'bpBackTree').focus({preventScroll:true});
      break;
    case 'zoom':
    case 'fit':
    case 'hide-detail':
    case 'up':
    case 'motion':
    case 'immerse':
    case 'node':
    case 'shutdown':
      if (blueprintDeveloper() && bpDeployment && blueprintState.tab === 'topology') {
        deploymentMap.act(target.dataset.bpAction, id);
      }
      break;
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
        bpDeployment = true;
        showBlueprintTab('topology');
        deploymentMap.locate(id);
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

// State comes from the same local snapshot as Parts. Never imply a successful send.
function scheduleTreeRefresh() {
  clearTimeout(bpTreeTimer);
  if (!isLive() || document.hidden || !blueprintDeveloper() || bpDeployment ||
      blueprintState.tab !== 'topology' || !archMaskEl?.classList.contains('open')) return;
  bpTreeTimer = setTimeout(() => {
    if (!document.hidden && !bpDeployment && blueprintDeveloper() &&
        blueprintState.tab === 'topology' && archMaskEl?.classList.contains('open')) void reloadArchGraph();
  }, 30000);
}
document.addEventListener?.('visibilitychange', scheduleTreeRefresh);

function bpDomains(tree) {
  const t = (zh, en) => CUR_LANG === 'en' ? en : zh;
  const branches = [
    [t('通信与协作','Communication'), ['channels_push','peer_diplomat'], 'M4 4h16v12H9l-5 4z M8 9h8 M8 12h5'],
    [t('日程与提醒','Scheduling'), ['desk_schedule'], 'M4 6h16v14H4z M8 3v5 M16 3v5 M4 11h16 M8 15h3'],
    [t('记忆与学习','Memory & learning'), ['memory_vault','evolve_scout'], 'M5 3h14v18H5z M9 3v18 M12 8h4 M12 12h3'],
    [t('文档与媒体','Files & media'), ['workspace_media'], 'M4 6h6l2 2h8v12H4z M8 12h8 M8 16h5'],
    [t('设备与管家','Device & assistant'), ['system_worker'], 'M3 5h18v12H3z M8 21h8 M12 17v4 M8 11h2l2-3 2 6 2-3h2']
  ];
  const seen = new Set(branches.flatMap(row => row[1]));
  const extra = Object.keys(tree.groups).filter(key => !seen.has(key));
  if (extra.length) branches.push([t('其他能力','Other tools'), extra, 'M4 12h16 M12 4v16']);
  return branches;
}

function bpTreeView(tree) {
  const t = (zh, en) => CUR_LANG === 'en' ? en : zh;
  const stateName = {
    enabled: t('已启用','Enabled'), inactive: t('未启用','Inactive'), restricted: t('受限','Restricted')
  };
  const branches = bpDomains(tree);
  const all = Object.values(tree.groups).flat();
  const selected = all.find((row, index) => 'bpSkill' + index === bpSelection);
  const enabled = rows => rows.some(row => row.state === 'unknown') ? '—' : rows.filter(row => row.state === 'enabled').length;
  const pin = s => `<i class="jt-pin" data-state="${esc(s)}" aria-hidden="true"></i>`;
  const connection = row => `<span>${pin(row.state)}${esc(row.label)} <small>${esc(row.detail)}</small></span>`;
  const column = ([label, keys, icon]) => {
    const rows = keys.flatMap(k => tree.groups[k] || []);
    return `<section class="jt-domain">
      <h4><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${icon}"/></svg>${label}<small>${enabled(rows)}/${rows.length}</small></h4>
      ${rows.map(row => {
        const key = 'bpSkill' + all.indexOf(row);
        return `<button type="button" class="jt-row" data-tool="${esc(row.id)}" data-state="${esc(row.state)}" id="${key}"
          aria-pressed="${row === selected}" data-bp-action="skill" data-bp-id="${key}">
          ${pin(row.state)}<span>${esc(row.label)}</span>
          <small>${esc(stateName[row.state] || t('未知','Unknown'))}</small></button>`;
      }).join('')}
    </section>`;
  };
  return `<div class="jt-page">
    <header><div><strong>${t('业务全景','Business map')}</strong> <span>${all.length && enabled(all)!=='—' ? t(`已启用 ${enabled(all)} / ${all.length} 项工具`,`${enabled(all)} / ${all.length} tools enabled`) : t('暂无工具状态','Status unavailable')}</span></div>
      <button type="button" class="arch-btn" id="bpLiveLink" onclick="showBlueprintTab('paths',true)">${t('任务实况','Task activity')} ↗</button>
    </header>
    <div class="jt-input">${tree.channels.map(connection).join('')}</div>
    <div class="jt-root" id="bpLiveRoot">
      <div>${t('语言模型','Language model')}<small>${t('理解 · 规划 · 提议','Interpret · Plan · Propose')}</small></div>
      <b><i></i>Jarvis Core<small>${t('上下文 · 任务 · 调度','Context · Tasks · Routing')}</small></b>
      <div>${t('用户与环境','Owner & events')}<small>${t('文字 · 语音 · 附件 · 到期','Text · Voice · Files · Timers')}</small></div>
    </div>
    <div class="jt-canopy">${t('按需查阅技能树','Skills on demand')}</div>
    <div class="jt-branches" style="--jt-n:${branches.length}">${branches.map(column).join('')}</div>
    <div class="jt-return">${t('权限与确认','Authorization')} <b>→</b> ${t('本机或云端执行','Local or cloud execution')} <b>→</b> ${t('核对回执','Verify receipt')} <b>→</b> ${t('回到原会话或指定通道','Return to chat or chosen channel')}</div>
    <button type="button" class="jt-watch" id="bpWatch" onclick="showBlueprintTab('paths',true)" hidden></button>
    <footer aria-live="polite">${selected
      ? `<strong>${esc(selected.label)} · ${Number(selected.actions)} ${t('项操作','actions')}</strong> ${esc(selected.purpose)}`
      : t('点选工具查看用途。启用状态取自本机配置，执行时仍需核对身份与授权。','Select a tool for details. Enabled tools still require permission at execution.')}</footer>
  </div>`;
}
