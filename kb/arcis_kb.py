#!/usr/bin/env python3
"""arcis-kb: local memory + knowledge service for Arcis (Track B, ROADMAP items 7-10).

Loopback only (127.0.0.1:8160). All models are local llama-server instances; no cloud AI.
  7  POST /recall            rank hearth facts for a message: dense (bge-m3 -> qwen3-embedding) + BM25,
                             reciprocal-rank fusion, cross-encoder rerank (bge-reranker-v2-m3 -> qwen3-reranker).
                             Stateless apart from an embedding cache; arcis-botd keeps a keyword fallback.
  8  POST /docs/add          add a document (PDF via poppler pdftotext, text/markdown/code) to a scope
     GET  /docs              list documents in the caller's scopes
     POST /docs/delete       delete one (must be in the caller's scopes)
     POST /search            hybrid passage search with citations
     POST /ask               answer from passages with [S#] citations (engine /v1, local model)
  9  POST /kb/reindex        index HANDOFF/ROADMAP + tracked repo files (scope "kb", admin only; secrets excluded)
 10  POST /review/scan       propose facts from admin hearth sessions (never member m-* sessions)
     GET  /review            pending proposals;  POST /review/decide {id, action approve|reject, text?}
     GET  /health

Every route except /health and /recall needs the X-KB-Token header (file /etc/arcis-kb/token, group
arcis-kb-rpc). Scope is decided by the caller (coven-bot from the coven session role): admins pass
["admin","shared","kb"], members pass ["shared","member:<user>"]. arcis-kb only validates the scope strings.
"""
import base64, hashlib, hmac, json, math, os, re, sqlite3, subprocess, tempfile, threading, time, urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
try:
    import numpy as np
except Exception:   # pure-python fallback; slower but correct
    np = None

DATA = os.environ.get("KB_DATA", "/var/lib/arcis-kb")
PORT = int(os.environ.get("KB_PORT", "8160"))
TOKEN_FILE = os.environ.get("KB_TOKEN_FILE", "/etc/arcis-kb/token")
ENGINE = os.environ.get("KB_ENGINE", "http://127.0.0.1:8080").rstrip("/")
CHAT_MODEL = os.environ.get("KB_CHAT_MODEL", "qwen3-4b-instruct")
HEARTH = os.environ.get("KB_HEARTH_URL", "http://127.0.0.1:8130").rstrip("/")
KB_ROOTS = os.environ.get("KB_ROOTS", "/opt/coven/handoff:docs,/var/lib/coven-improve/coven:git,/var/lib/coven-improve/engine:git,/opt/arcis/arcis-bot:git")
REVIEW_EVERY_S = int(os.environ.get("KB_REVIEW_EVERY_S", str(6 * 3600)))
REINDEX_EVERY_S = int(os.environ.get("KB_REINDEX_EVERY_S", str(24 * 3600)))
UA = "arcis-kb/1"
RECALL_POOL = int(os.environ.get("KB_RECALL_POOL", "10"))          # facts sent to the cross-encoder per chat turn
SEARCH_RERANK_S = float(os.environ.get("KB_SEARCH_RERANK_S", "15"))
ASK_LLM_S = float(os.environ.get("KB_ASK_LLM_S", "35"))            # keeps /ask under coven's 60 s forward limit
RECALL_RERANK_S = float(os.environ.get("KB_RECALL_RERANK_S", "6"))  # past this, keep the fused (dense+bm25) order

def _backends(name, default):
    out = []
    for part in os.environ.get(name, default).split(","):
        if "|" in part:
            u, m = part.split("|", 1); u = u.strip().rstrip("/")
            if u.startswith("http://127.0.0.1:") or u.startswith("http://localhost:"): out.append((u, m.strip()))
    return out

EMBEDDERS = _backends("KB_EMBED", "http://127.0.0.1:8111|bge-m3,http://127.0.0.1:8110|qwen3-embedding-0.6b")
RERANKERS = _backends("KB_RERANK", "http://127.0.0.1:8114|bge-reranker-v2-m3,http://127.0.0.1:8113|qwen3-reranker-0.6b")
QUERY_PREFIX = {"qwen3-embedding-0.6b": "Instruct: Given a question, retrieve stored facts or passages that answer it\nQuery: "}
SCOPE_RE = re.compile(r"^(admin|shared|kb|member:[A-Za-z0-9_-]{1,32})$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,96}$")
CRED_RE = re.compile(r"(?i)\b(password|passwd|passphrase|secret|api[_ -]?key|private key|seed phrase|mnemonic|token|bearer)\b")
LONG_TOKEN_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b|\b(?=[A-Za-z0-9_\-+/]*\d)(?=[A-Za-z0-9_\-+/]*[A-Za-z])[A-Za-z0-9_\-+/]{40,}={0,2}")
ASSIGN_SECRET_RE = re.compile(r"(?i)((?:password|passwd|secret|api[_-]?key|token|private[_-]?key|client[_-]?secret|auth)[\w.-]*\s*[:=]\s*)(['\"]?)[^\s'\"]{6,}")
PRIVKEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_lock = threading.RLock()
_vec_cache = {}            # (model, scopes-key) -> (version, ids, matrix)
_version = [0]
_jobs = {"reindex": None, "review": None}

# ------------------------------------------------------------------ storage
def db():
    c = sqlite3.connect(os.path.join(DATA, "kb.db"), timeout=30)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    os.makedirs(os.path.join(DATA, "files"), exist_ok=True)
    with _lock, db() as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS emb(model TEXT NOT NULL, h TEXT NOT NULL, v BLOB NOT NULL, PRIMARY KEY(model, h));
        CREATE TABLE IF NOT EXISTS docs(id TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL, name TEXT NOT NULL,
            kind TEXT NOT NULL, source TEXT, sha TEXT NOT NULL, pages INTEGER, chars INTEGER, chunks INTEGER,
            embedded INTEGER DEFAULT 0, status TEXT NOT NULL, note TEXT, created REAL NOT NULL, updated REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS docs_scope ON docs(scope);
        CREATE UNIQUE INDEX IF NOT EXISTS docs_source ON docs(scope, source) WHERE source IS NOT NULL;
        CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY AUTOINCREMENT, doc TEXT NOT NULL, ord INTEGER NOT NULL,
            page INTEGER, loc TEXT, text TEXT NOT NULL, h TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc);
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, content='chunks', content_rowid='id');
        CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text); END;
        CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES('delete', old.id, old.text); END;
        CREATE TABLE IF NOT EXISTS review(id TEXT PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL, target_id TEXT, target_text TEXT,
            session TEXT, evidence TEXT, score REAL, status TEXT NOT NULL DEFAULT 'pending', created REAL NOT NULL,
            decided REAL, decided_by TEXT, result TEXT);
        CREATE TABLE IF NOT EXISTS review_cursor(session TEXT PRIMARY KEY, n INTEGER NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        """)

def bump(): _version[0] += 1

def sha(s): return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()

def new_id(prefix):
    return prefix + time.strftime("%Y%m%d%H%M%S") + "-" + os.urandom(3).hex()

# ------------------------------------------------------------------ models
def _post(url, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())

def _up(url):
    try:
        with urllib.request.urlopen(url + "/health", timeout=2) as r: return r.status == 200
    except Exception: return False

def _norm(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]

def _pack(v):
    import array
    return array.array("f", v).tobytes()

def _unpack(b):
    import array
    a = array.array("f"); a.frombytes(b); return list(a) if np is None else np.frombuffer(b, dtype=np.float32)

def embed(texts, query=False, timeout=120, batch=8):
    """-> (model, [vec]) using the first embedder that is up; cached by (model, sha). (None, None) if none is up."""
    for url, model in EMBEDDERS:
        if not _up(url): continue
        pre = QUERY_PREFIX.get(model, "") if query else ""
        ins = [pre + t for t in texts]
        keys = [sha(t) for t in ins]
        out = [None] * len(ins)
        with db() as c:
            for i, k in enumerate(keys):
                r = c.execute("SELECT v FROM emb WHERE model=? AND h=?", (model, k)).fetchone()
                if r: out[i] = _unpack(r["v"])
        todo = [i for i in range(len(ins)) if out[i] is None]
        try:
            for b0 in range(0, len(todo), batch):
                idx = todo[b0:b0 + batch]
                d = _post(url + "/v1/embeddings", {"input": [ins[i][:6000] for i in idx]}, timeout)
                vecs = [e["embedding"] for e in sorted(d["data"], key=lambda e: e.get("index", 0))]
                with _lock, db() as c:
                    for i, v in zip(idx, vecs):
                        v = _norm(v); b = _pack(v); out[i] = _unpack(b)
                        if not query: c.execute("INSERT OR REPLACE INTO emb(model,h,v) VALUES(?,?,?)", (model, keys[i], b))
            return model, out
        except Exception:
            continue
    return None, None

def rerank(query, docs, timeout=60, budget=None):
    """-> (model, [score]) aligned with docs, or (None, None). budget: give up (keep fused order) after this many seconds."""
    t0 = time.time()
    for url, model in RERANKERS:
        if budget is not None and time.time() - t0 > budget: break
        if not _up(url): continue
        try:
            scores = [None] * len(docs)
            for b0 in range(0, len(docs), 16):
                part = [d[:2000] for d in docs[b0:b0 + 16]]
                d = _post(url + "/v1/rerank", {"query": query[:2000], "documents": part, "top_n": len(part)}, timeout)
                for r in d.get("results", []):
                    scores[b0 + int(r["index"])] = float(r["relevance_score"])
            if any(s is None for s in scores): continue
            return model, scores
        except Exception:
            continue
    return None, None

def chat(messages, max_tokens=700, timeout=120, json_mode=False):
    body = {"model": CHAT_MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": 0.2, "stream": False}
    if json_mode: body["response_format"] = {"type": "json_object"}
    d = _post(ENGINE + "/v1/chat/completions", body, timeout)
    return (d["choices"][0]["message"].get("content") or "").strip()

# ------------------------------------------------------------------ ranking
STOP = set("the a an and or of to in on for is are was were be been it its this that with as at by from what which who whom how when where why do does did my me i you your we our they them their there here about can could should would will just not no yes have has had into than then so if".split())

def toks(s):
    return [w for w in re.findall(r"[a-z0-9_]+", s.lower()) if len(w) > 1 and w not in STOP]

def bm25(query, texts, k1=1.4, b=0.75):
    q = toks(query); docs = [toks(t) for t in texts]
    if not q or not docs: return [0.0] * len(texts)
    N = len(docs); avg = sum(len(d) for d in docs) / N or 1.0
    df = {}
    for d in docs:
        for w in set(d): df[w] = df.get(w, 0) + 1
    out = []
    for d in docs:
        tf = {}
        for w in d: tf[w] = tf.get(w, 0) + 1
        s = 0.0
        for w in q:
            if w in tf:
                idf = math.log(1 + (N - df[w] + 0.5) / (df[w] + 0.5))
                s += idf * tf[w] * (k1 + 1) / (tf[w] + k1 * (1 - b + b * len(d) / avg))
        out.append(s)
    return out

def _dots(qv, vecs):
    if np is not None:
        m = np.vstack(vecs) if not isinstance(vecs, np.ndarray) else vecs
        return (m @ np.asarray(qv, dtype=np.float32)).tolist()
    return [sum(a * b for a, b in zip(qv, v)) for v in vecs]

def rrf(rankings, k=60):
    sc = {}
    for rk in rankings:
        for pos, i in enumerate(rk): sc[i] = sc.get(i, 0.0) + 1.0 / (k + pos + 1)
    return sorted(sc, key=lambda i: -sc[i])

def hybrid(query, texts, k, vecs=None, model=None, lex=None, pool=30, use_rerank=True, rerank_timeout=60):
    """Rank texts for query. vecs (optional) are precomputed doc vectors for `model`."""
    method = []
    n = len(texts)
    lex = lex if lex is not None else bm25(query, texts)
    lex_rank = [i for i in sorted(range(n), key=lambda i: -lex[i]) if lex[i] > 0]
    dense = [0.0] * n; dense_rank = []
    if vecs is None:
        model, vecs = embed(texts, timeout=30)
    if vecs is not None:
        qm, qv = embed([query], query=True, timeout=15)
        if qm == model and qv:
            dense = _dots(qv[0], vecs)
            dense_rank = sorted(range(n), key=lambda i: -dense[i])
            method.append("dense:" + model)
    if lex_rank: method.append("bm25")
    order = rrf([r for r in (dense_rank, lex_rank) if r]) if (dense_rank or lex_rank) else list(range(n))[::-1]
    cand = order[:pool]
    final = {i: None for i in cand}
    if use_rerank and cand:
        rm, rs = rerank(query, [texts[i] for i in cand], timeout=rerank_timeout, budget=rerank_timeout)
        if rs is not None:
            for i, s in zip(cand, rs): final[i] = s
            cand = sorted(cand, key=lambda i: -final[i])
            method.append("rerank:" + rm)
    return [{"i": i, "score": final[i], "dense": round(dense[i], 4), "lex": round(lex[i], 3)} for i in cand[:k]], "+".join(method) or "recency"

# ------------------------------------------------------------------ 7: recall
def recall(body):
    q = str(body.get("query") or "")[:4000]
    items = [it for it in (body.get("items") or []) if isinstance(it, dict) and it.get("id") and it.get("text")][:2000]
    k = max(1, min(int(body.get("k") or 8), 50))
    min_score = body.get("min_score")
    if not q or not items: return 200, {"ids": [], "method": "empty", "scores": []}
    texts = [str(it["text"])[:2000] for it in items]
    pool = max(k, min(int(body.get("pool") or RECALL_POOL), 40))
    ranked, method = hybrid(q, texts, k, pool=pool, rerank_timeout=RECALL_RERANK_S)
    if min_score is not None and "rerank" in method:
        ranked = [r for r in ranked if r["score"] is None or r["score"] >= float(min_score)]
    return 200, {"ids": [items[r["i"]]["id"] for r in ranked], "scores": [r["score"] for r in ranked],
                 "dense": [r["dense"] for r in ranked], "method": method}

# ------------------------------------------------------------------ 8: documents
CHUNK, OVERLAP = 1200, 200

def redact(t):
    t = ASSIGN_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "[redacted]", t)
    return LONG_TOKEN_RE.sub("[redacted]", t)

def chunk_text(text, page=None, loc_prefix=None):
    out = []; paras = re.split(r"\n\s*\n", text); buf = ""
    for p in paras:
        p = p.strip()
        if not p: continue
        while len(p) > CHUNK:
            if buf: out.append(buf); buf = ""
            out.append(p[:CHUNK]); p = p[CHUNK - OVERLAP:]
        if len(buf) + len(p) + 2 > CHUNK and buf:
            out.append(buf); buf = buf[-OVERLAP:] + "\n\n" + p
        else:
            buf = (buf + "\n\n" + p) if buf else p
    if buf.strip(): out.append(buf)
    return [(page, None, c) for c in out]

def chunk_code(text, lines_per=60, overlap=10):
    ls = text.split("\n"); out = []; i = 0
    while i < len(ls):
        seg = "\n".join(ls[i:i + lines_per])
        if seg.strip(): out.append((None, f"L{i + 1}-{min(len(ls), i + lines_per)}", seg[:3000]))
        i += lines_per - overlap
    return out

def pdf_pages(path):
    r = subprocess.run(["/usr/bin/pdftotext", "-layout", "-enc", "UTF-8", "-q", path, "-"], capture_output=True, timeout=180)
    if r.returncode != 0: raise ValueError("pdftotext could not read this PDF")
    return r.stdout.decode("utf-8", "replace").split("\f")

def add_doc(owner, scope, name, kind, text_pages, source=None, raw=None, embed_now=False):
    """text_pages: list of (page, loc, text) chunks already split."""
    did = new_id("d")
    full = "\n".join(t for _, _, t in text_pages)
    with _lock, db() as c:
        if source:
            old = c.execute("SELECT id, sha FROM docs WHERE scope=? AND source=?", (scope, source)).fetchone()
            if old and old["sha"] == sha(full): return dict(id=old["id"], unchanged=True)
            if old: _delete_doc(c, old["id"])
        c.execute("INSERT INTO docs(id,owner,scope,name,kind,source,sha,pages,chars,chunks,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (did, owner, scope, name[:200], kind, source, sha(full), max([p or 0 for p, _, _ in text_pages] + [0]) or None,
                   len(full), len(text_pages), "indexing", time.time(), time.time()))
        for o, (p, loc, t) in enumerate(text_pages):
            c.execute("INSERT INTO chunks(doc,ord,page,loc,text,h) VALUES(?,?,?,?,?,?)", (did, o, p, loc, t, sha(t)))
        if raw is not None:
            with open(os.path.join(DATA, "files", did), "wb") as f: f.write(raw)
            os.chmod(os.path.join(DATA, "files", did), 0o600)
    bump()
    if embed_now: _embed_doc(did)
    else: threading.Thread(target=_embed_doc, args=(did,), daemon=True).start()
    return dict(id=did, chunks=len(text_pages), chars=len(full))

_embed_lock = threading.Lock()
BG_MAX_LOAD = float(os.environ.get("KB_BG_MAX_LOAD", str(1.5 * (os.cpu_count() or 4))))
def _yield_cpu(max_wait=1800):
    """Background embedding backs off while the box is oversubscribed (other tracks share the CPU)."""
    t0 = time.time()
    while os.getloadavg()[0] > BG_MAX_LOAD and time.time() - t0 < max_wait: time.sleep(20)

def _embed_doc(did):
    with _embed_lock:
        with db() as c: rows = c.execute("SELECT text FROM chunks WHERE doc=? ORDER BY ord", (did,)).fetchall()
        done = 0; model = None
        for b0 in range(0, len(rows), 2):     # small batches: live recall/search queries interleave quickly
            _yield_cpu()
            m, vs = embed([r["text"] for r in rows[b0:b0 + 2]], timeout=300, batch=2)
            if vs is None: break
            model = m; done += len(vs)
        with _lock, db() as c:
            c.execute("UPDATE docs SET embedded=?, status='ready', note=?, updated=? WHERE id=?",
                      (done, None if done == len(rows) else f"{done}/{len(rows)} chunks embedded; rest keyword-only", time.time(), did))
        bump()

def _delete_doc(c, did):
    c.execute("DELETE FROM chunks WHERE doc=?", (did,))
    c.execute("DELETE FROM docs WHERE id=?", (did,))
    p = os.path.join(DATA, "files", did)
    if os.path.exists(p): os.remove(p)

def scopes_of(body_or_q):
    s = body_or_q.get("scopes")
    if isinstance(s, str): s = [x for x in s.split(",") if x]
    s = [x for x in (s or []) if isinstance(x, str) and SCOPE_RE.match(x)]
    if not s: raise ValueError("scopes required")
    return s

def r_docs_add(b):
    scope = str(b.get("scope") or ""); owner = str(b.get("owner") or "")[:64]
    if not SCOPE_RE.match(scope) or scope == "kb": raise ValueError("bad scope")
    if scope not in scopes_of(b): raise PermissionError("scope not allowed for caller")
    name = re.sub(r"[^\w .,()+-]", "_", str(b.get("name") or "document"))[:160]
    if b.get("data_b64"):
        raw = base64.b64decode(b["data_b64"], validate=True)
        if len(raw) > 20 * 1024 * 1024: raise ValueError("file too large (max 20 MB)")
        is_pdf = raw[:5] == b"%PDF-" or name.lower().endswith(".pdf")
        if is_pdf:
            with tempfile.NamedTemporaryFile(suffix=".pdf") as tf:
                tf.write(raw); tf.flush(); pages = pdf_pages(tf.name)
            chunks = []
            for pi, pt in enumerate(pages, 1): chunks += chunk_text(pt, page=pi)
            kind = "pdf"
        else:
            if b"\x00" in raw[:4096]: raise ValueError("binary files are not supported (PDF, text, markdown, code)")
            txt = raw.decode("utf-8", "replace"); kind = "text"; chunks = chunk_text(txt)
    else:
        raw = None; txt = str(b.get("text") or "")
        if not txt.strip(): raise ValueError("text or data_b64 required")
        kind = "text"; chunks = chunk_text(txt)
    if not chunks: raise ValueError("no extractable text (scanned PDF? OCR is not installed)")
    if len(chunks) > 4000: raise ValueError("document too long (max 4000 chunks)")
    out = add_doc(owner, scope, name, kind, chunks, source=b.get("source"), raw=raw)
    return 200, dict(out, name=name, scope=scope, kind=kind, status="indexing")

def r_docs(q):
    sc = scopes_of(q)
    with db() as c:
        rows = c.execute(f"SELECT id,owner,scope,name,kind,source,pages,chars,chunks,embedded,status,note,created,updated FROM docs WHERE scope IN ({','.join('?' * len(sc))}) ORDER BY updated DESC LIMIT 500", sc).fetchall()
    return 200, {"docs": [dict(r) for r in rows]}

def r_docs_delete(b):
    sc = scopes_of(b); did = str(b.get("id") or "")
    if not ID_RE.match(did): raise ValueError("bad id")
    with _lock, db() as c:
        r = c.execute("SELECT scope FROM docs WHERE id=?", (did,)).fetchone()
        if not r or r["scope"] not in sc or r["scope"] == "kb": return 404, {"error": "no such document"}
        _delete_doc(c, did)
    bump(); return 200, {"deleted": did}

def _scope_vectors(c, sc, model):
    key = (model, tuple(sorted(sc)))
    hit = _vec_cache.get(key)
    if hit and hit[0] == _version[0]: return hit[1], hit[2]
    rows = c.execute(f"SELECT ch.id, e.v FROM chunks ch JOIN docs d ON d.id=ch.doc JOIN emb e ON e.model=? AND e.h=ch.h WHERE d.scope IN ({','.join('?' * len(sc))})",
                     [model] + list(sc)).fetchall()
    ids = [r["id"] for r in rows]
    mat = (np.vstack([np.frombuffer(r["v"], dtype=np.float32) for r in rows]) if rows else np.zeros((0, 1), np.float32)) if np is not None else [_unpack(r["v"]) for r in rows]
    _vec_cache[key] = (_version[0], ids, mat)
    return ids, mat

def search(query, sc, k=6, pool=20):
    methods = []
    with db() as c:
        cand = {}
        qt = toks(query)
        if qt:
            fq = " OR ".join('"%s"' % w for w in qt[:24])
            rows = c.execute(f"SELECT ch.id, bm25(chunks_fts) AS s FROM chunks_fts JOIN chunks ch ON ch.id=chunks_fts.rowid JOIN docs d ON d.id=ch.doc WHERE chunks_fts MATCH ? AND d.scope IN ({','.join('?' * len(sc))}) ORDER BY s LIMIT 60",
                             [fq] + list(sc)).fetchall()
            lex_rank = [r["id"] for r in rows]
            if lex_rank: methods.append("bm25")
        else: lex_rank = []
        dense_rank = []
        for url, model in EMBEDDERS:
            ids, mat = _scope_vectors(c, sc, model)
            if not ids: continue
            qm, qv = embed([query], query=True, timeout=15)
            if qm != model: continue
            s = _dots(qv[0], mat)
            order = sorted(range(len(ids)), key=lambda i: -s[i])[:60]
            dense_rank = [ids[i] for i in order]; methods.append("dense:" + model)
            break
        fused = rrf([r for r in (dense_rank, lex_rank) if r])[:pool]
        if not fused: return [], "none"
        rows = {r["id"]: r for r in c.execute(f"SELECT ch.id, ch.doc, ch.page, ch.loc, ch.text, d.name, d.scope, d.source FROM chunks ch JOIN docs d ON d.id=ch.doc WHERE ch.id IN ({','.join('?' * len(fused))})", fused).fetchall()}
    fused = [i for i in fused if i in rows]
    rm, rs = rerank(query, [rows[i]["text"] for i in fused], timeout=SEARCH_RERANK_S, budget=SEARCH_RERANK_S)
    scores = dict(zip(fused, rs)) if rs else {}
    if rs: fused = sorted(fused, key=lambda i: -scores[i]); methods.append("rerank:" + rm)
    out = []
    for i in fused[:k]:
        r = rows[i]
        out.append({"chunk": i, "doc": r["doc"], "name": r["name"], "scope": r["scope"], "page": r["page"], "loc": r["loc"],
                    "source": r["source"], "score": scores.get(i), "text": r["text"]})
    return out, "+".join(methods)

def r_search(b):
    q = str(b.get("query") or "").strip()[:2000]
    if not q: raise ValueError("query required")
    hits, method = search(q, scopes_of(b), k=max(1, min(int(b.get("k") or 6), 20)))
    return 200, {"method": method, "results": hits}

def cite_label(h):
    where = (f"p.{h['page']}" if h.get("page") else "") or (h.get("loc") or "")
    return f"{h['name']}" + (f" {where}" if where else "")

def r_ask(b):
    q = str(b.get("query") or "").strip()[:2000]
    if not q: raise ValueError("query required")
    hits, method = search(q, scopes_of(b), k=max(2, min(int(b.get("k") or 6), 10)))
    if "rerank" in method: hits = [h for h in hits if h["score"] is None or h["score"] > -6] or hits[:2]
    if not hits:
        return 200, {"answer": "I found nothing in your documents about that.", "sources": [], "method": method, "cited": []}
    ctx = "\n\n".join(f"[S{n}] ({cite_label(h)})\n{h['text'][:1100]}" for n, h in enumerate(hits, 1))
    sys = ("You answer questions using ONLY the numbered sources below. Cite every claim with its source tag like [S1] or [S2][S3]. "
           "If the sources do not contain the answer, say so plainly. Be concise. Never invent sources.")
    try:
        ans = chat([{"role": "system", "content": sys}, {"role": "user", "content": f"Sources:\n{ctx}\n\nQuestion: {q}"}], max_tokens=450, timeout=ASK_LLM_S)
    except Exception as e:
        return 200, {"answer": None, "error": f"local model unavailable ({e.__class__.__name__}); passages below", "sources": _src(hits), "method": method, "cited": []}
    cited = sorted({int(n) for n in re.findall(r"\[S(\d+)\]", ans) if 1 <= int(n) <= len(hits)})
    ans = re.sub(r"\[S(\d+)\]", lambda m: m.group(0) if 1 <= int(m.group(1)) <= len(hits) else "", ans)
    return 200, {"answer": ans, "sources": _src(hits), "cited": cited, "method": method}

def _src(hits):
    return [{"n": n, "doc": h["doc"], "name": h["name"], "page": h["page"], "loc": h["loc"], "source": h["source"],
             "scope": h["scope"], "score": h["score"], "snippet": h["text"][:400]} for n, h in enumerate(hits, 1)]

# ------------------------------------------------------------------ 9: private knowledge base
CODE_EXT = {".zig", ".zon", ".py", ".js", ".mjs", ".cjs", ".ts", ".md", ".sh", ".ps1", ".service", ".timer", ".path", ".conf",
            ".toml", ".txt", ".html", ".css", ".yml", ".yaml", ".c", ".h", ".sql", ".json", ".cfg", ".ini", ".rs", ".go"}
DENY_PATH = re.compile(r"(?i)(^|/)(\.env[^/]*|.*\.(pem|key|crt|p12|pfx|kdbx|db|sqlite3?|gguf|bin|enc|arcis-hearth|pass)|id_(rsa|ed25519|ecdsa)[^/]*|"
                       r".*secret[^/]*|.*credential[^/]*|.*token[^/]*|.*wallet[^/]*|.*keystore[^/]*|.*passfile[^/]*|"
                       r"node_modules/.*|dist/.*|zig-out/.*|\.zig-cache/.*|\.git/.*|users\.json|sudoers[^/]*)$")
def kb_file_ok(rel, data):
    if DENY_PATH.search(rel): return False, "denied path"
    ext = os.path.splitext(rel)[1].lower()
    if ext not in CODE_EXT and os.path.basename(rel) not in ("Makefile", "Dockerfile", "Caddyfile", "LICENSE", "README"): return False, "type"
    if len(data) > 300 * 1024: return False, "too large"
    if b"\x00" in data[:8192]: return False, "binary"
    t = data.decode("utf-8", "replace")
    lines = t.split("\n")
    if lines and len(t) / max(1, len(lines)) > 400: return False, "minified"
    if PRIVKEY_RE.search(t): return False, "private key"
    return True, t

def reindex():
    st = {"started": time.time(), "files": 0, "skipped": 0, "unchanged": 0, "removed": 0, "roots": []}
    seen = set()
    for spec in KB_ROOTS.split(","):
        if ":" not in spec: continue
        root, how = spec.rsplit(":", 1); root = root.strip()
        if not os.path.isdir(root): st["roots"].append({"root": root, "error": "missing"}); continue
        rels = []
        if how == "git":
            r = subprocess.run(["git", "-c", "safe.directory=*", "-C", root, "ls-files", "-z"], capture_output=True, timeout=60)
            if r.returncode != 0: st["roots"].append({"root": root, "error": "git ls-files failed"}); continue
            rels = [x for x in r.stdout.decode("utf-8", "replace").split("\0") if x]
        else:
            rels = [f for f in os.listdir(root) if f.endswith(".md") and ".bak" not in f]
        n = 0
        for rel in rels:
            p = os.path.join(root, rel)
            try:
                if not os.path.isfile(p) or os.path.islink(p): continue
                with open(p, "rb") as f: data = f.read(310 * 1024)
            except Exception: st["skipped"] += 1; continue
            ok, t = kb_file_ok(rel, data)
            if not ok: st["skipped"] += 1; continue
            t = redact(t)
            source = f"{root}/{rel}"; seen.add(source)
            chunks = chunk_text(t) if rel.endswith(".md") else chunk_code(t)
            if not chunks: continue
            name = f"{os.path.basename(root)}/{rel}"
            out = add_doc("system", "kb", name, "md" if rel.endswith(".md") else "code", chunks, source=source, embed_now=True)
            if out.get("unchanged"): st["unchanged"] += 1
            else: st["files"] += 1
            n += 1
        st["roots"].append({"root": root, "files": n})
    with _lock, db() as c:
        for r in c.execute("SELECT id, source FROM docs WHERE scope='kb'").fetchall():
            if r["source"] not in seen: _delete_doc(c, r["id"]); st["removed"] += 1
        st["finished"] = time.time()
        c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('reindex', ?)", (json.dumps(st),))
    bump()
    return st

def _bg(name, fn):
    j = _jobs.get(name)
    if j and j.is_alive(): return False
    t = threading.Thread(target=lambda: _safe(name, fn), daemon=True); _jobs[name] = t; t.start(); return True

def _safe(name, fn):
    try: fn()
    except Exception as e:
        with _lock, db() as c: c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (name + "_error", f"{time.ctime()}: {e.__class__.__name__}: {e}"[:500]))

# ------------------------------------------------------------------ 10: memory review queue
def _hearth(method, path, body=None, timeout=20):
    req = urllib.request.Request(HEARTH + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Content-Type": "application/json"} if body is not None else {})
    with urllib.request.urlopen(req, timeout=timeout) as r: return json.loads(r.read() or b"{}")

EXTRACT_SYS = ("You maintain the long-term memory of a personal assistant. From the conversation excerpt, extract at most 5 durable facts "
               "about the user, their preferences, projects or setup that will still matter in a month. Skip greetings, one-off questions, "
               "anything the assistant said that the user did not confirm, and anything secret (passwords, keys, tokens, wallet or seed data). "
               "Each fact is one short third-person sentence. Reply only with JSON: {\"facts\": [\"...\"]}. Use {\"facts\": []} when there are none.")

def _extract(excerpt):
    raw = chat([{"role": "system", "content": EXTRACT_SYS}, {"role": "user", "content": excerpt[-6000:]}], max_tokens=400, json_mode=True)
    m = re.search(r"\{.*\}", raw, re.S)
    try: facts = json.loads(m.group(0)).get("facts", []) if m else []
    except Exception: facts = []
    return [re.sub(r"\s+", " ", str(f)).strip() for f in facts if isinstance(f, str)][:5]

def review_scan(max_sessions=40):
    st = {"sessions": 0, "proposed": 0, "dup": 0, "refused": 0}
    try: sessions = _hearth("GET", "/sessions").get("sessions", [])
    except Exception as e: raise RuntimeError(f"hearth /sessions unavailable: {e.__class__.__name__}")
    facts = _hearth("GET", "/memory").get("facts", [])
    with db() as c:
        pend = [dict(r) for r in c.execute("SELECT id, text FROM review WHERE status='pending'").fetchall()]
    for sid in sorted(sessions)[:max_sessions]:
        if sid.startswith("m-"): continue          # member chats never feed the owner's memory
        msgs = _hearth("GET", "/sessions/" + sid).get("messages", [])
        with db() as c:
            r = c.execute("SELECT n FROM review_cursor WHERE session=?", (sid,)).fetchone()
        start = r["n"] if r else 0
        new = msgs[start:]
        if not any(m.get("role") == "user" for m in new):
            continue
        st["sessions"] += 1
        excerpt = "\n".join(f"{m.get('role')}: {str(m.get('content'))[:1500]}" for m in new[-20:])
        cands = _extract(excerpt)
        for f in cands:
            if not (8 <= len(f) <= 600) or CRED_RE.search(f) or LONG_TOKEN_RE.search(f): st["refused"] += 1; continue
            existing = [x["text"] for x in facts] + [x["text"] for x in pend]
            kind, target, ttext, best = "save", None, None, 0.0
            if existing:
                model, vs = embed(existing + [f])
                if vs is not None:
                    sims = _dots(vs[-1], vs[:-1]); bi = max(range(len(sims)), key=lambda i: sims[i]); best = sims[bi]
                    if best >= 0.93: st["dup"] += 1; continue
                    if best >= 0.80 and bi < len(facts):
                        kind, target, ttext = "merge", facts[bi]["id"], facts[bi]["text"]
                        try:
                            merged = chat([{"role": "system", "content": "Merge the two facts into one short, accurate third-person sentence. If they conflict, prefer the NEW fact. Reply with the sentence only."},
                                           {"role": "user", "content": f"OLD: {ttext}\nNEW: {f}"}], max_tokens=120)
                            if 8 <= len(merged) <= 600 and not CRED_RE.search(merged): f = merged.strip().strip('"')
                        except Exception: pass
            rid = new_id("r")
            with _lock, db() as c:
                c.execute("INSERT INTO review(id,kind,text,target_id,target_text,session,evidence,score,created) VALUES(?,?,?,?,?,?,?,?,?)",
                          (rid, kind, f, target, ttext, sid, excerpt[-600:], round(best, 3), time.time()))
            pend.append({"id": rid, "text": f}); st["proposed"] += 1
        with _lock, db() as c:
            c.execute("INSERT OR REPLACE INTO review_cursor(session,n,updated) VALUES(?,?,?)", (sid, len(msgs), time.time()))
    with _lock, db() as c: c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('review', ?)", (json.dumps(dict(st, at=time.time())),))
    return st

def r_review(q):
    status = q.get("status") or "pending"
    with db() as c:
        rows = c.execute("SELECT * FROM review WHERE status=? ORDER BY created DESC LIMIT 200", (status,)).fetchall()
        meta = c.execute("SELECT v FROM meta WHERE k='review'").fetchone()
    return 200, {"items": [dict(r) for r in rows], "last_scan": json.loads(meta["v"]) if meta else None}

def r_review_decide(b):
    rid = str(b.get("id") or ""); action = b.get("action"); who = str(b.get("user") or "admin")[:64]
    if not ID_RE.match(rid) or action not in ("approve", "reject"): raise ValueError("id and action approve|reject required")
    with db() as c: r = c.execute("SELECT * FROM review WHERE id=?", (rid,)).fetchone()
    if not r or r["status"] != "pending": return 404, {"error": "no such pending item"}
    result = {}
    if action == "approve":
        text = re.sub(r"\s+", " ", str(b.get("text") or r["text"])).strip()
        if not (3 <= len(text) <= 1000) or CRED_RE.search(text) or LONG_TOKEN_RE.search(text): raise ValueError("refusing: empty, too long, or looks like a credential")
        added = _hearth("POST", "/memory", {"text": text}); result["added"] = added.get("id")
        if r["kind"] == "merge" and r["target_id"] and b.get("replace", True):
            try: _hearth("DELETE", "/memory/" + r["target_id"]); result["replaced"] = r["target_id"]
            except Exception as e: result["replace_error"] = e.__class__.__name__
    with _lock, db() as c:
        c.execute("UPDATE review SET status=?, decided=?, decided_by=?, result=? WHERE id=?",
                  ("approved" if action == "approve" else "rejected", time.time(), who, json.dumps(result), rid))
    return 200, dict(result, id=rid, status=action + "d")

# ------------------------------------------------------------------ http
def _token():
    try:
        with open(TOKEN_FILE) as f: return f.read().strip()
    except Exception: return ""

def r_health():
    emb = [{"model": m, "up": _up(u)} for u, m in EMBEDDERS]; rr = [{"model": m, "up": _up(u)} for u, m in RERANKERS]
    with db() as c:
        nd = c.execute("SELECT scope, COUNT(*) n, SUM(chunks) ch, SUM(embedded) em FROM docs GROUP BY scope").fetchall()
        pend = c.execute("SELECT COUNT(*) FROM review WHERE status='pending'").fetchone()[0]
        ri = c.execute("SELECT v FROM meta WHERE k='reindex'").fetchone()
        errs = {r["k"]: r["v"] for r in c.execute("SELECT k, v FROM meta WHERE k LIKE '%_error'").fetchall()}
    return 200, {"status": "ok", "service": "arcis-kb", "embedders": emb, "rerankers": rr, "numpy": np is not None,
                 "docs": {r["scope"] if not r["scope"].startswith("member:") else "member:*": {"docs": r["n"], "chunks": r["ch"], "embedded": r["em"]} for r in nd},
                 "review_pending": pend, "reindex": json.loads(ri["v"]) if ri else None, "jobs": {k: bool(v and v.is_alive()) for k, v in _jobs.items()},
                 "errors": errs}

class H(BaseHTTPRequestHandler):
    server_version = "arcis-kb"
    def log_message(self, *a): pass
    def send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 32 * 1024 * 1024: raise ValueError("body too large")
        try: return json.loads(self.rfile.read(n) or b"{}")
        except Exception: raise ValueError("invalid json")
    def authed(self):
        t = _token(); g = self.headers.get("X-KB-Token", "")
        return bool(t) and hmac.compare_digest(t, g)
    def route(self, method):
        import urllib.parse
        u = urllib.parse.urlsplit(self.path); path = u.path.rstrip("/") or "/"; q = dict(urllib.parse.parse_qsl(u.query))
        try:
            if self.client_address[0] not in ("127.0.0.1", "::1"): return self.send(403, {"error": "loopback only"})
            if method == "GET" and path == "/health": return self.send(*r_health())
            if method == "POST" and path == "/recall": return self.send(*recall(self.body()))
            if not self.authed(): return self.send(403, {"error": "token required"})
            if method == "GET" and path == "/docs": return self.send(*r_docs(q))
            if method == "POST" and path == "/docs/add": return self.send(*r_docs_add(self.body()))
            if method == "POST" and path == "/docs/delete": return self.send(*r_docs_delete(self.body()))
            if method == "POST" and path == "/search": return self.send(*r_search(self.body()))
            if method == "POST" and path == "/ask": return self.send(*r_ask(self.body()))
            if method == "POST" and path == "/kb/reindex": return self.send(200, {"started": _bg("reindex", reindex)})
            if method == "POST" and path == "/review/scan": return self.send(200, {"started": _bg("review", review_scan)})
            if method == "GET" and path == "/review": return self.send(*r_review(q))
            if method == "POST" and path == "/review/decide": return self.send(*r_review_decide(self.body()))
            return self.send(404, {"error": "not found"})
        except PermissionError as e: return self.send(403, {"error": str(e)})
        except ValueError as e: return self.send(400, {"error": str(e)})
        except Exception as e: return self.send(500, {"error": f"internal: {e.__class__.__name__}"})
    def do_GET(self): self.route("GET")
    def do_POST(self): self.route("POST")

def scheduler():
    time.sleep(120)
    last_r = last_i = 0
    while True:
        now = time.time()
        if REINDEX_EVERY_S > 0 and now - last_i >= REINDEX_EVERY_S: _bg("reindex", reindex); last_i = now
        if REVIEW_EVERY_S > 0 and now - last_r >= REVIEW_EVERY_S: _bg("review", review_scan); last_r = now
        time.sleep(300)

def main():
    init_db()
    threading.Thread(target=scheduler, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H); srv.daemon_threads = True
    print(f"arcis-kb on 127.0.0.1:{PORT} data={DATA} embedders={[m for _, m in EMBEDDERS]} rerankers={[m for _, m in RERANKERS]}", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
