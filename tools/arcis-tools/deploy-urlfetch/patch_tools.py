import sys
p = sys.argv[1]; s = open(p).read()
if "t390u" in s: print("tools already patched"); sys.exit(0)
def rep(old, new, count=1):
    global s
    assert s.count(old) == count, ("anchor", old[:50], s.count(old)); s = s.replace(old, new)
rep("import gateway_guard as GG", "import web_prefetch as WP   # t390u: deterministic URL / web-lookup prefetch (the model no longer has to choose to call read_page)\nimport gateway_guard as GG")
rep('''def agent_chat(messages, role, deadline_s=CHAT_DEADLINE_S, model=None):
''', '''def agent_chat(messages, role, deadline_s=CHAT_DEADLINE_S, model=None):
    # t390u: a URL or an explicit "search/look up" in the latest user turn is fetched here, deterministically, and the
    # model answers from the (untrusted-wrapped) page text with one compact call. Own deadline (ARCIS_TOOLS_URL_DEADLINE_S).
    if WP.wants_prefetch(WP.last_user(messages)):
        r = WP.answer(messages, sys.modules[__name__], model)
        if r is not None: return r
''')
rep('''TOOL_SYS = ("\\n\\nYou have read-only tools.''', '''TOOL_SYS = ("\\n\\nYou CAN open web pages (read_page) and search the web (web_search); never say you cannot visit URLs or browse. "
            "You have read-only tools.''')
rep('''            if method == "POST" and path == "/web/answer":''', '''            if method == "POST" and path == "/web/context":   # t390u: fetched page text for a message (chatq fallback path)
                t0 = time.time(); out = WP.context_for(str(b.get("text") or "")[:4000], sys.modules[__name__])
                audit(self.role(b), "web.context", out.get("kind") or "none", ms=(time.time() - t0) * 1000)
                return self.send(200, out)
            if method == "POST" and path == "/web/answer":''')
rep("  POST /web/search {q}  POST /web/read {url}  POST /web/answer {q}", "  POST /web/search {q}  POST /web/read {url}  POST /web/answer {q}  POST /web/context {text}  (t390u)")
open(p + ".new", "w").write(s); print("ok")
