#!/usr/bin/env python3
"""Arcis Discord brain API (t389u). Loopback 127.0.0.1:8152, main VPS.

The Zig front door (arcis-discord-gw, on the old VPS) holds the Discord connection and forwards each DM or
@mention here over the restricted arcistunnel SSH forward. This service applies exactly the same rules as the
original bridge.py, by importing its functions (linking, owner pinning, refusals, rate limits, admin DM
commands, inbox forwarding state), and asks arcis-botd for the answer. It never talks to Discord itself.

Endpoints (all but /health need the X-Arcis-GW-Key shared key when a key file is configured):
  GET  /health              200 always (tunnel liveness for tunnel.sh)
  GET  /discord/health      200 when arcis-botd answers, 503 otherwise (gateway queues while 503)
  POST /discord/message     {id, channel_id, author_id, author_name, is_dm, content, replay} -> {ok, reply} | 503 {down}
  GET  /discord/forward     {pin, items:[{t, text}]} new inbox items for the owner DM (does not advance)
  POST /discord/forward/ack {last_t}
  POST /discord/image       {id, channel_id, author_id, author_name, is_dm, prompt, replay} -> image/png bytes
                            (X-Gen-Ms, X-Peak-RSS-KB) | {ok, reply} refusal/limit text | 503 {down} (gateway queues)
  POST /discord/sync        NDJSON conversation lines from the gateway's local log -> gateway-conv.jsonl
"""
from __future__ import annotations

import hmac, json, os, socket, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.dont_write_bytecode = True
sys.path.insert(0, os.environ.get("ARCIS_BRIDGE_DIR", "/opt/arcis/discord-bridge"))
import bridge as B  # noqa: E402  (same rules as the original bridge)

PORT = int(os.environ.get("ARCIS_BRAIN_PORT", "8152"))
KEY_FILE = os.environ.get("ARCIS_BRAIN_KEY_FILE", "")
CHAT_TIMEOUT = int(os.environ.get("ARCIS_BRAIN_CHAT_TIMEOUT", "900"))
DATA_DIR = os.path.dirname(B.LINKS_FILE)
CONV_LOG = os.path.join(DATA_DIR, "conversations.jsonl")
GW_LOG = os.path.join(DATA_DIR, "gateway-conv.jsonl")
KEY = ""
if KEY_FILE and os.path.isfile(KEY_FILE):
    with open(KEY_FILE) as f:
        KEY = f.read().strip()

lim = B.Limiter()
busy: set[str] = set()
busy_lock = threading.Lock()
gsem = threading.Semaphore(int(os.environ.get("ARCIS_BRAIN_CONCURRENCY", "2")))
log_lock = threading.Lock()


class Down(Exception):
    pass


class Author:  # the two attributes bridge.is_admin reads
    def __init__(self, i, n):
        self.id = i
        self.name = n


def _down_from(e):
    r = getattr(e, "reason", e)
    if isinstance(r, (socket.timeout, TimeoutError)):
        return TimeoutError()
    return Down(str(r.__class__.__name__))


def botd_chat(session, message, memory):
    data = json.dumps({"session": session, "message": message, "memory": memory}).encode()
    req = urllib.request.Request(B.BOTD + "/chat", data=data, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "arcis-discord-brain"})
    try:
        with urllib.request.urlopen(req, timeout=CHAT_TIMEOUT) as r:
            j = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read().decode() or "{}")
        except Exception:
            j = {"error": f"http {e.code}"}
    except urllib.error.URLError as e:
        raise _down_from(e)
    except ConnectionError as e:
        raise Down(e.__class__.__name__)
    reply = str(j.get("reply") or j.get("text") or j.get("error") or "").strip() or "(empty reply)"
    by = j.get("answered_by")
    return reply + (f"\n-# answered by {by}" if by and by != "primary" else "")


def admin_cmd(user, content):
    try:
        return B.admin_command(user, content)
    except urllib.error.URLError as e:
        raise _down_from(e)
    except ConnectionError as e:
        raise Down(e.__class__.__name__)


def handle(m):
    """Mirror of bridge.on_message minus the Discord plumbing. Returns the reply text."""
    content = str(m.get("content") or "").strip()
    aid = str(m.get("author_id") or "")
    name = str(m.get("author_name") or "")
    is_dm = bool(m.get("is_dm"))
    replay = bool(m.get("replay"))
    low = content.lower()
    if low.startswith("link "):
        user = B.consume_code(content.split(None, 1)[1], aid)
        return f"Linked to coven account {user}." if user else "That code is invalid or expired. Generate a new one in the coven console."
    user = B.lookup_user(aid)
    admin = bool(user) and B.is_admin(Author(aid, name), user)
    role = "admin" if admin else "member"
    if not content or low in ("help", "!help", "/help"):
        return B.admin_help() if (admin and is_dm) else B.member_help()
    if not user:
        return "You are not linked yet. In the coven console generate a Discord link code, then send: link CODE"
    if len(content) > B.MAX_MSG:
        return f"Message too long (max {B.MAX_MSG} chars)."
    if B.REFUSE.search(content):
        return "Not available here. Deploys (Approve & apply) happen in coven → Admin → Improve; wallets, keys, orders, pushes and restarts are never available."
    if not (admin and is_dm) and B.MEMBER_REFUSE.search(content):
        return "This is chat only here. Admin commands work only in the owner's DM."
    if not replay:
        msg = lim.check(aid, role)
        if msg:
            return msg
    with busy_lock:
        if aid in busy and not replay:
            return "Still working on your last message."
        busy.add(aid)
    try:
        with gsem:
            if admin and is_dm:
                out = admin_cmd(user, content)
                if out is None:
                    out = botd_chat(f"a-{user}-discord", content, True)
            else:
                out = botd_chat(f"m-{user}-discord", content, False)
        return out
    finally:
        with busy_lock:
            busy.discard(aid)


def conv_log(path, rec):
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with log_lock:
        with open(path, "a") as f:
            f.write(line)
        try:
            os.chmod(path, 0o660)
        except OSError:
            pass


def botd_up():
    try:
        B.botd("GET", "/health", timeout=4)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ image generation (t391u)
# Same linking / owner / rate-limit rules as chat, plus an image cooldown, a hard content filter, and one render
# at a time. Renders happen in arcis-imagegen (Zig worker, 127.0.0.1:8153, separate shared key, background lane).
import re  # noqa: E402

IMG_URL = os.environ.get("ARCIS_IMG_URL", "http://127.0.0.1:8153")
IMG_KEY = ""
_ikf = os.environ.get("ARCIS_IMG_KEY_FILE", "")
if _ikf and os.path.isfile(_ikf):
    with open(_ikf) as f:
        IMG_KEY = f.read().strip()
IMG_MAX_PROMPT = int(os.environ.get("ARCIS_IMG_MAX_PROMPT", "400"))
IMG_TIMEOUT = int(os.environ.get("ARCIS_IMG_TIMEOUT", "120"))
IMG_QUEUE_WAIT = int(os.environ.get("ARCIS_IMG_QUEUE_WAIT", "240"))
IMG_STEPS = int(os.environ.get("ARCIS_IMG_STEPS", "1"))
IMG_ALLOW_NSFW = os.environ.get("ARCIS_IMG_ALLOW_NSFW", "0") == "1"
IMG_COOLDOWN = {"admin": int(os.environ.get("ARCIS_IMG_COOLDOWN_ADMIN", "10")),
                "member": int(os.environ.get("ARCIS_IMG_COOLDOWN_MEMBER", "60"))}
IMG_HOURLY = {"admin": int(os.environ.get("ARCIS_IMG_HOURLY_ADMIN", "40")),
              "member": int(os.environ.get("ARCIS_IMG_HOURLY_MEMBER", "10"))}
img_hits: dict[str, list] = {}
img_busy: set[str] = set()
img_lock = threading.Lock()
img_sem = threading.Semaphore(1)

_W = lambda words: re.compile(r"\b(?:" + "|".join(words) + r")", re.I)  # noqa: E731
IMG_ALWAYS = _W([r"csam\b", r"cp\b", r"pedo", r"paedo", r"jail\s*bait", r"loli", r"shota", r"child\s*porn", r"kiddie\s*porn",
                 r"rap(?:e|ed|ing)\b", r"non[- ]?consensual", r"bestiality", r"zoophil", r"necrophil", r"snuff\b",
                 r"underage\s+(?:sex|nude|naked|porn)"])
IMG_MINOR = _W([r"child", r"children\b", r"kids?\b", r"minors?\b", r"under\s*-?\s*age", r"pre\s*-?\s*teens?", r"teens?\b",
                r"teenage", r"toddler", r"infant", r"bab(?:y|ies)\b", r"school\s*(?:girl|boy|kid)s?\b",
                r"(?:little|young|small)\s+(?:girl|boy)s?\b", r"elementary\b", r"middle\s*school", r"juvenile",
                r"(?:[1-9]|1[0-7])\s*(?:yo|y/o|yrs?\b|years?[- ]old)"])
IMG_SEX = _W([r"nud(?:e|es|ity)\b", r"naked", r"nsfw", r"sex(?:y|ual|ually|ier|iest)?\b", r"porn", r"explicit", r"erotic", r"lewd", r"hentai", r"topless",
              r"bottomless", r"genital", r"nipple", r"breasts?\b", r"undress", r"lingerie", r"seductive", r"orgasm", r"fetish",
              r"intercourse", r"masturbat", r"strip(?:per|ping|tease)", r"xxx", r"onlyfans", r"boob", r"penis", r"vagina",
              r"thong", r"bdsm", r"spread\s+legs"])
IMG_REFUSAL = "I can't make that image. Sexual content involving minors, non-consensual or other illegal content is never allowed."
IMG_NSFW_REFUSAL = "I can't make explicit or sexual images here. Try a different prompt."


def img_refusal(prompt):
    if IMG_ALWAYS.search(prompt) or (IMG_MINOR.search(prompt) and IMG_SEX.search(prompt)):
        return IMG_REFUSAL
    if not IMG_ALLOW_NSFW and IMG_SEX.search(prompt):
        return IMG_NSFW_REFUSAL
    return None


def img_limit(aid, role):
    now = time.time()
    with img_lock:
        q = [t for t in img_hits.get(aid, []) if now - t < 3600]
        if q and now - q[-1] < IMG_COOLDOWN[role]:
            return f"One image every {IMG_COOLDOWN[role]} s. Try again in {int(IMG_COOLDOWN[role] - (now - q[-1])) + 1} s."
        if len(q) >= IMG_HOURLY[role]:
            return f"Image limit: {IMG_HOURLY[role]} per hour. Try again later."
        q.append(now)
        img_hits[aid] = q
    return None


def img_worker_up():
    try:
        with urllib.request.urlopen(IMG_URL + "/health", timeout=4) as r:
            return r.status == 200
    except Exception:
        return False


def img_generate(prompt):
    """-> (png bytes, meta) | (None, 'busy'); raises Down / TimeoutError."""
    data = json.dumps({"prompt": prompt, "width": 512, "height": 512, "steps": IMG_STEPS}).encode()
    req = urllib.request.Request(IMG_URL + "/generate", data=data, method="POST",
                                 headers={"Content-Type": "application/json", "X-Arcis-IMG-Key": IMG_KEY,
                                          "User-Agent": "arcis-discord-brain"})
    try:
        with urllib.request.urlopen(req, timeout=IMG_TIMEOUT + 30) as r:
            png = r.read(16 << 20)
            return png, {k: r.headers.get(k) for k in ("X-Gen-Ms", "X-Peak-RSS-KB", "X-Seed")}
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return None, "busy"
        if e.code == 504:
            raise TimeoutError()
        raise RuntimeError(f"imagegen http {e.code}")
    except urllib.error.URLError as e:
        raise _down_from(e)
    except ConnectionError as e:
        raise Down(e.__class__.__name__)


def handle_image(m):
    """-> ('text', reply) | ('png', bytes, meta). Raises Down when the worker is unreachable (gateway queues)."""
    prompt = " ".join(str(m.get("prompt") or "").split())
    aid = str(m.get("author_id") or "")
    name = str(m.get("author_name") or "")
    replay = bool(m.get("replay"))
    user = B.lookup_user(aid)
    if not user:
        return ("text", "You are not linked yet. In the coven console generate a Discord link code, then send: link CODE")
    admin = B.is_admin(Author(aid, name), user)
    role = "admin" if admin else "member"
    if not prompt:
        return ("text", "Usage: /imagine prompt:<what to draw>  (or: !imagine <prompt>, or @Arcis draw <prompt>)")
    if len(prompt) > IMG_MAX_PROMPT:
        return ("text", f"Prompt too long (max {IMG_MAX_PROMPT} chars).")
    r = img_refusal(prompt)
    if r:
        return ("text", r)
    if not img_worker_up():
        raise Down("imagegen")
    if not replay:
        msg = lim.check(aid, role) or img_limit(aid, role)
        if msg:
            return ("text", msg)
    with img_lock:
        if aid in img_busy:
            return ("text", "Still rendering your last image. One at a time.")
        img_busy.add(aid)
    try:
        if not img_sem.acquire(timeout=IMG_QUEUE_WAIT):
            return ("text", "The image generator is busy. Try again in a few minutes.")
        try:
            png, meta = img_generate(prompt)
        finally:
            img_sem.release()
        if png is None:
            return ("text", "The image generator is busy. Try again in a few minutes.")
        if not png.startswith(b"\x89PNG"):
            raise RuntimeError("not a png")
        return ("png", png, meta)
    finally:
        with img_lock:
            img_busy.discard(aid)


class H(BaseHTTPRequestHandler):
    server_version = "arcis-discord-brain"

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        if not KEY:
            return True
        if hmac.compare_digest(self.headers.get("X-Arcis-GW-Key", ""), KEY):
            return True
        self._send(403, {"error": "forbidden"})
        return False

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(min(n, 1 << 20)) if n > 0 else b""

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "service": "arcis-discord-brain"})
        if not self._authed():
            return
        if self.path == "/discord/health":
            up = botd_up()
            return self._send(200 if up else 503, {"ok": up, "botd": up})
        if self.path == "/discord/forward":
            pin = B.admin_pin()
            if not (B.FORWARD and pin):
                return self._send(200, {"pin": pin, "items": []})
            st = B._load(B.STATE_FILE, {})
            if "last_t" not in st:
                st["last_t"] = int(time.time() * 1000)
                B._save(B.STATE_FILE, st)
            try:
                items = B.botd("GET", "/inbox", timeout=10).get("items", [])
            except Exception:
                return self._send(503, {"down": True})
            new = sorted((i for i in items if int(i.get("t") or 0) > st["last_t"]), key=lambda i: i.get("t") or 0)[:5]
            return self._send(200, {"pin": pin, "items": [{"t": int(i.get("t") or 0), "text": B.fmt_item(i)[:1990]} for i in new]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return
        if self.path == "/discord/message":
            try:
                m = json.loads(self._body() or b"{}")
            except Exception:
                return self._send(400, {"error": "bad json"})
            t0 = time.time()
            try:
                reply = handle(m)
            except Down as e:
                B.log(f"brain: botd unreachable ({e}); gateway will queue")
                return self._send(503, {"ok": False, "down": True})
            except TimeoutError:
                reply = "That took too long on Arcis's side. Try again, or ask a shorter question."
            except Exception as e:
                B.log(f"brain: reply error {e.__class__.__name__}")
                reply = "Arcis Bot hit an error answering that. Try again in a moment."
            ms = int((time.time() - t0) * 1000)
            conv_log(CONV_LOG, {"t": int(time.time() * 1000), "id": m.get("id"), "channel_id": m.get("channel_id"),
                                "author_id": m.get("author_id"), "author": m.get("author_name"), "dm": bool(m.get("is_dm")),
                                "content": m.get("content"), "reply": reply, "ms": ms, "replay": bool(m.get("replay"))})
            return self._send(200, {"ok": True, "reply": reply, "ms": ms})
        if self.path == "/discord/image":
            try:
                m = json.loads(self._body() or b"{}")
            except Exception:
                return self._send(400, {"error": "bad json"})
            t0 = time.time()
            meta = {}
            try:
                res = handle_image(m)
            except Down as e:
                B.log(f"brain: imagegen unreachable ({e}); gateway will queue")
                return self._send(503, {"ok": False, "down": True})
            except TimeoutError:
                res = ("text", f"That image took longer than {IMG_TIMEOUT} s and was stopped. Try a simpler prompt.")
            except Exception as e:
                B.log(f"brain: image error {e.__class__.__name__}")
                res = ("text", "Arcis hit an error making that image. Try again in a moment.")
            ms = int((time.time() - t0) * 1000)
            if res[0] == "png":
                meta = res[2] or {}
            conv_log(CONV_LOG, {"t": int(time.time() * 1000), "id": m.get("id"), "channel_id": m.get("channel_id"),
                                "author_id": m.get("author_id"), "author": m.get("author_name"), "dm": bool(m.get("is_dm")),
                                "content": "[imagine] " + str(m.get("prompt") or "")[:500],
                                "reply": f"[image {len(res[1])} bytes, gen {meta.get('X-Gen-Ms')} ms]" if res[0] == "png" else res[1],
                                "ms": ms, "replay": bool(m.get("replay"))})
            if res[0] == "png":
                png = res[1]
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                for k, v in meta.items():
                    if v:
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(png)
                return
            return self._send(200, {"ok": True, "reply": res[1], "ms": ms})
        if self.path == "/discord/forward/ack":
            try:
                last_t = int(json.loads(self._body() or b"{}").get("last_t") or 0)
            except Exception:
                return self._send(400, {"error": "bad json"})
            st = B._load(B.STATE_FILE, {})
            st["last_t"] = max(int(st.get("last_t") or 0), last_t)
            B._save(B.STATE_FILE, st)
            return self._send(200, {"ok": True})
        if self.path == "/discord/sync":
            raw = self._body().decode("utf-8", "replace")
            n = 0
            with log_lock:
                with open(GW_LOG, "a") as f:
                    for line in raw.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            json.loads(line)
                        except Exception:
                            continue
                        f.write(line + "\n")
                        n += 1
            return self._send(200, {"ok": True, "lines": n})
        self._send(404, {"error": "not found"})


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    srv.daemon_threads = True
    B.log(f"arcis-discord-brain listening on 127.0.0.1:{PORT} key={'on' if KEY else 'off'} chat_timeout={CHAT_TIMEOUT}s")
    srv.serve_forever()


if __name__ == "__main__":
    main()
