"""bot_hub: coven-bot glue for the Arcis model manager (arcis-modelhub, 127.0.0.1:8157). 2026-12-07.

* admin routes bot/admin/hub/* for the console Engine tab (coven checks session + TOTP, Origin + CSRF for POST and
  never lets members reach bot/admin*; we re-check h.role here);
* `/model ...` chat commands in the console Arcis Bot chat (bot/send), answered inline (no model call): admins get all of
  them; members get only `/model list`, `/model use <member-open model>` and `/model use auto` (catalog flag `members`);
* members-open models (2026-12-08): content filter for member messages, start on demand through arcis-modelhub (never
  swapping anything out), no coven-bot idle reaper (arcis-modelhub idles them out; keep_warm models never), usage touches
  for the idle clock;
* members cannot send other `/model ...` commands into hearth (Arcis Bot daemon) chat either (chatq would act on it).
Additive: wraps the existing send/hearth routes by name; everything else is untouched. Disable with
COVEN_BOT_MODELHUB=0.
"""
import json, os, threading, time
import modelhub_cmd as Cmd

G = None
CLIENT = Cmd.Client()

def _admin(h):
    if getattr(h, "role", "member") != "admin": raise PermissionError("admin only")

def _by(user): return f"coven:{user}"

def _fwd(method, path, h, user, body=None, timeout=60):
    _admin(h)
    code, j = CLIENT.call(method, path, body, by=_by(user), timeout=timeout)
    if G and method == "POST" and G.get("baudit"):
        try: G["baudit"](user, "modelhub." + path.strip("/").split("?")[0], (body or {}).get("name") or (body or {}).get("spec"), "models", code=code)
        except Exception: pass
    return code, j

def _q(q, *keys):
    import urllib.parse
    return urllib.parse.urlencode({k: q[k] for k in keys if q.get(k)})

def r_models(h, user, q): return _fwd("GET", "/models", h, user)
def r_jobs(h, user, q): return _fwd("GET", "/jobs", h, user)
def r_job(h, user, q): return _fwd("GET", "/job?" + _q(q, "id"), h, user)
def r_search(h, user, q): return _fwd("GET", "/hf/search?" + _q(q, "q", "limit"), h, user, timeout=30)
def r_files(h, user, q): return _fwd("GET", "/hf/files?" + _q(q, "repo"), h, user, timeout=30)
def r_fit(h, user, q): return _fwd("GET", "/fit?" + _q(q, "name"), h, user)
def _post(path, timeout=60):
    def fn(h, user, q):
        _admin(h); return _fwd("POST", path, h, user, h.body() or {}, timeout=timeout)
    return fn

ROUTES = {
    ("GET", "admin/hub/models"): r_models, ("GET", "admin/hub/jobs"): r_jobs, ("GET", "admin/hub/job"): r_job,
    ("GET", "admin/hub/search"): r_search, ("GET", "admin/hub/files"): r_files, ("GET", "admin/hub/fit"): r_fit,
    ("POST", "admin/hub/pull"): _post("/pull"), ("POST", "admin/hub/plan"): _post("/plan"),
    ("POST", "admin/hub/cancel"): _post("/cancel"), ("POST", "admin/hub/start"): _post("/start", 58),
    ("POST", "admin/hub/stop"): _post("/stop"), ("POST", "admin/hub/delete"): _post("/delete"),
    ("POST", "admin/hub/chat"): _post("/chat", 58),
}

_TL = threading.local()   # role of the request being served (set around every route)

def _restricted():
    try: return {m["instance"] for m in G["catalog"]() if m.get("admin_only")}
    except Exception: return set()

def _member(): return getattr(_TL, "role", None) not in (None, "admin")

class _Cached:
    """Let a wrapped route read the JSON body again after we peeked at it."""
    def __init__(self, h, body): self._h, self._b = h, body
    def __getattr__(self, k): return getattr(self._h, k)
    def body(self): return self._b

def _members_set():
    try: return {m["instance"] for m in G["catalog"]() if m.get("members") and not m.get("admin_only")}
    except Exception: return set()

def _keep_warm_set():
    try: return {m["instance"] for m in G["catalog"]() if m.get("keep_warm")}
    except Exception: return set()

def _store_reply(user, cid, cv, text, reply, model):
    g = G; t = g["now"](); um, am = g["new_id"](), g["new_id"]()
    with g["_db_lock"], g["db"]() as c:
        c.execute("INSERT INTO msgs(id,conv,role,content,status,created,meta) VALUES(?,?,?,?,?,?,?)", (um, cid, "user", text, "done", t, json.dumps({"mode": "chat"})))
        c.execute("INSERT INTO msgs(id,conv,role,content,model,status,created,meta) VALUES(?,?,?,?,?,?,?,?)",
                  (am, cid, "assistant", reply, model, "done", t + 0.001, json.dumps({"mode": "chat", "filtered": True})))
    g["touch_conv"](cid)
    return 200, {"user_msg": um, "msg": am, "mode": "chat", "model": model, "filtered": True}

def _send_cmd(h, user, b, orig):
    g = G; text = str(b.get("text") or "").strip(); cid = b.get("conv", "")
    role = "admin" if getattr(h, "role", "member") == "admin" else "member"
    with g["db"]() as c:
        cv = g["conv_owned"](c, cid, user)
        if not cv: return 404, {"error": "no such conversation"}
    res = Cmd.handle(text, CLIENT, by=_by(user), role=role)
    model = cv.get("model") or g["DEFAULT_MODEL"]
    use = res.get("use")
    if use:
        new = "arcis-auto" if use == "auto" else use
        if use != "auto" and not g["valid_model"](new, "llm"):
            res["text"] = f"⚠️ {new} is not a chat model in the catalog."; new = None
        if new: model = new
    t = g["now"](); um, am = g["new_id"](), g["new_id"]()
    with g["_db_lock"], g["db"]() as c:
        c.execute("INSERT INTO msgs(id,conv,role,content,status,created,meta) VALUES(?,?,?,?,?,?,?)",
                  (um, cid, "user", text, "done", t, json.dumps({"mode": "chat"})))
        c.execute("INSERT INTO msgs(id,conv,role,content,model,status,created,meta) VALUES(?,?,?,?,?,?,?,?)",
                  (am, cid, "assistant", res["text"], model, "done", t + 0.001, json.dumps({"mode": "chat", "modelhub": True})))
        if use: c.execute("UPDATE convs SET model=? WHERE id=?", (model, cid))
        if cv.get("title") in ("New chat",): c.execute("UPDATE convs SET title=? WHERE id=?", (text[:60], cid))
    g["touch_conv"](cid)
    return 200, {"user_msg": um, "msg": am, "mode": "chat", "model": model, "modelhub": True}

def install(g):
    global G
    if os.environ.get("COVEN_BOT_MODELHUB", "1") == "0":
        print("bot_hub: disabled (COVEN_BOT_MODELHUB=0)", flush=True); return False
    need = ("ROUTES", "db", "conv_owned", "valid_model", "now", "new_id", "_db_lock", "touch_conv", "DEFAULT_MODEL")
    missing = [n for n in need if n not in g]
    if missing:
        print(f"bot_hub: not installed, coven-bot lacks {missing}", flush=True); return False
    G = g; R = g["ROUTES"]
    o_send = R.get(("POST", "send"))
    if o_send:
        def r_send(h, user, q):
            b = h.body()
            if Cmd.is_command(str(b.get("text") or "")) and b.get("mode", "chat") != "med":
                return _send_cmd(h, user, b, o_send)
            if getattr(h, "role", "member") != "admin" and b.get("mode", "chat") != "med":   # content filter for member traffic to member-open models
                try:
                    mm = _members_set()
                    if mm and Cmd.unsafe(str(b.get("text") or "")):
                        cid = b.get("conv", "")
                        with G["db"]() as c: cv = G["conv_owned"](c, cid, user)
                        model = b.get("model") or (cv or {}).get("model")
                        if cv and model in mm: return _store_reply(user, cid, cv, str(b.get("text") or "").strip(), Cmd.REFUSAL, model)
                except Exception as e: print("bot_hub: filter check failed:", e.__class__.__name__, flush=True)
            return o_send(_Cached(h, b), user, q)
        R[("POST", "send")] = r_send
    for key in [k for k in R if k[0] == "POST" and k[1].startswith("hearth/") and ("chat" in k[1])]:
        o = R[key]
        def wrap(o=o):
            def fn(h, user, q):
                b = h.body()
                if Cmd.is_command(str(b.get("message") or "")) and getattr(h, "role", "member") != "admin" and not Cmd.member_ok(str(b.get("message") or "")):
                    return 403, {"error": "/model commands are admin-only (members: /model list, /model use <name>, /model use auto)"}
                return o(_Cached(h, b), user, q)
            return fn
        R[key] = wrap()
    R.update(ROUTES)
    # admin_only models (everything pulled with the model manager) are invisible and unusable for members: hidden from
    # the model list, refused by chat / new-conversation / routine / helper model checks (valid_model), whatever the route.
    o_models = R.get(("GET", "models"))
    if o_models:
        def r_models_f(h, user, q):
            code, j = o_models(h, user, q)
            if getattr(h, "role", "member") != "admin" and isinstance(j, dict) and j.get("models"):
                hide = _restricted(); j = dict(j, models=[m for m in j["models"] if m.get("instance") not in hide])
            return code, j
        R[("GET", "models")] = r_models_f
    o_vm = g["valid_model"]
    def valid_model(name, kind=None):
        if _member() and name in _restricted(): return False
        return o_vm(name, kind)
    g["valid_model"] = valid_model
    def with_role(fn):
        def w(h, user, q):
            _TL.role = getattr(h, "role", "member")
            try: return fn(h, user, q)
            finally: _TL.role = None
        return w
    # ---- members-open models: on-demand start (no swap), no coven-bot reaper, touch for the idle clock, auto-confirm start ----
    ModelUnavailable = g.get("ModelUnavailable", RuntimeError)
    o_gen = g.get("gen_chat")
    if o_gen:
        def gen_chat(mid, cid, user, model, allow_start, use_tools):
            if model in _members_set():
                allow_start = True        # member-open models start by themselves when memory allows
                use_tools = False         # plain chat: the tool schemas alone are ~1.5k prompt tokens (~60 s of prefill at ~25 tok/s on this CPU)
            return o_gen(mid, cid, user, model, allow_start, use_tools)
        g["gen_chat"] = gen_chat
    o_start = g.get("start_model")
    if o_start:
        def start_model(inst, by, why, swap=True, wait=True, **kw):
            if inst in _members_set():
                code, j = CLIENT.call("POST", "/ondemand", {"name": inst, "wait": 50}, by=_by(by), timeout=70)
                if code != 200 or j.get("status") == "refused":
                    raise ModelUnavailable(f"{inst} cannot start right now: {(j or {}).get('error') or 'HTTP %s' % code}")
                return {"status": j.get("status"), "instance": inst, "port": j.get("port"), "stopped": []}
            return o_start(inst, by, why, swap=swap, wait=wait, **kw)
        g["start_model"] = start_model
    o_stop = g.get("stop_model")
    if o_stop:
        def stop_model(inst, by, why, force=False):
            if by == "reaper" and (inst in _members_set() or inst in _keep_warm_set()):
                raise ModelUnavailable(f"{inst} idle/keep-warm is managed by arcis-modelhub")
            return o_stop(inst, by, why, force=force)
        g["stop_model"] = stop_model
    o_mark = g.get("mark_used")
    if o_mark:
        def mark_used(inst):
            o_mark(inst)
            if inst in _members_set():
                threading.Thread(target=lambda: CLIENT.call("POST", "/touch", {"name": inst}, by="coven-bot", timeout=5), daemon=True).start()
        g["mark_used"] = mark_used
    for k in list(R): R[k] = with_role(R[k])
    print("bot_hub: installed (/model chat commands + bot/admin/hub/*)", flush=True)
    return True
