#!/usr/bin/env python3
# stability-20261214 load test: concurrent chats through arcis-chatq + a simulated hourly swap (stop the 8B chat models,
# start gpt-oss-20b, as the coven job does) + a forced keep-warm race. Samples RAM every 0.5 s. Never touches coven.
import json, subprocess, threading, time, urllib.request, urllib.error, sys, os
OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/stab-loadtest"
os.makedirs(OUT, exist_ok=True)
CHATQ = "http://127.0.0.1:8150"
T0 = time.time(); START_ISO = time.strftime("%Y-%m-%d %H:%M:%S")
samples = []; stop_s = threading.Event()
def meminfo():
    d = {}
    for l in open("/proc/meminfo"):
        k, v = l.split(":"); d[k] = int(v.split()[0]) / 1048576
    return d
def slice_gb():
    try: return int(open("/sys/fs/cgroup/system.slice/system-llama.slice/memory.current").read()) / 2**30
    except Exception: return 0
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
        m = meminfo(); samples.append({"t": round(time.time() - T0, 1), "avail": round(m["MemAvailable"], 2), "used": round(m["MemTotal"] - m["MemAvailable"], 2),
                                       "slice": round(slice_gb(), 2), "rss": round(rss_sum(), 2), "swap_used": round(m["SwapTotal"] - m["SwapFree"], 2)})
        time.sleep(0.5)
def log(*a):
    line = f"[{time.time() - T0:7.1f}s] " + " ".join(str(x) for x in a)
    print(line, flush=True)
def sh(*c): return subprocess.run(list(c), capture_output=True, text=True, timeout=200)
def active(u): return sh("systemctl", "is-active", u).stdout.strip()
def healthy(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r: return r.status == 200
    except Exception: return False
results = []
def chat(phase, model, text, max_tokens=120, timeout=400):
    t = time.time(); rec = {"phase": phase, "req": model, "t_start": round(t - T0, 1)}
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": text}], "max_tokens": max_tokens}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(CHATQ + "/v1/chat/completions", data=body, headers={"Content-Type": "application/json"}), timeout=timeout) as r:
            d = json.loads(r.read()); rt = (d.get("arcis") or {}).get("route") or {}
            rec.update(code=200, model=d.get("model") or rt.get("model"), routed=rt.get("model"), fallback=rt.get("fallback"),
                       chars=len(((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""))
    except urllib.error.HTTPError as e:
        rec.update(code=e.code, err=e.read(300).decode("utf-8", "replace")[:200])
    except Exception as e:
        rec.update(code=0, err=f"{e.__class__.__name__}: {e}"[:200])
    rec["secs"] = round(time.time() - t, 2); results.append(rec); return rec
def burst(phase, specs):
    th = [threading.Thread(target=chat, args=(phase,) + s) for s in specs]
    for x in th: x.start()
    return th
def queue():
    try:
        with urllib.request.urlopen(CHATQ + "/queue", timeout=5) as r: return json.loads(r.read())
    except Exception as e: return {"err": str(e)}
EASY = ["Give me one tip for better sleep.", "Name three colours of the sea.", "What is a haiku? One line.", "Say something kind in ten words.",
        "Explain a mutex in one sentence.", "What's 17 times 3? Just the number.", "Suggest a name for a cat.", "One fun fact about owls."]
HARD = "Prove step by step that the square root of 2 is irrational, then discuss edge cases, invariants and a rigorous proof structure."
threading.Thread(target=sampler, daemon=True).start()
q0 = queue()
log("start", {u: active(f"llama@{u}") for u in ("dolphin-x1-8b", "hermes-3-8b", "gpt-oss-20b", "qwen3-4b-instruct")})
# Phase A: 14 simultaneous chats on the normal model set (8B chat models warm, gpt-oss cold)
th = burst("A", [("arcis-fast", EASY[i % 8]) for i in range(8)] + [("arcis-auto", EASY[i]) for i in range(2)] + [("arcis-task", EASY[i]) for i in range(2)] + [("arcis-fast", EASY[i]) for i in range(2)])
for x in th: x.join()
log("phase A done", queue().get("served"))
# Phase B: simulated hourly swap while chats run
th = burst("B", [("arcis-fast", EASY[i % 8]) for i in range(10)] + [("arcis-task", EASY[i]) for i in range(2)] + [("arcis-think", HARD, 60)] * 2)
time.sleep(1)
r1 = sh("systemctl", "stop", "llama@dolphin-x1-8b", "llama@hermes-3-8b"); log("stopped 8B chat models", r1.returncode)
r2 = sh("systemctl", "start", "llama@gpt-oss-20b"); log("start gpt-oss-20b", r2.returncode, active("llama@gpt-oss-20b"))
time.sleep(2)
r3 = sh("systemctl", "start", "llama@hermes-3-8b"); time.sleep(1)
race = {"hermes_after_forced_start": active("llama@hermes-3-8b"), "rc": r3.returncode}; log("forced keep-warm race:", race)
t = time.time()
while time.time() - t < 240 and not healthy(8181): time.sleep(2)
gpt_load_s = round(time.time() - t, 1); log("gpt-oss healthy", healthy(8181), "after", gpt_load_s, "s")
for x in th: x.join()
th = burst("B2", [("arcis-auto", HARD, 80)] * 3 + [("arcis-fast", EASY[i % 8]) for i in range(9)])
time.sleep(75)   # >= 2 modelhub keep-warm ticks with gpt-oss active
kw = {u: active(f"llama@{u}") for u in ("dolphin-x1-8b", "hermes-3-8b")}; log("8B models while gpt-oss up (should be inactive):", kw)
for x in th: x.join()
log("phase B done")
# Phase C: swap back (gpt-oss stops); keep-warm must bring the 8B models back inside the budget
sh("systemctl", "stop", "llama@gpt-oss-20b"); log("stopped gpt-oss-20b")
t = time.time()
while time.time() - t < 180 and not (active("llama@dolphin-x1-8b") == "active" and active("llama@hermes-3-8b") == "active" and healthy(8204) and healthy(8209)): time.sleep(3)
back_s = round(time.time() - t, 1); log("8B models back:", active("llama@dolphin-x1-8b"), active("llama@hermes-3-8b"), "after", back_s, "s")
th = burst("C", [("arcis-task", EASY[i % 8]) for i in range(6)] + [("arcis-fast", EASY[i % 8]) for i in range(8)])
for x in th: x.join()
time.sleep(5); stop_s.set()
kern = sh("journalctl", "-k", "--since", START_ISO, "--no-pager").stdout
oom = [l for l in kern.splitlines() if "oom" in l.lower() or "Out of memory" in l]
eo = [l for l in sh("journalctl", "-u", "earlyoom", "--since", START_ISO, "--no-pager").stdout.splitlines() if "sending" in l.lower() or "kill" in l.lower()]
gate = [l.split("]: ", 1)[-1] for l in sh("journalctl", "--since", START_ISO, "--no-pager", "-g", "budget-gate|budget:").stdout.splitlines() if "budget" in l][-20:]
by = {}
for r in results:
    k = r["phase"]; b = by.setdefault(k, {"n": 0, "ok": 0, "busy503": 0, "other_err": 0, "secs": [], "models": {}})
    b["n"] += 1; b["secs"].append(r["secs"])
    if r.get("code") == 200: b["ok"] += 1; b["models"][r.get("model")] = b["models"].get(r.get("model"), 0) + 1
    elif r.get("code") == 503: b["busy503"] += 1
    else: b["other_err"] += 1
for b in by.values():
    s = sorted(b.pop("secs")); b["p50_s"] = s[len(s) // 2]; b["max_s"] = s[-1]
summ = {"duration_s": round(time.time() - T0, 1), "min_avail_gb": min(x["avail"] for x in samples), "peak_used_gb": max(x["used"] for x in samples),
        "peak_slice_gb": max(x["slice"] for x in samples), "peak_llama_rss_gb": max(x["rss"] for x in samples), "peak_swap_used_gb": max(x["swap_used"] for x in samples),
        "earlyoom_threshold_gb": round(meminfo()["MemTotal"] * 0.08, 2), "samples": len(samples), "gpt_oss_load_s": gpt_load_s, "race": race,
        "kw_while_gptoss": kw, "eightb_back_s": back_s, "oom_kernel_lines": oom[:10], "earlyoom_actions": eo[:10], "gate_and_budget_log": gate,
        "phases": by, "queue_end": queue(), "errors": [r for r in results if r.get("code") != 200][:12]}
json.dump({"summary": summ, "results": results, "samples": samples}, open(os.path.join(OUT, "loadtest.json"), "w"))
print("SUMMARY " + json.dumps(summ), flush=True)
