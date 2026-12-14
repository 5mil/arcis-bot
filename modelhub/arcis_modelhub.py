#!/usr/bin/env python3
"""arcis-modelhub: on-demand local model manager for Arcis (127.0.0.1:8157, loopback only, stdlib only).

Pull GGUF models from Hugging Face (repo + file/quant, sha256-verified from the HF LFS metadata) or from any public
https URL, register them as llama@<name> instances (env file, memory drop-in, catalog.json entry, coven sudoers
start/stop lines), start/stop them with a RAM-fit check, chat-test them, and delete them (hub-pulled models only).

Callers: coven-bot (console Engine tab + Arcis Bot `/model` chat commands) and arcis-chatq (`/model` commands from
Arcis Bot / hearth chat). Every request needs the shared key from /etc/arcis-modelhub/token (root:arcis-modelhub-rpc
0640). Downloads run in a child process as the unprivileged `arcis-modelhub` user into /var/lib/arcis-modelhub/dl;
only finished, verified files are moved into /opt/llama/models. Optional Hugging Face token for gated repos:
/opt/coven/secrets/hf_token (or /etc/arcis-modelhub/hf_token), root-only; never logged or returned.

Safety: never stops a model unless the caller names it explicitly (pinned models also need force); refuses to start
a model that would leave less than HEADROOM_GB of MemAvailable and says what to stop; refuses pulls that would leave
less than DISK_RESERVE_GB free; custom URLs must be https to a public address.
"""
import fcntl, hashlib, hmac, ipaddress, json, math, os, re, secrets, shutil, signal, socket, struct, subprocess, sys
import threading, time, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

E = os.environ.get
PORT = int(E("MODELHUB_PORT", "8157"))
MODELS = E("MODELHUB_MODELS", "/opt/llama/models")
CATALOG = E("MODELHUB_CATALOG", os.path.join(MODELS, "catalog.json"))
ENVDIR = E("MODELHUB_ENVDIR", "/etc/llama")
UNITDIR = E("MODELHUB_UNITDIR", "/etc/systemd/system")
STATE = E("MODELHUB_STATE", "/var/lib/arcis-modelhub")
DL_ROOT = E("MODELHUB_DL_ROOT", os.path.join(MODELS, ".hub-dl"))   # same mount as MODELS so finished files are renamed, not copied
TOKEN_FILE = E("MODELHUB_TOKEN_FILE", "/etc/arcis-modelhub/token")
HF_TOKEN_FILES = [p for p in E("MODELHUB_HF_TOKEN_FILES", "/opt/coven/secrets/hf_token:/etc/arcis-modelhub/hf_token").split(":") if p]
SUDOERS = E("MODELHUB_SUDOERS", "/etc/sudoers.d/coven-modelhub")
MODELS_LOCK = E("MODELHUB_MODELS_LOCK", "/opt/coven/data/models.lock")   # shared with coven-bot / coven-research starts
DL_USER = E("MODELHUB_DL_USER", "arcis-modelhub")
OWNER = E("MODELHUB_OWNER", "goji")
HEADROOM_GB = float(E("MODELHUB_HEADROOM_GB", "3"))
DISK_RESERVE_GB = float(E("MODELHUB_DISK_RESERVE_GB", "50"))
PORT_LO, PORT_HI = int(E("MODELHUB_PORT_LO", "8200")), int(E("MODELHUB_PORT_HI", "8299"))
DEFAULT_CTX = int(E("MODELHUB_DEFAULT_CTX", "8192"))
THREADS = int(E("MODELHUB_THREADS", "4"))
PINNED = tuple(E("MODELHUB_PINNED", "gpt-oss-20b,qwen3-4b-instruct,qwen3-embedding-0.6b,qwen3-reranker-0.6b,bge-m3,bge-reranker-v2-m3").split(","))
BG_CPUS = E("MODELHUB_BG_CPUS", "4 5 6 7")   # background CPU lane (HT siblings; CPU 3 stays with chat). Same lane as gpt-oss-20b
IDLE_DEFAULT_MIN = float(E("MODELHUB_IDLE_MIN", "15"))   # members-flagged models stop after this many idle minutes (keep_warm models never do)
CHAT_CPUS = E("MODELHUB_CHAT_CPUS", "0 1 2 3")   # interactive lane (same as qwen3-4b-instruct, incl. reserved core 3), for lane=chat models
WAKE_BACKEND = {"gpt-oss-20b": 8181}      # wake-proxied: catalog port is the proxy, the unit listens here
SYSTEMCTL = "/usr/bin/systemctl"
VISUDO = "/usr/sbin/visudo"
UA = "arcis-modelhub/1"
HF = "https://huggingface.co"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,39}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+()\[\] /-]{0,200}\.gguf$")
SPLIT_RE = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$")
VERSION = "1.0"
try:
    import modelhub_budget as BUDGET   # stability-20261214: RSS budget, exclusive models, idle TTL, pressure unload
except Exception as _be:
    BUDGET = None; print("modelhub: budget module off:", _be, flush=True)

def now(): return time.time()
def log(*a): print("modelhub:", *a, flush=True)

# ------------------------------------------------------------------ small helpers
def read_secret(paths):
    for p in paths:
        try:
            v = open(p).read().strip()
            if v: return v
        except Exception:
            pass
    return ""

def mem_available_gb():
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable:"): return int(line.split()[1]) / 1048576
    return 0.0

def disk_free_gb(path=MODELS):
    st = os.statvfs(path); return st.f_bavail * st.f_frsize / 1e9

def http_json(url, timeout=20, token=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    if token: req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(4 << 20))

def is_public_host(host):
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except Exception:
        return False
    for i in infos:
        ip = ipaddress.ip_address(i[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    return bool(infos)

def check_url(u):
    p = urllib.parse.urlsplit(u)
    if p.scheme != "https" or not p.hostname: raise ValueError("custom URLs must be https://")
    if p.username or p.password: raise ValueError("credentials in URLs are not allowed")
    if not is_public_host(p.hostname): raise ValueError("URL host must resolve to a public address")
    return p

def clean_name(raw):
    n = re.sub(r"\.gguf$", "", str(raw or ""), flags=re.I).lower()
    n = re.sub(r"-\d{5}-of-\d{5}$", "", n)
    n = re.sub(r"[^a-z0-9._-]+", "-", n).strip("-._")
    return n[:40].rstrip("-._")

# ------------------------------------------------------------------ catalog
_CAT_LOCK = threading.Lock()
def catalog_load():
    with open(CATALOG) as f: c = json.load(f)
    return c

def catalog_models():
    try:
        c = catalog_load(); return c if isinstance(c, list) else c.get("models", [])
    except Exception:
        return []

def cat_map(): return {m["instance"]: m for m in catalog_models() if isinstance(m, dict) and m.get("instance")}

def catalog_write(mutate):
    """Locked read-modify-write; atomic rename; keeps owner/mode; keeps one rolling .hub-prev copy."""
    with _CAT_LOCK:
        fd = os.open(os.path.join(STATE, "catalog.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            c = catalog_load()
            models = c if isinstance(c, list) else c.setdefault("models", [])
            mutate(models)
            st = os.stat(CATALOG)
            shutil.copy2(CATALOG, os.path.join(STATE, "catalog.json.prev"))
            tmp = CATALOG + ".hub-tmp"
            with open(tmp, "w") as f: json.dump(c, f, indent=2); f.write("\n")
            os.chown(tmp, st.st_uid, st.st_gid); os.chmod(tmp, st.st_mode & 0o777)
            os.replace(tmp, CATALOG)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)

# ------------------------------------------------------------------ systemd / units
def unit_states(insts):
    insts = list(insts)
    if not insts: return {}
    r = subprocess.run([SYSTEMCTL, "is-active"] + [f"llama@{i}" for i in insts], capture_output=True, text=True, timeout=20)
    st = r.stdout.split("\n")
    return {i: (st[k].strip() if k < len(st) else "unknown") for k, i in enumerate(insts)}

def unit_rss_gb(inst):
    try:
        r = subprocess.run([SYSTEMCTL, "show", "-p", "MemoryCurrent", "--value", f"llama@{inst}"], capture_output=True, text=True, timeout=10)
        v = r.stdout.strip(); return round(int(v) / 2**30, 2) if v.isdigit() else None
    except Exception:
        return None

def healthy(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r: return r.status == 200
    except Exception:
        return False

def real_port(m):
    return WAKE_BACKEND.get(m["instance"], m.get("port"))

def sysctl(action, inst):
    r = subprocess.run([SYSTEMCTL, action, f"llama@{inst}"], capture_output=True, text=True, timeout=120)
    if r.returncode != 0: raise ValueError(f"could not {action} {inst}: {(r.stderr or r.stdout).strip()[:200]}")

class FileLock:
    def __enter__(self):
        self.f = None
        try:
            self.f = open(MODELS_LOCK, "a+"); fcntl.flock(self.f, fcntl.LOCK_EX)
        except Exception:
            self.f = None
        return self
    def __exit__(self, *a):
        if self.f:
            fcntl.flock(self.f, fcntl.LOCK_UN); self.f.close()

def used_ports():
    ports = {m.get("port") for m in catalog_models()} | set(WAKE_BACKEND.values())
    for fn in os.listdir(ENVDIR):
        if fn.endswith(".env"):
            try:
                for line in open(os.path.join(ENVDIR, fn)):
                    if line.startswith("PORT="): ports.add(int(line.split("=", 1)[1].strip()))
            except Exception:
                pass
    try:
        out = subprocess.run(["ss", "-Hltn"], capture_output=True, text=True, timeout=10).stdout
        for l in out.splitlines():
            m = re.search(r":(\d+)\s", l.split()[3] + " ") if len(l.split()) > 3 else None
            if m: ports.add(int(m.group(1)))
    except Exception:
        pass
    return ports

def free_port():
    used = used_ports()
    for p in range(PORT_LO, PORT_HI + 1):
        if p not in used: return p
    raise ValueError("no free model port in %d-%d" % (PORT_LO, PORT_HI))

def write_sudoers():
    """coven-bot starts/stops llama@ units through sudo with an explicit per-instance allowlist; add hub models."""
    hub = sorted(i for i, m in cat_map().items() if m.get("hub") and NAME_RE.match(i))
    lines = ["# managed by arcis-modelhub: start/stop lines for hub-pulled models (regenerated on every register/delete)",
             "Defaults:coven !requiretty, env_reset"]
    lines += [f"coven ALL=(root) NOPASSWD: {SYSTEMCTL} start llama@{i}, {SYSTEMCTL} stop llama@{i}" for i in hub]
    tmp = SUDOERS + ".tmp"
    with open(tmp, "w") as f: f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o440)
    r = subprocess.run([VISUDO, "-cf", tmp], capture_output=True, text=True)
    if r.returncode != 0:
        os.unlink(tmp); raise ValueError("sudoers check failed: " + (r.stderr or r.stdout).strip()[:200])
    os.replace(tmp, SUDOERS)

# ------------------------------------------------------------------ GGUF metadata
GG_TYPES = {0: "B", 1: "b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "?", 10: "<Q", 11: "<q", 12: "<d"}
def gguf_meta(path, want_prefixes=("general.", "tokenizer.chat_template")):
    """Read GGUF header KV metadata (skips big arrays). Returns dict or raises ValueError if not GGUF."""
    out = {}
    with open(path, "rb") as f:
        if f.read(4) != b"GGUF": raise ValueError("not a GGUF file (bad magic)")
        ver = struct.unpack("<I", f.read(4))[0]
        if ver < 2: raise ValueError("GGUF v1 is not supported")
        _nt, nkv = struct.unpack("<QQ", f.read(16))
        def rstr():
            n = struct.unpack("<Q", f.read(8))[0]
            if n > 1 << 24: raise ValueError("bad GGUF string")
            return f.read(n).decode("utf-8", "replace")
        def rval(t):
            if t == 8: return rstr()
            if t == 9:
                at, n = struct.unpack("<IQ", f.read(12))
                if at == 8:
                    for _ in range(n): rstr()
                    return None
                fmt = GG_TYPES.get(at)
                if not fmt: raise ValueError("bad GGUF array type")
                sz = struct.calcsize(fmt); f.seek(sz * n, 1)
                return None
            fmt = GG_TYPES.get(t)
            if not fmt: raise ValueError(f"bad GGUF type {t}")
            return struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
        for _ in range(min(nkv, 100000)):
            k = rstr(); t = struct.unpack("<I", f.read(4))[0]; v = rval(t)
            if v is not None and (len(str(v)) < 300 or k == "tokenizer.chat_template"):
                out[k] = v if k != "tokenizer.chat_template" else True
    return out

def model_shape(meta):
    arch = meta.get("general.architecture") or ""
    g = lambda k, d=None: meta.get(f"{arch}.{k}", d)
    n_layer = int(g("block_count", 0) or 0)
    n_head = int(g("attention.head_count", 0) or 0)
    n_kv = int(g("attention.head_count_kv", n_head) or n_head or 0)
    n_embd = int(g("embedding_length", 0) or 0)
    hd = n_embd // n_head if n_head else 0
    kl = int(g("attention.key_length", hd) or hd); vl = int(g("attention.value_length", hd) or hd)
    kv_per_tok = n_layer * n_kv * (kl + vl) * 2            # f16 K+V bytes per token
    kind = "embed" if (g("pooling_type") is not None or arch in ("bert", "nomic-bert", "jina-bert-v2")) else "llm"
    return {"arch": arch, "train_ctx": int(g("context_length", 0) or 0), "n_layer": n_layer, "kv_bytes_per_tok": kv_per_tok,
            "kind": kind, "name": meta.get("general.name"), "chat_template": bool(meta.get("tokenizer.chat_template"))}

def estimate(size_gb, shape, ctx):
    kv = shape["kv_bytes_per_tok"] * ctx / 2**30 if shape.get("kv_bytes_per_tok") else size_gb * 0.1
    peak = size_gb * 1.02 + kv + 0.4 + min(1.5, 0.08 * size_gb + 0.15)
    return round(peak, 2), round(kv, 2)

def pick_ctx(size_gb, shape, want=None):
    tc = shape.get("train_ctx") or DEFAULT_CTX
    ctx = int(want) if want else min(DEFAULT_CTX, tc)
    ctx = max(512, min(ctx, tc if tc else ctx, 131072))
    # keep the KV cache from dwarfing the weights on this 31 GiB box
    while ctx > 2048 and estimate(size_gb, shape, ctx)[1] > max(2.0, size_gb):
        ctx //= 2
    return ctx

# ------------------------------------------------------------------ Hugging Face
def hf_token(): return read_secret(HF_TOKEN_FILES)

def hf_search(q, limit=20):
    q = str(q or "").strip()[:100]
    if not q: raise ValueError("search text required")
    url = f"{HF}/api/models?" + urllib.parse.urlencode({"search": q, "filter": "gguf", "sort": "downloads", "direction": "-1", "limit": int(limit)})
    rows = http_json(url, token=hf_token() or None)
    return [{"repo": m.get("id"), "downloads": m.get("downloads"), "likes": m.get("likes"), "gated": m.get("gated") or False,
             "updated": m.get("lastModified")} for m in rows if isinstance(m, dict)]

def hf_files(repo):
    if not REPO_RE.match(repo or ""): raise ValueError("repo must look like owner/name")
    tok = hf_token()
    try:
        d = http_json(f"{HF}/api/models/{repo}?blobs=true", token=tok or None)
    except urllib.error.HTTPError as e:
        raise ValueError(f"Hugging Face: {repo} -> HTTP {e.code}" + (" (gated/private: add a token at /opt/coven/secrets/hf_token)" if e.code in (401, 403) else ""))
    groups = {}
    for s in d.get("siblings") or []:
        fn = s.get("rfilename") or ""
        if not fn.endswith(".gguf"): continue
        lfs = s.get("lfs") or {}
        ent = {"file": fn, "size": s.get("size") or lfs.get("size"), "sha256": lfs.get("sha256")}
        m = SPLIT_RE.match(fn)
        key = m.group(1) + ".gguf" if m else fn
        groups.setdefault(key, []).append(ent)
    out = []
    for key, parts in sorted(groups.items()):
        parts.sort(key=lambda x: x["file"])
        size = sum(p["size"] or 0 for p in parts)
        base = os.path.basename(key)
        quant = None
        qm = re.search(r"(?i)[-_.]((?:UD-)?(?:IQ\d_[A-Z0-9_]+|Q\d(?:_[A-Z0-9]+)*|BF16|F16|F32|MXFP4))(?:\.gguf)?$", base)
        if qm: quant = qm.group(1)
        mm = "mmproj" in base.lower()
        out.append({"file": parts[0]["file"], "label": key, "parts": parts, "split": len(parts) > 1, "size": size,
                    "size_gb": round(size / 1e9, 2), "quant": quant, "mmproj": mm})
    card = d.get("cardData") or {}
    return {"repo": d.get("id") or repo, "gated": d.get("gated") or False, "private": d.get("private") or False,
            "license": card.get("license"), "files": out, "has_token": bool(tok)}

def resolve_spec(spec):
    """'owner/repo', 'owner/repo:file.gguf', 'owner/repo:Q4_K_M', hf.co/.../resolve/main/x.gguf, or https URL."""
    s = str(spec or "").strip()
    m = re.match(r"^https://(?:www\.)?(?:huggingface\.co|hf\.co)/([^/]+/[^/]+)/(?:resolve|blob)/([^/]+)/(.+\.gguf)(?:\?.*)?$", s)
    if m: return {"source": "hf", "repo": m.group(1), "file": urllib.parse.unquote(m.group(3)), "rev": m.group(2)}
    if s.startswith("https://"): return {"source": "url", "url": s}
    if s.startswith("http://"): raise ValueError("custom URLs must be https://")
    repo, _, sel = s.partition(":")
    if not REPO_RE.match(repo): raise ValueError("give a Hugging Face repo (owner/name[:file-or-quant]) or an https URL")
    return {"source": "hf", "repo": repo, "select": sel.strip()}

def choose_file(info, sel):
    files = [f for f in info["files"] if not f["mmproj"]]
    if not files: raise ValueError(f"{info['repo']} has no GGUF model files")
    if sel:
        exact = [f for f in info["files"] if f["file"] == sel or f["label"] == sel or os.path.basename(f["label"]) == sel]
        if exact: return exact[0]
        q = sel.lower()
        hits = [f for f in files if f["quant"] and f["quant"].lower() == q] or [f for f in files if q in f["label"].lower()]
        if not hits: raise ValueError(f"no file matching '{sel}' in {info['repo']}; quants: " + ", ".join(sorted({f['quant'] or f['label'] for f in files}))[:400])
        return min(hits, key=lambda f: f["size"] or 0)
    for pref in ("Q4_K_M", "Q4_K_S", "IQ4_XS", "Q4_0", "Q5_K_M", "Q8_0"):
        hits = [f for f in files if (f["quant"] or "").upper().endswith(pref)]
        if hits: return min(hits, key=lambda f: f["size"] or 0)
    return min(files, key=lambda f: f["size"] or 0)

# ------------------------------------------------------------------ jobs
JOBS = {}            # id -> job dict (persisted in STATE/jobs.json)
JLOCK = threading.Lock()
QUEUE = []
QWAKE = threading.Event()
CUR = {"proc": None, "job": None}

def jobs_save():
    with JLOCK:
        keep = sorted(JOBS.values(), key=lambda j: j["created"])[-50:]
        tmp = os.path.join(STATE, "jobs.json.tmp")
        with open(tmp, "w") as f: json.dump(keep, f)
        os.replace(tmp, os.path.join(STATE, "jobs.json"))

def jobs_load():
    try:
        for j in json.load(open(os.path.join(STATE, "jobs.json"))):
            if j.get("status") in ("queued", "downloading", "verifying", "registering"):
                j["status"] = "error"; j["error"] = "interrupted by a modelhub restart; pull again to resume the download"
            JOBS[j["id"]] = j
    except Exception:
        pass

def job_public(j):
    d = {k: v for k, v in j.items() if k not in ("files_plan",)}
    p = read_progress(j)
    if p: d["progress"] = p
    return d

def read_progress(j):
    try: return json.load(open(os.path.join(j["dl_dir"], "progress.json")))
    except Exception: return None

def plan_pull(b):
    spec = b.get("spec")
    if spec: src = resolve_spec(spec)
    elif b.get("source") == "url" or b.get("url"): src = {"source": "url", "url": str(b.get("url") or "")}
    else: src = {"source": "hf", "repo": str(b.get("repo") or ""), "select": str(b.get("file") or b.get("quant") or ""), "rev": b.get("rev")}
    plan = {"source": src["source"], "license": None, "gated": False}
    if src["source"] == "hf":
        info = hf_files(src["repo"])
        f = choose_file(info, src.get("file") or src.get("select"))
        rev = src.get("rev") or "main"
        if not re.match(r"^[A-Za-z0-9._-]{1,64}$", rev): raise ValueError("bad revision")
        plan.update(repo=info["repo"], license=info.get("license"), gated=info.get("gated"), quant=f["quant"],
                    source_url=f"{HF}/{info['repo']}", files=[{"url": f"{HF}/{info['repo']}/resolve/{rev}/" + urllib.parse.quote(p["file"]),
                    "name": os.path.basename(p["file"]), "size": p["size"], "sha256": p["sha256"], "hf": True} for p in f["parts"]])
        if info.get("gated") and not info.get("has_token"):
            raise ValueError(f"{info['repo']} is gated: accept its license on huggingface.co, then put a read token in /opt/coven/secrets/hf_token (root-only)")
        default_name = clean_name(os.path.basename(f["label"]))
    else:
        url = src["url"]; p = check_url(url)
        fname = os.path.basename(urllib.parse.unquote(p.path)) or "model.gguf"
        if not fname.lower().endswith(".gguf"): raise ValueError("custom URL must point at a .gguf file")
        size = None
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r: size = int(r.headers.get("Content-Length") or 0) or None
        except Exception:
            pass
        sha = str(b.get("sha256") or "").lower() or None
        if sha and not re.fullmatch(r"[0-9a-f]{64}", sha): raise ValueError("sha256 must be 64 hex characters")
        plan.update(repo=None, quant=None, source_url=url, files=[{"url": url, "name": fname, "size": size, "sha256": sha, "hf": False}])
        default_name = clean_name(fname)
    for fl in plan["files"]:
        if not FILE_RE.match(fl["name"]) or "/" in fl["name"]: raise ValueError(f"unsafe file name: {fl['name']}")
    name = clean_name(b.get("name")) if b.get("name") else default_name
    if not NAME_RE.match(name or ""): raise ValueError("name must be 2-40 chars of a-z 0-9 . _ -")
    total = sum(f["size"] or 0 for f in plan["files"])
    plan.update(name=name, size=total, size_gb=round(total / 1e9, 2))
    return plan

def precheck(plan):
    name = plan["name"]
    if name in cat_map() or os.path.exists(os.path.join(ENVDIR, name + ".env")):
        raise ValueError(f"a model named {name} already exists; pick another name (name=...)")
    for fl in plan["files"]:
        if os.path.exists(os.path.join(MODELS, fl["name"])):
            raise ValueError(f"{fl['name']} is already in {MODELS}")
    with JLOCK:
        for j in JOBS.values():
            if j["status"] in ("queued", "downloading", "verifying", "registering") and j["name"] == name:
                raise ValueError(f"{name} is already being pulled (job {j['id']})")
    free = disk_free_gb()
    need = (plan["size"] or 0) / 1e9
    if free - need < DISK_RESERVE_GB:
        raise ValueError(f"not enough disk: {free:.0f} GB free, model {need:.1f} GB, keeping {DISK_RESERVE_GB:.0f} GB reserve")
    return {"disk_free_gb": round(free, 1)}

def fit_report(size_gb, peak_gb, exclude=(), name=None):
    avail = mem_available_gb()
    running = running_models(exclude)
    ok = avail - peak_gb >= HEADROOM_GB
    bud = None
    if BUDGET is not None and name:          # stability-20261214: also inside the llama RAM budget
        try: bud = BUDGET.check(name, peak_gb, exclude)
        except Exception as e: log("budget check", e.__class__.__name__, str(e)[:200])
        if bud and not bud["fits"]: ok = False
    out = {"mem_available_gb": round(avail, 1), "need_gb": peak_gb, "headroom_gb": HEADROOM_GB, "fits": ok, "running": running}
    if bud: out["budget"] = {k: bud[k] for k in ("fits", "committed_gb", "need_gb", "budget_gb", "over_gb")}
    if not ok:
        short = max(peak_gb + HEADROOM_GB - avail, (bud or {}).get("over_gb") or 0)
        cand = [r for r in running if not r["pinned"]]
        cand.sort(key=lambda r: -(r["rss_gb"] or r["peak_gb"] or 0))
        sug, freed = [], 0.0
        for r in cand:
            if freed >= short: break
            sug.append(r["instance"]); freed += r["rss_gb"] or r["peak_gb"] or 0
        out["short_gb"] = round(short, 1)
        out["suggest_stop"] = sug if freed >= short else []
        out["advice"] = (f"needs {short:.1f} GB more free RAM; stop " + ", ".join(sug) + " (pass stop=[...] to do it)") if sug and freed >= short else \
                        (f"needs {short:.1f} GB more free RAM; stopping every non-pinned model frees only ~{freed:.1f} GB. Running pinned models "
                         f"(other services use them): {', '.join(r['instance'] for r in running if r['pinned']) or 'none'}; stop one explicitly with stop=<name> plus force if you accept that")
    return out

def running_models(exclude=()):
    cat = cat_map(); st = unit_states(cat)
    out = []
    for i, s in st.items():
        if s in ("active", "activating") and i not in exclude:
            m = cat[i]
            out.append({"instance": i, "state": s, "pinned": i in PINNED, "peak_gb": m.get("peak_rss_gb"), "rss_gb": unit_rss_gb(i), "hub": bool(m.get("hub"))})
    return out

def new_job(plan, by):
    jid = time.strftime("pull-%Y%m%d-%H%M%S-") + secrets.token_hex(3)
    key = hashlib.sha256(("|".join(f["url"] for f in plan["files"])).encode()).hexdigest()[:16]
    j = {"id": jid, "created": now(), "by": by, "status": "queued", "name": plan["name"], "source": plan["source"],
         "repo": plan.get("repo"), "source_url": plan["source_url"], "license": plan.get("license"), "quant": plan.get("quant"),
         "size": plan["size"], "size_gb": plan["size_gb"], "files_plan": plan["files"], "files": [f["name"] for f in plan["files"]],
         "dl_dir": os.path.join(DL_ROOT, key), "ctx": plan.get("ctx"), "kind": plan.get("kind"), "error": None}
    with JLOCK: JOBS[jid] = j; QUEUE.append(jid)
    jobs_save(); QWAKE.set()
    return j

def set_job(j, **kw):
    with JLOCK: j.update(kw)
    jobs_save()

def worker_loop():
    while True:
        QWAKE.wait(5); QWAKE.clear()
        while True:
            with JLOCK:
                jid = QUEUE.pop(0) if QUEUE else None
            if not jid: break
            j = JOBS.get(jid)
            if not j or j["status"] != "queued": continue
            try:
                run_job(j)
            except Exception as e:
                log("job", jid, "failed:", e.__class__.__name__, str(e)[:300])
                set_job(j, status="error", error=str(e)[:400], finished=now())
            finally:
                CUR.update(proc=None, job=None)

def run_job(j):
    os.makedirs(j["dl_dir"], exist_ok=True)
    pw = __import__("pwd").getpwnam(DL_USER)
    os.chown(j["dl_dir"], pw.pw_uid, pw.pw_gid); os.chmod(j["dl_dir"], 0o750)
    spec = {"files": j["files_plan"], "dir": j["dl_dir"]}
    tok = hf_token() if any(f["hf"] for f in j["files_plan"]) else ""
    set_job(j, status="downloading", started=now())
    p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--fetch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd=j["dl_dir"],
                         env={"PATH": "/usr/bin:/bin", "HOME": j["dl_dir"], "LANG": "C.UTF-8"}, start_new_session=True)
    CUR.update(proc=p, job=j["id"])
    out, err = p.communicate(json.dumps({"spec": spec, "hf_token": tok}).encode())
    tok = ""
    if j.get("cancel"):
        set_job(j, status="cancelled", finished=now(), error="cancelled (partial download kept; pull again to resume)"); return
    if p.returncode != 0:
        msg = (err.decode("utf-8", "replace").strip().splitlines() or ["download failed"])[-1]
        raise ValueError(msg[:400])
    res = json.loads(out.decode() or "{}")
    set_job(j, status="registering", sha256=res.get("sha256"))
    register(j, res)
    shutil.rmtree(j["dl_dir"], ignore_errors=True)   # only progress.json is left after the rename

def register(j, res):
    name = j["name"]
    if name in cat_map(): raise ValueError(f"{name} appeared in the catalog meanwhile; not overwriting")
    src_files = [os.path.join(j["dl_dir"], f) for f in j["files"]]
    for s in src_files:
        if not os.path.isfile(s): raise ValueError(f"downloaded file missing: {s}")
    meta = gguf_meta(src_files[0]); shape = model_shape(meta)
    pw = __import__("pwd").getpwnam(OWNER)
    dests = []
    for s in src_files:
        d = os.path.join(MODELS, os.path.basename(s))
        if os.path.exists(d): raise ValueError(f"{d} already exists")
        os.chown(s, pw.pw_uid, pw.pw_gid); os.chmod(s, 0o664)
        os.replace(s, d); dests.append(d)
    size_gb = round(sum(os.path.getsize(d) for d in dests) / 1e9, 2)
    kind = j.get("kind") if j.get("kind") in ("llm", "embed") else shape["kind"]
    ctx = pick_ctx(size_gb, shape, j.get("ctx"))
    peak, kv = estimate(size_gb, shape, ctx)
    port = free_port()
    mem_max = int(math.ceil(peak * 1.3 + 1))
    extra = "--jinja -lm none -np 1 -cram 256" if kind == "llm" else "--embeddings -lm none -np 1"
    if kind == "llm" and not shape["chat_template"]: extra = "-lm none -np 1 -cram 256"
    envp = os.path.join(ENVDIR, name + ".env")
    with open(envp + ".tmp", "w") as f:
        f.write(f"# {name}: pulled by arcis-modelhub {time.strftime('%Y-%m-%d %H:%M %Z')} from {j['source_url']} (license {j.get('license') or 'unknown'})\n"
                f"MODEL={os.path.basename(dests[0])}\nPORT={port}\nCTX={ctx}\nTHREADS={THREADS}\nEXTRA={extra}\n")
    os.chmod(envp + ".tmp", 0o644); os.replace(envp + ".tmp", envp)
    dd = os.path.join(UNITDIR, f"llama@{name}.service.d"); os.makedirs(dd, exist_ok=True)
    with open(os.path.join(dd, "memory.conf"), "w") as f: f.write(f"[Service]\nMemoryMax={mem_max}G\n")
    with open(os.path.join(dd, "cpu.conf"), "w") as f: f.write(f"[Service]\n# arcis-modelhub: background lane, same as the other on-demand models (CPU 3 is reserved for chat)\nNice=5\nCPUWeight=100\nCPUAffinity={BG_CPUS}\n")
    entry = {"instance": name, "file": os.path.basename(dests[0]), "files": [os.path.basename(d) for d in dests],
             "source": j["source_url"], "license": j.get("license") or "unknown", "quant": j.get("quant"), "size_gb": size_gb,
             "kind": kind, "role": f"hub-pulled {time.strftime('%Y-%m-%d')} ({shape.get('arch') or 'gguf'})", "port": port, "ctx": ctx,
             "memory_max_gb": mem_max, "verified": False, "pp512_tps": None, "tg128_tps": None, "chat_prompt_tps": None,
             "chat_gen_tps": None, "peak_rss_gb": peak, "load_s": None, "embed_dim": None,
             "note": "pulled on demand by arcis-modelhub; peak RAM is an estimate until measured", "hub": True, "admin_only": True,
             "hub_pulled_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "hub_by": j.get("by"), "sha256": res.get("sha256"),
             "arch": shape.get("arch"), "train_ctx": shape.get("train_ctx"), "kv_gb": kv}
    catalog_write(lambda models: models.append(entry))
    write_sudoers()
    subprocess.run([SYSTEMCTL, "daemon-reload"], timeout=60)
    set_job(j, status="done", finished=now(), instance=name, port=port, ctx=ctx, peak_gb=peak, error=None)
    log("registered", name, "port", port, "ctx", ctx, "peak", peak)

# ------------------------------------------------------------------ fetch child (runs as DL_USER)
class _StripAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            if urllib.parse.urlsplit(newurl).scheme != "https": raise urllib.error.HTTPError(newurl, code, "refusing non-https redirect", headers, fp)
            if urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
                new.remove_header("Authorization")
        return new

def fetch_main():
    inp = json.loads(sys.stdin.read() or "{}"); spec = inp["spec"]; tok = inp.get("hf_token") or ""
    opener = urllib.request.build_opener(_StripAuthOnRedirect)
    d = spec["dir"]; prog = os.path.join(d, "progress.json")
    files = spec["files"]; total = sum(f["size"] or 0 for f in files) or None
    done_before = 0; shas = []
    state = {"t0": time.time(), "last": 0}
    def write_prog(done, cur, phase, speed=None):
        t = time.time()
        if phase == "downloading" and t - state["last"] < 1: return
        state["last"] = t
        tmp = prog + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"phase": phase, "file": cur, "done": done, "total": total,
                       "pct": round(100 * done / total, 1) if total else None, "bps": speed, "t": t}, f)
        os.replace(tmp, prog)
    for fl in files:
        final = os.path.join(d, fl["name"]); part = final + ".part"
        h = hashlib.sha256()
        if os.path.exists(final):
            have = os.path.getsize(final)
            with open(final, "rb") as f:
                for b in iter(lambda: f.read(8 << 20), b""): h.update(b)
            if (not fl["size"] or have == fl["size"]) and (not fl["sha256"] or h.hexdigest() == fl["sha256"]):
                done_before += have; shas.append(h.hexdigest()); continue
            os.unlink(final); h = hashlib.sha256()
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if fl["size"] and have > fl["size"]: os.unlink(part); have = 0
        if have:
            write_prog(done_before + have, fl["name"], "rehashing partial")
            with open(part, "rb") as f:
                for b in iter(lambda: f.read(8 << 20), b""): h.update(b)
        for attempt in range(6):
            try:
                req = urllib.request.Request(fl["url"], headers={"User-Agent": UA})
                if tok and fl.get("hf"): req.add_header("Authorization", "Bearer " + tok)
                if have: req.add_header("Range", f"bytes={have}-")
                with opener.open(req, timeout=60) as r:
                    if have and r.status != 206:
                        have = 0; h = hashlib.sha256(); mode = "wb"
                    else:
                        mode = "ab" if have else "wb"
                    if not fl["size"]:
                        cl = r.headers.get("Content-Length")
                        if cl: fl["size"] = have + int(cl); total = total or fl["size"]
                    first = r.read(4) if have == 0 else b""
                    if have == 0 and first != b"GGUF": raise SystemExit("not a GGUF file (bad magic) at " + urllib.parse.urlsplit(fl["url"]).hostname)
                    t_s, b_s = time.time(), have
                    with open(part, mode) as out:
                        if first: out.write(first); h.update(first); have += len(first)
                        while True:
                            b = r.read(1 << 20)
                            if not b: break
                            out.write(b); h.update(b); have += len(b)
                            el = time.time() - t_s
                            write_prog(done_before + have, fl["name"], "downloading", int((have - b_s) / el) if el > 0 else None)
                break
            except SystemExit:
                raise
            except urllib.error.HTTPError as e:
                if e.code in (401, 403): raise SystemExit(f"HTTP {e.code}: access denied (gated/private? put a token in /opt/coven/secrets/hf_token)")
                if e.code == 416 and fl["size"] and have == fl["size"]: break
                if e.code == 404: raise SystemExit("HTTP 404: file not found")
                if attempt == 5: raise SystemExit(f"HTTP {e.code} after retries")
                time.sleep(3 * (attempt + 1))
            except Exception as e:
                if attempt == 5: raise SystemExit(f"download failed: {e.__class__.__name__}: {str(e)[:200]}")
                time.sleep(3 * (attempt + 1))
            if os.path.exists(part): have = os.path.getsize(part)
        if fl["size"] and have != fl["size"]: raise SystemExit(f"size mismatch for {fl['name']}: got {have}, expected {fl['size']}")
        write_prog(done_before + have, fl["name"], "verifying")
        dig = h.hexdigest()
        if fl["sha256"] and dig != fl["sha256"]:
            os.unlink(part); raise SystemExit(f"sha256 mismatch for {fl['name']} (partial deleted)")
        os.replace(part, final); shas.append(dig); done_before += have
    write_prog(done_before, None, "downloaded")
    sys.stdout.write(json.dumps({"sha256": shas[0] if len(shas) == 1 else shas, "bytes": done_before}))

# ------------------------------------------------------------------ actions
_START_LOCK = threading.Lock()
LAST_USE = {}        # instance -> last use (chatq/coven-bot touch it; also refreshed while a slot is processing)
HELD = set()         # keep_warm models an admin stopped on purpose (the keep-warm watchdog leaves them alone)
def models_view(members_only=False):
    cat = catalog_models(); st = unit_states([m["instance"] for m in cat]); avail = mem_available_gb()
    out = []
    for m in cat:
        i = m["instance"]; s = st.get(i, "unknown"); peak = m.get("peak_rss_gb") or 0
        out.append({"instance": i, "kind": m.get("kind"), "file": m.get("file"), "size_gb": m.get("size_gb"), "quant": m.get("quant"),
                    "port": m.get("port"), "ctx": m.get("ctx"), "peak_rss_gb": m.get("peak_rss_gb"), "state": s,
                    "running": s in ("active", "activating"), "healthy": healthy(real_port(m)) if s == "active" else False,
                    "pinned": i in PINNED, "hub": bool(m.get("hub")), "source": m.get("source"), "license": m.get("license"),
                    "fits_now": s in ("active", "activating") or (avail - peak >= HEADROOM_GB), "role": m.get("role"),
                    "admin_only": bool(m.get("admin_only")), "alias": m.get("alias"), "gen_tps": m.get("chat_gen_tps"), "load_s": m.get("load_s"),
                    "members": bool(m.get("members")), "keep_warm": bool(m.get("keep_warm")), "discord_default": bool(m.get("discord_default")), "discord_fallback": bool(m.get("discord_fallback")),
                    "idle_stop_min": (m.get("idle_stop_min") or IDLE_DEFAULT_MIN) if (m.get("members") and not m.get("keep_warm")) else None,
                    "lane": m.get("lane") or "bg", "train_ctx": m.get("train_ctx")})
    if members_only:
        keep = ("instance", "kind", "state", "running", "healthy", "size_gb", "quant", "ctx", "gen_tps", "load_s", "license", "alias", "fits_now",
                "keep_warm", "discord_default", "discord_fallback", "idle_stop_min", "peak_rss_gb")
        out = [{k: m[k] for k in keep} for m in out if m["members"] and m["kind"] == "llm"]
    return {"models": out, "mem_available_gb": round(avail, 1), "headroom_gb": HEADROOM_GB, "disk_free_gb": round(disk_free_gb(), 1),
            "hf_token": bool(hf_token()), "hf_token_path": HF_TOKEN_FILES[0], "pinned": list(PINNED)}

def do_start(b, by):
    name = str(b.get("name") or ""); cat = cat_map(); m = cat.get(name)
    if not m: raise ValueError(f"not in the catalog: {name}")
    stop = [str(x) for x in (b.get("stop") or [])]
    for s in stop:
        if s not in cat: raise ValueError(f"cannot stop unknown model {s}")
        if s in PINNED and not b.get("force"): raise ValueError(f"{s} is pinned (other services depend on it); pass force=true to stop it anyway")
    if not _START_LOCK.acquire(timeout=5): raise ValueError("another start is in progress; try again shortly")
    try:
        with FileLock():
            st = unit_states([name])[name]
            if st in ("active", "activating"):
                return {"status": "already running", "name": name, "port": m.get("port"), "healthy": healthy(real_port(m))}
            stopped = []
            for s in stop:
                if unit_states([s])[s] in ("active", "activating"):
                    sysctl("stop", s); stopped.append(s); log("stopped", s, "for", name, "by", by)
            if stopped: time.sleep(2)
            peak = float(m.get("peak_rss_gb") or m.get("size_gb") or 0)
            fit = fit_report(m.get("size_gb") or 0, peak, name=name)
            if not fit["fits"]:
                return {"status": "refused", "name": name, "fit": fit, "stopped": stopped,
                        "error": f"{name} needs ~{peak} GB but only {fit['mem_available_gb']} GB is available (keeping {HEADROOM_GB} GB free). " + fit.get("advice", "")}
            sysctl("start", name); log("started", name, "by", by); HELD.discard(name); LAST_USE[name] = now()
    finally:
        _START_LOCK.release()
    wait = max(0, min(int(b.get("wait") or 0), 50)); t0 = now(); ok = False
    while now() - t0 < wait:
        if healthy(real_port(m)): ok = True; break
        time.sleep(1)
    return {"status": "started", "name": name, "port": m.get("port"), "healthy": ok or healthy(real_port(m)), "stopped": stopped,
            "note": None if ok else "loading; check status in a few seconds"}

def do_stop(b, by):
    name = str(b.get("name") or ""); m = cat_map().get(name)
    if not m: raise ValueError(f"not in the catalog: {name}")
    if name in PINNED and not b.get("force"): raise ValueError(f"{name} is pinned (other services depend on it); pass force=true to stop it anyway")
    sysctl("stop", name); log("stopped", name, "by", by)
    if m.get("keep_warm"): HELD.add(name)      # an explicit stop of a keep-warm model is respected until it is started again
    return {"status": "stopped", "name": name}

def do_delete(b, by):
    name = str(b.get("name") or ""); m = cat_map().get(name)
    if not m: raise ValueError(f"not in the catalog: {name}")
    if not m.get("hub"): raise ValueError(f"{name} was not pulled by the model manager; delete refused (only hub-pulled models can be deleted here)")
    if not b.get("confirm"): raise ValueError(f"confirm required: deletes {name}'s file(s), env, unit drop-in and catalog entry")
    if unit_states([name])[name] in ("active", "activating"): sysctl("stop", name)
    files = m.get("files") or [m.get("file")]
    for fn in files:
        if fn and "/" not in fn:
            p = os.path.join(MODELS, fn)
            if os.path.isfile(p): os.unlink(p)
    for p in (os.path.join(ENVDIR, name + ".env"),):
        if os.path.exists(p): os.unlink(p)
    dd = os.path.join(UNITDIR, f"llama@{name}.service.d")
    if os.path.isdir(dd): shutil.rmtree(dd)
    catalog_write(lambda models: models.__setitem__(slice(None), [x for x in models if x.get("instance") != name]))
    write_sudoers(); subprocess.run([SYSTEMCTL, "daemon-reload"], timeout=60)
    log("deleted", name, "by", by)
    return {"status": "deleted", "name": name, "files": files}

EDIT_FIELDS = {"peak_rss_gb": float, "memory_max_gb": int, "ctx": int, "verified": bool, "note": str, "role": str, "admin_only": bool,
               "alias": str, "members": bool, "keep_warm": bool, "discord_default": bool, "discord_fallback": bool, "idle_stop_min": float, "lane": str, "load_s": float, "chat_gen_tps": float, "chat_prompt_tps": float, "pp512_tps": float, "tg128_tps": float, "license": str}
def do_edit(b, by):
    """Change catalog metadata of a hub-pulled model (and keep env CTX / memory drop-in in step). Stopped models only for ctx/memory."""
    name = str(b.get("name") or ""); m = cat_map().get(name)
    if not m: raise ValueError(f"not in the catalog: {name}")
    if not m.get("hub"): raise ValueError(f"{name} was not pulled by the model manager; edit refused")
    upd = {}
    for k, t in EDIT_FIELDS.items():
        if k in b:
            v = b[k]
            if t is bool: v = bool(v)
            elif t is str: v = str(v)[:300]
            else: v = t(v)
            upd[k] = v
    if "lane" in upd and upd["lane"] not in ("bg", "chat"): raise ValueError("lane must be bg or chat")
    if "idle_stop_min" in upd and not (1 <= upd["idle_stop_min"] <= 1440): raise ValueError("idle_stop_min must be 1-1440")
    if upd.get("members") and m.get("kind") != "llm": raise ValueError("only chat (llm) models can be opened to members")
    if upd.get("discord_default"):
        if m.get("kind") != "llm": raise ValueError("only a chat (llm) model can be the Discord default")
        upd["members"] = True; upd["keep_warm"] = True     # the Discord default is member-visible and never idle-stopped
    if upd.get("discord_fallback"):
        if m.get("kind") != "llm": raise ValueError("only a chat (llm) model can be the Discord fallback")
        upd["members"] = True
    if upd.get("members") and "admin_only" not in upd: upd["admin_only"] = False
    if upd.get("admin_only"): upd["members"] = False; upd["discord_default"] = False; upd["discord_fallback"] = False
    if upd.get("members") is False: upd["discord_default"] = False; upd["discord_fallback"] = False
    if "alias" in upd and upd["alias"] and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,39}", upd["alias"]): raise ValueError("bad alias")
    if ("ctx" in upd or "memory_max_gb" in upd) and unit_states([name])[name] in ("active", "activating"): raise ValueError(f"stop {name} before changing ctx/memory")
    if "ctx" in upd and not (512 <= upd["ctx"] <= 131072): raise ValueError("ctx must be 512-131072")
    if "ctx" in upd:
        p = os.path.join(ENVDIR, name + ".env"); txt = open(p).read()
        txt = re.sub(r"(?m)^CTX=.*$", f"CTX={upd['ctx']}", txt); open(p, "w").write(txt)
    if "memory_max_gb" in upd:
        with open(os.path.join(UNITDIR, f"llama@{name}.service.d", "memory.conf"), "w") as f: f.write(f"[Service]\nMemoryMax={upd['memory_max_gb']}G\n")
    if "lane" in upd:
        cpus, nice, w = (CHAT_CPUS, 0, 400) if upd["lane"] == "chat" else (BG_CPUS, 5, 100)
        extra = "AllowedCPUs=0-7\nOOMScoreAdjust=-300\nMemoryLow=3G\n" if upd["lane"] == "chat" else ""   # chat lane may use the reserved core 3 (the system slice excludes it), like qwen3-4b-instruct
        with open(os.path.join(UNITDIR, f"llama@{name}.service.d", "cpu.conf"), "w") as f:
            f.write(f"[Service]\n# arcis-modelhub lane={upd['lane']}\nNice={nice}\nCPUWeight={w}\nCPUAffinity={cpus}\n{extra}")
    def mut(models):
        for x in models:
            if x.get("instance") == name: x.update(upd)
            elif upd.get("discord_default") and x.get("discord_default"): x["discord_default"] = False   # only one Discord default
            elif upd.get("discord_fallback") and x.get("discord_fallback"): x["discord_fallback"] = False   # only one Discord fallback
    catalog_write(mut)
    if "ctx" in upd or "memory_max_gb" in upd or "lane" in upd: subprocess.run([SYSTEMCTL, "daemon-reload"], timeout=60)
    log("edited", name, sorted(upd), "by", by)
    return {"status": "edited", "name": name, "changed": sorted(upd)}

def do_rename(b, by):
    old = str(b.get("name") or ""); new = str(b.get("new_name") or ""); m = cat_map().get(old)
    if not m: raise ValueError(f"not in the catalog: {old}")
    if not m.get("hub"): raise ValueError(f"{old} was not pulled by the model manager; rename refused")
    if not NAME_RE.match(new): raise ValueError("new name must be 2-40 chars of a-z 0-9 . _ -")
    if new in cat_map() or os.path.exists(os.path.join(ENVDIR, new + ".env")): raise ValueError(f"{new} already exists")
    if unit_states([old])[old] in ("active", "activating"): raise ValueError(f"stop {old} first")
    os.rename(os.path.join(ENVDIR, old + ".env"), os.path.join(ENVDIR, new + ".env"))
    od, nd = os.path.join(UNITDIR, f"llama@{old}.service.d"), os.path.join(UNITDIR, f"llama@{new}.service.d")
    if os.path.isdir(od): os.rename(od, nd)
    def mut(models):
        for x in models:
            if x.get("instance") == old: x["instance"] = new
    catalog_write(mut); write_sudoers(); subprocess.run([SYSTEMCTL, "daemon-reload"], timeout=60)
    log("renamed", old, "->", new, "by", by)
    return {"status": "renamed", "name": old, "new_name": new}

def do_chat(b):
    name = str(b.get("name") or ""); m = cat_map().get(name)
    if not m or m.get("kind") != "llm": raise ValueError(f"not a chat model in the catalog: {name}")
    port = real_port(m)
    if not healthy(port): raise ValueError(f"{name} is not running (start it first)")
    prompt = str(b.get("prompt") or "Say hello in one short sentence.")[:4000]
    pl = {"model": name, "messages": [{"role": "user", "content": prompt}], "max_tokens": max(16, min(int(b.get("max_tokens") or 200), 1024)), "temperature": 0.4}
    t0 = now()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=json.dumps(pl).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=min(int(b.get("timeout") or 55), 55)) as r: d = json.loads(r.read())
    msg = (d.get("choices") or [{}])[0].get("message") or {}
    tm = d.get("timings") or {}
    return {"name": name, "content": msg.get("content"), "reasoning": msg.get("reasoning_content"), "ms": int((now() - t0) * 1000),
            "gen_tps": round(tm.get("predicted_per_second") or 0, 2), "prompt_tps": round(tm.get("prompt_per_second") or 0, 2)}

def do_touch(b):
    name = str(b.get("name") or "")
    if name in cat_map(): LAST_USE[name] = now()
    return {"status": "ok"}

def do_ondemand(b, by):
    """Start a members-flagged model on demand: only models with members/discord_default; never stops anything else
    (do_start refuses when it does not fit with HEADROOM_GB spare). Waits up to 50 s for it to answer."""
    name = str(b.get("name") or ""); m = cat_map().get(name)
    if not m or not (m.get("members") or m.get("discord_default")): raise ValueError(f"{name} is not open for on-demand use")
    r = do_start({"name": name, "wait": min(int(b.get("wait") or 45), 50)}, by)
    LAST_USE[name] = now()
    return r

def slots_busy(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/slots", timeout=2) as r:
            return any(s.get("is_processing") for s in json.loads(r.read()))
    except Exception:
        return False

def idle_tick(seen):
    """One pass of the idle auto-stop (members models) and the keep-warm watchdog (keep_warm models)."""
    cat = [m for m in catalog_models() if m.get("hub") and m.get("kind") == "llm" and (m.get("members") or m.get("keep_warm"))]
    if not cat: return
    st = unit_states([m["instance"] for m in cat]); t = now()
    for m in cat:
        i = m["instance"]; s = st.get(i)
        if s in ("active", "activating"):
            seen.setdefault(i, t)
            if slots_busy(real_port(m)): LAST_USE[i] = t
            if m.get("keep_warm") or not m.get("members"): continue
            last = max(LAST_USE.get(i, 0), seen[i]); lim = 60 * float(m.get("idle_stop_min") or IDLE_DEFAULT_MIN)
            if t - last >= lim and not slots_busy(real_port(m)):
                sysctl("stop", i); seen.pop(i, None); log("idle-stop", i, f"idle {int((t - last) // 60)} min")
        else:
            seen.pop(i, None)
            if m.get("keep_warm") and i not in HELD and s in ("inactive", "failed") and not os.path.exists(os.path.join(STATE, "no-keepwarm")) \
                    and not (BUDGET is not None and BUDGET.keepwarm_blocked(i, log)):   # stability-20261214: exclusive model / budget / cooldown
                fit = fit_report(m.get("size_gb") or 0, float(m.get("peak_rss_gb") or m.get("size_gb") or 0), name=i)
                if fit["fits"]:
                    try: sysctl("start", i); log("keep-warm start", i)
                    except Exception as e: log("keep-warm start failed", i, e)

def idle_loop():
    seen = {}
    while True:
        time.sleep(30)
        try: idle_tick(seen)
        except Exception as e: log("idle loop", e.__class__.__name__, str(e)[:200])
        if BUDGET is not None:               # stability-20261214: peaks, idle TTL, pressure unload, state file
            try: BUDGET.tick(LAST_USE, sysctl, log, HELD)
            except Exception as e: log("budget tick", e.__class__.__name__, str(e)[:200])

def do_cancel(b):
    jid = str(b.get("id") or ""); j = JOBS.get(jid)
    if not j: raise ValueError("no such job")
    if j["status"] == "queued":
        with JLOCK:
            if jid in QUEUE: QUEUE.remove(jid)
        set_job(j, status="cancelled", finished=now()); return {"status": "cancelled"}
    if j["status"] == "downloading" and CUR.get("job") == jid and CUR.get("proc"):
        j["cancel"] = True
        try: os.killpg(CUR["proc"].pid, signal.SIGTERM)
        except Exception: pass
        return {"status": "cancelling"}
    raise ValueError(f"job is {j['status']}; nothing to cancel")

def do_pull(b, by):
    plan = plan_pull(b)
    if b.get("ctx"):
        c = int(b["ctx"])
        if not (512 <= c <= 131072): raise ValueError("ctx must be 512-131072")
        plan["ctx"] = c
    if b.get("kind") in ("llm", "embed"): plan["kind"] = b["kind"]
    pre = precheck(plan)
    est_peak = round(plan["size_gb"] * 1.15 + 1.0, 1)
    fit = fit_report(plan["size_gb"], est_peak)
    if b.get("dry_run"):
        return {"status": "plan", "plan": {k: v for k, v in plan.items()}, "disk": pre, "fit": fit}
    j = new_job(plan, by)
    return {"status": "queued", "job": job_public(j), "disk": pre, "fit": fit}

# ------------------------------------------------------------------ HTTP
KEY = ""
class H(BaseHTTPRequestHandler):
    server_version = "arcis-modelhub/" + VERSION
    def log_message(self, fmt, *a): pass
    def j(self, code, obj):
        b = json.dumps(obj, default=str).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def ok(self):
        if self.client_address[0] != "127.0.0.1": return False
        k = self.headers.get("X-Modelhub-Key", "")
        return bool(KEY) and hmac.compare_digest(k, KEY)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 64 * 1024: raise ValueError("body too large")
        try: return json.loads(self.rfile.read(n) or b"{}")
        except Exception: raise ValueError("invalid json")
    def do_GET(self): self.route("GET")
    def do_POST(self): self.route("POST")
    def route(self, method):
        u = urllib.parse.urlsplit(self.path); p = u.path.rstrip("/") or "/"; q = dict(urllib.parse.parse_qsl(u.query))
        if p == "/health" and method == "GET": return self.j(200, {"status": "ok", "service": "arcis-modelhub", "version": VERSION})
        if not self.ok(): return self.j(403, {"error": "forbidden"})
        by = re.sub(r"[^A-Za-z0-9_.@-]", "", self.headers.get("X-Modelhub-By", "") or "")[:40] or "api"
        try:
            if method == "GET":
                if p == "/models": return self.j(200, models_view(q.get("members") == "1"))
                if p == "/jobs":
                    with JLOCK: js = sorted(JOBS.values(), key=lambda x: -x["created"])[:30]
                    return self.j(200, {"jobs": [job_public(x) for x in js]})
                if p == "/job":
                    x = JOBS.get(q.get("id", ""))
                    return self.j(200, job_public(x)) if x else self.j(404, {"error": "no such job"})
                if p == "/hf/search": return self.j(200, {"results": hf_search(q.get("q"), int(q.get("limit") or 20))})
                if p == "/hf/files":
                    info = hf_files(q.get("repo", ""))
                    avail = mem_available_gb()
                    for f in info["files"]:
                        est = round(f["size_gb"] * 1.15 + 1.0, 1)
                        f["est_peak_gb"] = est; f["fits_now"] = avail - est >= HEADROOM_GB; f["fits_box"] = est <= 31 - 4
                    info["mem_available_gb"] = round(avail, 1); info["disk_free_gb"] = round(disk_free_gb(), 1)
                    return self.j(200, info)
                if p == "/fit":
                    m = cat_map().get(q.get("name", ""))
                    if not m: return self.j(404, {"error": "not in the catalog"})
                    return self.j(200, fit_report(m.get("size_gb") or 0, float(m.get("peak_rss_gb") or 0), exclude=(m["instance"],)))
            else:
                b = self.body()
                if p == "/pull": return self.j(200, do_pull(b, by))
                if p == "/plan": return self.j(200, do_pull(dict(b, dry_run=True), by))
                if p == "/cancel": return self.j(200, do_cancel(b))
                if p == "/start": return self.j(200, do_start(b, by))
                if p == "/stop": return self.j(200, do_stop(b, by))
                if p == "/delete": return self.j(200, do_delete(b, by))
                if p == "/rename": return self.j(200, do_rename(b, by))
                if p == "/edit": return self.j(200, do_edit(b, by))
                if p == "/chat": return self.j(200, do_chat(b))
                if p == "/touch": return self.j(200, do_touch(b))
                if p == "/ondemand": return self.j(200, do_ondemand(b, by))
            return self.j(404, {"error": "unknown route"})
        except ValueError as e: return self.j(400, {"error": str(e)})
        except urllib.error.HTTPError as e: return self.j(502, {"error": f"upstream HTTP {e.code}"})
        except Exception as e:
            log("internal", p, e.__class__.__name__, str(e)[:300])
            return self.j(500, {"error": f"internal: {e.__class__.__name__}: {str(e)[:200]}"})

def main():
    global KEY
    KEY = read_secret([TOKEN_FILE])
    if len(KEY) < 32: sys.exit("modelhub: token missing or short at " + TOKEN_FILE)
    os.makedirs(DL_ROOT, exist_ok=True); os.chmod(STATE, 0o755); os.chmod(DL_ROOT, 0o755)
    jobs_load()
    threading.Thread(target=worker_loop, daemon=True, name="worker").start()
    threading.Thread(target=idle_loop, daemon=True, name="idle").start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H); srv.daemon_threads = True
    log(f"listening 127.0.0.1:{PORT}")
    srv.serve_forever()

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fetch":
        try: fetch_main()
        except SystemExit as e:
            if isinstance(e.code, str): sys.stderr.write(e.code + "\n"); sys.exit(2)
            raise
    else:
        main()
