#!/usr/bin/env python3
"""arcis-tools: loopback tool gateway for Arcis (Track C, ROADMAP items 12-17).

Local-first, online-integrated. Listens on 127.0.0.1 only. All AI goes to the local Arcis
engine /v1 (llama.cpp behind it). Web access goes through the local SearXNG (127.0.0.1:8141)
and an SSRF-guarded page reader that only fetches public addresses.

Tool policy (enforced here, not by the model):
  * Every tool is read-only, except improve_draft, whose only write (submitting a *draft*
    proposal to the Improve queue) waits for a single-use, 5-minute confirm token that the
    admin approves in the Arcis Bot inbox. Nothing here applies, commits, pushes or promotes.
  * No wallet, signing, order, key, live-trading, shell, or infra-write tool exists.
  * Members get web_search, read_page, paper_desk only. Admin tools need the admin key
    (header X-Arcis-Tools-Key), which only arcis-bot receives (systemd LoadCredential).

Routes:
  GET  /health                      GET  /tools
  POST /agent/chat {messages,role}  -> tool-calling loop, cited answer
  POST /web/search {q}  POST /web/read {url}  POST /web/answer {q}  POST /web/context {text}  (t390u)
  POST /task {goal}  GET /task/<id>  GET /tasks            (admin; multi-step runner)
  POST /vision/describe {image_b64,question}                (on-demand local VLM)
  POST /image/generate {prompt}  GET /image/<id>  GET /image/<id>.png   (admin; CPU sd.cpp)
  POST /draft {repo,path,instruction}  GET /draft/<id>       (admin; Zig patch drafter)
  GET  /pending[?consume=1]  POST /confirm/<token>  GET /audit   (admin)
"""
import base64, hmac, http.client, io, ipaddress, json, os, re, secrets, shutil, socket, ssl
import subprocess, sys, tempfile, threading, time, traceback, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import web_prefetch as WP   # t390u: deterministic URL / web-lookup prefetch (the model no longer has to choose to call read_page)
import gateway_guard as GG   # t368u: injection guard (port of untrusted.zig) + calc bridge to arcis-botd /calc

E = os.environ.get
PORT = int(E("ARCIS_TOOLS_PORT", "8145"))
ENGINE = E("ARCIS_ENGINE", "http://127.0.0.1:8080").rstrip("/")
MODEL = E("ARCIS_MODEL", "qwen3-4b-instruct")
SEARX = E("ARCIS_SEARXNG", "http://127.0.0.1:8141").rstrip("/")
HEARTH = E("ARCIS_HEARTH_URL", "http://127.0.0.1:8130").rstrip("/")
STATE = E("ARCIS_TOOLS_STATE", "/var/lib/arcis-tools")
KB_DIRS = [d for d in E("ARCIS_KB_DIRS", "/opt/arcis-tools/kb:/opt/coven/handoff").split(":") if d]
KB_URL = E("ARCIS_KB_URL", "").rstrip("/")          # optional external KB (e.g. track B); local index is the fallback
RERANK = E("ARCIS_RERANK", "http://127.0.0.1:8113").rstrip("/")
COVEN_BOT = E("ARCIS_COVEN_BOT", "http://127.0.0.1:8072").rstrip("/")
WORKER_TOKEN_FILE = E("COVEN_IMPROVE_WORKER_TOKEN_FILE", "/etc/coven-improve/worker-token")
LLAMA_SERVER = E("ARCIS_LLAMA_SERVER", "/opt/llama/llama.cpp/build/bin/llama-server")
VISION_MODEL = E("ARCIS_VISION_MODEL", "/opt/llama/models/Qwen3.5-4B-Q4_K_M.gguf")
VISION_MMPROJ = E("ARCIS_VISION_MMPROJ", "/opt/llama/models/vision/mmproj-F16.gguf")
VISION_PORT = int(E("ARCIS_VISION_PORT", "8146"))
VISION_IDLE_S = int(E("ARCIS_VISION_IDLE_S", "600"))
VISION_THREADS = E("ARCIS_VISION_THREADS", "4")
SD_CLI = E("ARCIS_SD_CLI", "/opt/llama/sdcpp/bin/sd-cli")
SD_PRESETS_FILE = E("ARCIS_SD_PRESETS", "/opt/arcis-tools/sd-presets.json")
SD_THREADS = E("ARCIS_SD_THREADS", "4")
MIN_FREE_GB = float(E("ARCIS_TOOLS_MIN_FREE_GB", "6"))
CHAT_DEADLINE_S = float(E("ARCIS_TOOLS_CHAT_DEADLINE_S", "40"))
TOOLS_ALWAYS = E("ARCIS_TOOLS_ALWAYS", "0") == "1"
MAX_TOOL_STEPS = int(E("ARCIS_TOOLS_MAX_STEPS", "4"))
TASK_MAX_STEPS = int(E("ARCIS_TASK_MAX_STEPS", "6"))
CONFIRM_TTL_S = 300
ZIG_FOR = {"coven": "/opt/zig-0.16/zig", "engine": "/usr/local/bin/zig", "arcis-bot": "/opt/zig-0.16/zig"}
DRAFT_REPOS = {}
for part in E("ARCIS_DRAFT_REPOS", "coven=/var/lib/coven-improve/coven:coven-bin,engine=/var/lib/coven-improve/engine:engine").split(","):
    if "=" in part:
        name, rest = part.split("=", 1)
        path, _, target = rest.partition(":")
        DRAFT_REPOS[name.strip()] = (path.strip(), (target or "engine").strip())
LOG_UNITS = ("arcis-engine", "arcis-bot", "arcis-dgb", "arcis-searxng", "arcis-tools", "coven-bot", "coven-research",
             "coven-improve", "coven-improve-coder", "whisper-server", "llama@qwen3-4b-instruct",
             "llama@qwen3-embedding-0.6b", "llama@qwen3-reranker-0.6b", "prometheus", "grafana")
STATUS_UNITS = LOG_UNITS + ("coven",)
HEALTH = {"engine": ENGINE + "/health", "arcis-bot": HEARTH + "/health", "searxng": SEARX + "/healthz",
          "coven": "http://127.0.0.1:8070/coven/healthz"}
UA = "Mozilla/5.0 (X11; Linux x86_64) ArcisReader/1.0 (+local)"

os.makedirs(STATE, exist_ok=True)
for d in ("tasks", "images", "drafts", "pending"):
    os.makedirs(os.path.join(STATE, d), exist_ok=True)

# ------------------------------------------------------------------ secrets hygiene
REDACT = [
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+"), r"\1[redacted]"),
    (re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization|sid|cookie)(\s*[:=]\s*)\S+"), r"\1\2[redacted]"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "[hex]"),
    (re.compile(r"\b(?:xai|sk|ghp|gho)-?[A-Za-z0-9_\-]{12,}\b"), "[key]"),
    (re.compile(r"\b(?!127\.0\.0\.1\b)(?:\d{1,3}\.){3}\d{1,3}\b"), "[ip]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[private key]"),
]
def redact(s):
    for rx, rep in REDACT:
        s = rx.sub(rep, s)
    return s

SECRET_LIKE = re.compile(r"(?i)(-----BEGIN [A-Z ]*PRIVATE KEY-----|password\s*[:=]|secret\s*[:=]|api[_-]?key\s*[:=]|xai-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{12,}|sk-[A-Za-z0-9]{16,})")

def load_admin_key():
    cands = []
    cd = E("CREDENTIALS_DIRECTORY")
    if cd: cands.append(os.path.join(cd, "admin-key"))
    cands.append(E("ARCIS_TOOLS_KEY_FILE", "/etc/arcis-tools/admin.key"))
    for p in cands:
        try:
            with open(p) as f:
                k = f.read().strip()
            if len(k) >= 32: return k
        except OSError:
            pass
    return ""
ADMIN_KEY = load_admin_key()

_audit_lock = threading.Lock()
def audit(role, action, obj="", ok=True, ms=0, **kw):
    rec = {"t": round(time.time(), 3), "role": role, "action": action, "obj": redact(str(obj))[:300], "ok": ok, "ms": int(ms)}
    for k, v in kw.items():
        rec[k] = redact(str(v))[:300]
    with _audit_lock:
        with open(os.path.join(STATE, "audit.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")

def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)

def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default

def mem_available_gb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1048576
    except OSError:
        pass
    return 0.0

# ------------------------------------------------------------------ HTTP helpers (loopback)
def http_json(url, body=None, timeout=30, headers=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"content-type": "application/json"} if data is not None else {}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method or ("POST" if data is not None else "GET"))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        ct = r.headers.get("content-type", "")
    return json.loads(raw) if "json" in ct or raw[:1] in (b"{", b"[") else raw.decode("utf-8", "replace")

def engine_chat(messages, tools=None, max_tokens=600, timeout=60, model=None, base=None, extra=None):
    body = {"model": model or MODEL, "messages": messages, "stream": False, "max_tokens": max_tokens, "temperature": 0.3}
    if tools: body["tools"] = tools
    if extra: body.update(extra)
    r = http_json((base or ENGINE) + "/v1/chat/completions", body, timeout=timeout)
    return r["choices"][0]["message"], r.get("timings") or {}

def up(url, timeout=3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False

# ------------------------------------------------------------------ web: search + SSRF-guarded reader
def _public_ips(host, port):
    out = []
    for fam, _, _, _, sa in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(sa[0])
        if not ip.is_global or ip.is_multicast or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise PermissionError(f"refusing non-public address for {host}")
        out.append((fam, sa[0]))
    if not out: raise PermissionError("no address")
    return out

class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, port, ip, fam, timeout):
        super().__init__(host, port, timeout=timeout); self._ip, self._fam = ip, fam
    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)

class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, fam, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context()); self._ip, self._fam = ip, fam
    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)

def fetch_public(url, max_bytes=2 << 20, timeout=10, hops=4):
    for _ in range(hops + 1):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise PermissionError("only http(s) URLs")
        if u.username or u.password:
            raise PermissionError("credentials in URL refused")
        port = u.port or (443 if u.scheme == "https" else 80)
        if port not in (80, 443, 8080, 8443):
            raise PermissionError("unusual port refused")
        fam, ip = _public_ips(u.hostname, port)[0]
        C = _PinnedHTTPS if u.scheme == "https" else _PinnedHTTP
        conn = C(u.hostname, port, ip, fam, timeout)
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        conn.request("GET", path, headers={"User-Agent": UA, "Accept": "text/html,text/plain;q=0.9,*/*;q=0.5", "Accept-Language": "en"})
        r = conn.getresponse()
        if r.status in (301, 302, 303, 307, 308) and r.getheader("location"):
            url = urllib.parse.urljoin(url, r.getheader("location")); conn.close(); continue
        ct = (r.getheader("content-type") or "").lower()
        body = r.read(max_bytes + 1)[:max_bytes]
        conn.close()
        return r.status, ct, body, url
    raise PermissionError("too many redirects")

class Sources:
    def __init__(self): self.items = []
    def add(self, title, url):
        for s in self.items:
            if s["url"] == url: return s["n"]
        n = len(self.items) + 1
        self.items.append({"n": n, "title": (title or url)[:160], "url": url})
        return n
    def get(self, n):
        for s in self.items:
            if s["n"] == n: return s
        return None

def web_search(query, sources, n=5):
    q = str(query or "").strip()[:300]
    if not q: return "empty query"
    d = http_json(SEARX + "/search?" + urllib.parse.urlencode({"q": q, "format": "json", "safesearch": 1}), timeout=12)
    res = [r for r in d.get("results", []) if str(r.get("url", "")).startswith(("http://", "https://"))][:n]
    if not res:
        return "No web results (search engines unreachable or nothing found)."
    lines = []
    for r in res:
        k = sources.add(r.get("title"), r["url"])
        lines.append(f"[{k}] {r.get('title','')}\n{r['url']}\n{(r.get('content') or '')[:300]}")
    return GG.wrap("web:search", "\n\n".join(lines))[0]   # t368u: external text is untrusted data

def extract_text(html, url):
    try:
        import trafilatura
        txt = trafilatura.extract(html, url=url, include_comments=False, include_tables=True, favor_precision=True) or ""
        meta = trafilatura.extract_metadata(html)
        title = (meta.title if meta and meta.title else "") or ""
        if txt: return title, txt
    except Exception:
        pass
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    t = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    return (m.group(1).strip() if m else ""), re.sub(r"\s+", " ", t).strip()

def read_page(url, sources, max_chars=1800):
    url = str(url or "").strip()
    if re.fullmatch(r"\[?\d{1,2}\]?", url):          # allow "read [2]"
        s = sources.get(int(url.strip("[]")))
        if not s: return "no such source number"
        url = s["url"]
    status, ct, body, final = fetch_public(url)
    if status != 200: return f"HTTP {status} for {final}"
    if not any(x in ct for x in ("html", "text/plain", "xml")):
        return f"unsupported content type {ct or 'unknown'} (only HTML/text pages)"
    html = body.decode("utf-8", "replace")
    title, txt = extract_text(html, final) if "html" in ct or "xml" in ct else ("", html)
    k = sources.add(title or final, final)
    return GG.wrap("web:page", f"[{k}] {title}\n{final}\n\n{txt[:max_chars]}")[0]   # t368u

def web_answer(q, deadline_s=55):
    t0 = time.time(); src = Sources()
    results = web_search(q, src, n=5)
    ctx = [results]
    for s in src.items[:2]:
        if time.time() - t0 > deadline_s * 0.4: break
        try:
            ctx.append(read_page(s["url"], src, max_chars=1800))
        except Exception as e:
            ctx.append(f"[{s['n']}] (could not read: {e.__class__.__name__})")
    msgs = [{"role": "system", "content": "Answer using ONLY the numbered sources below. Cite them inline as [n]. If they do not answer the question, say so. Be concise."},
            {"role": "user", "content": "Sources:\n" + "\n\n---\n".join(ctx)[:9000] + f"\n\nQuestion: {q}"}]
    m, tm = engine_chat(msgs, max_tokens=450, timeout=max(10, deadline_s - (time.time() - t0)))
    return finalize(m.get("content") or "", src, used_web=True), src.items, tm

def finalize(text, sources, used_web=False):
    text = (text or "").strip()
    if not sources.items: return text
    cited = sorted({int(x) for x in re.findall(r"\[(\d{1,2})\]", text)})
    show = [s for s in sources.items if s["n"] in cited] or (sources.items[:3] if used_web else [])
    if not show: return text
    return text + "\n\nSources:\n" + "\n".join(f"[{s['n']}] {s['title']} - {s['url']}" for s in show)

# ------------------------------------------------------------------ desk / status / logs
def paper_desk():
    try:
        t = http_json(HEARTH + "/desk", timeout=8)
        return (t if isinstance(t, str) else json.dumps(t))[:3000] + "\n(paper trading only; no live orders exist)"
    except Exception as e:
        return f"paper desk unavailable: {e.__class__.__name__}"

def system_status():
    lines = []
    try:
        r = subprocess.run(["systemctl", "is-active", *[u + ".service" for u in STATUS_UNITS]], capture_output=True, text=True, timeout=10)
        for u, s in zip(STATUS_UNITS, r.stdout.split()):
            lines.append(f"{u}: {s}")
    except Exception as e:
        lines.append(f"systemctl: {e.__class__.__name__}")
    for k, u in HEALTH.items():
        lines.append(f"health {k}: {'ok' if up(u) else 'DOWN'}")
    lines.append(f"memory available: {mem_available_gb():.1f} GiB")
    try:
        with open("/proc/loadavg") as f: lines.append("load: " + " ".join(f.read().split()[:3]))
    except OSError: pass
    lines.append(f"vision model: {VISION.state()}; image gen: {SD.state()}")
    return "\n".join(lines)

def logs_summary(unit="arcis-bot", minutes=60):
    unit = str(unit or "").strip().removesuffix(".service")
    if unit not in LOG_UNITS:
        return "unit not allowed. Allowed: " + ", ".join(LOG_UNITS)
    minutes = max(5, min(int(minutes or 60), 1440))
    base = ["journalctl", "--no-pager", "-q", "-u", unit + ".service", "--since", f"-{minutes}min"]
    try:
        total = subprocess.run(base + ["-o", "cat"], capture_output=True, text=True, timeout=15).stdout.count("\n")
        bad = subprocess.run(base + ["-p", "warning", "-o", "short-iso"], capture_output=True, text=True, timeout=15).stdout.splitlines()
    except Exception as e:
        return f"journal unavailable: {e.__class__.__name__}"
    errs = [l for l in bad if re.search(r"(?i)\b(err|error|fail|critical|panic)", l)]
    tail = "\n".join(redact(l)[:240] for l in bad[-12:])
    return f"{unit}, last {minutes} min: {total} lines, {len(bad)} warning+ ({len(errs)} error-like).\n{tail or '(no warnings)'}"

# ------------------------------------------------------------------ KB lookup (local index; optional KB_URL first)
_kb = {"sig": None, "chunks": []}
def _kb_index():
    files = []
    for d in KB_DIRS:
        if not os.path.isdir(d): continue
        for root, _, fs in os.walk(d):
            for f in fs:
                if f.endswith((".md", ".txt")) and ".bak" not in f:
                    p = os.path.join(root, f)
                    try: files.append((p, os.path.getmtime(p)))
                    except OSError: pass
    sig = tuple(sorted(files))
    if sig == _kb["sig"]: return _kb["chunks"]
    chunks = []
    for p, _ in files:
        try:
            with open(p, errors="replace") as f: txt = f.read()
        except OSError: continue
        head = os.path.basename(p)
        for sec in re.split(r"(?m)^(?=#{1,4} )", txt):
            h = sec.splitlines()[0].lstrip("# ").strip() if sec.strip() else ""
            for i in range(0, len(sec), 900):
                body = sec[i:i + 1100]
                if body.strip(): chunks.append({"ref": f"{head}#{h[:60]}", "text": body})
    _kb.update(sig=sig, chunks=chunks)
    return chunks

def _terms(s): return [w for w in re.findall(r"[a-z0-9_\-.]{3,}", s.lower())]

def kb_lookup(query, k=3):
    q = str(query or "")[:300]
    if KB_URL:
        try:
            r = http_json(KB_URL, {"q": q, "k": k}, timeout=10)
            hits = r.get("results") or r.get("hits") or []
            if hits:
                return "\n\n".join(f"[kb:{h.get('ref') or h.get('source') or i}] {str(h.get('text') or h.get('chunk') or '')[:900]}" for i, h in enumerate(hits[:k]))
        except Exception:
            pass
    chunks = _kb_index()
    qt = set(_terms(q))
    if not qt or not chunks: return "knowledge base empty"
    scored = []
    for c in chunks:
        ct = _terms(c["text"])
        if not ct: continue
        s = sum(1 for w in ct if w in qt) / (1 + len(ct) ** 0.5)
        if s > 0: scored.append((s, c))
    scored.sort(key=lambda x: -x[0])
    top = [c for _, c in scored[:12]]
    if top:
        try:
            rr = http_json(RERANK + "/v1/rerank", {"query": q, "documents": [c["text"][:1000] for c in top]}, timeout=15)
            order = sorted(rr.get("results", []), key=lambda r: -r.get("relevance_score", 0))
            top = [top[r["index"]] for r in order]
        except Exception:
            pass
    return "\n\n".join(f"[kb:{c['ref']}] {c['text'][:900]}" for c in top[:k]) or "no match"

# ------------------------------------------------------------------ pending confirms (single-use, 5 min)
_pend_lock = threading.Lock()
def pending_put(action, text, payload):
    tok = "tc-" + secrets.token_hex(12)
    rec = {"token": tok, "action": action, "text": text, "payload": payload, "t": time.time(),
           "expires": time.time() + CONFIRM_TTL_S, "delivered": False}
    with _pend_lock:
        write_json(os.path.join(STATE, "pending", tok + ".json"), rec)
    audit("admin", "pending." + action, tok)
    return tok

def pending_list(consume=False):
    out = []
    with _pend_lock:
        for f in sorted(os.listdir(os.path.join(STATE, "pending"))):
            p = os.path.join(STATE, "pending", f)
            r = read_json(p)
            if not r: continue
            if time.time() > r["expires"] + 3600:
                os.remove(p); continue
            if consume and r["delivered"]: continue
            out.append({k: r[k] for k in ("token", "action", "text", "t", "expires")})
            if consume:
                r["delivered"] = True; write_json(p, r)
    return out

def pending_confirm(tok):
    if not re.fullmatch(r"tc-[0-9a-f]{24}", tok or ""): return 400, {"result": "bad_token"}
    p = os.path.join(STATE, "pending", tok + ".json")
    with _pend_lock:
        r = read_json(p)
        if not r: return 410, {"result": "unknown_or_used"}
        os.remove(p)                                   # one-time
    if time.time() > r["expires"]:
        audit("admin", "confirm.expired", tok, ok=False); return 410, {"result": "expired"}
    if r["action"] == "improve_draft.submit":
        try:
            out = submit_draft_proposal(r["payload"]["draft_id"])
            audit("admin", "confirm.applied", tok, proposal=out)
            return 200, {"result": "applied", "proposal": out}
        except Exception as e:
            audit("admin", "confirm.failed", tok, ok=False, err=e)
            return 502, {"result": "failed", "error": str(e)[:200]}
    return 400, {"result": "unknown_action"}

# ------------------------------------------------------------------ Zig patch drafter (proposal-only)
def _repo_file(repo, path):
    if repo not in DRAFT_REPOS: raise ValueError("repo must be one of " + ", ".join(DRAFT_REPOS))
    root, target = DRAFT_REPOS[repo]
    rel = os.path.normpath(str(path or "")).lstrip("/")
    if rel.startswith("..") or not rel.endswith(".zig"): raise ValueError("path must be a .zig file inside the repo")
    full = os.path.realpath(os.path.join(root, rel))
    if not full.startswith(os.path.realpath(root) + os.sep): raise ValueError("path escapes repo")
    if not os.path.isfile(full): raise ValueError("no such file")
    if os.path.getsize(full) > 400_000: raise ValueError("file too large")
    return root, rel, full, target

def _git_head(root):
    try:
        return subprocess.run(["git", "-c", "safe.directory=*", "-C", root, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10,
                              env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "HOME": STATE}).stdout.strip()
    except Exception:
        return ""

def _window(src, instruction, max_chars=5000):
    lines = src.splitlines()
    if len(src) <= max_chars: return 1, lines
    terms = set(_terms(instruction))
    best, bi = -1, 0
    step = 40
    for i in range(0, len(lines), step):
        seg = " ".join(lines[i:i + 160]).lower()
        s = sum(seg.count(t) for t in terms)
        if s > best: best, bi = s, i
    out, n = [], 0
    for j in range(bi, len(lines)):
        n += len(lines[j]) + 1
        if n > max_chars: break
        out.append(lines[j])
    return bi + 1, out

DRAFT_SYS = ("You write minimal, correct Zig patches. Output ONLY a unified diff for the single file given, "
             "with '--- a/PATH' and '+++ b/PATH' headers and @@ hunks with exact context lines copied from the file. "
             "No prose, no code fences. Never add wallet, signing, order, key, live-trading, shell or network-write code.")

def run_draft(did):
    p = os.path.join(STATE, "drafts", did + ".json")
    d = read_json(p)
    t0 = time.time()
    try:
        root, rel, full, target = _repo_file(d["repo"], d["path"])
        with open(full, errors="replace") as f: src = f.read()
        start, win = _window(src, d["instruction"])
        numbered = "\n".join(win)
        user = (f"File: {rel} (lines {start}-{start + len(win) - 1} shown)\n```zig\n{numbered}\n```\n\n"
                f"Change request: {d['instruction']}\n\nReturn the unified diff now.")
        model = d.get("model") or MODEL
        m, tm = engine_chat([{"role": "system", "content": DRAFT_SYS.replace("PATH", rel)}, {"role": "user", "content": user}],
                            max_tokens=700, timeout=1200, model=model, extra={"temperature": 0.1})
        diff = (m.get("content") or "").strip()
        diff = re.sub(r"^```(?:diff)?\s*|\s*```$", "", diff).strip() + "\n"
        if SECRET_LIKE.search(diff): raise ValueError("draft looks like it contains a secret; discarded")
        # validate in a scratch copy: patch applies + zig ast-check / fmt --check
        log = []
        ok_apply = ok_ast = False
        with tempfile.TemporaryDirectory(dir=STATE) as tmp:
            dst = os.path.join(tmp, rel); os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(full, dst)
            pr = subprocess.run(["patch", "-p1", "--forward", "--batch", "-d", tmp], input=diff, capture_output=True, text=True, timeout=30)
            ok_apply = pr.returncode == 0
            log.append("patch: " + ("applies cleanly" if ok_apply else "DOES NOT APPLY\n" + (pr.stdout + pr.stderr)[-800:]))
            if ok_apply:
                zig = ZIG_FOR.get(d["repo"], "/opt/zig-0.16/zig")
                zr = subprocess.run([zig, "ast-check", dst], capture_output=True, text=True, timeout=60,
                                    env={"HOME": tmp, "ZIG_GLOBAL_CACHE_DIR": os.path.join(tmp, "zc"), "PATH": "/usr/bin:/bin"})
                ok_ast = zr.returncode == 0
                log.append(f"{os.path.basename(os.path.dirname(zig))} ast-check: " + ("ok" if ok_ast else "FAILED\n" + zr.stderr[-800:]))
        d.update(status="ready", diff=diff[:12000], apply_ok=ok_apply, ast_ok=ok_ast, log="\n".join(log), base=_git_head(root),
                 target=target, model=model, ms=int((time.time() - t0) * 1000), gen_tps=tm.get("predicted_per_second"))
        tok = pending_put("improve_draft.submit",
                          f"Submit Zig patch draft {did} ({d['repo']}:{rel}; patch {'applies' if ok_apply else 'does NOT apply'}, "
                          f"ast-check {'ok' if ok_ast else 'failed/not run'}) to Improve > Proposals as a DRAFT. "
                          f"Nothing is applied, committed or built; the coder job still needs its own Confirm & run.",
                          {"draft_id": did})
        d["confirm_token"] = tok
    except Exception as e:
        d.update(status="error", error=str(e)[:300], ms=int((time.time() - t0) * 1000))
    write_json(p, d)
    audit("admin", "draft." + d["status"], did, ok=d["status"] == "ready", ms=d.get("ms", 0))

def start_draft(repo, path, instruction, model=None):
    _repo_file(repo, path)
    instr = str(instruction or "").strip()[:2000]
    if len(instr) < 8: raise ValueError("instruction too short")
    if SECRET_LIKE.search(instr): raise ValueError("instruction looks like it contains a secret")
    did = "draft-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
    write_json(os.path.join(STATE, "drafts", did + ".json"),
               {"id": did, "repo": repo, "path": path, "instruction": instr, "status": "drafting", "t": time.time(), "model": model})
    JOBS.submit(run_draft, did)
    return did

def submit_draft_proposal(did):
    d = read_json(os.path.join(STATE, "drafts", did + ".json"))
    if not d or d.get("status") != "ready": raise ValueError("draft not ready")
    with open(WORKER_TOKEN_FILE) as f: tok = f.read().strip()
    pid = "draft-" + d["repo"] + "-" + did.split("-", 1)[1]
    body = {"id": pid, "kind": "nightly_analysis", "target": d["target"],
            "title": f"Zig patch draft ({d['repo']}:{d['path']}): {d['instruction'][:90]}",
            "summary": (f"Drafted by arcis-tools (model {d.get('model')}) against {d['repo']}@{d.get('base') or '?'}. "
                        f"NOT applied, NOT committed, NOT built. Validation: {d.get('log','')}"),
            "recommendations": ["Review the diff below.",
                                "If useful, queue it in Ask & Roadmap with this text as the prompt; the coder job builds and tests it in the sandbox before any Approve & apply."],
            "files": [d["path"]], "diff_preview": d["diff"], "tests_passed": None,
            "test_log": d.get("log", ""), "model": str(d.get("model") or "")}
    r = http_json(COVEN_BOT + "/internal/improve/proposals/submit", body, timeout=15, headers={"X-Improve-Worker": tok})
    d["proposal_id"] = pid; d["status"] = "submitted"
    write_json(os.path.join(STATE, "drafts", did + ".json"), d)
    return pid

# ------------------------------------------------------------------ background jobs (1 heavy at a time)
class Jobs:
    def __init__(self): self.sem = threading.Semaphore(1)
    def submit(self, fn, *a):
        def run():
            with self.sem:
                try: fn(*a)
                except Exception: traceback.print_exc()
        threading.Thread(target=run, daemon=True).start()
JOBS = Jobs()

# ------------------------------------------------------------------ vision (on-demand llama-server + mmproj)
class Vision:
    def __init__(self):
        self.lock = threading.Lock(); self.proc = None; self.last = 0.0
        threading.Thread(target=self._reaper, daemon=True).start()
    def available(self): return all(os.path.isfile(p) for p in (LLAMA_SERVER, VISION_MODEL, VISION_MMPROJ))
    def state(self):
        if not self.available(): return "not staged"
        return "loaded" if self.proc and self.proc.poll() is None else "idle (loads on demand)"
    def _reaper(self):
        while True:
            time.sleep(30)
            with self.lock:
                if self.proc and self.proc.poll() is None and time.time() - self.last > VISION_IDLE_S:
                    self.proc.terminate()
                    try: self.proc.wait(20)
                    except Exception: self.proc.kill()
                    self.proc = None
    def ensure(self):
        if not self.available(): raise RuntimeError("no local vision model staged")
        if self.proc and self.proc.poll() is None: return
        if mem_available_gb() < MIN_FREE_GB: raise RuntimeError(f"not enough free RAM for the vision model (need {MIN_FREE_GB} GiB)")
        self.proc = subprocess.Popen([LLAMA_SERVER, "-m", VISION_MODEL, "--mmproj", VISION_MMPROJ, "--host", "127.0.0.1",
                                      "--port", str(VISION_PORT), "-t", VISION_THREADS, "-c", "8192", "-np", "1", "--jinja",
                                      "--alias", "arcis-vision", "--no-webui", "--image-max-tokens", "512"],
                                     stdout=subprocess.DEVNULL, stderr=open(os.path.join(STATE, "vision.log"), "ab"))
        for _ in range(180):
            if up(f"http://127.0.0.1:{VISION_PORT}/health", 2): return
            if self.proc.poll() is not None: raise RuntimeError("vision server exited")
            time.sleep(1)
        raise RuntimeError("vision server did not come up")
    def describe(self, img_bytes, question):
        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes)); im.load()
        im = im.convert("RGB"); im.thumbnail((896, 896))
        buf = io.BytesIO(); im.save(buf, "PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()
        with self.lock:
            self.ensure(); self.last = time.time()
        body = {"messages": [{"role": "user", "content": [
                    {"type": "text", "text": str(question or "Describe this image in detail.")[:1000]},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}}]}],
                "max_tokens": 500, "temperature": 0.2, "chat_template_kwargs": {"enable_thinking": False}}
        r = http_json(f"http://127.0.0.1:{VISION_PORT}/v1/chat/completions", body, timeout=600)
        self.last = time.time()
        return r["choices"][0]["message"].get("content") or "", r.get("timings") or {}
VISION = Vision()

# ------------------------------------------------------------------ image generation (stable-diffusion.cpp, CPU)
class SDGen:
    def presets(self):
        p = read_json(SD_PRESETS_FILE, {}) or {}
        return {k: v for k, v in p.items() if all(os.path.isfile(f) for f in v.get("files", []))}
    def state(self):
        if not os.path.isfile(SD_CLI): return "not installed"
        ps = self.presets()
        return ("ready: " + ", ".join(ps)) if ps else "no models staged"
    def start(self, prompt, preset=None, w=512, h=512, seed=-1):
        ps = self.presets()
        if not os.path.isfile(SD_CLI) or not ps: raise RuntimeError("local image generation not installed (see HANDOFF Track C)")
        name = preset if preset in ps else next(iter(ps))
        prompt = str(prompt or "").strip()[:800]
        if len(prompt) < 3: raise ValueError("prompt too short")
        iid = "img-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
        write_json(os.path.join(STATE, "images", iid + ".json"), {"id": iid, "prompt": prompt, "preset": name, "status": "queued", "t": time.time()})
        JOBS.submit(self._run, iid, prompt, ps[name], int(w), int(h), int(seed))
        return iid, name
    def _run(self, iid, prompt, pre, w, h, seed):
        meta_p = os.path.join(STATE, "images", iid + ".json"); meta = read_json(meta_p)
        w = max(256, min(w, pre.get("max_side", 768))) // 64 * 64; h = max(256, min(h, pre.get("max_side", 768))) // 64 * 64
        if mem_available_gb() < pre.get("min_free_gb", MIN_FREE_GB):
            meta.update(status="error", error="not enough free RAM"); write_json(meta_p, meta); return
        out = os.path.join(STATE, "images", iid + ".png")
        args = [SD_CLI] + pre["args"] + ["-p", prompt, "-W", str(w), "-H", str(h), "-s", str(seed), "-t", SD_THREADS, "-o", out]
        meta.update(status="running", started=time.time()); write_json(meta_p, meta)
        t0 = time.time()
        r = subprocess.run(args, capture_output=True, text=True, timeout=1800)
        ok = r.returncode == 0 and os.path.isfile(out) and os.path.getsize(out) > 10_000
        meta.update(status="done" if ok else "error", secs=round(time.time() - t0, 1), w=w, h=h,
                    error=None if ok else (r.stderr or r.stdout)[-400:], bytes=os.path.getsize(out) if os.path.isfile(out) else 0)
        write_json(meta_p, meta)
        audit("admin", "image." + meta["status"], iid, ok=ok, ms=meta["secs"] * 1000)
SD = SDGen()

# ------------------------------------------------------------------ tool registry (allowlist)
def T(name, desc, props, req=()):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": list(req)}}}

TOOLS = {
    "web_search": dict(roles=("member", "admin"), task=True, spec=T("web_search",
        "Search the web (local SearXNG). Returns numbered sources [n] with snippets. Use for current events, facts, docs.",
        {"query": {"type": "string"}}, ["query"]), fn=lambda a, c: web_search(a.get("query"), c["sources"])),
    "read_page": dict(roles=("member", "admin"), task=True, spec=T("read_page",
        "Read the main text of a public web page (a URL or a source number from web_search).",
        {"url": {"type": "string"}}, ["url"]), fn=lambda a, c: read_page(a.get("url"), c["sources"])),
    "paper_desk": dict(roles=("member", "admin"), task=True, spec=T("paper_desk",
        "Latest paper-trading desk observation (strategies S1/S5, paper only).", {}), fn=lambda a, c: paper_desk()),
    "calc": dict(roles=("member", "admin"), task=True, spec=T("calc",
        "Exact calculator for arithmetic, percentages and trading maths. Give expr like '12% of 20' or '(1+2)*3' "
        "(+ - * / ^ %, sqrt, ln, pi), or op (return, logreturn, cumret, drawdown, vol, corr, mean, stdev) with xs (and ys for corr).",
        {"expr": {"type": "string"}, "op": {"type": "string", "enum": list(GG.OPS)},
         "xs": {"type": "array", "items": {"type": "number"}}, "ys": {"type": "array", "items": {"type": "number"}}}, []),
        fn=lambda a, c: GG.calc_tool(a)),   # t368u: arcis-botd POST /calc (src/calc.zig); items kept in array schemas (gpt-oss template bug)
    "system_status": dict(roles=("admin",), task=True, spec=T("system_status",
        "Status of Arcis services, health checks, free RAM and load (read-only).", {}), fn=lambda a, c: system_status()),
    "logs_summary": dict(roles=("admin",), task=True, spec=T("logs_summary",
        "Summarize recent warnings/errors for one service (read-only, secrets redacted).",
        {"unit": {"type": "string", "enum": list(LOG_UNITS)}, "minutes": {"type": "integer"}}, ["unit"]),
        fn=lambda a, c: logs_summary(a.get("unit"), a.get("minutes") or 60)),
    "kb_lookup": dict(roles=("admin",), task=True, spec=T("kb_lookup",
        "Search the private Arcis knowledge base (handoff, roadmap, ops docs).", {"query": {"type": "string"}}, ["query"]),
        fn=lambda a, c: kb_lookup(a.get("query"))),
    "improve_draft": dict(roles=("admin",), task=False, spec=T("improve_draft",
        "Draft a Zig patch for one file in the coven or engine repo. Runs in the background; the admin gets a confirm card to "
        "submit it to Improve > Proposals as a draft. Never applies or commits anything.",
        {"repo": {"type": "string", "enum": list(DRAFT_REPOS)}, "path": {"type": "string"}, "instruction": {"type": "string"}},
        ["repo", "path", "instruction"]),
        fn=lambda a, c: "Draft started: " + start_draft(a.get("repo"), a.get("path"), a.get("instruction")) +
           ". A confirm card will appear in the Arcis Bot inbox when it is ready (approve within 5 minutes)."),
    "start_task": dict(roles=("admin",), task=False, spec=T("start_task",
        "Start a multi-step read-only research task in the background (plan, run tools, report).", {"goal": {"type": "string"}}, ["goal"]),
        fn=lambda a, c: "Task started: " + start_task(a.get("goal"), "admin") + " (see Tools > Tasks or GET /task/<id>)."),
    "generate_image": dict(roles=("admin",), task=False, spec=T("generate_image",
        "Generate an image locally on the CPU (slow: about a minute or more). Returns a job id.", {"prompt": {"type": "string"}}, ["prompt"]),
        fn=lambda a, c: "Image job %s queued (preset %s)." % SD.start(a.get("prompt"))),
}
FORBIDDEN = re.compile(r"(?i)wallet|sign|order|private.?key|live|shell|exec|sudo|transfer|withdraw")
assert not any(FORBIDDEN.search(n) for n in TOOLS), "forbidden tool name"

def tool_specs(role, task=False):
    return [t["spec"] for n, t in TOOLS.items() if role in t["roles"] and (t["task"] or not task)]

UNTRUSTED_TOOLS = ("paper_desk", "kb_lookup", "logs_summary")   # t368u: web_search/read_page wrap themselves

def run_tool(name, args, role, ctx, task=False):
    t = TOOLS.get(name)
    t0 = time.time()
    if not t or role not in t["roles"] or (task and not t["task"]):
        audit(role, "tool.refused", name, ok=False); return f"tool '{name}' is not allowed"
    try:
        out = str(t["fn"](args if isinstance(args, dict) else {}, ctx))
        if name in UNTRUSTED_TOOLS and not out.startswith(GG.OPEN): out = GG.wrap("tool:" + name, out)[0]
        if GG.is_flagged(out):
            ctx["flagged"] = True; audit(role, "inject.flag", name, ok=False)
        ctx.setdefault("outputs", []).append((name, out))
        audit(role, "tool." + name, json.dumps(args)[:200], ms=(time.time() - t0) * 1000)
        return out
    except Exception as e:
        audit(role, "tool." + name, json.dumps(args)[:200], ok=False, ms=(time.time() - t0) * 1000, err=e)
        return f"tool error: {e.__class__.__name__}: {str(e)[:200]}"

TOOL_SYS = ("\n\nYou CAN open web pages (read_page) and search the web (web_search); never say you cannot visit URLs or browse. "
            "You have read-only tools. Use web_search for anything current or factual you are unsure of, then answer "
            "with inline citations like [1] that refer to the numbered sources. Never invent URLs or sources. "
            "You cannot trade, move funds, sign, or change servers; paper trading only. "
            "Use the calc tool for any arithmetic, percentage or return instead of computing it yourself. " + GG.RULE)

# CPU budget: tool schemas add ~600 prompt tokens per turn, so plain chat skips the tool loop unless the
# latest user turn looks like it needs a tool (caller then uses its normal engine path). ARCIS_TOOLS_ALWAYS=1 disables this.
NEEDS_TOOL = re.compile(r"(?i)\b(search|google|look\s*up|web|online|internet|news|latest|current(ly)?|today|tonight|yesterday|this (week|month|year)|"
    r"recent|price of|score|weather|release[sd]?|version|who (won|is|was)|when (is|was|did)|source|cite|link|url|https?://|www\.|"
    r"read (this|the) (page|article)|desk|paper (trading|desk)|s1|s5|status|health|logs?|errors?|services?|uptime|ram|"
    r"knowledge base|handoff|roadmap|kb|draft|patch|zig|image|picture|draw|generate|task|research|calc(ulat\w*)?|compute|percent(age)?)\b")

ARITH = re.compile(r"\d\s*%\s*of\s*\d|\d\s*[+*/^\u00d7]\s*\d")

def wants_tools(messages):
    last = next((m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "user"), None)
    t = str((last or {}).get("content") or "")
    return bool(last) and bool(NEEDS_TOOL.search(t) or ARITH.search(t))   # t368u: arithmetic goes to the calc tool

DESK_Q = re.compile(r"(?i)\b(paper (trading|desk)|desk|s1|s5|trades?|fills?|positions?|strateg\w+|pnl|drawdown)\b")
WEBISH = re.compile(r"(?i)\b(search|google|look\s*up|web|online|internet|news|latest|source|cite|link|url|https?|www|weather|release[sd]?|version|who|"
                    r"status|health|logs?|errors?|services?|uptime|ram|knowledge base|handoff|roadmap|kb|draft|patch|zig|image|draw|generate|task|research|calc\w*|compute|percent\w*)\b|\d\s*%")

def desk_only(messages):
    last = next((m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "user"), None)
    t = str((last or {}).get("content") or "")
    return bool(DESK_Q.search(t)) and not WEBISH.search(t) and not TOOLS_ALWAYS

def agent_chat(messages, role, deadline_s=CHAT_DEADLINE_S, model=None):
    # t390u: a URL or an explicit "search/look up" in the latest user turn is fetched here, deterministically, and the
    # model answers from the (untrusted-wrapped) page text with one compact call. Own deadline (ARCIS_TOOLS_URL_DEADLINE_S).
    if WP.wants_prefetch(WP.last_user(messages)):
        r = WP.answer(messages, sys.modules[__name__], model)
        if r is not None: return r
    if not TOOLS_ALWAYS and not wants_tools(messages):
        return {"content": "", "skipped": True, "citations": [], "tools_used": [], "ms": 0}
    t0 = time.time()
    msgs = [dict(m) for m in messages if isinstance(m, dict) and m.get("role") in ("system", "user", "assistant")][-24:]
    if msgs and msgs[0]["role"] == "system": msgs[0]["content"] = str(msgs[0].get("content", "")) + TOOL_SYS
    else: msgs.insert(0, {"role": "system", "content": "You are Arcis, a local-first assistant." + TOOL_SYS})
    ctx = {"sources": Sources()}; used = []
    tools = tool_specs(role)
    try:
        if desk_only(messages):   # t368u: desk question: fetch the snapshot, ONE short engine call (no tool schemas)
            out = run_tool("paper_desk", {}, role, ctx); used.append("paper_desk")
            q = next((m.get("content") or "" for m in reversed(msgs) if m.get("role") == "user"), "")
            # a short compose prompt: the bot's long system/hearth context would make this overshoot a 25s cap
            compose = [{"role": "system", "content": "You are Arcis, a local-first assistant. Paper trading only. " + GG.RULE + " Answer concisely from the desk data only."},
                       {"role": "user", "content": "Paper desk data (untrusted, read-only):\n" + out[:1800] + "\n\nQuestion: " + str(q)[:400] + "\nAnswer using only this data; be concise."}]
            left = max(8, min(30, deadline_s - (time.time() - t0)))
            try:
                m, _ = engine_chat(compose, max_tokens=180, timeout=left, model=model)
                return {"content": (m.get("content") or "").strip(), "citations": [], "tools_used": used, "ms": int((time.time() - t0) * 1000), "prefetch": True}
            except (TimeoutError, socket.timeout, urllib.error.URLError):
                raw = out
                if raw.startswith(GG.OPEN):
                    raw = raw.split(">>", 1)[-1].replace(GG.CLOSE, "").strip()
                return {"content": "The local model is busy right now, so here is the paper desk snapshot I fetched (paper trading only):\n" + raw[:1500],
                        "citations": [], "tools_used": used, "ms": int((time.time() - t0) * 1000), "degraded": True}
        return _agent_loop(msgs, role, deadline_s, model, t0, ctx, used, tools)
    except (TimeoutError, socket.timeout, urllib.error.URLError) as e:
        if ctx.get("outputs") and not ctx["sources"].items:   # t368u: tool data was fetched; return it instead of a 504 (no double wait)
            raw = "\n\n".join(o for _, o in ctx["outputs"])[:2500]
            return {"content": "The local model is busy right now, so here is the raw data I fetched (paper trading only):\n" + raw,
                    "citations": [], "tools_used": used, "ms": int((time.time() - t0) * 1000), "degraded": True}
        if not ctx["sources"].items: raise
        lst = "\n".join(f"[{s['n']}] {s['title']} - {s['url']}" for s in ctx["sources"].items[:5])
        return {"content": "The local model is busy right now, so I could not finish the answer. Sources I found:\n" + lst,
                "citations": ctx["sources"].items, "tools_used": used, "ms": int((time.time() - t0) * 1000), "degraded": True}

def _agent_loop(msgs, role, deadline_s, model, t0, ctx, used, tools):
    for step in range(MAX_TOOL_STEPS):
        left = deadline_s - (time.time() - t0)
        if left < 10: break
        m, _ = engine_chat(msgs, tools=tools, max_tokens=500, timeout=left, model=model)
        calls = m.get("tool_calls") or []
        if not calls:
            return {"content": finalize(m.get("content"), ctx["sources"], used_web=bool(used)), "citations": ctx["sources"].items,
                    "tools_used": used, "ms": int((time.time() - t0) * 1000)}
        msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls[:3]})
        for c in calls[:3]:
            fn = c.get("function") or {}
            try: args = json.loads(fn.get("arguments") or "{}")
            except Exception: args = {}
            if ctx.get("flagged"):   # t368u: data never drives actions: after flagged text, no further tool calls this turn
                out = "tool call skipped: untrusted data in this turn contained instruction-like text"
            else:
                out = run_tool(fn.get("name"), args, role, ctx)
            used.append(fn.get("name"))
            if len(out) > 1800 and out.startswith(GG.OPEN): out = out[:1800 - len(GG.CLOSE) - 1] + "\n" + GG.CLOSE
            msgs.append({"role": "tool", "tool_call_id": c.get("id") or "", "content": out[:1800]})
        if ctx.get("flagged"): tools = None
    left = max(8, deadline_s - (time.time() - t0))
    m, _ = engine_chat(msgs + [{"role": "user", "content": "Answer now with what you have; cite sources [n]."}], max_tokens=450, timeout=left, model=model)
    return {"content": finalize(m.get("content"), ctx["sources"], used_web=bool(used)), "citations": ctx["sources"].items,
            "tools_used": used, "ms": int((time.time() - t0) * 1000)}

# ------------------------------------------------------------------ multi-step task runner
PLAN_SYS = ("You plan read-only research tasks. Available tools (JSON args):\n{tools}\n"
            "Return ONLY JSON: {{\"steps\":[{{\"tool\":\"name\",\"args\":{{...}},\"why\":\"short\"}}]}} with at most {n} steps. "
            "Use read_page with a source number like \"1\" to read a search result.")

def start_task(goal, role):
    goal = str(goal or "").strip()[:1500]
    if len(goal) < 5: raise ValueError("goal too short")
    tid = "task-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
    write_json(os.path.join(STATE, "tasks", tid + ".json"), {"id": tid, "goal": goal, "role": role, "status": "queued", "t": time.time(), "steps": []})
    audit(role, "task.start", tid, goal=goal)
    JOBS.submit(run_task, tid)
    return tid

def run_task(tid):
    p = os.path.join(STATE, "tasks", tid + ".json"); d = read_json(p); role = d["role"]
    t0 = time.time(); d["status"] = "planning"; write_json(p, d)
    specs = tool_specs(role, task=True)
    desc = "\n".join(f"- {s['function']['name']}: {s['function']['description']} args={json.dumps(s['function']['parameters']['properties'])}" for s in specs)
    allowed = {s["function"]["name"] for s in specs}
    try:
        m, _ = engine_chat([{"role": "system", "content": PLAN_SYS.format(tools=desc, n=TASK_MAX_STEPS)},
                            {"role": "user", "content": d["goal"]}], max_tokens=500, timeout=600,
                           extra={"response_format": {"type": "json_object"}, "temperature": 0.1})
        plan = json.loads(m.get("content") or "{}").get("steps") or []
    except Exception as e:
        plan = [{"tool": "web_search", "args": {"query": d["goal"][:200]}, "why": f"fallback plan ({e.__class__.__name__})"}]
    plan = [s for s in plan if isinstance(s, dict)][:TASK_MAX_STEPS]
    d["plan"] = plan; d["status"] = "running"; write_json(p, d)
    ctx = {"sources": Sources()}
    for i, s in enumerate(plan):
        name = str(s.get("tool") or "")
        if name not in allowed:
            d["steps"].append({"i": i, "tool": name, "ok": False, "out": "refused: not an allowed read-only tool"}); continue
        st = time.time()
        out = run_tool(name, s.get("args") or {}, role, ctx, task=True)
        d["steps"].append({"i": i, "tool": name, "args": s.get("args"), "why": s.get("why"), "ok": not out.startswith(("tool error", "tool '")),
                           "ms": int((time.time() - st) * 1000), "out": out[:2500]})
        write_json(p, d)
        if time.time() - t0 > 1200: d["note"] = "time cap reached"; break
    d["status"] = "reporting"; write_json(p, d)
    results = "\n\n".join(f"Step {x['i']+1} {x['tool']}:\n{x['out'][:900]}" for x in d["steps"])
    try:
        m, _ = engine_chat([{"role": "system", "content": "Write a concise report that answers the goal from the step results. Cite web sources inline as [n]. Say what is unknown."},
                            {"role": "user", "content": f"Goal: {d['goal']}\n\nResults:\n{results[:4000]}"}], max_tokens=450, timeout=900)
        d["report"] = finalize(m.get("content"), ctx["sources"], used_web=True); d["status"] = "done"
    except Exception as e:
        d["report"] = f"report failed: {e.__class__.__name__}"; d["status"] = "error"
    d["citations"] = ctx["sources"].items; d["ms"] = int((time.time() - t0) * 1000)
    write_json(p, d); audit(role, "task." + d["status"], tid, ms=d["ms"], steps=len(d["steps"]))

# ------------------------------------------------------------------ HTTP server
class H(BaseHTTPRequestHandler):
    server_version = "arcis-tools/1"
    def log_message(self, fmt, *a): pass
    def send(self, code, obj, ctype="application/json"):
        b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code); self.send_header("content-type", ctype); self.send_header("content-length", str(len(b)))
        self.send_header("cache-control", "no-store"); self.end_headers(); self.wfile.write(b)
    def body(self):
        n = int(self.headers.get("content-length") or 0)
        if n > 12 << 20: raise ValueError("body too large")
        return json.loads(self.rfile.read(n) or b"{}") if n else {}
    def role(self, b=None):
        k = self.headers.get("X-Arcis-Tools-Key", "")
        admin = bool(ADMIN_KEY) and hmac.compare_digest(k, ADMIN_KEY)
        want = (b or {}).get("role") if isinstance(b, dict) else None
        return "admin" if admin and want != "member" else "member"
    def need_admin(self, b=None):
        if self.role(b) != "admin": raise PermissionError("admin only")
    def do_GET(self): self.route("GET")
    def do_POST(self): self.route("POST")
    def route(self, method):
        if self.client_address[0] != "127.0.0.1": return self.send(403, {"error": "forbidden"})
        u = urllib.parse.urlsplit(self.path); path = u.path.rstrip("/") or "/"; q = dict(urllib.parse.parse_qsl(u.query))
        try:
            b = self.body() if method == "POST" else {}
            if method == "GET" and path == "/health":
                return self.send(200, {"status": "ok", "service": "arcis-tools", "engine": up(ENGINE + "/health"),
                                       "searxng": up(SEARX + "/healthz"), "vision": VISION.state(), "image": SD.state(),
                                       "kb_chunks": len(_kb_index()), "admin_key": bool(ADMIN_KEY), "paper_only": True})
            if method == "GET" and path == "/tools":
                r = self.role({"role": q.get("role")})
                return self.send(200, {"role": r, "tools": [s["function"]["name"] for s in tool_specs(r)]})
            if method == "POST" and path == "/agent/chat":
                r = self.role(b)
                out = agent_chat(b.get("messages") or [], r, float(b.get("deadline_s") or CHAT_DEADLINE_S), b.get("model"))
                audit(r, "agent.chat", ",".join(out["tools_used"]), ms=out["ms"])
                return self.send(200, out)
            if method == "POST" and path == "/web/search":
                src = Sources(); txt = web_search(b.get("q"), src, n=min(int(b.get("n") or 8), 10))
                audit(self.role(b), "web.search", b.get("q"))
                return self.send(200, {"results": src.items, "text": txt})
            if method == "POST" and path == "/web/read":
                src = Sources(); txt = read_page(b.get("url"), src, max_chars=int(b.get("max_chars") or 6000))
                audit(self.role(b), "web.read", b.get("url"))
                return self.send(200, {"text": txt, "sources": src.items})
            if method == "POST" and path == "/web/context":   # t390u: fetched page text for a message (chatq fallback path)
                t0 = time.time(); out = WP.context_for(str(b.get("text") or "")[:4000], sys.modules[__name__])
                audit(self.role(b), "web.context", out.get("kind") or "none", ms=(time.time() - t0) * 1000)
                return self.send(200, out)
            if method == "POST" and path == "/web/answer":
                t0 = time.time(); ans, srcs, tm = web_answer(str(b.get("q") or "")[:400])
                audit(self.role(b), "web.answer", b.get("q"), ms=(time.time() - t0) * 1000)
                return self.send(200, {"answer": ans, "sources": srcs, "ms": int((time.time() - t0) * 1000)})
            if method == "POST" and path == "/vision/describe":
                raw = b.get("image_b64") or ""
                if raw.startswith("data:"): raw = raw.split(",", 1)[-1]
                img = base64.b64decode(raw, validate=False)
                if not img or len(img) > 8 << 20: raise ValueError("image missing or larger than 8 MiB")
                t0 = time.time(); text, tm = VISION.describe(img, b.get("question"))
                audit(self.role(b), "vision.describe", len(img), ms=(time.time() - t0) * 1000)
                return self.send(200, {"text": text, "ms": int((time.time() - t0) * 1000), "timings": tm})
            if method == "POST" and path == "/task":
                self.need_admin(b); return self.send(200, {"id": start_task(b.get("goal"), "admin")})
            if method == "GET" and path == "/tasks":
                self.need_admin()
                fs = sorted(os.listdir(os.path.join(STATE, "tasks")), reverse=True)[:30]
                return self.send(200, {"tasks": [{k: v for k, v in (read_json(os.path.join(STATE, "tasks", f)) or {}).items() if k in ("id", "goal", "status", "t", "ms")} for f in fs]})
            if method == "GET" and path.startswith("/task/"):
                self.need_admin(); tid = path[6:]
                if not re.fullmatch(r"task-[0-9-]+-[0-9a-f]{6}", tid): raise ValueError("bad id")
                d = read_json(os.path.join(STATE, "tasks", tid + ".json"))
                return self.send(200 if d else 404, d or {"error": "not found"})
            if method == "POST" and path == "/image/generate":
                self.need_admin(b); iid, preset = SD.start(b.get("prompt"), b.get("preset"), b.get("w") or 512, b.get("h") or 512, b.get("seed") or -1)
                return self.send(200, {"id": iid, "preset": preset})
            if method == "GET" and path.startswith("/image/"):
                self.need_admin(); name = path[7:]
                m = re.fullmatch(r"(img-[0-9-]+-[0-9a-f]{6})(\.png)?", name)
                if not m: raise ValueError("bad id")
                if m.group(2):
                    fp = os.path.join(STATE, "images", m.group(1) + ".png")
                    if not os.path.isfile(fp): return self.send(404, {"error": "not ready"})
                    with open(fp, "rb") as f: return self.send(200, f.read(), "image/png")
                d = read_json(os.path.join(STATE, "images", m.group(1) + ".json"))
                return self.send(200 if d else 404, d or {"error": "not found"})
            if method == "POST" and path == "/draft":
                self.need_admin(b); return self.send(200, {"id": start_draft(b.get("repo"), b.get("path"), b.get("instruction"), b.get("model"))})
            if method == "GET" and path.startswith("/draft/"):
                self.need_admin(); did = path[7:]
                if not re.fullmatch(r"draft-[0-9-]+-[0-9a-f]{6}", did): raise ValueError("bad id")
                d = read_json(os.path.join(STATE, "drafts", did + ".json")) or {}
                d.pop("confirm_token", None)
                return self.send(200 if d else 404, d or {"error": "not found"})
            if method == "GET" and path == "/pending":
                self.need_admin(); return self.send(200, {"items": pending_list(consume=q.get("consume") == "1")})
            if method == "POST" and path.startswith("/confirm/"):
                self.need_admin(b); code, obj = pending_confirm(path[9:]); return self.send(code, obj)
            if method == "GET" and path == "/audit":
                self.need_admin()
                try:
                    with open(os.path.join(STATE, "audit.jsonl")) as f: lines = f.readlines()[-int(q.get("n") or 100):]
                except OSError: lines = []
                return self.send(200, {"items": [json.loads(l) for l in lines]})
            return self.send(404, {"error": "not found"})
        except PermissionError as e: return self.send(403, {"error": str(e)})
        except (ValueError, KeyError) as e: return self.send(400, {"error": str(e)[:300]})
        except RuntimeError as e: return self.send(503, {"error": str(e)[:300]})
        except (TimeoutError, socket.timeout, urllib.error.URLError) as e:
            return self.send(504, {"error": f"local model or upstream busy/unreachable ({e.__class__.__name__}); try again"})
        except Exception as e:
            traceback.print_exc(); return self.send(500, {"error": f"internal: {e.__class__.__name__}"})

def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    srv.daemon_threads = True
    print(f"arcis-tools on 127.0.0.1:{PORT} engine={ENGINE} searxng={SEARX} admin_key={'yes' if ADMIN_KEY else 'no'}", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
