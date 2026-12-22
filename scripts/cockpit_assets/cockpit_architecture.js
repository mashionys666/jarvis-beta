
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

/* ---------------- 实时架构蓝图（纯矢量 SVG） ---------------- */
const ARCH = { W: 560, PAD: 18, HEAD: 58, CH: 52, ROWH: 25, CGAP: 12, COLGAP: 170, ROWGAP: 70 };
ARCH.CARDW = ARCH.W - ARCH.PAD * 2;
let archGraphCur = null;
let archExpandedCards = null;
const archCollapsedGroups = new Map();
let archFocusedCard = null;
let archRequest = 0;
let archView = { x: 20, y: 20, k: 0.6 };
let archLayoutCache = null;
let archSelChild = null;
let archDragMoved = false;
const archMaskEl = document.getElementById('archMask');
const archVp = document.getElementById('archViewport');
const archSceneEl = document.getElementById('archScene');
const archInspector = document.getElementById('archInspectorBar');

function archClip(s, n) { s = String(s ?? ''); return s.length > n ? s.slice(0, n - 1) + '…' : s; }
function archAllCards(g) { const out = []; ((g && g.layers) || []).forEach(l => (l.cards || []).forEach(c => out.push(c))); return out; }
function archEnsureExpanded(g) {
  if (archExpandedCards === null) archExpandedCards = new Set(archAllCards(g).filter(c => c.default_expanded).map(c => c.id));
}
function archCardRows(c) {
  if (!archExpandedCards.has(c.id)) return [];
  const kids = c.children || [];
  if (kids.length < 6) return kids.map(child => ({ child }));
  const groups = new Map();
  kids.forEach(child => {
    const key = child.group || 'overview';
    if (!groups.has(key)) groups.set(key, { key, label: child.group_label || uiT('arch.group_overview'), children: [] });
    groups.get(key).children.push(child);
  });
  const collapsed = archCollapsedGroups.get(c.id);
  return [...groups.values()].flatMap(group => {
    const expanded = !collapsed?.has(group.key);
    return [{ group, expanded }, ...(expanded ? group.children.map(child => ({ child, nested: true })) : [])];
  });
}
function archCardH(c) {
  const rows = archCardRows(c).length;
  return ARCH.CH + (rows ? rows * ARCH.ROWH + 12 : 0);
}
function archStatusColor(st) {
  return ({ ok: 'var(--ok)', warn: 'var(--warn)', info: 'var(--pri)' })[st] || 'var(--mut)';
}

function archComputeLayout(g) {
  const layers = [...g.layers].sort((a, b) => a.order - b.order);
  const heights = layers.map(l => ARCH.HEAD + l.cards.reduce((s, c) => s + archCardH(c) + ARCH.CGAP, 0) + ARCH.PAD - ARCH.CGAP);
  const rows = Math.ceil(layers.length / 2);
  const rowTop = [], rowH = [];
  let y = 0;
  for (let r = 0; r < rows; r++) {
    const h = Math.max(heights[r * 2] || 0, heights[r * 2 + 1] || 0);
    rowTop.push(y); rowH.push(h); y += h + ARCH.ROWGAP;
  }
  const P = { layers: {}, cards: {}, width: 2 * ARCH.W + ARCH.COLGAP, height: Math.max(1, y - ARCH.ROWGAP) };
  layers.forEach((l, i) => {
    const col = i % 2, row = Math.floor(i / 2);
    const lx = col * (ARCH.W + ARCH.COLGAP);
    P.layers[l.id] = { x: lx, y: rowTop[row], w: ARCH.W, h: rowH[row], col, row, layer: l };
    let cy = rowTop[row] + ARCH.HEAD;
    l.cards.forEach(c => {
      const h = archCardH(c);
      P.cards[c.id] = { x: lx + ARCH.PAD, y: cy, w: ARCH.CARDW, h, col, card: c, layer: l };
      cy += h + ARCH.CGAP;
    });
  });
  return P;
}

function archComputeEdges(g, P) {
  const ports = {};
  const prep = [];
  (g.edges || []).forEach(e => {
    const a = P.cards[e.from], b = P.cards[e.to];
    if (!a || !b) return;
    let sa, sb, loop = false;
    if (a.col === b.col) { sa = sb = (a.col === 0 ? 'R' : 'L'); loop = true; }
    else { sa = a.col < b.col ? 'R' : 'L'; sb = sa === 'R' ? 'L' : 'R'; }
    const ka = e.from + ':' + sa, kb = e.to + ':' + sb;
    (ports[ka] = ports[ka] || []).push(e.id);
    (ports[kb] = ports[kb] || []).push(e.id);
    prep.push({ e, a, b, sa, sb, loop, ka, kb });
  });
  const portY = (card, key, id) => {
    const arr = ports[key];
    return card.y + ARCH.CH / 2 + (arr.indexOf(id) - (arr.length - 1) / 2) * 9;
  };
  const loopCount = [0, 0];
  return prep.map(p => {
    const x1 = p.sa === 'R' ? p.a.x + p.a.w : p.a.x;
    const x2 = p.sb === 'R' ? p.b.x + p.b.w : p.b.x;
    const y1 = portY(p.a, p.ka, p.e.id), y2 = portY(p.b, p.kb, p.e.id);
    let c1x, c2x;
    if (p.loop) {
      const out = p.sa === 'R' ? 1 : -1;
      const bulge = 48 + 20 * (loopCount[p.a.col]++);
      c1x = x1 + out * bulge; c2x = x2 + out * bulge;
    } else {
      const dir = x2 >= x1 ? 1 : -1;
      const k = Math.max(70, Math.abs(x2 - x1) * 0.45);
      c1x = x1 + dir * k; c2x = x2 - dir * k;
    }
    return {
      id: p.e.id, style: p.e.style, label: p.e.label || '',
      d: `M${x1.toFixed(1)},${y1.toFixed(1)} C${c1x.toFixed(1)},${y1.toFixed(1)} ${c2x.toFixed(1)},${y2.toFixed(1)} ${x2.toFixed(1)},${y2.toFixed(1)}`,
      mx: (x1 + 3 * c1x + 3 * c2x + x2) / 8, my: (y1 + 3 * y1 + 3 * y2 + y2) / 8
    };
  });
}

function renderArch() {
  const g = archGraphCur;
  const layersG = document.getElementById('archLayersGroup');
  const edgesG = document.getElementById('archEdgesGroup');
  const cardsG = document.getElementById('archCardsGroup');
  const stats = document.getElementById('archStats');
  if (!layersG || !edgesG || !cardsG || !archInspector) return;
  if (!g || !(g.layers || []).length) {
    layersG.innerHTML = ''; edgesG.innerHTML = ''; cardsG.innerHTML = '';
    archLayoutCache = null;
    if (stats) stats.textContent = '';
    archInspector.textContent = g && g.error ? tx('arch_failed', { error: g.error }) : tx('arch_empty');
    return;
  }
  archEnsureExpanded(g);
  const P = archComputeLayout(g);
  archLayoutCache = P;

  let lh = '';
  Object.values(P.layers).forEach(L => {
    const acc = L.layer.accent || 'var(--acc)';
    lh += `<rect x="${L.x}" y="${L.y}" width="${L.w}" height="${L.h}" rx="16" fill="${esc(acc)}" fill-opacity="0.06" stroke="${esc(acc)}" stroke-opacity="0.42" stroke-width="1.2"/>`;
    lh += `<text class="arch-t-layer" x="${L.x + 20}" y="${L.y + 27}" fill="${esc(acc)}">${esc(L.layer.title)}</text>`;
    lh += `<text class="arch-t-sub" x="${L.x + 20}" y="${L.y + 45}">${esc(archClip(L.layer.subtitle, 70))}</text>`;
    lh += `<text class="arch-t-badge" x="${L.x + L.w - 20}" y="${L.y + 27}" fill="${esc(acc)}">${esc(L.layer.badge)}</text>`;
  });
  layersG.innerHTML = lh;

  const edges = archComputeEdges(g, P);
  let eh = '';
  edges.forEach(e => {
    const dashed = e.style === 'dashed';
    const col = dashed ? 'var(--warn)' : 'var(--pri)';
    eh += `<path class="arch-edge ${dashed ? 'dashed' : 'solid'}" d="${e.d}" stroke="${col}" marker-end="url(#${dashed ? 'archArrowDashed' : 'archArrowSolid'})"/>`;
    if (e.label) {
      const w = Math.max(34, e.label.length * 6.6 + 16);
      eh += `<rect x="${(e.mx - w / 2).toFixed(1)}" y="${(e.my - 9).toFixed(1)}" width="${w.toFixed(1)}" height="18" rx="9" fill="var(--bg-deep)" stroke="${col}" stroke-opacity="0.5"/>`;
      eh += `<text class="arch-edge-label" x="${e.mx.toFixed(1)}" y="${(e.my + 3.6).toFixed(1)}">${esc(e.label)}</text>`;
    }
  });
  edgesG.innerHTML = eh;

  let ch = '';
  Object.values(P.cards).forEach(Cd => {
    const c = Cd.card;
    const open = archExpandedCards.has(c.id);
    const kids = c.children || [];
    ch += `<g class="arch-card" data-card-id="${esc(c.id)}">`;
    ch += `<rect class="arch-card-rect${archFocusedCard === c.id ? ' arch-card-target' : ''}" x="${Cd.x}" y="${Cd.y}" width="${Cd.w}" height="${Cd.h}" rx="12"/>`;
    ch += `<circle cx="${Cd.x + 18}" cy="${Cd.y + 25}" r="5" fill="${archStatusColor(c.status)}" filter="url(#archGlow)"/>`;
    ch += `<text class="arch-t-title" x="${Cd.x + 34}" y="${Cd.y + 22}">${esc(archClip(c.title, 34))}</text>`;
    ch += `<text class="arch-t-sub" x="${Cd.x + 34}" y="${Cd.y + 40}">${esc(archClip(c.subtitle, 62))}</text>`;
    ch += `<text class="arch-t-badge" x="${Cd.x + Cd.w - 54}" y="${Cd.y + 22}">${esc(archClip(c.badge, 20))}</text>`;
    if (kids.length) {
      ch += `<text class="arch-t-badge" style="fill:var(--mut);font-weight:400" x="${Cd.x + Cd.w - 54}" y="${Cd.y + 40}">${esc(tx('arch_items', { n: kids.length }))}</text>`;
      ch += `<rect class="arch-hit" data-card-toggle="${esc(c.id)}" x="${Cd.x}" y="${Cd.y}" width="${Cd.w}" height="${ARCH.CH}" rx="12"/>`;
      ch += `<g class="arch-toggle" data-card-toggle="${esc(c.id)}"><rect x="${Cd.x + Cd.w - 40}" y="${Cd.y + 13}" width="26" height="24" rx="7"/><text x="${Cd.x + Cd.w - 27}" y="${Cd.y + 30}">${open ? '−' : '+'}</text></g>`;
    }
    if (open) {
      archCardRows(c).forEach((row, i) => {
        const ry = Cd.y + ARCH.CH + 6 + i * ARCH.ROWH;
        if (row.group) {
          const { key, label, children } = row.group;
          ch += `<g class="arch-subdomain" role="button" tabindex="0" aria-expanded="${row.expanded}" data-group-card="${esc(c.id)}" data-group-key="${esc(key)}">`;
          ch += `<rect x="${Cd.x + 8}" y="${ry}" width="${Cd.w - 16}" height="${ARCH.ROWH - 3}" rx="6"/>`;
          ch += `<text x="${Cd.x + 18}" y="${ry + 15}">${row.expanded ? '▾' : '▸'} ${esc(archClip(label, 44))} (${children.length})</text></g>`;
          return;
        }
        const k = row.child;
        const indent = row.nested ? 12 : 0;
        const sel = archSelChild === k.id;
        ch += `<rect class="arch-child-hit ${sel ? 'sel' : ''}" data-child="${esc(k.id)}" x="${Cd.x + 8}" y="${ry}" width="${Cd.w - 16}" height="${ARCH.ROWH - 3}" rx="6"/>`;
        ch += `<g class="arch-child"><circle cx="${Cd.x + 22 + indent}" cy="${ry + 11}" r="3.4" fill="${archStatusColor(k.status)}" pointer-events="none"/>`;
        ch += `<text class="arch-t-child" x="${Cd.x + 34 + indent}" y="${ry + 15}">${esc(archClip(k.label, 46))}</text>`;
        ch += `<text class="arch-t-badge" style="font-weight:400" x="${Cd.x + Cd.w - 18}" y="${ry + 15}">${esc(archClip(k.badge, 22))}</text></g>`;
      });
    }
    ch += `</g>`;
  });
  cardsG.innerHTML = ch;

  const st = g.stats || {};
  if (stats) stats.textContent = tx('arch_stats', { l: g.layers.length, c: st.components ?? 0, sl: st.skills_lit ?? 0, st: st.skills_total ?? 0 });
  renderArchInspector();
}

function archFindChild(id) {
  for (const c of archAllCards(archGraphCur)) {
    for (const k of (c.children || [])) if (k.id === id) return { card: c, child: k };
  }
  return null;
}

function renderArchInspector() {
  if (!archInspector) return;
  const hit = archSelChild ? archFindChild(archSelChild) : null;
  if (!hit) { archInspector.textContent = uiT('arch.inspector_hint'); return; }
  const k = hit.child;
  archInspector.innerHTML =
    `<b>${esc(k.label)}</b> · ${esc(tx('arch_kind'))} <span class="mono">${esc(k.kind)}</span> · ${esc(tx('arch_status'))} <span class="mono">${esc(k.status)}</span> · <span class="mono">${esc(k.badge)}</span><br/>` +
    `${esc(tx('arch_path'))}: <span class="mono">${esc(k.path || hit.card.title)}</span> — ${esc(k.detail || '')}`;
}

function applyArchView() {
  archSceneEl?.setAttribute('transform', `translate(${archView.x.toFixed(1)},${archView.y.toFixed(1)}) scale(${archView.k.toFixed(4)})`);
}

function archFitView() {
  const P = archLayoutCache;
  if (!P || !archVp) return;
  const vw = archVp.clientWidth, vh = archVp.clientHeight;
  if (!vw || !vh) return;
  const pad = 36;
  const k = Math.max(0.12, Math.min((vw - pad * 2) / P.width, (vh - pad * 2) / P.height, 1.1));
  archView = { k, x: (vw - P.width * k) / 2, y: Math.max(pad / 2, (vh - P.height * k) / 2) };
  applyArchView();
}

function centerArchCard(id) {
  if (!archAllCards(archGraphCur).some(card => card.id === id)) return;
  archEnsureExpanded(archGraphCur);
  if (!archExpandedCards.has(id)) archCollapsedGroups.delete(id);
  archExpandedCards.add(id);
  archFocusedCard = id;
  renderArch();
  const card = archLayoutCache?.cards[id];
  if (!card || !archVp?.clientWidth || !archVp.clientHeight) return;
  const vw = archVp.clientWidth, vh = archVp.clientHeight;
  const k = Math.max(0.12, Math.min(1.2, (vw - 64) / card.w, (vh - 52) / card.h));
  archView = { k, x: vw / 2 - (card.x + card.w / 2) * k, y: vh / 2 - (card.y + card.h / 2) * k };
  applyArchView();
}

function toggleArchCard(id) {
  archEnsureExpanded(archGraphCur);
  if (archExpandedCards.has(id)) {
    archExpandedCards.delete(id);
    if (archFocusedCard === id) archFocusedCard = null;
  } else {
    archCollapsedGroups.delete(id);
    archExpandedCards.add(id);
  }
  renderArch();
}
function toggleArchGroup(cardId, groupKey) {
  const card = archAllCards(archGraphCur).find(item => item.id === cardId);
  if (!card || !archExpandedCards.has(cardId) || !archCardRows(card).some(row => row.group?.key === groupKey)) return;
  if (!archCollapsedGroups.has(cardId)) archCollapsedGroups.set(cardId, new Set());
  const groups = archCollapsedGroups.get(cardId);
  if (groups.has(groupKey)) groups.delete(groupKey);
  else {
    groups.add(groupKey);
    const selection = card.children.find(child => child.id === archSelChild);
    if (selection && (selection.group || 'overview') === groupKey) archSelChild = null;
  }
  renderArch();
}
function archExpandAll() {
  archCollapsedGroups.clear();
  archExpandedCards = new Set(archAllCards(archGraphCur).map(c => c.id));
  renderArch();
}
function archCollapseAll() {
  archCollapsedGroups.clear();
  archExpandedCards = new Set();
  archFocusedCard = null;
  renderArch();
}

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
  const previousTab = blueprintState.tab;
  blueprintReadState = 'scanning';
  renderBlueprintReadState();
  const refreshed = await fetchArchGraph();
  if (refreshed === null) return false;
  blueprintReadState = refreshed ? 'updated' : 'stale';
  if (archMaskEl?.classList.contains('open')) {
    renderBlueprint();
    if (previousTab !== 'topology' && blueprintState.tab === 'topology') archFitView();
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
  if (blueprintState.tab === 'topology' && !archFocusedCard) archFitView();
  if (isLive()) await reloadArchGraph();
}

function closeArchModal(restoreFocus = true) {
  pathView.stop();
  clearTimeout(bpTreeTimer);
  bpTechnical = false;
  bpSelection = '';
  if (!archMaskEl) return;
  archMaskEl.classList.remove('open');
  archMaskEl.setAttribute('aria-hidden', 'true');
  if (restoreFocus) document.getElementById('archLaunchBtn')?.focus();
}

document.getElementById('archSvg')?.addEventListener('click', (ev) => {
  if (archDragMoved) return;
  const group = ev.target.closest('[data-group-key]');
  if (group) { toggleArchGroup(group.dataset.groupCard, group.dataset.groupKey); return; }
  const tgl = ev.target.closest('[data-card-toggle]');
  if (tgl) { toggleArchCard(tgl.getAttribute('data-card-toggle')); return; }
  const kid = ev.target.closest('[data-child]');
  if (kid) { archSelChild = kid.getAttribute('data-child'); renderArch(); }
});

document.getElementById('archSvg')?.addEventListener('keydown', (ev) => {
  if (ev.key !== 'Enter' && ev.key !== ' ') return;
  const group = ev.target.closest('[data-group-key]');
  if (!group) return;
  ev.preventDefault();
  const { groupCard, groupKey } = group.dataset;
  toggleArchGroup(groupCard, groupKey);
  [...ev.currentTarget.querySelectorAll('[data-group-key]')].find(node =>
    node.dataset.groupCard === groupCard && node.dataset.groupKey === groupKey)?.focus();
});

archVp?.addEventListener('wheel', (ev) => {
  ev.preventDefault();
  const r = archVp.getBoundingClientRect();
  const mx = ev.clientX - r.left, my = ev.clientY - r.top;
  const nk = Math.min(2.6, Math.max(0.12, archView.k * Math.exp(-ev.deltaY * 0.0012)));
  archView.x = mx - (mx - archView.x) * (nk / archView.k);
  archView.y = my - (my - archView.y) * (nk / archView.k);
  archView.k = nk;
  applyArchView();
}, { passive: false });

(function bindArchPan() {
  let drag = null;
  archVp?.addEventListener('mousedown', (ev) => {
    if (ev.button !== 0) return;
    drag = { sx: ev.clientX, sy: ev.clientY, ox: archView.x, oy: archView.y };
    archDragMoved = false;
  });
  window.addEventListener('mousemove', (ev) => {
    if (!drag) return;
    const dx = ev.clientX - drag.sx, dy = ev.clientY - drag.sy;
    if (Math.abs(dx) + Math.abs(dy) > 4) { archDragMoved = true; archVp.classList.add('drag'); }
    if (archDragMoved) { archView.x = drag.ox + dx; archView.y = drag.oy + dy; applyArchView(); }
  });
  window.addEventListener('mouseup', () => {
    if (!drag) return;
    drag = null;
    archVp.classList.remove('drag');
    setTimeout(() => { archDragMoved = false; }, 0);
  });
})();

window.addEventListener('resize', () => {
  if (!archMaskEl?.classList.contains('open') || blueprintState.tab !== 'topology') return;
  if (archFocusedCard) centerArchCard(archFocusedCard); else archFitView();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && archMaskEl?.classList.contains('open') && !dismissBlueprintDrawer()) closeArchModal();
});

adoptLangBundle();
applyLang();
if (isLive()) { refreshSkills(); }
