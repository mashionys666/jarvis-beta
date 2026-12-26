
/* === 3. 模型与账号配置中心 + 实时概览热同步 + 无痕彩蛋校验 === */
const authMask = document.getElementById('authMask');
const authBox = document.getElementById('authBox');
const devVerifyMask = document.getElementById('devVerifyMask');
const devVerifyBox = document.getElementById('devVerifyBox');
const cfgMask = document.getElementById('cfgMask');
const cfgBody = document.getElementById('cfgBody');
const cfgToast = document.getElementById('cfgToast');

let CFG_STATE = null;
let activeCfgTab = 'providers';
let editingCustom = null;
let responseStyleSaving = false;
let rewriteModeSaving = false;
let rewriteModeRequest = 0;
const expandedBoundAccounts = new Set();
let draftRoutingSlots = {};
let routingDraftDirty = false;
let routingDraftVersion = 0;
let toastTimer = null;
let oauthPollTimer = null;
let pendingUnlockCallback = null;

const UI_TERM_MAP = [
  [/\u7194\u65ad\u9700\u91cd\u767b/g, '需重新登录'],
  [/\u7194\u65ad/g, '限流保护'],
  [/\u6c34\u95f8/g, '备用额度'],
  [/pbkdf\x32/gi, '单向哈希']
];
function cleanUiTerm(s) {
  let out = String(s ?? '');
  for (const [re, dst] of UI_TERM_MAP) out = out.replace(re, dst);
  return out;
}

// 服务端在线模式下启用轻量心跳、关窗自动退出与页面加载实时模型对齐
if (DATA.liveServer && location.protocol.startsWith('http')) {
  const sendPing = () => fetch('/api/ping', { method: 'POST', keepalive: true }).catch(() => {});
  setInterval(sendPing, 15000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) { sendPing(); refreshLiveActivity(); }
  });
  window.addEventListener('pagehide', () => {
    if (navigator.sendBeacon) navigator.sendBeacon('/api/window-closed', '1');
  });
  hydrateLiveOverview();
  setInterval(() => {
    if (document.hidden) return;
    if (inDrawer('router')) void hydrateLiveOverview(true);
    if (cfgMask.classList.contains('open') && activeCfgTab === 'providers') void refreshRewriteMode();
    refreshLiveActivity();
  }, 15000);
}

function refreshLiveActivity() {
  void apiCall('/api/overview?activity=1').then(({ ok, data }) => {
    if (!ok) return setAgendaActivity(null);
    setAgendaActivity(data.overview?.activity ?? null);
    setToolActivity(data.overview?.recent_tool_calls);
    syncOverviewTheme(data.overview);
  }).catch(() => setAgendaActivity(null));
}

async function hydrateLiveOverview(quotaOnly = false) {
  try {
    const resp = await fetch(quotaOnly ? '/api/overview?quota=1' : '/api/overview', {
      method: 'GET',
      credentials: 'same-origin',
      headers: { 'X-Cockpit-Req': '1' }
    });
    if (!resp.ok) return;
    const body = await resp.json();
    if (body && body.ok && body.overview) {
      if (!quotaOnly) {
        applyOverviewSnapshot(body.overview);
      } else if (body.overview.agy_quota) {
        DATA.agy_quota = body.overview.agy_quota;
        if (inDrawer('router')) renderAgyQuota();
      }
    }
  } catch (_) {}
}

function applyOverviewSnapshot(ov) {
  if (!ov || typeof ov !== 'object') return;
  syncOverviewTheme(ov);
  if (isLive() && typeof ov.agent_name === 'string') applyIdentityBrand(ov.agent_name);
  if (isLive()) tourOverview(ov);
  DATA.overview = {
    ...DATA.overview, any_provider_connected: ov.any_provider_connected,
    connected_providers: ov.connected_providers, slots: ov.slots, model_short: ov.model_short
  };
  if (ov.memory_tree) {
    DATA.memoryTree = ov.memory_tree;
  }
  if (ov.agy_quota && typeof ov.agy_quota === 'object') {
    DATA.agy_quota = ov.agy_quota;
  }
  if (typeof ov.scanned_at === 'string') DATA.scannedAt = ov.scanned_at;
  if (ov.next_reminder === null || typeof ov.next_reminder === 'string') DATA.nextReminder = ov.next_reminder;
  setAgendaActivity(ov.activity);
  if (Array.isArray(ov.recent_tool_calls)) setToolActivity(ov.recent_tool_calls);
  refreshStageOverview();
  window.syncStageAnimation?.();
  updateIgnition();
  if (inDrawer('router')) {
    const prevSim = document.getElementById('simBox')?.value || '';
    renderRouterDrawerBody(prevSim);
  } else if (inDrawer('memory')) {
    renderMemoryTreeExtra(DATA.memoryTree);
  }
}

function applyNewCfgState(newState) {
  if (!newState) return;
  CFG_STATE = newState;
  if (!routingDraftDirty) syncDraftSlotsFromState();
  if (isLive() && newState.overview) {
    applyOverviewSnapshot({ ...DATA.overview, ...newState.overview });
    void hydrateLiveOverview();
    if (newState.overview.any_provider_connected) void refreshSkills();
  }
}

function showCfgToast(msg, ok = true) {
  if (!cfgToast) return;
  cfgToast.className = 'cfg-toast ' + (ok ? 'ok' : 'err');
  cfgToast.innerHTML = `<span>${ok ? '✓ ' : '⚠ '}${esc(msg)}</span><button class="cbtn" style="padding:2px 8px;font-size:11px;" onclick="cfgToast.style.display='none'">关闭</button>`;
  cfgToast.style.display = 'flex';
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { cfgToast.style.display = 'none'; }, 6000);
}

async function wakeDesktopHud() {
  try {
    const { ok, data } = await apiCall('/api/hud/wake', 'POST', {});
    if (!ok) throw new Error(data.error || 'HUD launch failed');
  } catch (err) { showCfgToast(err.message, false); }
}

function openBlackbox() {
  return ensureUnlockedThen(async () => {
    try {
      const result = await apiCall('/api/hud/blackbox', 'POST', {});
      if (result.ok) return;
    } catch { /* never surface local paths or IPC details */ }
    showCfgToast(overviewText('blackbox_unavailable'), false);
  });
}

async function apiCall(path, method = 'GET', bodyObj = null) {
  const opts = {
    method,
    credentials: 'same-origin',
    headers: { 'X-Cockpit-Req': '1' }
  };
  if (bodyObj !== null) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(bodyObj);
  }
  const resp = await fetch(path, opts);
  let data = {};
  try { data = await resp.json(); } catch (_) {}
  if (resp.status === 401 && ['/api/skills/save', '/api/skills/probe'].includes(path)) {
    await ensureUnlockedThen(async () => { await refreshSkills(); });
    throw new Error(data.error || '会话已锁定，请重新验证管理密码');
  }
  const needsUnlock = ['/api/config/', '/api/lineage/', '/api/identity/'].some(prefix => path.startsWith(prefix))
    || (path === '/api/style/rewrite' && method === 'POST');
  if (resp.status === 401 && path !== '/api/config/net-probe' && needsUnlock) {
    if (activeCfgTab === 'ledger') clearLedgerView();
    cfgMask.classList.remove('open');
    devVerifyMask.classList.remove('open');
    await ensureUnlockedThen(path.startsWith('/api/lineage/') ? openDevVerifyModal : loadConfigStateAndOpen);
    throw new Error(data.error || '会话已锁定，请重新验证管理密码');
  }
  return { status: resp.status, ok: resp.ok && data.ok !== false, data };
}

async function ensureUnlockedThen(actionFn) {
  if (!DATA.liveServer || location.protocol === 'file:') {
    authBox.innerHTML = `
      <div class="auth-title">请通过总览桌面入口打开</div>
      <div class="auth-sub">
        当前浏览的是离线静态快照（<code>file://</code>），不包含任何密钥与写入接口。<br/><br/>
        请在桌面悬浮窗点击「<b>总览</b>」按钮（或运行 <code>py -3 jarvis_ctl.py cockpit</code>）进入实时管理模式。
      </div>
      <div style="display:flex;justify-content:flex-end;">
        <button class="cbtn pri" onclick="authMask.classList.remove('open')">知道了</button>
      </div>`;
    authMask.classList.add('open');
    return;
  }

  try {
    const { data } = await apiCall('/api/auth/status');
    if (data.overview) applyOverviewSnapshot(data.overview);
    if (data.unlocked) {
      await actionFn();
      return;
    }
    pendingUnlockCallback = actionFn;
    renderAuthModal(Boolean(data.initialized), Number(data.locked_sec || 0));
  } catch (err) {
    authBox.innerHTML = `
      <div class="auth-title">本机配置服务未响应</div>
      <div class="auth-sub">请从桌面悬浮窗重新点击「总览」启动本机微服务。（${esc(err.message)}）</div>
      <div style="display:flex;justify-content:flex-end;"><button class="cbtn" onclick="authMask.classList.remove('open')">关闭</button></div>`;
    authMask.classList.add('open');
  }
}

async function openConfigCenter(targetTab = null) {
  closeDrawer();
  if (targetTab) activeCfgTab = targetTab;
  await ensureUnlockedThen(loadConfigStateAndOpen);
}

function renderAuthModal(initialized, lockedSec = 0) {
  if (!initialized) {
    authBox.innerHTML = `
      <div class="auth-title">首次使用 · 设置本机管理密码</div>
      <div class="auth-sub">新建一个只用于这台电脑的密码，保护 Jarvis 的账号和密钥设置。请勿输入 AI 账号的登录密码。</div>
      <label class="cfg-lbl">设置管理密码（至少 4 位）</label>
      <input type="password" id="setupPw1" autocomplete="new-password" class="cfg-inp" onkeydown="if(event.key==='Enter')document.getElementById('setupPw2').focus()" placeholder="输入管理密码…" style="margin-bottom:10px;"/>
      <label class="cfg-lbl">再次确认密码</label>
      <input type="password" id="setupPw2" autocomplete="new-password" class="cfg-inp" placeholder="再次输入确认…" style="margin-bottom:12px;" onkeydown="if(event.key==='Enter')submitSetupPw()"/>
      <div class="test-res err" id="authErrBox" role="alert" style="display:none;margin-bottom:10px;"></div>
      <div style="display:flex;justify-content:flex-end;gap:8px;">
        <button class="cbtn" onclick="pendingUnlockCallback=null;authMask.classList.remove('open');authBox.replaceChildren()">取消</button>
        <button class="cbtn pri" onclick="submitSetupPw()">保存并继续</button>
      </div>`;
    authMask.classList.add('open');
    setTimeout(() => document.getElementById('setupPw1')?.focus(), 50);
  } else {
    const lockHint = lockedSec > 0 ? `<div class="test-res err" style="display:block;margin-bottom:10px;">错误次数过多，请等待 ${lockedSec} 秒后再试</div>` : '';
    authBox.innerHTML = `
      <div class="auth-title">验证本机管理密码</div>
      <div class="auth-sub">请输入本机管理密码以继续操作。</div>
      ${lockHint}
      <input type="password" id="loginPwInput" class="cfg-inp" placeholder="输入管理密码并按回车…" style="margin-bottom:12px;" onkeydown="if(event.key==='Enter')submitLoginPw()"/>
      <div class="test-res err" id="authErrBox" role="alert" style="display:none;margin-bottom:10px;"></div>
      <div style="display:flex;justify-content:flex-end;gap:8px;">
        <button class="cbtn" onclick="pendingUnlockCallback=null;authMask.classList.remove('open');authBox.replaceChildren()">取消</button>
        <button class="cbtn pri" onclick="submitLoginPw()">确认解锁 →</button>
      </div>`;
    authMask.classList.add('open');
    setTimeout(() => document.getElementById('loginPwInput')?.focus(), 50);
  }
}

async function submitSetupPw() {
  const p1 = (document.getElementById('setupPw1')?.value || '').trim();
  const p2 = (document.getElementById('setupPw2')?.value || '').trim();
  const errEl = document.getElementById('authErrBox');
  if (p1.length < 4) { errEl.textContent = '密码至少需要 4 位字符'; errEl.style.display = 'block'; return; }
  if (p1 !== p2) { errEl.textContent = '两次输入的密码不一致'; errEl.style.display = 'block'; return; }
  const { ok, data } = await apiCall('/api/auth/setup', 'POST', { password: p1 });
  if (!ok) { errEl.textContent = data.error || '设置失败'; errEl.style.display = 'block'; return; }
  authMask.classList.remove('open');
  authBox.replaceChildren();
  const cb = pendingUnlockCallback;
  pendingUnlockCallback = null;
  if (cb) await cb();
  else await loadConfigStateAndOpen();
}

async function submitLoginPw() {
  const pw = document.getElementById('loginPwInput')?.value || '';
  const errEl = document.getElementById('authErrBox');
  const { ok, data } = await apiCall('/api/auth/login', 'POST', { password: pw });
  if (!ok) { errEl.textContent = data.error || '密码验证未通过'; errEl.style.display = 'block'; return; }
  authMask.classList.remove('open');
  authBox.replaceChildren();
  const cb = pendingUnlockCallback;
  pendingUnlockCallback = null;
  if (cb) await cb();
  else await loadConfigStateAndOpen();
}

/* ---------------- 左上角 J.A.R.V.I.S. 无痕 7 连击隐藏校验窗 ---------------- */
const brandTitleEl = document.getElementById('brandTitle');
let brandClickTimes = [];
let devVerifyState = {
  enrolled: false,
  verified: false,
  statusLabel: '',
  enrollChallenge: '',
  rebindExpanded: false,
  pendingQrSvg: '',
  pendingSecret: '',
  feedbackOk: true,
  feedbackMsg: ''
};

if (brandTitleEl) {
  brandTitleEl.addEventListener('click', () => {
    const now = performance.now();
    brandClickTimes = brandClickTimes.filter(t => (now - t) <= 2500);
    brandClickTimes.push(now);
    if (brandClickTimes.length >= 7) {
      brandClickTimes = [];
      closeDrawer();
      ensureUnlockedThen(openDevVerifyModal);
    }
  });
}

function devVerifyText(text) {
  return String(text || '').replace(/动态口令[验]证器|\b2[F]A\b/gi, '两步验证');
}

async function openDevVerifyModal() {
  try {
    const { ok, data } = await apiCall('/api/lineage/status');
    if (ok) {
      devVerifyState.enrolled = Boolean(data.enrolled || data.totp_bound);
      devVerifyState.verified = Boolean(data.verified || data.creator_verified);
      devVerifyState.statusLabel = devVerifyText(data.status_label);
      devVerifyState.enrollChallenge = data.enroll_challenge || '';
      applyTheme(devVerifyState.verified ? 'sovereign' : 'standard');
    }
  } catch (_) {}
  devVerifyState.feedbackMsg = '';
  renderDevVerifyModal();
  devVerifyMask.classList.add('open');
}

async function refreshDevChallenge() {
  try {
    const { ok, data } = await apiCall('/api/lineage/challenge', 'POST', {});
    if (ok && data.challenge) {
      devVerifyState.enrollChallenge = data.challenge;
      renderDevVerifyModal();
    }
  } catch (_) {}
}

function closeDevVerifyModal() {
  devVerifyState.pendingQrSvg = '';
  devVerifyState.pendingSecret = '';
  devVerifyState.rebindExpanded = false;
  devVerifyMask.classList.remove('open');
}

function renderDevVerifyModal() {
  if (!devVerifyBox) return;
  const stBadgeCls = devVerifyState.enrolled ? 'ok' : 'warn';
  const stBadgeTxt = devVerifyState.statusLabel || (devVerifyState.enrolled ? '两步验证已启用' : '两步验证未启用');
  const fbHtml = devVerifyState.feedbackMsg
    ? `<div class="test-res ${devVerifyState.feedbackOk ? 'ok' : 'err'}" style="display:block;margin-bottom:10px;">${esc(devVerifyState.feedbackMsg)}</div>`
    : '';

  let bodyHtml = '';
  if (devVerifyState.pendingQrSvg) {
    bodyHtml = `
      <div class="d-desc" style="margin-bottom:6px;">请使用手机 Authenticator 扫描下方二维码，并输入生成的 6 位动态码完成绑定：</div>
      <div class="qr-frame">${devVerifyState.pendingQrSvg}</div>
      <div class="mono" style="font-size:11px;color:var(--mut);text-align:center;margin-bottom:10px;word-break:break-all;">手动密钥：${esc(devVerifyState.pendingSecret)}</div>
      <div style="display:flex;gap:8px;">
        <input class="cfg-inp mono" id="dvConfirmCode" maxlength="6" placeholder="输入 6 位动态码…" onkeydown="if(event.key==='Enter')submitDevConfirm()"/>
        <button class="cbtn pri" style="white-space:nowrap;" onclick="submitDevConfirm()">确认绑定</button>
      </div>`;
  } else if (devVerifyState.enrolled) {
    const rebindSection = devVerifyState.rebindExpanded ? `
      <div style="margin-top:12px;padding-top:10px;border-top:1px dashed var(--bd);">
        <label class="cfg-lbl">更换验证器设备（输入原验证器当前 6 位动态码或 jseal1: 根钥印章）</label>
        <div style="display:flex;gap:8px;">
          <input class="cfg-inp mono" id="dvRebindCurCode" maxlength="200" placeholder="当前 6 位动态码或 jseal1:…"/>
          <button class="cbtn" style="white-space:nowrap;" onclick="startDevEnroll(true)">生成新二维码</button>
        </div>
      </div>` : `
      <div style="margin-top:10px;display:flex;justify-content:space-between;align-items:center;">
        <button class="cbtn" style="font-size:11.5px;padding:4px 10px;" onclick="devVerifyState.rebindExpanded=true;renderDevVerifyModal()">更换验证器设备</button>
        <span style="font-size:11px;color:var(--mut);">持续至撤销或进程退出</span>
      </div>`;

    bodyHtml = `
      <label class="cfg-lbl">输入手机验证器上的 6 位动态码</label>
      <div style="display:flex;gap:8px;">
        <input class="cfg-inp mono" id="dvVerifyCode" maxlength="200" placeholder="6 位动态码…" onkeydown="if(event.key==='Enter')submitDevVerify()"/>
        <button class="cbtn ok" style="white-space:nowrap;" onclick="submitDevVerify()">校验动态码</button>
      </div>
      ${rebindSection}`;
  } else {
    const chal = devVerifyState.enrollChallenge || '';
    const cmdStr = chal ? `py -3 jarvis_ctl.py lineage --authorize-enroll ${chal}` : 'py -3 jarvis_ctl.py lineage --authorize-enroll';
    bodyHtml = `
      <div class="d-desc" style="margin-bottom:8px;">首次绑定须凭原作者离线 Ed25519 根私钥签发授权印章（防止非本人设备抢绑）：</div>
      <div class="d-card" style="padding:8px 10px;margin-bottom:10px;">
        <div class="cfg-row" style="margin-bottom:4px;">
          <span style="font-size:11px;color:var(--mut);">一次性绑定挑战码（5 分钟有效）</span>
          <button class="cbtn" style="padding:2px 8px;font-size:11px;" onclick="refreshDevChallenge()">刷新挑战</button>
        </div>
        <div class="mono" style="font-size:11px;color:var(--pri);word-break:break-all;">${esc(cmdStr)}</div>
      </div>
      <label class="cfg-lbl">粘贴原作者根私钥签发的 jseal1: 授权印章</label>
      <div style="display:flex;gap:8px;">
        <input class="cfg-inp mono" id="dvRootSealInput" placeholder="jseal1:chal:…" onkeydown="if(event.key==='Enter')startDevEnroll(false)"/>
        <button class="cbtn pri" style="white-space:nowrap;" onclick="startDevEnroll(false)">核验并生成二维码</button>
      </div>`;
  }

  devVerifyBox.innerHTML = `
    <div class="cfg-row" style="margin-bottom:6px;">
      <div class="auth-title" style="margin:0;">身份校验（两步验证）</div>
      <span class="tag ${stBadgeCls}">${esc(stBadgeTxt)}</span>
    </div>
    <div class="auth-sub" style="margin-bottom:12px;">仅用于原作者归属印记与老搭档交流语态共鸣；每个实例的当前使用者（Boss）始终保有最高控制与定制权。</div>
    ${fbHtml}
    ${bodyHtml}
    <div style="display:flex;justify-content:flex-end;margin-top:14px;">
      <button class="cbtn" onclick="closeDevVerifyModal()">关闭</button>
    </div>`;
}

async function startDevEnroll(isRebind) {
  const curCode = isRebind ? (document.getElementById('dvRebindCurCode')?.value || '').trim() : '';
  const authSeal = isRebind ? '' : (document.getElementById('dvRootSealInput')?.value || '').trim();
  const { ok, data } = await apiCall('/api/lineage/enroll', 'POST', { current_code: curCode, auth_seal: authSeal });
  if (!ok) {
    devVerifyState.feedbackOk = false;
    devVerifyState.feedbackMsg = data.error || '无法生成绑定二维码';
    renderDevVerifyModal();
    return;
  }
  devVerifyState.pendingQrSvg = data.qr_svg || '';
  devVerifyState.pendingSecret = data.secret_b32 || '';
  devVerifyState.feedbackMsg = '';
  renderDevVerifyModal();
}

async function submitDevConfirm() {
  const code = (document.getElementById('dvConfirmCode')?.value || '').trim();
  const { ok, data } = await apiCall('/api/lineage/confirm', 'POST', { code });
  if (!ok) {
    devVerifyState.feedbackOk = false;
    devVerifyState.feedbackMsg = data.error || '动态码校验未通过';
    renderDevVerifyModal();
    return;
  }
  devVerifyState.pendingQrSvg = '';
  devVerifyState.pendingSecret = '';
  devVerifyState.rebindExpanded = false;
  devVerifyState.enrolled = true;
  devVerifyState.verified = true;
  devVerifyState.statusLabel = '两步验证已启用 · 当前会话已校验';
  devVerifyState.feedbackOk = true;
  devVerifyState.feedbackMsg = devVerifyText(data.message) || '两步验证绑定成功';
  applyTheme('sovereign');
  void hydrateLiveOverview();
  renderDevVerifyModal();
}

async function submitDevVerify() {
  const code = (document.getElementById('dvVerifyCode')?.value || '').trim();
  const { ok, data } = await apiCall('/api/lineage/verify', 'POST', { code });
  devVerifyState.feedbackOk = ok;
  devVerifyState.feedbackMsg = ok ? (data.message || '开发者身份校验通过') : (data.error || '动态码校验未通过');
  if (ok) {
    devVerifyState.verified = true;
    devVerifyState.statusLabel = '两步验证已启用 · 当前会话已校验';
    applyTheme('sovereign');
    void hydrateLiveOverview();
  }
  renderDevVerifyModal();
}

/* ---------------- 配置中心主体逻辑 ---------------- */
async function loadConfigStateAndOpen() {
  const { ok, data } = await apiCall('/api/config/state');
  if (!ok || !data.state) throw new Error(data.error || uiT('accounts.needs_check'));
  applyNewCfgState(data.state);
  cfgMask.classList.add('open');
  switchCfgTab(activeCfgTab);
  if (hasRunningOauth(CFG_STATE.oauth_flows)) startOauthProgressPolling();
  return true;
}

function syncDraftSlotsFromState() {
  draftRoutingSlots = JSON.parse(JSON.stringify((CFG_STATE && CFG_STATE.effective_slots) || {}));
}

function closeCfgModal() {
  if (activeCfgTab === 'ledger') clearLedgerView();
  if (typeof stopTourWait === 'function') stopTourWait();
  cfgMask.classList.remove('open');
  stopOauthProgressPolling();
}

async function lockAndCloseCfg() {
  await apiCall('/api/auth/logout', 'POST', {});
  CFG_STATE = null;
  closeCfgModal();
}

function switchCfgTab(tab) {
  if (activeCfgTab === 'ledger') clearLedgerView();
  if (tab !== 'providers' && typeof stopTourWait === 'function') stopTourWait();
  activeCfgTab = tab;
  document.getElementById('tabBtnProviders')?.classList.toggle('on', tab === 'providers');
  document.getElementById('tabBtnRouting')?.classList.toggle('on', tab === 'routing');
  document.getElementById('tabBtnLedger')?.classList.toggle('on', tab === 'ledger');
  document.getElementById('tabBtnSecurity')?.classList.toggle('on', tab === 'security');
  document.getElementById('tabBtnIdentity')?.classList.toggle('on', tab === 'identity');
  if (tab === 'providers') renderProvidersTab();
  else if (tab === 'routing') renderRoutingTab();
  else if (tab === 'ledger') void renderLedgerTab();
  else if (tab === 'identity') void renderIdentityTab();
  else renderSecurityTab();
}

function renderNetProbeResults(container, checks) {
  const outcomes = ['ok', 'fail', 'warn', 'skipped'];
  const cards = checks.map(check => {
    const status = outcomes.includes(check.status) ? check.status : 'warn';
    const support = check.supports_tools === true ? 'yes' : check.supports_tools === false ? 'no' : 'unknown';
    const tools = uiT('accounts.probe_tools', { support: uiT('accounts.probe_tools_' + support) });
    return `<article class="cfg-net-check cfg-net-${status}">
      <div class="cfg-net-check-title"><strong>${esc(check.label)}</strong><span>${esc(uiT('accounts.probe_' + status))}</span></div>
      <p>${esc(check.message)}</p>
      ${Object.hasOwn(check, 'supports_tools') && status !== 'skipped' ? `<p>${esc(tools)}</p>` : ''}
      ${check.steps?.length ? `<ul>${check.steps.map(step => `<li>${esc(step)}</li>`).join('')}</ul>` : ''}
    </article>`;
  }).join('');
  container.innerHTML = cards ? `<div class="cfg-net-checks">${cards}</div>` : '';
}

function mountNetProbe(container, target = 'all', label = uiT('accounts.probe_run')) {
  if (typeof container === 'string') container = document.getElementById(container);
  if (!container) return;
  if (!container.querySelector('button')) {
    container.innerHTML = `<div class="cfg-net-actions">
      <button type="button" class="cbtn"></button>
      <span class="cfg-inline-status" role="status"></span>
    </div><div class="cfg-net-results"></div>`;
  }
  const button = container.querySelector('button');
  const status = container.querySelector('[role=status]');
  const results = container.querySelector('.cfg-net-results');
  button.textContent = label;
  async function runProbe(canUnlock) {
    button.disabled = true;
    status.textContent = uiT('accounts.probe_running');
    try {
      const { ok, status: code, data } = await apiCall('/api/config/net-probe', 'POST', { target });
      if (code === 401 && canUnlock) {
        status.textContent = '';
        await ensureUnlockedThen(() => runProbe(false));
        return;
      }
      if (!ok || !Array.isArray(data.checks)) throw new Error('Invalid network check response');
      renderNetProbeResults(results, data.checks);
      status.textContent = uiT('accounts.probe_done');
    } catch (_) {
      status.textContent = uiT('accounts.probe_failed');
    } finally {
      button.textContent = uiT('accounts.probe_rerun');
      button.disabled = false;
    }
  }
  button.addEventListener('click', () => void runProbe(true));
}

function renderResultBox(id, res) {
  const el = document.getElementById(id);
  if (!el) return;
  if (res.ok) {
    el.className = 'test-res ok';
    el.textContent = `✓ ${cleanUiTerm(res.detail || ('连通正常 (' + res.latency_ms + ' ms)'))}`;
  } else {
    el.className = 'test-res err';
    el.textContent = `✕ ${cleanUiTerm(res.error || '连接失败')}`;
  }
}

async function runQuickTest(btnEl, resultBoxId, payload) {
  const isApi = !['agy','codex'].includes(payload.provider_id);
  if (isApi && resultBoxId.startsWith('mcResult') && !payload.model) return showCfgToast(uiT('sources.pick'), false);
  if (isApi && !window.confirm(uiT('sources.confirm'))) return;
  const orig = btnEl.innerHTML;
  btnEl.disabled = true;
  btnEl.innerHTML = '测试中…';
  try {
    const { data } = await apiCall('/api/config/provider/test', 'POST', payload);
    renderResultBox(resultBoxId, data);
    if (isApi && !payload.base_url && activeCfgTab === 'providers') {
      if (resultBoxId.startsWith('mcResult')) showCfgToast(data.detail || data.error, data.ok);
      void reloadSourceStatus().catch(() => {});
    }
  } catch (e) {
    renderResultBox(resultBoxId, { ok: false, error: e.message });
  } finally {
    btnEl.disabled = false;
    btnEl.innerHTML = orig;
  }
}

function hasRunningOauth(flows = {}) {
  return Object.values(flows).some(flow => flow?.status === 'running');
}

function stopOauthProgressPolling() {
  clearInterval(oauthPollTimer);
  oauthPollTimer = null;
}

function startOauthProgressPolling() {
  stopOauthProgressPolling();
  let pending = false;
  const timer = setInterval(async () => {
    if (pending || oauthPollTimer !== timer) return;
    pending = true;
    try {
      const { ok, data } = await apiCall('/api/config/oauth/status');
      if (!ok || oauthPollTimer !== timer) return;
      const flows = data.flows || {};
      if (data.state) {
        data.state.oauth_flows = flows;
        applyNewCfgState(data.state);
      }
      if (activeCfgTab === 'providers') renderAccountConnections();
      if (!hasRunningOauth(flows)) {
        stopOauthProgressPolling();
        if (!data.state?.overview && isLive()) void hydrateLiveOverview();
      }
    } catch (_) {
      // The next tick retries a failed status request.
    } finally {
      pending = false;
    }
  }, 2500);
  oauthPollTimer = timer;
}

async function triggerOauthAction(target, btnEl) {
  const orig = btnEl.innerHTML;
  btnEl.disabled = true;
  btnEl.textContent = uiT('accounts.wait');
  try {
    const { ok, data } = await apiCall('/api/config/oauth/launch', 'POST', { target });
    if (data.state) applyNewCfgState(data.state);
    if (ok && data.status === 'running') {
      if (!data.state && CFG_STATE) {
        CFG_STATE.oauth_flows = {
          ...CFG_STATE.oauth_flows,
          [data.target]: { status: data.status, message: data.message },
        };
      }
      if (cfgMask.classList.contains('open')) startOauthProgressPolling();
    } else {
      showCfgToast(cleanUiTerm(data.message || data.error || uiT('accounts.submitted')), ok);
    }
    if (activeCfgTab === 'providers') renderAccountConnections();
  } catch (e) {
    showCfgToast(e.message, false);
  } finally {
    btnEl.disabled = false;
    btnEl.innerHTML = orig;
  }
}

async function copyOauthUrl(url) {
  try {
    await navigator.clipboard.writeText(url);
    showCfgToast('已复制授权链接！请粘贴到 Chrome/Edge 最上方地址栏回车（勿粘进搜索框）', true);
  } catch (_) {
    window.prompt('复制以下授权链接粘贴到浏览器最上方地址栏打开：', url);
  }
}

/* ---------------- Tab 1: 账号与 API 渠道 ---------------- */
function manageSource(ref) {
  if (['codex','agy'].includes(ref)) {
    if (!expandedBoundAccounts.has(ref)) toggleBoundAccountDetail(ref);
    document.getElementById('cfgBoundDrawer_'+ref)?.scrollIntoView({block:'center'});
    return;
  }
  focusApiKeyForm(({domestic:'dom',watergate_openai:'oai',watergate_gemini:'gem'})[ref] || 'other');
}

function focusApiKeyForm(service='dom') {
  const form = document.getElementById('cfgApiKeys');
  if (!form) return;
  form.open = true;
  form.querySelector?.('[data-service="' + service + '"]')?.click();
  form.scrollIntoView({ block: 'start' });
  document.getElementById('bi_' + service + '_key')?.focus({ preventScroll: true });
}

function toggleBoundAccountDetail(targetKey) {
  if (!expandedBoundAccounts.delete(targetKey)) expandedBoundAccounts.add(targetKey);
  renderAccountConnections();
  document.querySelector(`[data-bound-toggle="${targetKey}"]`)?.focus({ preventScroll: true });
}

function renderAccountConnections() {
  const section = document.getElementById('cfgAccountConnections');
  if (!section || !CFG_STATE) return;
  const center = document.getElementById('cfgModelCenter');
  if (center && (!refreshingSources || !center.innerHTML) && !center.querySelector('details[open]')) center.innerHTML = modelCenterHtml();
  const providers = CFG_STATE.builtin_providers || [];
  const accounts = [
    ['codex', 'OpenAI Codex (ChatGPT)', providers.find(p => p.id === 'codex')],
    ['agy', 'Google Antigravity', providers.find(p => p.id === 'agy')],
  ];
  const flows = CFG_STATE.oauth_flows || {};
  const statusView = target => {
    const flow = flows[target];
    if (!flow?.message || flow.status === 'idle') return '';
    const tone = { error: 'err', done: 'ok' }[flow.status] || 'info';
    const copyBtn = (flow.status === 'running' && flow.auth_url)
      ? `<button type="button" class="cbtn" style="padding:3px 9px;font-size:11.5px;" data-oauth-url="${esc(flow.auth_url)}" onclick="copyOauthUrl(this.dataset.oauthUrl)">${esc(uiT('accounts.copy_login'))}</button>`
      : '';
    const cancelBtn = flow.status === 'running'
      ? `<button type="button" class="cbtn" style="padding:3px 9px;font-size:11.5px;" onclick="triggerOauthAction('cancel_${target}', this)">${esc(uiT('accounts.cancel_retry'))}</button>`
      : '';
    return `<div class="cfg-oauth-status test-res ${tone}" role="status" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      ${flow.status === 'running' ? '<span class="cfg-oauth-spinner" aria-hidden="true"></span>' : ''}
      <span style="flex:1;min-width:180px;">${esc(cleanUiTerm(flow.message))}</span>
      ${copyBtn}${cancelBtn}
    </div>`;
  };

  const choices = accounts.filter(([, , provider]) => !provider?.connected).map(([target]) => {
    const action = CFG_STATE.cli_installed?.[target] ? 'login' : 'install';
    const label = `accounts.${target}_${action}`;
    return `<div class="cfg-account-choice">
      <button type="button" class="cbtn pri" data-ui="${label}" data-oauth-target="${target}" onclick="triggerOauthAction('${target}', this)"
        ${flows[target]?.status === 'running' ? 'disabled' : ''}>${esc(uiT(label))}</button>
      ${statusView(target)}
    </div>`;
  }).join('');

  const connected = accounts.filter(([, , p]) => p?.connected).map(([targetKey, friendlyName, p]) => {
    const flowHtml = statusView(targetKey);
    const isRunning = flows[targetKey]?.status === 'running';
    const isOpen = expandedBoundAccounts.has(targetKey) || Boolean(flowHtml && isRunning);
    const status = p.cli_api ? uiT('sources.cli_api') : p.healthy ? uiT('accounts.ready_short') : cleanUiTerm(p.badge || uiT('accounts.needs_check'));
    const drawerId = 'cfgBoundDrawer_' + targetKey;
    return `<div class="cfg-setting-item">
      <div class="cfg-setting-bar">
        <div class="cfg-setting-label">
          <span class="cfg-account-dot ${p.healthy ? 'ok' : 'warn'}" aria-hidden="true"></span>
          <span class="d-name">${esc(p.cli_api ? 'Codex · API Key' : friendlyName)}</span>
          <span class="cfg-inline-status">${esc(status)}</span>
        </div>
        <button type="button" class="cbtn cfg-detail-toggle" data-bound-toggle="${targetKey}"
          aria-controls="${drawerId}" aria-expanded="${isOpen}" ${isRunning ? 'disabled' : ''} onclick="toggleBoundAccountDetail('${targetKey}')">
          ${esc(uiT(isOpen ? 'accounts.details_hide' : 'accounts.details_btn'))} <span aria-hidden="true">${isOpen ? '▴' : '▾'}</span>
        </button>
      </div>
      <div class="cfg-bound-drawer" id="${drawerId}" ${isOpen ? '' : 'hidden'}>
        <div><span class="tag ${p.healthy ? 'ok' : 'warn'}">${esc(p.cli_api ? status : p.healthy ? uiT('accounts.ready_signed_in') : status)}</span></div>
        <div class="d-desc">${esc(p.directory ? uiT('sources.localHint') : cleanUiTerm(p.detail || ''))}</div>
        <div class="mdl-pills">${(p.catalog_models || p.models || []).map(m => `<span class="mdl-pill">${esc(m)}</span>`).join('')}</div>
        <div class="cfg-bound-actions">
          <button type="button" class="cbtn pri" onclick="triggerOauthAction('${targetKey}', this)" ${isRunning ? 'disabled' : ''}>${esc(uiT('accounts.switch_account'))}</button>
          <button type="button" class="cbtn ok" onclick="runQuickTest(this, 'tres_${targetKey}', {provider_id:'${targetKey}'})" ${isRunning ? 'disabled' : ''}>${esc(uiT('accounts.test_connection'))}</button>
          ${targetKey === 'agy' ? `<button type="button" class="cbtn" onclick="refreshSources('agy')" ${isRunning ? 'disabled' : ''}>${esc(uiT('accounts.refresh_models'))}</button>` : ''}
        </div>
        ${flowHtml}
        <div class="test-res" id="tres_${targetKey}" role="status"></div>
      </div>
    </div>`;
  }).join('');
  const markup = `
    ${connected ? `<h3 class="sec-title" data-ui="accounts.bound_title">${esc(uiT('accounts.bound_title'))}</h3>
    <div class="cfg-settings-list cfg-bound-accounts">${connected}</div>` : ''}
    ${choices ? `<h3 class="sec-title" data-ui="accounts.connect_title">${esc(uiT('accounts.connect_title'))}</h3>
    <div class="cfg-account-actions">${choices}</div>` : ''}`;
  if (section.accountMarkup !== markup) {
    const testResults = accounts.map(([target]) => document.getElementById('tres_' + target));
    section.innerHTML = markup;
    section.accountMarkup = markup;
    for (const result of testResults) {
      if (result?.textContent) document.getElementById(result.id)?.replaceWith(result);
    }
  }
}

function fallbackText(key, values) {
  return uiT('subscription_fallback.' + key, values);
}

function renderSubscriptionFallback(vendor) {
  const rule = CFG_STATE.subscription_fallback?.[vendor];
  if (!rule) return '';
  const api = CFG_STATE.builtin_providers.find(p => p.id === 'watergate_' + vendor);
  const name = vendor === 'openai' ? 'OpenAI' : 'Gemini';
  const t = (key, values) => esc(fallbackText(key, values));
  const status = rule.enabled ? 'enabled' : rule.reconnect ? 'reconnect' : 'disabled';
  const catalog = api?.catalog_models || [];
  const rate = key => {
    const max = key === 'monthly_usd' ? api?.monthly_cap_usd : null;
    return `<label class="cfg-lbl">${t(key, {max})}
      <input class="cfg-inp mono" name="${key}" type="number" required step="any" min="0.000001"
        ${max ? 'max="' + esc(max) + '"' : ''} value="${esc(rule[key] ?? '')}"/>
    </label>`;
  };
  return `<details class="cfg-setting-item cfg-fallback" id="cfgFallback_${vendor}">
    <summary><span class="d-name">${t('title', {vendor: name})}</span>
      <span class="tag ${rule.enabled ? 'ok' : rule.reconnect ? 'warn' : ''}">${t(status, {model:rule.accepted_model, cap:rule.monthly_usd})}</span>
    </summary>
    <form data-vendor="${vendor}" data-revision="${esc(rule.revision)}" onsubmit="event.preventDefault(); saveSubscriptionFallback(this, true)">
      <div class="d-desc">${t('intro')}</div>
      ${rule.ready ? `<label class="cfg-lbl">${t('model')}
        <input class="cfg-inp mono" list="fbModels_${vendor}" name="accepted_model" maxlength="160" required
          oninput="updateFallbackHint(this.form)" value="${esc(rule.accepted_model || '')}" />
      </label>
      <datalist id="fbModels_${vendor}">${catalog.map(m => `<option value="${esc(m)}"></option>`).join('')}</datalist>
      <div class="d-desc" role="status">${!catalog.length ? t('no_catalog')
        : rule.accepted_model && !catalog.includes(rule.accepted_model) ? t('mismatch') : ''}</div>
      <div class="cfg-fallback-rates">${['task_usd','monthly_usd','input_per_million','output_per_million'].map(rate).join('')}</div>
      <div class="d-desc">${t('prices')}</div>
      <label class="d-desc"><input type="checkbox" name="allow_default_effort" ${rule.allow_default_effort ? 'checked' : ''}/> ${t('effort')}</label>
      <label class="d-desc"><input type="checkbox" name="confirm_charge" required/> ${t('consent', {vendor:name, key:api.api_key_masked})}</label>`
      : `<span class="d-desc">${t('missing')}</span>`}
      <div class="cfg-row">
        ${rule.ready ? `<button class="cbtn pri" type="submit">${t('enable')}</button>`
          : `<button type="button" class="cbtn" onclick="focusApiKeyForm('${vendor === 'openai' ? 'oai' : 'gem'}')">${t('configure')}</button>`}
        ${rule.enabled || rule.reconnect ? `<button type="button" class="cbtn" onclick="saveSubscriptionFallback(this.form, false)">${t('disable')}</button>` : ''}
      </div>
    </form>
  </details>`;
}

function updateFallbackHint(form) {
  const model = form.elements.accepted_model.value.trim();
  const catalog = form.elements.accepted_model.list.options;
  form.querySelector('[role=status]').textContent = !catalog.length ? fallbackText('no_catalog')
    : model && !Array.from(catalog).some(option => option.value === model) ? fallbackText('mismatch') : '';
}

async function saveSubscriptionFallback(form, enabled) {
  const {vendor, revision} = form.dataset;
  const body = {vendor, revision, enabled};
  if (enabled) {
    body.accepted_model = form.elements.accepted_model.value.trim();
    for (const key of ['task_usd','monthly_usd','input_per_million','output_per_million']) {
      body[key] = form.elements[key].valueAsNumber;
    }
    body.allow_default_effort = form.elements.allow_default_effort.checked;
    body.confirm_charge = form.elements.confirm_charge.checked;
  }
  const buttons = form.querySelectorAll('button');
  buttons.forEach(b => b.disabled = true);
  try {
    const {ok, data} = await apiCall('/api/config/subscription-fallback', 'POST', body);
    if (!ok || !data.settings) return showCfgToast(fallbackText(data.reason || 'failed'), false);
    if (!CFG_STATE) return;
    CFG_STATE.subscription_fallback[vendor] = data.settings;
    const panel = document.getElementById('cfgFallback_' + vendor);
    if (panel) panel.outerHTML = renderSubscriptionFallback(vendor);
    showCfgToast(fallbackText('saved'));
  } catch (_) {
    showCfgToast(fallbackText('failed'), false);
  } finally {
    buttons.forEach(b => b.disabled = false);
  }
}

function renderResponseStyle() {
  const current = CFG_STATE.response_style || 'adaptive';
  const choices = ['adaptive', 'concise', 'detailed'].map(style => `
    <option value="${style}" ${style === current ? 'selected' : ''}>${esc(uiT('response_style.' + style))}</option>`).join('');
  return `<div class="cfg-setting-item">
    <div class="cfg-setting-bar">
      <label class="d-name" for="responseStyleSelect" id="responseStyleTitle" data-ui="response_style.title">${esc(uiT('response_style.title'))}</label>
      <select class="cfg-sel cfg-setting-select" id="responseStyleSelect" onchange="saveResponseStyle(this.value, this)" ${responseStyleSaving ? 'disabled' : ''}>${choices}</select>
    </div>
  </div>`;
}

async function saveResponseStyle(style, controlEl) {
  const previous = CFG_STATE.response_style || 'adaptive';
  if (responseStyleSaving || style === previous) return;
  responseStyleSaving = true;
  controlEl.disabled = true;
  let current = previous;
  try {
    const { ok, data } = await apiCall('/api/config/save', 'POST', { routing_slots: { response_style: style } });
    if (!ok || !data.state) throw new Error(data.error || uiT('response_style.save_failed'));
    applyNewCfgState(data.state);
    current = CFG_STATE.response_style || 'adaptive';
    showCfgToast(uiT('response_style.saved'), true);
  } catch (err) {
    showCfgToast(err.message || uiT('response_style.save_failed'), false);
  } finally {
    responseStyleSaving = false;
    controlEl.value = current;
    controlEl.disabled = false;
    const mounted = document.getElementById('responseStyleSelect');
    if (mounted && mounted !== controlEl) {
      mounted.value = current;
      mounted.disabled = false;
    }
  }
}

function renderRewriteMode() {
  const choices = ['auto', 'on', 'off'].map(mode => `
    <option value="${mode}">${esc(uiT('rewrite_mode.' + mode))}</option>`).join('');
  return `<div class="cfg-setting-item">
    <div class="cfg-setting-bar">
      <div class="cfg-rewrite-copy">
        <label class="d-name" for="rewriteModeSelect" data-ui="rewrite_mode.title">${esc(uiT('rewrite_mode.title'))}</label>
        <div class="cfg-inline-status" id="rewriteModeDescription" data-ui="rewrite_mode.description">${esc(uiT('rewrite_mode.description'))}</div>
      </div>
      <select class="cfg-sel cfg-setting-select" id="rewriteModeSelect" aria-describedby="rewriteModeDescription rewriteModeStatus"
        onchange="saveRewriteMode(this)" disabled>${choices}</select>
    </div>
    <div class="cfg-inline-status cfg-rewrite-status" id="rewriteModeStatus" role="status">${esc(uiT('rewrite_mode.loading'))}</div>
  </div>`;
}

function paintRewriteMode(state) {
  const select = document.getElementById('rewriteModeSelect');
  const status = document.getElementById('rewriteModeStatus');
  if (!select || !status) return;
  select.value = state.mode;
  select.dataset.savedMode = state.mode;
  select.disabled = false;
  const reason = state.reason === 'ok' && !state.brain_label ? 'config_fault'
    : state.reason === 'no_http_brain' && state.mode === 'on' ? 'no_http_brain_on' : state.reason;
  const message = uiT('rewrite_mode.status_' + reason, { model: state.brain_label });
  if (status.textContent !== message) status.textContent = message;
}

async function refreshRewriteMode() {
  if (!isLive() || rewriteModeSaving) return;
  const status = document.getElementById('rewriteModeStatus');
  if (!status) return;
  const request = ++rewriteModeRequest;
  try {
    const { ok, data } = await apiCall('/api/style/rewrite');
    if (!ok) throw new Error();
    if (status.isConnected && request === rewriteModeRequest) paintRewriteMode(data);
  } catch (_) {
    if (status.isConnected && request === rewriteModeRequest) {
      status.textContent = uiT('rewrite_mode.load_failed');
    }
  }
}

async function saveRewriteMode(select) {
  const previous = select.dataset.savedMode;
  if (rewriteModeSaving || select.value === previous) return;
  rewriteModeSaving = true;
  rewriteModeRequest++;
  select.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/style/rewrite', 'POST', { mode: select.value });
    if (!ok) throw new Error();
    paintRewriteMode(data);
    showCfgToast(uiT('rewrite_mode.saved'));
  } catch (_) {
    select.value = previous;
    showCfgToast(uiT('rewrite_mode.save_failed'), false);
  } finally {
    rewriteModeSaving = false;
    select.disabled = false;
    if (!select.isConnected && document.getElementById('rewriteModeSelect')?.disabled) void refreshRewriteMode();
  }
}

function modelSources(state) {
  const primary = Object.entries(state.effective_slots || {}).filter(([,s]) => s?.primary?.model);
  const brands = {'api.openai.com':'OpenAI', 'api.deepseek.com':'DeepSeek', 'generativelanguage.googleapis.com':'Gemini'};
  return [...(state.builtin_providers || []), ...(state.custom_providers || [])]
    .filter(p => p.kind === 'oauth' ? p.connected : p.has_key)
    .map(p => {
      const ref = p.provider_ref || p.id;
      const uses = new Map();
      for (const [slot, {primary:t}] of primary) {
        if ((t.provider_id === 'watergate' ? 'watergate_openai' : t.provider_id) !== ref) continue;
        if (!uses.has(t.model)) uses.set(t.model, []);
        uses.get(t.model).push(uiT('overview.slot_' + slot) || slot);
      }
      const active = [...uses.keys()];
      const cli = p.kind === 'oauth';
      let host = '';
      if (!cli) { try { host = new URL(p.base_url).hostname; } catch (_) {} }
      const title = cli ? (ref === 'codex' ? 'Codex' : 'Antigravity') : p.provider_ref ? p.name : (p.source === 'official' && brands[host]) || host || p.name;
      return {p, ref, active, uses, cli, title, host, models:p.catalog_models || [], d:p.directory || {}};
    }).sort((a,b) => Number(!!b.active.length) - Number(!!a.active.length));
}

function modelStamp(ts) {
  return ts ? new Date(ts * 1000).toLocaleString(undefined, {year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}) : '';
}

function modelCenterHtml() {
  const sources = modelSources(CFG_STATE);
  const t = (key, values) => esc(uiT('sources.' + key, values));
  if (!sources.length) return `<div class="cfg-card model-intro"><b>${t('intro')}</b><p class="d-desc">${t('start')}</p>
    <div class="mc-line"><button type="button" class="cbtn pri" onclick="document.getElementById('cfgAccountConnections').scrollIntoView({block:'start'})">${t('signIn')}</button>
    <button type="button" class="cbtn" onclick="focusApiKeyForm()">${t('addApi')}</button></div></div>`;
  const cards = sources.map(({p,ref,active,uses,cli,title,host,models,d},i) => {
    const disabled = p.enabled === false;
    const code = disabled ? 'disabled' : d.status || 'unknown';
    const readable = ['ok','local'].includes(code);
    const warn = !disabled && (!readable && code !== 'unknown' || d.stale || d.tested && !d.test_ok);
    const missing = !disabled && models.length && readable && !d.stale ? active.filter(m => !models.includes(m)) : [];
    const testModel = active[0] || p.default_model || p.go_model || models[0] || p.models?.[0] || '';
    const checked = d.checked && !readable ? ' · ' + esc(modelStamp(d.checked)) : '';
    const info = disabled ? '' : `
      ${models.length ? `<div class="mc-meta">${t(cli ? 'clientCount' : 'count',{n:models.length})}${d.updated ? ' · '+esc(modelStamp(d.updated)) : ''}${d.stale ? ' · '+t('stale') : ''}</div>` : ''}
      ${d.tested ? `<div class="mc-meta">${t(d.test_ok ? 'worked':'failedTest',{model:d.test_model})} · ${esc(modelStamp(d.tested))}</div>` : ''}
      ${missing.length ? `<div class="mc-alert">${t('missing',{model:missing.join(', ')})}</div>` : ''}
      ${d.added?.length ? `<div class="mc-meta">${t('newModels')} ${esc(d.added.join(' · '))}</div>` : ''}
      <details class="mc-more"><summary>${t(cli ? 'view' : 'viewTest')}</summary>
        ${models.length ? `<input class="cfg-inp" type="search" placeholder="${t('search')}" aria-label="${t('search')}" oninput="filterCatalog(this)"/>
          <div class="mc-list">${models.map(m => `<button type="button" class="cbtn" ${cli ? 'disabled' : 'onclick="pickCatalogTest(this)"'}>${esc(m)}</button>`).join('')}</div>` : ''}
        ${cli ? `<p class="d-desc">${t('localHint')}</p>` : `<div class="mc-line">
          <input class="cfg-inp mono" aria-label="${t('model')}" value="${esc(testModel)}" placeholder="${t('model')}"/>
          <button type="button" class="cbtn" onclick="runQuickTest(this,'mcResult${i}',{provider_id:this.closest('[data-ref]').dataset.ref,model:this.previousElementSibling.value.trim()})">${t('test')}</button>
        </div><div class="test-res" id="mcResult${i}"></div>`}
      </details>`;
    return `<article class="mc-source" data-ref="${esc(ref)}">
      <div class="mc-line"><div class="mc-title"><b>${esc(title)}</b><span>${t(p.source || 'custom')}</span>
        ${host && host !== title ? `<span>${esc(host)}</span>` : ''}</div>
        <button type="button" class="cbtn" onclick="manageSource(this.closest('[data-ref]').dataset.ref)">${t('manage')}</button>
        ${disabled ? '' : `<button type="button" class="cbtn" data-refresh onclick="refreshSources(this.closest('[data-ref]').dataset.ref)">${t('refresh')}</button>`}
      </div>
      ${disabled ? '' : active.map(m => `<div class="mc-used">${esc(uses.get(m).join(' / '))} · ${esc(m)}</div>`).join('')}
      ${readable && models.length ? '' : `<div class="${warn ? 'mc-alert' : 'mc-meta'}">${t(code)}${checked}</div>`}${info}
    </article>`;
  }).join('');
  return `<section class="cfg-card mc-panel"><div class="mc-line"><b>${t('title')}</b>
      <button type="button" class="cbtn" onclick="document.getElementById('cfgAccountConnections').scrollIntoView({block:'start'})">${t('connect')}</button>
      <button type="button" class="cbtn" onclick="switchCfgTab('routing')">${t('route')}</button>
      <button type="button" class="cbtn pri" data-refresh onclick="refreshSources()">${t('all')}</button></div>
    <p class="d-desc">${t('note')}</p><div id="mcProgress" role="status" aria-live="polite"></div>${cards}</section>`;
}

function filterCatalog(input) {
  const q = input.value.trim().toLowerCase();
  for (const item of input.nextElementSibling.children) item.hidden = !item.textContent.toLowerCase().includes(q);
}
function pickCatalogTest(btn) {
  const input = btn.closest('details').querySelector('.mono');
  input.value = btn.textContent;
  input.focus();
}

let refreshingSources = false;
async function reloadSourceStatus() {
  const current = CFG_STATE;
  const {ok, data} = await apiCall('/api/config/state');
  if (!ok || !data.state || !current || current !== CFG_STATE) return false;
  CFG_STATE = data.state;
  if (!routingDraftDirty) syncDraftSlotsFromState();
  const center = document.getElementById('cfgModelCenter');
  if (center) center.innerHTML = modelCenterHtml();
  return true;
}

async function refreshSources(ref) {
  if (refreshingSources || !CFG_STATE) return;
  const center = document.getElementById('cfgModelCenter');
  const queue = modelSources(CFG_STATE).filter(s => s.p.enabled !== false && (!ref || s.ref === ref));
  const total = queue.length;
  if (!total) return;
  refreshingSources = true;
  let done = 0, missed = 0;
  function progress() {
    const el = document.getElementById('mcProgress');
    if (el) el.textContent = uiT('sources.progress',{done,total});
  }
  async function worker() {
    while (queue.length && CFG_STATE) {
      const {ref} = queue.shift();
      try {
        const {ok} = await apiCall('/api/config/provider/models','POST',{provider_id:ref,refresh_saved:true});
        if (!ok) missed++;
      } catch (_) { missed++; }
      done++;
      progress();
    }
  }
  try {
    center?.querySelectorAll('[data-refresh]').forEach(btn => btn.disabled = true);
    progress();
    await Promise.all([worker(), worker()]);
    if (await reloadSourceStatus()) showCfgToast(uiT('sources.'+(missed ? 'partial':'finished'),{missed,total}), !missed);
  } catch (_) { showCfgToast(uiT('sources.failed'), false); }
  finally {
    refreshingSources = false;
    center?.querySelectorAll('[data-refresh]').forEach(btn => btn.disabled = false);
    const el = document.getElementById('mcProgress');
    if (el) el.textContent = '';
  }
}

function renderProvidersTab() {
  if (!CFG_STATE) return;
  const bpMap = {};
  (CFG_STATE.builtin_providers || []).forEach(p => bpMap[p.id] = p);
  const dom = bpMap.domestic || {};
  const oai = bpMap.watergate_openai || {};
  const gem = bpMap.watergate_gemini || {};
  const customs = CFG_STATE.custom_providers || [];
  const apiReady = [dom, oai, gem, ...customs].some(p => p.connected);

  let editorHtml = '';
  if (editingCustom !== null) {
    const ec = editingCustom;
    const tplBtns = (CFG_STATE.templates || []).map(t =>
      `<button class="chip-btn" onclick="applyProviderTemplate('${esc(t.template_id)}')">${esc(t.name)}</button>`
    ).join('');
    const modelsStr = (ec.models || []).join(', ');
    editorHtml = `
      <div class="cfg-card hi" style="margin-bottom:16px;">
        <div class="cfg-row">
          <span class="d-name" style="color:var(--cyan);font-size:14px;">${ec._isEdit ? '编辑自定义 API 渠道' : '新增第三方 API 渠道（点下方模板自动填好地址与协议）'}</span>
          <button class="cbtn" onclick="editingCustom=null;renderProvidersTab()">收起</button>
        </div>
        <div class="chip-row" style="margin:2px 0 4px;">${tplBtns}</div>
        <div class="cfg-grid-3" style="margin-bottom:6px;">
          <div>
            <label class="cfg-lbl">渠道名称（如：硅基流动 / OpenRouter）</label>
            <input class="cfg-inp" id="ec_name" value="${esc(ec.name || '')}" placeholder="例如：硅基流动"/>
          </div>
          <div>
            <label class="cfg-lbl">对话唤醒简称（逗号分隔，发“切到 简称”即可切换）</label>
            <input class="cfg-inp" id="ec_aliases" value="${esc((ec.aliases || []).join(', '))}" placeholder="例如：硅基, sf"/>
          </div>
          <div>
            <label class="cfg-lbl">接口协议格式</label>
            <select class="cfg-sel" id="ec_protocol">
              <option value="openai" ${ec.protocol==='openai'?'selected':''}>OpenAI 兼容 (/chat/completions)</option>
              <option value="openai_responses" ${ec.protocol==='openai_responses'?'selected':''}>${esc(uiT('providers.openai_responses'))}</option>
              <option value="anthropic" ${ec.protocol==='anthropic'?'selected':''}>Anthropic Claude 原生 (/v1/messages)</option>
              <option value="gemini" ${ec.protocol==='gemini'?'selected':''}>Google Gemini 原生 (:generateContent)</option>
            </select>
          </div>
        </div>
        <div class="cfg-grid-3" style="margin-bottom:6px;">
          <div>
            <label class="cfg-lbl">接口地址 Base URL</label>
            <input class="cfg-inp mono" id="ec_base_url" value="${esc(ec.base_url || '')}" placeholder="https://api.siliconflow.cn/v1"/>
          </div>
          <div>
            <label class="cfg-lbl">API Key ${ec.has_key ? `(已存 ${esc(ec.api_key_masked)}，留空保持不变)` : ''}</label>
            <input type="password" class="cfg-inp mono" id="ec_api_key" value="" placeholder="${ec.has_key ? '留空沿用原密钥，输入新值即覆盖' : '粘贴 sk-... 密钥'}"/>
          </div>
          <div>
            <label class="cfg-lbl">网络代理策略</label>
            <select class="cfg-sel" id="ec_proxy">
              <option value="auto" ${(ec.use_proxy||'auto')==='auto'?'selected':''}>自动分流（按目标域名选择直连或本机代理）</option>
              <option value="direct" ${ec.use_proxy==='direct'?'selected':''}>强制直连</option>
              <option value="proxy" ${ec.use_proxy==='proxy'?'selected':''}>强制走本机代理 (:7890)</option>
            </select>
          </div>
        </div>
        <div class="cfg-grid-2" style="margin-bottom:6px;">
          <div>
            <div class="cfg-row" style="margin-bottom:3px;">
              <label class="cfg-lbl" style="margin:0;">常用模型（逗号分隔）</label>
              <button class="cbtn" style="padding:2px 9px;font-size:11px;" onclick="pullDraftModels(this)">拉取模型列表</button>
            </div>
            <input class="cfg-inp mono" id="ec_models" value="${esc(modelsStr)}" placeholder="deepseek-ai/DeepSeek-V3, deepseek-ai/DeepSeek-R1"/>
            <div class="mdl-pills mc-list" id="ec_fetched_pills" style="margin-top:5px;">${(ec.catalog_models || []).map(m =>
              `<button type="button" class="mdl-pill" data-model="${esc(m)}" onclick="addFetchedModelPill(this.dataset.model)">+ ${esc(m)}</button>`).join('')}</div>
          </div>
          <div>
            <label class="cfg-lbl">默认模型（留空默认取列表第 1 个）</label>
            <input class="cfg-inp mono" id="ec_default_model" value="${esc(ec.default_model || '')}" placeholder="例如：deepseek-ai/DeepSeek-V3"/>
          </div>
        </div>
        <div class="cfg-row" style="padding-top:4px;">
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="cbtn ok" onclick="testCustomDraft(this)">${esc(uiT('sources.test'))}</button>
            <button class="cbtn pri" onclick="saveCustomDraft(this)">保存并启用</button>
            <button class="cbtn" onclick="editingCustom=null;renderProvidersTab()">取消</button>
          </div>
        </div>
        <div class="test-res" id="tres_custom_draft"></div>
      </div>`;
  }

  const customCardsHtml = customs.length ? customs.map((cp, idx) => `
    <div class="cfg-card" style="opacity:${cp.enabled ? '1' : '0.62'}">
      <div class="cfg-row">
        <div style="display:flex;align-items:center;gap:7px;">
          <span class="d-name">${esc(cp.name)}</span>
          <span class="tag blue">${esc(cp.protocol === 'openai_responses' ? 'OpenAI Responses' : cp.protocol.toUpperCase())}</span>
        </div>
        <span class="tag ${cp.enabled ? 'ok' : 'warn'}">${cp.enabled ? '已启用' : '已停用'}</span>
      </div>
      <div class="mono" style="font-size:11px;color:var(--mut);word-break:break-all;">${esc(cp.base_url)} · Key: ${cp.has_key ? esc(cp.api_key_masked) : '未配'}</div>
      <div class="mdl-pills">${(cp.models || []).map(m => `<span class="mdl-pill">${esc(m)}</span>`).join('')}</div>
      <div class="d-desc" style="margin:0;font-size:11.5px;color:var(--pri);">对话切换口令：「切到 ${esc((cp.aliases && cp.aliases[0]) || cp.name)}」</div>
      <div class="cfg-row" style="margin-top:auto;padding-top:4px;">
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="cbtn ok" onclick="runQuickTest(this, 'tres_cp_${idx}', {provider_id:'${esc(cp.id)}'})">${esc(uiT('sources.test'))}</button>
          <button class="cbtn" onclick="openEditCustom(${idx})">编辑</button>
          <button class="cbtn" onclick="toggleCustomProvider('${esc(cp.id)}', ${!cp.enabled})">${cp.enabled ? '停用' : '启用'}</button>
          <button class="cbtn danger" data-name="${esc(cp.name)}" onclick="deleteCustomProvider('${esc(cp.id)}', this.dataset.name)">删除</button>
        </div>
      </div>
      <div class="test-res" id="tres_cp_${idx}"></div>
    </div>`).join('') : `<div class="d-card"><div class="d-desc">尚未添加第三方 API 渠道。点击右上角「<b>+ 新增 API 渠道</b>」可接入硅基流动、OpenRouter、阿里云百炼、Kimi 或任意兼容接口。</div></div>`;

  cfgBody.innerHTML = `
    <div id="cfgModelCenter"></div>
    <div class="cfg-settings-list">
      <div class="cfg-setting-item" id="cfgNetProbe">
        <div class="cfg-setting-bar">
          <div class="cfg-setting-label">
            <span class="d-name" data-ui="onboarding.network_probe">${esc(uiT('onboarding.network_probe'))}</span>
            <span class="cfg-inline-status" id="cfgNetProbeStatus" role="status"></span>
          </div>
          <button type="button" class="cbtn" id="cfgNetProbeBtn"></button>
        </div>
        <div class="cfg-net-results" id="cfgNetProbeResults"></div>
      </div>
      ${renderResponseStyle()}
      ${renderRewriteMode()}
      ${renderSubscriptionFallback('gemini')}
      ${renderSubscriptionFallback('openai')}
    </div>
    <div id="cfgAccountConnections"></div>
    <div class="cfg-account-guide">
      <p data-ui="accounts.subscription_hint">${esc(uiT('accounts.subscription_hint'))}</p>
      <p data-ui="accounts.network_prerequisite">${esc(uiT('accounts.network_prerequisite'))}</p>
    </div>
    ${!apiReady && editingCustom === null ? `<button type="button" class="cbtn cfg-api-key-action" data-ui="accounts.api_key_action" onclick="focusApiKeyForm()">${esc(uiT('accounts.api_key_action'))}</button>` : ''}
    <details id="cfgApiKeys" class="cfg-card" ${editingCustom !== null ? 'open' : ''}>
    <summary style="cursor:pointer"><b data-ui="accounts.api_key_form">${esc(uiT('accounts.api_key_form'))}</b>${apiReady ? `<span class="tag">${esc(uiT('onboarding.configured'))}</span>` : ''}</summary>
    <p class="tour-note">${esc(uiT('onboarding.test_notice'))}</p>
    <div class="cfg-grid-3">
      <div class="cfg-card">
        <div class="cfg-row">
          <span class="d-name">DeepSeek · OpenAI 兼容 API</span>
          <span class="tag ${dom.has_key ? 'ok' : 'warn'}">${dom.has_key ? esc(dom.api_key_masked) : '未配密钥'}</span>
        </div>
        <div>
          <label class="cfg-lbl">接口地址 Base URL</label>
          <input class="cfg-inp mono" id="bi_dom_url" value="${esc(dom.base_url || 'https://api.deepseek.com/v1')}"/>
        </div>
        <div>
          <label class="cfg-lbl" for="bi_dom_key">API Key（留空保持不变）</label>
          <input type="password" class="cfg-inp mono" id="bi_dom_key" placeholder="${dom.has_key ? '已存 ' + esc(dom.api_key_masked) : '输入 DOMESTIC_API_KEY'}"/>
        </div>
        <div>
          <label class="cfg-lbl">默认模型</label>
          <input class="cfg-inp mono" id="bi_dom_model" value="${esc(dom.default_model || 'deepseek-flash')}"/>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:auto;">
          <button class="cbtn ok" onclick="testBuiltinDom(this)">${esc(uiT('sources.test'))}</button>
          <button class="cbtn pri" onclick="saveBuiltinDom(this)">保存</button>
          <button class="cbtn sync-ecs" onclick="syncDomToEcs(this)" title="同步至云端节点供本机关机时顶班使用">同步至云端</button>
        </div>
        <div class="test-res" id="tres_bi_dom"></div>
      </div>

      <div class="cfg-card">
        <div class="cfg-row">
          <span class="d-name">OpenAI API</span>
          <span class="tag ${oai.has_key ? 'ok' : 'warn'}">${oai.has_key ? esc(oai.api_key_masked) : '未配密钥'}</span>
        </div>
        <div>
          <label class="cfg-lbl">接口地址 Base URL</label>
          <input class="cfg-inp mono" id="bi_oai_url" value="${esc(oai.base_url || 'https://api.openai.com/v1')}"/>
        </div>
        <div>
          <label class="cfg-lbl">API Key（留空保持不变）</label>
          <input type="password" class="cfg-inp mono" id="bi_oai_key" placeholder="${oai.has_key ? '已存 ' + esc(oai.api_key_masked) : '输入 OPENAI_API_KEY'}"/>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1.2fr;gap:6px;">
          <div>
            <label class="cfg-lbl">主管家月上限 ($)</label>
            <input type="number" step="0.5" class="cfg-inp mono" id="bi_oai_cap" value="${esc(oai.monthly_cap_usd ?? 12)}"/>
          </div>
          <div>
            <label class="cfg-lbl">默认模型</label>
            <input class="cfg-inp mono" id="bi_oai_go" value="${esc(oai.go_model || 'gpt-6.2-sol')}"/>
          </div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:auto;">
          <button class="cbtn ok" onclick="testBuiltinOai(this)">${esc(uiT('sources.test'))}</button>
          <button class="cbtn pri" onclick="saveBuiltinOai(this)">保存</button>
        </div>
        <div class="test-res" id="tres_bi_oai"></div>
      </div>

      <div class="cfg-card">
        <div class="cfg-row">
          <span class="d-name">Gemini API</span>
          <span class="tag ${gem.has_key ? 'ok' : 'warn'}">${gem.has_key ? esc(gem.api_key_masked) : '未配密钥'}</span>
        </div>
        <div>
          <label class="cfg-lbl">接口地址 Base URL</label>
          <input class="cfg-inp mono" id="bi_gem_url" value="${esc(gem.base_url || 'https://generativelanguage.googleapis.com/v1beta')}"/>
        </div>
        <div>
          <label class="cfg-lbl">API Key（留空保持不变）</label>
          <input type="password" class="cfg-inp mono" id="bi_gem_key" placeholder="${gem.has_key ? '已存 ' + esc(gem.api_key_masked) : '输入 GEMINI_API_KEY'}"/>
        </div>
        <div>
          <label class="cfg-lbl">主管家月上限 ($ USD)</label>
          <input type="number" step="0.5" class="cfg-inp mono" id="bi_gem_cap" value="${esc(gem.monthly_cap_usd ?? 28)}"/>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:auto;">
          <button class="cbtn ok" onclick="testBuiltinGem(this)">${esc(uiT('sources.test'))}</button>
          <button class="cbtn pri" onclick="saveBuiltinGem(this)">保存</button>
        </div>
        <div class="test-res" id="tres_bi_gem"></div>
      </div>
    </div>

    <div class="cfg-row" style="margin:14px 0 8px;">
      <span class="sec-title" style="margin:0;">自定义第三方 API 渠道</span>
      <button class="cbtn pri" onclick="openNewCustom()">+ 新增 API 渠道</button>
    </div>
    ${editorHtml}
    <div class="cfg-grid-2">${customCardsHtml}</div>
    </details>
  `;
  renderAccountConnections();
  mountNetProbe("cfgNetProbe");
  if (typeof guideApiEditor === 'function') guideApiEditor();
  if (typeof guideLogin === 'function') guideLogin();
  void refreshRewriteMode();
}

function afterApiSave(ok, data, ref) {
  if (!ok) return showCfgToast(data.error, false);
  const guided = typeof tourWaiting !== 'undefined' && tourWaiting === 'api';
  if (!guided) showCfgToast(uiT('onboarding.saved_notice'), true);
  renderProvidersTab();
  if (ok && ref && !guided) void refreshSources(ref);
  if (guided && data.state?.overview?.any_provider_connected) {
    offerTourContinue();
    document.getElementById('cfgApiKeys')?.scrollIntoView({block: 'start'});
  }
}

function testBuiltinDom(btn) {
  const k = document.getElementById('bi_dom_key')?.value.trim();
  runQuickTest(btn, 'tres_bi_dom', {
    provider_id: 'domestic',
    base_url: document.getElementById('bi_dom_url')?.value.trim(),
    api_key: k || '__KEEP__',
    model: document.getElementById('bi_dom_model')?.value.trim()
  });
}
async function saveBuiltinDom(btn) {
  const k = document.getElementById('bi_dom_key')?.value.trim();
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/provider/save', 'POST', {
      action: 'save_builtin', id: 'domestic',
      base_url: document.getElementById('bi_dom_url')?.value.trim(),
      default_model: document.getElementById('bi_dom_model')?.value.trim(),
      api_key: k || '__KEEP__'
    });
    if (data.state) applyNewCfgState(data.state);
    afterApiSave(ok, data, 'domestic');
  } finally { btn.disabled = false; }
}
async function syncDomToEcs(btn) {
  const orig = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = '同步中…';
  try {
    const { ok, data } = await apiCall('/api/config/sync-ecs', 'POST', {});
    showCfgToast(data.message || data.error, ok);
  } catch (e) { showCfgToast(e.message, false); }
  finally { btn.disabled = false; btn.innerHTML = orig; }
}

function testBuiltinOai(btn) {
  const k = document.getElementById('bi_oai_key')?.value.trim();
  runQuickTest(btn, 'tres_bi_oai', {
    provider_id: 'watergate_openai',
    base_url: document.getElementById('bi_oai_url')?.value.trim(),
    api_key: k || '__KEEP__',
    model: document.getElementById('bi_oai_go')?.value.trim()
  });
}
async function saveBuiltinOai(btn) {
  const k = document.getElementById('bi_oai_key')?.value.trim();
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/provider/save', 'POST', {
      action: 'save_builtin', id: 'watergate_openai',
      base_url: document.getElementById('bi_oai_url')?.value.trim(),
      monthly_cap_usd: Number(document.getElementById('bi_oai_cap')?.value || 12),
      go_model: document.getElementById('bi_oai_go')?.value.trim(),
      api_key: k || '__KEEP__'
    });
    if (data.state) applyNewCfgState(data.state);
    afterApiSave(ok, data, 'watergate_openai');
  } finally { btn.disabled = false; }
}

function testBuiltinGem(btn) {
  const ov = (CFG_STATE?.builtin_providers || []).find(p => p.id === 'watergate_gemini');
  const k = document.getElementById('bi_gem_key')?.value.trim();
  runQuickTest(btn, 'tres_bi_gem', {
    provider_id: 'watergate_gemini',
    base_url: document.getElementById('bi_gem_url')?.value.trim(),
    api_key: k || '__KEEP__',
    model: ov?.models?.[0] || 'gemini-2.5-flash'
  });
}
async function saveBuiltinGem(btn) {
  const k = document.getElementById('bi_gem_key')?.value.trim();
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/provider/save', 'POST', {
      action: 'save_builtin', id: 'watergate_gemini',
      base_url: document.getElementById('bi_gem_url')?.value.trim(),
      monthly_cap_usd: Number(document.getElementById('bi_gem_cap')?.value || 28),
      api_key: k || '__KEEP__'
    });
    if (data.state) applyNewCfgState(data.state);
    afterApiSave(ok, data, 'watergate_gemini');
  } finally { btn.disabled = false; }
}

function openNewCustom() {
  const firstTpl = (CFG_STATE.templates || [])[0] || {};
  editingCustom = {
    _isEdit: false, id: '', name: firstTpl.name || '', aliases: firstTpl.aliases || [],
    protocol: firstTpl.protocol || 'openai', base_url: firstTpl.base_url || 'https://',
    use_proxy: firstTpl.use_proxy || 'auto', models: firstTpl.models || [],
    default_model: (firstTpl.models && firstTpl.models[0]) || '', has_key: false
  };
  renderProvidersTab();
}
function openEditCustom(idx) {
  const cp = (CFG_STATE.custom_providers || [])[idx];
  if (!cp) return;
  editingCustom = { ...JSON.parse(JSON.stringify(cp)), _isEdit: true };
  renderProvidersTab();
}
function applyProviderTemplate(tplId) {
  const tpl = (CFG_STATE.templates || []).find(t => t.template_id === tplId);
  if (!tpl || !editingCustom) return;
  editingCustom.id = editingCustom._isEdit ? editingCustom.id : tpl.id;
  editingCustom.name = tpl.name;
  editingCustom.aliases = tpl.aliases || [];
  editingCustom.protocol = tpl.protocol;
  editingCustom.base_url = tpl.base_url;
  editingCustom.use_proxy = tpl.use_proxy || 'auto';
  editingCustom.models = tpl.models || [];
  editingCustom.default_model = (tpl.models && tpl.models[0]) || '';
  renderProvidersTab();
}
function collectCustomForm() {
  const k = document.getElementById('ec_api_key')?.value.trim();
  const modelsRaw = document.getElementById('ec_models')?.value || '';
  const models = modelsRaw.split(/[,，\n;]+/).map(s => s.trim()).filter(Boolean);
  return {
    id: editingCustom?.id || '',
    name: document.getElementById('ec_name')?.value.trim() || '自定义 API',
    aliases: (document.getElementById('ec_aliases')?.value || '').split(/[,，\s;]+/).map(s => s.trim()).filter(Boolean),
    protocol: document.getElementById('ec_protocol')?.value || 'openai',
    base_url: document.getElementById('ec_base_url')?.value.trim() || '',
    use_proxy: document.getElementById('ec_proxy')?.value || 'auto',
    api_key: k ? k : '__KEEP__',
    models,
    default_model: document.getElementById('ec_default_model')?.value.trim() || (models[0] || ''),
    enabled: editingCustom?.enabled !== false
  };
}
function testCustomDraft(btn) {
  const form = collectCustomForm();
  runQuickTest(btn, 'tres_custom_draft', { ...form, provider_id: form.id || 'draft', model: form.default_model });
}
async function pullDraftModels(btn) {
  const form = collectCustomForm();
  const orig = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = '拉取中…';
  try {
    const { ok, data } = await apiCall('/api/config/provider/models', 'POST', { ...form, provider_id: form.id || 'draft' });
    if (!ok) { renderResultBox('tres_custom_draft', { ok: false, error: data.error }); return; }
    const fetched = data.models || [];
    const pillBox = document.getElementById('ec_fetched_pills');
    if (pillBox) {
      pillBox.innerHTML = fetched.map(m =>
        `<button type="button" class="mdl-pill" data-model="${esc(m)}" onclick="addFetchedModelPill(this.dataset.model)">+ ${esc(m)}</button>`
      ).join('');
    }
    showCfgToast(`已获取 ${fetched.length} 个模型，点击下方标签可快速添加`, true);
  } catch (e) {
    renderResultBox('tres_custom_draft', { ok: false, error: e.message });
  } finally { btn.disabled = false; btn.innerHTML = orig; }
}
function addFetchedModelPill(m) {
  const inp = document.getElementById('ec_models');
  if (!inp) return;
  const list = inp.value.split(/[,，\n;]+/).map(s => s.trim()).filter(Boolean);
  if (!list.includes(m)) list.push(m);
  inp.value = list.join(', ');
  const defInp = document.getElementById('ec_default_model');
  if (defInp && !defInp.value.trim()) defInp.value = m;
}
async function saveCustomDraft(btn) {
  const form = collectCustomForm();
  if (form.enabled && !form.default_model) {
    showCfgToast(uiT('sources.pick'), false);
    document.getElementById('ec_default_model')?.focus();
    return;
  }
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/provider/save', 'POST', { action: 'upsert_custom', ...form });
    if (!ok) { showCfgToast(data.error || '保存失败', false); return; }
    applyNewCfgState(data.state);
    editingCustom = null;
    afterApiSave(ok, data, data.saved_ref);
  } finally { btn.disabled = false; }
}
async function toggleCustomProvider(id, enabled) {
  const { ok, data } = await apiCall('/api/config/provider/save', 'POST', { action: 'toggle_custom', id, enabled });
  if (ok && data.state) { applyNewCfgState(data.state); renderProvidersTab(); }
}
async function deleteCustomProvider(id, name) {
  if (!confirm(`确定删除自定义渠道「${name}」吗？`)) return;
  const { ok, data } = await apiCall('/api/config/provider/save', 'POST', { action: 'delete_custom', id });
  if (ok && data.state) { applyNewCfgState(data.state); showCfgToast(`已删除 ${name}`, true); renderProvidersTab(); }
}

/* ---------------- Tab 2: 模型管理 ---------------- */
function extractAgyBakedEffort(modelName) {
  const m = String(modelName || '').match(/\(\s*(xhigh|high|medium|low)\s*\)\s*$|-(xhigh|high|medium|low)\s*$/i);
  if (!m) return null;
  return (m[1] || m[2] || '').toLowerCase();
}

function getProviderCatalogForRouting() {
  const list = [];
  (CFG_STATE.builtin_providers || []).filter(p => (p.connected ?? p.healthy) && p.models?.length).forEach(p => {
    list.push({ id: p.id, name: p.cli_api ? "Codex · API Key" : cleanUiTerm(p.name), listed: p.catalog_models || [], models: p.models || [] });
  });
  (CFG_STATE.custom_providers || []).filter(c => c.enabled && c.has_key && c.models?.length).forEach(c => {
    list.push({ id: `custom:${c.id}`, name: `${c.name}`, listed: c.catalog_models || [], models: [...new Set([...c.models, ...(c.catalog_models || [])])] });
  });
  return list;
}

function dailyModelChoices(slotKey) {
  const saved = CFG_STATE.effective_slots?.fast?.primary;
  const current = draftRoutingSlots.fast?.primary;
  const choices = CFG_STATE.daily_choices;
  if (slotKey !== 'fast' || !current || !saved || !choices ||
      current.provider_id !== saved.provider_id || current.model !== saved.model ||
      current.effort !== saved.effort) return '';
  const catalog = getProviderCatalogForRouting().find(x => x.id === current.provider_id);
  if (!catalog) return '';
  const buttons = (choices.options || []).filter(x => catalog.models.includes(x.model)).slice(0, 5)
    .map(x => `<button type="button" class="cbtn" data-model="${esc(x.model)}"
       onclick="onSlotModelChange('fast','primary',this.dataset.model)">${x.new ? esc(uiT('model_management.recent'))+' · ' : ''}${esc(x.model)}</button>`);
  if (!buttons.length && choices.listed !== false) return '';
  return `<div style="padding:4px 0 10px 0;font-size:12px;color:var(--mut)">
    ${choices.listed === false ? '<span style="color:var(--warn)">'+esc(uiT('model_management.not_listed'))+'</span> ' : ''}
    ${buttons.length ? esc(uiT('model_management.alternatives')) : ''}
    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:6px">${buttons.join('')}</div></div>`;
}

function renderRoutingTab() {
  if (!CFG_STATE) return;
  const catalog = getProviderCatalogForRouting();
  if (!catalog.length) {
    cfgBody.innerHTML = `<div class="d-card">${esc(uiT('overview.routing_empty'))}</div>`;
    return;
  }
  const catMap = {};
  catalog.forEach(p => catMap[p.id] = p);

  const curPresetLbl = uiT('model_management.preset_' + CFG_STATE.active_preset) || CFG_STATE.active_preset;
  const hasLegacyModels = Object.values(draftRoutingSlots).some(slot =>
    Object.values(slot || {}).some(item => item?.model && !item.model_policy));
  const renderTierSelector = (slotKey, tierKey, allowNone) => {
    const label = uiT('model_management.tier_' + tierKey);
    const slotObj = draftRoutingSlots[slotKey] || {};
    const cur = slotObj[tierKey] || {};
    const curPid = cur.provider_id || (allowNone ? 'none' : '');
    const provModels = (catMap[curPid]?.models || []).slice();

    const provOpts = [
      ...(!catMap[curPid] && curPid !== 'none' ? [`<option value="" selected disabled>${esc(uiT('model_management.provider_missing'))}</option>`] : []),
      ...(allowNone ? [`<option value="none" ${curPid==='none'?'selected':''}>— ${esc(uiT('model_management.fallback_none', { tier: label }))} —</option>`] : []),
      ...catalog.map(p => `<option value="${esc(p.id)}" ${p.id===curPid?'selected':''}>${esc(p.name)}</option>`)
    ].join('');

    const disabledAttr = !catMap[curPid] ? 'disabled' : '';
    const auto = cur.model_policy === 'auto';
    const legacy = cur.model && !cur.model_policy;
    const selected = cur.model || provModels[0] || '';
    if (selected && !provModels.includes(selected)) provModels.unshift(selected);
    const listed = new Set(catMap[curPid]?.listed || []);
    const modelOptions = (items, key) => items.length ? [
      '<optgroup label="' + esc(uiT(key)) + '">',
      ...items.map(m => `<option value="${esc(m)}" ${!legacy && !auto && m===selected?'selected':''}>${esc(m)}</option>`),
      '</optgroup>'
    ] : [];
    const mdlOpts = curPid === 'none'
      ? '<option value="">—</option>'
      : [
          ...(legacy ? [`<option selected disabled>${esc(uiT('model_management.keep_selection'))} · ${esc(selected)}</option>`] : []),
          `<option value="${esc(selected)}" data-follow="yes" ${auto?'selected':''}>${esc(uiT('model_management.follow_series'))} · ${esc(selected)}</option>`,
          ...modelOptions([...listed], 'sources.listed'),
          ...modelOptions(provModels.filter(m => !listed.has(m)), listed.size ? 'sources.manual' : 'model_management.pin_version')
        ].join('');

    const bakedEff = curPid === 'agy' ? extractAgyBakedEffort(cur.model) : null;
    const eff = bakedEff || cur.effort || 'medium';
    return `
      <div class="slot-tier-row">
        <span style="font-size:11.5px;font-weight:700;color:${tierKey==='primary'?'var(--cyan)':'var(--mut)'};">${esc(label)}</span>
        <select class="cfg-sel" onchange="onSlotProvChange('${slotKey}','${tierKey}',this.value)">${provOpts}</select>
        <select class="cfg-sel mono" ${disabledAttr} onchange="onSlotModelChange('${slotKey}','${tierKey}',this.value,this.selectedOptions[0]?.dataset.follow==='yes')">${mdlOpts}</select>
        <select class="cfg-sel" ${disabledAttr} onchange="onSlotEffortChange('${slotKey}','${tierKey}',this.value)">
          <option value="low" ${eff==='low'?'selected':''}>${esc(uiT('model_management.effort_low'))}</option>
          <option value="medium" ${eff==='medium'?'selected':''}>${esc(uiT('model_management.effort_medium'))}</option>
          <option value="high" ${eff==='high'?'selected':''}>${esc(uiT('model_management.effort_high'))}</option>
          <option value="xhigh" ${eff==='xhigh'?'selected':''}>${esc(uiT('model_management.effort_xhigh'))}</option>
        </select>
        <button class="cbtn" style="padding:5px 7px;" ${disabledAttr} title="${esc(uiT('model_management.model_id'))}" aria-label="${esc(uiT('model_management.model_id'))}" onclick="promptCustomSlotModel('${slotKey}','${tierKey}')">✎</button>
      </div>`;
  };

  const slotCards = (CFG_STATE.slot_definitions || []).map(sd => `
    <div class="cfg-card">
      <div class="cfg-row">
        <div>
          <div class="d-name" style="font-size:14px;color:var(--cyan);">${esc(uiT('overview.slot_' + sd.slot) || sd.title)}</div>
          <div class="d-desc" style="margin-top:2px;">${esc(uiT('overview.slot_sub_' + sd.slot) || sd.subtitle)}</div>
        </div>
        <button class="cbtn ok" onclick="testSlotPrimary('${esc(sd.slot)}', this)">${esc(uiT('model_management.test_slot'))}</button>
      </div>
      ${renderTierSelector(sd.slot, 'primary', false)}
      ${dailyModelChoices(sd.slot)}
      ${renderTierSelector(sd.slot, 'fallback_1', true)}
      ${renderTierSelector(sd.slot, 'fallback_2', true)}
      <div class="test-res" id="tres_slot_${esc(sd.slot)}"></div>
    </div>`).join('');

  cfgBody.innerHTML = `
    <div class="cfg-card hi" style="margin-bottom:14px;">
      <div class="cfg-row">
        <div>
          <span style="font-size:12.5px;color:var(--mut);">${esc(uiT('model_management.preset_current'))}</span>
          <b style="font-size:13.5px;color:var(--ok);">${esc(curPresetLbl)}</b>
        </div>
        <div style="display:flex;gap:7px;flex-wrap:wrap;">
          <button class="cbtn" onclick="applyRoutingPreset('default_dual_oauth')">${esc(uiT('model_management.preset_default_dual_oauth'))}</button>
          <button class="cbtn pri" onclick="applyRoutingPreset('dec08_post_gpt')">${esc(uiT('model_management.preset_dec08_post_gpt'))}</button>
          <button class="cbtn" onclick="applyRoutingPreset('pure_api')">${esc(uiT('model_management.preset_pure_api'))}</button>
          <button class="cbtn" onclick="applyRoutingPreset('system_default')">${esc(uiT('model_management.preset_reset'))}</button>
        </div>
      </div>
    </div>
    <div class="cfg-grid-2">${slotCards}</div>
    <div style="display:flex;justify-content:flex-end;gap:10px;padding-top:4px;">
      ${hasLegacyModels ? `<button class="cbtn" onclick="followLegacyModels()">${esc(uiT('model_management.follow_legacy'))}</button>` : ''}
      <button class="cbtn pri" style="padding:10px 24px;font-size:13.5px;" onclick="saveCustomRoutingSlots(this)">${esc(uiT('overview.routing_save'))}</button>
    </div>
  `;
}

function markRoutingDraftDirty() {
  routingDraftDirty = true;
  routingDraftVersion++;
}

function followLegacyModels() {
  markRoutingDraftDirty();
  for (const slot of Object.values(draftRoutingSlots)) {
    for (const item of Object.values(slot || {})) {
      if (item?.model && !item.model_policy) item.model_policy = 'auto';
    }
  }
  renderRoutingTab();
}

function onSlotProvChange(slotKey, tierKey, newPid) {
  markRoutingDraftDirty();
  if (!draftRoutingSlots[slotKey]) draftRoutingSlots[slotKey] = {};
  if (newPid === 'none') {
    draftRoutingSlots[slotKey][tierKey] = null;
  } else {
    const cat = getProviderCatalogForRouting().find(p => p.id === newPid);
    const firstModel = (cat && cat.models && cat.models[0]) || '';
    const baked = newPid === 'agy' ? extractAgyBakedEffort(firstModel) : null;
    const prevEff = baked || draftRoutingSlots[slotKey][tierKey]?.effort || 'medium';
    draftRoutingSlots[slotKey][tierKey] = { provider_id: newPid, model: firstModel, effort: prevEff, model_policy: 'auto' };
  }
  renderRoutingTab();
}
function onSlotModelChange(slotKey, tierKey, newModel, follow = false) {
  const item = draftRoutingSlots[slotKey]?.[tierKey];
  if (!item) return;
  markRoutingDraftDirty();
  item.model = newModel;
  item.model_policy = follow ? 'auto' : 'pinned';
  if (item.provider_id === 'agy') {
    const baked = extractAgyBakedEffort(newModel);
    if (baked) item.effort = baked;
  }
  renderRoutingTab();
}
function onSlotEffortChange(slotKey, tierKey, newEff) {
  const item = draftRoutingSlots[slotKey]?.[tierKey];
  if (!item) return;
  markRoutingDraftDirty();
  item.effort = newEff;
  if (item.provider_id === 'agy' && item.model) {
    const effCap = { low: 'Low', medium: 'Medium', high: 'High', xhigh: 'XHigh' }[newEff] || 'Medium';
    const candidate = item.model.replace(/\(\s*(xhigh|high|medium|low)\s*\)\s*$/i, `(${effCap})`);
    const cat = getProviderCatalogForRouting().find(p => p.id === 'agy');
    if (cat && (cat.models || []).includes(candidate)) {
      item.model = candidate;
    } else {
      const baked = extractAgyBakedEffort(item.model);
      if (baked) item.effort = baked;
    }
    renderRoutingTab();
  }
}
function promptCustomSlotModel(slotKey, tierKey) {
  const cur = draftRoutingSlots[slotKey]?.[tierKey];
  if (!cur) return;
  const typed = prompt(uiT('model_management.model_id'), cur.model || '');
  if (typed !== null && typed.trim()) {
    markRoutingDraftDirty();
    cur.model = typed.trim();
    cur.model_policy = 'pinned';
    if (cur.provider_id === 'agy') {
      const baked = extractAgyBakedEffort(cur.model);
      if (baked) cur.effort = baked;
    }
    renderRoutingTab();
  }
}
function testSlotPrimary(slotKey, btn) {
  const pri = draftRoutingSlots[slotKey]?.primary;
  if (!pri || !pri.provider_id) return;
  const pid = pri.provider_id.startsWith('custom:') ? pri.provider_id.slice(7) : pri.provider_id;
  runQuickTest(btn, `tres_slot_${slotKey}`, { provider_id: pid, model: pri.model });
}
async function applyRoutingPreset(presetName) {
  const savedVersion = routingDraftVersion;
  const { ok, data } = await apiCall('/api/config/routing/save', 'POST', { preset: presetName });
  if (ok && data.state) {
    if (routingDraftVersion === savedVersion) routingDraftDirty = false;
    applyNewCfgState(data.state);
    showCfgToast(uiT('model_management.preset_saved'), true);
    renderRoutingTab();
  } else {
    showCfgToast(data.error || uiT('model_management.preset_failed'), false);
  }
}
async function saveCustomRoutingSlots(btn) {
  const savedVersion = routingDraftVersion;
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/config/routing/save', 'POST', {
      active_preset: 'custom',
      routing_slots: draftRoutingSlots
    });
    if (ok && data.state) {
      if (routingDraftVersion === savedVersion) routingDraftDirty = false;
      applyNewCfgState(data.state);
      showCfgToast(uiT('overview.routing_saved'), true);
      renderRoutingTab();
    } else {
      showCfgToast(data.error || uiT('overview.routing_save_failed'), false);
    }
  } finally { btn.disabled = false; }
}

/* ---------------- Tab 3: 管理密码 ---------------- */
function renderSecurityTab() {
  const rollbackCard = isLive() ? `
    <div class="cfg-card" id="evolveRollbackCard">
      <div class="d-name" data-ui="evolve.title">${esc(uiT('evolve.title'))}</div>
      <p class="d-desc" role="status">${esc(uiT('evolve.loading'))}</p>
      <div><button class="cbtn danger" type="button" data-ui="evolve.action" disabled>${esc(uiT('evolve.action'))}</button></div>
    </div>` : '';
  cfgBody.innerHTML = `
    <div class="cfg-grid-2">
      <div class="cfg-card">
        <div class="d-name" style="font-size:14px;color:var(--cyan);">修改本机管理密码</div>
        <div>
          <label class="cfg-lbl">当前管理密码</label>
          <input type="password" class="cfg-inp" id="sec_cur_pw" placeholder="输入当前密码…"/>
        </div>
        <div>
          <label class="cfg-lbl">新管理密码（至少 4 位）</label>
          <input type="password" class="cfg-inp" id="sec_new_pw1" placeholder="输入新密码…"/>
        </div>
        <div>
          <label class="cfg-lbl">确认新密码</label>
          <input type="password" class="cfg-inp" id="sec_new_pw2" placeholder="再次输入新密码…"/>
        </div>
        <div style="padding-top:4px;">
          <button class="cbtn pri" onclick="submitChangePw(this)">更新管理密码</button>
        </div>
      </div>

      <div class="cfg-card">
        <div class="d-name" style="font-size:14px;color:var(--cyan);">本机访问与密钥保护规则</div>
        <div class="d-desc" style="line-height:1.7;">
          1. <b>本地回环绑定</b>：配置服务仅监听 <code>127.0.0.1:47295</code>，不向局域网或公网暴露端口。<br/>
          2. <b>全链路密钥脱敏</b>：静态 <code>jarvis_cockpit.html</code> 不包含任何密钥，查询接口仅返回掩码。<br/>
          3. <b>防暴力试错</b>：密码哈希存储于 <code>app/.cockpit_auth.json</code>，连续输错 5 次锁定 5 分钟。<br/>
          4. <b>关窗自动回收</b>：关闭总览窗口约 12 秒后，本机微服务端进程自动退出。
        </div>
        <div style="margin-top:auto;padding-top:8px;">
          <button class="cbtn danger" onclick="lockAndCloseCfg()">立即锁定并退出</button>
        </div>
      </div>
    </div>${rollbackCard}`;
  if (rollbackCard) void loadEvolutionRollback(document.getElementById('evolveRollbackCard'));
}

async function loadEvolutionRollback(card) {
  const status = card.querySelector('[role="status"]');
  const button = card.querySelector('button');
  try {
    const { ok, data } = await apiCall('/api/evolve/status');
    if (!ok || !data.can_rollback) {
      status.textContent = data.error || uiT(ok ? 'evolve.empty' : 'evolve.unavailable');
      return;
    }
    status.textContent = fmtX(uiT('evolve.target'), { id: data.session_id });
    button.onclick = async () => {
      button.disabled = true;
      status.textContent = uiT('evolve.running');
      try {
        const result = await apiCall('/api/evolve/rollback', 'POST', {
          confirmed: true,
          expected_diff_sha256: data.diff_sha256,
          expected_head: data.current_head,
          expected_session_id: data.session_id,
        });
        status.textContent = result.ok
          ? fmtX(uiT('evolve.done'), { head: result.data.rolled_back_to.slice(0, 12) })
          : result.data.error || uiT('evolve.unavailable');
        if (result.status === 401) {
          closeCfgModal();
          await ensureUnlockedThen(loadConfigStateAndOpen);
        }
      } catch (_) {
        status.textContent = uiT('evolve.unavailable');
      }
    };
    button.disabled = false;
  } catch (_) {
    status.textContent = uiT('evolve.unavailable');
  }
}

async function submitChangePw(btn) {
  const cur = document.getElementById('sec_cur_pw')?.value || '';
  const n1 = (document.getElementById('sec_new_pw1')?.value || '').trim();
  const n2 = (document.getElementById('sec_new_pw2')?.value || '').trim();
  if (n1.length < 4) { showCfgToast('新密码至少需要 4 位字符', false); return; }
  if (n1 !== n2) { showCfgToast('两次输入的新密码不一致', false); return; }
  btn.disabled = true;
  try {
    const { ok, data } = await apiCall('/api/auth/change-password', 'POST', { current_password: cur, new_password: n1 });
    showCfgToast(data.message || data.error, ok);
    if (ok) renderSecurityTab();
  } finally { btn.disabled = false; }
}
