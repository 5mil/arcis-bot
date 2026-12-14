import os, sys, threading, time
os.environ.update(CHATQ_PER_MODEL="1", CHATQ_MAX_INFLIGHT="2", CHATQ_QUEUE_MAX="3", CHATQ_QUEUE_WAIT_S="1", CHATQ_QUEUE_WAIT_SMALL_S="1")
sys.path.insert(0, os.path.dirname(__file__))
import chatq_limit as L
class Upstream(Exception):
    def __init__(self, code, msg): super().__init__(msg); self.code = code
class R:
    def __init__(s): s.closed = False
    def __enter__(s): return s
    def __exit__(s, *a): s.close()
    def close(s): s.closed = True
    def read(s, *a): return b"{}"
def fake(payload, timeout=900):
    if payload["model"] == "down": raise Upstream(502, "connection refused")
    return R()
lim = L.wrap(fake, Upstream, "small")
a = lim({"model": "small"}); assert L.stats()["total"] == 1
# per-model cap 1: second waits, times out after 1s -> 503 busy
t = time.time()
try: lim({"model": "small"}); raise SystemExit("expected busy")
except Upstream as e: assert e.code == 503 and 0.9 < time.time() - t < 2, (e.code, time.time() - t)
# 502 from a model that is not running right after a busy rejection is reported as busy (the 502 fix)
try: lim({"model": "down"}); raise SystemExit("expected busy-after-502")
except Upstream as e: assert e.code == 503, e.code
# slot released on close; waiter proceeds
th = []; out = []
def w(): out.append(lim({"model": "small"}))
x = threading.Thread(target=w); x.start(); time.sleep(0.3); a.close(); x.join(); assert out and L.stats()["total"] == 1
out[0].close(); assert L.stats()["total"] == 0
# a 502 with no earlier busy stays a 502
L._tl.busy = None
try: lim({"model": "down"}); raise SystemExit("expected 502")
except Upstream as e: assert e.code == 502
assert L.stats()["total"] == 0
print("limiter tests ok", L.stats()["busy_timeout"], "timeouts")
