"""bot_kb: coven-bot routes for arcis-kb (127.0.0.1:8160; Track B: documents, knowledge base, memory review).

Reached only as /coven/api/bot/kb/* and /coven/api/bot/admin/kb/* : coven checks the session (password + TOTP),
Origin + CSRF for POST, and blocks members from bot/admin*; this module re-checks h.role.

Scopes are fixed here from the role, never taken from the browser:
  admin  -> reads ["admin", "shared", "kb"]; writes "admin" (private) or "shared" (all members can read)
  member -> reads ["shared", "member:<user>"]; writes only "member:<user>"
The private knowledge base (scope "kb": HANDOFF/ROADMAP + tracked repo code, secrets excluded) is admin only.
Memory review (facts Arcis proposes from admin hearth chats) is admin only; approving writes to the hearth.
"""
import base64, hashlib, json, os, re, threading, time, urllib.request, urllib.error

KB_URL = os.environ.get("COVEN_KB_URL", "http://127.0.0.1:8160").rstrip("/")
KB_TOKEN_FILE = os.environ.get("COVEN_KB_TOKEN_FILE", "/etc/arcis-kb/token")
_baudit = None; _db = None; _uploads = None
_STAGE = {}; _SLOCK = threading.Lock(); _ASKING = set(); _ALOCK = threading.Lock()
PART = 512 * 1024; MAX = 20 * 1024 * 1024
ALLOWED = (".pdf", ".txt", ".md", ".markdown", ".csv", ".json", ".log", ".rst", ".html")

def configure(baudit=None, db=None, uploads=None):
    global _baudit, _db, _uploads
    _baudit, _db, _uploads = baudit, db, uploads

def _audit(user, action, obj, **d):
    if _baudit:
        try: _baudit(user, action, obj, "kb", **d)
        except Exception: pass

def _token():
    try:
        with open(KB_TOKEN_FILE) as f: return f.read().strip()
    except Exception: return ""

def _call(method, path, body=None, timeout=60):
    if not (KB_URL.startswith("http://127.0.0.1:") or KB_URL.startswith("http://localhost:")): raise ValueError("kb url must be loopback")
    data = json.dumps(body).encode() if body is not None else None
    hd = {"X-KB-Token": _token()}
    if data: hd["Content-Type"] = "application/json"
    req = urllib.request.Request(KB_URL + path, data=data, method=method, headers=hd)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r: raw = r.read(8 << 20); code = r.status
    except urllib.error.HTTPError as e: raw = e.read(64 << 10); code = e.code
    except Exception as e: return 502, {"error": f"knowledge service (arcis-kb) unreachable: {e.__class__.__name__}"}
    try: return code, json.loads(raw or b"{}")
    except Exception: return 502, {"error": "bad response from arcis-kb"}

def _admin(h): return getattr(h, "role", "member") == "admin"
def _need_admin(h):
    if not _admin(h): raise PermissionError("admin only")
def _u(user): return re.sub(r"[^A-Za-z0-9_-]", "_", user)[:32]
def _read_scopes(h, user): return ["admin", "shared", "kb"] if _admin(h) else ["shared", "member:" + _u(user)]
def _write_scope(h, user, want):
    if _admin(h): return want if want in ("admin", "shared") else "admin"
    return "member:" + _u(user)

# ------------------------------------------------------------------ both roles
def r_docs(h, user, q):
    code, j = _call("GET", "/docs?scopes=" + ",".join(_read_scopes(h, user)), timeout=15)
    if code == 200 and not _admin(h):
        for d in j.get("docs", []): d.pop("source", None); d.pop("owner", None)
    if code == 200 and _admin(h) and q.get("kb") != "1":
        j["docs"] = [d for d in j.get("docs", []) if d.get("scope") != "kb"]   # the KB index is listed via admin/kb/status
    return code, j

def _add(h, user, name, scope, data=None, text=None):
    body = {"owner": user, "scope": _write_scope(h, user, scope), "name": name, "scopes": _read_scopes(h, user) + ["member:" + _u(user)]}
    if data is not None: body["data_b64"] = base64.b64encode(data).decode()
    else: body["text"] = text
    code, j = _call("POST", "/docs/add", body, timeout=300)
    if code == 200: _audit(user, "kb.doc_add", j.get("id"), scope=body["scope"], name=name, chunks=j.get("chunks"))
    return code, j

def r_note_add(h, user, q):
    b = h.body(); text = str(b.get("text") or "").strip(); name = str(b.get("name") or "Note")[:120]
    if not text or len(text) > 200000: raise ValueError("text required (max 200k chars)")
    return _add(h, user, name, b.get("scope"), text=text)

def r_from_upload(h, user, q):
    """Add a file already attached in an Arcis bot chat (coven-bot uploads) to the library."""
    b = h.body(); uid = str(b.get("upload_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", uid) or not _db or not _uploads: raise ValueError("bad upload id")
    with _db() as c: r = c.execute("SELECT name, ext FROM uploads WHERE id=? AND user=?", (uid, user)).fetchone()
    if not r: return 404, {"error": "no such upload"}
    p = os.path.join(_uploads, user, uid + r["ext"])
    with open(p, "rb") as f: data = f.read(MAX + 1)
    if len(data) > MAX: raise ValueError("file too large")
    return _add(h, user, r["name"], b.get("scope"), data=data)

def r_up_begin(h, user, q):
    b = h.body(); name = os.path.basename(str(b.get("name") or "").replace("\\", "/"))
    name = re.sub(r"[^\w.\- ()+,]", "_", name)[:120]
    if not name or not name.lower().endswith(ALLOWED): return 415, {"error": "allowed: " + " ".join(ALLOWED) + " (max 20 MB)"}
    try: size = int(b.get("size"))
    except Exception: raise ValueError("size required")
    if not 1 <= size <= MAX: raise ValueError("file must be 1 byte to 20 MB")
    sha = str(b.get("sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", sha): raise ValueError("sha256 required")
    with _SLOCK:
        for k, v in list(_STAGE.items()):
            if time.time() - v["t"] > 900: _STAGE.pop(k, None)
        if sum(1 for v in _STAGE.values() if v["user"] == user) >= 2: raise ValueError("too many uploads in progress")
        sid = "k" + os.urandom(8).hex()
        _STAGE[sid] = {"user": user, "name": name, "size": size, "sha": sha, "buf": bytearray(), "parts": 0, "t": time.time(), "scope": b.get("scope")}
    return 200, {"id": sid, "part_bytes": PART, "parts": (size + PART - 1) // PART}

def r_up_part(h, user, q):
    b = h.body(); sid = str(b.get("id") or "")
    with _SLOCK:
        st = _STAGE.get(sid)
        if not st or st["user"] != user: return 404, {"error": "no such transfer"}
        if int(b.get("idx", -1)) != st["parts"]: raise ValueError(f"expected part {st['parts']}")
        try: data = base64.b64decode(str(b.get("data") or ""), validate=True)
        except Exception: raise ValueError("data must be base64")
        if not data or len(data) > PART or len(st["buf"]) + len(data) > st["size"]: raise ValueError("bad part size")
        st["buf"] += data; st["parts"] += 1; st["t"] = time.time()
        return 200, {"id": sid, "received": len(st["buf"]), "size": st["size"]}

def r_up_finish(h, user, q):
    sid = str(h.body().get("id") or "")
    with _SLOCK:
        st = _STAGE.get(sid)
        if not st or st["user"] != user: return 404, {"error": "no such transfer"}
        _STAGE.pop(sid)
    data = bytes(st["buf"])
    if len(data) != st["size"] or hashlib.sha256(data).hexdigest() != st["sha"]: raise ValueError("incomplete or checksum mismatch")
    return _add(h, user, st["name"], st["scope"], data=data)

def r_doc_delete(h, user, q):
    b = h.body()
    if not b.get("confirm"): raise ValueError("confirm required: deleting a library document is permanent")
    did = str(b.get("id") or "")
    code, j = _call("POST", "/docs/delete", {"id": did, "scopes": _read_scopes(h, user) if _admin(h) else ["member:" + _u(user)]}, timeout=15)
    _audit(user, "kb.doc_delete", did, result=code)
    return code, j

def _one(user):
    with _ALOCK:
        if user in _ASKING: raise ValueError("a library answer is already running for you; wait for it")
        _ASKING.add(user)

def r_ask(h, user, q):
    b = h.body(); query = str(b.get("query") or "").strip()
    if not query or len(query) > 2000: raise ValueError("query required (max 2000 chars)")
    scopes = _read_scopes(h, user)
    if _admin(h) and b.get("kb") is False: scopes = [s for s in scopes if s != "kb"]
    _one(user)
    try: code, j = _call("POST", "/ask", {"query": query, "scopes": scopes, "k": 6}, timeout=58)
    finally:
        with _ALOCK: _ASKING.discard(user)
    if code == 200 and not _admin(h):
        for s in j.get("sources", []): s.pop("source", None)
    return code, j

def r_search(h, user, q):
    b = h.body(); query = str(b.get("query") or "").strip()
    if not query or len(query) > 2000: raise ValueError("query required")
    code, j = _call("POST", "/search", {"query": query, "scopes": _read_scopes(h, user), "k": int(b.get("k") or 8)}, timeout=40)
    if code == 200 and not _admin(h):
        for s in j.get("results", []): s.pop("source", None)
    return code, j

# ------------------------------------------------------------------ admin only
def r_status(h, user, q):
    _need_admin(h); return _call("GET", "/health", timeout=15)

def r_reindex(h, user, q):
    _need_admin(h); code, j = _call("POST", "/kb/reindex", {}, timeout=15); _audit(user, "kb.reindex", None, result=code); return code, j

def r_review(h, user, q):
    _need_admin(h); st = q.get("status") or "pending"
    if st not in ("pending", "approved", "rejected"): raise ValueError("bad status")
    return _call("GET", "/review?status=" + st, timeout=15)

def r_review_scan(h, user, q):
    _need_admin(h); code, j = _call("POST", "/review/scan", {}, timeout=15); _audit(user, "kb.review_scan", None, result=code); return code, j

def r_review_decide(h, user, q):
    _need_admin(h); b = h.body(); action = b.get("action")
    if action == "approve" and not b.get("confirm"): raise ValueError("confirm required: approving writes this fact to the hearth memory")
    body = {"id": str(b.get("id") or ""), "action": action, "user": user}
    if b.get("text"): body["text"] = str(b["text"])[:1000]
    if "replace" in b: body["replace"] = bool(b["replace"])
    code, j = _call("POST", "/review/decide", body, timeout=30)
    _audit(user, "kb.review_" + str(action), body["id"], result=code, added=(j or {}).get("added"), replaced=(j or {}).get("replaced"))
    return code, j

def purge_member(target):
    """Delete a member's own library documents (call from admin/purge-user)."""
    code, j = _call("GET", "/docs?scopes=member:" + _u(target), timeout=15)
    n = 0
    for d in (j.get("docs") or []) if code == 200 else []:
        c2, _ = _call("POST", "/docs/delete", {"id": d["id"], "scopes": ["member:" + _u(target)]}, timeout=15); n += c2 == 200
    return n

ROUTES = {
    ("GET", "kb/docs"): r_docs, ("POST", "kb/notes/add"): r_note_add, ("POST", "kb/docs/from-upload"): r_from_upload,
    ("POST", "kb/upload/begin"): r_up_begin, ("POST", "kb/upload/part"): r_up_part, ("POST", "kb/upload/finish"): r_up_finish,
    ("POST", "kb/docs/delete"): r_doc_delete, ("POST", "kb/ask"): r_ask, ("POST", "kb/search"): r_search,
    ("GET", "admin/kb/status"): r_status, ("POST", "admin/kb/reindex"): r_reindex,
    ("GET", "admin/kb/review"): r_review, ("POST", "admin/kb/review/scan"): r_review_scan, ("POST", "admin/kb/review/decide"): r_review_decide,
}
