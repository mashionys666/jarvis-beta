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

function applyIdentityBrand(name) {
  const brand = document.getElementById('brandTitle');
  if (brand?.textContent === name && document.title === name) return;
  if (brand) brand.textContent = name;
  document.title = name;
  applyLang();
}

function drawTrustedPeers(peers, copy, section) {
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
      drawTrustedPeers(result.peers, copy, section);
    });
    row.append(label, remove);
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
    </div>`;
  drawTrustedPeers(state.peers, copy, section);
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
        drawTrustedPeers(result.peers, copy, section);
        if (result.peers.some(peer => !initialPeers.has(peer.instance_id))) {
          state.peers = result.peers;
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
      state.peers = result.peers;
      drawTrustedPeers(result.peers, copy, section);
      claim.reset();
      showCfgToast(copy.paired);
    });
  };
}
