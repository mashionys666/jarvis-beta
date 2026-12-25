const IDENTITY_COPY = {
  'zh-CN': {
    identity:'管家身份', name:'管家名字', owner:'主人称呼', id:'身份号', key:'公钥', relay:'中继地址',
    local_only:'名字仅在本机使用', pending:'名字已在本机生效，等待管家组中继确认', registered:'管家组中继已接收当前名字',
    tenant:'启用独立企业微信桥接', save:'保存', saved:'已保存身份与互联设置', peers:'可信管家',
    timers:'新建定时提醒由服务器发到我的微信', timerHint:'仅同步提醒内容、时间和重复规则。关闭后只影响新提醒，已托管的可单独取消或收回。',
    groupHint:'输入对方的配对码即可互发消息。无需开通微信、共享模型或提供对方的 Key。',
    bridgeHint:'用于本人微信收发和定时推送，需单独绑定。云端代答另行开启。',
    alias:'让对方看到的称呼（选填）', create:'生成配对码', code:'六位配对码', claim:'确认配对',
    paired:'配对成功', waiting:'配对码五分钟内有效', expired:'配对码已过期', empty:'还没有已配对的管家',
    remove:'移除', loading:'正在读取本机身份', relayHint:'https://relay.example.org',
  },
  en: {
    identity:'Butler identity', name:'Butler name', owner:'Owner title', id:'Instance ID', key:'Public key', relay:'Relay origin',
    local_only:'Local name only', pending:'Name saved locally, waiting for the relay', registered:'Name acknowledged by the relay',
    tenant:'Enable the dedicated WeCom bridge', save:'Save', saved:'Identity and peer settings saved', peers:'Trusted peers',
    timers:'Send new timers to my WeCom from the server', timerHint:'Only the reminder, time and repeat rule are shared. Turning this off affects new timers. Cancel or reclaim existing ones separately.',
    groupHint:'Pair with a code to exchange messages. No WeCom account or shared model key required.',
    bridgeHint:'For personal chats and scheduled messages. Requires a separate binding. Offline AI replies are optional.',
    alias:'Your name as shown to peers (optional)', create:'Create code', code:'Six-digit pairing code', claim:'Pair',
    paired:'Peer paired', waiting:'This code expires in five minutes', expired:'This code has expired', empty:'No paired peers yet',
    remove:'Remove', loading:'Loading local identity', relayHint:'https://relay.example.org',
  },
};

function setCockpitBrand(name) {
  const brand = document.getElementById('brandTitle');
  const changed = brand?.textContent !== name;
  if (brand && changed) brand.textContent = name;
  const title = uiT('topbar.title') || (name + (CUR_LANG === 'en' ? ' Console' : ' 后台'));
  const titleChanged = document.title !== title;
  if (titleChanged) document.title = title;
  return changed || titleChanged;
}

let appliedCockpitBrand = document.getElementById('brandTitle')?.textContent;

function applyIdentityBrand(name) {
  setCockpitBrand(name);
  if (appliedCockpitBrand === name) return;
  appliedCockpitBrand = name;
  applyLang();
}

function drawTrustedPeers(peers, copy, section, updateIdentityPeers) {
  const list = section.querySelector('[data-peer-list]');
  list.replaceChildren();
  if (!peers.length) list.textContent = copy.empty;
  for (const peer of peers) {
    const row = document.createElement('div');
    row.className = 'cfg-row';
    const label = document.createElement('span');
    label.textContent = `${peer.agent_name} · ${peer.short_id}${peer.owner_alias ? ` · ${peer.owner_alias}` : ''}`;
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'cbtn';
    remove.textContent = copy.remove;
    remove.onclick = () => identityAction(remove, async () => {
      const result = await identityRequest('peer/remove', { instance_id: peer.instance_id });
      updateIdentityPeers(result.peers);
    });
    const handshake = document.createElement('button');
    handshake.type = 'button';
    handshake.className = 'cbtn';
    handshake.textContent = uiT('peer_presence.handshake');
    const status = document.createElement('span');
    status.setAttribute('role', 'status');
    handshake.onclick = () => identityAction(handshake, async () => {
      status.textContent = uiT('peer_presence.checking');
      try {
        const result = await identityRequest('peer/ping', { instance_id: peer.instance_id });
        const state = ['online', 'stale', 'offline'].includes(result.status) ? result.status : 'offline';
        status.textContent = uiT(result.handshake ? 'peer_presence.verified' : "peer_presence." + state);
      } catch (error) {
        status.textContent = error.message;
      }
    });
    row.append(label, handshake, remove, status);
    list.append(row);
  }
}

async function identityRequest(path, body = null) {
  const url = path ? `/api/identity/${path}` : '/api/identity';
  const result = await apiCall(url, body === null ? 'GET' : 'POST', body);
  if (!result.ok) throw new Error(result.data.error || `HTTP ${result.status}`);
  return result.data;
}

async function identityAction(button, action) {
  button.disabled = true;
  try {
    await action();
  } catch (error) {
    showCfgToast(error.message, false);
  } finally {
    button.disabled = false;
  }
}

function identityElement(tag, className, text) {
  const element = document.createElement(tag);
  element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function setIdentityPanelVisible(panel, visible) {
  panel.hidden = !visible;
  panel.style.display = visible ? '' : 'none';
}

function mountRelayPinControls(panel, address, onPinned) {
  const t = (key, values) => uiT(`relay_pin.${key}`, values);
  let revision = 0;
  let savedUrl = '';

  function draw(url, publicKey, current) {
    const pinned = Boolean(publicKey);
    const summary = identityElement('summary', 'd-name', t(pinned ? 'ready' : 'title'));
    const form = identityElement('form', '');
    const label = identityElement('label', 'cfg-lbl', url);
    const field = identityElement('textarea', 'cfg-inp mono');
    field.setAttribute('aria-label', t('title'));
    field.rows = 3;
    field.spellcheck = false;
    field.autocomplete = 'off';
    field.readOnly = pinned;
    field.value = publicKey || '';
    label.append(field);
    const button = identityElement('button', pinned ? 'cbtn' : 'cbtn pri', t(pinned ? 'copy' : 'pin'));
    button.type = 'submit';
    const status = identityElement('p', 'cfg-lbl', t(pinned ? 'help_host' : 'help_member'));
    status.setAttribute('role', 'status');
    form.append(label, status, button);
    form.onsubmit = event => {
      event.preventDefault();
      if (current !== revision || address.value !== url || button.disabled || !panel.isConnected) return;
      if (pinned) {
        return identityAction(button, async () => {
          try {
            await navigator.clipboard.writeText(publicKey);
          } catch (_) {
            field.focus();
            field.select();
            if (!document.execCommand('copy')) throw new Error(t('copy_failed'));
          }
          showCfgToast(t('copied'));
        });
      }
      const key = field.value.trim().toLowerCase();
      if (!/^[a-f0-9]{64}$/.test(key)) {
        status.textContent = t('invalid_pin');
        field.focus();
        return;
      }
      if (!window.confirm(t('confirm', { url, key }))) return;
      return identityAction(button, () => refresh(url, key));
    };
    panel.replaceChildren(summary, form);
    panel.open = !pinned;
  }

  async function refresh(url, key = null) {
    const current = ++revision;
    savedUrl = url;
    panel.replaceChildren();
    setIdentityPanelVisible(panel, false);
    if (!url || !panel.isConnected || address.value !== url) return;
    const request = key
      ? { action: 'pin', relay_url: url, verified_public: key, confirm: true }
      : { action: 'status', relay_url: url };
    try {
      const { ok, data } = await apiCall('/api/identity/relay-pin', 'POST', request);
      if (current !== revision || !panel.isConnected || address.value !== url) return;
      if (!ok && key) {
        showCfgToast(t(['invalid_pin', 'already_pinned', 'address_changed'].includes(data.error)
          ? data.error : 'unavailable'), false);
        return refresh(url);
      }
      if (!ok || data.relay_url !== url || (key && data.public !== key)) throw new Error();
      draw(url, data.public, current);
      setIdentityPanelVisible(panel, true);
      if (key) {
        showCfgToast(t('saved'));
        onPinned();
      }
    } catch (_) {
      if (current !== revision || !panel.isConnected) return;
      panel.replaceChildren(identityElement('summary', 'cfg-lbl', t('unavailable')));
      setIdentityPanelVisible(panel, true);
    }
  }

  address.addEventListener('input', () => { void refresh(savedUrl); });
  return refresh;
}

function mountVaultControls(panel) {
  const t = (key, values) => uiT(`cloud_vault.${key}`, values);
  let revision = 0;
  let busy = false;

  function drawVault(vault) {
    const row = identityElement('div', 'cfg-row cfg-setting-item');
    const label = identityElement('div', 'cfg-setting-label');
    label.append(identityElement('strong', 'd-name mono', vault.slot),
      identityElement('span', vault.status === 'active' ? 'tag ok' : 'tag warn', t(vault.status)));
    const stamp = vault.updated_at
      ? t('updated', { time: new Date(vault.updated_at * 1000).toLocaleString(CUR_LANG) })
      : t('never');
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let size = vault.bytes, unit = 0;
    while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit++; }
    const amount = size.toLocaleString(CUR_LANG, { maximumFractionDigits: 1 });
    const metadata = identityElement('span', 'cfg-inline-status', `${amount} ${units[unit]} · ${stamp}`);
    metadata.title = `${vault.bytes.toLocaleString(CUR_LANG)} B`;
    row.append(label, metadata);
    return row;
  }

  function draw(data, error) {
    panel.replaceChildren();
    const header = identityElement('div', 'cfg-row');
    const title = identityElement('div', 'cfg-setting-label');
    title.append(identityElement('h2', 'd-name', t('title')));
    const reload = identityElement('button', 'cbtn', uiT('member_slots.refresh'));
    reload.type = 'button';
    reload.onclick = () => update('status');
    header.append(title, reload);
    panel.append(header);
    if (error) {
      const message = identityElement('p', 'cfg-lbl', t(error));
      message.setAttribute('role', 'status');
      panel.append(message);
      return;
    }
    const toggle = identityElement('button', data.enabled ? 'cbtn ok' : 'cbtn', t(data.enabled ? 'on' : 'off'));
    toggle.type = 'button';
    toggle.setAttribute('role', 'switch');
    toggle.setAttribute('aria-label', t('title'));
    toggle.setAttribute('aria-checked', String(data.enabled));
    toggle.onclick = () => update(data.enabled ? 'disable' : 'enable');
    title.append(toggle);
    if (data.local_only) {
      const notice = identityElement('p', 'cfg-lbl', t('local_only'));
      notice.setAttribute('role', 'status');
      panel.append(notice);
    }
    const actions = identityElement('div', 'cfg-row');
    const clear = identityElement('button', 'cbtn danger', t('clear'));
    clear.type = 'button';
    clear.onclick = () => {
      if (window.confirm(t('confirm'))) return update('clear');
    };
    actions.append(identityElement('span', 'cfg-inline-status', t('retention', { days: data.retention_days })), clear);
    panel.append(identityElement('p', 'cfg-lbl', t('hint')), actions,
      identityElement('h3', 'd-name', t('members')));
    for (const vault of data.vaults) panel.append(drawVault(vault));
    if (!data.vaults.length) panel.append(identityElement('p', 'cfg-lbl', t('empty')));
  }

  function hide() {
    ++revision;
    busy = false;
    setIdentityPanelVisible(panel, false);
    panel.replaceChildren();
  }

  async function update(action) {
    if (busy || !panel.isConnected) return;
    busy = true;
    const current = ++revision;
    for (const button of panel.querySelectorAll('button')) button.disabled = true;
    const body = action === 'clear' ? { action, confirm: true } : { action };
    try {
      const { ok, status, data } = await apiCall('/api/identity/vault', 'POST', body);
      if (current !== revision || !panel.isConnected) return;
      if (status === 403) return hide();
      if (!ok) draw(null, status === 426 ? 'upgrade' : 'unavailable');
      else {
        draw(data);
        if (action === 'clear') showCfgToast(t('cleared'));
      }
      setIdentityPanelVisible(panel, true);
    } catch (_) {
      if (current === revision && panel.isConnected) {
        draw(null, 'unavailable');
        setIdentityPanelVisible(panel, true);
      }
    } finally {
      if (current === revision) busy = false;
    }
  }

  return isHost => isHost ? update('status') : hide();
}

function standbyControl(panel, state, host, save) {
  const t = key => uiT(`group.${key}`);
  const dev = state.group_kind === 'development';
  const role = host ? (state.creator === true ? 'creator' : 'manager') : dev && state.role === 'codev' ? 'collaborator' : 'member';
  panel.append(identityElement('p', 'cfg-lbl', t(dev ? 'development' : 'standard') + ' · ' + t(role)));
  if (!state.standby_ready) {
    panel.append(identityElement('p', 'cfg-lbl', t(host ? 'host_setup' : 'member_setup')));
    return;
  }
  groupSwitch(panel, t('standby'), state.standby_enabled, Boolean(state.paused), save);
  panel.append(identityElement('p', 'cfg-lbl', t(host ? 'host_note' : 'member_note')));
}

function groupSwitch(panel, label, enabled, disabled, save) {
  const line = identityElement('label', 'cfg-row');
  const toggle = identityElement('input', '');
  Object.assign(toggle, {type:'checkbox', checked: enabled, disabled});
  toggle.setAttribute('role', 'switch');
  toggle.onchange = async () => {
    toggle.disabled = true;
    try {
      await save(toggle.checked);
    } catch (error) {
      toggle.checked = enabled;
      showCfgToast(error.message, false);
    } finally { toggle.disabled = false; }
  };
  line.append(toggle, identityElement('span', 'cfg-lbl', label));
  panel.append(line);
}

function mountHostSlots(panel, refreshVault) {
  const t = (key, values) => uiT(`member_slots.${key}`, values);
  let relayUrl = '';
  let revision = 0;

  function drawSlot(slot, sharingReady, development) {
    const row = identityElement('form', 'cfg-setting-item');
    const name = identityElement('div', 'cfg-setting-label');
    name.append(
      identityElement('strong', 'd-name', slot.agent_name),
      identityElement('span', 'mono', slot.slot),
      identityElement('span', slot.online ? 'tag ok' : 'tag dim', t(slot.online ? 'online' : 'offline')),
      identityElement('span', slot.paused ? 'tag warn' : 'tag blue', t(slot.paused ? 'paused' : 'active'))
    );
    const supported = typeof slot.shared_offline === 'boolean' && Boolean(slot.binding_id);
    if (typeof slot.desktop_online === 'boolean') {
      name.append(identityElement('span', 'tag dim', uiT(slot.desktop_online ? 'group.connected' : 'group.disconnected')));
    }
    const shared = supported && slot.shared_offline;
    const badge = !supported ? 'upgrade' : slot.has_offline_api_key ? 'byok_yes' : shared ? 'sharing' : 'byok_no';
    const byok = identityElement('p', 'cfg-lbl', t(badge, { limit: slot.daily_offline_limit }));
    const controls = identityElement('div', 'cfg-row');
    const label = identityElement('label', 'cfg-lbl', t('quota_label'));
    const limit = identityElement('input', 'cfg-inp');
    Object.assign(limit, {
      type: 'number', name: 'daily_offline_limit', min: '1', max: '500', step: '1', required: true,
      value: shared ? slot.daily_offline_limit : '', placeholder: '1–500'
    });
    label.append(limit);
    const save = identityElement('button', 'cbtn pri', t(shared ? 'save' : 'grant'));
    save.type = 'submit';
    const revoke = identityElement('button', 'cbtn danger', t('revoke'));
    revoke.type = 'button';
    const pause = identityElement('button', 'cbtn', t(slot.paused ? 'resume_btn' : 'pause_btn'));
    pause.type = 'button';
    const actions = identityElement('div', 'cfg-row');
    const canGrant = supported && sharingReady !== false && !slot.has_offline_api_key && !slot.paused;
    if (canGrant) {
      controls.append(label);
      actions.append(save);
    }
    if (shared) actions.append(revoke);
    if (development && supported) {
      const active = slot.role === 'codev';
      const button = identityElement('button', 'cbtn', uiT(active ? 'group.unshare' : 'group.share'));
      button.type = 'button';
      button.onclick = async () => {
        button.disabled = true;
        try { await update({role: active ? 'member' : 'codev'}); }
        finally { button.disabled = false; }
      };
      actions.append(button);
    }
    actions.append(pause);
    controls.append(actions);
    row.append(name, byok, controls);

    async function update(policy) {
      const url = relayUrl;
      save.disabled = revoke.disabled = pause.disabled = limit.disabled = true;
      try {
        const binding = supported ? { binding_id: slot.binding_id } : {};
        const result = await identityRequest('slots/policy', { slot: slot.slot, ...binding, ...policy });
        if (!panel.isConnected || url !== relayUrl) return;
        showCfgToast(t('saved'));
        if (row.isConnected) {
          ++revision;
          row.replaceWith(drawSlot(result.slot, sharingReady, development));
        } else {
          await refresh(url);
        }
      } catch (error) {
        if (row.isConnected) showCfgToast(error.message, false);
      } finally {
        save.disabled = revoke.disabled = pause.disabled = limit.disabled = false;
      }
    }
    row.onsubmit = event => {
      event.preventDefault();
      if (!canGrant || save.disabled || !limit.checkValidity()) return;
      const daily = limit.valueAsNumber;
      if (window.confirm(t('confirm', { name: slot.agent_name, slot: slot.slot, limit: daily }))) {
        return update({ shared_offline: true, daily_offline_limit: daily });
      }
    };
    revoke.onclick = () => update({ shared_offline: false, daily_offline_limit: 0 });
    pause.onclick = () => update({ paused: !slot.paused });
    return row;
  }

  async function refresh(url) {
    const current = ++revision;
    if (url !== relayUrl || !url) {
      refreshVault(false);
      setIdentityPanelVisible(panel, false);
      panel.replaceChildren();
    }
    relayUrl = url;
    if (!url || !panel.isConnected) return;
    try {
      const result = await identityRequest('slots/list', {});
      if (current !== revision || !panel.isConnected) return;
      panel.replaceChildren();
      void refreshVault(result.is_host === true);
      setIdentityPanelVisible(panel, result.is_host === true || Boolean(result.health));
      if (result.is_host !== true && !result.health) return;
      const header = identityElement('div', 'cfg-row');
      const reload = identityElement('button', 'cbtn', t('refresh'));
      reload.type = 'button';
      reload.onclick = () => identityAction(reload, () => refresh(relayUrl));
      header.append(identityElement('h2', 'd-name', t('title')), reload);
      panel.append(header);
      if (result.health) panel.append(identityElement('p', 'cfg-lbl', uiT('group.health', result.health)));
      if (result.is_host !== true) return;
      panel.append(identityElement('p', 'cfg-lbl', t('hint')));
      if (typeof result.standby_enabled === 'boolean') {
        standbyControl(panel, result, true, async enabled => {
          await identityRequest('slots/standby', { enabled });
          if (url === relayUrl) await refresh(url);
        });
        if (!result.sharing_ready) panel.append(identityElement('p', 'cfg-lbl', uiT('group.share_setup')));
        if (typeof result.handoff === 'boolean') {
          groupSwitch(panel, uiT('group.handoff'), result.handoff, false, async enabled => {
            await identityRequest('slots/handoff', { enabled, url });
            if (url === relayUrl) await refresh(url);
          });
          panel.append(identityElement('p', 'cfg-lbl', uiT('group.handoff_note')));
        }
      }
      if (result.slots.length) {
        const list = identityElement('div', '');
        for (const slot of result.slots) list.append(drawSlot(slot, result.sharing_ready, Boolean(result.health)));
        panel.append(list);
      } else {
        panel.append(identityElement('p', 'cfg-lbl', t('empty')));
      }
    } catch (error) {
      if (current === revision && panel.isConnected) {
        refreshVault(false);
        showCfgToast(error.message, false);
      }
    }
  }

  return refresh;
}

function mountSelfOffline(panel) {
  const t = (key, values) => uiT(`self_offline.${key}`, values);
  let revision = 0;

  function reset() {
    panel.replaceChildren(identityElement('h2', 'd-name', t('title')), identityElement('p', 'cfg-lbl', t('hint')));
  }

  function showStatus(text) {
    const status = identityElement('p', 'cfg-lbl', text);
    status.setAttribute('role', 'status');
    panel.append(status);
  }

  function draw(result) {
    reset();
    if (!result.bound) {
      showStatus(t('unbound'));
      return;
    }
    const statusKey = typeof result.shared_offline !== 'boolean' ? 'upgrade'
      : result.has_offline_api_key ? 'status_byok' : result.shared_offline ? 'status_shared' : 'status_local';
    showStatus(t(statusKey, { limit: result.daily_offline_limit })
      + (result.paused ? t('status_paused') : ''));
    if (typeof result.standby_enabled === 'boolean') {
      const current = revision;
      standbyControl(panel, result, false, async enabled => {
        const next = await identityRequest('self-offline/save', { enabled });
        if (current === revision && panel.isConnected) draw(next);
      });
      showStatus(uiT(result.desktop_online ? 'group.connected' : 'group.disconnected'));
    }

    const form = identityElement('form', '');
    function field(labelText, options) {
      const label = identityElement('label', 'cfg-lbl', labelText);
      const input = identityElement('input', 'cfg-inp');
      Object.assign(input, options);
      label.append(input);
      form.append(label);
      return input;
    }
    const key = field(t('api_key'), {
      type: 'password', name: 'offline_api_key', autocomplete: 'new-password', maxLength: 256,
      required: !result.has_offline_api_key,
      placeholder: result.has_offline_api_key ? t('api_key_keep') : 'sk-...'
    });
    const baseUrl = field(t('base_url'), {
      type: 'text', name: 'offline_base_url', maxLength: 256, value: result.offline_base_url || '', placeholder: 'https://api.deepseek.com/v1'
    });
    const model = field(t('model'), {
      type: 'text', name: 'offline_model', maxLength: 128, value: result.offline_model || '', placeholder: 'deepseek-flash'
    });
    const actions = identityElement('div', 'cfg-row');
    const save = identityElement('button', 'cbtn pri', t('save'));
    save.type = 'submit';
    const clear = identityElement('button', 'cbtn', t('clear'));
    clear.type = 'button';
    clear.disabled = !result.has_offline_api_key;
    actions.append(save, clear);
    form.append(actions);
    panel.append(form);

    async function update(payload, message) {
      save.disabled = clear.disabled = true;
      try {
        const next = await identityRequest('self-offline/save', payload);
        key.value = '';
        if (!form.isConnected) return;
        draw(next);
        showCfgToast(t(message));
      } catch (error) {
        if (form.isConnected) showCfgToast(error.message, false);
      } finally {
        save.disabled = false;
        clear.disabled = !result.has_offline_api_key;
      }
    }
    form.onsubmit = event => {
      event.preventDefault();
      if (!key.value.trim() && baseUrl.value.trim() !== (result.offline_base_url || '')) {
        showCfgToast(t('reenter'), false);
        key.focus();
        return;
      }
      void update({ offline_api_key: key.value, offline_base_url: baseUrl.value, offline_model: model.value }, 'saved');
    };
    clear.onclick = () => update({ clear: true }, 'cleared');
  }

  return async (enabled, showUnbound = true) => {
    const current = ++revision;
    setIdentityPanelVisible(panel, enabled);
    panel.replaceChildren();
    if (!enabled || !panel.isConnected) return;
    reset();
    try {
      const result = await identityRequest('self-offline/status', {});
      if (current === revision && panel.isConnected) {
        if (result.bound || showUnbound) draw(result);
        else setIdentityPanelVisible(panel, false);
      }
    } catch (error) {
      if (current === revision && panel.isConnected) showStatus(error.message);
    }
  };
}

function mountFamilyWeComWizard(details, peers, onSynced) {
  const t = key => esc(uiT(`family_wecom.${key}`));
  const copyInput = (label, name) => `
    <div class="cfg-row">
      <label class="cfg-lbl">${label}<input name="${name}" class="cfg-inp mono" readonly></label>
      <button type="button" class="cbtn" data-copy="${name}">${t('copy')}</button>
    </div>`;
  details.innerHTML = `
    <summary class="d-name">${t('title')}</summary>
    <label class="cfg-lbl">${t('peer')}<select class="cfg-sel" data-wecom-peer></select></label>
    <p class="cfg-lbl" data-wecom-status role="status"></p>
    <form hidden>
      <label class="cfg-lbl">${t('instance')}<input class="cfg-inp mono" name="instance_id" readonly></label>
      <label class="cfg-lbl">${t('public_key')}<input class="cfg-inp mono" name="pubkey_hex" readonly></label>
      ${copyInput('Token', 'wecom_token')}
      ${copyInput('EncodingAESKey', 'wecom_aes_key')}
      ${copyInput(t('callback'), 'callback_url')}
      <div class="cfg-grid-2">
        <label class="cfg-lbl">AgentID<input class="cfg-inp" name="wecom_agent_id" inputmode="numeric" pattern="[1-9][0-9]{0,10}" required></label>
        <label class="cfg-lbl">Secret<input class="cfg-inp" name="wecom_secret" type="password" maxlength="512" autocomplete="off" required></label>
        <label class="cfg-lbl">${t('corp')}<input class="cfg-inp" name="wecom_corp_id" maxlength="512"></label>
        <label class="cfg-lbl">${t('user')}<input class="cfg-inp" name="owner_userid" maxlength="128"></label>
      </div>
      <button type="submit" class="cbtn pri">${t('sync')}</button>
      <p class="cfg-lbl" data-wecom-result role="status"></p>
      <button type="button" class="cbtn" data-wecom-push disabled>${t('test')}</button>
    </form>`;
  const select = details.querySelector('[data-wecom-peer]');
  const status = details.querySelector('[data-wecom-status]');
  const form = details.querySelector('form');
  const fields = form.elements;
  const result = form.querySelector('[data-wecom-result]');
  const sync = form.querySelector('[type=submit]');
  const push = form.querySelector('[data-wecom-push]');
  const label = key => uiT(`family_wecom.${key}`);
  let prepared;
  let revision = 0;
  let busy = false;
  let synced = false;

  function setBusy(value) {
    busy = value;
    select.disabled = busy || !peers.length;
    sync.disabled = busy;
    push.disabled = busy || !synced;
  }

  async function prepare() {
    const current = ++revision;
    const peer = peers.find(item => item.instance_id === select.value);
    prepared = undefined;
    form.reset();
    form.hidden = true;
    synced = false;
    push.disabled = true;
    result.textContent = '';
    status.textContent = peer ? label('loading') : '';
    if (!peer) return;
    try {
      const data = await identityRequest('tenant/prepare', { instance_id: peer.instance_id });
      if (current !== revision || !form.isConnected) return;
      prepared = { instance_id: peer.instance_id, relay_url: data.relay_url, slot: data.slot };
      fields.instance_id.value = peer.instance_id;
      fields.pubkey_hex.value = peer.pubkey_hex;
      for (const name of ['wecom_token', 'wecom_aes_key', 'callback_url']) fields[name].value = data[name];
      fields.wecom_corp_id.required = !data.default_corp_id;
      fields.wecom_corp_id.placeholder = label(data.default_corp_id ? 'corp_default' : 'corp_required');
      status.textContent = '';
      form.hidden = false;
    } catch (error) {
      if (current === revision) status.textContent = error.message;
    }
  }

  select.onchange = prepare;
  function refresh(nextPeers, relayChanged = false) {
    const selected = select.value;
    peers = nextPeers;
    select.replaceChildren(new Option(label(peers.length ? 'choose' : 'empty'), ''));
    for (const peer of peers) select.add(new Option(`${peer.agent_name} · ${peer.instance_id}`, peer.instance_id));
    select.disabled = busy || peers.length === 0;
    if (peers.some(peer => peer.instance_id === selected)) select.value = selected;
    if (relayChanged || select.value !== selected) void prepare();
  }
  refresh(peers);

  for (const copy of form.querySelectorAll('[data-copy]')) {
    copy.onclick = () => identityAction(copy, async () => {
      const input = fields[copy.dataset.copy];
      try {
        await navigator.clipboard.writeText(input.value);
      } catch (_) {
        input.focus();
        input.select();
        if (!document.execCommand('copy')) throw new Error(label('copy_failed'));
      }
      showCfgToast(label('copied'));
    });
  }
  form.onsubmit = async event => {
    event.preventDefault();
    if (!prepared || busy) return;
    const current = revision;
    synced = false;
    setBusy(true);
    result.textContent = label('syncing');
    try {
      const credentials = Object.fromEntries(['wecom_agent_id', 'wecom_secret', 'wecom_corp_id',
        'owner_userid', 'wecom_token', 'wecom_aes_key'].map(name => [name, fields[name].value.trim()]));
      const saved = await identityRequest('tenant/upsert', { ...prepared, ...credentials });
      if (!form.isConnected) return;
      onSynced();
      if (current !== revision) return;
      fields.callback_url.value = saved.callback_url;
      fields.wecom_secret.value = '';
      fields.owner_userid.value = saved.owner_userid;
      result.textContent = uiT('family_wecom.saved', { userid: saved.owner_userid });
      synced = true;
    } catch (error) {
      if (current === revision) result.textContent = error.message;
    } finally {
      setBusy(false);
    }
  };
  push.onclick = async () => {
    if (!synced || busy) return;
    const current = revision;
    setBusy(true);
    try {
      const sent = await identityRequest('tenant/test-push', prepared);
      if (current === revision) result.textContent = sent.pushed ? label('pushed') : (sent.hint || label('push_failed'));
    } catch (error) {
      if (current === revision) result.textContent = error.message;
    } finally {
      setBusy(false);
    }
  };
  return refresh;
}

async function renderIdentityTab() {
  const copy = IDENTITY_COPY[CUR_LANG] || IDENTITY_COPY['zh-CN'];
  const section = document.createElement('div');
  section.setAttribute('aria-label', copy.identity);
  section.textContent = copy.loading;
  cfgBody.replaceChildren(section);
  let state;
  try {
    state = (await identityRequest('state')).state;
  } catch (error) {
    section.textContent = error.message;
    return;
  }
  if (!section.isConnected) return;
  section.innerHTML = `
    <div class="cfg-grid-2">
      <form class="cfg-card" data-peer-profile>
        <h2 class="d-name">${copy.identity}</h2>
        <label class="cfg-lbl">${copy.name}<input class="cfg-inp" name="agent_name" maxlength="24" required value="${esc(state.agent_name)}"></label>
        <div class="muted" data-name-sync role="status"></div>
        <label class="cfg-lbl">${copy.owner}<input class="cfg-inp" name="user_title" maxlength="16" required value="${esc(state.owner_title)}"></label>
        <label class="cfg-lbl">${copy.relay}<input class="cfg-inp mono" type="text" name="relay_url" placeholder="${esc(copy.relayHint)}" maxlength="240" value="${esc(state.relay_url)}"></label>
        <label class="cfg-lbl"><input type="checkbox" name="tenant_bridge_enabled" ${state.tenant_bridge_enabled ? 'checked' : ''}> ${copy.tenant}</label>
        <p class="muted">${copy.bridgeHint}</p>
        <div data-member-timers>
          <label class="cfg-lbl"><input type="checkbox" name="member_timers" ${state.member_timers ? 'checked' : ''}> ${copy.timers}</label>
          <p class="muted">${copy.timerHint}</p>
        </div>
        <details><summary>${copy.id} · ${copy.key}</summary>
          <label class="cfg-lbl">${copy.id}<input readonly class="cfg-inp mono" value="${esc(state.instance_id)}"></label>
          <label class="cfg-lbl">${copy.key}<input readonly class="cfg-inp mono" value="${esc(state.pubkey_hex)}"></label>
        </details>
        <div><button type="submit" class="cbtn pri">${copy.save}</button></div>
      </form>
      <div class="cfg-card">
        <h2 class="d-name">${copy.peers}</h2>
        <p class="muted">${copy.groupHint}</p>
        <div class="peer-list" data-peer-list></div>
        <label class="cfg-lbl">${copy.alias}<input class="cfg-inp" data-peer-alias maxlength="24"></label>
        <div class="cfg-row"><button type="button" class="cbtn" data-pair-create>${copy.create}</button>
          <output class="peer-code mono" aria-live="polite"></output></div>
        <form class="cfg-row" data-pair-accept>
          <label class="cfg-lbl">${copy.code}<input class="cfg-inp mono" name="code" inputmode="numeric" maxlength="6" pattern="[0-9]{6}" required></label>
          <button type="submit" class="cbtn pri">${copy.claim}</button>
        </form>
      </div>
    </div>
    <details class="cfg-card" data-relay-pin hidden></details>
    <details class="cfg-card" data-wecom-wizard></details>
    <div class="cfg-card" data-host-vault hidden style="display:none; margin-top:10px"></div>
    <div class="cfg-card" data-host-slots hidden style="display:none; margin-top:10px"></div>
    <div class="cfg-card" data-self-offline hidden style="display:none; margin-top:10px"></div>`;
  const refreshVault = mountVaultControls(section.querySelector('[data-host-vault]'));
  const refreshHostSlots = mountHostSlots(section.querySelector('[data-host-slots]'), refreshVault);
  const refreshSelfOffline = mountSelfOffline(section.querySelector('[data-self-offline]'));
  const refreshWizard = mountFamilyWeComWizard(section.querySelector('[data-wecom-wizard]'), state.peers,
    () => void refreshHostSlots(state.relay_url));
  const updateIdentityPeers = peers => {
    state.peers = peers;
    drawTrustedPeers(peers, copy, section, updateIdentityPeers);
    refreshWizard(peers);
  };
  updateIdentityPeers(state.peers);
  const profile = section.querySelector('form[data-peer-profile]');
  const nameSync = profile.querySelector('[data-name-sync]');
  let syncCheck;
  const showNameSync = (sync, delay = 1800) => {
    clearTimeout(syncCheck);
    nameSync.textContent = copy[sync] || '';
    if (sync !== 'pending' || delay > 30000) return;
    // Read the local registration receipt only, with bounded backoff while visible.
    const revision = state.name_revision;
    syncCheck = setTimeout(async () => {
      if (!section.isConnected || !cfgMask.classList.contains('open') || document.hidden) return;
      try {
        const latest = (await identityRequest('state')).state;
        if (!section.isConnected || revision !== state.name_revision ||
            latest.instance_id !== state.instance_id || latest.relay_url !== state.relay_url) return;
        if (latest.name_revision !== revision) {
          const field = profile.elements.agent_name;
          if (field.value !== state.agent_name) return;
          field.value = state.agent_name = latest.agent_name;
          state.name_revision = latest.name_revision;
        }
        showNameSync(latest.sync, delay * 2);
      } catch (_) { /* A failed status read cannot change a saved name. */ }
    }, delay);
  };
  showNameSync(state.sync);
  const bridge = profile.elements.tenant_bridge_enabled;
  const timers = profile.elements.member_timers;
  const updateTimers = () => {
    const available = bridge.checked && state.tenant_bridge_enabled && state.relay_url &&
      profile.elements.relay_url.value.trim() === state.relay_url;
    profile.querySelector('[data-member-timers]').hidden = !available;
    timers.disabled = !available;
    if (!available) timers.checked = false;
  };
  updateTimers();
  profile.elements.relay_url.addEventListener('input', updateTimers);
  bridge.addEventListener('change', updateTimers);
  const updateSelfOffline = () => refreshSelfOffline(Boolean(state.relay_url), bridge.checked);
  const refreshPin = mountRelayPinControls(section.querySelector('[data-relay-pin]'), profile.elements.relay_url, () => {
    void refreshHostSlots(state.relay_url);
    void updateSelfOffline();
  });
  void refreshPin(state.relay_url);
  bridge.onchange = updateSelfOffline;
  void refreshHostSlots(state.relay_url);
  void updateSelfOffline();
  const saveProfile = async () => {
    if (!profile?.isConnected) return;
    const { agent_name, user_title, relay_url, tenant_bridge_enabled } = profile.elements;
    const relayValue = relay_url.value;
    const name = agent_name.value, title = user_title.value;
    const saved = await identityRequest('', {
      action: 'save_profile',
      ...(name !== state.agent_name ? { agent_name: name, expected_name_revision: state.name_revision } : {}),
      ...(title !== state.owner_title ? { user_title: title } : {}),
      relay_url: relayValue,
      tenant_bridge_enabled: tenant_bridge_enabled.checked,
      ...(!timers.disabled ? { member_timers: timers.checked } : {})
    });
    if (relay_url.value === relayValue) relay_url.value = saved.state.relay_url;
    if (agent_name.value === name) agent_name.value = saved.state.agent_name;
    if (user_title.value === title) user_title.value = saved.state.owner_title;
    state.agent_name = saved.state.agent_name;
    state.owner_title = saved.state.owner_title;
    state.name_revision = saved.state.name_revision;
    showNameSync(saved.state.sync);
    const relayChanged = state.relay_url !== saved.state.relay_url;
    const bridgeChanged = state.tenant_bridge_enabled !== saved.state.tenant_bridge_enabled;
    state.relay_url = saved.state.relay_url;
    state.tenant_bridge_enabled = saved.state.tenant_bridge_enabled;
    timers.checked = Boolean(saved.state.member_timers);
    updateTimers();
    void refreshPin(state.relay_url);
    if (relayChanged) void refreshHostSlots(state.relay_url);
    if (relayChanged || bridgeChanged) void updateSelfOffline();
    refreshWizard(state.peers, relayChanged);
    applyIdentityBrand(saved.state.agent_name);
  };
  profile.onsubmit = event => {
    event.preventDefault();
    void identityAction(profile.querySelector('button'), async () => {
      await saveProfile();
      showCfgToast(copy.saved);
    });
  };
  const alias = () => section.querySelector('[data-peer-alias]').value.trim();
  const create = section.querySelector('[data-pair-create]');
  const output = section.querySelector('output');
  create.onclick = () => identityAction(create, async () => {
    await saveProfile();
    const invite = await identityRequest('pair/create', { owner_alias: alias() });
    output.textContent = invite.code;
    output.title = copy.waiting;
    const initialPeers = new Set(state.peers.map(peer => peer.instance_id));
    const checkPairing = async () => {
      if (!section.isConnected || !cfgMask.classList.contains('open') || output.textContent !== invite.code) return;
      if (Date.now() >= invite.expires_at * 1000) {
        output.textContent = copy.expired;
        return;
      }
      try {
        const result = await identityRequest('pair/status', {});
        updateIdentityPeers(result.peers);
        if (result.peers.some(peer => !initialPeers.has(peer.instance_id))) {
          output.textContent = copy.paired;
          return;
        }
      } catch (_) {}
      setTimeout(checkPairing, 2500);
    };
    setTimeout(checkPairing, 2500);
  });
  const claim = section.querySelector('[data-pair-accept]');
  claim.onsubmit = event => {
    event.preventDefault();
    void identityAction(claim.querySelector('button'), async () => {
      await saveProfile();
      const result = await identityRequest('pair/claim', { code: claim.elements.code.value, owner_alias: alias() });
      updateIdentityPeers(result.peers);
      claim.reset();
      showCfgToast(copy.paired);
    });
  };
}
