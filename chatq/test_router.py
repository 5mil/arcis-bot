#!/usr/bin/env python3
"""Offline tests for the task router + orchestrator in arcis_chatq.py (no models needed)."""
import importlib.util, sys, unittest
spec = importlib.util.spec_from_file_location("cq", "/opt/arcis-chatq/arcis_chatq.py"); Q = importlib.util.module_from_spec(spec); spec.loader.exec_module(Q)

class FakeFleet:
    def __init__(self, running, busy=()): self.running, self.busy, self.calls = set(running), set(busy), []
    def install(self):
        Q.inst_running = lambda i: i in self.running
        Q.inst_busy = lambda i: i in self.busy
        Q.inst_loadable = lambda i: False
        def complete(model, messages, **kw):
            self.calls.append(model)
            if model not in self.running: raise Q.Upstream(502, "down")
            return f"[{model}] " + messages[-1]["content"][:40]
        Q.complete = complete
        Q.searx = lambda q, n=5: "- Zig 0.16: release notes (https://ziglang.org)"

class T(unittest.TestCase):
    def test_classify(self):
        c = lambda s, m=None: Q.task_classify(s, m)[0]
        self.assertEqual(c("hi there"), "chat")
        self.assertEqual(c("fix the traceback in main.py"), "code")
        self.assertEqual(c("what's the latest news on Zig today?"), "search")
        self.assertEqual(c("what did I tell you in my notes?"), "kb")
        self.assertEqual(c("draw a picture of a fox logo"), "image")
        self.assertEqual(c("x", [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "d"}}]}]), "vision")
    def test_pick_prefers_warm_idle_and_falls_back(self):
        FakeFleet({"gpt-oss-20b", "qwen3-4b-instruct"}).install()
        m, how, fb = Q.pick_for_task("code"); self.assertEqual((m, how), ("gpt-oss-20b", "warm")); self.assertIn("qwen3-4b-instruct", fb)
        FakeFleet({"qwen3-coder-30b-a3b", "qwen3-1.7b"}, busy={"qwen3-coder-30b-a3b"}).install()   # improve job holds the coder
        m, how, _ = Q.pick_for_task("code"); self.assertEqual(m, "qwen3-1.7b")                      # chat is not queued behind it
        FakeFleet(set()).install()
        m, how, _ = Q.pick_for_task("reason"); self.assertEqual((m, how), ("qwen3-4b-instruct", "fallback"))   # floor, never empty
    def test_plan_split_and_orchestrate(self):
        f = FakeFleet({"gpt-oss-20b", "qwen3-4b-instruct"}); f.install()
        text = "Search the web for the latest Zig release. Then write a python function to parse its version. Also explain briefly why MoE runs well on CPU."
        plan = Q.plan_for(text); self.assertGreaterEqual(len(plan), 2); self.assertEqual({p["kind"] for p in plan} >= {"search", "code"}, True)
        r = Q.orchestrate([{"role": "user", "content": text}])
        self.assertTrue(r["text"]); self.assertGreaterEqual(len(r["plan"]), 2); self.assertTrue(all(p["ok"] for p in r["plan"]))
    def test_bootstrap_small_draft_then_refine(self):
        f = FakeFleet({"qwen3-4b-instruct", "gpt-oss-20b"}, busy=set()); f.install()
        Q._warm_chain = lambda kind: ["qwen3-4b-instruct", "gpt-oss-20b"]
        st = {"n": 1, "kind": "code", "text": "write a parser"}; out = Q.solve_subtask(st, "")
        self.assertEqual(st["how"], "draft->refine"); self.assertEqual(st["refined_by"], "gpt-oss-20b"); self.assertTrue(out)
    def test_never_fails_when_everything_is_down(self):
        f = FakeFleet(set()); f.install()
        r = Q.orchestrate([{"role": "user", "content": "Search the web for X today. Then write python code for Y."}])
        self.assertTrue(r["text"])      # degrades to a message, no exception
if __name__ == "__main__": unittest.main(verbosity=2)
