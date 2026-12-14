#!/usr/bin/env python3
# stability-20261214 load test v2: realistic burst of 6 + stress burst of 10, hourly swap started the way coven does
# (runuser -u coven -- sudo -n systemctl start llama@gpt-oss-20b), keep-warm race, and 8B recovery after gpt-oss unloads.
# Never touches coven itself or the improve queue.
import json, subprocess, threading, time, urllib.request, urllib.error, sys, os
OUT = sys.argv[1]; os.makedirs(OUT, exist_ok=True)
CHATQ = "http://127.0.0.1:8150"; T0 = time.time(); START_ISO = time.strftime("%Y-%m-%d %H:%M:%S")
samples = []; stop_s = threading.Event(); results = []; events = []
def meminfo():
    d = {}
    for l in open("/proc/meminfo"):
        k, v = l.split(":"); d[k] = int(v.split()[0]) / 1048576
    return d
def rss_sum():
    tot = 0
    for p in os.listdir("/proc"):
        if not p.isdigit(): continue
        try:
            if b"llama-server" not in open(f"/proc/{p}/cmdline", "rb").read(): continue
            for l in open(f"/proc/{p}/status"):
                if l.startswith("VmRSS:"): tot += int(l.split()[1]); break
        except Exception: pass
    return tot / 1048576
def sampler():
    while not stop_s.is_set():
        m = meminfo(); samples.append({"t": round(time.time() - T0, 1), "avail": round(m["MemAvailable"], 2), "used": round(m["MemTotal"] - m["MemAvailable"], 2), "rss": round(rss_sum(), 2), "swap": round(m["SwapTotal"] - m["SwapFree"], 2)})
        time.sleep(0.5)
def log(*a):
    line = f"[{time.time() - T0:7.1f}s] " + " ".join(str(x) for x in a); events.append(line); print(line, flush=True)
def sh(*c, t=200): return subprocess.run(list(c), capture_output=True, text=True, timeout=t)
def active(u): return sh("systemctl", "is-active", u).stdout.strip()
def healthy(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r: return r.status == 200
    except Exception: return False
def chat(phase, model, text, max_tokens=100, timeout=400):
    t = time.time(); rec = {"phase": phase, "req": model}
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": text}], "max_tokens": max_tokens}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(CHATQ + "/v1/chat/completions", data=body, headers={"Content-Type": "application/json"}), timeout=timeout) as r:
            d = json.loads(r.read()); rt = (d.get("arcis") or {}).get("route") or {}
            rec.update(code=200, model=d.get("model") or rt.get("model"), fallback=bool(rt.get("fallback")))
    except urllib.error.HTTPError as e: rec.update(code=e.code, err=e.read(200).decode("utf-8", "replace")[:160])
    except Exception as e: rec.update(code=0, err=f"{e.__class__.__name__}: {e}"[:160])
    rec["secs"] = round(time.time() - t, 2); results.append(rec)
def burst(phase, specs):
    th = [threading.Thread(target=chat, args=(phase,) + s) for s in specs]
    for x in th: x.start()
    return th
def queue():
    try:
        with urllib.request.urlopen(CHATQ + "/queue", timeout=5) as r: return json.loads(r.read())
    except Exception as e: return {"err": str(e)}
EASY = ["Give me one tip for better sleep.", "Name three colours of the sea.", "What is a haiku? One line.", "Say something kind in ten words.", "Explain a mutex in one sentence.", "What is 17 times 3? Just the number.", "Suggest a name for a cat.", "One fun fact about owls.", "Name a prime number above 50.", "Give a word that rhymes with blue."]
HARD = "Prove step by step that the square root of 2 is irrational, then discuss edge cases, invariants and a rigorous proof structure."
def six(): return [("arcis-fast", EASY[0]), ("arcis-fast", EASY[1]), ("arcis-fast", EASY[2]), ("arcis-auto", EASY[3]), ("arcis-task", EASY[4]), ("arcis-task", EASY[5])]
def ten(): return [("arcis-fast", EASY[i]) for i in range(7)] + [("arcis-task", EASY[7]), ("arcis-task", EASY[8]), ("arcis-auto", EASY[9])]
threading.Thread(target=sampler, daemon=True).start()
B8 = ("dolphin-x1-8b", "hermes-3-8b")
def both8(): return all(active(f"llama@{u}") == "active" for u in B8) and healthy(8204) and healthy(8209)
log("start", {u: active(f"llama@{u}") for u in B8 + ("gpt-oss-20b",)})
# 0: if gpt-oss is up, unload it (the way the hourly job ends) and time the 8B return by modelhub keep-warm
if active("llama@gpt-oss-20b") in ("active", "activating"):
    sh("runuser", "-u", "coven", "--", "sudo", "-n", "/usr/bin/systemctl", "stop", "llama@gpt-oss-20b"); log("gpt-oss stopped (coven-user stop)")
    t = time.time()
    while time.time() - t < 300 and not both8(): time.sleep(3)
    back = round(time.time() - t, 1); log("8B models back after gpt-oss unload:", both8(), "in", back, "s")
else: back = None
# A: realistic burst of 6, 8B models warm
th = burst("A6", six()); [x.join() for x in th]; log("A6 done")
# B: stress burst of 10
th = burst("B10", ten()); [x.join() for x in th]; log("B10 done", queue().get("served"))
# C: hourly swap started as coven does, with 6 chats in flight, plus a forced keep-warm start of Hermes
th = burst("C6-swap", six()); time.sleep(1)
r = sh("runuser", "-u", "coven", "--", "sudo", "-n", "/usr/bin/systemctl", "start", "llama@gpt-oss-20b"); log("coven-style start gpt-oss-20b rc", r.returncode, "->", active("llama@gpt-oss-20b"))
log("after start: dolphin", active("llama@dolphin-x1-8b"), "hermes", active("llama@hermes-3-8b"))
time.sleep(3); r3 = sh("systemctl", "start", "llama@hermes-3-8b"); race = active("llama@hermes-3-8b"); log("forced hermes start while gpt-oss loading ->", race)
t = time.time()
while time.time() - t < 240 and not healthy(8181): time.sleep(2)
gl = round(time.time() - t, 1); log("gpt-oss healthy", healthy(8181), "after", gl, "s")
[x.join() for x in th]
hard = threading.Thread(target=chat, args=("D-hard", "arcis-think", HARD, 60, 300)); hard.start()
th = burst("D6-gptoss-up", six())
time.sleep(100)
kw = {u: active(f"llama@{u}") for u in B8}; log("8B while gpt-oss up:", kw)
[x.join() for x in th]; hard.join(); log("D done")
# E: unload gpt-oss (hourly job end) -> 8B must come back by modelhub keep-warm; chats keep flowing
sh("runuser", "-u", "coven", "--", "sudo", "-n", "/usr/bin/systemctl", "stop", "llama@gpt-oss-20b"); log("gpt-oss stopped")
th = burst("E6-unloading", six())
t = time.time()
while time.time() - t < 300 and not both8(): time.sleep(3)
back2 = round(time.time() - t, 1); log("8B back:", both8(), "after", back2, "s")
[x.join() for x in th]
th = burst("F6", six()); [x.join() for x in th]
th = burst("F10", ten()); [x.join() for x in th]
time.sleep(5); stop_s.set()
kern = sh("journalctl", "-k", "--since", START_ISO, "--no-pager").stdout
oom = [l for l in kern.splitlines() if "oom" in l.lower() or "out of memory" in l.lower()]
eo = [l for l in sh("journalctl", "-u", "earlyoom", "--since", START_ISO, "--no-pager").stdout.splitlines() if "sending" in l.lower() or "kill" in l.lower()]
by = {}
for r in results:
    b = by.setdefault(r["phase"], {"n": 0, "ok": 0, "busy503": 0, "e502": 0, "other": 0, "secs": [], "fallback": 0})
    b["n"] += 1; b["secs"].append(r["secs"])
    if r.get("code") == 200: b["ok"] += 1; b["fallback"] += 1 if r.get("fallback") else 0
    elif r.get("code") == 503: b["busy503"] += 1
    elif r.get("code") == 502: b["e502"] += 1
    else: b["other"] += 1
for b in by.values():
    s = sorted(b.pop("secs")); b["p50_s"] = s[len(s) // 2]; b["max_s"] = s[-1]
summ = {"duration_s": round(time.time() - T0, 1), "min_avail_gb": min(x["avail"] for x in samples), "peak_used_gb": max(x["used"] for x in samples), "peak_llama_rss_gb": max(x["rss"] for x in samples),
        "peak_swap_gb": max(x["swap"] for x in samples), "earlyoom_threshold_gb": round(meminfo()["MemTotal"] * 0.08, 2), "gpt_oss_load_s": gl, "forced_hermes_start": race, "eightb_while_gptoss": kw,
        "eightb_back_after_initial_unload_s": back, "eightb_back_after_swap_unload_s": back2, "oom_kernel_lines": oom[:10], "earlyoom_actions": eo[:10], "phases": by, "queue_end": queue(),
        "errors": [r for r in results if r.get("code") != 200][:10], "events": events}
json.dump({"summary": summ, "results": results, "samples": samples}, open(os.path.join(OUT, "loadtest2.json"), "w"))
print("SUMMARY " + json.dumps(summ), flush=True)
