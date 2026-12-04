import json, urllib.request, time, base64, sys, subprocess
OUT = "/home/goji/routing-smoke-results.txt"
def log(s):
    print(s, flush=True)
    with open(OUT, "a") as f: f.write(s + "\n")
def chat(label, text, parts=None, timeout=600):
    b = {"model": "arcis-auto", "messages": [{"role": "user", "content": parts or text}], "max_tokens": 200, "stream": False}
    t0 = time.time()
    try:
        d = json.loads(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8150/v1/chat/completions", data=json.dumps(b).encode(), headers={"Content-Type": "application/json"}), timeout=timeout).read())
        rt = (d.get("arcis") or {}).get("route") or {}
        out = ((d["choices"][0]["message"].get("content")) or "").strip().replace("\n", " ")[:140]
        plan = [(s.get("kind"), s.get("model"), s.get("how")) for s in rt.get("plan") or [] if isinstance(s, dict) and s.get("model")]
        log(f"{label}: PASS {time.time()-t0:.0f}s task={rt.get('task')} model={rt.get('model')} how={rt.get('how')} fallback={rt.get('fallback')} plan={plan} :: {out}")
    except Exception as e:
        log(f"{label}: FAIL {time.time()-t0:.0f}s {e}")
png = base64.b64encode(bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360f8cfc0000003010100c9fe92ef0000000049454e44ae426082")).decode()
def run(tag):
    log(f"=== smoke {tag} {time.strftime('%Y-%m-%d %H:%M:%S %Z')} ===")
    chat("chat", "hey, how's it going?")
    chat("code", "Write a python function that reverses a string.")
    chat("image", "", parts=[{"type": "text", "text": "What is in this image?"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}}])
    chat("search", "Search the web: what is the latest stable release of the Zig language?")
    chat("orchestrate", "1. Search the web for the latest Zig release. 2. Then write a python function that parses a version string like 0.16.0. 3. Also explain briefly why MoE models run well on CPU.", timeout=1500)
def active(u): return subprocess.run(["systemctl", "is-active", u], capture_output=True, text=True).stdout.strip()
t0 = time.time()
while active("coven-improve-coder.service") in ("active", "activating", "reloading"):   # let the running job finish untouched
    if time.time() - t0 > 12 * 3600: log("gave up waiting for the improve job"); sys.exit(1)
    time.sleep(60)
time.sleep(240)     # focus release / pinned models restore
run("idle (after job)")
t1 = time.time()
while time.time() - t1 < 3 * 3600:       # next auto/queued job uses the new memory-aware scheduler: test chat during it
    if active("coven-improve-coder.service") in ("active", "activating"):
        for _ in range(60):
            try:
                urllib.request.urlopen("http://127.0.0.1:8085/health", timeout=3); break
            except Exception: time.sleep(20)
        run("DURING next improve job (new scheduler)"); break
    time.sleep(60)
else: log("no further improve job started within 3h; during-job test not run")
