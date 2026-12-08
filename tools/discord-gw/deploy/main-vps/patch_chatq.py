import sys, re
p = sys.argv[1]
s = open(p).read()
if "t389u" in s:
    print("already patched"); sys.exit(0)
old1 = '''def improve_busy():
    if not YIELD_TO_IMPROVE: return False
'''
new1 = '''# t389u: Arcis Bot / Discord traffic (model arcis-task, set CHATQ_YIELD_EXEMPT_MODELS) is exempt from the
# yield: it may still wake a cold model when RAM allows (the RAM checks stay). Chat now outranks improve on CPU
# (reserved chat lane, improve on SCHED_IDLE), so the small model also stays warm during improve unless
# CHATQ_KEEPWARM_YIELD=1.
YIELD_EXEMPT_MODELS = {m.strip() for m in E("CHATQ_YIELD_EXEMPT_MODELS", "arcis-task").split(",") if m.strip()}
KEEPWARM_YIELD = E("CHATQ_KEEPWARM_YIELD", "0") == "1"
_YTL = threading.local()
def improve_busy():
    if not YIELD_TO_IMPROVE: return False
    if getattr(_YTL, "exempt", False): return False
'''
assert s.count(old1) == 1, "improve_busy anchor"
s = s.replace(old1, new1)
old2 = "            if improve_busy(): continue\n"
assert s.count(old2) == 1, "keepwarm anchor"
s = s.replace(old2, "            if KEEPWARM_YIELD and improve_busy(): continue\n")
old3 = '''        model = b.get("model") or "arcis-auto"
'''
assert s.count(old3) >= 1, "chat anchor"
i = s.index(old3, s.index("    def chat(self, b):"))
s = s[:i] + old3 + '''        _YTL.exempt = model in YIELD_EXEMPT_MODELS
''' + s[i + len(old3):]
open(p + ".new", "w").write(s)
print("patched ->", p + ".new")
