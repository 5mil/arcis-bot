"""chatq_modelhub: `/model ...` commands for Arcis Bot chat that flows through arcis-chatq (2026-12-07).

The last user message starting with `/model` is answered by the local model manager (arcis-modelhub,
127.0.0.1:8157) instead of a model. `/model use <name>` pins that model for the conversation key Arcis Bot sends
(`arcis.key`); `/model use auto` clears it. Admin gating: chatq is loopback-only and its chat callers are the
owner's Arcis Bot daemon and coven-bot (which refuses `/model` from members before it reaches us); requests marked
as a member (header X-Coven-Role: member or arcis.role=member) are refused here too. Off with CHATQ_MODELHUB=0.
"""
import json, os, secrets, sys, threading, time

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
_CAT = {"t": 0.0, "restricted": set(), "alias": {}}

def _cat():
    if time.time() - _CAT["t"] > 20:
        try:
            c = json.load(open(CATALOG)); ms = c if isinstance(c, list) else c.get("models", [])
            _CAT["restricted"] = {m["instance"] for m in ms if m.get("admin_only")}
            _CAT["alias"] = {m["alias"]: m["instance"] for m in ms if m.get("alias")}
        except Exception:
            pass
        _CAT["t"] = time.time()
    return _CAT

def is_admin(headers, opts):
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
    """Model pinned with `/model use` for this conversation key, if it is still in the catalog."""
    if not ON or not key: return None
    if headers is not None and not is_admin(headers, opts): return None
    with _LOCK: v = _load().get(str(key)[:128])
    return v.get("model") if isinstance(v, dict) else None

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
    if not is_admin(handler.headers, opts):
        reply = "⚠️ /model commands are admin-only."
    else:
        res = Cmd.handle(text, CLIENT, by="chatq")
        reply = res["text"]
        if res.get("use"):
            key = opts.get("key")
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
