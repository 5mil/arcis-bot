"""chatq_modelhub: `/model ...` commands for Arcis Bot chat that flows through arcis-chatq (2026-12-07).

The last user message starting with `/model` is answered by the local model manager (arcis-modelhub,
127.0.0.1:8157) instead of a model. `/model use <name>` pins that model for the conversation key Arcis Bot sends
(`arcis.key`); `/model use auto` clears it. Admin gating: chatq is loopback-only and its chat callers are the
owner's Arcis Bot daemon and coven-bot (which refuses `/model` from members before it reaches us); requests marked
as a member (header X-Coven-Role: member or arcis.role=member) are refused here too. Off with CHATQ_MODELHUB=0.
"""
import hashlib, hmac, json, os, re, secrets, sys, threading, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(HERE, "..", "modelhub")):
    if os.path.isfile(os.path.join(p, "modelhub_cmd.py")) and p not in sys.path: sys.path.insert(0, p)
import modelhub_cmd as Cmd

ON = os.environ.get("CHATQ_MODELHUB", "1") != "0"
STICKY_FILE = os.path.join(os.environ.get("CHATQ_STATE", "/var/lib/arcis-chatq"), "modelhub-sticky.json")
_LOCK = threading.Lock()
_STICKY = None
CLIENT = Cmd.Client()

def _load():
    global _STICKY
    if _STICKY is None:
        try: _STICKY = json.load(open(STICKY_FILE))
        except Exception: _STICKY = {}
    return _STICKY

def _save():
    try:
        tmp = STICKY_FILE + ".tmp"
        with open(tmp, "w") as f: json.dump(_STICKY, f)
        os.replace(tmp, STICKY_FILE)
    except Exception:
        pass

CATALOG = os.environ.get("CHATQ_CATALOG", "/opt/llama/models/catalog.json")
_CAT = {"t": 0.0, "restricted": set(), "alias": {}, "members": {}, "discord": None}

def _cat():
    if time.time() - _CAT["t"] > 20:
        try:
            c = json.load(open(CATALOG)); ms = c if isinstance(c, list) else c.get("models", [])
            _CAT["restricted"] = {m["instance"] for m in ms if m.get("admin_only")}
            _CAT["alias"] = {m["alias"]: m["instance"] for m in ms if m.get("alias")}
            # members: hub models an admin opened to members (flag `members`); discord: the one Discord default (`discord_default`)
            _CAT["members"] = {m["instance"]: m for m in ms if m.get("members") and not m.get("admin_only") and m.get("kind", "llm") == "llm"}
            d = [m["instance"] for m in ms if m.get("discord_default") and m["instance"] in _CAT["members"]]
            _CAT["discord"] = d[0] if d else None
            f = [m["instance"] for m in ms if m.get("discord_fallback") and m["instance"] in _CAT["members"]]
            _CAT["dfb"] = f[0] if f else None   # first fallback behind the Discord default (then the old route)
        except Exception:
            pass
        _CAT["t"] = time.time()
    return _CAT

# ---- Discord brain role tag (2026-12-08) ----
# arcis-botd's /chat (what the Discord brain uses) sends chatq no conversation key, so every Discord message looked like the
# operator. The brain appends a signed invisible tag to the user message (role + coven user, HMAC with the shared systemd
# credential `ctxkey`). parse_ctx strips every tag from the messages (models never see it) and records the verified identity
# of the LAST user message in opts["_ctx"]. A tag that fails verification (or cannot be verified) counts as a member.
CTX_RE = re.compile("\u2063\u2063ctx:([am]):([A-Za-z0-9_.@-]{1,40}):([0-9a-f]{16})\u2063\u2063")
_CTXKEY = [None]
def _ctx_key():
    if _CTXKEY[0] is None:
        try: _CTXKEY[0] = open(os.path.join(os.environ.get("CREDENTIALS_DIRECTORY", "/nonexistent"), "ctxkey"), "rb").read().strip()
        except Exception: _CTXKEY[0] = b""
    return _CTXKEY[0]

def parse_ctx(msgs, opts):
    if "\u2063" not in json.dumps(msgs, ensure_ascii=False): return None
    last_user = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1); ctx = None
    for i, m in enumerate(msgs):
        c = m.get("content")
        if not isinstance(c, str) or "\u2063" not in c: continue
        tags = CTX_RE.findall(c); m["content"] = c = CTX_RE.sub("", c).replace("\u2063", "")
        if i == last_user:
            k = _ctx_key(); role, user, sig = tags[-1] if tags else (None, None, None)
            if role and k and hmac.compare_digest(sig, hmac.new(k, f"{role}:{user}".encode(), hashlib.sha256).hexdigest()[:16]):
                ctx = {"role": "admin" if role == "a" else "member", "user": user, "key": f"hearth-{role}-{user}-discord", "discord": True}
            else:
                ctx = {"role": "member", "user": None, "key": None, "discord": False, "forged": True}
    if ctx: opts["_ctx"] = ctx
    return ctx

def pin_key(opts):
    """Conversation key for /model pins: the verified Discord identity, else the client's arcis.key."""
    c = (opts or {}).get("_ctx")
    return c["key"] if c and c.get("key") else (opts or {}).get("key")

def is_admin(headers, opts):
    c = (opts or {}).get("_ctx")
    if c: return c["role"] == "admin"
    """Arcis Bot sessions are keyed hearth-a-<user>-<sid> (admin) / hearth-m-... (member) by coven-bot and the Discord
    brain (admin DM only). A direct local call with no key is the operator unless it says it is a member."""
    key = str((opts or {}).get("key") or "")
    if headers.get("X-Coven-Role", "") == "member" or str((opts or {}).get("role") or "") == "member": return False
    if key.startswith("hearth-a-"): return True
    if key.startswith("hearth-m-"): return False
    return not key

def resolve_model(model, headers, opts):
    """Map an alias (catalog `alias`, e.g. arcis-uncensored) to its instance and refuse admin_only models for members.
    Returns (model, error_or_None)."""
    if not ON: return model, None
    c = _cat(); m = c["alias"].get(model, model)
    if m in c["restricted"] and not is_admin(headers, opts):
        return model, f"{model} is admin-only"
    return m, None

def sticky(key, headers=None, opts=None):
    """Model pinned with `/model use` for this conversation key, if it is still in the catalog. Members keep a pin only
    while the model is still open to members."""
    if not ON or not key: return None
    with _LOCK: v = _load().get(str(key)[:128])
    pin = v.get("model") if isinstance(v, dict) else None
    if pin and headers is not None and not is_admin(headers, opts) and pin not in _cat()["members"]: return None
    return pin

# ---- members-flagged models: content filter, start on demand, idle touch (2026-12-08) ----
unsafe = Cmd.unsafe; REFUSAL = Cmd.REFUSAL   # filter lives in modelhub_cmd (shared with coven-bot)

def member_models(): return _cat()["members"]

def _health(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r: return r.status == 200
    except Exception: return False

def _busy(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/slots", timeout=2) as r: return any(x.get("is_processing") for x in json.loads(r.read()))
    except Exception: return False

def touch(model):
    """Tell the model manager the model was just used (idle auto-stop clock). Fire and forget."""
    threading.Thread(target=lambda: CLIENT.call("POST", "/touch", {"name": model}, by="chatq", timeout=5), daemon=True).start()

def ensure_up(model):
    """Start a members-flagged model on demand (modelhub refuses when it does not fit; nothing else is stopped).
    Returns (ok, message)."""
    m = _cat()["members"].get(model)
    if not m: return False, f"{model} is not available"
    port = m.get("port")
    if port and _health(port): return True, ""
    code, j = CLIENT.call("POST", "/ondemand", {"name": model, "wait": 50}, by="chatq", timeout=70)
    if code == 200 and j.get("status") != "refused" and (j.get("healthy") or (port and _health(port))): return True, ""
    if code == 200 and j.get("status") == "refused":
        return False, f"{model} is offline right now and there isn't enough free memory to start it. Try again in a few minutes, or `/model use auto`."
    if code == 200: return False, f"{model} is still loading. Try again in about a minute."
    return False, f"{model} is offline right now ({str((j or {}).get('error') or code)[:120]}). Try again later, or `/model use auto`."

def prepare(model, headers, opts, msgs):
    """For an explicit member-open model: content filter for member traffic, start on demand, idle touch.
    Returns None to continue, or a reply text to send instead of calling the model."""
    if not ON or model not in _cat()["members"]: return None
    if not is_admin(headers, opts) and unsafe(last_user_text(msgs)): return REFUSAL
    ok, msg = ensure_up(model)
    if not ok: return "⚠️ " + msg
    touch(model); return None

DISCORD_KEY = re.compile(r"^hearth-[am]-.+-discord$")
DISCORD_SKIP_TASKS = ("vision", "voice", "image", "long", "plan")   # capability-bound routes keep their specialist
def _est_tok(msgs):
    n = 0
    for m in msgs or []:
        c = m.get("content")
        if isinstance(c, list): c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
        n += len(str(c or "")) + 16
    return int(n / 3.6)

def discord_route(route, headers, opts, msgs):
    """Discord default model. For Discord sessions (arcis.key hearth-<a|m>-<user>-discord) on the task router, route to the
    catalog's `discord_default` model when it is warm and idle; otherwise (down, busy, unfit task) keep the current route.
    The old model + its fallbacks stay in route['fallbacks'], so an error before the first byte falls back too.
    Returns (route, refusal_text_or_None)."""
    if not ON or os.environ.get("CHATQ_DISCORD_DEFAULT", "1") == "0": return route, None
    d = _cat()["discord"]; key = str(pin_key(opts) or "")
    if not d or not DISCORD_KEY.match(key) or route.get("task") in DISCORD_SKIP_TASKS or route.get("model") == d: return route, None
    m = _cat()["members"].get(d); port = m.get("port") if m else None
    if not port: return route, None
    if not is_admin(headers, opts) and unsafe(last_user_text(msgs)): return route, REFUSAL
    # latency guard: the 8B models prefill ~24 tok/s on this CPU, so prompts above the cap stay on the default route
    cap = int(os.environ.get("CHATQ_DISCORD_MAX_PROMPT_TOK", "700") or 0)
    if cap and _est_tok(msgs) > cap: return dict(route, note=(route.get("note") or "") + f" [prompt > {cap} tok; default route kept for speed]"), None
    old = route.get("model")
    # chain: default -> Discord fallback (e.g. Dolphin) -> old route (+ its fallbacks)
    fbm = _cat().get("dfb"); fbp = (_cat()["members"].get(fbm) or {}).get("port") if fbm and fbm != d else None
    fb_ok = bool(fbp) and _health(fbp)
    note = ""
    if _health(port) and not _busy(port): pick = d
    else:
        if not _health(port):
            threading.Thread(target=lambda: CLIENT.call("POST", "/ondemand", {"name": d, "wait": 5}, by="chatq-discord", timeout=20), daemon=True).start()
            note = f" [{d} is down;"
        else: note = f" [{d} busy;"
        if fb_ok and not _busy(fbp): pick = fbm; note += f" using {fbm}]"
        else:
            if fbm and fbp and not fb_ok:
                threading.Thread(target=lambda: CLIENT.call("POST", "/ondemand", {"name": fbm, "wait": 5}, by="chatq-discord", timeout=20), daemon=True).start()
            return dict(route, note=(route.get("note") or "") + note + " default route used]"), None
    chain = [x for x in ([fbm] if (fb_ok and fbm and fbm != pick) else []) + [old] + list(route.get("fallbacks") or []) if x and x != pick]
    fb = []
    for x in chain:
        if x not in fb: fb.append(x)
    touch(pick)
    return dict(route, model=pick, think="off", tier="discord-" + pick, fallbacks=fb, note=(route.get("note") or "") + note + f" discord default {pick}; fallback {fb[0] if fb else old}"), None

def _set(key, model):
    with _LOCK:
        s = _load(); k = str(key)[:128]
        if model: s[k] = {"model": model, "t": time.time()}
        else: s.pop(k, None)
        if len(s) > 500:
            for k2 in sorted(s, key=lambda x: s[x].get("t", 0))[:len(s) - 500]: s.pop(k2, None)
        _save()

def last_user_text(msgs):
    for m in reversed(msgs or []):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list): c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
            return str(c or "")
    return ""

def intercept(handler, b, msgs, opts, chunk):
    """Return True when the request was a /model command and a reply has been written."""
    if not ON: return False
    text = last_user_text(msgs).strip()
    if not Cmd.is_command(text): return False
    admin = is_admin(handler.headers, opts)
    res = Cmd.handle(text, CLIENT, by="chatq" if admin else "chatq-member", role="admin" if admin else "member")
    reply = res["text"]
    if res.get("use"):
        key = pin_key(opts)
        if not key:
            reply += "\n\n(This client sent no conversation key, so the choice cannot stick here; pick the model directly instead.)"
        else:
            _set(key, None if res["use"] == "auto" else res["use"])
    _write(handler, b, reply, chunk)
    return True

def _write(handler, b, text, chunk):
    cid = "chatcmpl-modelhub-" + secrets.token_hex(6); model = "arcis-modelhub"
    if b.get("stream"):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream"); handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        for ev in (chunk(cid, model, {"role": "assistant", "content": text}),
                   chunk(cid, model, {}, "stop", {"route": {"model": model, "tier": "modelhub"}})):
            handler.wfile.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
        handler.wfile.write(b"data: [DONE]\n\n"); handler.wfile.flush()
    else:
        handler.j(200, {"id": cid, "object": "chat.completion", "created": int(time.time()), "model": model,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                        "arcis": {"route": {"model": model, "tier": "modelhub"}}})
