const TOUR_I18N = {
  'zh-CN': {
    guide:'引导', replay:'重新查看引导', update:'检查更新', close:'关闭',
    protect:'您的所有记忆档案、API Key 与模型配置均独立存储于保护区，升级绝不覆盖。',
    backup:'本地代码将自动备份至 build/backup_* 后升级。', apply:'立即无损更新',
    current:'已是最新版本', applied:'更新已完成，正在刷新…', offline:'请通过桌面总览入口打开实时配置舱。', owner:'当前为作者私有母仓，请通过开发流迭代并向公开仓单向导出。',
    new_ver:'✨ 发现新版本', updating:'正在无损更新…', detail:'详情', later:'稍后',
    updating_title:'正在无损升级…',
    updating_msg:'正在下载并校验官方签名包，保护区记忆与密钥不受影响（约 5–15 秒）…',
    restarting_title:'升级完成，正在重连…',
    restarting_msg:'新版本写入完成，正在等待后台服务重启并自动刷新页面…',
    retry_apply:'重试更新'
  },
  en: {
    guide:'Guide', replay:'Replay guide', update:'Check for updates', close:'Close',
    protect:'Your memory, API keys and model settings are protected during updates.',
    backup:'Local code changes will be backed up to build/backup_* before updating.',apply:'Apply update',
    current:'Already up to date', applied:'Update complete, reloading…', offline:'Open the live cockpit from the desktop launcher.', owner:'Private author repository. Use the development and public export workflow.',
    new_ver:'✨ Update available', updating:'Updating…', detail:'Details', later:'Later',
    updating_title:'Applying update…',
    updating_msg:'Downloading and verifying signed package. Memory and keys stay untouched (5–15s)…',
    restarting_title:'Update complete, reconnecting…',
    restarting_msg:'New version installed. Waiting for console restart to reload automatically…',
    retry_apply:'Retry update'
  }
};
const tourCopy = () => TOUR_I18N[CUR_LANG] || TOUR_I18N['zh-CN'];
const tourText = (key, values) => uiT('onboarding.' + key, values);
let tourStarted = false, tourWaiting = false, tourTimer, tourStatus = DATA.onboarding, tourRelease;
let tourPage = '', tourQuestion = 0, tourAnswers = {}, tourRealName = '', tourSavedTitle = '';
let tourShouldGreet = false;

function tourLabels() {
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
  if (tourWaiting && ov.any_provider_connected) {
    closeCfgModal();
    tourIcebreaker();
  } else if (!tourStarted && !vet && tourStatus?.needs_onboarding) {
    startTour();
  } else if (tourPage === 'persona' && tourAnswers.agent_name?.trim()) {
    setCockpitBrand(tourAnswers.agent_name.trim());
  }
}

function dismissTour() {
  tourWaiting = false;
  clearInterval(tourTimer);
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
    catch (err) { showCfgToast(err.message, false); }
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
  tourQuestion = 0;
  tourSavedTitle = '';
  tourShouldGreet = false;
  if (tourStatus?.brain_lit ?? DATA.overview.any_provider_connected) tourIcebreaker();
  else tourBrain();
}

function tourBrain() {
  tourPage = 'brain';
  spotlight('#cfgLaunchBtn', tourText('brain_title'), pane => {
    tourElement('p', pane, tourText('brain_intro'));
    if (isLive()) mountNetProbe(tourElement('div', pane), 'all', tourText('network_probe'));
    const choices = tourElement('div', pane, '', 'tour-choices');
    for (const [id, label, detail] of [
      ['api', 'deepseek', 'deepseek_hint'],
      ['codex', 'chatgpt', 'chatgpt_hint'],
      ['agy', 'google', 'google_hint'],
    ]) {
      const row = tourElement('div', choices, '', 'tour-choice');
      tourButton(row, tourText(label), () => tourConnect(id));
      tourElement('span', row, tourText(detail));
    }
    const actions = tourElement('div', pane, '', 'tour-actions');
    tourButton(actions, tourText('brain_later'), tourIcebreaker);
    tourButton(actions, tourText('skip'), tourSkip, 'tour-close');
  });
}

async function tourConnect(provider) {
  closeDrawer();
  activeCfgTab = 'providers';
  await ensureUnlockedThen(async () => {
    await loadConfigStateAndOpen();
    if (tourPage !== 'brain') return;
    tourWaiting = true;
    clearInterval(tourTimer);
    tourTimer = setInterval(hydrateLiveOverview, 3000);
    if (provider === 'api') {
      focusApiKeyForm();
    } else {
      const button = document.querySelector('#cfgAccountConnections [data-oauth-target="' + provider + '"]');
      if (button && !button.disabled) await triggerOauthAction(provider, button);
    }
  });
}

function tourIcebreaker() {
  tourWaiting = false;
  clearInterval(tourTimer);
  tourRealName ||= cockpitAgentName();
  setCockpitBrand(tourAnswers.agent_name?.trim() || tourRealName);
  tourPage = 'persona';
  renderTourQuestion();
}

function tourAnswerField(parent, key, limit) {
  const label = tourElement('label', parent, tourText(key + '_label'), 'cfg-lbl');
  const input = tourElement('input', label, '', 'cfg-inp');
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
    const [question, fields] = [
      ['ask_title', [['owner_title', 16]]],
      ['ask_name', [['agent_name', 24]]],
      ['ask_preferences', [['focus_areas', 80], ['style', 60]]],
    ][tourQuestion];
    tourElement('h3', pane, tourText(question));
    fields.forEach(([key, limit]) => tourAnswerField(pane, key, limit));
    const writable = isLive() && !tourStatus?.is_owner_repo;
    if (tourQuestion === 2 && writable) tourElement('p', pane, tourText('save_hint'));
    const actions = tourElement('div', pane, '', 'tour-actions');
    tourButton(actions, tourText('back'), () => {
      if (tourQuestion === 0) {
        setCockpitBrand(tourRealName);
        tourBrain();
      }
      else { tourQuestion--; renderTourQuestion(); }
    });
    if (tourQuestion < 2) {
      tourButton(actions, tourText('next'), () => { tourQuestion++; renderTourQuestion(); }, 'cbtn pri');
    } else {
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
    }
    tourButton(actions, tourText('skip'), tourSkip, 'tour-close');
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
  tourWaiting = false;
  clearInterval(tourTimer);
  if (tourRealName) setCockpitBrand(tourRealName);
  tourPage = 'done';
  spotlight('[data-node="kit"]', tourText('done_title'), pane => {
    tourElement('p', pane, tourSavedTitle ? tourText('done_personal', { owner_title: tourSavedTitle }) : tourText('done_hint'));
    const actions = tourElement('div', pane, '', 'tour-actions');
    tourButton(actions, tourText('open_hud'), () =>
      tourPost('/api/hud/wake', { onboarding_greeting: tourShouldGreet }, dismissTour), 'cbtn pri');
    tourButton(actions, tourText('stay'), dismissTour);
  });
}

async function showUpdate(){
  const t=tourCopy(), dialog=document.getElementById('releaseDialog');
  if (!dialog || updateApplying) return;
  dialog.replaceChildren();tourElement('h3',dialog,t.update);
  const info=tourElement('p',dialog,'…');
  tourElement('p',dialog,t.protect);
  tourButton(dialog,t.close,()=>dialog.close());dialog.showModal();
  try{
    if(!isLive()){info.textContent=t.offline;return;}
    const res=await apiCall('/api/update/check');
    const data=res.data, badge=data.release_integrity || tourRelease;
    info.textContent=[badge?.[CUR_LANG==='en'?'badge_en':'badge_zh'],data.is_author_private_repo?t.owner:data.remote_short_sha,
      data.remote_message,data.error,(!data.is_author_private_repo && data.ok && !data.update_available)?t.current:'',
      badge?.modified_files?.some(f=>f.endsWith('.py'))?t.backup:''].filter(Boolean).join('\n');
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
let updateStage = 'idle', updateLastError = '';

async function waitForRestartAndReload() {
  await new Promise(resolve => setTimeout(resolve, 900));
  for (let attempt = 0; attempt < 10; attempt++) {
    try {
      await fetch('/api/update/check', { cache: 'no-store' });
      break;
    } catch (_) {
      if (attempt < 9) await new Promise(resolve => setTimeout(resolve, 600));
    }
  }
  location.reload();
}

async function applyCockpitUpdate(infoOverride) {
  if (updateApplying) return;
  pendingUpdateInfo = infoOverride || pendingUpdateInfo || { update_available: true };
  updateBubbleDismissed = false;
  updateApplying = true;
  updateStage = 'downloading';
  updateLastError = '';
  renderUpdateBubble(pendingUpdateInfo);
  let restart;
  try {
    await tourPost('/api/update/apply', {}, () => {
      updateStage = 'restarting';
      renderUpdateBubble(pendingUpdateInfo);
      showCfgToast(tourCopy().applied);
      restart = waitForRestartAndReload();
    }, async () => {
      updateApplying = false;
      updateStage = 'idle';
      renderUpdateBubble(pendingUpdateInfo);
      await ensureUnlockedThen(() => applyCockpitUpdate());
    });
    if (restart) await restart;
  } catch (err) {
    updateApplying = false;
    updateStage = 'error';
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
  const failed = updateStage === 'error';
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
    tourElement('span', titleWrap, t.new_ver);
    tourButton(hd, '×', () => { updateBubbleDismissed = true; box.remove(); }, 'tour-close')
      .setAttribute('aria-label', t.close);
    const firstLine = String(data.remote_message || '').split(/\r?\n/)[0].trim();
    const summary = firstLine.length > 76 ? firstLine.slice(0, 75) + '…' : firstLine;
    message = failed ? updateLastError : summary || t.protect;
    label = failed ? t.retry_apply : t.apply;
  }
  const verTag = data.remote_version ? ('v' + String(data.remote_version).replace(/^v/i, '')) : (data.remote_short_sha ? ('#' + data.remote_short_sha) : '');
  if (verTag) tourElement('span', titleWrap, verTag, 'update-bubble-ver mono');
  tourElement('div', box, message, 'update-bubble-msg');
  if (active) {
    const progress = tourElement('div', box, '', 'update-progress');
    progress.setAttribute('aria-hidden', 'true');
    tourElement('div', progress, '', 'update-progress-bar');
  }
  const actions = tourElement('div', box, '', 'update-bubble-act');
  tourButton(actions, t.detail, showUpdate, 'cbtn').disabled = active;
  tourButton(actions, label, () => applyCockpitUpdate(), 'cbtn pri').disabled = active;
}

async function autoCheckCockpitUpdate() {
  if (!isLive() || updateBubbleDismissed || updateStage !== 'idle') return;
  try {
    const res = await apiCall('/api/update/check');
    if (updateStage === 'idle' && res.ok && res.data && !res.data.is_author_private_repo && res.data.update_available) {
      pendingUpdateInfo = res.data;
      renderUpdateBubble(res.data);
    }
  } catch (_) {}
}

tourLabels();
if (typeof isLive === 'function' && isLive() && typeof setTimeout === 'function') setTimeout(autoCheckCockpitUpdate, 900);
