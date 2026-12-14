"""stability-20261214: generation concurrency limiter for arcis-chatq (stdlib only).

Wraps arcis_chatq.open_chat: every model generation takes a slot (global cap + per-model cap). Waiters form a bounded
queue; a request that cannot get a slot in time (or finds the queue full) gets Upstream(503, "busy ...") so the existing
fallback chain in chat() answers with the next model (qwen3-4b-instruct is the floor) instead of piling up. The slot is
held until the upstream response is closed (streams included), with a hard cap of CHATQ_HOLD_MAX_S.

Env: CHATQ_LIMIT=0 off | CHATQ_MAX_INFLIGHT (8) | CHATQ_PER_MODEL (2; llama-server runs -np 1) | CHATQ_QUEUE_MAX (24)
     CHATQ_QUEUE_WAIT_S (45, models other than the small one) | CHATQ_QUEUE_WAIT_SMALL_S (180) | CHATQ_HOLD_MAX_S (900)
GET /queue on chatq returns stats().
"""
import collections, os, threading, time

E = os.environ.get
ON = E("CHATQ_LIMIT", "1") != "0"
GLOBAL = max(1, int(E("CHATQ_MAX_INFLIGHT", "8")))
PER = max(1, int(E("CHATQ_PER_MODEL", "2")))
QMAX = max(0, int(E("CHATQ_QUEUE_MAX", "24")))
WAIT = float(E("CHATQ_QUEUE_WAIT_S", "45"))
WAIT_SMALL = float(E("CHATQ_QUEUE_WAIT_SMALL_S", "180"))
HOLD = float(E("CHATQ_HOLD_MAX_S", "900"))

_cv = threading.Condition()
_inflight = collections.Counter()
_S = {"total": 0, "waiting": 0, "served": 0, "queued": 0, "busy_full": 0, "busy_timeout": 0, "peak_inflight": 0, "peak_waiting": 0,
      "max_wait_s": 0.0, "sum_wait_s": 0.0, "leak_releases": 0}
_recent = collections.deque(maxlen=200)

class _Slot:
    def __init__(self, model):
        self.model = model; self.done = False; self.lock = threading.Lock()
        self.timer = threading.Timer(HOLD, self._leak); self.timer.daemon = True; self.timer.start()
    def _leak(self):
        if not self.done:
            with _cv: _S["leak_releases"] += 1
            self.release()
    def release(self):
        with self.lock:
            if self.done: return
            self.done = True
        self.timer.cancel()
        with _cv:
            _inflight[self.model] -= 1; _S["total"] -= 1
            if _inflight[self.model] <= 0: del _inflight[self.model]
            _cv.notify_all()

def _free(model): return _S["total"] < GLOBAL and _inflight[model] < PER

def acquire(model, timeout):
    """-> (_Slot, waited_s) or (None, reason)"""
    t0 = time.monotonic()
    with _cv:
        if not _free(model):
            if _S["waiting"] >= QMAX:
                _S["busy_full"] += 1; return None, f"queue full ({_S['waiting']} waiting, {_S['total']} generating)"
            _S["waiting"] += 1; _S["queued"] += 1; _S["peak_waiting"] = max(_S["peak_waiting"], _S["waiting"])
            try:
                end = t0 + timeout
                while not _free(model):
                    left = end - time.monotonic()
                    if left <= 0:
                        _S["busy_timeout"] += 1; return None, f"no free slot for {model} after {timeout:g}s ({_S['total']} generating)"
                    _cv.wait(left)
            finally:
                _S["waiting"] -= 1
        _inflight[model] += 1; _S["total"] += 1; _S["served"] += 1
        _S["peak_inflight"] = max(_S["peak_inflight"], _S["total"])
        w = time.monotonic() - t0
        _S["max_wait_s"] = max(_S["max_wait_s"], w); _S["sum_wait_s"] += w; _recent.append(round(w, 3))
    return _Slot(model), w

class _Resp:
    """Proxy for the upstream response: releases the slot when closed / exhausted / collected."""
    def __init__(self, r, slot): self._r = r; self._slot = slot
    def __enter__(self): return self
    def __exit__(self, *a):
        try: self._r.__exit__(*a)
        finally: self._slot.release()
    def close(self):
        try: self._r.close()
        finally: self._slot.release()
    def read(self, *a):
        return self._r.read(*a)
    def readline(self, *a): return self._r.readline(*a)
    def __iter__(self): return iter(self._r)
    def __getattr__(self, k): return getattr(self._r, k)
    def __del__(self):
        try: self._slot.release()
        except Exception: pass

_tl = threading.local()   # per request thread: the last busy rejection, so a fallback that is not running does not hide it

def wrap(open_chat, Upstream, small):
    def limited(payload, timeout=900):
        model = str(payload.get("model") or "?")
        slot, info = acquire(model, WAIT_SMALL if model == small else WAIT)
        if slot is None:
            e = Upstream(503, f"busy: Arcis is answering other messages right now ({info}); try again in a few seconds")
            _tl.busy = (time.monotonic(), e)
            raise e
        try:
            r = open_chat(payload, timeout)
        except Upstream as e:
            slot.release()
            b = getattr(_tl, "busy", None)
            if e.code == 502 and b and time.monotonic() - b[0] < 120: raise b[1]   # fallback model not running -> report busy, not 502
            raise
        except BaseException:
            slot.release(); raise
        return _Resp(r, slot)
    limited.__wrapped__ = open_chat
    return limited

def stats():
    with _cv:
        rec = sorted(_recent)
        p = lambda q: rec[min(len(rec) - 1, int(q * len(rec)))] if rec else 0.0
        return {"on": ON, "caps": {"global": GLOBAL, "per_model": PER, "queue_max": QMAX, "wait_s": WAIT, "wait_small_s": WAIT_SMALL, "hold_max_s": HOLD},
                "inflight": dict(_inflight), **{k: (round(v, 3) if isinstance(v, float) else v) for k, v in _S.items()},
                "avg_wait_s": round(_S["sum_wait_s"] / _S["served"], 3) if _S["served"] else 0.0, "p50_wait_s": p(0.5), "p95_wait_s": p(0.95)}
