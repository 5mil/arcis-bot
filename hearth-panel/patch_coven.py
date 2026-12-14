#!/usr/bin/env python3
"""Idempotently wire the Hearth engine panel into a coven tree (hearth step 6b). Usage: patch_coven.py <coven_root>
Edits (additive, each anchored exactly once): www/app.js (nav entry + RENDER entry), www/index.html (css + script tags),
bin/coven-bot.py (2 lines at the end). Prints PATCHED or ALREADY. Syntax of coven-bot.py is checked before it is written."""
import sys, os, ast
root = sys.argv[1]
def rw(rel, fn):
    p = os.path.join(root, rel); s = open(p).read(); t = fn(s)
    if t != s:
        tmp = p + ".hearth-new"; open(tmp, "w").write(t); os.chmod(tmp, os.stat(p).st_mode & 0o7777); os.replace(tmp, p); return True
    return False
def app(s):
    if "hearth-engine" in s: return s
    a1 = "['bot', 'Arcis bot'], ['hearth', 'Arcis Bot (hearth)'], ['library', 'Library'], ['tools', 'Tools']"
    a2 = "    // Track B: Library (documents + cited answers"
    assert s.count(a1) == 1 and s.count(a2) == 1, "app.js anchors"
    s = s.replace(a1, "['bot', 'Arcis bot'], ['hearth', 'Arcis Bot (hearth)'], ['hearth-engine', 'Hearth engine'], ['library', 'Library'], ['tools', 'Tools']")
    return s.replace(a2, """    // hearth step 6b: read-only Hearth engine panel (shadow hits/misses, shadow-vs-model, learned commands) via www/hearth-engine.js.
    'hearth-engine'(p) {
      if (isMember) return p.replaceChildren(h('p', { class: 'neg' }, 'admin only'));
      if (window.covenHearthEngine && window.covenHearthEngine.render) return window.covenHearthEngine.render(p, { api, h, status, isMember });
      p.replaceChildren(h('p', { class: 'neg' }, 'hearth engine panel failed to load'));
    },
""" + a2)
def idx(s):
    if "hearth-engine" in s: return s
    c = '<link rel="stylesheet" href="/coven/static/chatq.css">\n'; j = '<script src="/coven/static/hearth.js" defer><' + '/script>\n'
    assert s.count(c) == 1 and s.count(j) == 1, "index.html anchors"
    return s.replace(c, c + '<link rel="stylesheet" href="/coven/static/hearth-engine.css">\n').replace(j, j + '<script src="/coven/static/hearth-engine.js" defer><' + '/script>\n')
def bot(s):
    if "bot_hearth_engine" in s: return s
    tail = '\nif __name__ == "__main__":\n    main()'
    assert s.count(tail) == 1 and s.rstrip("\n").endswith(tail.strip("\n")), "coven-bot.py main anchor"
    add = "\nimport bot_hearth_engine as HearthEngine   # hearth step 6b (2026-12-14): read-only Hearth panel route\nHearthEngine.install(globals())\n"
    t = s.replace(tail, add + tail)
    ast.parse(t); return t
r = [rw("www/app.js", app), rw("www/index.html", idx), rw("bin/coven-bot.py", bot)]
print("PATCHED" if any(r) else "ALREADY", r)

