#!/usr/bin/env python3
"""Recall quality eval: keyword+recency (current arcis-botd) vs dense vs hybrid+rerank. Synthetic facts only."""
import os, sys, json, time, importlib, re
FACTS = [
 "User's name is Goji and they run the site fizz.beer.",
 "User prefers concise answers without lowered quality.",
 "User lives in the America/New_York time zone.",
 "User's new VPS has 31 GiB of RAM and no GPU.",
 "User trades only on paper; no live orders are ever placed.",
 "User's favourite programming language is Zig.",
 "User drinks oolong tea every morning.",
 "User has a cat called Pixel.",
 "User's PC has 32 GB of RAM and runs Windows.",
 "User wants Arcis to be fully self-sufficient with no cloud AI.",
 "User's DGB paper strategies are S1 and S5.",
 "User dislikes being signed out of coven by restarts.",
 "User's sister is getting married in June.",
 "User is allergic to peanuts.",
 "User works on genomics research but keeps sequence work client-side.",
 "User plays chess on weekends.",
 "User's car is a 2019 Subaru Outback.",
 "User studies Portuguese for an upcoming trip to Lisbon.",
 "User backs up the hearth with encrypted exports.",
 "User's old VPS uses Caddy and has no sudo.",
 "User's birthday is March 14.",
 "User prefers dark mode in every app.",
 "User runs Grafana dashboards for system health.",
 "User's main email client is Thunderbird.",
 "User wants member chats to never see owner memory.",
 "User likes hiking in the Catskills.",
 "User's coffee order is a flat white.",
 "User is building a Discord bot for the community.",
 "User reads science fiction, especially Ursula K. Le Guin.",
 "User's internet provider is Verizon Fios.",
]
# (query, index of the fact that answers it) – paraphrased, little or no word overlap on purpose for half of them.
QUERIES = [
 ("what should I call you?", 0), ("how long-winded should replies be", 1), ("what clock do I live on", 2),
 ("how much memory does the server have", 3), ("can you execute a real buy for me", 4), ("which language do I like coding in", 5),
 ("what do I have for breakfast drink", 6), ("what's my pet's name", 7), ("specs of my desktop computer", 8),
 ("should we use an online model provider", 9), ("which trading strategies am I running", 10), ("is it ok to reboot the console", 11),
 ("any family events coming up", 12), ("what foods must I avoid", 13), ("where do DNA analyses run", 14),
 ("what board games do I enjoy", 15), ("what vehicle do I drive", 16), ("which language am I learning and why", 17),
 ("how is my bot's memory protected", 18), ("how do I get admin rights on the older server", 19),
 ("when should you wish me happy birthday", 20), ("light or dark theme?", 21), ("where can I see monitoring charts", 22),
 ("what program do I read mail in", 23), ("can members read my private facts", 24), ("ideas for an outdoor weekend", 25),
 ("order me my usual from the cafe", 26), ("what chat platform integration am I making", 27), ("recommend me a novel", 28),
 ("who do I call when the internet is down", 29),
]
def keyword(query, k):
    sc = []
    for i, f in enumerate(FACTS):
        s = sum(1 for w in re.split(r"[ \t\r\n.,;:!?\"'()]+", query) if len(w) >= 3 and w.lower() in f.lower())
        sc.append((s, i))
    sc.sort(key=lambda x: (-x[0], -x[1]))
    return [i for _, i in sc[:k]]
def evaluate(name, fn):
    h1 = h3 = 0; t0 = time.time()
    for q, gold in QUERIES:
        r = fn(q)
        h1 += r[:1] == [gold]; h3 += gold in r[:3]
    n = len(QUERIES); dt = (time.time() - t0) / n
    print(f"{name:42s} hit@1 {h1}/{n} ({100*h1/n:.0f}%)  hit@3 {h3}/{n} ({100*h3/n:.0f}%)  {dt*1000:.0f} ms/query", flush=True)
    return {"name": name, "hit1": h1, "hit3": h3, "n": n, "ms": round(dt * 1000)}
def kb_with(embed, rerank):
    os.environ["KB_EMBED"] = embed; os.environ["KB_RERANK"] = rerank
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    import arcis_kb; importlib.reload(arcis_kb); arcis_kb.init_db(); return arcis_kb
if __name__ == "__main__":
    import tempfile
    os.environ["KB_DATA"] = tempfile.mkdtemp()
    res = [evaluate("keyword+recency (arcis-botd today)", lambda q: keyword(q, 8))]
    items = [{"id": str(i), "text": f} for i, f in enumerate(FACTS)]
    for label, emb, rr in [
        ("bge-m3 dense+bm25 (no rerank)", "http://127.0.0.1:8111|bge-m3", "http://127.0.0.1:1|none"),
        ("bge-m3 + bge-reranker-v2-m3", "http://127.0.0.1:8111|bge-m3", "http://127.0.0.1:8114|bge-reranker-v2-m3"),
        ("qwen3-emb + qwen3-reranker-0.6b", "http://127.0.0.1:8110|qwen3-embedding-0.6b", "http://127.0.0.1:8113|qwen3-reranker-0.6b")]:
        kb = kb_with(emb, rr)
        res.append(evaluate(label, lambda q: [int(x) for x in kb.recall({"query": q, "items": items, "k": 8})[1]["ids"]]))
    print(json.dumps(res))
