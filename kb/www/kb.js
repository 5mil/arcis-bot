// Coven "Library" panel (Track B): documents + cited answers, private knowledge base, memory review.
// Everything goes through /coven/api/bot/kb/* and bot/admin/kb/* (coven session + CSRF; members are refused
// admin/* server-side and coven-bot fixes the scopes from the role). Local models only (arcis-kb 127.0.0.1:8160).
// CSP-clean: no inline scripts/styles, textContent only.
'use strict';
(function () {
  let tab = 'ask';
  let reviewStatus = 'pending';
  const PART = 512 * 1024;

  const fmtEt = (s) => {
    if (!s) return '\u2014';
    try { return new Date(s * 1000).toLocaleString('en-US', { timeZone: 'America/New_York', dateStyle: 'short', timeStyle: 'short' }) + ' ET'; }
    catch (e) { return String(s); }
  };
  const where = (s) => (s.page ? 'p.' + s.page : '') || s.loc || '';
  const b64 = (u8) => { let s = ''; for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000)); return btoa(s); };
  const hex = (buf) => Array.from(new Uint8Array(buf)).map((x) => x.toString(16).padStart(2, '0')).join('');

  async function render(p, ctx) {
    const { h, isMember } = ctx;
    const tabs = isMember ? [['ask', 'Ask'], ['docs', 'My documents']]
      : [['ask', 'Ask'], ['docs', 'Documents'], ['kb', 'Knowledge base'], ['review', 'Memory review']];
    if (!tabs.some(([k]) => k === tab)) tab = 'ask';
    const body = h('div', { class: 'kb-body' });
    const nav = h('div', { class: 'row kb-tabs' }, tabs.map(([k, label]) =>
      h('button', { class: k === tab ? 'small' : 'ghost small', on: { click: () => { tab = k; render(p, ctx); } } }, label)));
    p.replaceChildren(h('div', { class: 'row' }, h('h1', {}, 'Library'), h('span', { class: 'badge' }, 'local models only')),
      h('p', { class: 'sub' }, isMember
        ? 'Upload PDFs, notes or text files and ask questions about them. Answers cite the page they came from. Your documents are private to you (plus anything the admin shares with members).'
        : 'Documents (private or shared with members), the private knowledge base (handoff docs + repo code, secrets excluded), and facts Arcis proposes for the hearth memory. Everything runs on this server.'),
      nav, body);
    const u = Object.assign({}, ctx, { rerender: () => render(p, ctx) });
    try { await TABS[tab](body, u); } catch (e) { body.replaceChildren(h('p', { class: 'neg' }, e.message)); }
  }

  function sourcesView(h, sources, cited) {
    return h('div', { class: 'kb-sources' }, (sources || []).map((s) => h('details', { class: 'kb-src' + ((cited || []).indexOf(s.n) >= 0 ? ' kb-cited' : '') },
      h('summary', {}, h('code', {}, 'S' + s.n), ' ', s.name, where(s) ? ' \u00b7 ' + where(s) : '', s.scope === 'kb' ? ' \u00b7 KB' : '', s.score != null ? ' \u00b7 ' + Number(s.score).toFixed(2) : ''),
      h('div', { class: 'kb-snip' }, s.snippet || s.text || ''))));
  }

  const TABS = {
    async ask(box, u) {
      const { h, api, status, isMember } = u;
      const ta = h('textarea', { rows: 3, maxlength: 2000, class: 'kb-in', placeholder: 'Ask about your documents\u2026' });
      const useKb = h('input', { type: 'checkbox', checked: true });
      const out = h('div', { class: 'kb-answer' });
      const go = h('button', {}, 'Ask');
      async function ask() {
        const q = ta.value.trim(); if (!q) return;
        go.disabled = true; out.replaceChildren(h('p', { class: 'mu' }, 'searching and reading\u2026 (local model, up to a minute)'));
        try {
          const j = await api('bot/kb/ask', isMember ? { query: q } : { query: q, kb: useKb.checked });
          out.replaceChildren(
            j.answer ? h('div', { class: 'kb-txt' }, j.answer) : h('p', { class: 'neg' }, j.error || 'no answer'),
            h('p', { class: 'mu wb-sm' }, 'retrieval: ' + (j.method || '\u2014')),
            sourcesView(h, j.sources, j.cited));
        } catch (e) { out.replaceChildren(h('p', { class: 'neg' }, e.message)); status(e.message); }
        go.disabled = false;
      }
      go.addEventListener('click', ask);
      ta.addEventListener('keydown', (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) ask(); });
      box.replaceChildren(ta, h('div', { class: 'row' }, go, isMember ? null : h('label', {}, useKb, ' include knowledge base (repo code + handoff)')), out);
    },

    async docs(box, u) {
      const { h, api, status, confirmBox, isMember } = u;
      const j = await api('bot/kb/docs');
      const scopeSel = isMember ? null : h('select', {}, h('option', { value: 'admin' }, 'private (admins)'), h('option', { value: 'shared' }, 'shared with members'));
      const file = h('input', { type: 'file', accept: '.pdf,.txt,.md,.markdown,.csv,.json,.log,.rst,.html' });
      const prog = h('span', { class: 'mu wb-sm' });
      const up = h('button', { class: 'small' }, 'Upload');
      up.addEventListener('click', async () => {
        const f = file.files && file.files[0]; if (!f) return status('choose a file');
        if (f.size > 20 * 1024 * 1024) return status('max 20 MB');
        up.disabled = true;
        try {
          const buf = await f.arrayBuffer(); const u8 = new Uint8Array(buf);
          const sha = hex(await crypto.subtle.digest('SHA-256', buf));
          const b = await api('bot/kb/upload/begin', { name: f.name, size: f.size, sha256: sha, scope: scopeSel ? scopeSel.value : undefined });
          for (let i = 0; i < b.parts; i++) {
            await api('bot/kb/upload/part', { id: b.id, idx: i, data: b64(u8.subarray(i * PART, (i + 1) * PART)) });
            prog.textContent = Math.round(100 * Math.min(f.size, (i + 1) * PART) / f.size) + '%';
          }
          prog.textContent = 'indexing\u2026';
          const r = await api('bot/kb/upload/finish', { id: b.id });
          status('added ' + f.name + ' (' + (r.chunks || 0) + ' passages); embedding runs in the background', true);
          u.rerender();
        } catch (e) { status(e.message); prog.textContent = ''; }
        up.disabled = false;
      });
      const nName = h('input', { type: 'text', maxlength: 120, placeholder: 'note title', size: 24 });
      const nText = h('textarea', { rows: 4, maxlength: 200000, class: 'kb-in', placeholder: 'paste notes or text' });
      const addNote = h('button', { class: 'small' }, 'Add note');
      addNote.addEventListener('click', async () => {
        if (!nText.value.trim()) return;
        try { await api('bot/kb/notes/add', { name: nName.value || 'Note', text: nText.value, scope: scopeSel ? scopeSel.value : undefined }); status('note added', true); u.rerender(); }
        catch (e) { status(e.message); }
      });
      const rows = (j.docs || []).map((d) => h('tr', {},
        h('td', {}, d.name), h('td', {}, d.kind), isMember ? null : h('td', {}, d.scope),
        h('td', {}, String(d.chunks || 0) + (d.embedded < d.chunks ? ' (' + d.embedded + ' embedded)' : '')),
        h('td', {}, d.status + (d.note ? ' \u2014 ' + d.note : '')), h('td', { class: 'mu wb-sm' }, fmtEt(d.updated)),
        h('td', {}, h('button', { class: 'ghost small', on: { click: async () => {
          if (!(await confirmBox('Delete "' + d.name + '" from the library? This cannot be undone.'))) return;
          try { await api('bot/kb/docs/delete', { id: d.id, confirm: true }); status('deleted', true); u.rerender(); } catch (e) { status(e.message); }
        } } }, 'Delete'))));
      box.replaceChildren(
        h('h2', {}, 'Add a document'), h('div', { class: 'row' }, file, scopeSel, up, prog),
        h('p', { class: 'mu wb-sm' }, 'PDF (text layer), text, markdown, CSV, JSON; max 20 MB. Scanned PDFs need OCR, which is not installed.'),
        h('div', { class: 'row' }, nName), nText, h('div', { class: 'row' }, addNote),
        h('h2', {}, isMember ? 'My documents' : 'Documents'),
        rows.length ? h('table', {}, h('tr', {}, ['name', 'kind', isMember ? null : 'scope', 'passages', 'status', 'updated', ''].filter((x) => x !== null).map((t) => h('th', {}, t))), rows)
          : h('p', { class: 'mu' }, 'no documents yet'));
    },

    async kb(box, u) {
      const { h, api, status } = u;
      const s = await api('bot/admin/kb/status');
      const models = [].concat(s.embedders || [], s.rerankers || []).map((m) => h('span', { class: 'badge ' + (m.up ? 'pos' : 'neg') }, m.model));
      const ri = s.reindex || {};
      const kbd = (s.docs || {}).kb || {};
      const re = h('button', { class: 'small' }, s.jobs && s.jobs.reindex ? 'Reindex running\u2026' : 'Reindex now');
      re.addEventListener('click', async () => { try { const r = await api('bot/admin/kb/reindex', {}); status(r.started ? 'reindex started' : 'already running', true); } catch (e) { status(e.message); } });
      const q = h('input', { type: 'text', maxlength: 300, size: 40, placeholder: 'search code + docs' });
      const res = h('div', {});
      const sb = h('button', { class: 'small' }, 'Search');
      sb.addEventListener('click', async () => {
        if (!q.value.trim()) return; res.replaceChildren(h('p', { class: 'mu' }, 'searching\u2026'));
        try { const r = await api('bot/kb/search', { query: q.value, k: 8 });
          res.replaceChildren(h('p', { class: 'mu wb-sm' }, r.method), sourcesView(h, (r.results || []).map((x, i) => Object.assign({ n: i + 1, snippet: x.text.slice(0, 600) }, x)), []));
        } catch (e) { res.replaceChildren(h('p', { class: 'neg' }, e.message)); }
      });
      box.replaceChildren(h('div', { class: 'row' }, 'models: ', models),
        h('p', {}, 'Indexed: ' + (kbd.docs || 0) + ' files, ' + (kbd.chunks || 0) + ' passages (' + (kbd.embedded || 0) + ' embedded). Last run: ' + fmtEt(ri.finished) +
          (ri.files != null ? ' \u2014 ' + ri.files + ' changed, ' + (ri.unchanged || 0) + ' unchanged, ' + (ri.skipped || 0) + ' skipped (secrets/binaries/minified), ' + (ri.removed || 0) + ' removed' : '')),
        h('p', { class: 'mu wb-sm' }, 'Sources: handoff docs and tracked files of the coven, engine and arcis-bot repos (read only). Never indexed: .env, keys, certificates, databases, secrets/token/wallet files, binaries; secret-looking values are redacted.'),
        h('div', { class: 'row' }, re), h('div', { class: 'row' }, q, sb), res);
    },

    async review(box, u) {
      const { h, api, status, confirmBox } = u;
      const j = await api('bot/admin/kb/review?status=' + reviewStatus);
      const sw = h('div', { class: 'row' }, ['pending', 'approved', 'rejected'].map((k) => h('button', { class: k === reviewStatus ? 'small' : 'ghost small', on: { click: () => { reviewStatus = k; u.rerender(); } } }, k)));
      const scan = h('button', { class: 'small' }, 'Scan chats now');
      scan.addEventListener('click', async () => { try { const r = await api('bot/admin/kb/review/scan', {}); status(r.started ? 'scanning admin hearth chats (member chats are never scanned)' : 'scan already running', true); } catch (e) { status(e.message); } });
      const ls = j.last_scan;
      const items = (j.items || []).map((it) => {
        const txt = h('input', { type: 'text', value: it.text, maxlength: 1000, class: 'kb-wide' });
        const act = async (action) => {
          if (action === 'approve' && !(await confirmBox((it.kind === 'merge' ? 'Replace the old fact with this merged one' : 'Save this fact') + ' to the hearth memory?'))) return;
          try { await api('bot/admin/kb/review/decide', { id: it.id, action, text: txt.value, confirm: action === 'approve' }); status(action + 'd', true); u.rerender(); } catch (e) { status(e.message); }
        };
        return h('div', { class: 'kb-card' },
          h('div', { class: 'row' }, h('span', { class: 'badge ' + (it.kind === 'merge' ? '' : 'pos') }, it.kind), h('span', { class: 'mu wb-sm' }, 'from ' + (it.session || '?') + ' \u00b7 ' + fmtEt(it.created))),
          it.status === 'pending' ? txt : h('div', {}, it.text),
          it.kind === 'merge' ? h('div', { class: 'mu wb-sm' }, 'replaces: ', h('code', {}, it.target_id || ''), ' ', it.target_text || '') : null,
          it.evidence ? h('details', {}, h('summary', { class: 'mu wb-sm' }, 'from the chat'), h('div', { class: 'kb-snip' }, it.evidence)) : null,
          it.status === 'pending' ? h('div', { class: 'row' }, h('button', { class: 'small', on: { click: () => act('approve') } }, 'Approve'),
            h('button', { class: 'ghost small', on: { click: () => act('reject') } }, 'Reject')) : h('div', { class: 'mu wb-sm' }, it.status + ' by ' + (it.decided_by || '?') + ' ' + fmtEt(it.decided)));
      });
      box.replaceChildren(h('div', { class: 'row' }, sw, scan),
        h('p', { class: 'mu wb-sm' }, 'Arcis reads new turns of admin hearth chats every 6 hours and proposes durable facts; near-duplicates of existing facts become merge proposals. Nothing is saved until you approve. Credential-like text is refused.' +
          (ls ? ' Last scan ' + fmtEt(ls.at) + ': ' + ls.sessions + ' chats, ' + ls.proposed + ' proposed, ' + ls.dup + ' duplicates skipped.' : '')),
        items.length ? h('div', { class: 'kb-list' }, items) : h('p', { class: 'mu' }, 'nothing ' + reviewStatus));
    },
  };

  window.covenKb = { render };
})();
