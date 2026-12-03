#!/usr/bin/env python3
"""Arcis paper-desk auxiliary (Track E).

PAPER ONLY. No wallets, keys, orders, or live execution.
- Local price-feed cache + history store (SQLite)
- Online refresh (Crypto.com, Binance fallback) with graceful outage fallback
- Backtest queue that replays S1/S5 via arcis-dgb on cached history
- Prometheus metrics on 127.0.0.1 only

Stdlib only. Safe to run as user arcis-bot.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
SYMBOLS = ("DGB", "BTC", "LTC", "SOL")
BINANCE = {
    "DGB": "DGBUSDT",
    "BTC": "BTCUSDT",
    "LTC": "LTCUSDT",
    "SOL": "SOLUSDT",
}
CRYPTOCOM = {
    "DGB": "DGB_USD",
    "BTC": "BTC_USDT",
    "LTC": "LTC_USDT",
    "SOL": "SOL_USDT",
}
UA = "ArcisFeedCache/1.0 (paper-only; no keys)"
DEFAULT_LOOKBACK_DAYS = 400
SEED_CANDIDATES = (
    "/opt/arcis/arcis-bot/src/arcis-dgb/testdata/bars.json",
    "/opt/arcis/arcis-bot-track-e/src/arcis-dgb/testdata/bars.json",
)

# Defaults match the live VPS hearth layout.
CACHE_DIR = Path(os.environ.get("ARCIS_CACHE_DIR", "/var/lib/arcis/dgb/cache"))
BACKTEST_DIR = Path(os.environ.get("ARCIS_BACKTEST_DIR", "/var/lib/arcis/dgb/backtest"))
QUEUE_MIRROR = Path(os.environ.get("ARCIS_QUEUE_MIRROR", "/srv/arcis/research/queue"))
ARCIS_DGB = os.environ.get("ARCIS_DGB_BIN", "/opt/arcis-bot/bin/arcis-dgb")
BIND = os.environ.get("ARCIS_DESK_AUX_BIND", "127.0.0.1")
PORT = int(os.environ.get("ARCIS_DESK_AUX_PORT", "8132"))
STATE_DIR = Path(os.environ.get("ARCIS_DGB_STATE", "/var/lib/arcis/dgb/zig-out/hearth/state"))
OBS_PATH = Path(
    os.environ.get(
        "ARCIS_DGB_OBS",
        "/var/lib/arcis/dgb/zig-out/hearth/observations/latest.log",
    )
)


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_utc(ms: int | None = None) -> str:
    t = (ms or now_ms()) / 1000
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_dir(path: Path, mode: int = 0o755) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def atomic_write(path: Path, data: str | bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if isinstance(data, str):
        tmp.write_text(data, encoding="utf-8")
    else:
        tmp.write_bytes(data)
    os.chmod(tmp, mode)
    tmp.replace(path)


def http_get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"http {resp.status} for {urlparse(url).netloc}")
        return resp.read()


# ---------------------------------------------------------------------------
# SQLite history store
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol TEXT NOT NULL,
    t INTEGER NOT NULL,
    o REAL NOT NULL,
    h REAL NOT NULL,
    l REAL NOT NULL,
    c REAL NOT NULL,
    source TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (symbol, t)
);
CREATE INDEX IF NOT EXISTS bars_t ON bars(t);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    ledger TEXT NOT NULL,
    status TEXT NOT NULL,
    start_ms INTEGER,
    end_ms INTEGER,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    result_path TEXT,
    error TEXT,
    summary TEXT
);
"""


def db_path() -> Path:
    return CACHE_DIR / "feed.db"


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    return conn


def meta_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", (key, value))


def upsert_bars(
    conn: sqlite3.Connection,
    symbol: str,
    bars: list[tuple[int, float, float, float, float]],
    source: str,
) -> int:
    fetched = now_ms()
    n = 0
    conn.execute("BEGIN")
    try:
        for t, o, h, l, c in bars:
            conn.execute(
                "INSERT INTO bars(symbol,t,o,h,l,c,source,fetched_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol,t) DO UPDATE SET o=excluded.o,h=excluded.h,l=excluded.l,"
                "c=excluded.c,source=excluded.source,fetched_at=excluded.fetched_at",
                (symbol, int(t), float(o), float(h), float(l), float(c), source, fetched),
            )
            n += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return n


def max_t(conn: sqlite3.Connection, symbol: str) -> int | None:
    row = conn.execute("SELECT MAX(t) AS t FROM bars WHERE symbol=?", (symbol,)).fetchone()
    return int(row["t"]) if row and row["t"] is not None else None


def count_bars(conn: sqlite3.Connection, symbol: str | None = None) -> int:
    if symbol:
        row = conn.execute("SELECT COUNT(*) AS n FROM bars WHERE symbol=?", (symbol,)).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) AS n FROM bars").fetchone()
    return int(row["n"])


def load_symbol(conn: sqlite3.Connection, symbol: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t,o,h,l,c,source FROM bars WHERE symbol=? ORDER BY t ASC", (symbol,)
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Feed parsers + refresh
# ---------------------------------------------------------------------------

def _num(v: Any) -> float:
    return float(v)


def parse_binance(raw: bytes, now: int) -> list[tuple[int, float, float, float, float]]:
    arr = json.loads(raw)
    out = []
    for item in arr:
        t = int(item[0])
        if t + HOUR_MS > now:
            continue
        out.append((t, _num(item[1]), _num(item[2]), _num(item[3]), _num(item[4])))
    return out


def parse_cryptocom(raw: bytes, now: int) -> list[tuple[int, float, float, float, float]]:
    data = json.loads(raw)["result"]["data"]
    out = []
    for item in data:
        t = int(item["t"])
        if t + HOUR_MS > now:
            continue
        out.append((t, _num(item["o"]), _num(item["h"]), _num(item["l"]), _num(item["c"])))
    out.sort(key=lambda b: b[0])
    return out


def fetch_binance_range(symbol: str, start_ms: int, now: int) -> list[tuple[int, float, float, float, float]]:
    pair = BINANCE[symbol]
    out: list[tuple[int, float, float, float, float]] = []
    cursor = start_ms
    # Hard cap to avoid runaway loops (400d * 24 + slack).
    for _ in range(40):
        url = (
            "https://data-api.binance.vision/api/v3/klines"
            f"?interval=1h&limit=1000&symbol={pair}&startTime={cursor}"
        )
        chunk = parse_binance(http_get(url), now)
        if not chunk:
            break
        out.extend(chunk)
        nxt = chunk[-1][0] + HOUR_MS
        if nxt <= cursor:
            break
        cursor = nxt
        if len(chunk) < 1000:
            break
        time.sleep(0.2)
    # de-dupe
    seen = {}
    for b in out:
        seen[b[0]] = b
    return [seen[k] for k in sorted(seen)]


def fetch_cryptocom_recent(symbol: str, now: int, count: int = 300) -> list[tuple[int, float, float, float, float]]:
    inst = CRYPTOCOM[symbol]
    url = (
        "https://api.crypto.com/exchange/v1/public/get-candlestick"
        f"?instrument_name={inst}&timeframe=1h&count={count}"
    )
    return parse_cryptocom(http_get(url), now)


def import_seed(conn: sqlite3.Connection, path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    hourly = data["hourly"]
    n = 0
    by_sym: dict[str, list[tuple[int, float, float, float, float]]] = {s: [] for s in SYMBOLS}
    for row in hourly:
        t, o, h, l, c, btc, ltc, sol = row
        t = int(t)
        by_sym["DGB"].append((t, float(o), float(h), float(l), float(c)))
        # majors are close-only in the seed format; treat as OHLC=close
        by_sym["BTC"].append((t, float(btc), float(btc), float(btc), float(btc)))
        by_sym["LTC"].append((t, float(ltc), float(ltc), float(ltc), float(ltc)))
        by_sym["SOL"].append((t, float(sol), float(sol), float(sol), float(sol)))
    for sym, bars in by_sym.items():
        n += upsert_bars(conn, sym, bars, "seed")
    meta_set(conn, "seed_path", str(path))
    meta_set(conn, "seed_imported_at", iso_utc())
    return n


def align_and_export(conn: sqlite3.Connection) -> dict[str, Any]:
    """Build BarSet JSON (latest window + full history) and status files."""
    series = {s: load_symbol(conn, s) for s in SYMBOLS}
    # index by t
    idx = {s: {b["t"]: b for b in series[s]} for s in SYMBOLS}
    common = sorted(
        set(idx["DGB"]) & set(idx["BTC"]) & set(idx["LTC"]) & set(idx["SOL"])
    )
    hourly = []
    for t in common:
        d = idx["DGB"][t]
        hourly.append(
            [
                t,
                d["o"],
                d["h"],
                d["l"],
                d["c"],
                idx["BTC"][t]["c"],
                idx["LTC"][t]["c"],
                idx["SOL"][t]["c"],
            ]
        )
    # Always oldest-first so latest.json cannot flip if another writer (dgb-routine) or a
    # seed file arrives newest-first. common is already sorted; this is the export contract.
    hourly.sort(key=lambda r: int(r[0]))

    def daily_from(closes: list[tuple[int, float]]) -> list[list[float]]:
        if not closes:
            return []
        out = []
        cur_day = closes[0][0] - (closes[0][0] % DAY_MS)
        last_c = closes[0][1]
        for t, c in closes:
            day = t - (t % DAY_MS)
            if day != cur_day:
                out.append([cur_day, last_c])
                cur_day = day
            last_c = c
        out.append([cur_day, last_c])
        return out

    daily = {
        "DGB": daily_from([(int(r[0]), float(r[4])) for r in hourly]),
        "BTC": daily_from([(int(r[0]), float(r[5])) for r in hourly]),
        "LTC": daily_from([(int(r[0]), float(r[6])) for r in hourly]),
        "SOL": daily_from([(int(r[0]), float(r[7])) for r in hourly]),
    }
    source = meta_get(conn, "last_source", "cache") or "cache"
    saved = now_ms()
    history = {"source": source, "saved_at": saved, "hourly": hourly, "daily": daily}
    # latest window: last 120 aligned bars (LiveFeed window is 99)
    latest_hourly = hourly[-120:] if len(hourly) > 120 else hourly
    latest_daily = {
        k: (v[-14:] if len(v) > 14 else v) for k, v in daily.items()
    }
    latest = {
        "source": source,
        "saved_at": saved,
        "hourly": latest_hourly,
        "daily": latest_daily,
        "spot": list(latest_hourly[-1][5:8]) if latest_hourly else [0, 0, 0],
    }
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write(CACHE_DIR / "history.json", json.dumps(history, separators=(",", ":")))
    atomic_write(CACHE_DIR / "latest.json", json.dumps(latest, separators=(",", ":")))

    last_t = int(hourly[-1][0]) if hourly else 0
    age_h = ((now_ms() - last_t) / HOUR_MS) if last_t else None
    stale = bool(age_h is not None and age_h > 3)
    counts = {s: count_bars(conn, s) for s in SYMBOLS}
    status = {
        "source": source,
        "stale": stale,
        "saved_at": saved,
        "saved_at_iso": iso_utc(saved),
        "latest_bar_t": last_t,
        "latest_bar_iso": iso_utc(last_t) if last_t else None,
        "hourly_aligned": len(hourly),
        "latest_window": len(latest_hourly),
        "bars_by_symbol": counts,
        "last_refresh_ok": meta_get(conn, "last_refresh_ok", "0") == "1",
        "last_refresh_at": meta_get(conn, "last_refresh_at"),
        "last_error": meta_get(conn, "last_error"),
        "paper_only": True,
    }
    atomic_write(CACHE_DIR / "status.json", json.dumps(status, indent=2))
    lines = [
        "feed-cache status (paper only)",
        f"  source={source} stale={'true' if stale else 'false'} aligned_bars={len(hourly)} window={len(latest_hourly)}",
        f"  latest_bar={status['latest_bar_iso']} saved={status['saved_at_iso']}",
        f"  symbols " + " ".join(f"{s}={counts[s]}" for s in SYMBOLS),
    ]
    if status["last_error"]:
        lines.append(f"  last_error={status['last_error']}")
    if status["last_refresh_at"]:
        lines.append(f"  last_refresh={status['last_refresh_at']} ok={status['last_refresh_ok']}")
    atomic_write(CACHE_DIR / "status.txt", "\n".join(lines) + "\n", mode=0o644)
    return status


def refresh(conn: sqlite3.Connection, lookback_days: int = DEFAULT_LOOKBACK_DAYS, online: bool = True) -> dict[str, Any]:
    """Seed if empty, then optionally refresh from public feeds."""
    # Seed first so we always have a local path.
    if count_bars(conn, "DGB") == 0:
        for cand in SEED_CANDIDATES:
            p = Path(cand)
            if p.is_file():
                import_seed(conn, p)
                break

    errors: list[str] = []
    source_used = "cache"
    if online:
        now = now_ms()
        start_default = now - lookback_days * DAY_MS
        # Prefer Crypto.com for recent bars; Binance for gap fill / history.
        for sym in SYMBOLS:
            start = max_t(conn, sym)
            start = (start + HOUR_MS) if start is not None else start_default
            try:
                bars = fetch_binance_range(sym, start, now)
                if bars:
                    upsert_bars(conn, sym, bars, "binance")
                    source_used = "binance"
            except Exception as e:
                errors.append(f"binance:{sym}:{type(e).__name__}")
            try:
                recent = fetch_cryptocom_recent(sym, now)
                if recent:
                    upsert_bars(conn, sym, recent, "cryptocom")
                    source_used = "cryptocom"
            except Exception as e:
                errors.append(f"cryptocom:{sym}:{type(e).__name__}")
        meta_set(conn, "last_source", source_used if not (errors and source_used == "cache") else source_used)
        meta_set(conn, "last_refresh_at", iso_utc())
        if errors and count_bars(conn, "DGB") == 0:
            meta_set(conn, "last_refresh_ok", "0")
            meta_set(conn, "last_error", ";".join(errors)[:400])
        else:
            # Partial errors are ok if we still have history.
            meta_set(conn, "last_refresh_ok", "1" if (count_bars(conn, "DGB") > 0) else "0")
            meta_set(conn, "last_error", ";".join(errors)[:400] if errors else "")
    else:
        if not meta_get(conn, "last_source"):
            meta_set(conn, "last_source", "seed" if count_bars(conn) else "none")

    status = align_and_export(conn)
    return status


# ---------------------------------------------------------------------------
# Backtest queue (paper replay only)
# ---------------------------------------------------------------------------

def _job_id(ledger: str) -> str:
    return time.strftime("%Y%m%dT%H%M%S") + f"-{ledger}-{os.getpid()}"


def enqueue(
    conn: sqlite3.Connection,
    ledger: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> str:
    ledger = ledger.upper()
    if ledger not in ("S1", "S5"):
        raise ValueError("ledger must be S1 or S5")
    jid = _job_id(ledger)
    conn.execute(
        "INSERT INTO jobs(id,ledger,status,start_ms,end_ms,created_at) VALUES(?,?,?,?,?,?)",
        (jid, ledger, "queued", start_ms, end_ms, now_ms()),
    )
    return jid


def list_jobs(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def parse_replay_report(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    m = re.search(r"ticks (\d+), bars (\d+), events (\d+).*fills (\d+)", text)
    if m:
        out["ticks"] = int(m.group(1))
        out["bars"] = int(m.group(2))
        out["events"] = int(m.group(3))
        out["fills"] = int(m.group(4))
    m = re.search(r"DGB score ([0-9.]+) vs start ([0-9.]+)", text)
    if m:
        out["score"] = float(m.group(1))
        out["start_score"] = float(m.group(2))
    m = re.search(r"USD total \$([0-9.]+)", text)
    if m:
        out["usd_total"] = float(m.group(1))
    m = re.search(r"max drawdown ([+-]?[0-9.]+)%", text)
    if m:
        out["max_dd_pct"] = float(m.group(1))
    m = re.search(r"fills (\d+)\n", text)
    # already have fills from ticks line
    m = re.search(r"== ([A-Z0-9]+) \(", text)
    if m:
        out["ledger"] = m.group(1)
    return out


def run_job(conn: sqlite3.Connection, jid: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if not row:
        raise KeyError(jid)
    job = dict(row)
    hist = CACHE_DIR / "history.json"
    if not hist.is_file():
        raise FileNotFoundError("history.json missing; run refresh first")
    if not Path(ARCIS_DGB).is_file():
        raise FileNotFoundError(f"arcis-dgb not installed at {ARCIS_DGB}")

    out_dir = BACKTEST_DIR / "jobs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{jid}.out.txt"
    summary_path = out_dir / f"{jid}.summary.json"
    conn.execute(
        "UPDATE jobs SET status=?, started_at=? WHERE id=?",
        ("running", now_ms(), jid),
    )
    cmd = [ARCIS_DGB, "replay", str(hist), "--ledger", job["ledger"], "--quiet"]
    if job["start_ms"]:
        cmd += ["--start", str(int(job["start_ms"]))]
    if job["end_ms"]:
        cmd += ["--end", str(int(job["end_ms"]))]
    # Never pass --halt / --mode / trading params. Defaults only.
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    import subprocess

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600,
            env=env,
            check=False,
        )
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        conn.execute(
            "UPDATE jobs SET status=?, finished_at=?, error=? WHERE id=?",
            ("error", now_ms(), err, jid),
        )
        raise

    text = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    atomic_write(out_path, text, mode=0o644)
    parsed = parse_replay_report(proc.stdout or "")
    parsed.update(
        {
            "id": jid,
            "ledger": job["ledger"],
            "exit": proc.returncode,
            "paper_only": True,
            "finished_at": iso_utc(),
            "cmd": "arcis-dgb replay history.json --ledger %s --quiet" % job["ledger"],
        }
    )
    atomic_write(summary_path, json.dumps(parsed, indent=2), mode=0o644)
    status = "done" if proc.returncode == 0 else "error"
    err = None if proc.returncode == 0 else (proc.stderr or f"exit {proc.returncode}")[:400]
    conn.execute(
        "UPDATE jobs SET status=?, finished_at=?, result_path=?, error=?, summary=? WHERE id=?",
        (status, now_ms(), str(summary_path), err, json.dumps(parsed), jid),
    )
    _publish_latest(conn)
    _mirror_queue(jid, job["ledger"], status, text, parsed)
    return parsed


def _publish_latest(conn: sqlite3.Connection) -> None:
    jobs = list_jobs(conn, limit=20)
    done = [j for j in jobs if j["status"] == "done"]
    lines = ["backtest results (paper replay on cached history; no orders)", ""]
    for j in done[:6]:
        try:
            s = json.loads(j["summary"] or "{}")
        except json.JSONDecodeError:
            s = {}
        lines.append(
            "  {ledger} score={score} usd={usd} fills={fills} events={events} dd={dd}% ({when})".format(
                ledger=j["ledger"],
                score=s.get("score", "?"),
                usd=s.get("usd_total", "?"),
                fills=s.get("fills", "?"),
                events=s.get("events", "?"),
                dd=s.get("max_dd_pct", "?"),
                when=iso_utc(j["finished_at"]) if j.get("finished_at") else j["id"],
            )
        )
    if not done:
        queued = [j for j in jobs if j["status"] in ("queued", "running")]
        if queued:
            lines.append("  (jobs in queue: " + ", ".join(j["id"] for j in queued) + ")")
        else:
            lines.append("  (no completed replays yet)")
    text = "\n".join(lines) + "\n"
    BACKTEST_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write(BACKTEST_DIR / "LATEST.txt", text, mode=0o644)
    latest = {"jobs": jobs, "paper_only": True, "updated": iso_utc()}
    atomic_write(BACKTEST_DIR / "latest.json", json.dumps(latest, indent=2), mode=0o644)


def _mirror_queue(jid: str, ledger: str, status: str, text: str, parsed: dict[str, Any]) -> None:
    try:
        ensure_dir(QUEUE_MIRROR, 0o755)
    except OSError:
        return
    # Short listing file for the existing coven #backtest panel (`ls -la` of this dir).
    head = text[-4000:] if text else json.dumps(parsed, indent=2)
    body = f"id={jid} ledger={ledger} status={status} paper_only=true\n{head}\n"
    try:
        atomic_write(QUEUE_MIRROR / f"{jid}.txt", body, mode=0o644)
        # Keep a stable pointer.
        atomic_write(QUEUE_MIRROR / "LATEST.txt", body, mode=0o644)
        # README so the listing is self-explanatory.
        readme = (
            "Arcis paper backtest queue (Track E). Replay of S1/S5 on the local "
            "price-feed cache. No live orders. Results also appear on GET /desk "
            "via the Arcis Bot hearth.\n"
        )
        atomic_write(QUEUE_MIRROR / "README", readme, mode=0o644)
    except OSError:
        pass


def run_next(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id FROM jobs WHERE status='queued' ORDER BY created_at ASC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    return run_job(conn, row["id"])


def maybe_autostart(conn: sqlite3.Connection) -> list[str]:
    """Enqueue S1 and S5 once enough history exists and no jobs have been run."""
    hist = CACHE_DIR / "history.json"
    if not hist.is_file():
        return []
    try:
        n = len(json.loads(hist.read_text(encoding="utf-8")).get("hourly") or [])
    except (OSError, json.JSONDecodeError):
        return []
    # Need ~120 days of hourly bars for the default replay warm-up.
    if n < 120 * 24:
        return []
    existing = conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]
    if existing:
        return []
    ids = [enqueue(conn, "S1"), enqueue(conn, "S5")]
    return ids


# ---------------------------------------------------------------------------
# Metrics + /desk extras
# ---------------------------------------------------------------------------

def _parse_obs(path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {"ledgers": {}}
    if not path.is_file():
        return out
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    m = re.search(r"source=(\S+)", text)
    if m:
        out["source"] = m.group(1)
    m = re.search(r"stale=(\S+)", text)
    if m:
        out["stale"] = m.group(1) == "true"
    m = re.search(r"bars=(\d+)", text)
    if m:
        out["bars"] = int(m.group(1))
    m = re.search(r"^(\d+) ", text, re.M)
    if m:
        out["tick_ms"] = int(m.group(1))
    for led, score, usd, mode, fills, lots in re.findall(
        r"^\s+(S1|S5) score=([0-9.]+) usd=([0-9.]+) mode=(\S+) fills=(\d+) lots=(\d+)",
        text,
        re.M,
    ):
        out["ledgers"][led] = {
            "score": float(score),
            "usd": float(usd),
            "mode": mode,
            "fills": int(fills),
            "lots": int(lots),
            "halted": 1 if mode == "HALTED" else 0,
        }
    return out


def _rss_bytes() -> int:
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return 0
    return 0


def render_metrics(conn: sqlite3.Connection) -> str:
    lines = [
        "# HELP arcis_desk_aux_up 1 if the desk auxiliary process is running",
        "# TYPE arcis_desk_aux_up gauge",
        "arcis_desk_aux_up 1",
        "# HELP arcis_desk_aux_rss_bytes Resident memory of desk-aux",
        "# TYPE arcis_desk_aux_rss_bytes gauge",
        f"arcis_desk_aux_rss_bytes {_rss_bytes()}",
        "# HELP arcis_desk_paper_only Constant 1; this exporter never places orders",
        "# TYPE arcis_desk_paper_only gauge",
        "arcis_desk_paper_only 1",
    ]
    obs = _parse_obs(OBS_PATH)
    if "tick_ms" in obs:
        lines += [
            "# HELP arcis_desk_last_tick_timestamp_seconds Last paper desk tick",
            "# TYPE arcis_desk_last_tick_timestamp_seconds gauge",
            f"arcis_desk_last_tick_timestamp_seconds {obs['tick_ms'] / 1000:.3f}",
        ]
    if "bars" in obs:
        lines += [
            "# HELP arcis_desk_bars Hourly bars used in the last tick",
            "# TYPE arcis_desk_bars gauge",
            f"arcis_desk_bars {obs['bars']}",
        ]
    if "stale" in obs:
        lines += [
            "# HELP arcis_desk_feed_stale 1 if the last tick used cached/stale bars",
            "# TYPE arcis_desk_feed_stale gauge",
            f"arcis_desk_feed_stale {1 if obs['stale'] else 0}",
        ]
    for led, d in obs.get("ledgers", {}).items():
        lbl = f'ledger="{led}"'
        lines += [
            f"# HELP arcis_desk_usd_total Paper USD mark of a ledger",
            f"# TYPE arcis_desk_usd_total gauge",
            f"arcis_desk_usd_total{{{lbl}}} {d['usd']}",
            f"# HELP arcis_desk_score Paper DGB score of a ledger",
            f"# TYPE arcis_desk_score gauge",
            f"arcis_desk_score{{{lbl}}} {d['score']}",
            f"# HELP arcis_desk_fills Paper fill count (not live orders)",
            f"# TYPE arcis_desk_fills gauge",
            f"arcis_desk_fills{{{lbl}}} {d['fills']}",
            f"# HELP arcis_desk_lots Open paper grid lots",
            f"# TYPE arcis_desk_lots gauge",
            f"arcis_desk_lots{{{lbl}}} {d['lots']}",
            f"# HELP arcis_desk_halted 1 if the paper ledger is halted",
            f"# TYPE arcis_desk_halted gauge",
            f"arcis_desk_halted{{{lbl}}} {d['halted']}",
        ]
    # Also read state files for halt / max_dd if observation is thin
    for led in ("S1", "S5"):
        p = STATE_DIR / f"{led}.json"
        if not p.is_file():
            continue
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        lbl = f'ledger="{led}"'
        if "max_dd" in st:
            lines.append(f'arcis_desk_max_dd{{{lbl}}} {float(st["max_dd"])}')
        if "peak_usd" in st:
            lines.append(f'arcis_desk_peak_usd{{{lbl}}} {float(st["peak_usd"])}')

    for s in SYMBOLS:
        n = count_bars(conn, s)
        lines.append(f'arcis_feed_cache_bars{{symbol="{s}"}} {n}')
    last_t = max_t(conn, "DGB") or 0
    if last_t:
        lines += [
            "# HELP arcis_feed_cache_latest_bar_timestamp_seconds Last cached DGB bar close time",
            "# TYPE arcis_feed_cache_latest_bar_timestamp_seconds gauge",
            f"arcis_feed_cache_latest_bar_timestamp_seconds {last_t / 1000:.3f}",
        ]
    refresh_at = meta_get(conn, "last_refresh_at")
    # stored as ISO; also have ok flag
    ok = 1 if meta_get(conn, "last_refresh_ok", "0") == "1" else 0
    lines += [
        "# HELP arcis_feed_cache_last_refresh_ok 1 if the last online refresh wrote bars or history existed",
        "# TYPE arcis_feed_cache_last_refresh_ok gauge",
        f"arcis_feed_cache_last_refresh_ok {ok}",
    ]
    src = meta_get(conn, "last_source", "none") or "none"
    for name in ("cryptocom", "binance", "seed", "cache", "none"):
        lines.append(f'arcis_feed_last_source{{source="{name}"}} {1 if src == name else 0}')

    rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
    lines += [
        "# HELP arcis_backtest_jobs Jobs in the paper backtest queue",
        "# TYPE arcis_backtest_jobs gauge",
    ]
    counts = {r["status"]: r["n"] for r in rows}
    for st in ("queued", "running", "done", "error"):
        lines.append(f'arcis_backtest_jobs{{status="{st}"}} {counts.get(st, 0)}')

    row = conn.execute(
        "SELECT finished_at, summary, ledger FROM jobs WHERE status='done' ORDER BY finished_at DESC"
    ).fetchall()
    seen = set()
    for r in row:
        if r["ledger"] in seen:
            continue
        seen.add(r["ledger"])
        try:
            s = json.loads(r["summary"] or "{}")
        except json.JSONDecodeError:
            continue
        lbl = f'ledger="{r["ledger"]}"'
        if "usd_total" in s:
            lines.append(f'arcis_backtest_usd_total{{{lbl}}} {s["usd_total"]}')
        if "score" in s:
            lines.append(f'arcis_backtest_score{{{lbl}}} {s["score"]}')
        if "fills" in s:
            lines.append(f'arcis_backtest_fills{{{lbl}}} {s["fills"]}')
        if "max_dd_pct" in s:
            lines.append(f'arcis_backtest_max_dd_pct{{{lbl}}} {s["max_dd_pct"]}')
        if r["finished_at"]:
            lines.append(
                f'arcis_backtest_last_finished_timestamp_seconds{{{lbl}}} {r["finished_at"] / 1000:.3f}'
            )
    return "\n".join(lines) + "\n"


def desk_bundle(conn: sqlite3.Connection) -> str:
    parts: list[str] = []
    if OBS_PATH.is_file():
        parts.append(OBS_PATH.read_text(encoding="utf-8", errors="replace").rstrip() + "\n")
    else:
        parts.append("no paper tick yet\n")
    status_txt = CACHE_DIR / "status.txt"
    if status_txt.is_file():
        parts.append("\n" + status_txt.read_text(encoding="utf-8", errors="replace"))
    latest = BACKTEST_DIR / "LATEST.txt"
    if latest.is_file():
        parts.append("\n" + latest.read_text(encoding="utf-8", errors="replace"))
    return "".join(parts)


# ---------------------------------------------------------------------------
# HTTP server (loopback only)
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "ArcisDeskAux/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _check(self) -> bool:
        # Bind is loopback, but refuse non-local Host just in case.
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost", ""):
            self.send_error(403)
            return False
        return True

    def _send(self, code: int, body: str | bytes, ctype: str) -> None:
        if isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if not self._check():
            return
        path = urlparse(self.path).path
        try:
            conn = connect()
            try:
                if path == "/health":
                    self._send(
                        200,
                        json.dumps(
                            {
                                "status": "ok",
                                "service": "arcis-desk-aux",
                                "paper_only": True,
                                "cache_bars": count_bars(conn, "DGB"),
                            }
                        ),
                        "application/json",
                    )
                    return
                if path == "/metrics":
                    self._send(200, render_metrics(conn), "text/plain; version=0.0.4")
                    return
                if path in ("/cache", "/cache/status"):
                    p = CACHE_DIR / "status.json"
                    body = p.read_text(encoding="utf-8") if p.is_file() else "{}"
                    self._send(200, body, "application/json")
                    return
                if path == "/desk":
                    self._send(200, desk_bundle(conn), "text/plain; charset=utf-8")
                    return
                if path == "/backtest":
                    self._send(
                        200,
                        json.dumps({"jobs": list_jobs(conn), "paper_only": True}, indent=2),
                        "application/json",
                    )
                    return
                self._send(404, '{"error":"not_found"}\n', "application/json")
            finally:
                conn.close()
        except Exception:
            traceback.print_exc()
            self._send(500, '{"error":"internal"}\n', "application/json")

    def do_POST(self) -> None:  # noqa: N802
        if not self._check():
            return
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            self._send(413, '{"error":"too_large"}\n', "application/json")
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send(400, '{"error":"bad_json"}\n', "application/json")
            return
        if path == "/backtest":
            ledger = str(body.get("ledger") or "")
            try:
                conn = connect()
                try:
                    jid = enqueue(
                        conn,
                        ledger,
                        body.get("start_ms"),
                        body.get("end_ms"),
                    )
                    self._send(200, json.dumps({"id": jid, "status": "queued", "paper_only": True}), "application/json")
                finally:
                    conn.close()
            except ValueError as e:
                self._send(400, json.dumps({"error": str(e)}), "application/json")
            except Exception:
                traceback.print_exc()
                self._send(500, '{"error":"internal"}\n', "application/json")
            return
        if path == "/refresh":
            try:
                conn = connect()
                try:
                    status = refresh(conn, online=True)
                    self._send(200, json.dumps(status, indent=2), "application/json")
                finally:
                    conn.close()
            except Exception:
                traceback.print_exc()
                self._send(500, '{"error":"internal"}\n', "application/json")
            return
        self._send(404, '{"error":"not_found"}\n', "application/json")


class LoopbackServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve() -> None:
    if BIND not in ("127.0.0.1", "localhost"):
        raise SystemExit("desk-aux must bind loopback only")
    stop = threading.Event()

    def worker() -> None:
        while not stop.is_set():
            try:
                conn = connect()
                try:
                    maybe_autostart(conn)
                    run_next(conn)
                finally:
                    conn.close()
            except Exception:
                traceback.print_exc()
            stop.wait(5)

    threading.Thread(target=worker, name="backtest-worker", daemon=True).start()
    httpd = LoopbackServer((BIND, PORT), Handler)
    print(f"arcis-desk-aux listening on {BIND}:{PORT} paper_only=true", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Arcis paper desk cache + backtest queue")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="loopback metrics + backtest worker")
    pr = sub.add_parser("refresh", help="seed/refresh the feed cache")
    pr.add_argument("--offline", action="store_true", help="export from local store only, no network")
    pr.add_argument("--lookback-days", type=int, default=DEFAULT_LOOKBACK_DAYS)
    sub.add_parser("status", help="print cache status")
    pe = sub.add_parser("enqueue", help="queue a paper S1/S5 replay")
    pe.add_argument("--ledger", required=True, choices=("S1", "S5", "s1", "s5"))
    pe.add_argument("--start-ms", type=int, default=None)
    pe.add_argument("--end-ms", type=int, default=None)
    sub.add_parser("worker", help="run the next queued backtest (or autostart S1/S5)")
    sub.add_parser("desk", help="print the /desk bundle")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        serve()
        return 0

    conn = connect()
    try:
        if args.cmd == "refresh":
            status = refresh(conn, lookback_days=args.lookback_days, online=not args.offline)
            print(json.dumps(status, indent=2))
            return 0 if status.get("hourly_aligned", 0) else 1
        if args.cmd == "status":
            pth = CACHE_DIR / "status.json"
            if pth.is_file():
                print(pth.read_text(encoding="utf-8"), end="")
            else:
                print(json.dumps({"error": "no status yet", "bars": count_bars(conn)}))
            return 0
        if args.cmd == "enqueue":
            jid = enqueue(conn, args.ledger, args.start_ms, args.end_ms)
            print(json.dumps({"id": jid, "status": "queued", "paper_only": True}))
            return 0
        if args.cmd == "worker":
            maybe_autostart(conn)
            result = run_next(conn)
            print(json.dumps(result or {"status": "idle"}, indent=2))
            return 0
        if args.cmd == "desk":
            print(desk_bundle(conn), end="")
            return 0
    finally:
        conn.close()
    return 2


if __name__ == "__main__":
    sys.exit(main())
