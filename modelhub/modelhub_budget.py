#!/usr/bin/env python3
"""stability-20261214: RAM budget for llama@<name> model units (stdlib only).

Shared by arcis-modelhub (keep-warm, starts, idle TTL, pressure unload) and a systemd ExecCondition gate
(llama@.service.d/zz-budget-gate.conf) so every start path (modelhub, coven, chatq wake proxy, janitor) is checked.

Budget rule: RSS of the running llama-server units, counting a unit that is still loading (activating, or started less
than loading_grace_s ago) at max(RSS, expected peak), plus the expected peak of the model being started, must stay
<= budget_gb. Expected peak = max(catalog peak_rss_gb, 1.1 x file size, highest RSS ever observed for that model).
Exclusion: while an "exclusive" model (gpt-oss-20b) is active/activating, keep_warm models and the listed ones are not
(re)started (the Dec 11 OOM race). Embedding/rerank models and the chat floor (qwen3-4b-instruct) are never refused,
never idle-unloaded and never pressure-unloaded. The gate fails open on internal errors (exit 0) and logs why.

Config (optional): /etc/arcis-modelhub-budget.json overrides DEFAULTS. Live state: /var/lib/arcis-modelhub/budget.json.
CLI: modelhub_budget.py gate <instance> | yield <instance> | check <instance> | status
step 2: the gate only ever refuses keep-warm models (Dolphin, Hermes); coven-family starts are always allowed and yield_for() stops the
keep-warm models instead (ExecStartPre=+).
"""
import json, os, subprocess, sys, time, urllib.request

E = os.environ.get
CATALOG = E("MODELHUB_CATALOG", "/opt/llama/models/catalog.json")
CONF_FILE = E("MODELHUB_BUDGET_CONF", "/etc/arcis-modelhub-budget.json")
STATE_DIR = E("MODELHUB_STATE", "/var/lib/arcis-modelhub")
PEAKS_FILE = os.path.join(STATE_DIR, "rss-peaks.json")
STATE_FILE = os.path.join(STATE_DIR, "budget.json")
CG = "/sys/fs/cgroup/system.slice/system-llama.slice"
SYSTEMCTL = "/usr/bin/systemctl"
PINNED = tuple(E("MODELHUB_PINNED", "gpt-oss-20b,qwen3-4b-instruct,qwen3-embedding-0.6b,qwen3-reranker-0.6b,bge-m3,bge-reranker-v2-m3").split(","))
WAKE_BACKEND = {"gpt-oss-20b": 8181}
DEFAULTS = {
    "budget_gb": 23.5,            # all llama-server RSS together (slice MemoryHigh=23G counts page cache too; MemoryMax=25G)
    "loading_grace_s": 180,       # a unit younger than this counts at max(RSS, expected peak)
    "exclusive": {"gpt-oss-20b": ["dolphin-x1-8b", "hermes-3-8b"]},   # + every keep_warm model
    "protect": ["qwen3-4b-instruct"],   # + every embed/rerank model
    "gate": True,                 # systemd ExecCondition enforcement (False = log only)
    "idle_ttl_min": 30,           # non-pinned, non-keep_warm LLMs (hub members models keep their own idle_stop_min)
    "ttl": {"gpt-oss-20b": 30},   # pinned models that may still be idle-unloaded, minutes
    "ttl_skip_if_active": ["coven-improve.service", "coven-improve-coder.service"],
    "pressure_avail_gb": 4.0,     # MemAvailable below this -> stop the largest idle unprotected model (earlyoom acts at 8% ~ 2.5 GB)
    "pressure_cooldown_s": 600,   # a keep_warm model stopped for pressure is not re-warmed for this long
    "keepwarm_settle_s": 90,      # keep-warm waits this long after a model stopped, so a swapper (coven wake/start_model) can start its replacement first
}

def conf():
    c = dict(DEFAULTS)
    try:
        with open(CONF_FILE) as f: c.update(json.load(f))
    except Exception:
        pass
    return c

def catalog():
    try:
        with open(CATALOG) as f: d = json.load(f)
        ms = d.get("models", []) if isinstance(d, dict) else d
        return {m["instance"]: m for m in ms if isinstance(m, dict) and m.get("instance")}
    except Exception:
        return {}

def mem_available_gb():
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable:"): return int(line.split()[1]) / 1048576
    return 0.0

def _load_json(p, default):
    try:
        with open(p) as f: return json.load(f)
    except Exception:
        return default

def _save_json(p, obj):
    try:
        tmp = p + ".tmp"
        with open(tmp, "w") as f: json.dump(obj, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o644); os.replace(tmp, p)
    except Exception:
        pass

def unit_rss_gb(inst):
    """Resident memory of every process in llama@<inst> (VmRSS sum), GiB."""
    tot = 0
    try:
        with open(f"{CG}/llama@{inst}.service/cgroup.procs") as f: pids = f.read().split()
    except Exception:
        return 0.0
    for pid in pids:
        try:
            for line in open(f"/proc/{pid}/status"):
                if line.startswith("VmRSS:"): tot += int(line.split()[1]); break
        except Exception:
            pass
    return tot / 1048576

def running_units():
    """-> {inst: {"state": active|activating, "age_s": seconds since the start began}}"""
    r = subprocess.run([SYSTEMCTL, "list-units", "llama@*", "--all", "--no-legend", "--plain", "--no-pager"], capture_output=True, text=True, timeout=10)
    insts = []
    for line in r.stdout.splitlines():
        p = line.split()
        if len(p) >= 3 and p[0].startswith("llama@") and p[0].endswith(".service") and p[2] in ("active", "activating", "reloading"):
            insts.append(p[0][6:-8])
    if not insts: return {}
    r = subprocess.run([SYSTEMCTL, "show", "-p", "Id,ActiveState,InactiveExitTimestampMonotonic"] + [f"llama@{i}.service" for i in insts],
                       capture_output=True, text=True, timeout=10)
    out, cur = {}, {}
    mono = time.monotonic()
    for line in r.stdout.splitlines() + [""]:
        if not line.strip():
            if cur.get("Id", "").startswith("llama@"):
                i = cur["Id"][6:-8]; ts = int(cur.get("InactiveExitTimestampMonotonic") or 0)
                if cur.get("ActiveState") in ("active", "activating", "reloading"):
                    out[i] = {"state": cur.get("ActiveState"), "age_s": (mono - ts / 1e6) if ts else 1e9}
            cur = {}
            continue
        k, _, v = line.partition("="); cur[k] = v
    return out

def expected_gb(inst, cat=None, peaks=None):
    cat = cat if cat is not None else catalog(); peaks = peaks if peaks is not None else _load_json(PEAKS_FILE, {})
    m = cat.get(inst) or {}
    return round(max(float(m.get("peak_rss_gb") or 0), 1.1 * float(m.get("size_gb") or 0), float(peaks.get(inst) or 0)), 2)

def protected(inst, cat=None):
    cat = cat if cat is not None else catalog(); c = conf()
    m = cat.get(inst) or {}
    return inst in c["protect"] or (m.get("kind") or "llm") in ("embed", "rerank")

def committed(exclude=(), units=None, cat=None, peaks=None):
    """-> (GiB committed by running llama units, per-unit detail)"""
    c = conf(); cat = cat if cat is not None else catalog(); peaks = peaks if peaks is not None else _load_json(PEAKS_FILE, {})
    units = units if units is not None else running_units()
    tot, det = 0.0, {}
    for i, u in units.items():
        if i in exclude: continue
        rss = unit_rss_gb(i)
        loading = u["state"] != "active" or u["age_s"] < c["loading_grace_s"]
        use = max(rss, expected_gb(i, cat, peaks)) if loading else rss
        tot += use; det[i] = {"rss_gb": round(rss, 2), "counted_gb": round(use, 2), "loading": loading, "state": u["state"]}
    return tot, det

def check(inst, peak_gb=0.0, exclude=()):
    """Would starting <inst> stay inside the budget?"""
    c = conf(); cat = catalog(); peaks = _load_json(PEAKS_FILE, {})
    tot, det = committed(tuple(exclude) + (inst,), cat=cat, peaks=peaks)
    need = max(float(peak_gb or 0), expected_gb(inst, cat, peaks))
    over = tot + need - c["budget_gb"]
    return {"fits": over <= 0, "committed_gb": round(tot, 2), "need_gb": round(need, 2), "budget_gb": c["budget_gb"],
            "over_gb": round(max(0.0, over), 2), "units": det}

def exclusive_blocker(inst, units=None, cat=None):
    """-> name of the active exclusive model that blocks <inst>, else None."""
    c = conf(); cat = cat if cat is not None else catalog()
    units = units if units is not None else running_units()
    m = cat.get(inst) or {}
    for ex, lst in (c.get("exclusive") or {}).items():
        if ex == inst or ex not in units: continue
        if inst in lst or m.get("keep_warm"): return ex
    return None

# ------------------------------------------------------------------ modelhub idle-loop hooks
_COOL = {}         # keep_warm inst -> time before which keep-warm must not restart it (pressure unload)
_SEEN = {}         # inst -> first seen running (this process)
_USE = {}          # inst -> last time its counters moved / a slot was busy
_CTR = {}          # inst -> last token counter sum
_LOGGED = {}       # inst -> last keep-warm block reason logged (log once per change)
EVENTS = []

def _event(log, msg):
    EVENTS.append({"t": int(time.time()), "msg": msg}); del EVENTS[:-30]
    if log: log("budget:", msg)

def keepwarm_blocked(inst, log=None):
    """True when keep-warm must not (re)start <inst> now (exclusive model up, pressure cooldown, or over budget)."""
    why = None
    try:
        units = running_units()
        ex = exclusive_blocker(inst, units)
        if ex: why = f"{ex} is running (exclusive)"
        elif _COOL.get(inst, 0) > time.time(): why = "pressure cooldown"
        elif _stopped_for_s(inst) < conf().get("keepwarm_settle_s", 90): why = "settling after a stop (a swap may be starting its replacement)"
        else:
            ck = check(inst)
            if not ck["fits"]: why = f"over budget by {ck['over_gb']} GB (committed {ck['committed_gb']} + need {ck['need_gb']} > {ck['budget_gb']})"
    except Exception as e:
        why = None
    if why != _LOGGED.get(inst):
        _LOGGED[inst] = why
        _event(log, f"keep-warm {inst}: " + (f"held, {why}" if why else "allowed"))
    return why is not None

def _stopped_for_s(inst):
    """Seconds since llama@<inst> last became inactive (1e9 if never / unknown)."""
    try:
        r = subprocess.run([SYSTEMCTL, "show", "-p", "InactiveEnterTimestampMonotonic", "--value", f"llama@{inst}.service"], capture_output=True, text=True, timeout=5)
        ts = int((r.stdout or "0").strip() or 0)
        return time.monotonic() - ts / 1e6 if ts else 1e9
    except Exception:
        return 1e9

def _metrics(port):
    """-> (token counter sum, requests_processing) or None"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=2) as r: txt = r.read().decode("utf-8", "replace")
    except Exception:
        return None
    s, proc = 0.0, 0.0
    for line in txt.splitlines():
        if line.startswith(("llamacpp:prompt_tokens_total ", "llamacpp:tokens_predicted_total ")): s += float(line.split()[1])
        elif line.startswith("llamacpp:requests_processing "): proc = float(line.split()[1])
    return s, proc

def _any_active(units_):
    if not units_: return False
    r = subprocess.run([SYSTEMCTL, "is-active"] + list(units_), capture_output=True, text=True, timeout=10)
    return any(x.strip() in ("active", "activating") for x in r.stdout.splitlines())

def tick(last_use, sysctl, log, held=None):
    """One pass: record observed RSS peaks, idle-TTL unload, pressure unload, write the state file."""
    c = conf(); cat = catalog(); peaks = _load_json(PEAKS_FILE, {}); t = time.time()
    units = running_units(); changed = False; info = {}
    for i, u in units.items():
        m = cat.get(i) or {}
        rss = unit_rss_gb(i)
        if u["state"] == "active" and rss > float(peaks.get(i) or 0) + 0.05: peaks[i] = round(rss, 2); changed = True
        _SEEN.setdefault(i, t)
        port = WAKE_BACKEND.get(i, m.get("port")); mt = _metrics(port) if port else None
        busy = False
        if mt is not None:
            if mt[1] > 0 or (i in _CTR and mt[0] != _CTR[i]): busy = True
            _CTR[i] = mt[0]
        if busy: _USE[i] = t
        last = max(_USE.get(i, 0), float(last_use.get(i, 0) or 0), _SEEN[i])
        prot = protected(i, cat)
        ttl = None
        if not prot and (m.get("kind") or "llm") == "llm" and not m.get("keep_warm") and not (m.get("hub") and m.get("members")):
            if i in (c.get("ttl") or {}): ttl = float(c["ttl"][i])
            elif i not in PINNED: ttl = float(c["idle_ttl_min"])
        info[i] = {"rss_gb": round(rss, 2), "expected_gb": expected_gb(i, cat, peaks), "idle_s": int(t - last), "busy": busy,
                   "protected": prot, "ttl_min": ttl, "state": u["state"]}
        if ttl and u["state"] == "active" and not busy and t - last >= 60 * ttl:
            if i in (c.get("ttl") or {}) and _any_active(c.get("ttl_skip_if_active") or []):
                continue
            try:
                sysctl("stop", i); _event(log, f"idle-unload {i} (idle {int((t - last) // 60)} min >= ttl {ttl:g})"); info[i]["state"] = "stopped"
            except Exception as e:
                _event(log, f"idle-unload {i} failed: {e}")
    for i in list(_SEEN):
        if i not in units: _SEEN.pop(i, None); _CTR.pop(i, None)
    avail = mem_available_gb()
    if avail < c["pressure_avail_gb"]:
        cand = [(v["rss_gb"], i) for i, v in info.items() if v["state"] == "active" and not v["protected"] and not v["busy"] and v["idle_s"] >= 60]
        if cand:
            _, i = max(cand)
            try:
                sysctl("stop", i); _event(log, f"pressure-unload {i} (MemAvailable {avail:.1f} GB < {c['pressure_avail_gb']} GB)")
                if (cat.get(i) or {}).get("keep_warm"): _COOL[i] = t + c["pressure_cooldown_s"]
                info[i]["state"] = "stopped"
            except Exception as e:
                _event(log, f"pressure-unload {i} failed: {e}")
        else:
            _event(log, f"pressure: MemAvailable {avail:.1f} GB but nothing idle and unprotected to unload")
    if changed: _save_json(PEAKS_FILE, peaks)
    tot, _ = committed(units=units, cat=cat, peaks=peaks)
    _save_json(STATE_FILE, {"t": int(t), "budget_gb": c["budget_gb"], "committed_gb": round(tot, 2), "mem_available_gb": round(avail, 2),
                            "pressure_avail_gb": c["pressure_avail_gb"], "units": info, "events": EVENTS[-30:]})

# ------------------------------------------------------------------ CLI
def gate(inst):
    """systemd ExecCondition: exit 0 = start, exit 1 = skip (not a failure). Fails open."""
    try:
        c = conf(); cat = catalog()
        if protected(inst, cat): return 0
        units = running_units(); units.pop(inst, None)
        if not (cat.get(inst) or {}).get("keep_warm"):
            # step 2: every start that is not a keep-warm model (coven wake/swap, research worker, coven-improve, janitor all use
            # plain systemctl and cannot be told apart here) is NEVER refused; the ExecStartPre "yield" step makes room instead.
            print(f"budget-gate: allow {inst} (not a keep-warm model; coven-family starts are never blocked)", file=sys.stderr)
            return 0
        ex = exclusive_blocker(inst, units, cat)
        if ex:
            print(f"budget-gate: not starting {inst}: {ex} is running (exclusive)", file=sys.stderr)
            return 1 if c.get("gate", True) else 0
        ck = check(inst)
        if not ck["fits"]:
            print(f"budget-gate: not starting {inst}: committed {ck['committed_gb']} GB + need {ck['need_gb']} GB > budget {ck['budget_gb']} GB "
                  f"(running: {', '.join(sorted(ck['units']))})", file=sys.stderr)
            return 1 if c.get("gate", True) else 0
        print(f"budget-gate: ok {inst}: {ck['committed_gb']} + {ck['need_gb']} <= {ck['budget_gb']} GB", file=sys.stderr)
        return 0
    except Exception as e:
        print(f"budget-gate: internal error ({e.__class__.__name__}: {e}); allowing {inst}", file=sys.stderr)
        return 0

def _busy_now(inst, cat):
    m = cat.get(inst) or {}; port = WAKE_BACKEND.get(inst, m.get("port"))
    mt = _metrics(port) if port else None
    return bool(mt and mt[1] > 0)

def yield_for(inst, dry=False):
    """systemd ExecStartPre=+ (root) for llama@<inst>: coven's swap has priority. Stop the keep-warm models (Dolphin, Hermes) that
    are in the way: all of them when <inst> is an exclusive model (gpt-oss-20b), otherwise just enough to fit the budget.
    Waits up to 20 s for an 8B that is mid-answer, then stops it anyway. Never fails the start (always exit 0)."""
    try:
        c = conf(); cat = catalog()
        if protected(inst, cat) or (cat.get(inst) or {}).get("keep_warm"): return 0
        units = running_units(); units.pop(inst, None)
        cand = [i for i in units if (cat.get(i) or {}).get("keep_warm") and not protected(i, cat)]
        if not cand: return 0
        if inst in (c.get("exclusive") or {}): victims = sorted(cand)
        else:
            over = check(inst)["over_gb"]; victims = []
            for i in sorted(cand, key=lambda i: -unit_rss_gb(i)):
                if over <= 0: break
                victims.append(i); over -= unit_rss_gb(i)
        t0 = time.time()
        for i in victims:
            while not dry and _busy_now(i, cat) and time.time() - t0 < 20: time.sleep(1)
            print(f"budget-yield: {'would stop' if dry else 'stopping'} {i} so {inst} can start (coven swap has priority)", file=sys.stderr)
            if not dry: subprocess.run([SYSTEMCTL, "stop", f"llama@{i}.service"], capture_output=True, text=True, timeout=120)
    except Exception as e:
        print(f"budget-yield: internal error ({e.__class__.__name__}: {e}); not yielding for {inst}", file=sys.stderr)
    return 0

if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "yield": sys.exit(yield_for(sys.argv[2], dry=bool(E("BUDGET_DRYRUN"))))
    if len(sys.argv) >= 3 and sys.argv[1] == "gate": sys.exit(gate(sys.argv[2]))
    if len(sys.argv) >= 2 and sys.argv[1] == "status":
        tot, det = committed(); print(json.dumps({"committed_gb": round(tot, 2), "budget_gb": conf()["budget_gb"], "mem_available_gb": round(mem_available_gb(), 2), "units": det}, indent=1)); sys.exit(0)
    if len(sys.argv) >= 3 and sys.argv[1] == "check": print(json.dumps(check(sys.argv[2]), indent=1)); sys.exit(0)
    print(__doc__); sys.exit(2)
