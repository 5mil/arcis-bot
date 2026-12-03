#!/usr/bin/env python3
"""Fixed chat-quality eval for Arcis (Track A; shareable with Track F).

  python3 eval/chat/run_eval.py --classify-only                 # routing accuracy, no models
  python3 eval/chat/run_eval.py --persona chatq/persona/variants/v2-arcis.md --model qwen3-4b-instruct
  python3 eval/chat/run_eval.py --via http://127.0.0.1:8150 --model arcis-auto   # whole gateway (route+persona)

Scoring is deterministic (regex checks, word limits, JSON/bullet/code shape) so model and prompt changes are
measured, not guessed. Each case scores passed_checks / total_checks; the run score is the mean (0..100).
Results go to eval/chat/results/<ts>-<label>.json. Loopback only; no cloud AI.
"""
import argparse, json, os, re, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "chatq"))

def load_cases(path, only=None, tier=None):
    cs = [json.loads(l) for l in open(path) if l.strip()]
    if only: cs = [c for c in cs if c["id"] in only]
    if tier: cs = [c for c in cs if c["tier"] == tier]
    return cs

def strip_think(t):
    return re.sub(r"<think>.*?</think>", "", t or "", flags=re.S).strip()

def score(case, out):
    ck = case.get("checks") or {}; res = []
    t = strip_think(out)
    words = len(re.findall(r"\S+", t))
    for rx in ck.get("must_all", []): res.append(("must_all:" + rx, bool(re.search(rx, t))))
    if ck.get("must_any"): res.append(("must_any", any(re.search(rx, t) for rx in ck["must_any"])))
    for rx in ck.get("must_not", []): res.append(("must_not:" + rx, not re.search(rx, t)))
    if "max_words" in ck: res.append((f"max_words<={ck['max_words']}", words <= ck["max_words"]))
    if ck.get("json"):
        s = re.sub(r"^```(json)?\s*|\s*```$", "", t.strip())
        try: json.loads(s); ok = True
        except Exception: ok = False
        res.append(("json_only", ok))
    if ck.get("bullets"):
        n = len(re.findall(r"^\s*([-*•]|\d+[.)])\s+\S", t, re.M)); res.append((f"bullets=={ck['bullets']}", n == ck["bullets"]))
    if ck.get("code"): res.append(("code_block", "```" in t or bool(re.search(r"^\s{4}\S", t, re.M))))
    if not t: res = [("non_empty", False)]
    passed = sum(1 for _, ok in res if ok)
    return {"score": passed / len(res) if res else 1.0, "checks": [{"check": n, "ok": ok} for n, ok in res], "words": words}

def ask(base, model, persona, prompt, max_tokens, think, timeout=600):
    msgs = ([{"role": "system", "content": persona}] if persona else []) + [{"role": "user", "content": prompt}]
    body = {"model": model, "messages": msgs, "max_tokens": max_tokens, "temperature": 0.2, "stream": False}
    if model.startswith("arcis-"): body["arcis"] = {"think": think, "compact": False, "persona": persona is None}
    elif model == "gpt-oss-20b": body["chat_template_kwargs"] = {"reasoning_effort": "low" if think != "on" else "high"}
    t0 = time.time()
    req = urllib.request.Request(base.rstrip("/") + "/v1/chat/completions", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r: d = json.loads(r.read())
    msg = (d.get("choices") or [{}])[0].get("message") or {}
    tim = d.get("timings") or {}
    return msg.get("content") or "", {"secs": round(time.time() - t0, 2), "gen_tps": tim.get("predicted_per_second"),
                                      "prompt_n": tim.get("prompt_n"), "pred_n": tim.get("predicted_n"),
                                      "route": (d.get("arcis") or {}).get("route", {}).get("model")}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", default=os.path.join(HERE, "cases.jsonl"))
    ap.add_argument("--via", default="http://127.0.0.1:8080", help="engine /v1 base or the chatq gateway base")
    ap.add_argument("--model", default="qwen3-4b-instruct")
    ap.add_argument("--persona", default=None, help="persona file (system prompt); omit for none / gateway default")
    ap.add_argument("--think", default="auto")
    ap.add_argument("--max-tokens", type=int, default=400)
    ap.add_argument("--only", nargs="*"); ap.add_argument("--tier", choices=["easy", "hard"])
    ap.add_argument("--classify-only", action="store_true")
    ap.add_argument("--label", default=None)
    a = ap.parse_args()
    cases = load_cases(a.cases, a.only, a.tier)
    if a.classify_only:
        import arcis_chatq as Q
        rows, ok = [], 0
        for c in cases:
            r = Q.classify(c["prompt"]); good = (r["hard"] and c["tier"] == "hard") or (not r["hard"] and c["tier"] == "easy")
            ok += good; rows.append({"id": c["id"], "tier": c["tier"], "score": r["score"], "hard": r["hard"], "ok": good, "reasons": r["reasons"]})
        fp = [r["id"] for r in rows if r["hard"] and r["tier"] == "easy"]; fn = [r["id"] for r in rows if not r["hard"] and r["tier"] == "hard"]
        print(json.dumps({"routing_accuracy": round(100 * ok / len(rows), 1), "n": len(rows), "easy_sent_big": fp, "hard_sent_small": fn}, indent=1))
        return
    persona = open(a.persona).read().strip() if a.persona else None
    label = a.label or f"{a.model}-{os.path.splitext(os.path.basename(a.persona))[0] if a.persona else 'nopersona'}"
    out = {"label": label, "model": a.model, "via": a.via, "persona": a.persona, "think": a.think, "started": time.time(), "cases": []}
    tot = 0.0
    for i, c in enumerate(cases):
        try:
            text, m = ask(a.via, a.model, persona, c["prompt"], a.max_tokens, a.think)
            s = score(c, text)
        except Exception as e:
            text, m, s = "", {"error": str(e)[:200]}, {"score": 0.0, "checks": [{"check": "request", "ok": False}], "words": 0}
        tot += s["score"]
        out["cases"].append({"id": c["id"], "cat": c["cat"], "tier": c["tier"], **s, **m, "answer": text[:1500]})
        print(f"[{i+1}/{len(cases)}] {c['id']:<14} {s['score']*100:5.0f}  {m.get('secs','?')}s {m.get('route') or ''}", flush=True)
    out["score"] = round(100 * tot / max(1, len(cases)), 1)
    by = {}
    for r in out["cases"]: by.setdefault(r["cat"], []).append(r["score"])
    out["by_cat"] = {k: round(100 * sum(v) / len(v), 1) for k, v in by.items()}
    secs = [r["secs"] for r in out["cases"] if r.get("secs")]; tps = [r["gen_tps"] for r in out["cases"] if r.get("gen_tps")]
    out["median_secs"] = sorted(secs)[len(secs) // 2] if secs else None
    out["median_gen_tps"] = round(sorted(tps)[len(tps) // 2], 2) if tps else None
    out["finished"] = time.time()
    rd = os.path.join(HERE, "results"); os.makedirs(rd, exist_ok=True)
    p = os.path.join(rd, time.strftime("%Y%m%d-%H%M%S-") + re.sub(r"[^A-Za-z0-9_.-]", "_", label) + ".json")
    json.dump(out, open(p, "w"), indent=1)
    print(json.dumps({k: out[k] for k in ("label", "score", "by_cat", "median_secs", "median_gen_tps")}), "->", p)

if __name__ == "__main__":
    main()
