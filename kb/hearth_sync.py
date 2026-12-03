#!/usr/bin/env python3
"""arcis-hearth-sync: two-way PC <-> VPS hearth sync (Track B, ROADMAP item 11). VPS is primary.

Transport: the PC drops an encrypted hearth bundle (same format as arcis-hearth export: tar.gz, AES-256-CBC,
PBKDF2 200k, the kit's hearth.pass) into /srv/arcispc/inbox over its restricted sftp login; this tool
merges it into the live VPS hearth and writes the merged bundle to /srv/arcispc/outbox for the PC to import.
No new port, no cloud. Run as root (it stops arcis-bot for the ~1 s write, then starts it again).

Conflict rules (3-way, against the snapshot sent to the PC last time = base):
  memory.json   facts are keyed by id. Added on either side -> kept. Deleted on either side (was in base,
                now missing) -> deleted. Same id with different text -> VPS wins (conflict logged).
                Identical text under two ids -> one kept (VPS id preferred).
  sessions/     member sessions (m-*) never leave the VPS and are never taken from the PC. Otherwise: only on
                one side -> copied. Both sides, one a prefix of the other -> the longer one. Diverged -> VPS wins
                and the PC copy is kept beside it as <sid>.pc-conflict-<ts>.json (nothing is lost).
  inbox/        union by file name (VPS copy wins).
  routines.json, routine_state.json, confirm/, dgb/   VPS only (the PC runs with ARCIS_ROUTINES=off).

  arcis-hearth-sync merge --pc FILE [--dry-run]   merge one PC bundle (default: newest in the inbox)
  arcis-hearth-sync export-pc [--out FILE]        write a PC bundle of the VPS hearth (no member sessions)
  arcis-hearth-sync snapshot                      encrypted hearth snapshot to /var/backups/arcis-hearth (keep 8)
  arcis-hearth-sync init-base --from FILE           base = the bundle the PC imported last (first sync)
  arcis-hearth-sync status | selftest
"""
import argparse, copy, glob, hashlib, json, os, pwd, shutil, subprocess, sys, tarfile, tempfile, time

HEARTH = os.environ.get("HEARTH", "/var/lib/arcis")
STATE = os.environ.get("SYNC_STATE", "/var/lib/arcis-sync")
PASS = os.environ.get("SYNC_PASS", "/etc/arcis-hearth/hearth.pass")
INBOX = os.environ.get("SYNC_INBOX", "/srv/arcispc/inbox")
OUTBOX = os.environ.get("SYNC_OUTBOX", "/srv/arcispc/outbox")
SNAPS = os.environ.get("SYNC_SNAPS", "/var/backups/arcis-hearth")
KEEP_SNAPS = int(os.environ.get("SYNC_KEEP", "8"))
OWNER = os.environ.get("SYNC_OWNER", "arcis-bot")
SERVICE = os.environ.get("SYNC_SERVICE", "arcis-bot")
MAX_BUNDLE = 64 * 1024 * 1024

def log(msg):
    print("arcis-hearth-sync: " + msg, file=sys.stderr, flush=True)
    try: subprocess.run(["logger", "-t", "arcis-hearth-sync", "--", msg], timeout=5)
    except Exception: pass

def enc(src_dir, out, members_ok=True):
    with tempfile.TemporaryDirectory() as td:
        tgz = os.path.join(td, "h.tgz")
        with tarfile.open(tgz, "w:gz") as tf:
            for root, dirs, files in os.walk(src_dir):
                rel = os.path.relpath(root, src_dir)
                for f in files:
                    if f.endswith(".tmp"): continue
                    rp = os.path.normpath(os.path.join(rel, f))
                    if not members_ok and rp.startswith("sessions/m-"): continue
                    if not members_ok and (rp.startswith("confirm/")): continue
                    tf.add(os.path.join(root, f), arcname="./" + rp)
        tmp = out + ".part"
        subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt", "-pass", "file:" + PASS,
                        "-in", tgz, "-out", tmp], check=True)
        os.replace(tmp, out)

def dec(bundle, dest):
    if os.path.getsize(bundle) > MAX_BUNDLE: raise ValueError("bundle too large")
    with tempfile.TemporaryDirectory() as td:
        tgz = os.path.join(td, "h.tgz")
        subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-pass", "file:" + PASS,
                        "-in", bundle, "-out", tgz], check=True, stderr=subprocess.DEVNULL)
        with tarfile.open(tgz, "r:gz") as tf:
            for m in tf.getmembers():
                n = os.path.normpath(m.name)
                if n.startswith("..") or os.path.isabs(n) or not (m.isfile() or m.isdir()): raise ValueError(f"unsafe member {m.name!r}")
            tf.extractall(dest, filter="data")

def load_json(p, default):
    try:
        with open(p, encoding="utf-8") as f: return json.load(f)
    except Exception: return default

def read_side(d):
    side = {"memory": load_json(os.path.join(d, "memory.json"), []), "sessions": {}, "inbox": {}}
    sd = os.path.join(d, "sessions")
    for p in glob.glob(os.path.join(sd, "*.json")):
        sid = os.path.basename(p)[:-5]
        if "." in sid: continue
        side["sessions"][sid] = load_json(p, [])
    for p in glob.glob(os.path.join(d, "inbox", "*.json")):
        with open(p, "rb") as f: side["inbox"][os.path.basename(p)] = f.read()
    return side

def norm(t): return " ".join(str(t).lower().split())

def merge(base, vps, pc):
    """Pure 3-way merge. base = {"memory": [...], "sessions": {sid: n_msgs}} (may be empty on first sync)."""
    rep = {"facts_added_from_pc": 0, "facts_deleted_by_pc": 0, "facts_deleted_on_vps": 0, "fact_conflicts": [],
           "sessions_from_pc": [], "sessions_conflict": [], "inbox_from_pc": 0, "dupes_dropped": 0}
    B = {f["id"] for f in base.get("memory", [])}
    V = {f["id"]: f for f in vps["memory"]}; P = {f["id"]: f for f in pc["memory"]}
    del_v = B - set(V); del_p = B - set(P)
    out = {}
    for i, f in V.items():
        if i in del_p: rep["facts_deleted_by_pc"] += 1; continue
        out[i] = f
    for i, f in P.items():
        if i in del_v: rep["facts_deleted_on_vps"] += 1; continue
        if i in out:
            if out[i].get("text") != f.get("text"): rep["fact_conflicts"].append(i)
            continue
        out[i] = f; rep["facts_added_from_pc"] += 1
    seen = {}; mem = []
    for f in sorted(out.values(), key=lambda f: (0 if f["id"] in V else 1, f.get("t", 0))):
        k = norm(f.get("text", ""))
        if k in seen: rep["dupes_dropped"] += 1; continue
        seen[k] = 1; mem.append(f)
    mem.sort(key=lambda f: f.get("t", 0))
    sessions = {}; conflicts = {}
    for sid in set(vps["sessions"]) | set(pc["sessions"]):
        v = vps["sessions"].get(sid); p = pc["sessions"].get(sid)
        if sid.startswith("m-"):
            if v is not None: sessions[sid] = v
            continue
        if p is None: sessions[sid] = v
        elif v is None: sessions[sid] = p; rep["sessions_from_pc"].append(sid)
        elif v == p: sessions[sid] = v
        elif p[:len(v)] == v: sessions[sid] = p; rep["sessions_from_pc"].append(sid)
        elif v[:len(p)] == p: sessions[sid] = v
        else: sessions[sid] = v; conflicts[sid] = p; rep["sessions_conflict"].append(sid)
    inbox = dict(pc["inbox"]); rep["inbox_from_pc"] = len(set(pc["inbox"]) - set(vps["inbox"])); inbox.update(vps["inbox"])
    return {"memory": mem, "sessions": sessions, "conflicts": conflicts, "inbox": inbox}, rep

def write_atomic(p, data, uid, gid):
    tmp = p + ".tmp"
    with open(tmp, "wb") as f: f.write(data)
    os.chmod(tmp, 0o600)
    if uid is not None: os.chown(tmp, uid, gid)
    os.replace(tmp, p)

def apply(merged, vps, dest, ts):
    try: pw = pwd.getpwnam(OWNER); uid, gid = pw.pw_uid, pw.pw_gid
    except KeyError: uid = gid = None
    changed = []
    if merged["memory"] != vps["memory"]:
        write_atomic(os.path.join(dest, "memory.json"), json.dumps(merged["memory"]).encode(), uid, gid); changed.append("memory.json")
    os.makedirs(os.path.join(dest, "sessions"), exist_ok=True)
    for sid, msgs in merged["sessions"].items():
        if vps["sessions"].get(sid) != msgs:
            write_atomic(os.path.join(dest, "sessions", sid + ".json"), json.dumps(msgs).encode(), uid, gid); changed.append("sessions/" + sid)
    for sid, msgs in merged["conflicts"].items():
        write_atomic(os.path.join(dest, "sessions", f"{sid}.pc-conflict-{ts}.json"), json.dumps(msgs).encode(), uid, gid); changed.append(f"sessions/{sid}.pc-conflict")
    os.makedirs(os.path.join(dest, "inbox"), exist_ok=True)
    for n, raw in merged["inbox"].items():
        if n not in vps["inbox"]: write_atomic(os.path.join(dest, "inbox", n), raw, uid, gid); changed.append("inbox/" + n)
    return changed

def systemctl(*a):
    return subprocess.run(["systemctl", *a], timeout=60).returncode

def save_base(merged_memory, sessions):
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    write_atomic(os.path.join(STATE, "base.json"), json.dumps({"memory": merged_memory, "sessions": {k: len(v) for k, v in sessions.items()},
                                                              "t": time.time()}).encode(), None, None)

def publish(ts, pc_name, rep):
    """Merged VPS hearth (without member sessions / confirms) -> outbox for the PC."""
    if not os.path.isdir(OUTBOX): log(f"outbox {OUTBOX} missing; skipped publish"); return None
    name = f"hearth-sync-{ts}.arcis-hearth"; out = os.path.join(OUTBOX, name)
    enc(HEARTH, out, members_ok=False)
    h = hashlib.sha256(open(out, "rb").read()).hexdigest()
    gid = None
    try:
        import grp; gid = grp.getgrnam("arcispc").gr_gid
    except Exception: pass
    for p in [out]:
        os.chmod(p, 0o640)
        if gid is not None: os.chown(p, 0, gid)
    st = {"bundle": name, "sha256": h, "pc_bundle": pc_name, "t": ts, "report": rep}
    sp = os.path.join(OUTBOX, "hearth-sync-latest.json")
    write_atomic(sp, json.dumps(st, indent=1).encode(), 0, gid if gid is not None else 0); os.chmod(sp, 0o640)
    for old in sorted(glob.glob(os.path.join(OUTBOX, "hearth-sync-2*.arcis-hearth")))[:-3]: os.remove(old)
    return st

def snapshot(tag="scheduled"):
    os.makedirs(SNAPS, mode=0o700, exist_ok=True)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out = os.path.join(SNAPS, f"hearth-{ts}-{tag}.arcis-hearth")
    enc(HEARTH, out)
    with tempfile.TemporaryDirectory() as td: dec(out, td)    # verify it decrypts and unpacks
    os.chmod(out, 0o600)
    snaps = sorted(glob.glob(os.path.join(SNAPS, "hearth-*.arcis-hearth")))
    for old in snaps[:-KEEP_SNAPS]: os.remove(old)
    log(f"snapshot {os.path.basename(out)} ({os.path.getsize(out)} bytes, verified); kept {min(len(snaps), KEEP_SNAPS)}")
    return out

def cmd_merge(a):
    pc = a.pc
    if not pc:
        c = sorted(glob.glob(os.path.join(INBOX, "pc-hearth-*.arcis-hearth")))
        if not c: log("nothing in inbox"); return 0
        pc = c[-1]
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    base = load_json(os.path.join(STATE, "base.json"), {})
    with tempfile.TemporaryDirectory() as td:
        dec(pc, td); pcs = read_side(td)
    if a.dry_run:
        merged, rep = merge(base, read_side(HEARTH), pcs)
        print(json.dumps({"dry_run": True, "pc_bundle": os.path.basename(pc), "first_sync": not base, "report": rep,
                          "memory_after": len(merged["memory"])}, indent=1)); return 0
    snapshot("pre-sync")
    systemctl("stop", SERVICE)
    try:
        vps = read_side(HEARTH)
        merged, rep = merge(base, vps, pcs)
        changed = apply(merged, vps, HEARTH, ts)
    finally:
        systemctl("start", SERVICE)
    save_base(merged["memory"], merged["sessions"])
    st = publish(ts, os.path.basename(pc), rep)
    done = os.path.join(STATE, "done"); os.makedirs(done, mode=0o700, exist_ok=True)
    if os.path.dirname(os.path.abspath(pc)) == os.path.abspath(INBOX): shutil.move(pc, os.path.join(done, os.path.basename(pc)))
    for old in sorted(glob.glob(os.path.join(done, "*")))[:-5]: os.remove(old)
    log(f"merged {os.path.basename(pc)}: {json.dumps(rep)}; changed {len(changed)} files")
    print(json.dumps({"report": rep, "changed": changed, "published": st and st["bundle"]}, indent=1))
    return 0

def cmd_export_pc(a):
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out = a.out or os.path.join(OUTBOX, f"hearth-sync-{ts}.arcis-hearth")
    enc(HEARTH, out, members_ok=False)
    save_base(read_side(HEARTH)["memory"], {k: v for k, v in read_side(HEARTH)["sessions"].items() if not k.startswith("m-")})
    print(out); return 0

def selftest():
    f = lambda i, t, ts=0: {"id": i, "t": ts, "text": t}
    base = {"memory": [f("a", "A", 1), f("b", "B", 2), f("c", "C", 3)]}
    vps = {"memory": [f("a", "A", 1), f("b", "B", 2), f("v1", "new on vps", 5), f("x", "dup text", 6)],     # c deleted on vps
           "sessions": {"s1": [1, 2], "s2": [1, 2, 3], "m-bob-main": [9], "s4": [1, 2]}, "inbox": {"i1.json": b"v"}}
    pc = {"memory": [f("a", "A changed", 1), f("c", "C", 3), f("p1", "new on pc", 7), f("y", "Dup  Text", 8)],  # b deleted on pc
          "sessions": {"s1": [1, 2, 3, 4], "s2": [1, 2, 9], "m-bob-main": [7, 7], "s3": [5]}, "inbox": {"i2.json": b"p"}}
    m, r = merge(base, vps, pc)
    ids = [x["id"] for x in m["memory"]]
    assert ids == ["a", "v1", "x", "p1"], ids                       # b deleted by pc, c deleted on vps, y dup of x
    assert m["memory"][0]["text"] == "A" and r["fact_conflicts"] == ["a"]   # VPS wins on same-id conflict
    assert m["sessions"]["s1"] == [1, 2, 3, 4]                       # pc extended -> longer kept
    assert m["sessions"]["s2"] == [1, 2, 3] and m["conflicts"]["s2"] == [1, 2, 9]
    assert m["sessions"]["m-bob-main"] == [9]                        # member sessions never from pc
    assert m["sessions"]["s3"] == [5] and m["sessions"]["s4"] == [1, 2]
    assert set(m["inbox"]) == {"i1.json", "i2.json"}
    m0, _ = merge({}, vps, pc)                                       # first sync: union, nothing deleted
    assert {"a", "b", "c", "v1", "x", "p1"} <= {x["id"] for x in m0["memory"]}
    print("selftest ok"); return 0

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    m = sp.add_parser("merge"); m.add_argument("--pc"); m.add_argument("--dry-run", action="store_true")
    e = sp.add_parser("export-pc"); e.add_argument("--out")
    ib = sp.add_parser("init-base"); ib.add_argument("--from", dest="src", required=True)
    sp.add_parser("snapshot"); sp.add_parser("status"); sp.add_parser("selftest")
    a = ap.parse_args()
    if a.cmd == "selftest": return selftest()
    if os.geteuid() != 0: print("run as root", file=sys.stderr); return 1
    if not os.path.isfile(PASS): print(f"missing passfile {PASS}", file=sys.stderr); return 1
    if a.cmd == "merge": return cmd_merge(a)
    if a.cmd == "export-pc": return cmd_export_pc(a)
    if a.cmd == "snapshot": snapshot(); return 0
    if a.cmd == "init-base":   # base = the bundle the PC last imported (e.g. the kit's hearth-*.arcis-hearth)
        with tempfile.TemporaryDirectory() as td:
            dec(a.src, td); s = read_side(td)
        save_base(s["memory"], {k: v for k, v in s["sessions"].items() if not k.startswith("m-")}); print("base set from", a.src); return 0
    if a.cmd == "status":
        b = load_json(os.path.join(STATE, "base.json"), {})
        print(json.dumps({"base_facts": len(b.get("memory", [])), "base_time": b.get("t"),
                          "snapshots": sorted(os.path.basename(p) for p in glob.glob(os.path.join(SNAPS, "*.arcis-hearth")))[-KEEP_SNAPS:],
                          "inbox": sorted(os.path.basename(p) for p in glob.glob(os.path.join(INBOX, "*.arcis-hearth")))}, indent=1)); return 0

if __name__ == "__main__":
    sys.exit(main())
