#!/usr/bin/env python3
"""Paper desk guard sidecar (t365u, 2026-12-03). PAPER ONLY, stdlib only, read-only on every ledger file.

Runs from goji's crontab at :20 each hour under the desk's own /opt/arcis/paper/.run.lock (never mid-tick), and from
run_report.sh for the noon report section. For each ledger it reads NEW fill rows (trades.csv / SOLF events) and:
  * gives every fill an evidence id (guard/evidence.csv: id -> ledger, source file, row number)
  * runs the advisory risk review on entries with per-ledger caps (guard/caps.json); would-veto lines go to guard/guard.log
  * appends a decision record to guard/decisions.jsonl and settles entries/exits at +1d/+7d/+30d from the ledger's own marks
  * passes every copied text field (notes, token symbols, feed errors, judge reasons) through the injection guard
It never writes under state/ (the Live page globs state/*.json), never changes a ledger, never blocks a fill.
Usage: post.py            scan new rows (first run backfills history as mode=replay)
       post.py --report   scan, then print the noon-report section
       post.py --replay   print what the review would have vetoed over all history (bot caps vs $20 caps); writes nothing"""
import bisect, csv, datetime as dt, json, os, sys, time
from zoneinfo import ZoneInfo
ET = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import desk_guard as G
PAPER = True
assert PAPER is True
DESK = os.environ.get("PAPER_DESK", os.path.dirname(HERE))
OUT = os.environ.get("GUARD_DIR", HERE)
CAPS_PATH = os.path.join(HERE, "caps.json")
HORIZONS = (1, 7, 30)
DAY = 86400000

def ms(s):
    s = str(s).strip().replace("Z", "+00:00")
    if " " in s and "T" not in s: s = s.replace(" ", "T")
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None: d = d.replace(tzinfo=dt.timezone.utc)
    return int(d.timestamp() * 1000)

def fnum(x, d=0.0):
    try: v = float(x); return v if v == v else d
    except Exception: return d

def rcsv(p):
    """Rows of a CSV; a trailing line without its newline (a writer mid-append, e.g. GRIDC under its own lock) is skipped
    and picked up complete on the next run."""
    try:
        with open(p, newline="") as f: txt = f.read()
    except FileNotFoundError: return []
    if txt and not txt.endswith("\n"): txt = txt[:txt.rfind("\n") + 1]
    return list(csv.DictReader(txt.splitlines(True)))

def rjson(p, d=None):
    try:
        with open(p) as f: return json.load(f)
    except Exception: return d

# ---------------------------------------------------------------- ledger adapters: fills + equity/mark series
DESK_SIDES = {"BUY": "entry", "SELL": "exit", "OPEN": "seed", "START": "seed"}
LC_SIDES = {"grid_buy": "entry", "grid_sell": "exit", "init_buy": "seed", "route_sell": "exit"}

def ledgers():
    """name -> dict(src (relative to DESK), kind, mark_assets). Only ledgers whose files exist are returned."""
    L = {"S1F": dict(src="state/S1F.trades.csv", eq="state/S1F.equity.csv", kind="desk", state="state/S1F.json", home="DGB", eqcol="usd_total", unitcol="dgb_equivalent"),
         "S1X": dict(src="state/S1X.trades.csv", eq="state/S1X.equity.csv", kind="desk", state="state/S1X.json", home="XMR", eqcol="usd_total", unitcol="xmr_equivalent"),
         "S1XG": dict(src="state/S1XG.trades.csv", eq="state/S1XG.equity.csv", kind="desk", state="state/S1XG.json", home="XMR", eqcol="usd_total", unitcol="xmr_equivalent"),
         "GRIDC": dict(src="gridcombo/state/GRIDC.trades.csv", eq="gridcombo/state/GRIDC.equity.csv", kind="desk", state="gridcombo/state/GRIDC.json", home="DGB", eqcol="usd_total", unitcol="dgb_count_equiv"),
         "LCG": dict(src="state/LCG.trades.csv", eq="state/LCG.equity.csv", kind="lc", state="state/LCG.json", eqcol="value_usd"),
         "LCR": dict(src="state/LCR.trades.csv", eq="state/LCR.equity.csv", kind="lc", state="state/LCR.json", eqcol="value_usd"),
         "SOLF": dict(src="solf/state.json", eq="solf/logs/decisions.jsonl", kind="solf")}
    return {k: v for k, v in L.items() if os.path.exists(os.path.join(DESK, v["src"]))}

def fills(name, L):
    """All fill rows of a ledger, normalized, in file order. row = 1-based data row (csv) or event index (SOLF)."""
    p = os.path.join(DESK, L["src"]); out = []
    if L["kind"] in ("desk", "lc"):
        for i, r in enumerate(rcsv(p), 1):
            if L["kind"] == "desk":
                act = r.get("action", ""); side = DESK_SIDES.get(act, "other"); asset = r.get("asset", "")
            else:
                act = r.get("action", ""); side = LC_SIDES.get(act, "other"); asset = r.get("coin", "")
            try: t = ms(r.get("bar_utc", ""))
            except Exception: continue
            out.append(dict(ledger=name, src=L["src"], row=i, t=t, tick=r.get("bar_utc", ""), action=act, side=side, asset=asset,
                            qty=fnum(r.get("qty")), price=fnum(r.get("price")), usd=abs(fnum(r.get("usd"))), note=r.get("note", ""),
                            strict=(L["kind"] == "lc")))
    else:
        s = rjson(p, {}) or {}
        for i, e in enumerate(s.get("events") or [], 1):
            k = e.get("kind", ""); side = {"BUY": "entry", "SELL": "exit"}.get(k)
            if not side: continue
            try: t = ms(e.get("time_et", ""))
            except Exception: continue
            dec = int(e.get("decimals") or 0); q = fnum(e.get("qty_atoms")) / (10 ** dec) if dec else fnum(e.get("qty_atoms"))
            usd = fnum(e.get("spent_usd")) if side == "entry" else fnum(e.get("proceeds_usd"))
            out.append(dict(ledger=name, src=L["src"], row=i, t=t, tick=e.get("time_et", ""), action=k, side=side, asset=e.get("symbol", ""),
                            qty=q, price=fnum(e.get("entry_price_usd")), usd=abs(usd), note=e.get("reason", ""), strict=True))
    return out

def series(name, L):
    """Sorted [(t_ms, equity_usd, {asset: mark})]. Marks come from the ledger's own equity file."""
    p = os.path.join(DESK, L["eq"]); rows = []
    if L["kind"] == "desk":
        for r in rcsv(p):
            try: t = ms(r["bar_utc"])
            except Exception: continue
            u = fnum(r.get(L["eqcol"])); n = fnum(r.get(L["unitcol"]))
            rows.append((t, u, {L["home"]: u / n} if n > 0 else {}))
    elif L["kind"] == "lc":
        for r in rcsv(p):
            try: t = ms(r["bar_utc"])
            except Exception: continue
            mk = {k[:-4]: fnum(v) for k, v in r.items() if k and k.endswith("_mid") and fnum(v) > 0}
            rows.append((t, fnum(r.get(L["eqcol"])), mk))
    else:
        s = rjson(os.path.join(DESK, L["src"]), {}) or {}
        try: rows.append((ms(s.get("created_et")), fnum(s.get("start_usd"), 20.0), {}))
        except Exception: pass
        try:
            with open(p) as f:
                for line in f:
                    try: d = json.loads(line)
                    except Exception: continue
                    if d.get("kind") != "SUMMARY": continue
                    v = d.get("value") or {}
                    try: rows.append((ms(d.get("time_et")), fnum(v.get("usd")), {}))
                    except Exception: pass
        except FileNotFoundError: pass
    rows.sort(key=lambda x: x[0])
    return rows

class Series:
    def __init__(self, rows):
        self.rows = rows; self.ts = [r[0] for r in rows]; self.peak = []
        m = 0.0
        for r in rows: m = max(m, r[1]); self.peak.append(m)
    def before(self, t, strict):
        """(equity, peak) of the last row at/before t (strictly before t-1s when strict). None if none."""
        i = bisect.bisect_left(self.ts, t - 1000) - 1 if strict else bisect.bisect_right(self.ts, t) - 1
        if i < 0: return None
        return self.rows[i][1], self.peak[i]
    def mark_at_or_after(self, t, asset):
        i = bisect.bisect_left(self.ts, t)
        while i < len(self.rows):
            m = self.rows[i][2].get(asset)
            if m: return self.rows[i][0], m
            i += 1
        return None
    def last(self): return self.rows[-1] if self.rows else None

def live_exposure(name, L, S):
    """Exposure (coin value / equity) from the current ledger state; None when it cannot be computed."""
    last = S.last()
    if not last or last[1] <= 0: return None
    if L["kind"] == "desk":
        st = rjson(os.path.join(DESK, L["state"]), {}) or {}
        mk = last[2].get(L["home"]); q = fnum((st.get("h") or {}).get(L["home"]))
        return (q * mk) / last[1] if mk else None
    if name == "LCG":
        rows = rcsv(os.path.join(DESK, L["eq"]))
        if not rows: return None
        # LCG.equity.csv: <C>_usd is the sleeve's USD CASH; coin value = <C>_coin * <C>_mid
        r = rows[-1]; coin = sum(fnum(r.get(k)) * fnum(r.get(k[:-5] + "_mid")) for k in r if k and k.endswith("_coin"))
        return coin / last[1]
    return None

def assess(f, caps, S, n_in_tick, exposure=None):
    eb = S.before(f["t"], f["strict"])
    eq, peak = eb if eb else (0.0, 0.0)
    v = G.review(caps, dict(ledger=f["ledger"], buy_usd=f["usd"], equity_before=eq, peak_usd=peak, trades_in_tick=n_in_tick,
                            exposure_after_frac=exposure, exposure_increases=True))
    v["equity_before"] = round(eq, 4); v["peak_usd"] = round(peak, 4)
    return v

def tick_counts(rows):
    c = {}
    for f in rows: c[(f["ledger"], f["tick"])] = c.get((f["ledger"], f["tick"]), 0) + 1
    return c

# ---------------------------------------------------------------- outputs (append-only, under guard/ only)
def P(n): return os.path.join(OUT, n)
def append(name, lines):
    if not lines: return
    with open(P(name), "a") as f:
        for l in lines: f.write(l if l.endswith("\n") else l + "\n")
def et(t_ms): return dt.datetime.fromtimestamp(t_ms / 1000, ET).strftime("%Y-%m-%d %H:%M")
def now_et(): return dt.datetime.now(ET).isoformat(timespec="seconds")

def scan(write=True):
    t0 = time.time()
    caps = G.load_caps(CAPS_PATH); cur = rjson(P("cursor.json"), None)
    first = cur is None; cur = cur or {"seen": {}, "open": [], "deployed_ms": int(time.time() * 1000)}
    mode = "replay" if first else "live"
    evid, dec, glog, inj_total = [], [], [], 0
    stamp = now_et(); summary = {}
    for name, L in ledgers().items():
        rows = fills(name, L); S = Series(series(name, L)); seen = int(cur["seen"].get(name, 0))
        if seen > len(rows): seen = 0   # file rotated/reset: rescan, ids are stable so duplicates are recognisable
        new = rows[seen:]; counts = tick_counts(rows); c = G.caps_for(caps, name)
        last_tick = new[-1]["tick"] if new else None
        exp_now = live_exposure(name, L, S) if (new and not first) else None
        led = dict(new=len(new), entries=0, vetoes=0)
        for f in new:
            note, fl1 = G.neutralize(f["note"]); asset, fl2 = G.neutralize(f["asset"]); flags = fl1 + [x for x in fl2 if x not in fl1]
            inj_total += 1 if flags else 0
            ev = G.evidence_id(name, f["src"], f["row"], f["tick"], f["action"], f["asset"], f["qty"], f["price"], f["usd"])
            evid.append([ev, name, f["src"], f["row"], f["tick"], f["action"], asset, f"{f['usd']:.4f}"])
            rec = dict(type="decision", id=ev, mode=mode, ledger=name, t_ms=f["t"], tick=f["tick"], side=f["side"], action=f["action"],
                       asset=asset, qty=f["qty"], price=f["price"], usd=round(f["usd"], 4), note=note[:200], inject_flags=flags,
                       logged_et=stamp)
            if f["side"] == "entry":
                exp = exp_now if (f["tick"] == last_tick) else None
                v = assess(f, c, S, counts.get((name, f["tick"]), 1), exp)
                rec["review"] = dict(approve=v["approve"], rule=v["rule"], value=v["value"], cap=v["cap"], reason=v["reason"],
                                     equity_before=v["equity_before"], peak_usd=v["peak_usd"], exposure_checked=exp is not None)
                led["entries"] += 1
                if not v["approve"]:
                    led["vetoes"] += 1
                    glog.append(f"{stamp} WOULD-VETO {mode} {name} {f['action']} {asset} ${f['usd']:.2f} {ev}: {v['reason']} (advisory; fill stands)")
                elif mode == "live":
                    glog.append(f"{stamp} OK {name} {f['action']} {asset} ${f['usd']:.2f} {ev}: {v['reason']}")
            elif mode == "live":
                glog.append(f"{stamp} {f['side'].upper()} {name} {f['action']} {asset} ${f['usd']:.2f} {ev}")
            if flags: glog.append(f"{stamp} INJECTION-FLAG {name} {ev}: {','.join(flags)} (text neutralized in guard logs)")
            dec.append(rec)
            if f["side"] in ("entry", "exit") and f["price"] > 0:
                cur["open"].append(dict(id=ev, ledger=name, t=f["t"], side=f["side"], asset=f["asset"], price=f["price"], done=[]))
        cur["seen"][name] = len(rows); summary[name] = led
    # settle at +1/+7/+30 days with the ledger's own marks (entry: px_h/px-1; exit: px/px_h-1 = what the sale avoided)
    marks = {name: Series(series(name, L)) for name, L in ledgers().items()}
    keep = []
    for o in cur["open"]:
        S = marks.get(o["ledger"])
        for h in HORIZONS:
            if h in o["done"] or S is None: continue
            m = S.mark_at_or_after(o["t"] + h * DAY, o["asset"])
            if not m: continue
            r = (m[1] / o["price"] - 1) if o["side"] == "entry" else (o["price"] / m[1] - 1)
            dec.append(dict(type="settle", id=o["id"], ledger=o["ledger"], side=o["side"], asset=o["asset"], h_days=h, mark_t_ms=m[0],
                            mark=m[1], entry_price=o["price"], ret=round(r, 6), logged_et=stamp))
            o["done"].append(h)
        unsettleable = S is None or not any(S.rows[i][2].get(o["asset"]) for i in range(len(S.rows)))
        if len(o["done"]) < len(HORIZONS) and not unsettleable: keep.append(o)
    cur["open"] = keep
    secs = time.time() - t0
    glog.append(f"{stamp} RUN mode={mode} new={sum(v['new'] for v in summary.values())} entries={sum(v['entries'] for v in summary.values())} "
                f"would_veto={sum(v['vetoes'] for v in summary.values())} inject_flags={inj_total} open_settle={len(keep)} secs={secs:.2f}")
    if write:
        newfile = not os.path.exists(P("evidence.csv"))
        with open(P("evidence.csv"), "a", newline="") as f:
            w = csv.writer(f)
            if newfile: w.writerow(["ev_id", "ledger", "source_file", "row", "tick", "action", "asset", "usd"])
            w.writerows(evid)
        append("decisions.jsonl", [json.dumps(r, separators=(",", ":"), default=str) for r in dec])
        append("guard.log", glog)
        tmp = P("cursor.json.tmp")
        with open(tmp, "w") as f: json.dump(cur, f)
        os.replace(tmp, P("cursor.json"))
    return summary, glog, secs

# ---------------------------------------------------------------- noon report section
def report():
    caps = G.load_caps(CAPS_PATH); recs = []
    try:
        with open(P("decisions.jsonl")) as f: recs = [json.loads(l) for l in f if l.strip()]
    except FileNotFoundError: pass
    cur = rjson(P("cursor.json"), {}) or {}; dep = cur.get("deployed_ms", 0)
    print("--- desk guard (advisory: risk review, decision log, evidence ids, injection guard; PAPER ONLY; not an alpha signal) ---")
    dc = [r for r in recs if r.get("type") == "decision"]; st = [r for r in recs if r.get("type") == "settle"]
    for name in sorted({r["ledger"] for r in dc}):
        c = G.caps_for(caps, name); d = [r for r in dc if r["ledger"] == name]
        ent = [r for r in d if r["side"] == "entry"]; ve = [r for r in ent if not r.get("review", {}).get("approve", True)]
        live_ve = [r for r in ve if r.get("mode") == "live"]
        print(f"{name}: fills {len(d)}, entries {len(ent)}, would-veto {len(ve)} (since deploy {len(live_ve)}); caps pos {c['max_position_frac']:.0%} "
              f"exp {c['max_exposure_frac']:.0%} dd {c['max_drawdown_from_peak']:.0%} fills/tick {int(c['max_trades_per_tick'])} small-buy <=${c['small_buy_usd']:.2f}")
        for h in HORIZONS:
            rs = [r["ret"] for r in st if r["ledger"] == name and r["h_days"] == h and r["side"] == "entry"]
            if rs:
                avg = G.calc(f"({sum(rs):.10f})/{len(rs)}*100")
                win = G.calc(f"{sum(1 for x in rs if x > 0)}/{len(rs)}*100")
                print(f"   entries settled +{h}d: n={len(rs)} avg {avg:+.2f}% price move after buy, up {win:.0f}% of the time")
    last = [r for r in dc if r.get("mode") == "live"][-5:]
    if last:
        print("latest fills (evidence ids):")
        for r in last:
            rv = r.get("review"); tag = "" if not rv else (" ok" if rv["approve"] else f" WOULD-VETO {rv['rule']}")
            print(f"   {r['id']} {r['ledger']} {r['action']} {r['asset']} ${r['usd']:.2f} @ {r['tick']}{tag}")
    fl = [r for r in dc if r.get("inject_flags")]
    print(f"injection guard: {len(fl)} fill text field(s) flagged and neutralized" + (f"; rugdesk external text flagged: {rug_scan()}" if os.path.isdir(os.path.join(DESK, 'rugdesk')) else ""))
    print(f"files: {OUT}/decisions.jsonl, evidence.csv, guard.log  (deployed {et(dep) if dep else '?'} ET)")

def rug_scan():
    """Detect-only injection scan of rugdesk external text (token symbols, judge reasons). Does not touch the rugdesk."""
    n = 0
    for fn, cols in (("rugdesk/trades.csv", ("symbol",)), ("rugdesk/checks.csv", ("symbol", "reason")), ("rugdesk/grok_seen.csv", ("symbol",))):
        for r in rcsv(os.path.join(DESK, fn))[-2000:]:
            if any(G.neutralize(r.get(c, ""))[1] for c in cols): n += 1
    return n

# ---------------------------------------------------------------- replay (read-only)
def replay():
    t0 = time.time(); caps = G.load_caps(CAPS_PATH); res = {}
    for name, L in ledgers().items():
        rows = fills(name, L); S = Series(series(name, L)); counts = tick_counts(rows)
        ent = [f for f in rows if f["side"] == "entry"]
        res[name] = dict(entries=len(ent), usd=[f["usd"] for f in ent], bot=[], desk=[])
        for f in ent:
            n = counts.get((name, f["tick"]), 1)
            for key, c in (("bot", dict(G.BOT_CAPS)), ("desk", G.caps_for(caps, name))):
                v = assess(f, c, S, n)
                if not v["approve"]: res[name][key].append((f, v))
    secs = time.time() - t0
    print(f"replay over full history, {sum(r['entries'] for r in res.values())} entries, {secs:.2f}s (exposure not reconstructable historically: checked live only)")
    for name, r in res.items():
        us = r["usd"]; rng = f"${min(us):.2f}-${max(us):.2f}" if us else "-"
        print(f"{name}: entries {r['entries']} sizes {rng}; would-veto with bot S1/S5 caps {len(r['bot'])}, with $20 desk caps {len(r['desk'])}")
        for key in ("bot", "desk"):
            for f, v in r[key]:
                print(f"   [{key}] {et(f['t'])} ET {f['action']} {G.neutralize(f['asset'])[0]} ${f['usd']:.2f}: {v['reason']}")
    return res

if __name__ == "__main__":
    a = sys.argv[1:]
    if "--replay" in a: replay()
    else:
        summary, glog, secs = scan(write=True)
        if "--report" in a:
            try: report()
            except Exception as e: print(f"desk guard report section unavailable ({type(e).__name__}: {str(e)[:120]}); ledgers unaffected")
