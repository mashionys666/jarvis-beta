const IDENTITY_COPY = {
  'zh-CN': {
    identity:'管家身份', name:'管家名字', owner:'主人称呼', id:'身份号', key:'公钥', relay:'中继地址',
    tenant:'启用独立企业微信桥接', save:'保存', saved:'已保存身份与互联设置', peers:'可信管家',
    alias:'让对方看到的称呼（选填）', create:'生成配对码', code:'六位配对码', claim:'确认配对',
    paired:'配对成功', waiting:'配对码五分钟内有效', expired:'配对码已过期', empty:'还没有已配对的管家',
    remove:'移除', loading:'正在读取本机身份', relayHint:'http://<服务器IP>:18443',
  },
  en: {
    identity:'Butler identity', name:'Butler name', owner:'Owner title', id:'Instance ID', key:'Public key', relay:'Relay origin',
    tenant:'Enable the dedicated WeCom bridge', save:'Save', saved:'Identity and peer settings saved', peers:'Trusted peers',
    alias:'Your name as shown to peers (optional)', create:'Create code', code:'Six-digit pairing code', claim:'Pair',
    paired:'Peer paired', waiting:'This code expires in five minutes', expired:'This code has expired', empty:'No paired peers yet',
    remove:'Remove', loading:'Loading local identity', relayHint:'http://<server-ip>:18443',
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

function mountFamilyWeComWizard(details, peers) {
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
        <label class="cfg-lbl">${copy.id}<input readonly class="cfg-inp mono" value="${esc(state.instance_id)}"></label>
        <label class="cfg-lbl">${copy.key}<input readonly class="cfg-inp mono" value="${esc(state.pubkey_hex)}"></label>
        <label class="cfg-lbl">${copy.name}<input class="cfg-inp" name="agent_name" maxlength="24" required value="${esc(state.agent_name)}"></label>
        <label class="cfg-lbl">${copy.owner}<input class="cfg-inp" name="user_title" maxlength="16" required value="${esc(state.owner_title)}"></label>
        <label class="cfg-lbl">${copy.relay}<input class="cfg-inp mono" type="text" name="relay_url" placeholder="${esc(copy.relayHint)}" maxlength="240" value="${esc(state.relay_url)}"></label>
        <label class="cfg-lbl"><input type="checkbox" name="tenant_bridge_enabled" ${state.tenant_bridge_enabled ? 'checked' : ''}> ${copy.tenant}</label>
        <div><button type="submit" class="cbtn pri">${copy.save}</button></div>
      </form>
      <div class="cfg-card">
        <h2 class="d-name">${copy.peers}</h2>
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
    <details class="cfg-card" data-wecom-wizard></details>`;
  const refreshWizard = mountFamilyWeComWizard(section.querySelector('[data-wecom-wizard]'), state.peers);
  const updateIdentityPeers = peers => {
    state.peers = peers;
    drawTrustedPeers(peers, copy, section, updateIdentityPeers);
    refreshWizard(peers);
  };
  updateIdentityPeers(state.peers);
  const profile = section.querySelector('form[data-peer-profile]');
  const saveProfile = async () => {
    if (!profile?.isConnected) return;
    const { agent_name, user_title, relay_url, tenant_bridge_enabled } = profile.elements;
    const relayValue = relay_url.value;
    const saved = await identityRequest('', {
      action: 'save_profile',
      agent_name: agent_name.value, user_title: user_title.value, relay_url: relayValue,
      tenant_bridge_enabled: tenant_bridge_enabled.checked
    });
    if (relay_url.value === relayValue) relay_url.value = saved.state.relay_url;
    const relayChanged = state.relay_url !== saved.state.relay_url;
    state.relay_url = saved.state.relay_url;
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
