#!/usr/bin/env python3
"""Offline tests for arcis-chatq: a mock engine on a free loopback port, no real models.
Run: python3 chatq/test_chatq.py"""
import json, os, socket, sys, tempfile, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

CALLS = []
class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    def log_message(self, *a): pass
    def do_GET(self):
        b = b'{"status":"ok"}' if self.path == "/health" else b'{"data":[{"id":"qwen3-4b-instruct"}]}'
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        CALLS.append(d)
        if d["model"] == "gpt-oss-20b" and os.environ.get("MOCK_BIG_DOWN") == "1":
            self.send_response(503); self.end_headers(); self.wfile.write(b'{"error":"wake refused"}'); return
        sysmsg = d["messages"][0]["content"] if d["messages"][0]["role"] == "system" else ""
        if "strict, terse reviewer" in sysmsg: text = "ISSUE: the sum is wrong."
        elif "running memory" in sysmsg: text = "- user is testing compaction"
        else: text = f"answer from {d['model']}"
        if d.get("stream"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            for w in text.split(" "):
                self.wfile.write(b"data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": w + " "}}]}).encode() + b"\n\n")
            self.wfile.write(b"data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "timings": {"predicted_per_second": 12.5, "prompt_n": 10, "predicted_n": 4}}).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            b = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": text}}], "timings": {"predicted_per_second": 11.0}}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)

def main():
    mp, gp = free_port(), free_port(); warm_p = free_port()
    tmp = tempfile.mkdtemp(prefix="chatq-test-")
    os.environ.update(CHATQ_PORT=str(gp), CHATQ_ENGINE=f"http://127.0.0.1:{mp}", CHATQ_STATE=tmp,
                      CHATQ_BIG_WARM_URL=f"http://127.0.0.1:{mp}/health", CHATQ_CATALOG="/nonexistent",
                      CHATQ_CTX_HIGH="200", CHATQ_CTX_LOW="80")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import arcis_chatq as Q
    ms = ThreadingHTTPServer(("127.0.0.1", mp), Mock); threading.Thread(target=ms.serve_forever, daemon=True).start()
    gs = ThreadingHTTPServer(("127.0.0.1", gp), Q.H); threading.Thread(target=gs.serve_forever, daemon=True).start()
    G = f"http://127.0.0.1:{gp}"
    def post(path, body, raw=False):
        r = urllib.request.urlopen(urllib.request.Request(G + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}), timeout=30)
        return r.read().decode() if raw else json.loads(r.read())
    n = 0
    def ok(cond, what):
        nonlocal n; n += 1
        print(("ok  " if cond else "FAIL") + f" {n} {what}"); assert cond, what
    # 1 routing
    ok(Q.classify("hi")["hard"] is False, "greeting is easy")
    ok(Q.classify("Prove that sqrt(2) is irrational")["hard"], "proof is hard")
    r = post("/route", {"text": "Write a Python function that parses ISO dates and add tests"})
    ok(r["model"] == "gpt-oss-20b" and r["tier"] == "big", "hard prompt routes big when warm")
    r = post("/route", {"text": "thanks!"}); ok(r["model"] == "qwen3-4b-instruct", "easy routes small")
    r = post("/route", {"text": "hello", "think": "on"}); ok(r["model"] == "gpt-oss-20b" and r["think"] == "on", "think=on forces big+high")
    r = post("/route", {"text": "Prove it", "model": "arcis-fast"}); ok(r["model"] == "qwen3-4b-instruct", "arcis-fast stays small")
    # 2 streaming passthrough with route meta + stats chunk
    CALLS.clear()
    s = post("/v1/chat/completions", {"model": "arcis-auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}, raw=True)
    evs = [json.loads(l[5:]) for l in s.split("\n") if l.startswith("data: {")]
    ok(evs[0]["arcis"]["route"]["model"] == "qwen3-4b-instruct", "first SSE chunk carries the route")
    ok("".join((e["choices"][0]["delta"].get("content") or "") for e in evs if e.get("choices")).strip() == "answer from qwen3-4b-instruct", "content streamed through")
    ok(s.rstrip().endswith("data: [DONE]") and any((e.get("arcis") or {}).get("done") for e in evs), "done chunk + [DONE]")
    ok("Arcis" in CALLS[-1]["messages"][0]["content"] or not Q.persona(), "persona injected for arcis-auto")
    # 3 thinking kwargs for big
    CALLS.clear(); post("/v1/chat/completions", {"model": "arcis-think", "messages": [{"role": "user", "content": "x"}]})
    ok(CALLS[-1]["chat_template_kwargs"]["reasoning_effort"] == "high" and CALLS[-1]["max_tokens"] >= 3000, "think on -> effort high, budget 3000")
    # 4 answer check (non-stream + stream)
    d = post("/v1/chat/completions", {"model": "arcis-auto", "messages": [{"role": "user", "content": "what is 2+2"}], "arcis": {"check": True}})
    ok(d["arcis"]["check"]["ok"] is False and "Second check" in d["choices"][0]["message"]["content"], "check issue appended (non-stream)")
    s = post("/v1/chat/completions", {"model": "arcis-auto", "stream": True, "messages": [{"role": "user", "content": "what is 2+2"}], "arcis": {"check": True}}, raw=True)
    ok('"check"' in s and "Second check" in s, "check chunk in stream")
    # 5 big refused -> small fallback
    os.environ["MOCK_BIG_DOWN"] = "1"
    d = post("/v1/chat/completions", {"model": "arcis-think", "messages": [{"role": "user", "content": "x"}]})
    ok(d["arcis"]["route"]["model"] == "qwen3-4b-instruct" and "fallback" in d["arcis"]["route"], "big 503 -> answered by small")
    os.environ["MOCK_BIG_DOWN"] = "0"
    # 6 explicit model passthrough
    CALLS.clear(); d = post("/v1/chat/completions", {"model": "qwen3-4b-instruct", "messages": [{"role": "user", "content": "x"}]})
    ok(CALLS[-1]["model"] == "qwen3-4b-instruct" and d["arcis"]["route"]["tier"] == "explicit", "explicit model passthrough")
    # 7 compaction: truncate first, summary in background, then summary used
    long = [{"role": "system", "content": "sys"}]
    for i in range(12): long += [{"role": "user", "content": f"question {i} " + "word " * 60}, {"role": "assistant", "content": f"reply {i} " + "text " * 60}]
    long.append({"role": "user", "content": "latest?"})
    c1 = post("/compact", {"messages": long, "key": "conv-1"})
    ok(c1["compacted"] and c1["mode"] == "truncate" and c1["messages"][-1]["content"] == "latest?", "over budget, no summary yet -> truncate, last user kept")
    for _ in range(50):
        if os.path.exists(os.path.join(tmp, "summaries", "conv-1.json")): break
        time.sleep(0.1)
    c2 = post("/compact", {"messages": long, "key": "conv-1"})
    ok(c2["mode"] == "summary" and "testing compaction" in c2["messages"][0]["content"], "background summary used next turn")
    ok(c2["history_tokens_after"] < c1["history_tokens"], "history shrank")
    c3 = post("/compact", {"messages": long[:3] + [{"role": "user", "content": "short"}], "key": "conv-1"})
    ok(c3["compacted"] is False, "short history untouched")
    h = json.loads(urllib.request.urlopen(G + "/health").read()); ok(h["status"] == "ok" and h["engine"], "health")
    st = json.loads(urllib.request.urlopen(G + "/stats").read()); ok(st["requests"] >= 5, "stats recorded")
    print(f"all {n} passed")
    gs.shutdown(); ms.shutdown()

if __name__ == "__main__":
    main()
