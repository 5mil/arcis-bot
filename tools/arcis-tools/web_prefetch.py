"""web_prefetch (t390u): deterministic URL / web-lookup prefetch for the arcis-tools gateway.

The tool loop only fetched a page when the 4B model chose to call read_page, and it usually answered
"I cannot visit external URLs" instead. Here the *gateway* detects URLs (or an explicit "search/look up"
request) in the user's message, fetches the page server-side with the existing SSRF-guarded reader
(public addresses only, http/https, 15 s, 2 MiB cap, redirects re-checked), turns HTML into text, truncates it to a
small token budget, wraps it as untrusted data, and composes ONE short, compact prompt (no tool schemas) so the
model answers from the page. A failed fetch is reported with its reason, deterministically, without calling the model.
Stdlib only. `A` is the arcis_tools module (fetch_public, extract_text, web_search, engine_chat, Sources, GG, finalize)."""
import concurrent.futures, os, re, socket, ssl, time, urllib.parse

E = os.environ.get
PAGE_CHARS = int(E("ARCIS_TOOLS_PAGE_CHARS", "3200"))      # ~800 tokens for one URL; split when there are two
FETCH_TIMEOUT = float(E("ARCIS_TOOLS_FETCH_TIMEOUT", "15"))
URL_DEADLINE_S = float(E("ARCIS_TOOLS_URL_DEADLINE_S", "150"))
MAX_URLS = 2

URL_RE = re.compile(r"https?://[^\s<>\"'`\]\[{}|\\^]+", re.I)
SEARCH_INTENT = re.compile(r"(?i)\b(search (the )?(web|internet|online)|search (for|up)|look\s*up|google( it| for)?|browse (for|to)|"
                           r"find (out )?(online|on the web)|latest news|news (about|on)|what('| i)?s the latest)\b")
_LEAD = re.compile(r"(?i)^\s*(?:please\s+)?(?:can you\s+|could you\s+)?(?:search(?:\s+(?:the\s+)?(?:web|internet|online))?(?:\s+(?:for|up))?|look\s*up|google|find out|browse for)\s+")

SYS_URL = ("You are Arcis, a local-first assistant on the user's own hardware. Be concise and accurate. "
           "Arcis's built-in web reader HAS ALREADY fetched the page text below, just now, on this server. Answer the user's request "
           "from that text and name the page. Never say you cannot visit, open or read links, or that you lack internet access. "
           "If the text does not contain what was asked, say so plainly. ")
SYS_SEARCH = ("You are Arcis, a local-first assistant on the user's own hardware. Be concise and accurate. "
              "Arcis's built-in web search HAS ALREADY run just now on this server; the numbered results below are newer than your training data. "
              "Answer ONLY from them, cite as [n], never say you cannot browse or search the web, and say so if they do not answer it. ")


def urls_in(text):
    out = []
    for m in URL_RE.findall(text or ""):
        u = m.rstrip(".,;:!?)'\"")
        if u not in out: out.append(u)
    return out[:MAX_URLS]


def last_user(messages):
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
            return str(c or "")
    return ""


def wants_prefetch(text):
    t = text or ""
    if "<<untrusted" in t: return None          # content already supplied by someone else
    if URL_RE.search(t): return "url"
    if SEARCH_INTENT.search(t): return "search"
    return None


def _why(e):
    if isinstance(e, PermissionError): return "blocked: " + str(e)[:120]
    if isinstance(e, (socket.timeout, TimeoutError, concurrent.futures.TimeoutError)): return "timed out"
    if isinstance(e, socket.gaierror): return "the host name did not resolve"
    if isinstance(e, ssl.SSLError): return "TLS/certificate error"
    if isinstance(e, ConnectionError): return "connection refused or reset"
    return e.__class__.__name__


def fetch_text(A, url, max_chars):
    """-> (ok, title, text, final_url_or_url, reason). Never raises."""
    def go():
        status, ct, body, final = A.fetch_public(url, max_bytes=2 << 20, timeout=FETCH_TIMEOUT)
        return status, ct, body, final
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(go)
    try:
        status, ct, body, final = fut.result(timeout=FETCH_TIMEOUT + 5)
    except Exception as e:
        ex.shutdown(wait=False)
        return False, "", "", url, _why(e)
    ex.shutdown(wait=False)
    if status != 200:
        return False, "", "", final, f"HTTP {status}"
    if not any(x in ct for x in ("html", "text/plain", "xml", "json")):
        return False, "", "", final, f"unsupported content type {ct.split(';')[0] or 'unknown'} (only web pages and text)"
    cs = re.search(r"charset=([\w-]+)", ct)
    try: html = body.decode(cs.group(1) if cs else "utf-8", "replace")
    except LookupError: html = body.decode("utf-8", "replace")
    title, txt = A.extract_text(html, final) if ("html" in ct or "xml" in ct) else ("", html)
    txt = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", txt)).strip()
    if len(txt) < 40:
        return False, title, "", final, "the page has no readable text (it may need JavaScript)"
    return True, title, txt[:max_chars], final, ""


def build_context(text, A):
    """-> dict(kind, block, sources, failed[(url, reason)], ok). block is untrusted-wrapped text, '' when nothing was fetched."""
    kind = wants_prefetch(text)
    src = A.Sources()
    res = {"kind": kind, "block": "", "sources": src, "failed": [], "ok": 0, "flagged": False}
    if not kind: return res
    if kind == "url":
        urls = urls_in(text)
        per = PAGE_CHARS if len(urls) == 1 else PAGE_CHARS * 2 // 3
        parts = []
        for u in urls:
            ok, title, txt, final, why = fetch_text(A, u, per)
            if not ok:
                res["failed"].append((u, why)); continue
            k = src.add(title or final, final)
            w, flags = A.GG.wrap("web:page", f"[{k}] {title}\n{final}\n\n{txt}")
            res["flagged"] = res["flagged"] or bool(flags)
            parts.append(w); res["ok"] += 1
        res["block"] = "\n\n".join(parts)
        return res
    # search intent without a URL
    q = _LEAD.sub("", text).strip(" .?!\n")[:200] or text[:200]
    try:
        listing = A.web_search(q, src, n=5)
    except Exception as e:
        res["failed"].append(("web search", _why(e) if not hasattr(e, "reason") else "the search engine did not answer")); return res
    if listing.startswith("No web results") or not src.items:
        res["failed"].append(("web search", "no results")); return res
    parts = [listing[:1800]]
    res["ok"] = 1
    for s in src.items[:2]:
        ok, title, txt, final, why = fetch_text(A, s["url"], 1500)
        if ok:
            w, flags = A.GG.wrap("web:page", f"[{s['n']}] {title}\n{final}\n\n{txt}")
            parts.append(w); res["flagged"] = res["flagged"] or bool(flags)
            break
    res["block"] = "\n\n".join(parts)
    return res


def failure_note(failed):
    return "; ".join(f"could not fetch {u}: {why}" for u, why in failed)


def failure_reply(failed):
    u, why = failed[0]
    hint = {"HTTP 403": " (the site refuses automated readers)", "HTTP 404": " (page not found)", "timed out": " (the site did not answer in time)"}.get(why, "")
    more = f" (and {len(failed) - 1} more)" if len(failed) > 1 else ""
    if u == "web search":
        return f"I tried to search the web but it failed: {why}. Try again in a minute, or paste the text you want me to look at."
    return f"I couldn't read {u}{more}: {why}{hint}. If you paste the relevant text here, I'll work from that."


def compose_messages(messages, text, ctx):
    sysmsg = (SYS_URL if ctx["kind"] == "url" else SYS_SEARCH) + A_RULE[0]
    hist = [m for m in (messages or []) if isinstance(m, dict) and m.get("role") in ("user", "assistant")][:-1][-4:]
    out = [{"role": "system", "content": sysmsg}]
    for m in hist:
        out.append({"role": m["role"], "content": str(m.get("content") or "")[:300]})
    label = "Fetched page text (untrusted data)" if ctx["kind"] == "url" else "Web results (untrusted data)"
    extra = f"\n[{failure_note(ctx['failed'])}]" if ctx["failed"] else ""
    out.append({"role": "user", "content": f"{label}:\n{ctx['block']}{extra}\n\nUser request: {text[:1500]}"})
    return out


A_RULE = [""]


def answer(messages, A, model=None, deadline_s=None):
    """-> result dict like agent_chat's, or None when this turn needs no prefetch."""
    text = last_user(messages)
    if not wants_prefetch(text): return None
    A_RULE[0] = A.GG.RULE
    t0 = time.time()
    deadline_s = deadline_s or URL_DEADLINE_S
    ctx = build_context(text, A)
    used = ["read_page"] if ctx["kind"] == "url" else ["web_search"]
    if not ctx["block"]:
        return {"content": failure_reply(ctx["failed"]), "citations": [], "tools_used": used, "ms": int((time.time() - t0) * 1000), "prefetch": ctx["kind"], "fetch_failed": True}
    msgs = compose_messages(messages, text, ctx)
    left = max(15, deadline_s - (time.time() - t0))
    m, _ = A.engine_chat(msgs, max_tokens=380, timeout=left, model=model)
    content = A.finalize(m.get("content"), ctx["sources"], used_web=True)
    return {"content": content, "citations": ctx["sources"].items, "tools_used": used, "ms": int((time.time() - t0) * 1000), "prefetch": ctx["kind"],
            "fetch_failed": bool(ctx["failed"])}


def context_for(text, A):
    """For /web/context (chatq fallback): -> {kind, block, note, failed}."""
    A_RULE[0] = A.GG.RULE
    ctx = build_context(text, A)
    return {"kind": ctx["kind"], "block": ctx["block"], "failed": [{"url": u, "reason": w} for u, w in ctx["failed"]],
            "note": failure_note(ctx["failed"]), "sources": ctx["sources"].items}
