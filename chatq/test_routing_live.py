#!/usr/bin/env python3
"""t371u offline tests: cold-specialist gate for simple code, and orchestration never failing when a model dies mid-plan."""
import importlib.util, os, unittest
spec = importlib.util.spec_from_file_location("cq", os.environ.get("CQ_PATH", "/opt/arcis-chatq/arcis_chatq.py")); Q = importlib.util.module_from_spec(spec); spec.loader.exec_module(Q)

def fleet(running, loadable=(), failing=()):
    Q.inst_running = lambda i: i in running
    Q.inst_busy = lambda i: False
    Q.inst_loadable = lambda i: i in loadable
    calls = []
    def complete(model, messages, **kw):
        calls.append(model)
        if model in failing or model not in running: raise Q.Upstream(502, "down")
        return f"[{model}] ok"
    Q.complete = complete; Q.searx = lambda q, n=5: ""
    return calls

class T(unittest.TestCase):
    def test_simple_code_uses_warm_small_not_cold_big(self):
        fleet({"qwen3-4b-instruct"}, loadable={"gpt-oss-20b", "qwen3-coder-30b-a3b"})
        m, how, _ = Q.pick_for_task("code", "Write a python function that reverses a string.")
        self.assertEqual((m, how), ("qwen3-4b-instruct", "warm"))
    def test_heavy_code_may_cold_load(self):
        fleet({"qwen3-4b-instruct"}, loadable={"gpt-oss-20b"})
        m, how, _ = Q.pick_for_task("code", "Refactor this module:\n```python\nx=1\n```")
        self.assertEqual((m, how), ("gpt-oss-20b", "cold-load specialist"))
        m, how, _ = Q.pick_for_task("code", "implement " + "a parser for the format described here " * 30)
        self.assertEqual(how, "cold-load specialist")
    def test_gate_off_restores_old_behaviour(self):
        fleet({"qwen3-4b-instruct"}, loadable={"gpt-oss-20b"}); old = Q.COLD_CODE_CHARS; Q.COLD_CODE_CHARS = 0
        try: self.assertEqual(Q.pick_for_task("code", "hi")[1], "cold-load specialist")
        finally: Q.COLD_CODE_CHARS = old
    def test_orchestrate_survives_dead_big_model(self):
        calls = fleet({"gpt-oss-20b", "qwen3-4b-instruct"}, failing={"gpt-oss-20b"})
        text = "Search the web for the latest Zig release. Then write a python function to parse its version. Also explain briefly why MoE runs well on CPU."
        r = Q.orchestrate([{"role": "user", "content": text}])
        self.assertTrue(r["text"]); self.assertTrue(all(p["ok"] for p in r["plan"])); self.assertIn("qwen3-4b-instruct", calls)
    def test_decide_simple_code_end_to_end(self):
        fleet({"qwen3-4b-instruct"}, loadable={"gpt-oss-20b"})
        r = Q.decide("arcis-task", [{"role": "user", "content": "Write a python function that reverses a string."}])
        self.assertEqual(r["model"], "qwen3-4b-instruct")
class S(unittest.TestCase):
    def test_search_query(self):
        self.assertEqual(Q.search_query("Search the web for the latest Zig release."), "the latest Zig release")
        self.assertEqual(Q.search_query("Then look up current BTC price?"), "current BTC price")
        self.assertEqual(Q.search_query("zig release"), "zig release")
if __name__ == "__main__": unittest.main()
