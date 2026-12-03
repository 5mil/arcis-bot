#!/usr/bin/env python3
"""Integration test for arcis-botd track F failover + sessions purge routes (loopback only, temp hearth).
usage: test_failover.py /path/to/arcis-botd"""
import json, os, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
BIN = sys.argv[1]
STATE = {"primary_delay": 0.0, "primary_up": True, "fallback_up": True}
def mk(name):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _ok(self): return STATE["primary_up"] if name == "primary" else STATE["fallback_up"]
        def do_GET(self):
            if not self._ok(): self.send_response(503); self.end_headers(); return
            self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"ok"}')
        def do_POST(self):
            n = int(self.headers.get("content-length") or 0); self.rfile.read(n)
            if not self._ok(): self.send_response(503); self.end_headers(); return
            if name == "primary" and STATE["primary_delay"]: time.sleep(STATE["primary_delay"])
            b = json.dumps({"choices": [{"message": {"role": "assistant", "content": f"hi from {name}"}}]}).encode()
            self.send_response(200); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
    return H
servers = [ThreadingHTTPServer(("127.0.0.1", p), mk(n)) for p, n in ((18901, "primary"), (18902, "fallback"))]
for s in servers: threading.Thread(target=s.serve_forever, daemon=True).start()
hearth = tempfile.mkdtemp(prefix="botd-test-")
json.dump([{"id": "m1", "t": 1, "text": "Owner likes green tea"}], open(os.path.join(hearth, "memory.json"), "w"))
env = dict(os.environ, ARCIS_HEARTH=hearth, ARCIS_ENGINE="http://127.0.0.1:18901", ARCIS_ENGINE_FALLBACK="http://127.0.0.1:18902",
           ARCIS_ENGINE_LABEL="pc", ARCIS_ENGINE_FALLBACK_LABEL="vps", ARCIS_BOT_PORT="18131", ARCIS_ROUTINES="off", ARCIS_ENGINE_MAX_INFLIGHT="1")
p = subprocess.Popen([BIN], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
B = "http://127.0.0.1:18131"
def req(method, path, body=None, timeout=30):
    r = urllib.request.Request(B + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                               headers={"content-type": "application/json"} if body is not None else {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as x: return x.status, json.loads(x.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
fails = 0
def check(name, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + name); fails += 0 if cond else 1
try:
    for _ in range(50):
        try: req("GET", "/health", timeout=1); break
        except Exception: time.sleep(0.1)
    c, h = req("GET", "/health"); check("health has labels", h.get("engine_label") == "pc" and h.get("fallback_label") == "vps" and h.get("fallback") is True)
    c, j = req("POST", "/chat", {"session": "a-owner-main", "message": "hello"}); check("primary answers", c == 200 and j.get("answered_by") == "pc" and "primary" in j["reply"])
    STATE["primary_up"] = False
    c, j = req("POST", "/chat", {"session": "m-bob-main", "message": "hello", "memory": False}); check("primary down -> fallback", c == 200 and j.get("answered_by") == "vps")
    STATE["fallback_up"] = False
    c, j = req("POST", "/chat", {"session": "m-bob-main", "message": "tea?", "memory": False})
    check("both down -> library", c == 200 and j.get("answered_by") == "library")
    check("library hides owner memory from members", "green tea" not in j.get("reply", ""))
    c, j = req("POST", "/chat", {"session": "a-owner-main", "message": "green tea?"})
    check("library shows owner memory to admin", j.get("answered_by") == "library" and "green tea" in j.get("reply", ""))
    STATE.update(primary_up=True, fallback_up=True, primary_delay=3.0)
    out = {}
    def slow(): out["a"] = req("POST", "/chat", {"session": "a-owner-x", "message": "slow"})
    t = threading.Thread(target=slow); t.start(); time.sleep(0.8)
    c, j = req("POST", "/chat", {"session": "a-owner-y", "message": "quick"}); t.join()
    check("load-aware: busy primary -> fallback", j.get("answered_by") == "vps" and out["a"][1].get("answered_by") == "pc")
    STATE["primary_delay"] = 0
    req("POST", "/chat", {"session": "m-bob-x-main", "message": "hi", "memory": False})
    c, j = req("GET", "/sessions"); s = j.get("sessions", [])
    check("list sessions", "m-bob-main" in s and "m-bob-x-main" in s and "a-owner-main" in s)
    check("library reply not saved", len(req("GET", "/sessions/m-bob-main")[1]["messages"]) == 2)
    c, j = req("DELETE", "/sessions/m-bob-main"); check("delete session", c == 200 and j.get("deleted") is True)
    c, j = req("DELETE", "/sessions/m-bob-main"); check("delete again -> 404", c == 404)
    c, j = req("DELETE", "/sessions/..%2Fmemory"); check("traversal refused", c == 400)
    check("memory.json intact", os.path.exists(os.path.join(hearth, "memory.json")))
finally:
    p.terminate(); p.wait(5)
    for s in servers: s.shutdown()
    subprocess.run(["rm", "-rf", hearth])
print("failover tests:", "OK" if not fails else f"{fails} FAILED"); sys.exit(1 if fails else 0)
