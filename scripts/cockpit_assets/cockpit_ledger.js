// Only the unlocked local session can obtain entries. Keep them out of DATA and storage.
let ledgerRequest = 0;
function clearLedgerView() {
  ledgerRequest++;
  cfgBody.removeAttribute('aria-busy');
  cfgBody.replaceChildren();
}
const ledgerT = (key, args) => uiT('ledger.' + key, args);
function ledgerAmount(cents, currency) {
  return new Intl.NumberFormat(CUR_LANG, {style:'currency', currency, currencyDisplay:'narrowSymbol'})
    .format(cents / 100);
}
function ledgerCard(item, annual, period) {
  const fmt = cents => esc(ledgerAmount(cents, item.currency));
  const delta = item.expense - item.prior_expense;
  const prior = item.prior_expense == null ? '' :
    `<span>${ledgerT(annual ? 'priorY' : 'priorM')} ${delta > 0 ? '+' : ''}${fmt(delta)}</span>`;
  const categories = [...item.categories];
  if (item.remaining) categories.push({name:ledgerT('top'), cents:item.remaining});
  const breakdown = categories.map(({name, cents}) => {
    const share = cents / item.expense * 100;
    return `<div class="lb-category"><span>${esc(name || ledgerT('uncategorized'))}</span>
      <div class="lb-track"><i style="width:${share}%"></i></div>
      <small>${Math.round(share)}%</small><b>${fmt(cents)}</b></div>`;
  }).join('');
  let months = '';
  if (annual) {
    const max = Math.max(1, ...Object.values(item.months).map(m => m.expense));
    const bars = Array.from({length:12}, (_,i) => {
      const month = period + '-' + String(i+1).padStart(2, '0');
      const amount = item.months[month]?.expense || 0;
      const label = month + ' · ' + fmt(amount);
      return `<button type="button" data-period="${month}" title="${label}" aria-label="${label}">
        <i style="height:${Math.max(2,amount / max * 62)}px"></i>${i+1}</button>`;
    }).join('');
    months = `<h4>${ledgerT('trend')}</h4><div class="lb-trend">${bars}</div>`;
  }
  return `<section class="lb-card"><div class="lb-summary">
    <div class="lb-main"><span>${ledgerT('expense')} · ${esc(item.currency)}</span><strong>${fmt(item.expense)}</strong>${prior}</div>
    <div><span>${ledgerT('income')}</span><strong>${fmt(item.income)}</strong></div>
    <div><span>${ledgerT('net')}</span><strong>${fmt(item.net)}</strong></div></div>
    ${months}${breakdown ? '<h4>'+ledgerT('categories')+'</h4>'+breakdown : ''}</section>`;
}
async function renderLedgerTab(selected = '', withdrawal = null, message = '') {
  const request = ++ledgerRequest;
  const now = new Date();
  const current = now.getFullYear() + '-' + String(now.getMonth()+1).padStart(2, '0');
  const period = selected || current;
  const annual = period.length === 4;
  const year = period.slice(0,4);
  const month = annual ? year + (year === current.slice(0,4) ? current.slice(4) : '-12') : period;
  const step = delta => {
    if (annual) return String(Number(year) + delta);
    const d = new Date(Date.UTC(Number(year), Number(period.slice(5))-1+delta, 1));
    return d.toISOString().slice(0,7);
  };
  const stale = () => request !== ledgerRequest || activeCfgTab !== 'ledger';
  cfgBody.setAttribute('aria-busy','true');
  cfgBody.innerHTML = `<p class="d-desc">${ledgerT('load')}</p>`;
  try {
    const {ok, status, data} = await apiCall('/api/config/ledger','POST',{period,...withdrawal});
    if (stale()) return;
    if (status === 409 && withdrawal) return renderLedgerTab(period, null, ledgerT('stale'));
    if (!ok) throw new Error(data.error);
    const nav = (value,key,label) => `<button type="button" title="${ledgerT(key)}" aria-label="${ledgerT(key)}"
      data-period="${value}" ${value === period || !/^20[0-9]{2}/.test(value) ? 'disabled' : ''}>${label}</button>`;
    const cards = data.currencies.map(item => ledgerCard(item, annual, period)).join('');
    const entries = data.entries.map((e,i) => {
      const amount = (e.direction === 'income' ? '+' : '−') + ledgerAmount(e.cents,e.currency);
      return `<div class="lb-row"><time>${esc(e.event_date.slice(5))}</time>
        <span>${esc(e.content)}<button type="button" class="lb-edit" data-edit="${i}"
          title="${ledgerT('edit')}">${esc(e.category || ledgerT('uncategorized'))} ✎</button></span>
        <b class="${e.direction === 'income' ? 'lb-in' : ''}">${esc(amount)}</b>
        <button type="button" data-row="${i}">${ledgerT('withdraw')}</button></div>`;
    }).join('');
    cfgBody.innerHTML = `<div class="lb">
      <div class="lb-head"><div>${nav(step(-1),'previous','‹')}<strong>${period}</strong>${nav(step(1),'next','›')}</div>
      <div>${nav(month,'month',ledgerT('month'))}${nav(year,'year',ledgerT('year'))}
      ${nav(current.slice(0,period.length),'today',ledgerT('today'))}</div></div>
      ${message ? '<p role="status">'+esc(message)+'</p>' : ''}
      ${cards || '<div class="lb-empty">'+ledgerT('empty')+'</div>'}
      <p class="lb-tip">${ledgerT('intro')} ${ledgerT('detail')}</p>
      ${entries ? `<h4>${ledgerT('latest')} · ${ledgerT('count',{n:data.count})}</h4>
      ${data.count > data.entries.length ? '<small>'+ledgerT('limit')+'</small>' : ''}${entries}` : ''}
    </div>`;
    cfgBody.querySelector('.lb').addEventListener('click', event => {
      const b = event.target.closest('button');
      if (!b || b.disabled || stale()) return;
      if (b.dataset.period) return void renderLedgerTab(b.dataset.period);
      if (b.hasAttribute('data-edit')) {
        const row = data.entries[Number(b.dataset.edit)];
        cfgBody.querySelector('.lb-editor')?.remove();
        const form = document.createElement('form');
        form.className = 'lb-editor';
        form.innerHTML = `<input required maxlength="32" autocomplete="off" aria-label="${ledgerT('edit')}">
          <button type="submit">${ledgerT('save')}</button>
          <button type="button">${ledgerT('cancel')}</button><small>${ledgerT('learn')}</small>`;
        const input = form.querySelector('input');
        input.value = row.category;
        const cancel = () => { form.remove(); b.focus(); };
        form.querySelector('[type=button]').onclick = cancel;
        form.onkeydown = ev => { if (ev.key === 'Escape') { ev.stopPropagation(); cancel(); } };
        form.onsubmit = ev => {
          ev.preventDefault();
          if (stale()) return;
          const category = input.value.trim();
          if (category === row.category) return cancel();
          if (!/^[\p{L}][\p{L}\p{N}_ -]{0,31}$/u.test(category)) {
            input.setCustomValidity(ledgerT('invalid'));
            input.reportValidity();
            return;
          }
          void renderLedgerTab(period, {edit:row.uid, category, previous:row.category,
                                      date:row.event_date, cents:row.cents});
        };
        input.oninput = () => input.setCustomValidity('');
        b.closest('.lb-row').after(form);
        input.select();
        return;
      }
      const e = data.entries[Number(b.dataset.row)];
      if (e && confirm(ledgerT('confirm')+'\n'+e.event_date+' · '+e.content+' · '+ledgerAmount(e.cents,e.currency))) {
        void renderLedgerTab(period, {withdraw:e.uid, date:e.event_date, cents:e.cents});
      }
    });
  } catch (error) {
    if (stale()) return;
    cfgBody.innerHTML = `<p role="alert">${ledgerT(error.message === 'disabled' ? 'disabled':'failed')}</p>
      <button type="button" class="cbtn">${ledgerT('retry')}</button>`;
    cfgBody.querySelector('button').onclick = () => renderLedgerTab(period);
  } finally {
    if (!stale()) cfgBody.removeAttribute('aria-busy');
  }
}
