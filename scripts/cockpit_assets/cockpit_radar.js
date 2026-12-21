
/* === 进化雷达收件箱 === */
(() => {
  const live = isLive();
  const dialog = document.getElementById('radarModal');
  const methods = document.getElementById('methodBookBtn');
  const bell = document.getElementById('radarBellBtn');
  const badge = document.getElementById('radarUnreadBadge');
  const list = document.getElementById('radarList');
  const scan = document.getElementById('radarScanBtn');
  const unlock = document.getElementById('radarUnlockBtn');
  const retry = document.getElementById('radarRetryBtn');
  const feedback = document.getElementById('radarFeedback');
  const status = document.getElementById('radarStatus');
  const filters = dialog.querySelectorAll('[data-radar-filter]');
  const t = key => uiT(`radar.${key}`);

  let items = [];
  let unreadCount = 0;
  let proposals = [];
  let proposalsLoaded = false;
  let proposalsFailed = false;
  let proposalRequest = null;
  let proposalResult = '';
  let proposalError = '';
  let filter = 'unread';
  let loaded = false;
  let needsUnlock = false;
  let loadFailed = false;
  let scanning = false;
  let busy = '';
  let result = '';
  let inboxRequest = null;
  let pollTimer = null;

  const isDeveloperTheme = () => document.documentElement?.dataset?.theme === 'sovereign';

  function syncRadarVisibility() {
    const allowed = isDeveloperTheme();
    if (bell) bell.hidden = !allowed;
    if (methods) methods.hidden = allowed;
    if (!allowed) {
      if (pollTimer !== null && typeof clearTimeout === 'function') {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
      if (dialog?.open && filter !== 'proposals') dialog.close();
    }
    return allowed;
  }

  function githubRepoUrl(value) {
    if (typeof value !== 'string') return '';
    const match = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)$/.exec(value);
    return match && match[0] === value && !match.slice(1).some(part => part === '.' || part === '..') ? value : '';
  }

  function renderBadge() {
    const count = unreadCount + proposals.filter(p => p.status === 'pending').length;
    const visible = Number.isSafeInteger(count) && count > 0;
    badge.textContent = visible ? String(count) : '';
    badge.hidden = !visible;
  }

  function renderControls() {
    const showProposals = filter === 'proposals';
    const failed = showProposals ? proposalsFailed : loadFailed;
    let key = result || (loaded ? '' : 'loading');
    if (showProposals) {
      key = proposalResult || (proposalsLoaded ? '' : 'loading');
      if (failed && !proposalResult) key = 'load_failed';
    } else if (result !== 'conflict') {
      if (scanning) key = 'scanning';
      if (loadFailed) key = 'load_failed';
    }
    if (busy) key = busy;
    if (needsUnlock) key = showProposals ? 'proposal_locked' : 'locked';
    if (!live) key = 'offline';
    const message = (showProposals && key === 'decision_failed' && proposalError) || t(key);
    feedback.hidden = !message;
    if (status.textContent !== message) status.textContent = message;
    unlock.hidden = !needsUnlock;
    retry.hidden = !failed || needsUnlock || Boolean(busy);
    scan.hidden = showProposals;
    scan.disabled = !live || needsUnlock || scanning || Boolean(busy);
    list.querySelectorAll('[data-radar-action]').forEach(button => {
      button.disabled = needsUnlock || failed || Boolean(busy);
    });
  }

  function renderCard(item) {
    const card = cockpitTextElement('article', 'd-card radar-card');
    const meta = cockpitTextElement('div', 'radar-meta');
    const github = item.source_kind === 'github_darkhorse';
    const source = github ? 'github' : 'upstream';
    meta.append(cockpitTextElement('span', github ? 'tag ok' : 'tag blue', t(source)));
    if (filter === 'all') {
      meta.append(cockpitTextElement('span', 'd-desc', t(`state_${item.status}`)));
    }
    card.append(meta, cockpitTextElement('h3', '', item.title_zh));
    if (typeof item.summary_zh === 'string' && item.summary_zh) {
      card.append(cockpitTextElement('p', '', item.summary_zh));
    }
    if (typeof item.impact_zh === 'string' && item.impact_zh) {
      card.append(cockpitTextElement('p', 'radar-detail', uiT('radar.impact', { text: item.impact_zh })));
    }
    if (typeof item.raw_ref === 'string' && item.raw_ref) {
      const excerpt = cockpitTextElement('details', 'radar-excerpt');
      excerpt.append(cockpitTextElement('summary', '', t('source_excerpt')),
        cockpitTextElement('p', 'radar-detail mono', item.raw_ref));
      card.append(excerpt);
    }
    const snoozedUntil = item.status === 'snoozed' ? formatCockpitDate(item.snoozed_until) : '';
    if (snoozedUntil) {
      card.append(cockpitTextElement('p', 'radar-detail', fmtX(t('snoozed_until'), { time: snoozedUntil })));
    }
    const url = github ? githubRepoUrl(item.source_url) : '';
    if (url) {
      const link = cockpitTextElement('a', '', t('github_link'));
      link.href = url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      card.append(link);
    }
    if (item.status === 'unread' || item.status === 'snoozed') {
      const actions = cockpitTextElement('div', 'radar-actions');
      for (const action of ['accept', 'snooze', 'ignore']) {
        const button = cockpitTextElement('button', action === 'accept' ? 'cbtn pri' : 'cbtn', t(action));
        button.type = 'button';
        button.dataset.radarAction = action;
        button.addEventListener('click', () => {
          void postRadar('decide', { id: item.id, action, expected_rev: item.rev });
        });
        actions.append(button);
      }
      card.append(actions);
    }
    return card;
  }

  function renderInbox() {
    const content = document.createDocumentFragment();
    if (filter === 'proposals') {
      const visible = proposals.filter(p => isDeveloperTheme() || p.scope === 'runtime');
      for (const proposal of visible) content.append(renderProposal(proposal));
      if (!visible.length && proposalsLoaded) {
        content.append(cockpitTextElement('p', 'd-desc', t('empty_proposals')));
      }
      list.replaceChildren(content);
      return;
    }
    for (const item of items) {
      if (filter === 'all' || filter === item.status) content.append(renderCard(item));
    }
    if (!content.childElementCount && loaded) {
      content.append(cockpitTextElement('p', 'd-desc', t(`empty_${filter}`)));
    }
    list.replaceChildren(content);
  }

  function renderProposal(proposal) {
    const card = cockpitTextElement('article', 'd-card radar-card');
    const meta = cockpitTextElement('div', 'radar-meta');
    meta.append(
      cockpitTextElement('span', 'tag blue', fmtX(t('proposal_scope'), { text: proposal.scope })),
      cockpitTextElement('span', 'd-desc', fmtX(t('proposal_tokens'), { count: proposal.estimated_tokens })),
    );
    const preview = cockpitTextElement('details', 'radar-excerpt');
    const markdown = cockpitTextElement('pre', 'radar-preview mono');
    markdown.textContent = proposal.content;
    preview.append(cockpitTextElement('summary', '', t('proposal_preview')), markdown);
    const share = cockpitTextElement('input', '');
    share.type = 'checkbox';
    share.checked = false;
    const actions = cockpitTextElement('div', 'radar-actions');
    const shared = proposal.status === 'approved' && proposal.share_with_api === true;
    for (const action of shared ? ['revoke_api'] : ['approve', 'reject']) {
      const button = cockpitTextElement('button', action === 'approve' ? 'cbtn pri' : 'cbtn', t(`proposal_${action}`));
      button.type = 'button';
      button.dataset.radarAction = action;
      button.addEventListener('click', () => { void postProposal(proposal, action, share.checked === true); });
      actions.append(button);
    }
    card.append(meta, cockpitTextElement('h3', '', proposal.slug),
      cockpitTextElement('p', 'radar-detail', fmtX(t('proposal_reason'), { text: proposal.reason })));
    if (Array.isArray(proposal.warnings)) {
      for (const warning of proposal.warnings) {
        if (typeof warning === 'string' && warning) card.append(cockpitTextElement('p', 'radar-warning', warning));
      }
    }
    card.append(preview);
    if (!shared && proposal.scope === 'runtime') {
      const label = cockpitTextElement('label', 'radar-detail radar-method-scope');
      label.append(share, cockpitTextElement('span', '', t('proposal_api')));
      card.append(label);
    }
    card.append(actions);
    return card;
  }

  function schedulePoll() {
    if (pollTimer !== null && typeof clearTimeout === 'function') {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    if (!live || !syncRadarVisibility() || busy || document.hidden) return;
    pollTimer = setTimeout(refreshRadar, scanning ? 2000 : 30000);
  }

  async function readInbox() {
    const response = await apiCall('/api/radar/inbox');
    if (response.status === 401) {
      needsUnlock = true;
      return;
    }
    const data = response.data;
    if (!response.ok || !Array.isArray(data.items)) {
      loadFailed = true;
      return;
    }
    const next = data.items.filter(item => item && typeof item.id === 'string' && item.id
      && Number.isSafeInteger(item.rev) && item.rev >= 1 && typeof item.title_zh === 'string'
      && ['upstream_cli', 'github_darkhorse'].includes(item.source_kind)
      && ['unread', 'snoozed', 'accepted', 'ignored'].includes(item.status));
    const changed = !loaded || JSON.stringify(items) !== JSON.stringify(next);
    items = next;
    loaded = true;
    loadFailed = false;
    const wasScanning = scanning;
    scanning = data.scanning === true;
    if (!scanning && wasScanning) result = data.scan_error ? 'scan_failed' : 'scan_done';
    else if (!scanning && data.scan_error && !result) result = 'scan_failed';
    unreadCount = Number.isSafeInteger(data.unread_count) && data.unread_count >= 0 ? data.unread_count : 0;
    renderBadge();
    if (changed && dialog.open && filter !== 'proposals') renderInbox();
  }

  async function readProposals() {
    const response = await apiCall('/api/skills/proposals');
    if (!response.ok || !Array.isArray(response.data.proposals)) {
      proposalsFailed = true;
      return;
    }
    const next = response.data.proposals.filter(proposal => (proposal?.status === 'pending'
      || (proposal?.status === 'approved' && proposal.scope === 'runtime' && proposal.share_with_api === true))
      && typeof proposal.id === 'string' && proposal.id && typeof proposal.slug === 'string'
      && typeof proposal.scope === 'string' && typeof proposal.reason === 'string'
      && Number.isSafeInteger(proposal.estimated_tokens) && typeof proposal.content === 'string'
      && typeof proposal.content_sha256 === 'string' && /^[0-9a-f]{64}$/.test(proposal.content_sha256));
    const changed = !proposalsLoaded || JSON.stringify(proposals) !== JSON.stringify(next);
    proposals = next;
    proposalsLoaded = true;
    proposalsFailed = false;
    renderBadge();
    if (changed && dialog.open && filter === 'proposals') renderInbox();
  }

  function refreshInbox() {
    if (!live) return Promise.resolve();
    if (!inboxRequest) {
      inboxRequest = readInbox().catch(() => { loadFailed = true; }).finally(() => {
        inboxRequest = null;
        renderControls();
        schedulePoll();
      });
    }
    return inboxRequest;
  }

  function refreshProposals() {
    if (!live) return Promise.resolve();
    if (!proposalRequest) {
      proposalRequest = readProposals().catch(() => { proposalsFailed = true; }).finally(() => {
        proposalRequest = null;
        renderControls();
      });
    }
    return proposalRequest;
  }

  function refreshRadar() {
    if (!syncRadarVisibility()) return Promise.resolve();
    return Promise.all([refreshInbox(), refreshProposals()]);
  }

  async function postRadar(operation, body) {
    if (!live || needsUnlock || busy) return;
    const startScan = operation === 'scan';
    if (startScan && scanning) return;
    const failed = startScan ? 'scan_failed' : 'decision_failed';
    busy = startScan ? 'starting_scan' : 'saving';
    result = '';
    clearTimeout(pollTimer);
    renderControls();
    try {
      await inboxRequest;
      if (needsUnlock || (startScan && scanning)) return;
      const response = await apiCall(`/api/radar/${operation}`, 'POST', body);
      if (response.status === 401) {
        needsUnlock = true;
      } else if (response.status === 409) {
        await refreshInbox();
        result = 'conflict';
      } else if (!response.ok) {
        result = failed;
      } else {
        if (startScan) {
          scanning = response.data.scanning === true;
          if (!scanning) result = 'scan_done';
        } else {
          result = 'decision_saved';
        }
        await refreshInbox();
      }
    } catch (_) {
      result = failed;
    } finally {
      busy = '';
      renderControls();
      schedulePoll();
    }
  }

  async function postProposal(proposal, action, share) {
    if (!live || needsUnlock || busy || proposalsFailed) return;
    busy = 'saving';
    proposalResult = '';
    proposalError = '';
    clearTimeout(pollTimer);
    renderControls();
    try {
      await proposalRequest;
      if (needsUnlock || proposalsFailed) return;
      const response = await apiCall('/api/skills/proposals/decide', 'POST', {
        id: proposal.id, action, expected_sha256: proposal.content_sha256,
        ...(action === 'approve' && share && proposal.scope === 'runtime' ? {share_with_api: true} : {}),
      });
      if (response.status === 401) {
        needsUnlock = true;
      } else if (response.status === 403) {
        proposalResult = 'proposal_setup_required';
      } else if (response.status === 409 || response.status === 404) {
        await refreshProposals();
        proposalResult = response.data.code === 'skill_exists' ? 'proposal_exists' : 'proposal_conflict';
      } else if (!response.ok) {
        proposalResult = 'decision_failed';
        if (response.status === 400 && typeof response.data.error === 'string') proposalError = response.data.error;
      } else {
        proposalResult = action === 'revoke_api' ? 'proposal_revoked'
          : action === 'approve' ? 'proposal_approved' : 'proposal_rejected';
        await refreshProposals();
      }
    } catch (_) {
      proposalResult = 'decision_failed';
    } finally {
      busy = '';
      renderControls();
      schedulePoll();
    }
  }

  function openRadar() {
    const developer = syncRadarVisibility();
    if (!developer) filter = 'proposals';
    const title = document.getElementById('radarTitle');
    if (title) {
      title.dataset.ui = developer ? 'radar.title' : 'radar.methods';
      title.textContent = t(developer ? 'title' : 'methods');
    }
    filters.forEach(button => {
      const active = button.dataset.radarFilter === filter;
      button.hidden = !developer && !active;
      button.classList.toggle('on', active);
      button.setAttribute('aria-pressed', String(active));
    });
    if (!dialog.open) dialog.showModal();
    renderInbox();
    renderControls();
    return developer ? refreshRadar() : refreshProposals();
  }

  window.syncRadarTheme = () => {
    if (syncRadarVisibility() && live && !document.hidden && !busy) void refreshRadar();
  };
  syncRadarVisibility();

  methods?.addEventListener('click', openRadar);
  bell.addEventListener('click', openRadar);
  scan.addEventListener('click', () => { void postRadar('scan', { scan_github: true }); });
  retry.addEventListener('click', () => {
    if (filter === 'proposals') void refreshProposals();
    else void refreshInbox();
  });
  unlock.addEventListener('click', () => {
    dialog.close();
    void ensureUnlockedThen(() => {
      needsUnlock = false;
      return openRadar();
    });
  });
  filters.forEach(button => button.addEventListener('click', () => {
    filter = button.dataset.radarFilter;
    filters.forEach(other => {
      const active = other === button;
      other.classList.toggle('on', active);
      other.setAttribute('aria-pressed', String(active));
    });
    renderInbox();
    renderControls();
    if (filter === 'proposals') void refreshProposals();
  }));
  if (live) {
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) clearTimeout(pollTimer);
      else if (!busy && syncRadarVisibility()) void refreshRadar();
    });
    if (!document.hidden && syncRadarVisibility()) void refreshRadar();
  }
})();
