"""modelhub_cmd: shared `/model ...` chat-command handler + loopback client for arcis-modelhub (127.0.0.1:8157).

Used by coven-bot (console Arcis Bot chat, admin only) and arcis-chatq (Arcis Bot / hearth chat). The caller does
the admin check; this module only talks to the model manager and formats replies. Stdlib only.
"""
import json, os, re, shlex, urllib.error, urllib.parse, urllib.request

URL = os.environ.get("MODELHUB_URL", "http://127.0.0.1:8157").rstrip("/")
KEY_FILE = os.environ.get("MODELHUB_KEY_FILE", "/etc/arcis-modelhub/token")
CMD_RE = re.compile(r"^\s*/model(?:s)?(?:\s+|$)", re.I)

HELP = """**/model commands** (admin only; runs on this server's CPU)
- `/model search <text>` find GGUF repos on Hugging Face
- `/model files <owner/repo>` list a repo's quantizations with size and RAM fit
- `/model pull <owner/repo[:quant-or-file]> [name=x] [ctx=N]` or `/model pull <https URL to .gguf> [name=x] [sha256=...]`
- `/model jobs` download progress; `/model cancel <job>`
- `/model list` installed models and status
- `/model run <name> [stop=a,b] [force]` start (refused if it won't fit; names what to stop)
- `/model stop <name>` stop; `/model test <name> <prompt>` quick direct chat
- `/model use <name>` chat with it in this conversation (`/model use auto` to go back)
- `/model rename <name> <new-name>` (model must be stopped)
- `/model delete <name> confirm` remove a model pulled here
Gated repos: accept the license on huggingface.co and put a read token in /opt/coven/secrets/hf_token (root-only)."""

def is_command(text): return bool(CMD_RE.match(text or ""))

class Client:
    def __init__(self, key=None, url=URL):
        self.url = url; self._key = key
    def key(self):
        if not self._key:
            try: self._key = open(KEY_FILE).read().strip()
            except Exception: self._key = ""
        return self._key
    def call(self, method, path, body=None, by="api", timeout=60):
        data = json.dumps(body or {}).encode() if method == "POST" else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Modelhub-Key": self.key(), "X-Modelhub-By": by})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r: return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try: return e.code, json.loads(e.read() or b"{}")
            except Exception: return e.code, {"error": f"HTTP {e.code}"}
        except Exception as e:
            return 502, {"error": f"model manager (127.0.0.1:8157) unreachable: {e.__class__.__name__}"}

def _gb(x): return "?" if x in (None, "") else f"{x} GB"

def _kv(args):
    pos, kv, flags = [], {}, set()
    for a in args:
        if "=" in a and re.match(r"^[a-z_0-9]+=", a): k, v = a.split("=", 1); kv[k] = v
        elif a.lower() in ("force", "confirm", "yes", "--force", "--confirm"): flags.add(a.lower().lstrip("-").replace("yes", "confirm"))
        else: pos.append(a)
    return pos, kv, flags

def _err(code, j): return f"⚠️ {j.get('error') or ('HTTP %s' % code)}"

def fmt_job(j):
    p = j.get("progress") or {}
    pct = f" {p.get('pct')}%" if p.get("pct") is not None else ""
    spd = f" @ {round(p['bps'] / 1e6, 1)} MB/s" if p.get("bps") else ""
    extra = f" → port {j.get('port')}, ctx {j.get('ctx')}, est. peak {j.get('peak_gb')} GB" if j.get("status") == "done" else ""
    err = f" — {j['error']}" if j.get("error") and j.get("status") in ("error", "cancelled") else ""
    return f"`{j['id']}` **{j['name']}** {j['status']}{pct}{spd} ({_gb(j.get('size_gb'))}){extra}{err}"

def handle(text, client, by="api"):
    """Run one `/model ...` command. Returns {"text": markdown reply, "use": instance|"auto"|None}."""
    try: args = shlex.split((text or "").strip())[1:]
    except ValueError: args = (text or "").split()[1:]
    if not args or args[0].lower() in ("help", "-h", "--help", "?"): return {"text": HELP, "use": None}
    cmd, rest = args[0].lower(), args[1:]
    pos, kv, flags = _kv(rest)
    C = lambda m, p, b=None, t=60: client.call(m, p, b, by=by, timeout=t)
    if cmd in ("search", "find"):
        q = " ".join(rest).strip()
        if not q: return {"text": "Usage: `/model search <text>`", "use": None}
        code, j = C("GET", "/hf/search?" + urllib.parse.urlencode({"q": q, "limit": 10}))
        if code != 200: return {"text": _err(code, j), "use": None}
        rows = j.get("results") or []
        if not rows: return {"text": f"No GGUF repos on Hugging Face match “{q}”.", "use": None}
        lines = [f"- `{r['repo']}` — {r.get('downloads') or 0:,} downloads" + (" (gated)" if r.get("gated") else "") for r in rows]
        return {"text": f"**Hugging Face GGUF repos for “{q}”**\n" + "\n".join(lines) + "\n\nNext: `/model files <repo>` or `/model pull <repo>:Q4_K_M`", "use": None}
    if cmd in ("files", "quants", "info"):
        if not pos: return {"text": "Usage: `/model files <owner/repo>`", "use": None}
        code, j = C("GET", "/hf/files?" + urllib.parse.urlencode({"repo": pos[0]}))
        if code != 200: return {"text": _err(code, j), "use": None}
        fs = [f for f in j.get("files") or [] if not f.get("mmproj")]
        lines = [f"- `{f['label']}` {f.get('quant') or ''} — {f['size_gb']} GB, est. peak {f['est_peak_gb']} GB, "
                 + ("fits now" if f["fits_now"] else ("fits after stopping others" if f["fits_box"] else "too big for this box")) for f in fs[:40]]
        head = f"**{j['repo']}** (license {j.get('license') or 'unknown'}{', gated' if j.get('gated') else ''}) — RAM free {j['mem_available_gb']} GB, disk free {j['disk_free_gb']} GB"
        return {"text": head + "\n" + ("\n".join(lines) or "no GGUF files") + f"\n\nPull: `/model pull {j['repo']}:<quant>`", "use": None}
    if cmd in ("pull", "download", "get"):
        if not pos: return {"text": "Usage: `/model pull <owner/repo[:quant-or-file]|https URL> [name=x] [ctx=N]`", "use": None}
        body = {"spec": pos[0]}
        for k in ("name", "ctx", "sha256", "kind"):
            if k in kv: body[k] = int(kv[k]) if k == "ctx" and kv[k].isdigit() else kv[k]
        code, j = C("POST", "/pull", body)
        if code != 200: return {"text": _err(code, j), "use": None}
        jb = j["job"]; fit = j.get("fit") or {}
        fit_t = "should fit in RAM now" if fit.get("fits") else ("won't fit with what's running now — " + (fit.get("advice") or ""))
        return {"text": f"⬇️ Pulling **{jb['name']}** ({_gb(jb.get('size_gb'))}) from {jb.get('repo') or jb.get('source_url')} — job `{jb['id']}`.\n"
                        f"Disk free {j['disk']['disk_free_gb']} GB. RAM: {fit_t}.\nCheck progress with `/model jobs`; when done: `/model run {jb['name']}`.", "use": None}
    if cmd in ("jobs", "status", "progress"):
        if pos:
            code, j = C("GET", "/job?" + urllib.parse.urlencode({"id": pos[0]}))
            return {"text": fmt_job(j) if code == 200 else _err(code, j), "use": None}
        code, j = C("GET", "/jobs")
        if code != 200: return {"text": _err(code, j), "use": None}
        js = (j.get("jobs") or [])[:8]
        return {"text": ("**Model pulls**\n" + "\n".join("- " + fmt_job(x) for x in js)) if js else "No model pulls yet.", "use": None}
    if cmd == "cancel":
        if not pos: return {"text": "Usage: `/model cancel <job id>`", "use": None}
        code, j = C("POST", "/cancel", {"id": pos[0]})
        return {"text": (f"Cancel: {j.get('status')}" if code == 200 else _err(code, j)), "use": None}
    if cmd in ("list", "ls", "installed"):
        code, j = C("GET", "/models")
        if code != 200: return {"text": _err(code, j), "use": None}
        ms = j.get("models") or []
        show = [m for m in ms if m["running"] or m["hub"]] if "all" not in pos else ms
        lines = [f"- **{m['instance']}** {m['kind']} — {'🟢 ' + m['state'] if m['running'] else '⚪ stopped'}, peak {_gb(m.get('peak_rss_gb'))}, port {m.get('port')}"
                 + (" · pulled here" if m["hub"] else "") + (" · pinned" if m["pinned"] else "") for m in show]
        return {"text": f"**Models** (running + pulled here; `/model list all` for all {len(ms)}) — RAM free {j['mem_available_gb']} GB, disk free {j['disk_free_gb']} GB\n" + "\n".join(lines), "use": None}
    if cmd in ("run", "start", "load"):
        if not pos: return {"text": "Usage: `/model run <name> [stop=a,b] [force]`", "use": None}
        body = {"name": pos[0], "wait": 45}
        if kv.get("stop"): body["stop"] = [s for s in kv["stop"].split(",") if s]
        if "force" in flags: body["force"] = True
        code, j = C("POST", "/start", body, t=70)
        if code != 200: return {"text": _err(code, j), "use": None}
        if j.get("status") == "refused": return {"text": "⛔ " + j.get("error", "refused"), "use": None}
        st = "ready" if j.get("healthy") else "loading (give it a few seconds)"
        sp = f" Stopped first: {', '.join(j['stopped'])}." if j.get("stopped") else ""
        return {"text": f"▶️ **{j['name']}** {j['status']} on port {j.get('port')} — {st}.{sp}\nChat with it: `/model use {j['name']}` or `/model test {j['name']} <prompt>`.", "use": None}
    if cmd in ("stop", "unload"):
        if not pos: return {"text": "Usage: `/model stop <name>`", "use": None}
        code, j = C("POST", "/stop", {"name": pos[0], "force": "force" in flags})
        return {"text": (f"⏹️ **{j['name']}** stopped." if code == 200 else _err(code, j)), "use": None}
    if cmd in ("delete", "rm", "remove"):
        if not pos: return {"text": "Usage: `/model delete <name> confirm`", "use": None}
        if "confirm" not in flags: return {"text": f"This deletes **{pos[0]}**'s file(s), env file, unit drop-in and catalog entry. Repeat with `confirm`: `/model delete {pos[0]} confirm`", "use": None}
        code, j = C("POST", "/delete", {"name": pos[0], "confirm": True})
        return {"text": (f"🗑️ **{j['name']}** deleted ({', '.join(j.get('files') or [])})." if code == 200 else _err(code, j)), "use": None}
    if cmd == "rename":
        if len(pos) != 2: return {"text": "Usage: `/model rename <name> <new-name>`", "use": None}
        code, j = C("POST", "/rename", {"name": pos[0], "new_name": pos[1]})
        return {"text": (f"✏️ **{pos[0]}** is now **{pos[1]}**." if code == 200 else _err(code, j)), "use": None}
    if cmd in ("test", "chat", "ask"):
        if len(pos) < 1: return {"text": "Usage: `/model test <name> <prompt>`", "use": None}
        prompt = " ".join(pos[1:]) or "Say hello in one short sentence."
        code, j = C("POST", "/chat", {"name": pos[0], "prompt": prompt, "max_tokens": 300}, t=70)
        if code != 200: return {"text": _err(code, j), "use": None}
        return {"text": f"**{j['name']}**: {(j.get('content') or '').strip() or '(empty)'}\n\n_[{j['ms']} ms, {j['gen_tps']} tok/s]_", "use": None}
    if cmd == "fit":
        if not pos: return {"text": "Usage: `/model fit <name>`", "use": None}
        code, j = C("GET", "/fit?" + urllib.parse.urlencode({"name": pos[0]}))
        if code != 200: return {"text": _err(code, j), "use": None}
        return {"text": (f"✅ {pos[0]} fits: needs ~{j['need_gb']} GB, {j['mem_available_gb']} GB free." if j["fits"] else f"⛔ {pos[0]}: {j.get('advice')}"), "use": None}
    if cmd in ("use", "switch", "select"):
        if not pos: return {"text": "Usage: `/model use <name>` (or `/model use auto`)", "use": None}
        if pos[0].lower() in ("auto", "default", "off", "arcis-auto"): return {"text": "Back to automatic routing.", "use": "auto"}
        code, j = C("GET", "/models")
        if code != 200: return {"text": _err(code, j), "use": None}
        m = next((x for x in j.get("models") or [] if x["instance"] == pos[0]), None)
        if not m: return {"text": f"⚠️ {pos[0]} is not an installed model (`/model list all`).", "use": None}
        if m["kind"] != "llm": return {"text": f"⚠️ {pos[0]} is a {m['kind']} model, not a chat model.", "use": None}
        note = "" if m["running"] else f" It isn't running yet; it starts on your next message if it fits (or `/model run {pos[0]}`)."
        return {"text": f"💬 This conversation now uses **{pos[0]}**.{note} `/model use auto` to switch back.", "use": pos[0]}
    return {"text": f"Unknown subcommand `{cmd}`.\n\n" + HELP, "use": None}
