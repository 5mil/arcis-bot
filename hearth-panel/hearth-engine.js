// Coven "Hearth engine" panel (admin, READ-ONLY): shadow-mode hits/misses, shadow-vs-model timing, learned commands.
// Data: GET bot/admin/hearth-engine/panel (coven-bot -> arcis-chatq /hearth/panel). No write calls exist here.
// CSP-clean: no inline scripts or styles, textContent only.
'use strict';
(function () {
  const fmtEt = (s) => {
    if (!s) return '\u2014';
    try { return new Date(s * 1000).toLocaleString('en-US', { timeZone: 'America/New_York', dateStyle: 'short', timeStyle: 'medium' }) + ' ET'; }
    catch (e) { return String(s); }
  };
  const n = (v, d) => (v === null || v === undefined) ? '\u2014' : (typeof v === 'number' && d !== undefined ? v.toFixed(d) : String(v));

  async function render(p, ctx) {
    const { api, h, isMember } = ctx;
    if (isMember) return p.replaceChildren(h('p', { class: 'neg' }, 'admin only'));
    let d;
    try { d = await api('bot/admin/hearth-engine/panel'); }
    catch (e) { return p.replaceChildren(h('h1', {}, 'Hearth engine'), h('p', { class: 'neg' }, e.message), h('button', { class: 'ghost small', on: { click: () => render(p, ctx) } }, 'Refresh')); }
    const badge = (t, c) => h('span', { class: 'badge ' + (c || '') }, t);
    const card = (label, val) => h('div', { class: 'he-card' }, h('b', {}, String(val)), h('span', { class: 'mu wb-sm' }, label));
    const t = d.turns || {}, c = d.comparison || {}, e = d.engine || {}, l = d.learned || {};
    const table = (head, rows) => h('table', { class: 'he-table' }, h('tr', {}, head.map((x) => h('th', {}, x))), rows.map((r) => h('tr', {}, r.map((x) => h('td', {}, x === null || x === undefined ? '\u2014' : String(x))))));
    p.replaceChildren(
      h('div', { class: 'row' }, h('h1', {}, 'Hearth engine'),
        badge('mode: ' + d.mode, d.mode === 'live' ? 'neg' : 'pos'),
        e.health && e.health.status === 'ok' ? badge('engine up (' + e.health.macros + ' commands)', 'pos') : badge('engine down', 'neg'),
        h('button', { class: 'ghost small', on: { click: () => render(p, ctx) } }, 'Refresh')),
      h('p', { class: 'sub' }, 'Read only. In shadow mode Hearth looks up every eligible chat turn but never answers; the model still does. ' +
        'Window: last ' + n(d.window && d.window.records) + ' log records since ' + fmtEt(d.window && d.window.since) + '. Text of missed turns is never shown.'),
      h('div', { class: 'he-cards' }, card('turns seen', n(t.total)), card('exact', n(t.exact)), card('fuzzy (logged only)', n(t.fuzzy)), card('math', n(t.math)),
        card('misses', n(t.miss)), card('hit rate', t.hit_rate === null || t.hit_rate === undefined ? '\u2014' : (t.hit_rate * 100).toFixed(1) + '%'), card('served by Hearth', n(t.served)), card('Hearth avg ms', n(d.hearth_ms && d.hearth_ms.avg, 2))),
      h('h2', {}, 'Shadow vs model'),
      h('p', { class: 'mu' }, n(c.would_serve_paired) + ' turns Hearth could have answered exactly, paired with the model\u2019s timing: Hearth ' + n(c.avg_hearth_ms, 2) + ' ms vs model ' + n(c.avg_model_s, 2) +
        ' s on average; about ' + n(c.est_model_seconds_saved_if_live) + ' model-seconds would have been saved.'),
      Object.keys(c.model_tiers || {}).length ? table(['model tier', 'turns', 'avg total s'], Object.entries(c.model_tiers).map(([k, v]) => [k, v.n, v.avg_total_s])) : null,
      h('p', { class: 'mu wb-sm' }, c.note || ''),
      h('h2', {}, 'Recent hits'),
      (d.recent || []).length ? table(['time', 'kind', 'would answer', 'edits', 'text', 'Hearth ms', 'model', 'model s'],
        d.recent.map((r) => [fmtEt(r.ts), r.kind, r.would, r.ed, r.text, r.hearth_ms, r.model ? (r.model.tier || r.model.model) : '\u2014', r.model ? r.model.total_s : '\u2014'])) : h('p', { class: 'mu' }, 'no hits logged yet'),
      h('h2', {}, 'Engine'),
      h('p', { class: 'mu' }, 'lookups ' + n(e.infer) + ' (exact ' + n(e.exact) + ', fuzzy ' + n(e.fuzzy) + ', miss ' + n(e.miss) + '), ' + n(e.macros) + ' commands'),
      (e.top_phrases || []).length ? table(['command', 'hits'], e.top_phrases.map((x) => [x.phrase, x.hits])) : null,
      h('h2', {}, 'Learned commands (' + n(l.count) + ' learned, ' + n(l.open) + ' awaiting approval)'),
      (l.proposals || []).length ? table(['id', 'phrase', 'status', 'reply', 'by', 'when', 'note'],
        l.proposals.map((x) => [x.id, x.phrase, x.status, x.reply, x.source, fmtEt(x.t), x.reason])) : h('p', { class: 'mu' }, 'no proposals yet'),
      h('p', { class: 'mu wb-sm' }, 'Arcis proposes with "!hearth propose <phrase> => <reply>" (or the loopback API); an admin approves in chat with "!hearth approve <id>". A command only matches after the engine verified it (exact-output test, no capabilities, no collision) and re-signed the ledger.'));
  }
  window.covenHearthEngine = { render };
})();

