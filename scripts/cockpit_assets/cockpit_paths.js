/* The timeline observes the desktop process only. Polling has a single visible owner. */
const pathView = (() => {
  let snapshot, picked, timer, inflight, lastPaint, disconnected = false;
  const t = (cn, en) => CUR_LANG === 'en' ? en : cn;
  const names = {
    desktop: ['桌面','Desktop'], mobile: ['手机','Mobile'], plan: ['计划任务','Scheduled'], other: ['其他','Other'],
    queue: ['排队','Queued'], prepare: ['接收与准备','Intake'], route: ['判断与路由','Routing'],
    context: ['上下文与启动','Context & setup'], model: ['模型通道','Model request'], native: ['原生工具','Native tool'],
    control: ['会话设置','Session controls'], receipts: ['回执查询','Receipt lookup'], agenda: ['本机日程','Local agenda'],
    check: ['处理返回结果','Result handling'], manual: ['查阅技能手册','Skill lookup'],
    confirm: ['等待本人确认','Owner approval'], dispatch: ['投递请求','Dispatch'],
    reply: ['交给会话','Reply handoff'], attachment: ['查看附件','Attachment'], search: ['检索','Search'],
    command: ['原生命令','Native command'], compose: ['整理回复','Composing'], tool: ['工具请求','Tool request'],
    agy: ['Gemini CLI','Gemini CLI'], codex: ['Codex CLI','Codex CLI'], api: ['模型 API','Model API'],
    gemini_api: ['Gemini 备用 API','Gemini fallback API'], openai_api: ['OpenAI 备用 API','OpenAI fallback API'],
    orchestra: ['多模型协作','Model team'], local: ['本机模型','Local model'],
    active: ['进行中','Running'], replied: ['已回复','Replied'], returned: ['已返回','Returned'],
    failed: ['失败','Failed'], blocked: ['未放行','Blocked'], pending: ['待确认','Pending'],
    unknown: ['未核实','Unverified'], cancelled: ['已停止','Stopped']
  };
  const name = key => t(...(Object.hasOwn(names,key) ? names[key] : names.unknown));
  const time = ms => ms < 1000 ? ms+' ms' : ms < 60000 ? (ms/1000).toFixed(2)+' s'
    : Math.floor(ms/60000)+' min '+Math.floor(ms/1000%60)+' s';
  const tools = () => new Map(Object.values(bpData()?.tree?.groups || {}).flat().map(v => [v.id, v.label]));
  const label = (step, index) => index.get(step.tool) || name(step.provider || step.phase);
  const problem = s => ['unknown','pending','blocked','failed','cancelled'].includes(s.state);
  const issue = turn => turn.steps.find(problem);
  const state = turn => turn.state === 'active' ? 'active' : turn.state === 'cancelled' ? 'cancelled'
    : issue(turn)?.state || turn.state;
  const tone = key => ['failed','blocked'].includes(key) ? 'bad' :
    ['unknown','pending','cancelled'].includes(key) ? 'warn' : key === 'active' ? 'live' : 'done';
  const status = (key, caption=name(key)) => `<span class="jp-chip" data-tone="${tone(key)}">${caption}</span>`;
  const taskStatus = turn => {
    const key = state(turn);
    return key === turn.state || key === 'pending' ? status(key) : status(key,t('有异常','Issue'));
  };
  const notes = {
    pending: ['已提出请求，仍待确认。','Requested, awaiting confirmation.'],
    unknown: ['缺少可靠回执。请先核对实际结果，避免重复执行。','No definitive receipt. Verify the result before retrying.'],
    blocked: ['该步骤未获放行，不能据此认定操作生效。','This step was blocked. Do not assume it took effect.'],
    failed: ['该步骤报告失败。后续尝试和返回结果单独列出。','This step failed. Later attempts and results are shown separately.'],
    cancelled: ['执行已停止，之前完成的操作可能仍然有效。','Stopped. Earlier actions may still be in effect.']
  };
  const firstSkill = turn => turn.steps.find(s => s.tool) ||
    turn.steps.find(s => !['queue','prepare','route','context','reply','check'].includes(s.phase));
  const valid = () => !document.hidden && blueprintDeveloper() && archMaskEl?.classList.contains('open') &&
    (blueprintState.tab === 'paths' || (blueprintState.tab === 'topology' && !bpDeployment));
  function highlight(turn) {
    const nodes = bpElement('bpTree')?.querySelectorAll('[data-tool]') || [];
    const last = turn?.steps.at(-1);
    const link = bpElement('bpLiveLink');
    const hit = new Map();
    let current = '';
    for (const s of turn?.steps || []) {
      if (s.tool) current = s.tool;
      else if (!['confirm','check','dispatch'].includes(s.phase)) current = '';
      if (current && (s.tool || s.phase !== 'check' || problem(s))) hit.set(current, tone(s.state));
    }
    for (const el of nodes) {
      const next = hit.get(el.dataset.tool) || '';
      if (next !== el.dataset.hit) el.dataset.hit = next;
    }
    const root = bpElement('bpLiveRoot');
    if (root) root.dataset.running = turn?.state === 'active' ? last.phase : '';
    const watch = bpElement('bpWatch');
    if (watch) {
      watch.hidden = !turn;
      if (turn) {
        const index = tools();
        const calls = turn.steps.filter(s => s.tool);
        const path = calls.slice(-4).map(s => esc(label(s,index)));
        const focus = turn.state === 'active' ? last : issue(turn) || turn.steps.reduce((a,b)=>a.ms>b.ms?a:b);
        if (turn.dropped || calls.length > 4) path.unshift('…');
        const lead = turn.state === 'active' ? t('当前','Now') : issue(turn) ? name(focus.state) : t('最长','Longest');
        watch.innerHTML = `<b>#${turn.id} · ${name(turn.channel)}</b>${taskStatus(turn)}
          <span>${path.join(' → ')}</span><small>${lead} · ${esc(label(focus,index))} · ${time(focus.ms)} ↗</small>`;
      } else watch.innerHTML = '';
    }
    if (link) {
      const detail = !turn ? '' : ' · '+(turn.state === 'active' ? label(last, tools()) : t('最近','Last'))+' '+time(turn.ms);
      link.textContent = t('任务实况','Task activity')+detail+' ↗';
    }
  }
  const slowest = steps => steps.reduce((a,b) => a.ms >= b.ms ? a : b);
  const modelTotal = steps => steps.reduce((sum,s) => s.phase === 'model' ? sum+s.ms : sum,0);
  const ticks = ms => [0,.25,.5,.75,1].map(f => time(Math.round(ms*f)));
  function renderTurn(turn, index) {
    const steps = turn.steps;
    const longest = slowest(steps);
    const problemStep = issue(turn);
    const focus = problemStep || (turn.state === 'active' ? steps.at(-1) : longest);
    const modelTime = modelTotal(steps);
    const calls = steps.filter(s => s.tool);
    const seq = i => String(i+1+(i ? turn.dropped : 0)).padStart(2,'0');
    const jump = s => {
      const i = steps.indexOf(s);
      return `<button type="button" data-jump="${i}" id="jpJump${i}" data-tone="${tone(s.state)}">
        <small>${seq(i)}</small>${esc(label(s,index))}</button>`;
    };
    const item = (s,i) => {
      const hot = s === longest && s.ms > 0;
      const kind = problem(s) ? tone(s.state) : s.state === 'active' ? 'live' :
        s.tool ? 'skill' : s.phase === 'model' ? 'brain' : 'other';
      const tip = t('开始于','Started at')+' +'+time(s.start)+(s.action ? ' · '+s.action : '');
      return `<li class="jp-step" data-kind="${kind}" id="jpRow${i}" tabindex="-1" title="${esc(tip)}">
        <span class="jp-seq">${seq(i)}</span>
        <span class="jp-name">${esc(label(s,index))}<em${hot ? '' : ' hidden'}>${t('最长','Longest')}</em></span>
        <div class="jp-lane"><i style="--start:${s.start};--elapsed:${s.ms}"></i></div>
        <b>${time(s.ms)}</b>${s.state==='returned' && s.phase==='dispatch' ? status('returned',t('已受理','Accepted')) : status(s.state)}</li>`;
    };
    const key = steps.indexOf(focus);
    const summary = problemStep ? name(problemStep.state) : turn.state==='active' ? t('正在进行','In progress') : t('耗时最长','Longest stage');
    return `<div class="jp-summary">
      <div><small>${name(turn.channel)} · #${turn.id} · ${esc(turn.at)}</small>
        <h2><span id="jpTotal">${time(turn.ms)}</span> ${taskStatus(turn)}</h2></div>
      <div><small>${t('模型通道累计','Model requests')}</small><strong id="jpModel">${time(modelTime)}</strong></div>
      <button type="button" id="jpFocus" data-jump="${key}" data-tone="${tone(focus.state)}"><small>${summary} · ${seq(key)} ↘</small>
        <strong>${esc(label(focus,index))} · <span id="jpFocusTime">${time(focus.ms)}</span></strong></button>
    </div>
    ${calls.length ? `<div class="jp-chain"><span>${t('技能请求','Skill requests')} · ${calls.length}</span>
      ${calls.map(jump).join('<i aria-hidden="true">→</i>')}</div>` : ''}
    ${problemStep ? `<div class="jp-issue" data-tone="${tone(problemStep.state)}">${seq(key)} · ${esc(label(problemStep,index))}　${t(...notes[problemStep.state])}</div>` : ''}
    ${turn.dropped ? `<footer>${t('中间已省略 '+turn.dropped+' 步，统计仅含可见步骤。','Omitted '+turn.dropped+' earlier steps. Metrics cover visible steps.')}</footer>` : ''}
    <div class="jp-ruler"><span>${t('执行阶段','Stage')}</span><div>${ticks(turn.ms).map(v=>'<span>'+v+'</span>').join('')}</div>
      <span>${t('用时','Duration')}</span><span>${t('状态','State')}</span></div>
    <ol id="jpSteps" class="jp-steps" style="--total:${Math.max(1,turn.ms)}">${steps.map(item).join('')}</ol>
    <footer>
    ${t('分段计时不重叠。模型通道包含上游等待，已回复不代表外部送达。','Stages do not overlap. Model time includes upstream wait. A reply does not prove delivery.')}</footer>`;
  }
  // With a stable revision only the final interval advances. Keep the timeline,
  // keyboard target, scroll and text selection in place.
  function tick(row) {
    const list = bpElement('jpSteps');
    if (!list || row.id !== lastPaint) return;
    const last = row.steps.at(-1);
    const longest = slowest(row.steps);
    const active = list.lastElementChild;
    list.style.setProperty('--total', Math.max(1,row.ms));
    active.querySelector('i').style.setProperty('--elapsed',last.ms);
    active.querySelector('b').textContent = time(last.ms);
    list.querySelectorAll('em').forEach((el,i) => { el.hidden = longest !== row.steps[i] || !longest.ms; });
    bpElement('jpTotal').textContent = time(row.ms);
    if (!issue(row)) bpElement('jpFocusTime').textContent = time(last.ms);
    if (last.phase === 'model') bpElement('jpModel').textContent = time(modelTotal(row.steps));
    const marks = ticks(row.ms);
    bpElement('jpDetail').querySelectorAll('.jp-ruler div span').forEach((el,i) => { el.textContent = marks[i]; });
  }
  function paint() {
    const panel = bpElement('bpPanelPaths');
    const rows = snapshot?.turns || [];
    const latest = rows.find(r => r.state === 'active') || rows[0];
    if (blueprintState.tab === 'topology') {
      picked = null;
      highlight(latest);
      return;
    }
    if (!panel || blueprintState.tab !== 'paths') return;
    const turn = rows.find(r => r.id === picked) || latest;
    const index = tools();
    const msg = disconnected ? t('桌面连接不可用。请确认同一实例的桌面端正在运行。','Desktop unavailable. Open the same desktop instance.')
      : snapshot ? t('暂无任务。在桌面或手机发起一次请求，就能看到它的执行路径。','Start a desktop or mobile request to see its path.')
      : t('正在连接桌面端…','Connecting to the desktop…');
    if (!turn) {
      panel.innerHTML = '<p class="jp-empty">'+msg+'</p>';
      lastPaint = null;
      return;
    }
    const chosen = document.activeElement?.id;
    const old = bpElement('jpDetail');
    const top = lastPaint === turn.id && old ? old.scrollTop : 0;
    const left = lastPaint === turn.id && old ? old.querySelector?.('.jp-chain')?.scrollLeft : 0;
    const previous = bpElement('jpHistory')?.scrollTop || 0;
    const button = r => {
      const s = issue(r) || (r.state === 'active' ? r.steps.at(-1) : firstSkill(r));
      return `<button id="jpTask${r.id}" data-jp="${r.id}" aria-pressed="${r === turn}">
        <span><b>#${r.id} · ${name(r.channel)}</b>${taskStatus(r)}</span>
        <span>${esc(s ? label(s,index) : name(r.steps.at(-1).phase))}</span>
        <small>${esc(r.at)}<b>${time(r.ms)}</b></small></button>`;
    };
    panel.innerHTML = `<aside><header>${t('最近任务','Recent tasks')}
      <button class="arch-btn" data-jp="0" aria-pressed="${!picked}">${t('跟随最新','Follow latest')}</button></header>
      <nav id="jpHistory">${rows.map(button).join('')}</nav>
      <footer>${t('本机内存 · 最近 8 条 · 不含正文','Memory only · Last 8 · No content')}</footer></aside>
      <section class="jp-detail" id="jpDetail" tabindex="0">${renderTurn(turn,index)}</section>`;
    if (bpElement('jpDetail')) bpElement('jpDetail').scrollTop = top;
    if (left && bpElement('jpDetail')?.querySelector('.jp-chain')) bpElement('jpDetail').querySelector('.jp-chain').scrollLeft = left;
    if (bpElement('jpHistory')) bpElement('jpHistory').scrollTop = previous;
    if (chosen?.startsWith('jp')) bpElement(chosen)?.focus({preventScroll:true});
    lastPaint = turn.id;
  }
  function stop() {
    clearTimeout(timer);
    timer = null;
    inflight?.abort();
    inflight = null;
    picked = lastPaint = snapshot = null;
    disconnected = false;
    const panel = bpElement('bpPanelPaths');
    if (panel) panel.innerHTML = '';
    highlight(null);
  }
  async function load() {
    timer = null;
    if (!valid() || inflight) return;
    const agent = new AbortController();
    inflight = agent;
    const timeout = setTimeout(() => agent.abort(), 2500);
    try {
      const resp = await fetch('/api/architecture/tasks?since='+encodeURIComponent(snapshot?.rev || ''), {
        headers:{'X-Cockpit-Req':'1'}, credentials:'same-origin', cache:'no-store', signal:agent.signal
      });
      if (inflight !== agent || !valid()) return;
      if (resp.status === 403) { clearBlueprintEngineering(); renderBlueprint(); return; }
      const data = await resp.json();
      if (inflight !== agent || !valid()) return;
      if (!resp.ok || !data.ok || !data.snapshot) throw new Error();
      if (data.snapshot.elapsed && data.snapshot.rev === snapshot?.rev) {
        for (const [id, ms] of data.snapshot.elapsed) {
          const row = snapshot.turns.find(r => r.id === id && r.state === 'active');
          if (!row) continue;
          row.ms = ms;
          const step = row.steps.at(-1);
          step.ms = ms-step.start;
          if (blueprintState.tab === 'paths') {
            const duration = bpElement('jpTask'+id)?.querySelector('small b');
            if (duration) duration.textContent = time(ms);
            tick(row);
          }
        }
        if (blueprintState.tab === 'topology') paint();
      } else if (!data.snapshot.unchanged) {
        if (snapshot?.boot !== data.snapshot.boot) picked = null;
        snapshot = data.snapshot;
        disconnected = false;
        if (!snapshot.turns.some(row => row.id === picked)) picked = null;
        paint();
      }
    } catch (_) {
      if (inflight === agent && valid()) {
        disconnected = true;
        snapshot = null;
        paint();
      }
    } finally {
      clearTimeout(timeout);
      if (inflight === agent) {
        inflight = null;
        if (valid()) timer = setTimeout(load, snapshot?.turns.some(r=>r.state==='active') ? 1200 : 4500);
      }
    }
  }
  function sync() {
    if (!valid()) { stop(); return; }
    if (!isLive()) disconnected = true;
    paint();
    if (isLive() && !inflight && timer == null && typeof AbortController !== 'undefined') void load();
  }
  bpElement('bpPanelPaths')?.addEventListener('click', event => {
    const jump = event.target.closest('[data-jump]');
    if (jump && valid()) {
      const row = bpElement('jpRow'+jump.dataset.jump);
      row?.focus({preventScroll:true});
      row?.scrollIntoView({block:'nearest'});
      return;
    }
    const el = event.target.closest('[data-jp]');
    if (!el || !valid()) return;
    picked = Number(el.dataset.jp) || null;
    paint();
  });
  document.addEventListener?.('visibilitychange',sync);
  return {sync,stop};
})();
