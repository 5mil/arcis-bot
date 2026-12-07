"""Offline tests for arcis-modelhub + /model command parsing (no network, no systemd). Run: python3 modelhub/test_modelhub.py"""
import os, struct, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arcis_modelhub as M
import modelhub_cmd as C

def gguf(path, kv):
    def s(x): b = x.encode(); return struct.pack("<Q", len(b)) + b
    out = b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", 0, len(kv))
    for k, (t, v) in kv.items():
        out += s(k) + struct.pack("<I", t)
        out += s(v) if t == 8 else struct.pack({4: "<I", 5: "<i", 6: "<f"}[t], v)
    open(path, "wb").write(out)

class T(unittest.TestCase):
    def test_spec(self):
        self.assertEqual(M.resolve_spec("bartowski/X-GGUF:Q4_K_M"), {"source": "hf", "repo": "bartowski/X-GGUF", "select": "Q4_K_M"})
        r = M.resolve_spec("https://huggingface.co/a/b/resolve/main/m-Q8_0.gguf")
        self.assertEqual((r["source"], r["repo"], r["file"]), ("hf", "a/b", "m-Q8_0.gguf"))
        self.assertEqual(M.resolve_spec("https://example.com/m.gguf")["source"], "url")
        with self.assertRaises(ValueError): M.resolve_spec("http://example.com/m.gguf")
        with self.assertRaises(ValueError): M.resolve_spec("not a repo")

    def test_names(self):
        self.assertEqual(M.clean_name("SmolLM2-135M-Instruct-Q4_K_M.gguf"), "smollm2-135m-instruct-q4_k_m")
        self.assertEqual(M.clean_name("Big-Model-Q4_K_M-00001-of-00003.gguf"), "big-model-q4_k_m")
        self.assertTrue(M.NAME_RE.match("qwen3-4b-x") and not M.NAME_RE.match("../etc"))

    def test_choose(self):
        info = {"repo": "a/b", "files": [
            {"file": "m-Q8_0.gguf", "label": "m-Q8_0.gguf", "quant": "Q8_0", "size": 8, "mmproj": False},
            {"file": "m-Q4_K_M.gguf", "label": "m-Q4_K_M.gguf", "quant": "Q4_K_M", "size": 4, "mmproj": False},
            {"file": "mmproj-f16.gguf", "label": "mmproj-f16.gguf", "quant": "F16", "size": 1, "mmproj": True}]}
        self.assertEqual(M.choose_file(info, "")["quant"], "Q4_K_M")
        self.assertEqual(M.choose_file(info, "q8_0")["quant"], "Q8_0")
        with self.assertRaises(ValueError): M.choose_file(info, "IQ2_XXS")

    def test_gguf_meta_and_estimate(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.gguf")
            gguf(p, {"general.architecture": (8, "llama"), "llama.block_count": (4, 30), "llama.attention.head_count": (4, 9),
                     "llama.attention.head_count_kv": (4, 3), "llama.embedding_length": (4, 576), "llama.context_length": (4, 8192)})
            sh = M.model_shape(M.gguf_meta(p))
            self.assertEqual((sh["arch"], sh["train_ctx"], sh["kind"]), ("llama", 8192, "llm"))
            self.assertEqual(sh["kv_bytes_per_tok"], 30 * 3 * 128 * 2)
            self.assertEqual(M.pick_ctx(0.1, sh), 8192)
            open(p, "wb").write(b"NOPE")
            with self.assertRaises(ValueError): M.gguf_meta(p)

    def test_commands(self):
        class Fake:
            def __init__(self): self.calls = []
            def call(self, m, p, b=None, by="", timeout=60):
                self.calls.append((m, p, b))
                if p == "/models": return 200, {"models": [{"instance": "tiny", "kind": "llm", "running": False, "hub": True, "pinned": False, "state": "inactive", "peak_rss_gb": 1, "port": 8200}], "mem_available_gb": 10, "disk_free_gb": 100}
                if p == "/start": return 200, {"status": "refused", "error": "too big"}
                return 200, {}
        f = Fake()
        self.assertTrue(C.is_command("/model list") and C.is_command("/models") and not C.is_command("model list"))
        self.assertIn("/model commands", C.handle("/model", f)["text"])
        self.assertEqual(C.handle("/model use tiny", f)["use"], "tiny")
        self.assertEqual(C.handle("/model use auto", f)["use"], "auto")
        self.assertIn("confirm", C.handle("/model delete tiny", f)["text"])
        self.assertNotIn(("POST", "/delete"), [(m, p) for m, p, _ in f.calls])
        self.assertTrue(C.handle("/model run tiny stop=a,b force", f)["text"].startswith("⛔"))
        self.assertEqual(f.calls[-1][2], {"name": "tiny", "wait": 45, "stop": ["a", "b"], "force": True})

if __name__ == "__main__":
    unittest.main(verbosity=1)
