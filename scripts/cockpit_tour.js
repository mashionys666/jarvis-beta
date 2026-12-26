const TOUR_I18N = {
  'zh-CN': {
    guide:'引导', replay:'重新查看引导', update:'检查更新', close:'关闭',
    protect:'更新只替换程序文件。记忆和账户配置留在原处，遇到无法合并的定制将暂停更新。',
    backup:'程序改动将在更新前备份到 build/backup_*，请勿同时使用 Git 拉取。', apply:'安装更新',
    current:'已是最新版本', applied:'更新已完成，正在刷新…', offline:'请通过桌面总览入口打开实时配置舱。', owner:'当前为作者私有母仓，请通过开发流迭代并向公开仓单向导出。',
    new_ver:'✨ 发现新版本', updating:'正在更新…', detail:'详情', later:'稍后',
    updating_title:'正在更新程序…',
    updating_msg:'正在下载并校验官方签名包，检查本地定制并备份程序文件…',
    restarting_title:'升级完成，正在重连…',
    restarting_msg:'新版本写入完成，正在等待后台服务重启并自动刷新页面…',
    restart_failed:'更新已安装，尚未连上后台',
    restart_timeout:'请重试连接，或关闭总览后重新打开。无需再次安装更新。',
    reconnect:'重试连接',
    retry_apply:'重试更新'
  },
  en: {
    guide:'Guide', replay:'Replay guide', update:'Check for updates', close:'Close',
    protect:'Updates replace engine files only. Personal data stays in place. Conflicting changes stop the update.',
    backup:'Local code changes will be backed up to build/backup_* before updating.',apply:'Apply update',
    current:'Already up to date', applied:'Update complete, reloading…', offline:'Open the live cockpit from the desktop launcher.', owner:'Private author repository. Use the development and public export workflow.',
    new_ver:'✨ Update available', updating:'Updating…', detail:'Details', later:'Later',
    updating_title:'Applying update…',
    updating_msg:'Downloading and verifying signed package. Memory and keys stay untouched (5–15s)…',
    restarting_title:'Update complete, reconnecting…',
    restarting_msg:'New version installed. Waiting for console restart to reload automatically…',
    restart_failed:'Update installed, waiting for the console',
    restart_timeout:'Retry the connection or reopen the console. The update is already installed.',
    reconnect:'Reconnect',
    retry_apply:'Retry update'
  }
};
const tourCopy = () => TOUR_I18N[CUR_LANG] || TOUR_I18N['zh-CN'];
const tourText = (key, values) => uiT('onboarding.' + key, values);
let tourStarted = false, tourWaiting = false, tourStatus = DATA.onboarding, tourRelease;
let tourPage = '', tourAnswers = {}, tourRealName = '', tourSavedTitle = '';
let tourShouldGreet = false, tourConfigured = false, tourApi = 'dom';

function tourLabels() {
  const version = document.getElementById('installedVersion');
  if (version) {
    if (!version.dataset.version) version.textContent = uiT('topbar.version_unknown');
    version.title = uiT('topbar.installed') + ' ' + version.textContent + ' · ' + tourCopy().update;
    version.setAttribute('aria-label', version.title);
  }
  const labels = {
    'tour-guide': uiT('overview.guide') || tourCopy().guide,
    'tour-update': tourCopy().update,
    tourReplayBtn: uiT('overview.replay_guide') || tourCopy().replay
  };
  for (const [id, label] of Object.entries(labels)) {
    const button = document.getElementById(id);
    if (button) button.textContent = label;
  }
}

function tourOverview(ov) {
  if (ov.release_integrity) tourRelease = ov.release_integrity;
  if (ov.onboarding) tourStatus = ov.onboarding;
  if (ov.agent_name) tourRealName = ov.agent_name;
  const vet = !!tourStatus?.veteran;
  const guide = document.getElementById('tour-guide');
  if (guide) guide.hidden = vet;
  if (typeof ov.any_provider_connected === 'boolean') tourConfigured = ov.any_provider_connected;
  if (!tourStarted && typeof location !== 'undefined' && location.hash === '#connect') {
    tourStarted = true;
    tourBrain();
    return;
  }
  // Only a login for the requested provider may advance the guide automatically.
  if (tourWaiting && tourWaiting !== 'api' && ov.connected_providers?.includes(tourWaiting)) {
    closeCfgModal();
    tourIcebreaker();
  } else if (!tourStarted && !vet && tourStatus?.needs_onboarding) {
    startTour();
  } else if (tourPage === 'persona' && tourAnswers.agent_name?.trim()) {
    setCockpitBrand(tourAnswers.agent_name.trim());
  }
}

function stopTourWait() {
  tourWaiting = false;
  document.getElementById('tourApiNext')?.remove();
  document.getElementById('cfgBody')?.classList.remove('tour-api', 'tour-login');
  document.getElementById('tourLoginIntro')?.remove();
}

function dismissTour() {
  stopTourWait();
  document.getElementById('tourPane')?.remove();
  if (tourPage === 'persona' && tourRealName) setCockpitBrand(tourRealName);
  tourPage = '';
}

function tourElement(tag, parent, value = '', cls = '') {
  const el = document.createElement(tag);
  el.textContent = value;
  el.className = cls;
  parent.appendChild(el);
  return el;
}

function tourButton(parent, label, action, cls = 'cbtn') {
  const btn = tourElement('button', parent, label, cls);
  btn.type = 'button';
  btn.onclick = async () => {
    btn.disabled = true;
    try { await action(); }
    catch (err) {
      const pane = document.getElementById('tourPane');
      if (!pane) showCfgToast(err.message, false);
      else {
        const alert = pane.querySelector('[role=alert]') || tourElement('p', pane, '', 'tour-error');
        alert.setAttribute('role', 'alert');
        alert.textContent = err.message;
      }
    }
    finally { btn.disabled = false; }
  };
  return btn;
}

function spotlight(target, title, content) {
  document.getElementById('tourPane')?.remove();
  const pane = tourElement('aside', document.body, '', 'tour-pane');
  pane.id = 'tourPane';
  pane.setAttribute('aria-labelledby', 'tourHeading');
  if (target === '#cfgLaunchBtn') pane.classList.add('tour-pane-top');
  const header = tourElement('header', pane);
  const heading = tourElement('h2', header, title);
  heading.id = 'tourHeading';
  heading.tabIndex = -1;
  tourButton(header, tourCopy().close, dismissTour, 'tour-close');
  content(pane);
  heading.focus({ preventScroll: true });
}

async function tourPost(url, body, next, onUnauthorized) {
  if (!isLive()) throw new Error(tourCopy().offline);
  const res = await apiCall(url, 'POST', body);
  if (res.status === 401) {
    if (onUnauthorized) return onUnauthorized();
    await ensureUnlockedThen(() => tourPost(url, body, next));
    return;
  }
  if (!res.ok) throw new Error(res.data.error || res.status);
  next?.(res.data);
}

function startTour() {
  if (tourPage) dismissTour();
  tourStarted = true;
  tourAnswers = {};
  tourSavedTitle = '';
  tourShouldGreet = false;
  tourConfigured = !!(tourStatus?.brain_lit ?? DATA.overview.any_provider_connected);
  if (tourConfigured) tourIcebreaker();
  else tourBrain();
}

function tourBrain() {
  tourPage = 'brain';
  spotlight('#cfgLaunchBtn', tourText('brain_title'), pane => {
    tourElement('p', pane, tourText('brain_intro'));
    const choices = tourElement('div', pane, '', 'tour-choices');
    for (const [id, label, detail] of [
      ['codex', 'chatgpt', 'chatgpt_hint'],
      ['agy', 'google', 'google_hint'],
      ['api', 'deepseek', 'deepseek_hint'],
    ]) {
      const row = tourButton(choices, '', () => tourConnect(id), 'tour-choice');
      tourElement('strong', row, tourText(label));
      tourElement('span', row, tourText(detail));
      tourElement('b', row, '→').setAttribute('aria-hidden', 'true');
    }
    const actions = tourElement('div', pane, '', 'tour-actions');
    tourButton(actions, tourText('brain_later'), tourIcebreaker);
    if (isLive()) mountNetProbe(tourElement('div', pane, '', 'tour-network'), 'all', tourText('network_probe'));
    tourButton(actions, tourText('skip'), tourSkip, 'tour-close');
  });
}

async function tourConnect(provider) {
  closeDrawer();
  activeCfgTab = 'providers';
  await ensureUnlockedThen(async () => {
    if (tourPage !== 'brain' || !await loadConfigStateAndOpen()) return;
    stopTourWait();
    tourWaiting = provider;
    if (provider === 'api') {
      tourApi = 'dom';
      guideApiEditor();
    } else {
      const button = document.querySelector('#cfgAccountConnections [data-oauth-target="' + provider + '"]');
      if (CFG_STATE?.builtin_providers?.some(p => p.id === provider && p.connected)) {
        tourConfigured = true;
        closeCfgModal();
        tourIcebreaker();
      } else if (button) {
        guideLogin();
        if (button.disabled) return;
        // A missing CLI needs an explicit install click. The existing OAuth poller owns progress.
        if (CFG_STATE.cli_installed?.[provider]) await triggerOauthAction(provider, button);
        else {
          button.scrollIntoView({block:'center'});
          button.focus({preventScroll:true});
        }
      }
    }
  });
}

function guideLogin() {
  if (!['codex', 'agy'].includes(tourWaiting) || activeCfgTab !== 'providers') return;
  const section = document.getElementById('cfgAccountConnections');
  if (!section || document.getElementById('tourLoginIntro')) return;
  // Keep the existing login controls, progress, cancellation and error actions.
  cfgBody.classList.add('tour-login');
  const intro = tourElement('div', cfgBody, '', 'cfg-card');
  intro.id = 'tourLoginIntro';
  intro.dataset.provider = tourWaiting;
  const service = tourWaiting === 'codex' ? 'chatgpt' : 'google';
  tourElement('h2', intro, tourText(service));
  tourElement('p', intro, tourText(service + '_hint'), 'tour-note');
  tourElement('p', intro, tourText(CFG_STATE.cli_installed?.[tourWaiting] ?
    'auth_browser' : 'auth_install'), 'tour-note');
  section.before(intro);
  const back = tourButton(intro, tourText('change_service'), () => {
    closeCfgModal();
    document.querySelector('#tourPane .tour-choice')?.focus();
  });
  back.classList.add('tour-login-back');
  cfgBody.scrollTop = 0;
}

// Saving a key is not evidence of provider connectivity. Do not spend user quota on save.
function guideApiEditor() {
  if (activeCfgTab !== 'providers') return;
  const guided = tourWaiting === 'api';
  const form = document.getElementById('cfgApiKeys');
  if (!form || form.querySelector('.tour-services')) return;
  if (guided) form.open = true;
  if (guided) cfgBody.classList.add('tour-api');
  const choices = tourElement('div', form, '', 'tour-services');
  form.querySelector('summary').after(choices);
  const grid = form.querySelector('.cfg-grid-3');
  const cards = Array.from(grid.children);
  const services = [['dom','DeepSeek'], ['oai','OpenAI'], ['gem','Gemini'], ['other',tourText('other')]];
  function choose(id, focus) {
    if (guided) tourApi = id;
    form.dataset.api = id;
    cards.forEach((card,i) => { card.hidden = services[i][0] !== id; });
    Array.from(choices.children).forEach((button,i) =>
      button.setAttribute('aria-pressed', String(services[i][0] === id)));
    if (focus) document.getElementById('bi_' + id + '_key')?.focus({preventScroll:true});
  }
  services.forEach(([id,label]) => tourButton(choices, label, () => choose(id,true)));
  services.forEach(([id], i) => choices.children[i].dataset.service = id);
  choose(guided ? tourApi : editingCustom ? 'other' : 'dom', guided);
  if (guided) cfgBody.scrollTop = 0;
}

function offerTourContinue() {
  if (tourWaiting !== 'api' || tourPage !== 'brain') return;
  const footer = document.querySelector('#cfgMask .cfg-foot');
  if (!footer || document.getElementById('tourApiNext')) return;
  const strip = tourElement('div', footer, '', 'tour-api-next');
  strip.id = 'tourApiNext';
  tourElement('span', strip, tourText('saved_notice')).setAttribute('role', 'status');
  tourButton(strip, tourText('continue'), () => { closeCfgModal(); tourIcebreaker(); }, 'cbtn pri');
}

function tourIcebreaker() {
  stopTourWait();
  if (typeof location !== 'undefined' && location.hash === '#connect' && tourStatus?.onboarded) {
    tourFinish();
    return;
  }
  tourRealName ||= cockpitAgentName();
  setCockpitBrand(tourAnswers.agent_name?.trim() || tourRealName);
  tourPage = 'persona';
  renderTourQuestion();
}

function tourAnswerField(parent, key, limit) {
  const label = tourElement('label', parent, tourText(key + '_label'), 'cfg-lbl');
  const input = tourElement('input', label, '', 'cfg-inp');
  input.id = 'tour-' + key;
  input.maxLength = limit;
  input.value = tourAnswers[key] || '';
  input.placeholder = tourText('custom');
  const update = () => {
    tourAnswers[key] = input.value;
    if (key === 'agent_name') setCockpitBrand(input.value.trim() || tourRealName);
  };
  input.oninput = update;
  const chips = tourElement('div', parent, '', 'tour-chips');
  for (const preset of tourText(key + '_presets').split('|')) {
    if (!preset) continue;
    tourButton(chips, preset, () => {
      input.value = preset;
      update();
      input.focus();
    });
  }
}

function renderTourQuestion() {
  spotlight('', tourText('persona_title'), pane => {
    const writable = isLive() && !tourStatus?.is_owner_repo;
    tourElement('p', pane, tourText(tourConfigured ? 'configured_intro' : 'offline_intro'));
    const names = tourElement('div', pane, '', 'tour-names');
    tourAnswerField(tourElement('div', names), 'owner_title', 16);
    tourAnswerField(tourElement('div', names), 'agent_name', 24);
    const more = tourElement('details', pane, '', 'tour-more');
    more.open = !!(tourAnswers.focus_areas || tourAnswers.style);
    tourElement('summary', more, tourText('more'));
    tourAnswerField(more, 'focus_areas', 80);
    tourAnswerField(more, 'style', 60);
    if (writable) tourElement('p', pane, tourText('save_hint'), 'tour-note');
    const actions = tourElement('div', pane, '', 'tour-actions');
    tourButton(actions, tourText('back'), () => { setCockpitBrand(tourRealName); tourBrain(); });
    tourButton(actions, tourText('skip'), tourSkip, 'tour-close');
    tourButton(actions, tourText(writable ? 'save' : 'next'), () => writable
      ? tourPost('/api/onboarding/complete', tourAnswers, data => {
          if (data.onboarding) tourStatus = data.onboarding;
          tourRealName = data.agent_name;
          tourSavedTitle = data.owner_title;
          tourShouldGreet = true;
          applyIdentityBrand(data.agent_name);
          tourFinish();
        })
      : tourFinish(), 'cbtn pri');
  });
}

function tourSkip() {
  return isLive() && tourStatus?.needs_onboarding
    ? tourPost('/api/onboarding/skip', {}, () => {
        tourStatus = { ...tourStatus, needs_onboarding: false };
        tourFinish();
      })
    : tourFinish();
}

function translateTour() {
  tourLabels();
  if (tourPage === 'brain') tourBrain();
  if (tourPage === 'persona') renderTourQuestion();
  if (tourPage === 'done') tourFinish();
  if (pendingUpdateInfo && !updateBubbleDismissed) renderUpdateBubble(pendingUpdateInfo);
}

function tourFinish() {
  stopTourWait();
  if (tourRealName) setCockpitBrand(tourRealName);
  tourPage = 'done';
  spotlight('[data-node="kit"]', tourText(tourConfigured ? 'done_title' : 'later_title'), pane => {
    tourElement('p', pane, !tourConfigured ? tourText('later_hint') : tourSavedTitle ? tourText('done_personal', { owner_title: tourSavedTitle }) : tourText('done_hint'));
    const actions = tourElement('div', pane, '', 'tour-actions');
    if (!tourConfigured) tourButton(actions, tourText('connect_now'), tourBrain);
    tourButton(actions, tourText('open_hud'), () =>
      tourPost('/api/hud/wake', { onboarding_greeting: tourShouldGreet }, dismissTour), 'cbtn pri');
    tourButton(actions, tourText('stay'), dismissTour);
  });
}

function versionChange(remote) {
  const local = document.getElementById('installedVersion')?.dataset?.version;
  const target = String(remote || '').replace(/^v/i, '');
  if (!local) return target ? uiT('topbar.version_unknown') + ' → v' + target : '';
  const current = local ? 'v' + local : '';
  return target && target !== local ? [current, 'v' + target].filter(Boolean).join(' → ') : current;
}

function updateDescription(data) {
  if (!data.update_available) return '';
  return (CUR_LANG === 'en' && data.remote_message_en) || data.remote_message || '';
}

async function showUpdate(){
  const t=tourCopy(), dialog=document.getElementById('releaseDialog');
  if (!dialog || updateApplying) return;
  if (updateStage === 'restart-error') {
    updateBubbleDismissed = false;
    renderUpdateBubble(pendingUpdateInfo);
    return;
  }
  dialog.replaceChildren();tourElement('h3',dialog,t.update);
  const version = tourElement('p', dialog, '', 'release-version');
  const display = remote => {
    const text = versionChange(remote);
    version.textContent = text ? uiT('topbar.installed') + ' ' + text : uiT('topbar.version_unknown');
  };
  display();
  const info=tourElement('p',dialog,'…');
  tourElement('p',dialog,t.protect);
  tourButton(dialog,t.close,()=>dialog.close());dialog.showModal();
  try{
    if(!isLive()){info.textContent=t.offline;return;}
    const res=await apiCall('/api/update/check');
    const data=res.data, badge=data.release_integrity || tourRelease;
    if (data.update_available && data.remote_version) display(data.remote_version);
    info.textContent=[badge?.[CUR_LANG==='en'?'badge_en':'badge_zh'],data.is_author_private_repo?t.owner:(!data.remote_version && data.remote_short_sha),
      updateDescription(data),data.error,data.message,(!data.message && !data.is_author_private_repo && data.ok && !data.update_available)?t.current:'',
      (data.git_head || badge?.modified_files?.length)?t.backup:''].filter(Boolean).join('\n');
    if (data.update_available) {
      pendingUpdateInfo = data;
      tourButton(dialog, t.apply, async () => {
        dialog.close();
        updateBubbleDismissed = false;
        await applyCockpitUpdate(data);
      });
    }
  }catch(err){info.textContent=err.message;}
}

let pendingUpdateInfo = null, updateBubbleDismissed = false, updateApplying = false;
let updateStage = 'idle', updateLastError = '', updateChecking = false, lastUpdateCheck = 0;
let previousCockpitInstance = '';

async function waitForRestartAndReload(previous) {
  // The old server still answers while its delayed shutdown is pending.
  if (typeof previous !== 'string' || !previous) throw new Error(tourCopy().restart_timeout);
  for (let attempt = 0; attempt < 16; attempt++) {
    await new Promise(resolve => setTimeout(resolve, attempt ? 600 : 900));
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 1200);
    try {
      const response = await fetch('/api/ping?restart=1', {
        headers: { 'X-Cockpit-Req': '1' }, cache: 'no-store', credentials: 'same-origin',
        redirect: 'error', signal: controller.signal
      });
      if (!response.ok) continue;
      const reply = await response.json();
      if (reply?.ok !== true || reply.app !== 'jarvis_cockpit' ||
          typeof reply.server_instance !== 'string' || !reply.server_instance ||
          reply.server_instance === previous) continue;
    } catch (_) {
      continue;
    } finally {
      clearTimeout(timeout);
    }
    location.reload();
    return;
  }
  throw new Error(tourCopy().restart_timeout);
}

async function applyCockpitUpdate(infoOverride) {
  if (updateApplying) return;
  const reconnect = updateStage === 'restart-error';
  pendingUpdateInfo = infoOverride || pendingUpdateInfo || { update_available: true };
  updateBubbleDismissed = false;
  updateApplying = true;
  updateStage = reconnect ? 'restarting' : 'downloading';
  updateLastError = '';
  renderUpdateBubble(pendingUpdateInfo);
  let restart;
  try {
    if (reconnect) {
      await waitForRestartAndReload(previousCockpitInstance);
      return;
    }
    await tourPost('/api/update/apply', {remote_sha: pendingUpdateInfo.remote_sha}, data => {
      updateStage = 'restarting';
      renderUpdateBubble(pendingUpdateInfo);
      showCfgToast(tourCopy().applied);
      previousCockpitInstance = data.server_instance;
      restart = waitForRestartAndReload(previousCockpitInstance);
    }, async () => {
      updateApplying = false;
      updateStage = 'idle';
      renderUpdateBubble(pendingUpdateInfo);
      await ensureUnlockedThen(() => applyCockpitUpdate());
    });
    if (restart) await restart;
  } catch (err) {
    updateApplying = false;
    updateStage = updateStage === 'restarting' ? 'restart-error' : 'error';
    updateLastError = String(err?.message || err);
    renderUpdateBubble(pendingUpdateInfo);
    showCfgToast(updateLastError, false);
  }
}

function renderUpdateBubble(data) {
  if (!document.body?.appendChild || updateBubbleDismissed || !data?.update_available) return;
  const t = tourCopy();
  let box = document.getElementById('updateToastBubble');
  if (!box) {
    box = document.createElement('aside');
    box.id = 'updateToastBubble';
    box.className = 'update-bubble';
    box.setAttribute('role', 'status');
    document.body.appendChild(box);
  }
  const restarting = updateStage === 'restarting';
  const active = updateStage === 'downloading' || restarting;
  const reconnect = updateStage === 'restart-error';
  const failed = updateStage === 'error' || reconnect;
  box.classList.toggle('is-updating', active);
  box.classList.toggle('is-done', restarting);
  box.replaceChildren();
  const hd = tourElement('div', box, '', 'update-bubble-hd');
  const titleWrap = tourElement('div', hd, '', 'update-bubble-title');
  let message;
  let label;
  if (active) {
    tourElement('span', titleWrap, '', 'update-spinner').setAttribute('aria-hidden', 'true');
    tourElement('span', titleWrap, restarting ? t.restarting_title : t.updating_title);
    message = restarting ? t.restarting_msg : t.updating_msg;
    label = restarting ? t.applied : t.updating;
  } else {
    tourElement('span', titleWrap, reconnect ? t.restart_failed : t.new_ver);
    tourButton(hd, '×', () => { updateBubbleDismissed = true; box.remove(); }, 'tour-close')
      .setAttribute('aria-label', t.close);
    const firstLine = String(updateDescription(data)).split(/\r?\n/)[0].trim();
    const summary = firstLine.length > 76 ? firstLine.slice(0, 75) + '…' : firstLine;
    message = failed ? updateLastError : summary || t.protect;
    label = reconnect ? t.reconnect : failed ? t.retry_apply : t.apply;
  }
  const verTag = data.remote_version ? versionChange(data.remote_version) : (data.remote_short_sha ? ('#' + data.remote_short_sha) : '');
  if (verTag) tourElement('span', titleWrap, verTag, 'update-bubble-ver mono');
  tourElement('div', box, message, 'update-bubble-msg');
  if (active) {
    const progress = tourElement('div', box, '', 'update-progress');
    progress.setAttribute('aria-hidden', 'true');
    tourElement('div', progress, '', 'update-progress-bar');
  }
  const actions = tourElement('div', box, '', 'update-bubble-act');
  if (!reconnect) tourButton(actions, t.detail, showUpdate, 'cbtn').disabled = active;
  tourButton(actions, label, () => applyCockpitUpdate(), 'cbtn pri').disabled = active;
}

async function autoCheckCockpitUpdate() {
  if (!isLive() || updateChecking || document.hidden || updateBubbleDismissed || updateStage !== 'idle') return;
  if (lastUpdateCheck && Date.now() - lastUpdateCheck < 6 * 3600000) return;
  updateChecking = true;
  lastUpdateCheck = Date.now();
  try {
    const res = await apiCall('/api/update/check');
    if (updateStage === 'idle' && res.ok && res.data && !res.data.is_author_private_repo && res.data.update_available) {
      pendingUpdateInfo = res.data;
      renderUpdateBubble(res.data);
    }
  } catch (_) {
    // Recheck when the tab is next active after a network failure.
    lastUpdateCheck = 0;
  } finally { updateChecking = false; }
}

tourLabels();
if (typeof isLive === 'function' && isLive() && typeof setInterval === 'function') {
  document.addEventListener('visibilitychange', autoCheckCockpitUpdate);
  setInterval(autoCheckCockpitUpdate, 6 * 3600000);
}
if (typeof isLive === 'function' && isLive() && typeof setTimeout === 'function') setTimeout(autoCheckCockpitUpdate, 900);
