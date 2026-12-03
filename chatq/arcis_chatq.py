#!/usr/bin/env python3
"""arcis-chatq: Arcis chat-quality gateway (Track A). Loopback only, stdlib only, no cloud AI.

OpenAI-compatible /v1 in front of the Arcis engine (127.0.0.1:8080/v1). Adds, for the virtual models
`arcis-auto` (route), `arcis-fast` (always small) and `arcis-think` (always big + deep thinking):

  1. streaming passthrough (stream=true SSE, chunk by chunk; stream=false JSON),
  2. difficulty routing small <-> big (heuristic classifier, measured on eval/chat),
  3. thinking toggle  (request field arcis.think = auto|on|off),
  4. optional second-model answer check (arcis.check = true),
  5. the tuned Arcis persona (persona/arcis.md, scored by eval/chat/run_eval.py),
  6. rolling summarization of long chats (summary cached per conversation, computed in the background
     so a reply never waits on it; falls back to dropping the oldest turns when no summary is ready).

Any other model name is passed through to the engine (compaction still applies unless arcis.compact=false).
Local-first: engine /v1 first, then the model's own llama-server port from the catalog. Nothing here
starts or stops model units; a cold big model is woken only through its wake-on-demand proxy, and only
when MemAvailable allows it. Never: keys, wallets, orders, shell.

Extra endpoints: GET /health, GET /stats, POST /route, POST /compact, POST /check.
"""
import hashlib, json, os, re, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
E = os.environ.get
PORT = int(E("CHATQ_PORT", "8150"))
ENGINE = E("CHATQ_ENGINE", "http://127.0.0.1:8080").rstrip("/")
SMALL = E("CHATQ_SMALL", "qwen3-4b-instruct")
BIG = E("CHATQ_BIG", "gpt-oss-20b")
BIG_WARM_URL = E("CHATQ_BIG_WARM_URL", "http://127.0.0.1:8181/health")   # backend behind the wake proxy
BIG_COLD_MIN_FREE_GB = float(E("CHATQ_BIG_COLD_MIN_FREE_GB", "14"))       # wake a cold big model only above this
CATALOG = E("CHATQ_CATALOG", "/opt/llama/models/catalog.json")
STATE = E("CHATQ_STATE", "/var/lib/arcis-chatq")
PERSONA_FILE = E("CHATQ_PERSONA", os.path.join(HERE, "persona", "arcis.md"))
HARD_AT = float(E("CHATQ_HARD_AT", "1.0"))        # classifier score >= this -> big
COLD_HARD_AT = float(E("CHATQ_COLD_HARD_AT", "2.0"))  # ... and >= this when the big model is cold
CTX_HIGH = int(E("CHATQ_CTX_HIGH", "3000"))       # est. history tokens before compaction kicks in
CTX_LOW = int(E("CHATQ_CTX_LOW", "1500"))         # verbatim recent history kept after compaction
KEEP_RECENT = 4                                     # always keep the last N turns verbatim
AUTO_MODELS = ("arcis-auto", "arcis-fast", "arcis-think")
THINK_STYLE = {"gpt-oss-20b": "effort", "glm-4.7-flash": "toggle", "qwen3.5-35b-a3b": "toggle",
               "qwen3.5-9b": "toggle", "qwen3.5-4b": "toggle", "qwen3-4b-instruct": "none",
               "qwen3-30b-a3b-instruct": "none"}
UA = "arcis-chatq/1 (loopback)"
VERSION = "1.0"

def now(): return time.time()
def est_tokens(s): return int(len(s or "") / 3.6) + 1
def msg_text(m):
    c = m.get("content")
    if isinstance(c, list): return " ".join(p.get("text", "") for p in c if isinstance(p, dict))
    return c or ""

# ------------------------------------------------------------------ difficulty classifier
_HARD = [
    (r"```|^\s*(def|class|function|fn|pub fn|import|#include|SELECT|const|let|var)\b", 2.0, "code"),
    (r"\b(prove|proof|derive|derivation|lemma|theorem)\b", 2.5, "proof"),
    (r"\b(analy[sz]e|analysis|evaluate|assess|critique|audit)\b", 1.5, "analysis"),
    (r"\b(compare|comparison|versus|vs\.?|trade-?offs?|pros and cons|which is better)\b", 1.5, "compare"),
    (r"\b(design|architect(ure)?|strategy|roadmap|migration plan|system for)\b", 1.0, "design"),
    (r"\b(debug|bug|stack ?trace|traceback|exception|segfault|panic|race condition|deadlock|refactor|optimi[sz]e|memory leak|leaks?|error:|fails? (with|to)|crash(es|ing)?|not working)\b", 1.5, "debug"),
    (r"\b(write|implement|build|create|generate)\b.{0,40}\b(function|script|program|class|module|api|parser|regex|query|sql|tests?|algorithm|server|cli)\b", 2.0, "write-code"),
    (r"\b(step[- ]by[- ]step|in detail|detailed|thorough(ly)?|deep dive|comprehensive|rigorous)\b", 1.5, "depth"),
    (r"\b(why|how) (does|do|is|are|would|could|can|did)\b", 0.75, "why-how"),
    (r"\b(integral|derivative|equation|solve|probability|expected value|matrix|eigen\w*|calculate|compute|complexity|big-?o)\b", 1.5, "math"),
    (r"\d+(\.\d+)?\s*[\^*/×÷]\s*\d+|\b\d{3,}\s*[-+]\s*\d{3,}\b", 0.75, "arithmetic"),
    (r"\b(backtest|sharpe|drawdown|volatility|regime|arbitrage|hedg(e|ing)|position siz\w+)\b", 1.0, "quant"),
    (r"\b(explain|walk me through)\b", 0.5, "explain"),
    (r"\b(edge cases?|corner cases?|invariants?|concurren\w+|thread[- ]safe|security|threat model|vulnerab\w+)\b", 1.0, "rigor"),
    (r"\b(plan|outline|itinerary|schedule)\b.{0,30}\b(for|of)\b", 0.5, "plan"),
    (r"\b(doi|citation|cite|paper by|study by|references?)\b", 1.0, "citation"),
    (r"\ball \w+ are \w+|\b(syllogism|logic puzzle|riddle|paradox)\b|\bdefinitely\b.{0,40}\?", 1.0, "logic"),
    (r"\b(compound(ed|ing)?|interest rate|annuit\w+|amortiz\w+|show (the|your) (calculation|work|math))\b", 1.5, "finance-math"),
    (r"\b(guarantee[sd]?|risk-?free|no risk)\b", 1.0, "too-good"),
]
_EASY = [
    (r"^\s*(hi|hello|hey|yo|thanks|thank you|thx|ok|okay|cool|nice|great|good (morning|night|evening|afternoon))\b", -2.0, "greeting"),
    (r"\b(what time|what's the date|what day is|translate|define|definition of|synonym|antonym|spell)\b", -1.0, "lookup"),
    (r"\b(summari[sz]e|tl;?dr|rephrase|rewrite|shorten|fix (the )?(grammar|typos?|spelling)|make it (shorter|friendlier|formal))\b", -1.0, "rewrite"),
    (r"^\s*(yes|no|sure|nope|yep)\b", -1.5, "ack"),
]
_HARD_RE = [(re.compile(p, re.I | re.M), w, n) for p, w, n in _HARD]
_EASY_RE = [(re.compile(p, re.I | re.M), w, n) for p, w, n in _EASY]

def classify(text, n_turns=0):
    """-> {"score": float, "hard": bool, "reasons": [..]}. Deterministic; tuned on eval/chat/cases.jsonl."""
    t = (text or "").strip(); score = 0.0; why = []
    for rx, w, n in _HARD_RE:
        if rx.search(t): score += w; why.append(n)
    hard_hits = len(why)
    for rx, w, n in _EASY_RE:
        if rx.search(t): score += w; why.append(n)
    words = len(t.split())
    if words > 250: score += 2.5; why.append("very-long")
    elif words > 100: score += 1.5; why.append("long")
    elif words > 40: score += 0.75; why.append("medium")
    elif words <= 6 and not hard_hits: score -= 1.0; why.append("short")
    if t.count("?") >= 2: score += 1.0; why.append("multi-question")
    if len(re.findall(r"^\s*([-*•]|\d+[.)])\s+\S", t, re.M)) >= 3: score += 1.5; why.append("requirements-list")
    if n_turns >= 12 and hard_hits: score += 0.5; why.append("long-thread")
    return {"score": round(score, 2), "hard": score >= HARD_AT, "reasons": why}

# ------------------------------------------------------------------ upstream helpers
_CAT = {"t": 0, "m": {}}
def catalog():
    if now() - _CAT["t"] > 60:
        try:
            c = json.load(open(CATALOG)); c = c if isinstance(c, list) else c.get("models", [])
            _CAT["m"] = {m["instance"]: m for m in c}
        except Exception:
            pass
        _CAT["t"] = now()
    return _CAT["m"]

def mem_available_gb():
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"): return int(line.split()[1]) / 1048576
    except Exception:
        pass
    return 0.0

def url_ok(url, timeout=2):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False

def big_warm(): return url_ok(BIG_WARM_URL)

class Upstream(Exception):
    def __init__(self, code, msg): super().__init__(msg); self.code = code

def open_chat(payload, timeout=900):
    """POST /v1/chat/completions: engine first, then the model's own port (local-first fallback)."""
    body = json.dumps(payload).encode()
    hdr = {"Content-Type": "application/json", "User-Agent": UA}
    err = None
    for base in (ENGINE, None):
        if base is None:
            m = catalog().get(payload.get("model") or "")
            if not m or not m.get("port"): break
            base = f"http://127.0.0.1:{m['port']}"
        try:
            return urllib.request.urlopen(urllib.request.Request(base + "/v1/chat/completions", data=body, headers=hdr), timeout=timeout)
        except urllib.error.HTTPError as e:
            detail = e.read(2000).decode("utf-8", "replace")
            err = Upstream(e.code, f"{base}: HTTP {e.code} {detail[:300]}")
            if e.code < 500: raise err          # a 4xx is the request's fault; do not retry elsewhere
        except Exception as e:
            err = Upstream(502, f"{base}: {e.__class__.__name__}: {e}")
    raise err or Upstream(502, "no upstream")

def complete(model, messages, max_tokens=300, temperature=0.2, think="off", timeout=300):
    """Small non-streaming helper (summaries, checks). -> content str."""
    pl = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature, "stream": False}
    apply_think(pl, model, think)
    with open_chat(pl, timeout) as r:
        d = json.loads(r.read())
    return ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""

def apply_think(pl, model, think):
    style = THINK_STYLE.get(model, "none"); kw = dict(pl.get("chat_template_kwargs") or {})
    if style == "effort": kw["reasoning_effort"] = {"on": "high", "medium": "medium"}.get(think, "low")
    elif style == "toggle": kw["enable_thinking"] = think in ("on", "medium")
    if kw: pl["chat_template_kwargs"] = kw

# ------------------------------------------------------------------ routing decision
def last_user(messages):
    for m in reversed(messages or []):
        if m.get("role") == "user": return msg_text(m)
    return ""

def decide(model, messages, think="auto"):
    """-> route dict: model, tier, think (off|medium|on), score, reasons, note."""
    think = think if think in ("auto", "on", "off") else "auto"
    if model == "arcis-fast": think = "off"
    if model == "arcis-think": think = "on"
    n_turns = sum(1 for m in messages or [] if m.get("role") in ("user", "assistant"))
    c = classify(last_user(messages), n_turns)
    r = {"score": c["score"], "reasons": c["reasons"], "requested": model, "think": "off"}
    if model == "arcis-fast" or think == "off" and not c["hard"]:
        r.update(model=SMALL, tier="small"); return r
    want_big = think == "on" or c["hard"]
    if not want_big:
        r.update(model=SMALL, tier="small"); return r
    warm = big_warm()
    if not warm and think != "on":
        if c["score"] < COLD_HARD_AT:
            r.update(model=SMALL, tier="small", note=f"borderline ({c['score']}) and {BIG} is cold; answered fast"); return r
        if mem_available_gb() < BIG_COLD_MIN_FREE_GB:
            r.update(model=SMALL, tier="small", note=f"{BIG} is cold and only {mem_available_gb():.1f} GB RAM is free"); return r
    r.update(model=BIG, tier="big", warm=warm)
    if think == "on": r["think"] = "on"
    elif think == "auto" and c["score"] >= 5: r["think"] = "medium"
    else: r["think"] = "low" if THINK_STYLE.get(BIG) == "effort" else "off"
    if not warm: r["note"] = f"waking {BIG} (cold start, ~20-60 s)"
    return r

# ------------------------------------------------------------------ persona
_PERSONA = {"t": 0, "text": ""}
def persona():
    try:
        st = os.stat(PERSONA_FILE).st_mtime
        if st != _PERSONA["t"]: _PERSONA.update(t=st, text=open(PERSONA_FILE).read().strip())
    except Exception:
        pass
    return _PERSONA["text"]

def with_persona(messages):
    p = persona()
    if not p: return messages
    msgs = [dict(m) for m in messages]
    if msgs and msgs[0].get("role") == "system":
        if p[:60] not in msg_text(msgs[0]): msgs[0]["content"] = msg_text(msgs[0]).rstrip() + "\n\n" + p
    else:
        msgs.insert(0, {"role": "system", "content": p})
    return msgs

# ------------------------------------------------------------------ rolling summarization
SUM_DIR = os.path.join(STATE, "summaries")
_SUM_LOCK = threading.Lock(); _SUM_BUSY = set()
SUMMARY_PROMPT = ("You maintain the running memory of a chat between a user and Arcis. Merge the previous summary "
                  "(if any) with the new turns into ONE updated summary. Keep: the user's goals, facts and preferences "
                  "they stated, decisions made, numbers/names/paths that matter, and open questions. Drop pleasantries. "
                  "At most 180 words, terse bullet points, no preamble.")

def _hash_turns(turns):
    h = hashlib.sha256()
    for m in turns: h.update((m.get("role", "") + "\x00" + msg_text(m) + "\x01").encode("utf-8", "replace"))
    return h.hexdigest()[:24]

def _conv_key(key, turns):
    if key and re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", str(key)): return re.sub(r"[^A-Za-z0-9_-]", "_", str(key))
    return "h" + _hash_turns(turns[:2])

def _sum_load(k):
    try: return json.load(open(os.path.join(SUM_DIR, k + ".json")))
    except Exception: return []

def _sum_save(k, entries):
    os.makedirs(SUM_DIR, mode=0o700, exist_ok=True)
    tmp = os.path.join(SUM_DIR, f".{k}.{threading.get_ident()}.tmp")
    with open(tmp, "w") as f: json.dump(entries[-6:], f)
    os.replace(tmp, os.path.join(SUM_DIR, k + ".json"))

def _best_summary(k, turns):
    best = None
    for e in _sum_load(k):
        n = e.get("n", 0)
        if 0 < n <= len(turns) and (best is None or n > best["n"]) and _hash_turns(turns[:n]) == e.get("h"): best = e
    return best

def _cut_point(turns, start):
    """Smallest n >= start so turns[n:] fits CTX_LOW (keeping >= KEEP_RECENT turns verbatim)."""
    limit = max(start, len(turns) - KEEP_RECENT); n = start
    while n < limit and sum(est_tokens(msg_text(m)) for m in turns[n:]) > CTX_LOW: n += 1
    if n < len(turns) and turns[n].get("role") == "assistant" and n < limit: n += 1   # start verbatim part on a user turn
    return n

def summarize_into(k, turns, upto):
    """Extend the conversation summary to cover turns[:upto] (incremental). Blocking; call from a thread."""
    prev = _best_summary(k, turns[:upto]); start = prev["n"] if prev else 0
    if upto <= start: return prev
    chunk = turns[start:upto]
    lines = [f"{m.get('role')}: {msg_text(m)[:4000]}" for m in chunk]
    user = ("Previous summary:\n" + prev["s"] + "\n\n" if prev else "") + "New turns:\n" + "\n".join(lines)
    t0 = now()
    s = complete(SMALL, [{"role": "system", "content": SUMMARY_PROMPT}, {"role": "user", "content": user}], max_tokens=320, think="off").strip()
    if not s: return prev
    e = {"n": upto, "h": _hash_turns(turns[:upto]), "s": s[:3000], "t": now(), "secs": round(now() - t0, 1), "model": SMALL}
    with _SUM_LOCK:
        entries = [x for x in _sum_load(k) if x.get("n") != upto] + [e]
        entries.sort(key=lambda x: x.get("n", 0)); _sum_save(k, entries)
    STATS.note("summary", {"key": k, "covered": upto, "secs": e["secs"]})
    return e

def summarize_bg(k, turns):
    """Precompute the next summary in the background (one job per conversation)."""
    upto = _cut_point(turns, (_best_summary(k, turns) or {}).get("n", 0))
    if upto <= 0: return
    with _SUM_LOCK:
        if k in _SUM_BUSY: return
        _SUM_BUSY.add(k)
    def run():
        try: summarize_into(k, turns, upto)
        except Exception as ex: print(f"summary {k} failed: {ex}", file=sys.stderr, flush=True)
        finally:
            with _SUM_LOCK: _SUM_BUSY.discard(k)
    threading.Thread(target=run, daemon=True, name=f"sum-{k}").start()

def compact(messages, key=None, wait=False):
    """-> (messages, info). Never blocks on a model unless wait=True: when history is over CTX_HIGH and no
    summary is ready, the oldest turns are dropped for this request and a summary is computed in the background."""
    sys_msgs = []; i = 0
    while i < len(messages) and messages[i].get("role") == "system": sys_msgs.append(messages[i]); i += 1
    rest = messages[i:]
    if not rest: return messages, {"compacted": False}
    turns, last = rest[:-1], rest[-1:]
    total = sum(est_tokens(msg_text(m)) for m in turns)
    k = _conv_key(key, turns)
    info = {"compacted": False, "history_tokens": total, "key": k}
    if total <= CTX_HIGH:
        if total > 0.7 * CTX_HIGH and len(turns) > KEEP_RECENT: summarize_bg(k, turns)
        return messages, info
    e = _best_summary(k, turns)
    if wait and (not e or sum(est_tokens(msg_text(m)) for m in turns[e["n"]:]) > CTX_HIGH):
        e = summarize_into(k, turns, _cut_point(turns, (e or {}).get("n", 0))) or e
    if e:
        tail = turns[e["n"]:]
        sm = "Summary of the earlier part of this conversation (older turns were compacted):\n" + e["s"]
        info.update(compacted=True, mode="summary", covered_turns=e["n"])
    else:
        n = _cut_point(turns, 0); tail = turns[n:]
        sm = f"(The first {n} turns of this conversation were dropped to fit the context; a summary is being prepared.)"
        info.update(compacted=True, mode="truncate", dropped_turns=n)
    tail_tokens = sum(est_tokens(msg_text(m)) for m in tail)
    if tail_tokens > CTX_HIGH:     # summary is stale: trim anyway, and refresh it in the background
        n2 = _cut_point(tail, 0); tail = tail[n2:]; info["dropped_after_summary"] = n2
    if not e or tail_tokens > 0.7 * CTX_HIGH: summarize_bg(k, turns)
    if sys_msgs:
        s0 = dict(sys_msgs[0]); s0["content"] = msg_text(s0).rstrip() + "\n\n" + sm; sys_out = [s0] + sys_msgs[1:]
    else:
        sys_out = [{"role": "system", "content": sm}]
    info["history_tokens_after"] = sum(est_tokens(msg_text(m)) for m in tail) + est_tokens(sm)
    return sys_out + tail + last, info

# ------------------------------------------------------------------ answer check
CHECK_PROMPT = ("You are a strict, terse reviewer of another assistant's answer. Check it for factual errors, "
                "wrong math or code, contradictions, unsafe advice, and whether it actually answers the question. "
                "Reply with exactly OK if it is correct and answers the question. Otherwise reply ISSUE: followed by "
                "one short sentence naming the most important problem. No other text.")

def check_answer(question, answer, answered_by):
    checker = BIG if (answered_by == SMALL and big_warm()) else SMALL
    t0 = now()
    try:
        out = complete(checker, [{"role": "system", "content": CHECK_PROMPT},
                                 {"role": "user", "content": f"Question:\n{question[:6000]}\n\nAnswer:\n{answer[:8000]}"}],
                       max_tokens=160 if checker == BIG else 80, temperature=0.0, think="off", timeout=180).strip()
    except Exception as e:
        return {"ok": None, "error": str(e)[:200], "model": checker}
    ok = out.upper().startswith("OK")
    note = "" if ok else re.sub(r"^ISSUE:\s*", "", out, flags=re.I)[:400]
    return {"ok": ok, "note": note, "model": checker, "secs": round(now() - t0, 1)}

# ------------------------------------------------------------------ stats
class _Stats:
    def __init__(self): self.lock = threading.Lock(); self.rows = []; self.events = []
    def add(self, row):
        with self.lock:
            self.rows.append(row); self.rows[:] = self.rows[-300:]
        try:
            os.makedirs(STATE, exist_ok=True)
            p = os.path.join(STATE, "requests.jsonl")
            if os.path.exists(p) and os.path.getsize(p) > 4 << 20: os.replace(p, p + ".1")
            with open(p, "a") as f: f.write(json.dumps(row) + "\n")
        except Exception:
            pass
    def note(self, kind, d):
        with self.lock: self.events.append({"t": now(), "kind": kind, **d}); self.events[:] = self.events[-100:]
    def summary(self):
        with self.lock: rows = list(self.rows); ev = list(self.events[-20:])
        out = {"requests": len(rows), "by_model": {}, "recent_events": ev}
        for r in rows:
            b = out["by_model"].setdefault(r.get("model"), {"n": 0, "ttft": [], "gen_tps": [], "total": []})
            b["n"] += 1
            for k in ("ttft", "gen_tps", "total"):
                if r.get(k) is not None: b[k].append(r[k])
        for b in out["by_model"].values():
            for k in ("ttft", "gen_tps", "total"):
                v = sorted(b.pop(k)); b[k + "_p50"] = v[len(v) // 2] if v else None
        return out
STATS = _Stats()

# ------------------------------------------------------------------ HTTP
def chunk(cid, model, delta=None, finish=None, extra=None):
    d = {"id": cid, "object": "chat.completion.chunk", "created": int(now()), "model": model,
         "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if extra: d["arcis"] = extra
    return d

class H(BaseHTTPRequestHandler):
    server_version = "arcis-chatq/" + VERSION
    protocol_version = "HTTP/1.0"    # close-delimited; SSE goes straight through
    def log_message(self, fmt, *a): pass

    def j(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.send_header("Cache-Control", "no-store"); self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4 << 20: raise ValueError("body too large")
        try: return json.loads(self.rfile.read(n) or b"{}")
        except Exception: raise ValueError("invalid json")

    def do_GET(self):
        if self.client_address[0] != "127.0.0.1": return self.j(403, {"error": "loopback only"})
        p = self.path.split("?")[0]
        if p == "/health":
            return self.j(200, {"status": "ok", "service": "arcis-chatq", "version": VERSION, "engine": url_ok(ENGINE + "/health"),
                                "small": SMALL, "big": BIG, "big_warm": big_warm(), "mem_available_gb": round(mem_available_gb(), 1),
                                "persona": bool(persona()), "models": list(AUTO_MODELS)})
        if p == "/stats": return self.j(200, STATS.summary())
        if p == "/v1/models":
            data = [{"id": m, "object": "model", "owned_by": "arcis-chatq", "created": 0} for m in AUTO_MODELS]
            try:
                with urllib.request.urlopen(ENGINE + "/v1/models", timeout=5) as r: data += json.loads(r.read()).get("data", [])
            except Exception:
                pass
            return self.j(200, {"object": "list", "data": data})
        return self.j(404, {"error": "not found"})

    def do_POST(self):
        if self.client_address[0] != "127.0.0.1": return self.j(403, {"error": "loopback only"})
        p = self.path.split("?")[0]
        try: b = self.body()
        except ValueError as e: return self.j(400, {"error": str(e)})
        try:
            if p == "/v1/chat/completions": return self.chat(b)
            if p == "/route":
                msgs = b.get("messages") or [{"role": "user", "content": str(b.get("text") or "")}]
                return self.j(200, decide(b.get("model") or "arcis-auto", msgs, b.get("think") or "auto"))
            if p == "/compact":
                msgs, info = compact(b.get("messages") or [], b.get("key"), bool(b.get("wait")))
                return self.j(200, {"messages": msgs, **info})
            if p == "/check":
                return self.j(200, check_answer(str(b.get("question") or ""), str(b.get("answer") or ""), b.get("answered_by") or SMALL))
            if p == "/classify":
                return self.j(200, classify(str(b.get("text") or ""), int(b.get("turns") or 0)))
        except Upstream as e:
            return self.j(e.code if 400 <= e.code < 600 else 502, {"error": {"message": str(e)[:400], "type": "upstream"}})
        except Exception as e:
            return self.j(500, {"error": {"message": f"{e.__class__.__name__}: {e}"[:400], "type": "internal"}})
        return self.j(404, {"error": "not found"})

    # -------------------------------------------------------------- chat
    def chat(self, b):
        msgs = b.get("messages")
        if not isinstance(msgs, list) or not msgs: return self.j(400, {"error": {"message": "messages required"}})
        opts = b.pop("arcis", None) or {}
        model = b.get("model") or "arcis-auto"
        auto = model in AUTO_MODELS
        t0 = now()
        if auto:
            route = decide(model, msgs, opts.get("think") or "auto")
            if opts.get("persona", True): msgs = with_persona(msgs)
        else:
            route = {"model": model, "tier": "explicit", "think": opts.get("think") or "keep"}
        info = {"compacted": False}
        if opts.get("compact", True): msgs, info = compact(msgs, opts.get("key"))
        pl = dict(b, model=route["model"], messages=msgs)
        if auto or route["think"] in ("on", "off", "medium", "low"):
            pl.pop("chat_template_kwargs", None) if auto else None
            apply_think(pl, route["model"], route["think"])
        if route["model"] == BIG and route.get("think") in ("on", "medium"):
            pl["max_tokens"] = max(int(pl.get("max_tokens") or 0), 3000 if route["think"] == "on" else 2000)
        elif auto and not pl.get("max_tokens"):
            pl["max_tokens"] = 1200
        meta = {"route": route, "context": info}
        stream = bool(b.get("stream"))
        try:
            up = open_chat(dict(pl, stream=stream))
        except Upstream as e:
            if auto and route["model"] != SMALL:      # big model refused/unavailable -> answer fast instead
                route.update(model=SMALL, tier="small", fallback=str(e)[:200], think="off"); pl["model"] = SMALL
                pl.pop("chat_template_kwargs", None); apply_think(pl, SMALL, "off"); pl["max_tokens"] = min(int(pl.get("max_tokens") or 1200), 1200)
                up = open_chat(dict(pl, stream=stream))
            else:
                raise
        row = {"t": t0, "model": route["model"], "tier": route.get("tier"), "score": route.get("score"), "think": route.get("think"),
               "stream": stream, "compacted": info.get("compacted"), "check": bool(opts.get("check"))}
        if not stream:
            with up as r: d = json.loads(r.read())
            content = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            tim = d.get("timings") or {}
            if opts.get("check") and content:
                ck = check_answer(last_user(b.get("messages")), content, route["model"]); meta["check"] = ck
                if ck.get("ok") is False and ck.get("note"):
                    d["choices"][0]["message"]["content"] = content + f"\n\n> ⚠ Second check ({ck['model']}): {ck['note']}"
            d["arcis"] = meta
            row.update(total=round(now() - t0, 2), gen_tps=tim.get("predicted_per_second"), prompt_n=tim.get("prompt_n"), pred_n=tim.get("predicted_n"))
            STATS.add(row)
            self.after(b, opts, msgs, content)
            return self.j(200, d)
        # streaming
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no"); self.end_headers()
        cid = "chatq-" + hashlib.sha1(f"{t0}{id(self)}".encode()).hexdigest()[:16]
        def emit(obj):
            self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n"); self.wfile.flush()
        content, ttft, tim, finish = "", None, {}, None
        try:
            emit(chunk(cid, route["model"], {"role": "assistant"}, extra=meta))
            with up as r:
                for raw in r:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"): continue
                    data = line[5:].strip()
                    if data == "[DONE]": break
                    try: ev = json.loads(data)
                    except Exception: continue
                    if ev.get("timings"): tim = ev["timings"]
                    for ch in ev.get("choices") or []:
                        dl = ch.get("delta") or {}
                        if (dl.get("content") or dl.get("reasoning_content")) and ttft is None: ttft = now() - t0
                        if dl.get("content"): content += dl["content"]
                        if ch.get("finish_reason"): finish = ch["finish_reason"]
                    self.wfile.write(b"data: " + data.encode() + b"\n\n"); self.wfile.flush()
            if opts.get("check") and content:
                ck = check_answer(last_user(b.get("messages")), content, route["model"])
                d = {"check": ck}
                if ck.get("ok") is False and ck.get("note"):
                    emit(chunk(cid, route["model"], {"content": f"\n\n> ⚠ Second check ({ck['model']}): {ck['note']}"}, extra=d))
                else:
                    emit(chunk(cid, route["model"], {}, extra=d))
            row.update(ttft=round(ttft, 2) if ttft else None, total=round(now() - t0, 2), gen_tps=tim.get("predicted_per_second"),
                       prompt_n=tim.get("prompt_n"), pred_n=tim.get("predicted_n"), finish=finish)
            emit(chunk(cid, route["model"], {}, finish=None, extra={"done": True, "stats": {k: row.get(k) for k in ("ttft", "total", "gen_tps", "prompt_n", "pred_n")}}))
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            row["client_gone"] = True
        except Exception as e:
            row["error"] = str(e)[:200]
            try: emit({"error": {"message": f"stream failed: {e}"[:300]}})
            except Exception: pass
        STATS.add(row)
        self.after(b, opts, msgs, content)

    def after(self, b, opts, msgs, content):
        """Rolling summarization: precompute the next summary once history nears CTX_HIGH."""
        if not opts.get("compact", True) or not content: return
        try:
            full = list(b.get("messages") or []) + [{"role": "assistant", "content": content}]
            i = 0
            while i < len(full) and full[i].get("role") == "system": i += 1
            turns = full[i:]
            if sum(est_tokens(msg_text(m)) for m in turns) > 0.7 * CTX_HIGH and len(turns) > KEEP_RECENT:
                summarize_bg(_conv_key(opts.get("key"), turns), turns)
        except Exception:
            pass

def main():
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H); srv.daemon_threads = True
    print(f"arcis-chatq {VERSION} on 127.0.0.1:{PORT} engine={ENGINE} small={SMALL} big={BIG}", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
