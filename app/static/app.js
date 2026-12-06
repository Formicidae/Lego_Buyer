/* Lego Buyer front end. Plain JS, no build step. */
(() => {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  const viewKeys = document.body.dataset.view || '';
  const state = {
    setNum: document.body.dataset.set || (viewKeys ? `v:${viewKeys}` : null),
    isView: !!viewKeys,
    api: viewKeys ? `/api/views/${viewKeys}` : `/api/sets/${document.body.dataset.set || ''}`,
    page: viewKeys ? `/v/${viewKeys}` : `/s/${document.body.dataset.set || ''}`,
    set: null,
    parts: [],
    figs: [],
    rev: -1,
    mode: localStorage.getItem('lb_mode') || 'have',   // have | trip | build | buy
    search: '',
    sort: 'type',
    hideDone: localStorage.getItem('lb_hide_done') !== '0',
    onlyOwned: localStorage.getItem('lb_only_owned') === '1',  // only lots already checked off (which set does this tub belong to?)
    who: localStorage.getItem('lb_who') || '',
    rows: new Map(), // key -> [row elements] (a part can appear in several build steps)
    steps: [], stepsMeta: null,
    hidePast: localStorage.getItem('lb_hide_past') !== '0',
    onlyMissing: localStorage.getItem('lb_only_missing') === '1',
    pollTimer: null,
  };
  const rowsOf = (key) => state.rows.get(key) || [];
  const addRow = (key, el) => { if (!state.rows.has(key)) state.rows.set(key, []); state.rows.get(key).push(el); };
  const missing = (it) => Math.max(0, it.quantity - it.owned);
  // "Only show owned": at home that means owned pieces; at the store it means pieces found in the bucket.
  const checkedOff = (it) => state.mode === 'trip' ? (it.found_exact + it.found_alt) > 0 : it.owned > 0;
  const hiddenByOnlyOwned = (it) => state.onlyOwned && (state.mode === 'have' || state.mode === 'trip') && !checkedOff(it);

  // ---------- helpers ----------
  const api = async (url, opts = {}) => {
    const r = await fetch(url, { headers: { 'Content-Type': 'application/json' }, ...opts });
    if (r.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname); return null; }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || `Request failed (${r.status})`);
    return data;
  };
  // ---------- offline queue ----------
  // Progress writes that fail for network reasons are queued and replayed in order once the server
  // is reachable again. The optimistic UI state already reflects them.
  const qKey = () => `lb_queue:${state.setNum}`;
  const loadQueue = () => { try { return JSON.parse(localStorage.getItem(qKey()) || '[]'); } catch { return []; } };
  const saveQueue = (q) => { try { localStorage.setItem(qKey(), JSON.stringify(q)); } catch {} updateNetBanner(); };
  const isNetworkError = (e) => e instanceof TypeError || /Failed to fetch|NetworkError|Load failed/i.test(String(e && e.message));
  let flushing = false;
  const flushQueue = async () => {
    if (flushing || !state.setNum) return;
    let q = loadQueue(); if (!q.length) return;
    flushing = true;
    try {
      while (q.length) {
        const item = q[0];
        try {
          const res = await api(`${state.api}/progress`, { method: 'POST', body: JSON.stringify(item) });
          if (!res) return;
          state.rev = res.rev;
        } catch (e) {
          if (isNetworkError(e)) return; // still offline; try again later
          // Server rejected it (bad key etc.): drop it rather than block the queue.
        }
        q.shift(); saveQueue(q);
      }
      toast('Synced pending taps');
      state.rev = -1; await poll();
    } finally { flushing = false; updateNetBanner(); }
  };
  const updateNetBanner = () => {
    const b = $('#netbar'); if (!b) return;
    const n = loadQueue().length;
    const offline = !navigator.onLine || state.serverDown;
    if (!offline && !n) { b.hidden = true; return; }
    b.hidden = false;
    b.textContent = offline ? `Offline — ${n} tap${n === 1 ? '' : 's'} saved on this phone, will sync when back online` : `Syncing ${n} pending tap${n === 1 ? '' : 's'}…`;
  };

  const toast = (msg, ms = 2200) => {
    const t = $('#toast'); t.textContent = msg; t.hidden = false;
    clearTimeout(t._t); t._t = setTimeout(() => (t.hidden = true), ms);
  };
  const countAlt = () => !!(state.set && state.set.count_alt);
  const needed = (it) => Math.max(0, it.quantity - it.owned);
  const remaining = (it) => Math.max(0, it.quantity - it.owned - it.found_exact - (countAlt() ? it.found_alt : 0));
  const ago = (ts) => {
    if (!ts) return '';
    const s = Math.max(0, (Date.now() / 1000) - ts);
    if (s < 60) return 'just now';
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    return `${Math.floor(s / 86400)}d ago`;
  };
  // Who is tapping: a stored name, or a quiet per-phone default. Never prompts during a tap.
  const ensureWho = () => {
    if (state.who) return state.who;
    let d = '';
    try { d = localStorage.getItem('lb_device') || ''; } catch {}
    if (!d) { d = 'Phone ' + Math.random().toString(36).slice(2, 5).toUpperCase(); try { localStorage.setItem('lb_device', d); } catch {} }
    return d;
  };
  const askName = () => {
    const n = (prompt('Name shown next to parts you tap:', state.who || '') || '').trim().slice(0, 40);
    if (n) { state.who = n; try { localStorage.setItem('lb_who', n); } catch {} }
    $('#btn-who').textContent = state.who || ensureWho();
  };

  // ---------- items ----------
  const visibleItems = () => {
    const items = [];
    for (const p of state.parts) {
      if (p.is_spare && !state.set.include_spares) continue;
      items.push(p);
    }
    if (state.set.include_minifigs) for (const f of state.figs) items.push(f);
    return items;
  };
  const isDone = (it) => {
    if (state.mode === 'have') return it.owned >= it.quantity;
    if (state.mode === 'build') return false; // nothing is ever "done" while building; filters handle the noise
    return remaining(it) === 0;
  };
  const matches = (it, q) => {
    if (!q) return true;
    const hay = [it.part_name || it.name, it.color_name, it.element_id, it.part_num, it.fig_num, it.cat_name, state.bins && state.bins[binPlace(it.kind === 'minifig' ? 'Minifigure' : it.cat_name || '')[0]]]
      .filter(Boolean).join(' ').toLowerCase();
    return q.split(/\s+/).every((w) => hay.includes(w));
  };

  // Group rows into cards: parts by design (part_num), minifigs one per card.
  const buildCards = () => {
    const q = state.search.trim().toLowerCase();
    const cards = new Map();
    for (const it of visibleItems()) {
      if (!matches(it, q)) continue;
      if (state.hideDone && isDone(it)) continue;
      if (hiddenByOnlyOwned(it)) continue;
      if (state.mode === 'trip' && needed(it) === 0 && state.hideDone) continue;
      if (state.mode === 'buy' && remaining(it) === 0) continue;
      if (state.mode === 'build' && state.onlyMissing && missing(it) === 0) continue;
      const id = it.kind === 'minifig' ? `fig:${it.fig_num}` : `part:${it.part_num}`;
      if (!cards.has(id)) {
        cards.set(id, {
          id,
          design: it.kind === 'minifig' ? it.fig_num : it.part_num,
          title: it.kind === 'minifig' ? it.name : it.part_name,
          cat: it.kind === 'minifig' ? 'Minifigure' : (it.cat_name || ''),
          rows: [],
        });
        const place = binPlace(cards.get(id).cat); cards.get(id).bin = place[0]; cards.get(id).rank = place[1];
      }
      cards.get(id).rows.push(it);
    }
    const list = [...cards.values()];
    for (const c of list) c.rows.sort((a, b) => (a.color_name || '').localeCompare(b.color_name || ''));
    const cmp = {
      // Bin by bin, in the order the bins are kept; inside a bin by category, then by name.
      type: (a, b) => a.bin - b.bin || a.rank - b.rank || a.cat.localeCompare(b.cat) || byName(a.title, b.title),
      color: (a, b) => (a.rows[0].color_name || '').localeCompare(b.rows[0].color_name || '') || byName(a.title, b.title),
      name: (a, b) => byName(a.title, b.title),
      remaining: (a, b) => sum(b.rows, remaining) - sum(a.rows, remaining) || byName(a.title, b.title),
      recent: (a, b) => maxUpd(b.rows) - maxUpd(a.rows) || byName(a.title, b.title),
      tier: (a, b) => tierRank(a.rows[0]) - tierRank(b.rows[0]) || a.cat.localeCompare(b.cat) || byName(a.title, b.title),
      price: (a, b) => maxPrice(b.rows) - maxPrice(a.rows) || sum(b.rows, value) - sum(a.rows, value) || byName(a.title, b.title),
    }[state.sort] || ((a, b) => 0);
    list.sort(cmp);
    return list;
  };
  // Names in size order ("Brick 1 x 2" before "Brick 1 x 10"), not character by character.
  const nameOrder = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
  const byName = (a, b) => nameOrder.compare(a || '', b || '');
  // Each tab remembers its own sort: by bin at home (one box at a time), by colour at the store (walk the wall).
  const sortFor = (mode) => {
    let v = null; try { v = localStorage.getItem('lb_sort:' + mode); if (!v && mode === 'trip') v = localStorage.getItem('lb_sort'); } catch {}
    return v || (mode === 'trip' ? 'color' : 'type');
  };
  // Storage bins: categories grouped and ordered (see /bins). Unknown until loaded, or offline: one bin, alphabetical.
  const binPlace = (cat) => (state.binOf && state.binOf[cat]) || [state.bins ? state.bins.length - 1 : 0, 0];
  const loadBins = async () => {
    try {
      const r = await api('/api/bins'); if (!r) return;
      state.bins = r.bins.map((b) => b.name); state.binOf = {};
      r.bins.forEach((b, bi) => b.cats.forEach((c, ci) => { state.binOf[c.name] = [bi, ci]; }));
    } catch (e) { console.warn('bins not loaded', e); }
  };
  const sum = (rows, f) => rows.reduce((n, r) => n + f(r), 0);
  const tierRank = (it) => it.price_checked_at == null ? 3 : it.lego_tier === 'Bestseller' && it.lego_available ? 0 : it.lego_tier === 'Standard' && it.lego_available ? 1 : 2;
  const maxUpd = (rows) => Math.max(0, ...rows.map((r) => r.updated_at || 0));
  const maxPrice = (rows) => Math.max(0, ...rows.map((r) => r.lego_price || 0));
  const value = (it) => (it.lego_price || 0) * (state.mode === 'have' ? it.quantity : remaining(it));
  const foundValue = (it) => (it.lego_price || 0) * Math.min(it.found_exact + (countAlt() ? it.found_alt : 0), needed(it));
  const bucketCost = () => Number(localStorage.getItem('lb_bucket') || 15);

  // ---------- rendering ----------
  const tplCard = $('#tpl-card').content;
  const tplRow = $('#tpl-row').content;
  const tplStep = $('#tpl-step').content;

  const makeRow = (it, stepQty) => {
    const r = tplRow.cloneNode(true).firstElementChild;
    r.dataset.key = it.key;
    if (stepQty != null) r.dataset.stepQty = stepQty;
    const im = $('img', r);
    im.alt = '';
    im.addEventListener('error', () => im.closest('.pic').classList.add('noimg'), { once: true });
    if (it.img_url) im.src = it.img_url; else im.closest('.pic').classList.add('noimg');
    const sw = $('.swatch', r);
    if (it.color_rgb) sw.style.background = `#${it.color_rgb}`; else sw.hidden = true;
    $('.color-name', r).textContent = it.kind === 'minifig' ? 'Complete minifigure' : it.color_name;
    $('.element', r).textContent = it.kind === 'minifig' ? it.fig_num : (it.element_id ? `Element ${it.element_id}` : `Design ${it.part_num}`);
    if (it.is_spare) $('.meta', r).insertAdjacentHTML('beforeend', '<span class="tag">spare</span>');
    if (state.isView && it.members) { const m = document.createElement('div'); m.className = 'members'; r.querySelector('.meta').after(m); }
    paintPrice(it, r);
    addRow(it.key, r);
    paintRow(it, r);
    return r;
  };

  const render = () => {
    const grid = $('#grid');
    const scroll = window.scrollY;
    grid.replaceChildren();
    state.rows.clear();
    $('#build-panel').hidden = state.mode !== 'build';
    $('#buy-panel').hidden = state.mode !== 'buy';
    let count;
    if (state.mode === 'build' && !state.set.build_mode) {
      count = -1; // nothing to tap until build mode is on; the panel explains
    } else if (state.mode === 'build' && state.steps.length) {
      count = renderSteps(grid);
    } else {
      const cards = buildCards();
      count = cards.length;
      const byBin = state.sort === 'type' && state.bins;
      let lastBin = -1;
      for (const c of cards) {
        if (byBin && c.bin !== lastBin) {
          // A heading where the next bin starts, so the list can be worked through one bin at a time.
          lastBin = c.bin;
          const mine = cards.filter((x) => x.bin === c.bin);
          const h = document.createElement('div'); h.className = 'bin-head';
          h.innerHTML = '<b></b><small></small>';
          h.firstChild.textContent = `Bin ${c.bin + 1} · ${state.bins[c.bin]}`;
          h.lastChild.textContent = `${mine.length} part${mine.length === 1 ? '' : 's'} · ${[...new Set(mine.map((x) => x.cat).filter(Boolean))].join(', ')}`;
          grid.appendChild(h);
        }
        const el = tplCard.cloneNode(true).firstElementChild;
        $('.design', el).textContent = c.cat ? `${c.cat.toUpperCase()} · DESIGN ${c.design}` : `DESIGN ${c.design}`;
        $('.part-name', el).textContent = c.title;
        const rows = $('.rows', el);
        for (const it of c.rows) rows.appendChild(makeRow(it));
        grid.appendChild(el);
      }
    }
    $('#empty').hidden = count !== 0;
    $('#empty').textContent = state.search ? 'Nothing matches that search.' :
      state.mode === 'have' ? (state.onlyOwned ? 'Nothing is marked as owned yet — untick “Only show owned” to see the rest.' : 'Everything is marked as owned. Switch to the store view or Buy.') :
      state.mode === 'trip' ? (state.onlyOwned ? 'Nothing in the bucket yet — untick “Only show owned” to see what to look for.' : 'Nothing left to find. Switch to Buy.') :
      state.mode === 'build' ? (state.onlyMissing ? 'Nothing marked missing yet.' : state.hidePast ? 'All steps are behind the current one — untick “hide steps before the current one” to see them.' : 'No parts to show.') : 'Nothing left to buy.';
    if (state.mode === 'build') renderBuildPanel();
    if (state.mode === 'buy' && !state._fromSourcing) { renderBuyPlan(); if (!state._srcPending) { state._srcPending = true; setTimeout(() => { state._srcPending = false; renderSourcing(); }, 50); } }
    renderSummary();
    window.scrollTo(0, scroll);
  };

  // ---------- build mode: step cards ----------
  const stepLabel = (st) => st.label || [st.book ? `Book ${st.book}` : '', st.page ? `p.${st.page}` : '', `Step ${st.step || st.seq}`].filter(Boolean).join(' · ');
  const currentSeq = () => state.set.build_pos || (state.steps.length ? state.steps[0].seq : 0);
  const renderSteps = (grid) => {
    const q = state.search.trim().toLowerCase();
    const cur = currentSeq();
    let shown = 0;
    for (const st of state.steps) {
      if (state.hidePast && st.seq < cur) continue;
      const items = [];
      for (const p of st.parts) {
        const it = p.key && findItem(p.key); if (!it) continue;
        if (!matches(it, q)) continue;
        if (state.onlyMissing && missing(it) === 0) continue;
        items.push([it, p.qty]);
      }
      if (!items.length && (q || state.onlyMissing)) continue;
      const el = tplStep.cloneNode(true).firstElementChild;
      el.dataset.seq = st.seq;
      el.classList.toggle('current', st.seq === cur);
      // A running count, not the book's step number (sub-builds and bag changes make the two drift apart), so it must not say "step".
      $('.design', el).textContent = `${st.seq} / ${state.steps.length} THROUGH THE BUILD${st.parts.length !== items.length ? ` · ${items.length} OF ${st.parts.length} PARTS SHOWN` : ''}`;
      $('.part-name', el).textContent = stepLabel(st);
      const rows = $('.rows', el);
      for (const [it, qty] of items) rows.appendChild(makeRow(it, qty));
      if (!items.length) rows.innerHTML = '<div class="row-empty">No parts in this step (sub-assembly placement).</div>';
      $('.step-here', el).hidden = st.seq === cur;
      $('.step-here', el).addEventListener('click', () => setStep(st.seq));
      $('.step-next', el).addEventListener('click', () => { const nx = state.steps.find((s) => s.seq > st.seq); setStep(nx ? nx.seq : st.seq, true); });
      $('.step-next', el).hidden = st.seq !== cur;
      grid.appendChild(el); shown++;
    }
    return shown;
  };
  const setStep = async (seq, scroll) => {
    state.set.build_pos = seq;
    render();
    if (scroll) scrollToStep(seq);
    try { await api(`${state.api}/settings`, { method: 'POST', body: JSON.stringify({ build_pos: seq }) }); } catch (e) { toast(e.message); }
  };
  const scrollToStep = (seq) => {
    const el = $(`.step[data-seq="${seq}"]`); if (!el) return;
    const top = el.getBoundingClientRect().top + window.scrollY - 70;
    window.scrollTo({ top, behavior: 'smooth' });
  };
  const renderBuildPanel = () => {
    const s = state.set; const items = visibleItems();
    const importing = state.stepsJob && state.stepsJob.state === 'running';
    const miss = sum(items, missing); const lots = items.filter((i) => missing(i) > 0).length;
    $('#btn-build-start').hidden = !!s.build_mode;
    $('#btn-build-jump').hidden = !s.build_mode || !state.steps.length;
    // Starting over only makes sense once something has been counted or marked missing.
    $('#btn-build-reset').hidden = !(s.build_mode || state.parts.concat(state.figs || []).some((i) => i.owned || i.found_exact || i.found_alt));
    $('#build-opts').hidden = !state.steps.length;
    $('#build-status').textContent = importing && !state.steps.length ? 'The build order for this set is being imported — the step-by-step view will appear here in a moment.' : !s.build_mode
      ? 'Build mode marks every part as owned, then you tap “Missing” on whatever the box turns out not to have. The Buy tab and BrickOwl wishlist come straight from those marks, and every tap is saved, so you can stop and pick it up another day.'
      : `Build mode on · ${miss} piece${miss === 1 ? '' : 's'} in ${lots} lot${lots === 1 ? '' : 's'} marked missing${state.steps.length ? ` · at ${stepLabel(state.steps.find((x) => x.seq === currentSeq()) || state.steps[0])} (${currentSeq()} / ${state.steps.length} through the build)` : ''}.`;
    const m = state.stepsMeta;
    $('#steps-summary').textContent = state.steps.length ? `Build order: ${state.steps.length} steps (${(m && m.source) || 'imported'})`
      : importing ? 'Build order: importing… (matching parts to the inventory, up to a minute)' : 'Build order: none yet — parts are listed by type';
    $('#steps-delete').hidden = !state.steps.length;
    const rep = $('#steps-report'); rep.hidden = true;
    if (m && m.notes) {
      let n = {}; try { n = JSON.parse(m.notes); } catch {}
      const lines = [];
      const list = (o, max = 6) => Object.entries(o).slice(0, max).map(([k, v]) => `${k} ×${v}`).join(', ') + (Object.keys(o).length > max ? ', …' : '');
      if (n.unmatched && Object.keys(n.unmatched).length) lines.push(`<b>${Object.keys(n.unmatched).length} part type(s) in the model aren't in this set's inventory</b> (left out): ${list(n.unmatched)}.`);
      if (n.not_in_steps && Object.keys(n.not_in_steps).length) lines.push(`<b>${Object.keys(n.not_in_steps).length} lot(s) never appear in a step</b> (check them from the Parts tab): ${list(n.not_in_steps)}.`);
      if (n.over && Object.keys(n.over).length) lines.push(`<b>${Object.keys(n.over).length} part(s) used more often than the set has</b>: ${list(n.over)}.`);
      if (lines.length) { rep.innerHTML = lines.join('<br>'); rep.hidden = false; }
    }
    if (!state.steps.length && s.build_mode) $('#steps-import').open = true;
    $('#b-hide-past').checked = state.hidePast; $('#b-only-missing').checked = state.onlyMissing;
  };

  const paintPrice = (it, r) => {
    const pr = $('.price', r); if (!pr || it.kind === 'minifig') return;
    if (state.mode === 'build') { pr.hidden = true; return; }
    pr.hidden = false; pr.className = 'price';
    if (it.price_checked_at == null) { pr.classList.add('na'); pr.textContent = it.lego_error ? `LEGO: lookup failed` : 'LEGO: price not checked yet'; return; }
    if (it.lego_price == null || !it.lego_available) {
      pr.classList.add('na');
      const bl = it.bl_checked_at ? (it.bl_price != null ? ` · BL ~$${it.bl_price.toFixed(2)}` : ' · BL: none listed') : '';
      const bo = it.bo_price != null ? ` · <a class="bo" href="${it.bo_url || '#'}" target="_blank" rel="noopener" title="${it.bo_store || ''}">BO ${(it.bo_store || '').includes(' + ') ? '~' : ''}$${it.bo_price.toFixed(it.bo_price < 0.1 ? 3 : 2)}</a>` : '';
      pr.innerHTML = `Not sold by LEGO Pick a Brick${bl}${bo}${state.chosen && state.chosen.market && state.chosen.market.has(it.key) ? ' <span class="src-tag src-market">marketplace</span>' : ''}`;
      return;
    }
    const rem = remaining(it);
    const t = it.tier || it.lego_tier;
    const tier = `<button type="button" class="tier-btn ${t === 'Bestseller' ? 'tier-pab' : t === 'Standard' ? 'tier-bap' : ''}" data-tier="${it.element_id || ''}" title="Tap to change Bestseller / Standard">${t || 'tier?'}</button>`;
    const bl = it.bl_checked_at ? (it.bl_price != null ? ` · <span class="bl">BL ~$${it.bl_price.toFixed(2)}</span>` : ' · <span class="bl">BL: none listed</span>') : '';
    const bo = it.bo_price != null ? ` · <a class="bo" href="${it.bo_url || '#'}" target="_blank" rel="noopener" title="${it.bo_store || ''}">BO ${(it.bo_store || '').includes(' + ') ? '~' : ''}$${it.bo_price.toFixed(it.bo_price < 0.1 ? 3 : 2)}</a>` : '';
    const src = state.chosen && state.chosen.market && state.chosen.market.has(it.key) ? ' <span class="src-tag src-market">marketplace</span>' : state.chosen && state.chosen.lego && state.chosen.lego.has(it.key) ? ' <span class="src-tag src-lego">LEGO</span>' : '';
    pr.innerHTML = `<b>LEGO:</b> $${it.lego_price.toFixed(2)} each · $${(it.lego_price * rem).toFixed(2)} needed · ${tier}${it.lego_limit ? ` · limit ${it.lego_limit}` : ''}${bl}${bo}${src}`;
  };

  const paintRow = (it, r) => {
    const need = needed(it), rem = remaining(it);
    paintPrice(it, r);
    const mem = $('.members', r);
    if (mem && it.members) mem.textContent = it.members.map((m) => {
      const n = state.mode === 'have' ? `${m.owned}/${m.quantity} owned` : `${Math.max(0, m.quantity - m.owned - m.found_exact - (countAlt() ? m.found_alt : 0))} to find`;
      return `${m.list_name.length > 18 ? m.list_name.slice(0, 17) + '…' : m.list_name}: ${n}`;
    }).join(' · ');
    const qty = $('.qty', r);
    let have, total, label;
    if (state.mode === 'have') { have = it.owned; total = it.quantity; label = 'owned'; qty.textContent = `×${it.quantity}`; }
    else if (state.mode === 'build') { have = missing(it); total = it.quantity; label = 'missing'; qty.textContent = `×${r.dataset.stepQty || it.quantity}`; }
    else { have = need - rem; total = need; label = 'found'; qty.textContent = `×${rem}`; }
    qty.classList.toggle('done', state.mode !== 'build' && total > 0 && have >= total);
    qty.classList.toggle('miss', state.mode === 'build' && have > 0);
    $('.bar-fill', r).style.width = total ? `${Math.min(100, (have / total) * 100)}%` : '0%';
    $('.bar', r).classList.toggle('bar-miss', state.mode === 'build');
    $('.count-text', r).innerHTML = state.mode === 'build' ? `<b>${have}</b> missing of ${total}${r.dataset.stepQty && Number(r.dataset.stepQty) !== it.quantity ? ` <span class="muted">(${r.dataset.stepQty} in this step)</span>` : ''}` : `<b>${have}</b> / ${total} ${label}`;
    $('.last', r).textContent = it.updated_by ? `${it.updated_by} · ${ago(it.updated_at)}` : '';
    r.classList.toggle('complete', state.mode !== 'build' && total > 0 && have >= total);
    r.classList.toggle('missing', state.mode === 'build' && have > 0);

    const actions = $('.actions', r); actions.replaceChildren();
    const mistake = $('.mistake', r); const undo = $('.undo', r); undo.replaceChildren();
    if (state.mode === 'build') {
      mistake.hidden = true;
      const m = missing(it);
      actions.append(
        btn('−', 'minus', () => tap(it, 'owned', 1), m <= 0),
        btn(`Missing <small>${m} of ${it.quantity}</small>`, 'have miss', () => tap(it, 'owned', -1), it.owned <= 0),
        btn('All', 'all', () => setVal(it, 'owned', 0), it.owned <= 0),
      );
    } else if (state.mode === 'have') {
      mistake.hidden = true;
      actions.append(
        btn('−', 'minus', () => tap(it, 'owned', -1), it.owned <= 0),
        btn(`Have <small>${it.owned} of ${it.quantity}</small>`, 'have', () => tap(it, 'owned', 1), it.owned >= it.quantity),
        btn('All', 'all', () => setVal(it, 'owned', it.quantity), it.owned >= it.quantity),
      );
    } else if (state.mode === 'trip') {
      mistake.hidden = false;
      actions.append(
        btn(`<span class="chk">✓</span><span><b>Exact</b><small>${it.found_exact} found</small></span>`, 'exact', () => tap(it, 'found_exact', 1), rem <= 0),
        btn(`<span class="chk alt">≈</span><span><b>Alt</b><small>${it.found_alt} found</small></span>`, 'alt', () => tap(it, 'found_alt', 1), rem <= 0 && countAlt()),
      );
      if (it.found_exact > 0) undo.append(btn('− exact', 'link', () => tap(it, 'found_exact', -1)));
      if (it.found_alt > 0) undo.append(btn('− alt', 'link', () => tap(it, 'found_alt', -1)));
      if (!undo.children.length) undo.append(Object.assign(document.createElement('span'), { className: 'muted', textContent: 'nothing to undo' }));
    } else {
      mistake.hidden = true;
      const parts = [];
      if (it.owned) parts.push(`${it.owned} owned`);
      if (it.found_exact) parts.push(`${it.found_exact} found`);
      if (it.found_alt) parts.push(`${it.found_alt} alt`);
      actions.innerHTML = `<div class="order">Order <b>${rem}</b>${parts.length ? `<small>${parts.join(' · ')}</small>` : ''}</div>`;
    }
  };

  const btn = (html, cls, onClick, disabled = false) => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = `act ${cls}`; b.innerHTML = html; b.disabled = disabled;
    b.addEventListener('click', (e) => { e.preventDefault(); onClick(); });
    return b;
  };

  const renderSummary = () => {
    const items = visibleItems();
    const lots = items.length;
    const pieces = sum(items, (i) => i.quantity);
    const owned = sum(items, (i) => Math.min(i.owned, i.quantity));
    const found = sum(items, (i) => Math.min(i.found_exact + (countAlt() ? i.found_alt : 0), needed(i)));
    const rem = sum(items, remaining);
    const miss = sum(items, missing);
    $('#summary').innerHTML = state.mode === 'build' ? `
      <span><b>${pieces}</b> pieces in <b>${lots}</b> lots</span>
      <span class="s-rem"><b>${miss}</b> marked missing</span>
      <span class="s-found"><b>${found}</b> found at store</span>
      <span class="s-rem"><b>${rem}</b> still to buy</span>` : `
      <span><b>${pieces}</b> pieces in <b>${lots}</b> lots</span>
      <span class="s-own"><b>${owned}</b> owned</span>
      <span class="s-found"><b>${found}</b> found at store</span>
      <span class="s-rem"><b>${rem}</b> still to buy</span>`;
    // Whole minifigures are left out unless asked for: say so, or a set that is mostly figures looks half empty.
    const hiddenFigs = state.set.include_minifigs ? 0 : sum(state.figs, (f) => f.quantity);
    if (hiddenFigs) $('#summary').insertAdjacentHTML('beforeend', `<span class="s-note">+ ${hiddenFigs} minifigure${hiddenFigs === 1 ? '' : 's'} not shown (turn on in Filters)</span>`);
    renderBucket(items);
    if (state.mode === 'build') renderBuildPanel();
  };
  const renderBucket = (items) => {
    const box = $('#bucket'); if (state.mode !== 'trip') { box.hidden = true; return; }
    box.hidden = false;
    const foundPieces = sum(items, (i) => Math.min(i.found_exact + (countAlt() ? i.found_alt : 0), needed(i)));
    const val = sum(items, foundValue);
    const priced = items.filter((i) => i.lego_price != null).length;
    const cost = bucketCost();
    const txt = $('.bucket-text');
    txt.classList.toggle('win', val >= cost && cost > 0);
    $('#bucket-line').innerHTML = `In the bucket: <b>$${val.toFixed(2)}</b> at LEGO prices · ${foundPieces} piece${foundPieces === 1 ? '' : 's'}`;
    $('#bucket-sub').textContent = !priced ? 'Check LEGO prices in the Buy tab to value the bucket.' :
      val >= cost ? `Past the $${cost} bucket price — everything from here is a win.` : `$${(cost - val).toFixed(2)} more to beat the $${cost} bucket price.`;
    $('#btn-finish').disabled = foundPieces === 0;
  };
  const finishTrip = async () => {
    const who = ensureWho();
    if (!confirm('Finish the trip? Everything marked Exact (and Alt, if counted) moves into your collection and the store counters reset.')) return;
    try {
      const r = await api(`${state.api}/finish_trip`, { method: 'POST', body: JSON.stringify({ who }) });
      if (!r) return;
      state.rev = -1; await loadSet();
      toast(`Added ${r.pieces} pieces to your collection${r.lego_value ? ` (worth $${r.lego_value.toFixed(2)} at LEGO)` : ''}`, 4000);
    } catch (e) { toast(e.message); }
  };

  const findItem = (key) => state.parts.find((p) => p.key === key) || state.figs.find((f) => f.key === key);

  // ---------- updates ----------
  const applyProgress = (it, row) => { Object.assign(it, row); for (const el of rowsOf(it.key)) paintRow(it, el); renderSummary(); };
  const viewName = () => state.isView ? 'Combined' : state.set.kind === 'wishlist' ? 'Wishlist' : state.set.kind === 'partlist' ? state.set.name : state.set.kind === 'minifig' ? `Minifig ${state.set.set_num}` : `LEGO ${state.set.set_num.replace(/-1$/, '')}`;

  const tap = async (it, field, delta) => {
    const who = ensureWho();
    const before = { owned: it.owned, found_exact: it.found_exact, found_alt: it.found_alt };
    // Optimistic update.
    it[field] = Math.max(0, it[field] + delta); it.updated_by = who || it.updated_by; it.updated_at = Date.now() / 1000;
    applyProgress(it, {});
    try {
      const res = await api(`${state.api}/progress`, { method: 'POST', body: JSON.stringify({ key: it.key, field, delta, who }) });
      if (!res) return;
      state.rev = res.rev; delete res.rev;
      applyProgress(it, res);
      if ((state.hideDone && isDone(it)) || state.onlyOwned) scheduleRender();
    } catch (e) {
      if (isNetworkError(e)) { const q = loadQueue(); q.push({ key: it.key, field, delta, who }); saveQueue(q); state.serverDown = true; updateNetBanner(); return; }
      Object.assign(it, before); applyProgress(it, {}); toast(e.message);
    }
  };
  const setVal = async (it, field, value) => {
    const who = ensureWho();
    it[field] = value; applyProgress(it, {});
    try {
      const res = await api(`${state.api}/progress`, { method: 'POST', body: JSON.stringify({ key: it.key, field, value, who }) });
      if (!res) return;
      state.rev = res.rev; delete res.rev; applyProgress(it, res);
      if ((state.hideDone && isDone(it)) || state.onlyOwned) scheduleRender();
    } catch (e) {
      if (isNetworkError(e)) { const q = loadQueue(); q.push({ key: it.key, field, value, who }); saveQueue(q); state.serverDown = true; updateNetBanner(); return; }
      toast(e.message);
    }
  };
  let renderT = null;
  const scheduleRender = () => { clearTimeout(renderT); renderT = setTimeout(render, 700); };

  const poll = async () => {
    if (!state.setNum || document.hidden) return;
    if (loadQueue().length) { await flushQueue(); if (loadQueue().length) return; }
    try {
      const res = await api(`${state.api}/progress?rev=${state.rev}`);
      if (state.serverDown) { state.serverDown = false; updateNetBanner(); }
      if (!res || !res.changed) return;
      state.rev = res.rev;
      if (res.set.loaded_at !== state.set.loaded_at) { await loadSet(); toast('Set was refreshed'); return; }
      const settingsChanged = ['include_spares', 'include_minifigs', 'count_alt', 'build_mode', 'build_pos'].some((k) => state.set[k] !== res.set[k]);
      state.set = res.set;
      let structural = settingsChanged;
      const stamp = (m) => (m && m.imported_at) || 0;
      if (!state.isView && stamp(res.steps_meta) !== stamp(state.stepsMeta)) { await loadSteps(); structural = true; }
      for (const it of [...state.parts, ...state.figs]) {
        const p = res.progress[it.key] || { owned: 0, found_exact: 0, found_alt: 0, updated_at: null, updated_by: null };
        const changed = ['owned', 'found_exact', 'found_alt'].some((k) => it[k] !== p[k]) || (p.members && JSON.stringify(p.members) !== JSON.stringify(it.members));
        if (changed) { Object.assign(it, p); const els = rowsOf(it.key); for (const el of els) paintRow(it, el); if ((state.hideDone && isDone(it)) || state.onlyOwned) structural = true; if (!els.length) structural = true; }
      }
      if (structural) { syncFilterUI(); render(); } else renderSummary();
    } catch (e) { if (isNetworkError(e)) { state.serverDown = true; updateNetBanner(); } }
  };

  // ---------- set loading ----------
  const loadSet = async () => {
    const data = await api(`${state.api}`);
    if (!data) return;
    state.set = data.set; state.rev = data.rev;
    state.parts = data.parts.map((p) => ({ ...p, kind: 'part' }));
    state.figs = data.minifigs.map((f) => ({ ...f, kind: 'minifig' }));
    for (const q of loadQueue()) { // pending offline taps still count
      const it = findItem(q.key); if (!it) continue;
      if ('value' in q) it[q.field] = Math.max(0, q.value); else it[q.field] = Math.max(0, it[q.field] + q.delta);
      it.updated_by = q.who || it.updated_by;
    }
    updateNetBanner();
    if (!state.bins) await loadBins();
    if (!state.isView) await loadSteps();
    $('#hdr-small').textContent = viewName();
    $('#hdr-title').textContent = state.set.name;
    document.title = `${state.set.name} · Lego Buyer`;
    if (state.isView) $('#btn-reload').hidden = true;
    syncFilterUI();
    render();
  };

  const loadSteps = async () => {
    try { const r = await api(`${state.api}/steps`); if (r) { state.steps = r.steps || []; state.stepsMeta = r.meta || null; state.stepsJob = r.job || null; } }
    catch { state.steps = []; state.stepsMeta = null; }
    watchStepsJob();
  };
  const reportText = (rep) => {
    if (!rep) return '';
    const un = Object.keys(rep.unmatched || {}).length; const over = Object.keys(rep.over || {}).length; const nis = Object.keys(rep.not_in_steps || {}).length;
    return `${rep.steps} steps · ${rep.pieces_in_steps} of ${rep.pieces_in_set} pieces placed · ${rep.lots_covered} of ${rep.lots_in_set} lots covered`
      + (rep.has_step_markers === false ? ' · the model has no step markers, so each sub-assembly is one step' : '')
      + (rep.remapped_elements ? ` · ${rep.remapped_elements} element id(s) resolved via Rebrickable` : '')
      + (un ? ` · ${un} part type(s) didn't match the inventory` : '') + (over ? ` · ${over} part(s) used more than the set has` : '') + (nis ? ` · ${nis} lot(s) never appear in a step` : '') + '.';
  };
  // A build-order import runs on the server (element-id lookups can take a minute); follow it.
  const watchStepsJob = () => {
    if (state._stepsWatch) { clearTimeout(state._stepsWatch); state._stepsWatch = null; }
    if (!state.stepsJob || state.stepsJob.state !== 'running') return;
    if (state.mode === 'build') renderBuildPanel();
    state._stepsWatch = setTimeout(async () => {
      try {
        const j = await api(`/api/jobs/${encodeURIComponent('steps:' + state.set.set_num)}`);
        state.stepsJob = j;
        if (j && j.state === 'running') { watchStepsJob(); return; }
        if (j && j.state === 'done') { $('#steps-status').textContent = reportText(j.report); toast('Build order ready'); }
        if (j && j.state === 'failed') { $('#steps-status').textContent = j.message || 'Build order import failed'; }
        const r = await api(`${state.api}/steps`); if (r) { state.steps = r.steps || []; state.stepsMeta = r.meta || null; }
        if (state.mode === 'build') { setMode('build'); } else renderSummary();
      } catch (e) { watchStepsJob(); }
    }, 2500);
  };

  const pdfOrder = () => localStorage.getItem('lb_pdf_order') || 'color';
  const syncFilterUI = () => {
    $('#pdf-order').value = pdfOrder(); $('#bucket-cost').value = bucketCost();
    $('#f-spares').checked = !!state.set.include_spares;
    $('#f-minifigs').checked = !!state.set.include_minifigs;
    $('#f-count-alt').checked = !!state.set.count_alt;
    $('#f-hide-done').checked = state.hideDone;
    $('#f-hide-owned').checked = state.onlyOwned;
    const n = [state.set.include_spares, state.set.include_minifigs, !state.set.count_alt, !state.hideDone, state.onlyOwned].filter(Boolean).length;
    $('#filter-count').hidden = n === 0; $('#filter-count').textContent = n;
    $('#link-pdf').href = `${state.page}/checklist.pdf?mode=${state.mode === 'have' ? 'have' : 'trip'}&order=${pdfOrder()}`;
    $('#link-print').href = `${state.page}/checklist?mode=${state.mode === 'have' ? 'have' : 'trip'}&order=${pdfOrder()}`;
  };

  const saveSetting = async (patch) => {
    const res = await api(`${state.api}/settings`, { method: 'POST', body: JSON.stringify(patch) });
    if (!res) return;
    state.set = res.set; state.rev = res.rev; syncFilterUI(); render();
  };

  // ---------- buy plan ----------
  const money = (n) => `$${(n || 0).toFixed(2)}`;
  const renderBuyPlan = async () => {
    if (state.mode !== 'buy' || !state.setNum) return;
    let plan; try { plan = await api(`${state.api}/buyplan`); } catch { return; }
    if (!plan) return;
    const el = $('#buy-summary'); const L = plan.lego;
    const tierCard = (name, t) => {
      if (!t) return `<div class="tier"><h3>${name} <span>$0.00</span></h3><small>nothing needed from this list</small></div>`;
      const pct = Math.min(100, (t.subtotal / t.min) * 100);
      const verdict = t.fee ? `<span class="warn">$${t.fee.toFixed(2)} service fee</span> · add ${money(t.short)} more to waive it` : `<span class="ok">no service fee</span>`;
      return `<div class="tier"><h3>${name} <span>${money(t.subtotal)}</span></h3><small>${t.lots} lots · ${t.pieces} pieces · ${name === 'Bestseller' ? 'ships from the US in days' : 'ships from Denmark, up to ~4 weeks'}</small>
        <div class="bar"><div class="bar-fill" style="width:${pct}%"></div></div><small>${verdict}</small></div>`;
    };
    const ship = L.shipping ? `<span class="warn">${money(L.shipping)} shipping</span> · ${money(L.free_ship_short)} short of free shipping (sets count too)` : `<span class="ok">free shipping</span>`;
    // Priced lots whose Bestseller/Standard category LEGO did not give us: say so instead of showing two empty boxes.
    const U = L.unknown && L.unknown.lots ? L.unknown : null;
    const unknownCard = U ? `<div class="tier tier-unknown"><h3>Category unknown <span>${money(U.subtotal)}</span></h3>
      <small>${U.lots} lots · ${U.pieces} pieces. LEGO gave a price for these but not whether each is Bestseller or Standard, so they are in neither box and their service fees can't be worked out yet.
      Tap <b>Re-check all</b> to ask again, or tap “tier?” on a part to set it by hand.</small></div>` : '';
    const noId = plan.unpriced.filter((i) => !i.element_id).length, toCheck = plan.unpriced.length - noId;
    el.innerHTML = `
      <div class="tiers">${tierCard('Bestseller', L.tiers.Bestseller)}${tierCard('Standard', L.tiers.Standard)}${unknownCard}</div>
      <div class="buy-total"><span>Parts <b>${money(L.subtotal)}</b></span><span>Fees <b>${U ? `${money(L.service_fees)}+` : money(L.service_fees)}</b></span><span>${ship}</span><span>Total <b>${money(L.total)}${U ? '+' : ''}</b></span></div>
      ${U ? '<p class="hint warn-text">Fees and total are a minimum: up to $7 per category may be added once the categories are known.</p>' : ''}
      <p class="hint">${plan.not_sold_by_lego.length} lot${plan.not_sold_by_lego.length === 1 ? '' : 's'} not sold by LEGO · see “Where to buy” below${toCheck ? ` · ${toCheck} not checked yet` : ''}${noId ? ` · ${noId} can't be checked (no LEGO element id)` : ''}</p>`;
  };
  const cycleTier = async (eid, cur) => {
    const next = cur === 'Bestseller' ? 'Standard' : cur === 'Standard' ? '' : 'Bestseller';
    try {
      await api('/api/tier', { method: 'POST', body: JSON.stringify({ element_id: eid, tier: next }) });
      for (const it of state.parts) if (it.element_id === eid) { it.tier = next || null; it.tier_manual = next || null; for (const el of rowsOf(it.key)) paintPrice(it, el); }
      renderBuyPlan(); renderSourcing();
    } catch (e) { toast(e.message); }
  };

  // ---------- sourcing (LEGO vs marketplace) ----------
  // A shipping figure the user typed for this list; blank means "work it out" (imported cart, else the default).
  const srcIdent = () => state.isView ? `v:${viewKeys}` : state.setNum;
  const shipEst = () => { let v = null; try { v = localStorage.getItem('lb_ship:' + srcIdent()); } catch {} return v == null || v === '' ? null : Number(v); };
  // Chrome on Android can refuse to upload a picked file ("Failed to fetch") when the file's details
  // changed after it was chosen; reading it into memory first avoids that.
  const inMemory = async (f) => new File([await f.arrayBuffer()], f.name, { type: f.type || 'application/octet-stream' });
  let srcData = null;
  let basketOpen = false;
  const renderSourcing = async () => {
    if (state.mode !== 'buy' || !state.setNum) return;
    const ident = state.isView ? `v:${viewKeys}` : state.setNum;
    const typed = shipEst();
    // "What if" for LEGO, remembered per list: a cash-back percentage, and fees + shipping waived.
    let off = 0, free = false; try { off = Number(localStorage.getItem('lb_lego_off:' + srcIdent())) || 0; free = localStorage.getItem('lb_lego_free:' + srcIdent()) === '1'; } catch {}
    $('#lego-off').value = off || ''; $('#lego-free').checked = free;
    const qs = [typed == null ? '' : `ship=${typed}`, off ? `lego_off=${off}` : '', free ? 'lego_free=1' : ''].filter(Boolean).join('&');
    try { srcData = await api(`/api/sourcing/${ident}${qs ? `?${qs}` : ''}`); } catch (e) { $('#src-status').textContent = e.message; return; }
    if (!srcData) return;
    const SH = srcData.shipping || {};
    $('#ship-est').value = typed == null ? '' : typed;
    $('#ship-est').placeholder = SH.cart ? 'cart' : String(SH.default ?? 5);
    $('#ship-hint').textContent = typed != null ? 'Your figure is used for every estimate; clear the box to go back to automatic.'
      : SH.cart ? `Blank = taken from your imported cart (${money(SH.cart.total)} across ${SH.cart.stores} stores; a split that needs fewer of those stores pays only for the ones it needs).`
      : `Blank = ${money(SH.default)} for one order. Import a BrickOwl cart below for real store prices and shipping.`;
    const box = $('#scenarios'); box.replaceChildren();
    const best = srcData.scenarios.find((s) => !s.incomplete) || srcData.scenarios[0];
    const chosenName = localStorage.getItem('lb_scenario:' + ident) || best.name;
    const chosen = srcData.scenarios.find((s) => s.name === chosenName) || best;
    state.chosen = { lego: new Set(chosen.lego_keys), market: new Set(chosen.market_keys) };
    for (const sc of srcData.scenarios) {
      const d = document.createElement('div'); d.className = 'scenario' + (sc === best ? ' best' : '') + (sc === chosen ? ' chosen' : '');
      const L = sc.lego; const M = sc.market;
      const stores = sc.imported ? `<div class="stores">${sc.stores.map((st) => `${st.name}: ${money(st.subtotal)} + ${money(st.shipping)} ship`).join(' · ')}${sc.url ? ` · <a href="${sc.url}" target="_blank" rel="noopener">open</a>` : ''} · <a href="#" data-delcart="${sc.cart_id}">remove</a></div>` : '';
      const names = (M.unpriced_names || []).join('; ');
      const shipNote = sc.imported ? '' : M.shipping_from === 'cart' ? ` — ${M.stores} store${M.stores === 1 ? '' : 's'} at your imported cart's rates` : M.shipping_from === 'user' ? ' — your figure' : M.shipping_from === 'default' ? ' — flat estimate, real carts usually cost more' : '';
      const feeNote = L && L.unknown && L.unknown.lots && !L.waived ? '+ (categories unknown)' : '';
      const legoLine = !L ? '<span>LEGO: nothing</span>'
        : `<span>LEGO: ${money(L.subtotal)} parts${L.cashback ? ` − ${money(L.cashback)} cash back` : ''}${L.waived ? ', fees and shipping assumed waived' : ` + ${money(L.service_fees)}${feeNote} fees + ${money(L.shipping)} ship`} (${sc.lego_keys.length} lots)</span>`;
      // The LEGO basket for the mixed plan: what to buy there and what each line saves.
      let basket = '';
      if (sc.lego_detail && sc.lego_detail.length) {
        const esc = (t) => String(t).replace(/[&<>]/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[ch]));
        const cents = (v) => (v < 0.1 ? `$${v.toFixed(3)}` : money(v));
        const rowsHtml = sc.lego_detail.map((d) => `<li><b>${d.qty}×</b> ${esc(d.name)} — LEGO ${cents(d.lego)}${d.market != null ? ` vs ${cents(d.market)}` : ' (no marketplace price)'}${d.drops_store ? ` · moved so <i>${esc(d.drops_store)}</i> isn't needed` : d.saving != null ? ` · saves ${money(d.saving)}` : ''}</li>`).join('');
        const dropped = (sc.stores_dropped || []).map((x) => `${esc(x.store)} (${money(x.shipping)} shipping)`).join(', ');
        basket = `<details class="basket"><summary>What to buy from LEGO (${sc.lego_detail.length} lots)</summary>${dropped ? `<p>Stores no longer needed: ${dropped}.</p>` : ''}<ul>${rowsHtml}</ul></details>`;
      }
      d.innerHTML = `<h3><span>${sc.name}${sc === best ? ' · cheapest' : ''}</span><b>${sc.incomplete ? 'from ' : ''}${money(sc.total)}${feeNote ? '+' : ''}</b></h3><small>${sc.note}${sc.incomplete ? ` <b>Incomplete:</b> ${sc.market.unpriced} marketplace lot(s) have no price yet, so this is only a floor${names ? `: ${names}${M.unpriced > (M.unpriced_names || []).length ? '…' : ''}` : ''}.` : ''}</small>
        <div class="lines">
          ${legoLine}
          <span>Marketplace: ${money(M.parts)} parts + ${money(M.shipping)} ship${shipNote} (${M.lots} lots${M.store_lots && M.store_lots !== M.lots ? `, bought as ${M.store_lots} store lots` : ''}${M.unpriced ? `, ${M.unpriced} unpriced` : ''})</span>
        </div>${stores}${basket}`;
      d.querySelector('[data-delcart]')?.addEventListener('click', async (e) => { e.preventDefault(); e.stopPropagation(); if (confirm('Remove this imported cart?')) { await api(`/api/sourcing/${ident}/carts?id=${sc.cart_id}`, { method: 'DELETE' }); renderSourcing(); } });
      const bk = d.querySelector('.basket');
      if (bk) { // opening the list must not count as choosing the scenario, and should survive a redraw
        bk.open = basketOpen;
        bk.addEventListener('click', (e) => e.stopPropagation());
        bk.addEventListener('toggle', () => { basketOpen = bk.open; });
      }
      d.addEventListener('click', () => { localStorage.setItem('lb_scenario:' + ident, sc.name); renderSourcing(); render(); });
      box.appendChild(d);
    }
    const j = srcData.bl_job;
    $('#src-status').textContent = SH.cart
      ? `Marketplace prices and shipping below come from your imported BrickOwl cart “${SH.cart.name}”${SH.cart.unmatched_lots ? ` (${SH.cart.unmatched_lots} of its lots could not be matched to a part)` : ''}; parts it doesn't cover fall back to the BrickLink price guide.`
      : !srcData.bricklink_configured
      ? 'No BrickLink API keys yet: marketplace prices are unknown, so the comparison only counts LEGO. Add BRICKLINK_* keys to /etc/lego-buyer.env to enable (free with a BrickLink account).'
      : j.state === 'running' ? `Checking BrickLink… ${j.done} / ${j.total}`
      : srcData.unpriced_bl ? `${srcData.unpriced_bl} parts have no BrickLink price yet — tap Check BrickLink prices.`
      : `Marketplace prices: real BrickOwl lot prices where a cart page was imported (BO on the cards), otherwise the BrickLink price guide (new, current listings). Tap a scenario to choose it; cards show which side each part landed on.`;
    $('#btn-bl-prices').disabled = !srcData.bricklink_configured || j.state === 'running';
    const mk = chosen.market_keys;
    $('#link-bl-xml').href = `/api/sourcing/${ident}/wanted.xml?keys=${encodeURIComponent(mk.join(','))}`;
    $('#link-export').href = `/api/sourcing/${ident}/export.json`;
    // Pick a Brick upload files (elementId,quantity; 200 different pieces per file): the LEGO side of the
    // chosen plan, and the whole list for seeing what LEGO stocks at all.
    const pab = $('#pab-links'); pab.replaceChildren();
    const elOf = new Map(srcData.items.filter((i) => /^\d+$/.test(String(i.element_id || ''))).map((i) => [i.key, String(i.element_id)]));
    const pabFiles = (label, keys, all) => {
      const n = new Set(keys.map((k) => elOf.get(k)).filter(Boolean)).size;
      const files = Math.ceil(n / 200);
      for (let f = 1; f <= files; f++) {
        const a = document.createElement('a'); a.className = 'btn ghost'; a.setAttribute('download', '');
        a.href = `/api/sourcing/${ident}/pick-a-brick.csv?${all ? '' : `keys=${encodeURIComponent(keys.join(','))}&`}part=${f}`;
        const inFile = f < files ? 200 : n - 200 * (files - 1);
        a.textContent = `Pick a Brick file: ${label} (${files > 1 ? `file ${f} of ${files}, ` : ''}${inFile} lot${inFile === 1 ? '' : 's'})`;
        pab.appendChild(a);
      }
      return n;
    };
    pabFiles('LEGO side of this plan', chosen.lego_keys, false);
    pabFiles('whole list', srcData.items.map((i) => i.key), true);
    const noEl = srcData.items.length - srcData.items.filter((i) => elOf.has(i.key)).length;
    $('#pab-hint').hidden = !pab.children.length;
    $('#pab-hint').dataset.base = $('#pab-hint').dataset.base || $('#pab-hint').innerHTML;
    $('#pab-hint').innerHTML = $('#pab-hint').dataset.base + (noEl ? ` ${noEl} lot${noEl === 1 ? ' has' : 's have'} no LEGO element id and ${noEl === 1 ? 'is' : 'are'} left out.` : '');
    $('#btn-bo-push').disabled = mk.length === 0;
    $('#btn-bo-push').textContent = `Send ${mk.length} marketplace lot${mk.length === 1 ? '' : 's'} to a BrickOwl wishlist`;
    const bp = srcData.bo_push;
    if (bp.state === 'done') $('#bo-status').innerHTML = `Wishlist ready on BrickOwl: <a href="${bp.url}" target="_blank" rel="noopener">open it</a> and use BrickOwl's “Buy” to build the cart.${bp.problems && bp.problems.length ? ` ${bp.problems.length} lot(s) couldn't be added.` : ''}`;
    else if (bp.state === 'running') $('#bo-status').textContent = `Sending to BrickOwl… ${bp.done} / ${bp.total}`;
    else if (bp.state === 'failed') $('#bo-status').textContent = bp.message;
    else if (srcData.bo_skipped.length) $('#bo-status').textContent = `${srcData.bo_skipped.length} lot(s) have no BrickOwl ID on Rebrickable and would be left out of the wishlist.`;
    else $('#bo-status').textContent = '';
    state._fromSourcing = true; render(); state._fromSourcing = false;
  };
  let srcTimer = null;
  const watchJob = (check) => { clearInterval(srcTimer); srcTimer = setInterval(async () => { await renderSourcing(); if (check()) { clearInterval(srcTimer); await loadSet(); } }, 2000); };

  let priceTimer = null;
  const watchPriceJob = () => {
    clearInterval(priceTimer);
    priceTimer = setInterval(async () => {
      let j; try { j = await api(`${state.api}/prices`); } catch { return; }
      if (!j) return;
      const st = $('#price-status');
      if (j.state === 'running') { st.textContent = `Checking lego.com… ${j.done} / ${j.total}${j.errors ? ` (${j.errors} failed)` : ''}`; return; }
      clearInterval(priceTimer); $('#btn-prices').disabled = false; $('#btn-prices-force').disabled = false;
      if (j.state === 'failed') st.textContent = j.message || 'Price check failed.';
      else if (j.state === 'done') st.textContent = `Checked ${j.done} elements${j.not_sold ? ` · ${j.not_sold} not sold by LEGO` : ''}${j.no_tier ? ` · ${j.no_tier} priced without a Bestseller/Standard category${j.tier_error ? ` (LEGO's price API said: ${j.tier_error})` : ''}` : ''}${j.errors ? ` · ${j.errors} failed (${j.last_error})` : ''}.`;
      await loadSet(); renderBuyPlan();
    }, 1500);
  };
  const startPrices = async (force) => {
    $('#btn-prices').disabled = true; $('#btn-prices-force').disabled = true;
    $('#price-status').textContent = 'Starting…';
    try { await api(`${state.api}/prices`, { method: 'POST', body: JSON.stringify({ force }) }); watchPriceJob(); }
    catch (e) { toast(e.message); $('#btn-prices').disabled = false; $('#btn-prices-force').disabled = false; }
  };

  // ---------- exports ----------
  const buyList = () => visibleItems().filter((i) => remaining(i) > 0 && i.kind === 'part');
  const blXml = () => {
    const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
    const items = buyList().map((i) => {
      const bl = (i.external_ids && i.external_ids.part && i.external_ids.part.BrickLink || [])[0] || i.part_num;
      const blc = (i.external_ids && i.external_ids.color && i.external_ids.color.BrickLink && i.external_ids.color.BrickLink.ext_ids || [])[0];
      return `<ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>${esc(bl)}</ITEMID>${blc != null ? `<COLOR>${blc}</COLOR>` : ''}<MINQTY>${remaining(i)}</MINQTY><CONDITION>N</CONDITION></ITEM>`;
    });
    return `<INVENTORY>\n${items.join('\n')}\n</INVENTORY>`;
  };
  const csv = () => ['part_num,color,color_id,element_id,qty_to_buy,name']
    .concat(buyList().map((i) => [i.part_num, `"${i.color_name}"`, i.color_id, i.element_id || '', remaining(i), `"${(i.part_name || '').replace(/"/g, '""')}"`].join(',')))
    .join('\n');
  const copy = async (text, what) => {
    try { await navigator.clipboard.writeText(text); toast(`${what} copied`); }
    catch { prompt(`Copy this ${what}:`, text); }
  };

  // ---------- wiring ----------
  const setMode = (m) => {
    if (m === 'parts') m = localStorage.getItem('lb_sub') || 'have';
    if (m === 'build' && state.isView) m = 'have';
    state.mode = m; localStorage.setItem('lb_mode', m);
    if (m === 'have' || m === 'trip') localStorage.setItem('lb_sub', m);
    const stage = m === 'have' || m === 'trip' ? 'parts' : m;
    $$('.stage').forEach((b) => b.classList.toggle('active', b.dataset.mode === stage));
    $('#subtabs').hidden = stage !== 'parts';
    $$('.subtab').forEach((b) => b.classList.toggle('active', b.dataset.sub === m));
    $('#sort').closest('.sort').hidden = m === 'build' && state.steps.length > 0;
    state.sort = sortFor(m); $('#sort').value = state.sort;
    if (state.set) { syncFilterUI(); render(); }
  };

  const waitJob = (name) => new Promise((resolve) => {
    const t = setInterval(async () => {
      const j = await api(`/api/jobs/${name}`).catch(() => null);
      if (!j || j.state === 'running') { const el = $(name.startsWith('import:pl-') ? '#pl-status' : '#wl-status'); if (j && el) el.textContent = `Importing… ${j.done} / ${j.total} lots (Rebrickable allows about one lookup a second)`; return; }
      clearInterval(t); resolve(j);
    }, 1500);
  });
  const initHome = async () => {
    const picks = $$('.pick');
    // The lists ticked, in the order they were ticked (finds are credited in that order). The boxes
    // themselves are the truth: coming back to this page the browser restores their ticks without
    // telling us, so the order is rebuilt from them every time instead of only following taps.
    let order = [];
    const sync = () => {
      const ticked = picks.filter((c) => c.checked).map((c) => c.value);
      order = order.filter((v) => ticked.includes(v)).concat(ticked.filter((v) => !order.includes(v)));
      $('#btn-combine').disabled = order.length < 2; $('#btn-combine').textContent = order.length < 2 ? 'Open selected together' : `Open ${order.length} together`;
    };
    picks.forEach((c) => c.addEventListener('change', () => { if (c.checked && !order.includes(c.value)) order.push(c.value); sync(); }));
    $('#btn-combine').addEventListener('click', () => { sync(); if (order.length >= 2) location.href = `/v/${order.join(',')}`; });
    window.addEventListener('pageshow', sync);
    sync();
    // Minifigure matches to choose from, under whichever box found them.
    const showCands = (cands, box, st) => {
      box.replaceChildren();
      for (const c of cands) {
        const b = document.createElement('button'); b.type = 'button'; b.className = 'cand';
        b.innerHTML = `<img alt="" src="${c.img_url || ''}" onerror="this.style.visibility='hidden'"><div><b></b><small>${c.fig_num} · ${c.num_parts || '?'} parts${c.match != null ? ` · ${Math.round(c.match * 100)}% name match` : ''}</small></div>`;
        b.querySelector('b').textContent = c.name || c.fig_num;
        b.addEventListener('click', async () => {
          st.textContent = `Loading ${c.fig_num} from Rebrickable…`; box.hidden = true;
          try { const res = await api('/api/sets', { method: 'POST', body: JSON.stringify({ set_num: c.fig_num }) }); if (res) location.href = `/s/${res.set.set_num}`; }
          catch (e) { st.textContent = e.message; }
        });
        box.appendChild(b);
      }
      box.hidden = false;
    };
    const figGo = async () => {
      const q = $('#fig-input').value.trim();
      console.log('minifig find clicked:', JSON.stringify(q));
      if (!q) { $('#fig-status').textContent = 'Type an ID or a name first.'; return; }
      $('#btn-fig').disabled = true; $('#fig-status').textContent = 'Looking up…'; const box = $('#fig-cands'); box.hidden = true; box.replaceChildren();
      try {
        const r = await api(`/api/minifigs/resolve?q=${encodeURIComponent(q)}`);
        if (!r) return;
        const src = r.source || {};
        if (!r.candidates.length) {
          const numeric = /^\d{5,8}$/.test(q) && !src.name;
          $('#fig-status').textContent = numeric
            ? `Couldn't read BrickOwl item ${q} (${r.notes.join('; ')}). Type the figure's name or its BrickLink ID (e.g. sw0445) instead — or ask BrickOwl to enable catalog access on your API key, which also lets the app read item numbers.`
            : `No matching minifigure on Rebrickable${src.name ? ` for “${src.name}”` : ''}.${r.notes.length ? ' ' + r.notes.join(' · ') : ''}`;
          return;
        }
        $('#fig-status').textContent = r.candidates.length === 1 ? (src.name ? `BrickOwl: ${src.name}. Tap to add.` : 'Tap to add.') : `${r.candidates.length} matches${src.name ? ` for “${src.name}”` : ''} — tap the right one.`;
        showCands(r.candidates, box, $('#fig-status'));
      } catch (e) { console.error('minifig find failed', e); $('#fig-status').textContent = 'Lookup failed: ' + e.message; }
      finally { $('#btn-fig').disabled = false; }
    };
    $('#btn-fig').addEventListener('click', figGo);
    $('#fig-input').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); figGo(); } });
    const plSel = $('#pl-select');
    const fillPartlists = async () => {
      try {
        const r = await api('/api/partlists');
        plSel.innerHTML = '';
        if (!r || !r.partlists.length) { plSel.innerHTML = '<option value="">No bundled parts lists in this build</option>'; return; }
        let running = null;
        for (const p of r.partlists) {
          const o = document.createElement('option'); o.value = p.slug;
          const st = p.job && p.job.state === 'running' ? ` — importing ${p.job.done}/${p.job.total}` : p.imported ? ' — imported' : '';
          o.textContent = `${p.name} (${p.num_parts} pieces, ${p.lots} lots)${st}`; plSel.appendChild(o);
          if (p.job && p.job.state === 'running') running = p;
        }
        $('#btn-import-pl').disabled = false;
        const dl = $('#set-suggest'); dl.replaceChildren();
        for (const p of r.partlists) { const o = document.createElement('option'); o.value = p.name; o.label = `Parts list · ${p.num_parts} pieces`; dl.appendChild(o); }
        if (running) $('#more-add').open = true;
        if (running) { $('#pl-status').textContent = `Importing ${running.name}… ${running.job.done} / ${running.job.total}`; setTimeout(fillPartlists, 3000); }
      } catch (e) { plSel.innerHTML = `<option value="">${e.message}</option>`; }
    };
    fillPartlists();
    $('#btn-import-pl').addEventListener('click', async () => {
      const slug = plSel.value; if (!slug) return;
      $('#btn-import-pl').disabled = true; $('#pl-status').textContent = 'Starting import… one Rebrickable lookup per lot, so a big list takes a few minutes.';
      try {
        await api('/api/partlists', { method: 'POST', body: JSON.stringify({ slug }) });
        const j = await waitJob(`import:pl-${slug}`);
        if (j.state === 'failed') { $('#pl-status').textContent = j.message || 'Import failed'; $('#btn-import-pl').disabled = false; return; }
        location.href = `/s/pl-${slug}`;
      } catch (e) { $('#pl-status').textContent = e.message; $('#btn-import-pl').disabled = false; }
    });
    $('#btn-import-csv').addEventListener('click', async () => {
      const f = $('#csv-file').files[0], st = $('#csv-status');
      if (!f) { st.textContent = 'Choose the CSV file first.'; return; }
      $('#btn-import-csv').disabled = true; st.textContent = 'Starting import… one Rebrickable lookup per lot.';
      try {
        // Sent as text, not as a file upload: see inMemory above.
        let text; try { text = await f.text(); } catch (e) { throw new Error(`Couldn't read that file (${e.message}). Try choosing it again.`); }
        let j = await api('/api/csvlists', { method: 'POST', body: JSON.stringify({ name: $('#csv-name').value.trim(), filename: f.name, text }) });
        const name = `import:${j.set_num}`;
        while (j.state === 'running') {
          st.textContent = `Importing… ${j.done} / ${j.total} lots (Rebrickable allows about one lookup a second)`;
          await new Promise((res) => setTimeout(res, 1500));
          j = await api(`/api/jobs/${name}`);
        }
        if (j.state === 'failed') throw new Error(j.message || 'Import failed');
        location.href = `/s/${name.slice(7)}`;
      } catch (e) { st.textContent = e.message; $('#btn-import-csv').disabled = false; }
    });
    const sel = $('#wl-select');
    try {
      const r = await api('/api/brickowl/wishlists');
      sel.innerHTML = '';
      if (!r || !r.wishlists.length) { sel.innerHTML = '<option value="">No wishlists on your BrickOwl account</option>'; return; }
      for (const w of r.wishlists) { const o = document.createElement('option'); o.value = w.wishlist_id; o.textContent = `${w.name}${w.count ? ` (${w.count} lots)` : ''}`; sel.appendChild(o); }
      $('#btn-import-wl').disabled = false;
    } catch (e) { sel.innerHTML = `<option value="">${e.message}</option>`; }
    $('#btn-import-wl').addEventListener('click', async () => {
      const wid = sel.value; if (!wid) return;
      $('#btn-import-wl').disabled = true; $('#wl-status').textContent = 'Starting import…';
      try {
        await api('/api/brickowl/import', { method: 'POST', body: JSON.stringify({ wishlist_id: wid }) });
        const j = await waitJob(`import:bo-${wid}`);
        if (j.state === 'failed') { $('#wl-status').textContent = j.message || 'Import failed'; $('#btn-import-wl').disabled = false; return; }
        location.href = `/s/bo-${wid}`;
      } catch (e) { $('#wl-status').textContent = e.message; $('#btn-import-wl').disabled = false; }
    });
  };

  const init = () => {
    $('#btn-who').textContent = state.who || ensureWho();
    $('#btn-who').addEventListener('click', askName);
    $('#btn-switch').addEventListener('click', () => (location.href = '/'));

    // Home
    $('#load-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const v = $('#set-input').value.trim(); if (!v) return;
      const st = $('#load-status'), box = $('#load-cands'); box.hidden = true; box.replaceChildren();
      $('#btn-load').disabled = true; st.textContent = 'Looking it up…';
      try {
        const res = await api('/api/sets', { method: 'POST', body: JSON.stringify({ set_num: v }) });
        if (!res) return;
        if (res.set) { location.href = `/s/${res.set.set_num}`; return; }
        if (res.job) {
          // An import that takes a while: a bundled list or inventory, a B-model read from Rebrickable's website, a wishlist.
          let j = res.job; const setNum = j.set_num, name = `import:${setNum}`;
          while (j.state === 'running') {
            st.textContent = j.phase === 'site' ? "Not in Rebrickable's API; reading its page on rebrickable.com…"
              : `Importing… ${j.done} / ${j.total} lots (Rebrickable allows about one lookup a second)`;
            await new Promise((r) => setTimeout(r, 1500));
            j = await api(`/api/jobs/${name}`);
          }
          if (j.state === 'failed') throw new Error((j.message || 'Import failed') + (/-[bs]\d+$/i.test(setNum) ? ' You can still add it from its parts CSV under “More ways to add a list”.' : ''));
          location.href = `/s/${setNum}`;
          return;
        }
        if (res.candidates) {
          const src = res.source || {}, n = res.candidates.length;
          st.textContent = `${res.tried_set ? `No set numbered ${v} on Rebrickable. ` : ''}${n === 1 ? 'One minifigure matches' : `${n} minifigures match`}${src.name ? ` “${src.name}”` : ''} — tap ${n === 1 ? 'it' : 'the right one'} to add.`;
          showCands(res.candidates, box, st);
        }
      } catch (err) { st.textContent = err.message; }
      finally { $('#btn-load').disabled = false; }
    });
    $$('[data-del]').forEach((b) => b.addEventListener('click', async () => {
      if (!confirm(`Remove ${b.dataset.del} and all its counts?`)) return;
      await api(`/api/sets/${b.dataset.del}`, { method: 'DELETE' }); location.reload();
    }));

    if (!state.setNum) {
      $('#home').hidden = false; $('#btn-switch').hidden = true; $('#btn-reload').hidden = true;
      initHome();
      return;
    }
    $('#workspace').hidden = false;

    $('#btn-reload').addEventListener('click', async () => {
      const wl = state.set && state.set.kind === 'wishlist';
      const pl = state.set && state.set.kind === 'partlist';
      if (!confirm(wl ? 'Re-import this wishlist from BrickOwl? Your counts are kept.' : pl ? 'Re-import this parts list (looks every element up on Rebrickable again)? Your counts are kept.' : 'Re-fetch this set from Rebrickable? Your counts are kept.')) return;
      toast('Reloading…', 6000);
      try {
        const r = await api('/api/sets', { method: 'POST', body: JSON.stringify({ set_num: state.setNum }) });
        if (r && r.job) { await waitJob(`import:${state.setNum}`); }
        await loadSet(); toast('Refreshed');
      } catch (e) { toast(e.message); }
    });
    $$('.stage').forEach((b) => b.addEventListener('click', () => setMode(b.dataset.mode)));
    $$('.subtab').forEach((b) => b.addEventListener('click', () => setMode(b.dataset.sub)));
    if (state.isView) $('#stage-build').hidden = true;

    // Build mode
    $('#btn-build-start').addEventListener('click', async () => {
      if (!confirm('Start build mode? Every part not yet counted is marked as owned; you then mark what turns out to be missing as you build.')) return;
      try {
        const r = await api(`${state.api}/build_start`, { method: 'POST', body: JSON.stringify({ who: ensureWho() }) });
        if (!r) return;
        state.rev = -1; await loadSet(); toast(`Build mode on · ${r.marked} lots marked owned`);
      } catch (e) { toast(e.message); }
    });
    $('#btn-build-reset').addEventListener('click', async () => {
      const items = visibleItems(); const miss = sum(items, missing); const lots = items.filter((i) => missing(i) > 0).length;
      const what = miss ? `The ${miss} piece${miss === 1 ? '' : 's'} in ${lots} lot${lots === 1 ? '' : 's'} now marked missing or still needed will count as have` : 'Every part will count as have';
      if (!confirm(`Start this set over in build mode?\n\n${what}, trip counts are cleared, and the build goes back to step 1. You then mark what is really missing as you build.\n\nThis can't be undone.`)) return;
      try {
        const r = await api(`${state.api}/build_start`, { method: 'POST', body: JSON.stringify({ who: ensureWho(), reset: true }) });
        if (!r) return;
        state.rev = -1; await loadSet(); toast(`Started over · all ${r.marked} lots marked as have`, 5000);
        if (state.steps.length) scrollToStep(currentSeq());
      } catch (e) { toast(e.message); }
    });
    $('#btn-build-jump').addEventListener('click', () => scrollToStep(currentSeq()));
    $('#b-hide-past').addEventListener('change', (e) => { state.hidePast = e.target.checked; localStorage.setItem('lb_hide_past', state.hidePast ? '1' : '0'); render(); });
    $('#b-only-missing').addEventListener('change', (e) => { state.onlyMissing = e.target.checked; localStorage.setItem('lb_only_missing', state.onlyMissing ? '1' : '0'); render(); });
    $('#steps-upload').addEventListener('click', async () => {
      const f = $('#steps-file').files[0];
      if (!f) { $('#steps-status').textContent = 'Choose an .ldr, .mpd or .json file first.'; return; }
      const fd = new FormData();
      try { fd.append('file', await inMemory(f)); } catch (e) { $('#steps-status').textContent = `Couldn't read that file (${e.message}). Try choosing it again.`; return; }
      $('#steps-status').textContent = 'Importing…'; $('#steps-upload').disabled = true;
      try {
        const r = await fetch(`${state.api}/steps`, { method: 'POST', body: fd });
        const j = await r.json();
        if (!r.ok) { $('#steps-status').textContent = j.error || 'Import failed'; return; }
        $('#steps-file').value = '';
        $('#steps-status').textContent = 'Importing… matching parts to the inventory (this can take a minute).';
        state.stepsJob = j.job; watchStepsJob();
      } catch (e) { $('#steps-status').textContent = e.message; }
      finally { $('#steps-upload').disabled = false; }
    });
    $('#steps-delete').addEventListener('click', async () => {
      if (!confirm('Forget the imported build order? Your missing marks are kept.')) return;
      await api(`${state.api}/steps`, { method: 'DELETE' }); state.rev = -1; await loadSet(); setMode('build');
    });
    $('#search').addEventListener('input', (e) => { state.search = e.target.value; render(); });
    $('#sort').value = state.sort;
    $('#sort').addEventListener('change', (e) => { state.sort = e.target.value; try { localStorage.setItem('lb_sort:' + state.mode, state.sort); } catch {} render(); });
    $('#btn-filters').addEventListener('click', () => { $('#filters').hidden = !$('#filters').hidden; });
    $('#f-hide-done').addEventListener('change', (e) => { state.hideDone = e.target.checked; localStorage.setItem('lb_hide_done', state.hideDone ? '1' : '0'); syncFilterUI(); render(); });
    $('#f-hide-owned').addEventListener('change', (e) => { state.onlyOwned = e.target.checked; localStorage.setItem('lb_only_owned', state.onlyOwned ? '1' : '0'); syncFilterUI(); render(); });
    $('#f-spares').addEventListener('change', (e) => saveSetting({ include_spares: e.target.checked }));
    $('#f-minifigs').addEventListener('change', (e) => saveSetting({ include_minifigs: e.target.checked }));
    $('#f-count-alt').addEventListener('change', (e) => saveSetting({ count_alt: e.target.checked }));
    $('#btn-reset-trip').addEventListener('click', async () => {
      if (!confirm('Reset all Exact/Alt store counts for this set? Owned counts are kept.')) return;
      await api(`${state.api}/reset`, { method: 'POST', body: JSON.stringify({ fields: ['found_exact', 'found_alt'] }) });
      state.rev = -1; await loadSet(); toast('Trip counts reset');
    });
    $('#pdf-order').addEventListener('change', (e) => { localStorage.setItem('lb_pdf_order', e.target.value); syncFilterUI(); });
    $('#bucket-cost').addEventListener('change', (e) => { localStorage.setItem('lb_bucket', String(Math.max(0, Number(e.target.value) || 0))); renderSummary(); });
    $('#btn-finish').addEventListener('click', finishTrip);
    $('#btn-prices').addEventListener('click', () => startPrices(false));
    $('#lego-off').addEventListener('change', (e) => { try { localStorage.setItem('lb_lego_off:' + srcIdent(), String(Math.min(90, Math.max(0, Number(e.target.value) || 0)))); } catch {} renderSourcing(); });
    $('#lego-free').addEventListener('change', (e) => { try { localStorage.setItem('lb_lego_free:' + srcIdent(), e.target.checked ? '1' : '0'); } catch {} renderSourcing(); });
    $('#ship-est').addEventListener('change', (e) => {
      const raw = e.target.value.trim();
      try { if (raw === '') localStorage.removeItem('lb_ship:' + srcIdent()); else localStorage.setItem('lb_ship:' + srcIdent(), String(Math.max(0, Number(raw) || 0))); } catch {}
      renderSourcing();
    });
    $('#btn-bl-prices').addEventListener('click', async () => {
      const ident = state.isView ? `v:${viewKeys}` : state.setNum;
      try { await api(`/api/sourcing/${ident}/bricklink`, { method: 'POST', body: JSON.stringify({}) }); watchJob(() => srcData && srcData.bl_job.state !== 'running'); }
      catch (e) { toast(e.message, 6000); }
    });
    $('#btn-bo-push').addEventListener('click', async () => {
      if (!srcData) return;
      const ident = state.isView ? `v:${viewKeys}` : state.setNum;
      const keys = [...state.chosen.market];
      if (!confirm(`Create/replace a BrickOwl wishlist with these ${keys.length} lots?`)) return;
      try { await api(`/api/sourcing/${ident}/brickowl`, { method: 'POST', body: JSON.stringify({ keys }) }); watchJob(() => srcData && srcData.bo_push.state !== 'running'); }
      catch (e) { toast(e.message, 6000); }
    });
    // Any of the three import boxes takes any saved page: the server works out which kind it is, and this
    // shows the result in the box that was used (and opens the orders box for an order).
    const bagText = (j) => `${j.in_bag} different pieces in LEGO's bag ($${j.subtotal.toFixed(2)} for ${j.pieces} pieces): ${j.on_list} are on this list and now have LEGO's price${j.not_on_list ? `, ${j.not_on_list} are not on it` : ''}.`
      + (j.not_sold ? ` ${j.not_sold} marked as not sold by LEGO.` : '')
      + (j.unknown ? ` ${j.unknown} other parts of this list were not in the bag: tick the box and import again if you uploaded the whole list, so they count as not sold.` : '')
      + (j.short ? ` ${j.short} are in the bag in a smaller quantity than you need (LEGO's limit or stock).` : '');
    const orderText = (j) => j.already ? `Order #${j.order_no} was already imported and marked as owned; nothing changed.`
      : `Order #${j.order_no} read: ${j.placed} of ${j.pieces} pieces matched. Nothing is marked yet: use the button under “Import an order you placed”.`;
    const routed = async (j, st, from) => {
      if (j.kind === 'order') {
        st.textContent = (from === 'order' ? '' : 'That is an order page, so it was read as an order. ') + orderText(j);
        $('#order-box').open = true; await loadOrders();
        if (from !== 'order') $('#order-box').scrollIntoView({ block: 'start', behavior: 'smooth' });
        return true;
      }
      if (j.kind === 'lego_bag') {
        st.textContent = (from === 'bag' ? '' : 'That is a LEGO Pick a Brick bag, so its prices were read. ') + bagText(j);
        await loadSet(); renderSourcing();
        return true;
      }
      return false;
    };
    $('#bo-cart-import').addEventListener('click', async () => {
      const ident = state.isView ? `v:${viewKeys}` : state.setNum;
      const fd = new FormData();
      const f = $('#bo-cart-file').files[0];
      try { if (f) fd.append('file', await inMemory(f)); else fd.append('text', $('#bo-cart-text').value); }
      catch (e) { $('#bo-cart-status').textContent = `Couldn't read that file (${e.message}). Try choosing it again.`; return; }
      fd.append('name', $('#bo-cart-name').value.trim());
      if (state.chosen) fd.append('keys', [...state.chosen.market].join(','));
      if (!f && !$('#bo-cart-text').value.trim()) { $('#bo-cart-status').textContent = 'Choose the saved page (or PDF) or paste the page text first.'; return; }
      $('#bo-cart-status').textContent = 'Reading…';
      try {
        const r = await fetch(`/api/sourcing/${ident}/carts/import`, { method: 'POST', body: fd });
        const j = await r.json();
        if (!r.ok) { $('#bo-cart-status').textContent = j.error || 'Import failed'; return; }
        if (await routed(j, $('#bo-cart-status'), 'cart')) { $('#bo-cart-file').value = ''; return; }
        const pw = j.parts_without_lot || [];
        const lots = j.lots ? ` ${j.lots} store lots read, covering ${j.matched} of your parts${j.unmatched.length ? ` — ${j.unmatched.length} store lots not matched: ${j.unmatched.slice(0, 6).map((u) => u.name).join('; ')}${j.unmatched.length > 6 ? '…' : ''}` : ''}${pw.length ? ` — ${pw.length} of your parts have no lot in it: ${pw.slice(0, 6).join('; ')}${pw.length > 6 ? '…' : ''}` : ''}.` : '';
        $('#bo-cart-status').textContent = `Imported ${j.stores.length} store${j.stores.length === 1 ? '' : 's'}, $${j.total.toFixed(2)} incl. shipping${j.lots_missing ? `, ${j.lots_missing} lot(s) unallocated` : ''}.${lots}`;
        $('#bo-cart-text').value = ''; $('#bo-cart-file').value = ''; $('#bo-cart-name').value = '';
        await loadSet();
        renderSourcing();
      } catch (e) { $('#bo-cart-status').textContent = e.message; }
    });
    // ---------- orders: mark what was bought as owned, and the which-set sorting sheet ----------
    const drawOrders = (list) => {
      $('#orders-list').replaceChildren(); $('#donor-list').replaceChildren();
      for (const o of list) {
        const isSet = o.source === 'Set';
        const box = isSet ? $('#donor-list') : $('#orders-list');
        const row = document.createElement('div'); row.className = 'order-row';
        const per = o.per_list.filter((l) => l.pieces).map((l) => `${l.name} ${l.pieces}`).join(' · ');
        const left = isSet ? 0 : o.pieces - o.placed;
        const lines = isSet
          ? [`<b>${swapEsc(o.order_no)} ${swapEsc(o.store || '')}</b> · ${o.pieces} pieces in ${o.lots} lots`,
            `<b>${o.placed} pieces in ${o.used_lots} lots overlap</b> with what ${state.isView ? 'these lists still need' : 'this list still needs'}${state.isView && per ? `: ${swapEsc(per)}` : ''}. The set's other ${o.unused_lots} lots are not needed here.`]
          : [`<b>${swapEsc(o.store || 'Order')} #${swapEsc(o.order_no)}</b> · ${o.pieces} pieces in ${o.lots} lots${o.total ? ` · ${money(o.total)}` : ''}`,
            `${o.placed} pieces matched${per ? `: ${swapEsc(per)}` : ''}`];
        if (o.unmatched.length) lines.push(`Not on ${state.isView ? 'these lists' : 'this list'}: ${swapEsc(o.unmatched.map((u) => `${u.qty}× ${u.name}`).join('; '))}`);
        if (o.extra.length) lines.push(`More than still needed: ${swapEsc(o.extra.map((u) => `${u.qty}× ${u.name}`).join('; '))}`);
        if (o.flagged.length) lines.push(`Check these matches: ${swapEsc(o.flagged.map((u) => `${u.name} (${u.note})`).join('; '))}`);
        row.innerHTML = lines.map((l, i) => `<div class="${i ? 'hint' : ''}">${l}</div>`).join('')
          + `<div class="buy-actions">${o.applied_at
            ? `<span class="order-done">✓ ${o.placed} marked as owned</span><button class="btn ghost" data-act="undo" type="button">Undo</button>`
            : `<button class="btn primary" data-act="apply" type="button"${o.placed ? '' : ' disabled'}>Mark ${o.placed} pieces as owned</button>`}
            <a class="btn ghost" href="/orders/${o.id}/print" target="_blank" rel="noopener">${isSet ? 'Parts to pull' : 'Sorting sheet'}</a>
            <button class="btn ghost" data-act="delete" type="button">Remove</button></div>${left && !o.applied_at ? `<div class="hint">${left} piece${left === 1 ? '' : 's'} will not be marked: nothing here still needs ${left === 1 ? 'it' : 'them'}.</div>` : ''}`;
        row.querySelectorAll('button[data-act]').forEach((b) => b.addEventListener('click', async () => {
          const act = b.dataset.act;
          if (act === 'delete' && !confirm(`Remove this ${isSet ? 'comparison' : 'order'} from the app? Owned counts stay as they are.`)) return;
          if (act === 'undo' && !confirm(`Take the ${o.placed} pieces from this ${isSet ? 'set' : 'order'} off the owned counts again?`)) return;
          b.disabled = true;
          try {
            if (act === 'delete') await api(`/api/orders/${o.id}`, { method: 'DELETE' });
            else await api(`/api/orders/${o.id}`, { method: 'POST', body: JSON.stringify({ action: act, who: ensureWho() }) });
            if (act !== 'delete') { await loadSet(); renderSourcing(); toast(act === 'apply' ? `${o.placed} pieces marked as owned` : 'Taken back', 4000); }
            loadOrders();
          } catch (e) { toast(e.message, 6000); b.disabled = false; }
        }));
        box.appendChild(row);
      }
    };
    const loadOrders = async () => { try { drawOrders((await api(`/api/sourcing/${srcIdent()}/orders`)).orders); } catch (e) { /* the list stays as it was */ } };
    $('#order-box').addEventListener('toggle', () => { if ($('#order-box').open) loadOrders(); });
    $('#donor-box').addEventListener('toggle', () => { if ($('#donor-box').open) loadOrders(); });
    const donorGo = async () => {
      const st = $('#donor-status'); const num = $('#donor-set').value.trim();
      if (!num) { st.textContent = 'Type the number of the set you own.'; return; }
      $('#donor-go').disabled = true; st.textContent = 'Comparing… (a few seconds if the set has to be fetched from Rebrickable)';
      try {
        const j = await api(`/api/sourcing/${srcIdent()}/donor`, { method: 'POST', body: JSON.stringify({ set_num: num }) });
        st.textContent = j.already ? `${j.order_no} was already compared and its ${j.placed} shared pieces are marked as owned.`
          : `${j.placed} of this list's still-needed pieces are in ${j.order_no} ${j.store}. Nothing is marked yet: use the button below.`;
        $('#donor-set').value = ''; await loadOrders();
      } catch (e) { st.textContent = e.message; }
      $('#donor-go').disabled = false;
    };
    $('#donor-go').addEventListener('click', donorGo);
    $('#donor-set').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); donorGo(); } });
    $('#order-import').addEventListener('click', async () => {
      const st = $('#order-status'); const f = $('#order-file').files[0];
      if (!f) { st.textContent = 'Choose the saved order page first.'; return; }
      const fd = new FormData();
      try { fd.append('file', await inMemory(f)); } catch (e) { st.textContent = `Couldn't read that file (${e.message}). Try choosing it again.`; return; }
      st.textContent = 'Reading…';
      try {
        const r = await fetch(`/api/sourcing/${srcIdent()}/orders`, { method: 'POST', body: fd });
        const j = await r.json();
        if (!r.ok) { st.textContent = j.error || 'Import failed'; return; }
        $('#order-file').value = '';
        await routed(j, st, 'order');
      } catch (e) { st.textContent = e.message; }
    });
    $('#lego-bag-import').addEventListener('click', async () => {
      const st = $('#lego-bag-status'); const f = $('#lego-bag-file').files[0];
      if (!f) { st.textContent = 'Choose the saved Pick a Brick page first.'; return; }
      const fd = new FormData();
      try { fd.append('file', await inMemory(f)); } catch (e) { st.textContent = `Couldn't read that file (${e.message}). Try choosing it again.`; return; }
      if ($('#lego-bag-complete').checked) fd.append('complete', '1');
      st.textContent = 'Reading…';
      try {
        const r = await fetch(`/api/sourcing/${srcIdent()}/lego-bag`, { method: 'POST', body: fd });
        const j = await r.json();
        if (!r.ok) { st.textContent = j.error || 'Import failed'; return; }
        $('#lego-bag-file').value = '';
        await routed(j, st, 'bag');
      } catch (e) { st.textContent = e.message; }
    });
    $('#ci-save').addEventListener('click', async () => {
      const ident = state.isView ? `v:${viewKeys}` : state.setNum;
      const stores = $('#ci-stores').value.split('\n').map((l) => l.trim()).filter(Boolean).map((l) => {
        const parts = l.split(/[,\t]/).map((x) => x.trim());
        return { name: parts[0] || 'store', subtotal: Number(String(parts[1] || '0').replace(/[^0-9.]/g, '')) || 0, shipping: Number(String(parts[2] || '0').replace(/[^0-9.]/g, '')) || 0 };
      });
      if (!stores.length) { toast('Enter at least one store line'); return; }
      try {
        await api(`/api/sourcing/${ident}/carts`, { method: 'POST', body: JSON.stringify({ source: $('#ci-source').value, name: $('#ci-name').value.trim() || `${stores.length} store${stores.length === 1 ? '' : 's'}`, stores, keys: state.chosen ? [...state.chosen.market] : [], lots_missing: Number($('#ci-missing').value) || 0 }) });
        $('#ci-stores').value = ''; $('#ci-name').value = ''; toast('Cart added'); renderSourcing();
      } catch (e) { toast(e.message); }
    });
    $('#grid').addEventListener('click', (e) => {
      const b = e.target.closest('.tier-btn'); if (!b || !b.dataset.tier) return;
      e.preventDefault(); e.stopPropagation();
      const it = state.parts.find((p) => p.element_id === b.dataset.tier); if (it) cycleTier(b.dataset.tier, it.tier || it.lego_tier || '');
    });
    $('#btn-prices-force').addEventListener('click', () => { if (confirm('Re-check every part against lego.com? Takes about a second per part.')) startPrices(true); });
    $('#btn-copy-bl').addEventListener('click', async () => {
      if (srcData && state.chosen) { const ident = state.isView ? `v:${viewKeys}` : state.setNum; const r = await fetch(`/api/sourcing/${ident}/wanted.xml?keys=${encodeURIComponent([...state.chosen.market].join(','))}`); copy(await r.text(), 'BrickLink XML'); return; }
      copy(blXml(), 'BrickLink XML');
    });
    $('#btn-copy-csv').addEventListener('click', () => copy(csv(), 'CSV'));

    // ---------- colour swaps: other colours for the expensive parts, written to a new list ----------
    let swapData = null; const swapPick = {};
    const swapEsc = (t) => String(t == null ? '' : t).replace(/[&<>"]/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
    const swapLine = (a) => `${a.color_name} · ${a.price != null ? `${money(a.price)} each${a.price_source === 'bricklink' ? ' (BrickLink)' : ''} · ` : ''}in ${a.num_sets} set${a.num_sets === 1 ? '' : 's'}`;
    const swapSummary = () => {
      if (!swapData) return;
      let n = 0, before = 0, after = 0, unknown = 0;
      for (const l of swapData.lots) {
        const to = swapPick[l.key]; if (to == null) continue;
        const a = l.alts.find((x) => x.color_id === to); if (!a) continue;
        n++; if (a.price != null) { before += l.price * l.qty; after += a.price * l.qty; } else unknown++;
      }
      $('#swap-make').hidden = false;
      $('#swap-make-status').textContent = n
        ? `${n} colour${n === 1 ? '' : 's'} swapped${before ? `: ${money(before)} → ${money(after)} for the ones with a known price` : ''}${unknown ? `; ${unknown} without a price yet (more sets usually means cheaper)` : ''}.`
        : 'No colours swapped yet: pick one from a part\'s menu.';
    };
    const drawSwaps = () => {
      const box = $('#swap-list'); box.replaceChildren();
      if (!swapData) return;
      for (const l of swapData.lots) {
        const row = document.createElement('div'); row.className = 'swap-row';
        const to = swapPick[l.key]; const alt = l.alts.find((x) => x.color_id === to);
        const dot = (rgb) => `<i class="swap-dot" style="background:#${swapEsc(rgb || 'ccc')}"></i>`;
        row.innerHTML = `<img alt="" loading="lazy" src="${swapEsc((alt && alt.img_url) || l.img_url || '')}">
          <div class="swap-main"><b>${swapEsc(l.name)}</b>
          <span>${dot(l.rgb)}${swapEsc(l.color_name)} · ${l.qty} × ${money(l.price)} = ${money(l.qty * l.price)} · in ${l.num_sets} set${l.num_sets === 1 ? '' : 's'}</span>
          <select aria-label="Colour for ${swapEsc(l.name)}"><option value="">Keep ${swapEsc(l.color_name)}</option>${l.alts.map((a) => `<option value="${a.color_id}"${a.color_id === to ? ' selected' : ''}>${swapEsc(swapLine(a))}${a.color_id === l.suggest ? ' ★' : ''}</option>`).join('')}</select>
          ${alt ? `<span class="swap-to">${dot(alt.rgb)}→ ${swapEsc(alt.color_name)}${alt.price != null ? `, saves ${money((l.price - alt.price) * l.qty)}` : ''}</span>` : ''}</div>`;
        row.querySelector('select').addEventListener('change', (e) => { if (e.target.value === '') delete swapPick[l.key]; else swapPick[l.key] = Number(e.target.value); drawSwaps(); });
        if (!l.alts.length) row.querySelector('select').disabled = true;
        box.appendChild(row);
      }
      swapSummary();
    };
    const takeSwaps = (j) => {
      const st = $('#swap-status');
      if (!j || j.state === 'idle') return false;
      if (j.state === 'running') { st.textContent = `Looking up colours… ${j.done} / ${j.total || '?'} parts (about a second each)`; return true; }
      if (j.state === 'failed') { st.textContent = j.message || 'The lookup failed.'; return false; }
      swapData = j.result; for (const k of Object.keys(swapPick)) delete swapPick[k];
      for (const l of swapData.lots) if (l.suggest != null) swapPick[l.key] = l.suggest;
      st.textContent = swapData.lots.length
        ? `${swapData.lots.length} part${swapData.lots.length === 1 ? '' : 's'} at ${money(swapData.min)} or more${swapData.skipped ? ` (the ${swapData.skipped} cheapest of them left out)` : ''}. ★ marks the suggestion: the closest-looking colour that is clearly cheaper${swapData.bricklink ? '' : ' or, with no price, far more common'}. ${swapData.bricklink ? 'Prices are BrickLink\'s guide or another of your lists.' : 'Prices are shown where another of your lists already has that colour; add BrickLink keys for the rest.'}`
        : `No part on this list costs ${money(swapData.min)} or more.`;
      if (!$('#swap-name').value) $('#swap-name').value = `${state.set.name} color swap`.slice(0, 60);
      drawSwaps(); return false;
    };
    const pollSwaps = async () => {
      const j = await api(`/api/sourcing/${srcIdent()}/swaps`).catch(() => null);
      if (takeSwaps(j)) setTimeout(pollSwaps, 1500); else $('#swap-scan').disabled = false;
    };
    $('#swap-scan').addEventListener('click', async () => {
      $('#swap-scan').disabled = true; $('#swap-status').textContent = 'Starting…';
      try { await api(`/api/sourcing/${srcIdent()}/swaps`, { method: 'POST', body: JSON.stringify({ min: $('#swap-min').value }) }); pollSwaps(); }
      catch (e) { $('#swap-status').textContent = e.message; $('#swap-scan').disabled = false; }
    });
    $('#swap-box').addEventListener('toggle', () => { if ($('#swap-box').open && !swapData) pollSwaps(); });
    $('#swap-create').addEventListener('click', async () => {
      const st = $('#swap-make-status'); $('#swap-create').disabled = true;
      try {
        const r = await api(`/api/sourcing/${srcIdent()}/swaps`, { method: 'POST', body: JSON.stringify({ name: $('#swap-name').value.trim(), swaps: swapPick }) });
        const name = `import:${r.set_num}`;
        const tick = async () => {
          const j = await api(`/api/jobs/${name}`).catch(() => null);
          if (!j || j.state === 'running') { st.textContent = `Building “${r.name}”… ${j ? j.done : 0} / ${j ? j.total : r.rows} lots (Rebrickable allows about one lookup a second)`; setTimeout(tick, 1500); return; }
          $('#swap-create').disabled = false;
          if (j.state === 'failed') { st.textContent = j.message || 'Could not build the list.'; return; }
          st.innerHTML = `Done: <a href="/s/${encodeURIComponent(r.set_num)}">open “${swapEsc(r.name)}”</a> (${j.lots} lots). Send it to a BrickOwl wishlist from its Buy tab to see real prices.`;
        };
        tick();
      } catch (e) { st.textContent = e.message; $('#swap-create').disabled = false; }
    });

    // Clicking a row's picture also acts as the primary tap (handy with one thumb at the wall).
    $('#grid').addEventListener('click', (e) => {
      const pic = e.target.closest('.pic'); if (!pic) return;
      const key = pic.closest('.row').dataset.key; const it = findItem(key); if (!it) return;
      if (state.mode === 'have' && it.owned < it.quantity) tap(it, 'owned', 1);
      else if (state.mode === 'build' && it.owned > 0) tap(it, 'owned', -1);
      else if (state.mode === 'trip' && remaining(it) > 0) tap(it, 'found_exact', 1);
    });
    $('#grid').addEventListener('click', (e) => {
      const t = e.target.closest('.mistake-toggle'); if (!t) return;
      t.closest('.mistake').classList.toggle('open');
    });

    setMode(state.mode);
    loadSet().then(async () => { const j = await api(`${state.api}/prices`).catch(() => null); if (j && j.state === 'running') watchPriceJob(); }).catch((e) => toast(e.message));
    state.pollTimer = setInterval(poll, 2500);
    window.addEventListener('online', () => { updateNetBanner(); flushQueue(); });
    window.addEventListener('offline', updateNetBanner);
    if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
    document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
  };

  init();
})();
