import { api, html, render, $, $$, fmtInt, fmtDate, pill, DOCS, STATUS_LABEL, chip, icon, errorBox, qs, debounce, toast, payPill, plantPill, rupees, testBadge } from '../lib.js';

// Filter keys kept in the URL, so a filtered list can be bookmarked, shared,
// reloaded, and returned to from a farmer's review page.
// stage + show are the page's own filters. aadhaar … plantation and review are
// finer ones that other pages link to (e.g. "Waiting for review" on Overview):
// they show as removable tags, not as dropdowns.
const KEYS = ['stage', 'show', 'aadhaar', 'land', 'water', 'boundary', 'payment', 'plantation', 'review', 'state', 'district', 'block', 'village', 'ngo', 'surveyor', 'test', 'q', 'sort', 'page'];
const DETAIL_KEYS = ['aadhaar', 'land', 'water', 'boundary', 'review', 'payment', 'plantation'];
// Changing a filter clears the ones that depend on it.
const CHILDREN = { state: ['district', 'block', 'village', 'ngo', 'surveyor'], district: ['block', 'village'], block: ['village'], ngo: ['surveyor'] };
const REVIEW_LABEL = { waiting: 'Waiting for review', sent_back: 'Sent back to surveyor', approved: 'Fully approved' };
const PAY_LABELS = { waiting: 'To approve', none: 'Not paid yet', sent_back: 'Rejected or pending', approved: 'Approved', locked: 'Onboarding not approved' };
const PLANT_LABELS = { to_review: 'To review', in_progress: 'In progress', short: 'Delivery short', land_change: 'Land change', sent_back: 'Rejected or pending', done: 'Approved', locked: 'Not started' };
const DOC_PARAM = { aadhaar: 'Aadhaar', land: 'Land record', water: 'Water source', boundary: 'Boundary' };
// One tab per stage, each its own list. A stage lists the farmers who reached it.
const STAGES = [
  { key: '', label: 'All farmers', ok: 'Fully approved', not: 'Not completed', notKey: 'incomplete', help: 'Fully approved: onboarding, payment and plantation all approved' },
  { key: 'onboarding', label: 'Onboarding', ok: 'Approved', not: 'Needs review', notKey: 'review', help: 'Approved: all four documents approved' },
  { key: 'payment', label: 'Payment', ok: 'Approved', not: 'Needs review', notKey: 'review', help: 'Farmers whose onboarding is approved' },
  { key: 'plantation', label: 'Plantation', ok: 'Approved', not: 'Needs review', notKey: 'review', help: 'Farmers whose payment is approved' },
];
// A link with only a finer filter (e.g. ?payment=waiting) opens its stage's tab.
function stageFromDetail(f) {
  if (f.plantation) return 'plantation';
  if (f.payment) return 'payment';
  if (f.review || f.aadhaar || f.land || f.water || f.boundary) return 'onboarding';
  return '';
}
const KYC_PILL = { approved: ['approved', 'Approved'], rejected: ['rejected', 'Rejected'], unsure: ['new', 'Not sure'] };
function kycPill(x) {
  if (x.kycChecking) return html`<span class="pill p-agent" title="The KYC agent is reading the Aadhaar QR code">Agent checking…</span>`;
  const k = KYC_PILL[x.kyc];
  if (!k) return html`<span class="muted">Not checked</span>`;
  return html`<span class="pill p-${k[0]}" title="Decision by the KYC agent">${k[1]}</span>`;
}

// One pill for the four onboarding documents.
export function onboardingPill(docs) {
  const vals = DOCS.map((d) => [d, docs[d.key]]);
  if (vals.every(([, s]) => s === 'approved')) return pill('approved');
  const which = (st) => vals.filter(([, s]) => s === st).map(([d]) => d.short.toLowerCase()).join(', ');
  for (const st of ['rejected', 'pending']) {
    if (which(st)) return html`<span class="pill p-${st}">${STATUS_LABEL[st]} · ${which(st)}</span>`;
  }
  if (which('new')) return html`<span class="pill p-new">To review</span>`;
  if (which('missing')) return html`<span class="pill p-missing">Not uploaded · ${which('missing')}</span>`;
  // A test farmer: what was uploaded is approved, the rest was skipped.
  return html`<span class="pill p-skipped">Approved · ${which('skipped')} skipped</span>`;
}

function payExtra(x) {
  if (x.payment === 'waiting') return rupees(x.amountDue);
  if (x.payment === 'approved') return rupees(x.amountPaid);
  if ((x.payment === 'rejected' || x.payment === 'pending') && x.amountPaid < x.amountDue) return `${rupees(x.amountDue - x.amountPaid)} short`;
  return '';
}
const PAGE_SIZE = 25;

export function readFilters(query) {
  const f = {};
  KEYS.forEach((k) => { f[k] = query.get(k) || ''; });
  if (!f.stage) f.stage = stageFromDetail(f);
  return f;
}

export async function downloadFile(url, fallbackName) {
  try {
    const res = await fetch(url, { credentials: 'same-origin' });
    if (!res.ok) {
      let msg = `Download failed (${res.status})`;
      try { msg = (await res.json()).message || msg; } catch { /* not json */ }
      toast(msg, true);
      return;
    }
    const blob = await res.blob();
    const name = /filename="([^"]+)"/.exec(res.headers.get('Content-Disposition') || '')?.[1] || fallbackName;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  } catch {
    toast('Could not reach the server.', true);
  }
}

export default async function farmersPage({ el, app, query, navigate }) {
  const me = app.me;
  let f = readFilters(query);
  const SHOW_TEST = 'fp.showTest';
  const remember = (on) => { try { localStorage.setItem(SHOW_TEST, on ? '1' : '0'); } catch { /* private mode */ } };
  try { if (!query.has('test') && localStorage.getItem(SHOW_TEST) === '1') f.test = 'include'; } catch { /* private mode */ }
  let seq = 0;
  let opts = null;
  let optsKey = null;

  const subtitle = me.role === 'ngo' ? `Onboarded by ${me.fullName}'s surveyors` : me.role === 'state_lead' ? `All farmers in ${me.state}` : 'All farmers in India';
  render(el, html`
    <div class="head">
      <div><h1>Farmers</h1><div class="sub">${subtitle} · open a farmer to review onboarding, payment and plantation</div></div>
      <div class="actions">
        <label class="sr" for="q">Search farmers</label>
        <input id="q" class="input search" type="search" placeholder="Search name, farmer ID, village or mobile" value="${f.q}" maxlength="100">
        <button class="btn" id="kml">Download KML</button>
        <button class="btn" id="csv">Download CSV</button>
      </div>
    </div>
    <div class="card fp" id="locf"><div class="loading" style="padding:18px">Loading filters…</div></div>
    <div class="tabs" id="qtabs" role="tablist" aria-label="Stages"></div>
    <div class="card fp" id="filters"></div>
    <div class="card" id="list"><div class="loading">Loading farmers…</div></div>`);

  const listParams = () => {
    const p = {};
    KEYS.forEach((k) => { if (f[k] && k !== 'page') p[k] = f[k]; });
    return p;
  };
  const syncURL = (push) => {
    const url = '/dash/farmers' + qs({ ...listParams(), page: f.page && f.page !== '1' ? f.page : '' });
    if (push) history.pushState({}, '', url); else history.replaceState({}, '', url);
    sessionStorage.setItem('fp.farmersUrl', url);
  };
  sessionStorage.setItem('fp.farmersUrl', location.pathname + location.search);

  const stageOf = () => STAGES.find((t) => t.key === f.stage) || STAGES[0];
  function detailTags() {
    const tags = [];
    if (f.review) tags.push(['review', REVIEW_LABEL[f.review] || f.review]);
    Object.entries(DOC_PARAM).forEach(([k, name]) => { if (f[k]) tags.push([k, `${name}: ${STATUS_LABEL[f[k]] || f[k]}`]); });
    if (f.payment) tags.push(['payment', `Payment: ${PAY_LABELS[f.payment] || f.payment}`]);
    if (f.plantation) tags.push(['plantation', `Plantation: ${PLANT_LABELS[f.plantation] || f.plantation}`]);
    return tags.map(([k, label]) => html`<span class="tagx">${label}<button data-clear="${k}" aria-label="Remove this filter">×</button></span>`);
  }
  function locPanel() {
    const o = opts || { states: [], districts: [], blocks: [], villages: [], ngos: [], surveyors: [] };
    const showState = me.role === 'admin' && o.states.length > 0;
    return html`
      <div class="fr"><span class="gl">Location</span><div class="chips">
        ${showState ? chip({ id: 'state', label: 'State', icon: icon.flag, value: f.state, options: o.states.map((s) => ({ value: s, label: s })), placeholder: 'All' }) : ''}
        ${chip({ id: 'district', label: 'District', icon: icon.pin, value: f.district, options: o.districts.map((d) => ({ value: d, label: d })), placeholder: 'All' })}
        ${chip({ id: 'block', label: 'Block', icon: icon.pin, value: f.block, options: o.blocks.map((b) => ({ value: b, label: b })), placeholder: f.district ? 'All' : 'Pick a district', disabled: !f.district, title: f.district ? '' : 'Choose a district first' })}
        ${chip({ id: 'village', label: 'Village', icon: icon.home, value: f.village, options: o.villages.map((v) => ({ value: v.id, label: v.name })), placeholder: f.block ? 'All' : 'Pick a block', disabled: !f.block, title: f.block ? '' : 'Choose a block first' })}
        ${me.role !== 'ngo' ? chip({ id: 'ngo', label: 'NGO', icon: icon.users, value: f.ngo, options: o.ngos.map((x) => ({ value: x.id, label: x.name })), placeholder: 'All' }) : ''}
        ${chip({ id: 'surveyor', label: 'Surveyor', icon: icon.user, value: f.surveyor, options: o.surveyors.map((x) => ({ value: x.id, label: x.name })), placeholder: 'All' })}
      </div></div>`;
  }
  function filterPanel() {
    const anyFilter = KEYS.some((k) => !['sort', 'page', 'q', 'stage'].includes(k) && f[k]) || f.q;
    const st = stageOf();
    const c = counts?.stages?.[st.key || 'all'];
    const n = (v) => (c ? html` <em>${fmtInt(v)}</em>` : '');
    return html`
      <div class="fr"><span class="gl">${st.key ? `${st.label} status` : 'Status'}</span><div class="chips">
        <div class="seg stseg" role="radiogroup" aria-label="Status">
          <button class="${!f.show ? 'on' : ''}" data-show="" role="radio" aria-checked="${f.show ? 'false' : 'true'}">All${n(c?.total)}</button>
          <button class="${f.show === 'approved' ? 'on ok' : ''}" data-show="approved" role="radio" aria-checked="${f.show === 'approved' ? 'true' : 'false'}">${st.ok}${n(c?.approved)}</button>
          <button class="${f.show === st.notKey ? 'on not' : ''}" data-show="${st.notKey}" role="radio" aria-checked="${f.show === st.notKey ? 'true' : 'false'}">${st.not}${n(c ? c.total - c.approved : 0)}</button>
        </div>
        <span class="muted sthelp">${st.help}</span>
      </div></div>
      <div class="ff">
        <span id="count"><b>…</b> farmers match</span>
        ${detailTags()}
        <label class="testtog" title="Test farmers are never counted in reports or payments"><input type="checkbox" id="testtog" ${f.test ? 'checked' : ''}>Show test farmers</label>
        ${!f.test && counts?.testHidden ? html`<span class="testhid">${fmtInt(counts.testHidden)} test farmer${counts.testHidden === 1 ? '' : 's'} hidden · <button class="linkbtn" data-showtest>Show</button></span>` : ''}
        <span class="right">
          <label class="muted" for="sort">Sort</label>
          <select id="sort" data-f="sort"><option value="">Newest first</option><option value="oldest" ${f.sort === 'oldest' ? 'selected' : ''}>Oldest first</option><option value="name" ${f.sort === 'name' ? 'selected' : ''}>Name A–Z</option></select>
          <button class="linkbtn" id="clear" ${anyFilter ? '' : 'disabled'}>Clear all</button>
        </span>
      </div>`;
  }

  function table(data) {
    const showState = me.role === 'admin';
    const showNgo = me.role !== 'ngo';
    if (!data.items.length) {
      const filtered = KEYS.some((k) => !['sort', 'page', 'stage'].includes(k) && f[k]);
      if (data.total > 0 && f.page > 1) {
        return html`<div class="empty"><b>This page is empty</b><button class="btn" data-page="1">Go to the first page</button></div>`;
      }
      if (!f.test && counts?.testHidden) {
        return html`<div class="empty"><b>Only test farmers match</b>${fmtInt(counts.testHidden)} test farmer${counts.testHidden === 1 ? ' is' : 's are'} hidden here. <button class="linkbtn" data-showtest>Show test farmers</button></div>`;
      }
      return filtered
        ? html`<div class="empty"><b>No farmers match these filters</b>Try removing one of them. <button class="linkbtn" id="clear2">Clear all filters</button></div>`
        : f.stage === 'payment' ? html`<div class="empty"><b>No farmers in payment yet</b>A farmer appears here once all four onboarding documents are approved.</div>`
        : f.stage === 'plantation' ? html`<div class="empty"><b>No farmers in plantation yet</b>A farmer appears here once the payment is approved.</div>`
        : html`<div class="empty"><b>No farmers yet</b>A farmer appears once the surveyor finishes onboarding and the phone syncs.</div>`;
    }
    const page = Number(f.page || 1);
    const where = (x) => html`<td><a href="/dash/farmers/${x.id}"><b>${x.fullName}</b></a>${testBadge(x)}<div class="code">${x.code}</div></td>
        <td>${x.village} · ${x.block}</td>${showState ? html`<td>${x.state || '—'}</td>` : ''}<td>${x.surveyor}${showNgo && x.ngo ? html`<div class="code">${x.ngo}</div>` : ''}</td>`;
    const plant = (x) => plantPill(x.plantation, x.plantation === 'short' && x.counted < x.saplings ? fmtInt(x.saplings - x.counted) : '');
    const updated = (x) => html`<span class="muted">${fmtDate(x.updatedAt || x.submittedAt)}</span>`;
    // Each tab shows the columns for its own stage.
    const COLS = {
      '': [['Onboarding', (x) => html`${onboardingPill(x.docs)}${x.kycChecking ? html` ${kycPill(x)}` : ''}`], ['Payment', (x) => payPill(x.payment, payExtra(x))], ['Plantation', plant], ['Updated', updated]],
      onboarding: [['Area', (x) => `${x.acres.toFixed(2)} ac`], ['KYC agent', kycPill], ['Documents', (x) => onboardingPill(x.docs)], ['Submitted', (x) => html`<span class="muted">${fmtDate(x.submittedAt)}</span>`]],
      payment: [['Saplings', (x) => fmtInt(x.saplings)], ['Amount', (x) => (x.amountDue ? rupees(x.amountDue) : '—')], ['Payment', (x) => payPill(x.payment, payExtra(x))], ['Requested', (x) => html`<span class="muted">${x.payAt ? fmtDate(x.payAt) : '—'}</span>`]],
      plantation: [['Saplings', (x) => (x.plantation === 'short' ? `${fmtInt(x.counted)} of ${fmtInt(x.saplings)}` : fmtInt(x.saplings))], ['Plantation', plant], ['Updated', updated]],
    }[f.stage || ''];
    const from = (page - 1) * PAGE_SIZE + 1;
    const to = from + data.items.length - 1;
    const last = Math.max(1, Math.ceil(data.total / PAGE_SIZE));
    return html`<div class="tw"><table>
      <tr><th>Farmer</th><th>Village · Block</th>${showState ? html`<th>State</th>` : ''}<th>Surveyor${showNgo ? ' · NGO' : ''}</th>${COLS.map(([h]) => html`<th>${h}</th>`)}</tr>
      ${data.items.map((x) => html`<tr class="click" data-href="/dash/farmers/${x.id}">${where(x)}${COLS.map(([, cell]) => html`<td>${cell(x)}</td>`)}</tr>`)}
    </table></div>
    <div class="pager"><span>${fmtInt(from)}–${fmtInt(to)} of ${fmtInt(data.total)}</span>
      <span class="actions"><button class="btn sm" data-page="${page - 1}" ${page <= 1 ? 'disabled' : ''}>Previous</button><span>Page ${page} of ${last}</span><button class="btn sm" data-page="${page + 1}" ${page >= last ? 'disabled' : ''}>Next</button></span></div>`;
  }

  let counts = null;
  function tabs() {
    return html`${STAGES.map((t) => {
      const on = (f.stage || '') === t.key;
      const c = counts?.stages?.[t.key || 'all'];
      return html`<button class="tab ${on ? 'on' : ''}" role="tab" aria-selected="${on ? 'true' : 'false'}" data-stage="${t.key}">${t.label}${c ? ` · ${fmtInt(c.total)}` : ''}</button>`;
    })}`;
  }
  const drawTabs = () => render($('#qtabs', el), tabs());
  // Counts follow the location, people, search and test filters, like the list.
  const countParams = () => ({ state: f.state, district: f.district, block: f.block, village: f.village, ngo: f.ngo, surveyor: f.surveyor, test: f.test, q: f.q });
  let countsKey = null;
  async function loadCounts() {
    const key = JSON.stringify(countParams());
    if (key === countsKey && counts) return;
    countsKey = key;
    try { counts = await api('/v1/dash/counts' + qs(countParams())); } catch { counts = null; countsKey = null; }
    if (key !== countsKey) return; // a newer filter change is on its way
    drawTabs();
    if (opts) {
      // Keep the count line the list wrote.
      const line = $('#count', el)?.innerHTML;
      render($('#filters', el), filterPanel());
      if (line) $('#count', el).innerHTML = line;
    }
  }

  async function load() {
    const my = ++seq;
    drawTabs();
    const countsReady = loadCounts();
    const key = JSON.stringify([f.state, f.district, f.block, f.ngo, f.test]);
    const optsReq = key === optsKey && opts ? Promise.resolve(opts) : api('/v1/dash/options' + qs({ state: f.state, district: f.district, block: f.block, ngo: f.ngo, test: f.test }));
    const listReq = api('/v1/dash/farmers' + qs({ ...listParams(), page: f.page || 1, size: PAGE_SIZE }));
    $('#list', el).style.opacity = '.55';
    try {
      const [o, data] = await Promise.all([optsReq, listReq]);
      if (my !== seq) return; // a newer filter change is on its way
      opts = o; optsKey = key;
      render($('#locf', el), locPanel());
      render($('#filters', el), filterPanel());
      render($('#list', el), table(data));
      if (!data.items.length) countsReady.then(() => { if (my === seq) render($('#list', el), table(data)); });
      $('#count', el).innerHTML = `<b>${fmtInt(data.total)}</b> farmer${data.total === 1 ? '' : 's'} match`;
    } catch (e) {
      if (my !== seq) return;
      render($('#list', el), errorBox(e, true));
      if (!opts) { render($('#locf', el), locPanel()); render($('#filters', el), filterPanel()); }
    } finally {
      if (my === seq) $('#list', el).style.opacity = '';
    }
  }

  function set(key, value, push = true) {
    f[key] = value;
    (CHILDREN[key] || []).forEach((c) => { f[c] = ''; });
    if (key !== 'page') f.page = '';
    syncURL(push);
    load();
  }

  el.addEventListener('change', (e) => {
    if (e.target.id === 'testtog') { remember(e.target.checked); set('test', e.target.checked ? 'include' : ''); return; }
    const k = e.target.dataset.f;
    if (k) set(k, e.target.value);
  });
  el.addEventListener('click', (e) => {
    const t = e.target;
    if (t.closest('#clear') || t.closest('#clear2')) {
      KEYS.forEach((k) => { if (k !== 'sort' && k !== 'stage') f[k] = ''; });
      $('#q', el).value = '';
      syncURL(true);
      load();
      return;
    }
    if (t.closest('[data-showtest]')) { remember(true); set('test', 'include'); return; }
    const c = t.closest('[data-clear]');
    if (c) { set(c.dataset.clear, ''); return; }
    const tb = t.closest('[data-stage]');
    if (tb) {
      // A new tab keeps the location, people and search; status filters belong to a stage.
      f.stage = tb.dataset.stage;
      ['show', ...DETAIL_KEYS, 'page'].forEach((k) => { f[k] = ''; });
      syncURL(true);
      load();
      return;
    }
    const sh = t.closest('[data-show]');
    if (sh) { set('show', sh.dataset.show); return; }
    const pg = t.closest('[data-page]');
    if (pg && !pg.disabled) { set('page', pg.dataset.page === '1' ? '' : pg.dataset.page); window.scrollTo(0, 0); return; }
    if (t.closest('[data-retry]')) { load(); return; }
    const tr = t.closest('tr[data-href]');
    if (tr && !t.closest('a')) navigate(tr.dataset.href);
  });
  const onSearch = debounce((v) => { if (v !== f.q) set('q', v, false); }, 350);
  $('#q', el).addEventListener('input', (e) => onSearch(e.target.value.trim()));
  $('#kml', el).addEventListener('click', () => downloadFile('/v1/dash/farmers.kml' + qs(listParams()), 'fieldproof-farmers.kml'));
  $('#csv', el).addEventListener('click', () => downloadFile('/v1/dash/farmers.csv' + qs(listParams()), 'fieldproof-farmers.csv'));

  // Browser back/forward re-runs the page from the URL (see app.js), so filters come back too.
  await load();
}
