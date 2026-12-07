// Coven model manager (Engine tab; admin only; 2026-12-07). Pull GGUF models from Hugging Face (repo + quant) or any
// https URL, watch download progress, then start / stop / test-chat / delete them, or open an Arcis Bot chat on one.
// Everything goes through /coven/api/bot/admin/hub/* -> coven-bot -> arcis-modelhub (127.0.0.1:8157, loopback).
// CSP-clean: no inline scripts/styles, DOM built with textContent only.
'use strict';
(function () {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const fmtGb = (x) => (x === null || x === undefined || x === '' ? '?' : x + ' GB');
  const fmtBps = (b) => (b ? (b / 1e6).toFixed(1) + ' MB/s' : '');
  let showAll = false;

  function render(root, ctx) {
    const { api, h, status, confirmBox } = ctx;
    const live = () => document.body.contains(root);
    const say = (m, ok) => { st.textContent = m || ''; st.className = ok ? 'pos' : (m ? 'neg' : 'mu'); if (status) status(m || '', ok); };
    const st = h('span', { class: 'mu' }, '');
    const info = h('span', { class: 'mu wb-sm' }, 'loading\u2026');
    const q = h('input', { type: 'text', size: 48, placeholder: 'search Hugging Face, or owner/repo, or https://\u2026/model.gguf' });
    const results = h('div', {});
    const jobsBox = h('div', {});
    const modelsBox = h('div', {});
    const testOut = h('pre', { hidden: true });

    async function call(path, body) {
      try { const j = await api('bot/admin/hub/' + path, body); return j; }
      catch (e) { say(path + ': ' + e.message); return null; }
    }

    // ---------------------------------------------------------------- search / files / pull
    async function go() {
      const v = q.value.trim(); if (!v) return;
      results.replaceChildren(h('p', { class: 'mu' }, 'working\u2026'));
      if (/^https:\/\//i.test(v) && !/huggingface\.co\/[^/]+\/[^/]+\/?$/i.test(v)) return urlForm(v);
      const repo = (v.match(/^(?:https:\/\/(?:www\.)?huggingface\.co\/)?([A-Za-z0-9][A-Za-z0-9._-]*\/[A-Za-z0-9][A-Za-z0-9._-]*)\/?$/) || [])[1];
      if (repo) return files(repo);
      const j = await call('search?q=' + encodeURIComponent(v) + '&limit=20'); if (!j) { results.replaceChildren(); return; }
      if (!j.results.length) { results.replaceChildren(h('p', { class: 'mu' }, 'No GGUF repos match.')); return; }
      results.replaceChildren(h('table', {}, h('tr', {}, ['repo', 'downloads', ''].map((t) => h('th', {}, t))),
        j.results.map((r) => h('tr', {}, h('td', {}, r.repo + (r.gated ? ' (gated)' : '')), h('td', {}, String(r.downloads || 0)),
          h('td', {}, h('button', { class: 'small', on: { click: () => { q.value = r.repo; files(r.repo); } } }, 'quants'))))));
    }

    async function files(repo) {
      results.replaceChildren(h('p', { class: 'mu' }, 'listing ' + repo + '\u2026'));
      const j = await call('files?repo=' + encodeURIComponent(repo)); if (!j) { results.replaceChildren(); return; }
      const fs = j.files.filter((f) => !f.mmproj);
      const name = h('input', { type: 'text', size: 22, placeholder: 'name (optional)' });
      const ctxIn = h('input', { type: 'number', min: 512, max: 131072, step: 512, placeholder: 'ctx (auto)' });
      results.replaceChildren(
        h('p', {}, h('b', {}, j.repo), ' \u00b7 license ' + (j.license || 'unknown') + (j.gated ? ' \u00b7 gated' + (j.has_token ? '' : ' (needs a token in /opt/coven/secrets/hf_token)') : '') +
          ' \u00b7 RAM free ' + j.mem_available_gb + ' GB \u00b7 disk free ' + j.disk_free_gb + ' GB'),
        h('div', { class: 'row' }, name, ctxIn),
        fs.length ? h('table', {}, h('tr', {}, ['file', 'quant', 'size', 'est. peak RAM', 'fit', ''].map((t) => h('th', {}, t))),
          fs.map((f) => h('tr', {}, h('td', {}, f.label + (f.split ? ' (' + f.parts.length + ' parts)' : '')), h('td', {}, f.quant || ''), h('td', {}, fmtGb(f.size_gb)),
            h('td', {}, fmtGb(f.est_peak_gb)), h('td', { class: f.fits_now ? 'pos' : (f.fits_box ? '' : 'neg') }, f.fits_now ? 'fits now' : (f.fits_box ? 'stop others first' : 'too big')),
            h('td', {}, h('button', { class: 'small', disabled: !f.fits_box, on: { click: () => pull({ repo: j.repo, file: f.file, name: name.value.trim() || undefined, ctx: +ctxIn.value || undefined }, f.label + ' (' + fmtGb(f.size_gb) + ')') } }, 'pull')))))
          : h('p', { class: 'mu' }, 'No GGUF files in this repo.'));
    }

    function urlForm(url) {
      const name = h('input', { type: 'text', size: 22, placeholder: 'name (optional)' });
      const sha = h('input', { type: 'text', size: 40, placeholder: 'sha256 (optional, verified if given)' });
      results.replaceChildren(h('p', {}, 'Custom URL: ', h('code', {}, url)), h('div', { class: 'row' }, name, sha,
        h('button', { class: 'small', on: { click: () => pull({ url, source: 'url', name: name.value.trim() || undefined, sha256: sha.value.trim() || undefined }, url) } }, 'pull')));
    }

    async function pull(body, label) {
      const plan = await call('plan', body); if (!plan) return;
      const fit = plan.fit || {};
      const msg = 'Download ' + label + ' as "' + plan.plan.name + '"? ' + fmtGb(plan.plan.size_gb) + ', disk free ' + plan.disk.disk_free_gb + ' GB. ' +
        (fit.fits ? 'It should fit in RAM now.' : 'It will NOT fit with what is running now (' + (fit.advice || '') + ').');
      if (!(await confirmBox(msg))) return;
      const j = await call('pull', body); if (!j) return;
      say('pulling ' + j.job.name + ' (job ' + j.job.id + ')', true); loadJobs();
    }

    // ---------------------------------------------------------------- jobs
    let polling = false;
    async function loadJobs() {
      const j = await call('jobs'); if (!j) return;
      const js = j.jobs.slice(0, 8);
      jobsBox.replaceChildren(js.length ? h('table', {}, h('tr', {}, ['job', 'model', 'status', 'progress', ''].map((t) => h('th', {}, t))),
        js.map((x) => { const p = x.progress || {}; const active = ['queued', 'downloading', 'verifying', 'registering'].includes(x.status);
          return h('tr', {}, h('td', { class: 'mu wb-sm' }, x.id), h('td', {}, x.name + ' (' + fmtGb(x.size_gb) + ')'),
            h('td', { class: x.status === 'error' ? 'neg' : (x.status === 'done' ? 'pos' : '') }, x.status + (x.error ? ': ' + x.error : '')),
            h('td', {}, active && p.pct !== undefined && p.pct !== null ? h('div', {}, h('progress', { max: 100, value: p.pct }), h('span', { class: 'mu wb-sm' }, p.pct + '% ' + fmtBps(p.bps) + (p.phase && p.phase !== 'downloading' ? ' \u00b7 ' + p.phase : ''))) : (x.status === 'done' ? 'port ' + x.port + ', ctx ' + x.ctx : '')),
            h('td', {}, active ? h('button', { class: 'small ghost', on: { click: async () => { await call('cancel', { id: x.id }); loadJobs(); } } }, 'cancel') : ''));
        })) : h('p', { class: 'mu' }, 'No downloads yet.'));
      const busy = js.some((x) => ['queued', 'downloading', 'verifying', 'registering'].includes(x.status));
      if (busy && !polling) { polling = true; (async () => { while (live()) { await sleep(2000); const k = await call('jobs'); if (!k) break; const still = k.jobs.some((x) => ['queued', 'downloading', 'verifying', 'registering'].includes(x.status)); await loadJobs(); if (!still) { loadModels(); break; } } polling = false; })(); }
    }

    // ---------------------------------------------------------------- installed models
    async function loadModels() {
      const j = await call('models'); if (!j) return;
      info.textContent = 'RAM free ' + j.mem_available_gb + ' GB (keeps ' + j.headroom_gb + ' GB) \u00b7 disk free ' + j.disk_free_gb + ' GB \u00b7 HF token ' + (j.hf_token ? 'present' : 'not set (' + j.hf_token_path + ', only for gated repos)');
      const ms = j.models.filter((m) => showAll || m.hub || m.running);
      const prompt = h('input', { type: 'text', size: 40, placeholder: 'test prompt', value: 'Say hello in one short sentence.' });
      const toggle = h('button', { class: 'ghost small', on: { click: () => { showAll = !showAll; loadModels(); } } }, showAll ? 'show running + pulled' : 'show all ' + j.models.length);
      modelsBox.replaceChildren(h('div', { class: 'row' }, toggle, prompt),
        h('table', {}, h('tr', {}, ['model', 'kind', 'state', 'peak RAM', 'port', 'source', ''].map((t) => h('th', {}, t))),
          ms.map((m) => h('tr', {}, h('td', {}, m.instance + (m.hub ? ' \u2022' : '') + (m.pinned ? ' (pinned)' : '')), h('td', {}, m.kind || ''),
            h('td', { class: m.running ? (m.healthy ? 'pos' : '') : 'mu' }, m.running ? (m.healthy ? 'ready' : m.state) : 'stopped'),
            h('td', {}, fmtGb(m.peak_rss_gb)), h('td', {}, String(m.port || '')), h('td', { class: 'mu wb-sm' }, (m.source || '').replace('https://huggingface.co/', 'hf:')),
            h('td', {}, h('div', { class: 'row' },
              !m.running ? h('button', { class: 'small', on: { click: () => start(m.instance) } }, 'start') :
                h('button', { class: 'small ghost', on: { click: async () => { if (m.pinned && !(await confirmBox(m.instance + ' is pinned: other services depend on it. Stop it anyway?'))) return; const r = await call('stop', { name: m.instance, force: m.pinned }); if (r) say('stopped ' + m.instance, true); loadModels(); } } }, 'stop'),
              m.kind === 'llm' && m.running ? h('button', { class: 'small', on: { click: () => test(m.instance, prompt.value) } }, 'test chat') : '',
              m.kind === 'llm' ? h('button', { class: 'small ghost', on: { click: () => useInBot(m.instance) } }, 'chat in Arcis Bot') : '',
              m.hub ? h('button', { class: 'small danger', on: { click: async () => { if (!(await confirmBox('Delete ' + m.instance + '? This removes its file(s), env file, unit drop-in and catalog entry.'))) return; const r = await call('delete', { name: m.instance, confirm: true }); if (r) say('deleted ' + m.instance, true); loadModels(); } } }, 'delete') : ''))))),
        h('p', { class: 'mu wb-sm' }, '\u2022 = pulled with the model manager (deletable here). Starting is refused when it would leave less than ' + j.headroom_gb + ' GB RAM free; nothing else is stopped unless you choose it.'));
    }

    async function start(name, stop) {
      say('starting ' + name + '\u2026', true);
      const r = await call('start', { name, wait: 40, stop });
      if (!r) return;
      if (r.status === 'refused') {
        const sug = (r.fit && r.fit.suggest_stop) || [];
        say(r.error);
        if (sug.length && (await confirmBox(r.error + '\n\nStop ' + sug.join(', ') + ' and start ' + name + '?'))) return start(name, sug);
        return;
      }
      say(name + ' ' + r.status + (r.healthy ? ' and ready' : ' (loading)'), true);
      loadModels(); if (!r.healthy) setTimeout(() => { if (live()) loadModels(); }, 8000);
    }

    async function test(name, text) {
      testOut.hidden = false; testOut.textContent = name + ': thinking\u2026 (CPU)';
      const r = await call('chat', { name, prompt: text, max_tokens: 200 });
      testOut.textContent = r ? name + ': ' + (r.content || '(empty)') + '\n\n[' + r.ms + ' ms, ' + r.gen_tps + ' tok/s]' : 'failed (see status)';
    }

    async function useInBot(name) {
      try { const c = await api('bot/convs/new', { model: name }); say('New Arcis Bot chat on ' + name + ' created (open Arcis Bot; it is at the top of your chats). In any chat you can also type /model use ' + name, true); return c; }
      catch (e) { say('chat in Arcis Bot: ' + e.message); }
    }

    root.replaceChildren(h('div', { class: 'row' }, h('h2', {}, 'Model manager'), info, st),
      h('p', { class: 'sub' }, 'Pull GGUF models from Hugging Face or any https URL, then run them on this server\u2019s CPU. Downloads resume, are sha256-checked when Hugging Face publishes a hash, and are refused if the disk would drop under 50 GB free. Arcis Bot chat has the same controls: type /model help.'),
      h('div', { class: 'row' }, q, h('button', { class: 'small', on: { click: go } }, 'search / open')),
      results, h('h3', {}, 'Downloads'), jobsBox, h('h3', {}, 'Installed models'), modelsBox, testOut);
    q.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
    loadJobs(); loadModels();
  }

  window.covenModelHub = { render };
})();
