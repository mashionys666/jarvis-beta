
/* === 4. 双语热切换 · 能力矩阵 · 实时架构蓝图 === */
const BUNDLES = {};
BUNDLES[DATA.lang || 'zh-CN'] = {
  skillMatrix: DATA.skillMatrix || [], skillGuides: DATA.skillGuides || {},
  archGraph: DATA.archGraph || { layers: [], edges: [], stats: {} }
};
if (DATA.altBundle && DATA.altBundle.lang) {
  BUNDLES[DATA.altBundle.lang] = {
    skillMatrix: DATA.altBundle.skillMatrix || [], skillGuides: DATA.altBundle.skillGuides || {},
    archGraph: DATA.altBundle.archGraph || { layers: [], edges: [], stats: {} }
  };
}

const X_I18N = {
  'zh-CN': {
    sk_guide: '三步点亮', sk_inputs: '配置项', sk_dep: '需先点亮', sk_running: '自检中…',
    sk_saved: '配置已保存', sk_total: '总耗时', sk_empty: '暂无能力数据', sk_masked: '已保存，留空或保持脱敏值即不修改',
    sk_locked: '请先验证本机管理密码', arch_stats: '{l} 层 · {c} 组件 · {sl}/{st} 技能',
    arch_items: '{n} 项', arch_path: '路径', arch_kind: '类型', arch_status: '状态', arch_empty: '暂无架构数据',
    arch_failed: '架构数据生成失败：{error}', arch_loading: '正在扫描…'
  },
  'en': {
    sk_guide: 'Three steps', sk_inputs: 'Settings', sk_dep: 'Unlock first', sk_running: 'Verifying…',
    sk_saved: 'Saved', sk_total: 'Total', sk_empty: 'No capability data', sk_masked: 'Saved. Leave blank or keep the masked value to keep it',
    sk_locked: 'Please verify the local admin password first', arch_stats: '{l} layers · {c} components · {sl}/{st} skills',
    arch_items: '{n} items', arch_path: 'Path', arch_kind: 'Kind', arch_status: 'Status', arch_empty: 'No architecture data',
    arch_failed: 'Architecture graph failed: {error}', arch_loading: 'Scanning…'
  }
};

function fmtX(s, vars) { return String(s).replace(/\{(\w+)\}/g, (_, k) => (vars && vars[k] !== undefined ? vars[k] : '')); }
function tx(key, vars) {
  const d = X_I18N[CUR_LANG] || X_I18N['zh-CN'];
  const v = d[key] !== undefined ? d[key] : (X_I18N['zh-CN'][key] !== undefined ? X_I18N['zh-CN'][key] : key);
  return vars ? fmtX(v, vars) : v;
}
function cockpitAgentName() {
  return document.getElementById('brandTitle')?.textContent || document.title;
}
function uiT(path, values = {}) {
  const walk = (root) => {
    let cur = root;
    for (const p of String(path).split('.')) {
      if (!cur || typeof cur !== 'object' || !(p in cur)) return '';
      cur = cur[p];
    }
    return typeof cur === 'string' ? cur : '';
  };
  const ui = DATA.uiStrings || {};
  const label = walk(ui[CUR_LANG]) || walk(ui['zh-CN']) || '';
  return label.replace(/\{(\w+)\}/g, (token, key) =>
    key === 'agent_name' ? cockpitAgentName() : (values[key] ?? token));
}
function isLive() { return Boolean(DATA.liveServer) && location.protocol.startsWith('http'); }

function adoptLangBundle() {
  const b = BUNDLES[CUR_LANG];
  if (b) { DATA.skillMatrix = b.skillMatrix; DATA.archGraph = b.archGraph; }
}

function applyLang() {
  document.documentElement.lang = CUR_LANG;
  const title = uiT('topbar.title');
  if (title) document.title = title;
  document.querySelectorAll('[data-ui]').forEach(el => {
    const v = uiT(el.dataset.ui);
    if (v) el.textContent = (el.dataset.pre || '') + v;
  });
  document.querySelectorAll('[data-ui-label]').forEach(el => {
    const label = uiT(el.dataset.uiLabel);
    if (label) el.setAttribute('aria-label', label);
  });
  document.querySelectorAll('[data-x]').forEach(el => { el.textContent = tx(el.dataset.x); });
  refreshStageOverview();
  document.querySelectorAll('#langToggleBtn .lt').forEach(el => el.classList.toggle('on', el.dataset.lang === CUR_LANG));
  updateSkillsNode();
  updateIgnition();
  const archMaskEl = document.getElementById('archMask');
  if (archMaskEl?.classList.contains('open')) {
    syncBlueprintGraph(DATA.archGraph);
    renderBlueprint();
  }
}

function rerenderOpenPanels() {
  if (activeDrawerKind) openDrawer(activeDrawerKind);
  if (cfgMask?.classList.contains('open') && CFG_STATE) switchCfgTab(activeCfgTab);
}

async function toggleCockpitLang() {
  CUR_LANG = CUR_LANG === 'en' ? 'zh-CN' : 'en';
  adoptLangBundle();
  translateTour();
  applyLang();
  rerenderOpenPanels();
  if (isLive()) {
    try { await apiCall('/api/i18n/lang', 'POST', { lang: CUR_LANG }); } catch (_) {}
    if (!(await refreshSkills())) await reloadArchGraph();
  }
}

/* ---------------- 能力矩阵 ---------------- */
let skExpanded = new Set();
let skResults = {};
let skFocus = null;

function skillsLitCount() { return (DATA.skillMatrix || []).filter(s => s.state === 'LIT').length; }

function updateSkillsNode() {
  setOverviewText('nodeKitMetric', overviewText('enabled', { count: skillsLitCount() }));
}

function updateIgnition() {
  const b = document.getElementById('ignitionBanner');
  if (!b) return;
  const brain = (DATA.skillMatrix || []).find(s => s.id === 'core.brain');
  b.hidden = Boolean(DATA.overview?.any_provider_connected || brain?.state === 'LIT');
}

function ignitionOpen() {
  skFocus = 'core.brain';
  skExpanded.add('core.brain');
  openDrawer('kit');
}

function skStateClass(st) {
  if (st === 'LIT') return 'ok';
  if (st === 'CONFIGURED') return 'blue';
  if (st === 'DEGRADED' || st === 'BLOCKED') return 'warn';
  return 'dim';
}

function skResultHtml(id) {
  const r = skResults[id];
  if (!r) return '';
  if (r.running) return `<div class="sk-res">${esc(tx('sk_running'))}</div>`;
  if (r.kind === 'save') {
    return `<div class="sk-res"><span class="${r.ok ? 'okc' : 'errc'}">${r.ok ? '✓' : '⚠'} ${esc(r.message)}</span></div>`;
  }
  const rows = (r.steps || []).map(s =>
    `<div><span class="${s.ok ? 'okc' : 'errc'}">${s.ok ? '✓' : '✗'}</span> ${esc(s.name)} <span class="mono" style="color:var(--pri)">${Number(s.ms || 0)} ms</span> <span style="opacity:.7">${esc(s.detail || '')}</span></div>`
  ).join('');
  const head = `<div><span class="${r.ok ? 'okc' : 'errc'}">${r.ok ? '✓' : '⚠'} ${esc(r.message || '')}</span> · ${esc(tx('sk_total'))} <span class="mono">${Number(r.latency_ms || 0)} ms</span></div>`;
  return `<div class="sk-res">${head}${rows}</div>`;
}

function skillCardHtml(s) {
  const open = skExpanded.has(s.id);
  const sid = esc(s.id);
  const stLabel = s.state_label || uiT('skills.state_' + String(s.state || '').toLowerCase());
  let body = '';
  if (open) {
    const dep = (s.state === 'BLOCKED' && (s.depends_on || []).length)
      ? `<div class="d-desc" style="color:var(--warn)">${esc(tx('sk_dep'))}: ${esc((s.depends_on || []).join(', '))}</div>` : '';
    const guide = (s.guide_steps || []).length
      ? `<div class="sk-lbl">${esc(tx('sk_guide'))}</div><ol class="sk-guide">${(s.guide_steps || []).map(g => `<li>${esc(g)}</li>`).join('')}</ol>` : '';
    const fields = (s.fields || []).map(f =>
      `<label class="sk-lbl">${esc(f.label)}${f.required ? ' *' : ''}</label>` +
      `<input class="sk-inp" type="${f.secret ? 'password' : 'text'}" data-skill="${sid}" data-key="${esc(f.key)}" value="${esc(f.value_masked ?? f.value ?? '')}" placeholder="${esc(f.placeholder || '')}" autocomplete="off" onfocus="if(this.value.indexOf('****')>=0)this.select()"/>`
    ).join('');
    const saveBtn = (s.fields || []).length ? `<button class="sk-btn" onclick="saveSkill('${sid}')">${esc(uiT('skills.save_btn'))}</button>` : '';
    body = `<div class="sk-body">${dep}${guide}${fields}` +
      `<div class="sk-actions">${saveBtn}<button class="sk-btn pri" onclick="probeSkill('${sid}')">${esc(uiT('skills.verify_btn'))}</button></div>` +
      `<div id="skRes_${sid}">${skResultHtml(s.id)}</div></div>`;
  }
  const tutorial = `<button type="button" class="sk-btn sk-guide-launch" onclick="openSkillGuide('${sid}')">${esc(uiT('skills.guide_btn'))}</button>`;
  return `<div class="sk-card ${s.state === 'LIT' ? 'lit' : ''} ${skFocus === s.id ? 'focus' : ''}" id="skCard_${sid}">` +
    `<div class="sk-head" onclick="toggleSkill('${sid}')"><div><div class="sk-name">${esc(s.title)}</div><div class="sk-sub">${esc(s.summary || s.subtitle)}</div></div>` +
    `<span class="tag ${skStateClass(s.state)}">${esc(stLabel)}</span></div>${tutorial}${body}</div>`;
}


function skillGuideHtml(guide, fields) {
  const steps = guide.steps.map(step => {
    const shot = step.has_image && step.image_url
      ? `<button type="button" class="sk-guide-shot" onclick="zoomSkillGuideImage(this.querySelector('img'))">
          <img src="${esc(step.image_url)}" alt="${esc(step.title)}" onerror="this.closest('button').remove()">
          <span>${esc(uiT('skills.guide_zoom_hint'))}</span>
        </button>` : '';
    const badges = step.fields.map(key => {
      const field = fields.find(f => f.key === key);
      return `<span class="sk-guide-field">${field ? esc(field.label) + ' ' : ''}<code>${esc(key)}</code></span>`;
    }).join('');
    return `<li><h4>${esc(step.title)}</h4><p>${esc(step.detail)}</p>${shot}
      <div class="sk-guide-locator"><strong>${esc(uiT('skills.guide_locator_label'))}</strong>📍 ${esc(step.locator)}</div>
      ${badges ? `<strong class="sk-guide-field-label">${esc(uiT('skills.guide_fields_label'))}</strong><div class="sk-guide-fields">${badges}</div>` : ''}
    </li>`;
  }).join('');
  const links = guide.links.map(link => `<a href="${esc(link.url)}" target="_blank" rel="noopener noreferrer"
    title="${esc(uiT('skills.guide_open_portal'))}">${esc(link.label)} ↗</a>`).join('');
  const tips = guide.tips.map(tip => `<li>${esc(tip)}</li>`).join('');
  return `<h3>${esc(guide.title)}</h3><p>${esc(guide.intro)}</p>
    <div class="sk-guide-meta"><span>${esc(guide.estimated_time)}</span>${links}</div>
    <ol class="sk-guide-steps">${steps}</ol>
    <h4>${esc(uiT('skills.guide_tips_title'))}</h4><ul>${tips}</ul>`;
}

let skGuideRequest = 0;

async function openSkillGuide(id) {
  const lang = CUR_LANG;
  const modal = document.getElementById('skillGuideModal');
  const content = document.getElementById('skGuideContent');
  const fields = (DATA.skillMatrix || []).find(skill => skill.id === id)?.fields || [];
  const guide = BUNDLES[lang]?.skillGuides?.[id] || DATA.skillGuides?.[id];
  const request = ++skGuideRequest;
  document.getElementById('skGuideFill').onclick = () => focusSkillConfiguration(id);
  content.innerHTML = guide ? skillGuideHtml(guide, fields) : '';
  if (guide && !modal.open) modal.showModal();
  content.scrollTop = 0;

  if (isLive()) {
    try {
      const query = new URLSearchParams({ skill_id: id, lang });
      const { ok, data } = await apiCall(`/api/skills/guide?${query}`);
      if (ok && data.guide && request === skGuideRequest && lang === CUR_LANG && (modal.open || !guide)) {
        const html = skillGuideHtml(data.guide, fields);
        if (!guide || JSON.stringify(data.guide) !== JSON.stringify(guide)) content.innerHTML = html;
        if (!modal.open) modal.showModal();
      }
    } catch (_) {}
  }
}

function zoomSkillGuideImage(image) {
  if (!image?.naturalWidth) return;
  const modal = document.getElementById('skillGuideZoomModal');
  const zoom = document.createElement('img');
  zoom.alt = image.alt;
  zoom.onerror = () => { if (modal.open) modal.close(); };
  zoom.src = image.src;
  document.getElementById('skGuideZoomImage').replaceChildren(zoom);
  modal.showModal();
}

function focusSkillConfiguration(id) {
  document.getElementById('skillGuideModal').close();
  const needsRender = !skExpanded.has(id);
  skExpanded.add(id);
  let card = document.getElementById('skCard_' + id);
  if (!card) {
    openDrawer('kit');
  } else if (needsRender) {
    renderSkillsDrawer();
  }
  card = document.getElementById('skCard_' + id);
  card?.querySelector('.sk-inp')?.focus();
}

function renderSkillsDrawer() {
  const container = document.getElementById('skillsDrawerBody');
  if (!container || !drawerBody) return;
  const sm = DATA.skillMatrix || [];
  const keepScroll = drawerBody.scrollTop;
  if (!sm.length) { container.textContent = tx('sk_empty'); return; }
  container.innerHTML = [0, 1, 2].map(t =>
    `<div class="sec-title">${esc(uiT('skills.tier' + t))}</div>` + sm.filter(s => Number(s.tier) === t).map(skillCardHtml).join('')
  ).join('');
  if (skFocus) {
    const el = document.getElementById('skCard_' + skFocus);
    if (el) el.scrollIntoView({ block: 'center' });
    skFocus = null;
  } else {
    drawerBody.scrollTop = keepScroll;
  }
}

function toggleSkill(id) {
  if (skExpanded.has(id)) skExpanded.delete(id); else skExpanded.add(id);
  renderSkillsDrawer();
}

function applySkillList(list) {
  if (!Array.isArray(list)) return;
  DATA.skillMatrix = list;
  BUNDLES[CUR_LANG] = { ...(BUNDLES[CUR_LANG] || {}), skillMatrix: list, archGraph: DATA.archGraph };
  updateSkillsNode();
  updateIgnition();
  if (inDrawer('skills')) renderSkillsDrawer();
  if (isLive()) void reloadArchGraph();
}

async function refreshSkills() {
  if (!isLive()) return;
  try {
    const { ok, data } = await apiCall(`/api/skills/list?lang=${encodeURIComponent(CUR_LANG)}`);
    if (ok && Array.isArray(data.skills)) {
      applySkillList(data.skills);
      return true;
    }
  } catch (_) {}
  return false;
}

function collectSkillValues(id) {
  const vals = {};
  document.querySelectorAll('.sk-inp').forEach(el => { if (el.dataset.skill === id) vals[el.dataset.key] = el.value; });
  return vals;
}

function setSkResult(id, res) {
  skResults[id] = res;
  const box = document.getElementById('skRes_' + id);
  if (box) box.innerHTML = skResultHtml(id);
}

async function saveSkill(id) {
  await ensureUnlockedThen(async () => {
    setSkResult(id, { running: true });
    try {
      const { ok, data } = await apiCall('/api/skills/save', 'POST', { skill_id: id, values: collectSkillValues(id), lang: CUR_LANG });
      skResults[id] = { kind: 'save', ok, message: ok ? tx('sk_saved') : (data.error || '') };
      if (Array.isArray(data.skills)) applySkillList(data.skills); else setSkResult(id, skResults[id]);
    } catch (err) {
      setSkResult(id, { kind: 'save', ok: false, message: String((err && err.message) || err) });
    }
  });
}

async function probeSkill(id) {
  await ensureUnlockedThen(async () => {
    setSkResult(id, { running: true });
    try {
      const { data } = await apiCall('/api/skills/probe', 'POST', { skill_id: id, values: collectSkillValues(id), lang: CUR_LANG });
      skResults[id] = { kind: 'probe', ok: Boolean(data.ok), message: data.message || data.error || '', steps: data.steps || [], latency_ms: data.latency_ms || 0, state: data.state };
      if (Array.isArray(data.skills)) applySkillList(data.skills); else setSkResult(id, skResults[id]);
    } catch (err) {
      setSkResult(id, { kind: 'probe', ok: false, message: String((err && err.message) || err), steps: [] });
    }
  });
}

/* The legacy card catalog is only used by the engineering module index. */
let archGraphCur = null;
let archRequest = 0;
const archMaskEl = document.getElementById('archMask');
function archAllCards(g) { return (g?.layers || []).flatMap(layer => layer.cards || []); }

async function fetchArchGraph() {
  if (!isLive()) return false;
  const request = ++archRequest;
  const lang = CUR_LANG;
  try {
    const { ok, data } = await apiCall(`/api/architecture?lang=${encodeURIComponent(lang)}`);
    if (request !== archRequest || lang !== CUR_LANG) return null;
    const graph = data.graph;
    if (!ok || !graph?.blueprint || graph.error) return false;
    if (graph.blueprint.developer_mode && document.documentElement.dataset.theme !== 'sovereign') return false;
    if (!graph.blueprint.developer_mode && archGraphCur?.blueprint?.developer_mode) clearBlueprintEngineering();
    DATA.archGraph = graph;
    BUNDLES[lang] = { ...(BUNDLES[lang] || {}), archGraph: graph, skillMatrix: DATA.skillMatrix };
    syncBlueprintGraph(graph, true);
    return true;
  } catch (_) {
    return request === archRequest && lang === CUR_LANG ? false : null;
  }
}

async function reloadArchGraph() {
  if (!isLive()) {
    syncBlueprintGraph(DATA.archGraph);
    renderBlueprint();
    return false;
  }
  blueprintReadState = 'scanning';
  renderBlueprintReadState();
  const refreshed = await fetchArchGraph();
  if (refreshed === null) return false;
  blueprintReadState = refreshed ? 'updated' : 'stale';
  if (archMaskEl?.classList.contains('open')) {
    renderBlueprint();
  }
  return refreshed;
}

async function openArchModal() {
  if (!archMaskEl) return;
  closeDrawer();
  archMaskEl.classList.add('open');
  archMaskEl.setAttribute('aria-hidden', 'false');
  syncBlueprintGraph(DATA.archGraph);
  renderBlueprint();
  document.getElementById('bpTab' + BLUEPRINT_TABS[blueprintState.tab])?.focus();
  if (isLive()) await reloadArchGraph();
}

function closeArchModal(restoreFocus = true) {
  pathView.stop();
  clearTimeout(bpTreeTimer);
  bpDeployment = true;
  deploymentMap.reset();
  bpSelection = '';
  if (!archMaskEl) return;
  archMaskEl.classList.remove('open');
  archMaskEl.setAttribute('aria-hidden', 'true');
  if (restoreFocus) document.getElementById('archLaunchBtn')?.focus();
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && archMaskEl?.classList.contains('open') && !dismissBlueprintDrawer() && !deploymentMap.dismiss()) closeArchModal();
});

adoptLangBundle();
applyLang();
if (isLive()) { refreshSkills(); }
