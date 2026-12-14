#!/usr/bin/env python3
"""Token-gated OpenAI-compatible loopback gateway in front of the Arcis engine.

Bind: 127.0.0.1:8140  (never a public port)
Upstream: 127.0.0.1:8080  (engine /v1, used by coven-bot and arcis-botd directly;
          other local apps must come through this gateway with a per-client token)

Auth: Authorization: Bearer <token>
Tokens are stored as SHA-256 hashes only (see issue-token).
"""
from __future__ import annotations

import hashlib, http.client, json, os, sys, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOST = os.environ.get("ARCIS_GW_HOST", "127.0.0.1")
PORT = int(os.environ.get("ARCIS_GW_PORT", "8140"))
UPSTREAM = os.environ.get("ARCIS_GW_UPSTREAM", "http://127.0.0.1:8080").rstrip("/")
TOKENS_FILE = os.environ.get("ARCIS_GW_TOKENS", "/opt/arcis/openai-gateway/secrets/tokens.json")
MAX_BODY = int(os.environ.get("ARCIS_GW_MAX_BODY", str(2 * 1024 * 1024)))
TIMEOUT = int(os.environ.get("ARCIS_GW_TIMEOUT", "180"))
RATE = int(os.environ.get("ARCIS_GW_RATE", "60"))  # requests per token per minute
# stability-20261214: cap concurrent generations through the gateway; waiters give up after ARCIS_GW_QUEUE_WAIT_S -> 503 busy
GW_MAX_INFLIGHT = int(os.environ.get("ARCIS_GW_MAX_INFLIGHT", "4"))
GW_QUEUE_WAIT = float(os.environ.get("ARCIS_GW_QUEUE_WAIT_S", "30"))
_GW_SEM = threading.BoundedSemaphore(GW_MAX_INFLIGHT)

# Only these paths are proxied. Engine admin / performer / Melos routes stay off this port.
ALLOW = (
    "/health",
    "/v1/models",
    "/v1/chat/completions",
    "/v1/embeddings",
    "/v1/completions",
)

_lock = threading.Lock()
_rate: dict[str, list[float]] = {}
_cache = {"mtime": None, "rows": []}


def _load_tokens():
    try:
        st = os.stat(TOKENS_FILE)
    except OSError:
        return []
    with _lock:
        if _cache["mtime"] == st.st_mtime:
            return _cache["rows"]
        with open(TOKENS_FILE) as f:
            data = json.load(f)
        rows = data.get("tokens") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            rows = []
        _cache["mtime"] = st.st_mtime
        _cache["rows"] = rows
        return rows


def _touch(tid: str):
    # Best-effort last_used update; never writes the raw token.
    try:
        with _lock:
            with open(TOKENS_FILE) as f:
                data = json.load(f)
            rows = data.get("tokens") if isinstance(data, dict) else data
            for r in rows or []:
                if r.get("id") == tid:
                    r["last_used"] = int(time.time())
                    break
            tmp = TOKENS_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, TOKENS_FILE)
            _cache["mtime"] = os.stat(TOKENS_FILE).st_mtime
            _cache["rows"] = rows
    except Exception:
        pass


def _check_rate(tid: str) -> bool:
    now = time.time()
    with _lock:
        q = [t for t in _rate.get(tid, []) if now - t < 60]
        if len(q) >= RATE:
            _rate[tid] = q
            return False
        q.append(now)
        _rate[tid] = q
        return True


def authorize(header: str | None):
    if not header or not header.lower().startswith("bearer "):
        return None
    raw = header[7:].strip()
    if not raw or len(raw) > 200:
        return None
    digest = hashlib.sha256(raw.encode()).hexdigest()
    for row in _load_tokens():
        if not isinstance(row, dict):
            continue
        if row.get("revoked"):
            continue
        h = str(row.get("hash") or "")
        if h and hmac_cmp(h, digest):
            tid = str(row.get("id") or "?")
            if not _check_rate(tid):
                return "rate"
            return row
    return None


def hmac_cmp(a: str, b: str) -> bool:
    if len(a) != len(b):
        return False
    acc = 0
    for x, y in zip(a.encode(), b.encode()):
        acc |= x ^ y
    return acc == 0


def allowed(path: str) -> bool:
    p = path.split("?", 1)[0]
    if p in ALLOW:
        return True
    # /v1/models/{id} is fine; nothing under /v1/ except the listed prefixes.
    if p.startswith("/v1/models/"):
        return True
    return False


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Strip Authorization from the log line if a caller somehow passed it.
        msg = fmt % args
        if "Authorization" in msg or "Bearer " in msg:
            msg = "request (auth redacted)"
        sys.stderr.write("%s - %s\n" % (self.address_string(), msg))

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _busy(self):
        body = json.dumps({"error": {"message": "busy: Arcis is answering other requests; retry shortly", "type": "server_busy"}}).encode()
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", "10")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        # /health is unauthenticated so a local probe can see that the proxy is up,
        # but it does not list tokens or models.
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/"):
            return "health"
        row = authorize(self.headers.get("Authorization"))
        if row == "rate":
            self._json(429, {"error": {"message": "rate limit", "type": "rate_limit"}})
            return None
        if not row:
            self._json(401, {"error": {"message": "missing or invalid bearer token", "type": "auth"}})
            return None
        threading.Thread(target=_touch, args=(str(row.get("id") or ""),), daemon=True).start()
        return row

    def do_GET(self):
        self._proxy("GET")

    def do_POST(self):
        self._proxy("POST")

    def do_OPTIONS(self):
        # No CORS. Other apps should run on the same machine or through an SSH tunnel.
        self._json(405, {"error": {"message": "CORS is disabled; use loopback or an SSH tunnel", "type": "forbidden"}})

    def _proxy(self, method: str):
        who = self._auth()
        if who is None:
            return
        path = self.path if self.path.startswith("/") else "/" + self.path
        bare = path.split("?", 1)[0]
        if who == "health" or bare in ("/health", "/"):
            up = None
            try:
                with urllib.request.urlopen(UPSTREAM + "/health", timeout=3) as r:
                    up = json.loads(r.read().decode())
            except Exception:
                up = {"status": "down"}
            return self._json(200, {
                "status": "ok",
                "service": "arcis-openai-gateway",
                "upstream": UPSTREAM,
                "engine": up,
                "bind": f"{HOST}:{PORT}",
            })
        if not allowed(path):
            return self._json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return self._json(413, {"error": {"message": "body too large", "type": "invalid_request_error"}})
        body = self.rfile.read(n) if n > 0 else b""
        _gw_slot = False
        if method == "POST" and bare in ("/v1/chat/completions", "/v1/completions"):
            if not _GW_SEM.acquire(timeout=GW_QUEUE_WAIT):
                return self._busy()
            _gw_slot = True
        parsed = urlparse(UPSTREAM)
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=TIMEOUT)
        hdrs = {
            "Content-Type": self.headers.get("Content-Type") or "application/json",
            "User-Agent": "arcis-openai-gateway",
            "Accept": self.headers.get("Accept") or "*/*",
            "Connection": "close",
        }
        try:
            conn.request(method, path, body=body if method != "GET" else None, headers=hdrs)
            up = conn.getresponse()
            ctype = up.getheader("Content-Type") or "application/json"
            stream = "text/event-stream" in ctype or "chunked" in (up.getheader("Transfer-Encoding") or "")
            self.send_response(up.status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if not stream:
                resp = up.read()
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
            else:
                self.end_headers()
                while True:
                    chunk = up.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except Exception:
            try:
                self._json(502, {"error": {"message": "engine unreachable", "type": "server_error"}})
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
            if _gw_slot:
                _GW_SEM.release()



def main():
    if HOST not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("openai-gateway refuses to bind anywhere except loopback")
    os.makedirs(os.path.dirname(TOKENS_FILE), mode=0o700, exist_ok=True)
    if not os.path.isfile(TOKENS_FILE):
        with open(TOKENS_FILE, "w") as f:
            json.dump({"tokens": []}, f, indent=2)
            f.write("\n")
        os.chmod(TOKENS_FILE, 0o600)
    srv = ThreadingHTTPServer((HOST, PORT), H)
    srv.daemon_threads = True
    print(f"arcis-openai-gateway listening on {HOST}:{PORT} -> {UPSTREAM}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
