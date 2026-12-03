#!/usr/bin/env python3
"""Unit tests for desk_aux (no network, paper only)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# Point all paths at a temp dir before importing module-level defaults are used
# by functions (they read CACHE_DIR etc. at call time from the module attrs).
import desk_aux as da  # noqa: E402


SEED = Path("/tmp/track-e/src/arcis-dgb/testdata/bars.json")
if not SEED.is_file():
    SEED = Path("/opt/arcis/arcis-bot/src/arcis-dgb/testdata/bars.json")


class FeedCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        da.CACHE_DIR = base / "cache"
        da.BACKTEST_DIR = base / "backtest"
        da.QUEUE_MIRROR = base / "queue"
        da.STATE_DIR = base / "state"
        da.OBS_PATH = base / "latest.log"
        da.CACHE_DIR.mkdir()
        self.conn = da.connect()

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_schema_and_upsert(self) -> None:
        n = da.upsert_bars(
            self.conn,
            "DGB",
            [(1_000, 1.0, 2.0, 0.5, 1.5), (1_000 + da.HOUR_MS, 1.5, 2.0, 1.0, 1.8)],
            "seed",
        )
        self.assertEqual(n, 2)
        self.assertEqual(da.count_bars(self.conn, "DGB"), 2)
        # upsert same t overwrites
        da.upsert_bars(self.conn, "DGB", [(1_000, 1.1, 2.0, 0.5, 1.6)], "binance")
        self.assertEqual(da.count_bars(self.conn, "DGB"), 2)
        row = da.load_symbol(self.conn, "DGB")[0]
        self.assertEqual(row["c"], 1.6)
        self.assertEqual(row["source"], "binance")

    def test_import_seed_and_offline_export(self) -> None:
        if not SEED.is_file():
            self.skipTest("testdata bars.json not on this machine")
        # Use a thin slice to keep the test fast: write a mini seed.
        raw = json.loads(SEED.read_text(encoding="utf-8"))
        mini = {
            "hourly": raw["hourly"][:48],
            "daily": {
                k: v[:3] if isinstance(v, list) else v for k, v in raw["daily"].items()
            },
        }
        seed = da.CACHE_DIR / "mini.json"
        seed.write_text(json.dumps(mini))
        n = da.import_seed(self.conn, seed)
        self.assertGreaterEqual(n, 48 * 4)
        status = da.refresh(self.conn, online=False)
        self.assertGreaterEqual(status["hourly_aligned"], 40)
        self.assertTrue((da.CACHE_DIR / "latest.json").is_file())
        self.assertTrue((da.CACHE_DIR / "history.json").is_file())
        latest = json.loads((da.CACHE_DIR / "latest.json").read_text())
        self.assertEqual(len(latest["hourly"][0]), 8)
        ts = [int(r[0]) for r in latest["hourly"]]
        self.assertEqual(ts, sorted(ts))
        self.assertIn("DGB", latest["daily"])
        hist = json.loads((da.CACHE_DIR / "history.json").read_text())
        self.assertEqual(len(hist["hourly"]), status["hourly_aligned"])

    def test_parse_binance_and_cryptocom(self) -> None:
        now = 2_000 + da.HOUR_MS * 3
        binance = json.dumps(
            [
                [1000, "1", "2", "0.5", "1.5", "0", "0", "0", 0],
                [1000 + da.HOUR_MS, "1.5", "2", "1", "1.8", "0", "0", "0", 0],
                [now, "9", "9", "9", "9", "0", "0", "0", 0],  # not yet closed
            ]
        ).encode()
        bars = da.parse_binance(binance, now)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0][4], 1.5)

        crypto = json.dumps(
            {
                "result": {
                    "data": [
                        {"t": 1000 + da.HOUR_MS, "o": "1.5", "h": "2", "l": "1", "c": "1.8"},
                        {"t": 1000, "o": "1", "h": "2", "l": "0.5", "c": "1.5"},
                    ]
                }
            }
        ).encode()
        cb = da.parse_cryptocom(crypto, now)
        self.assertEqual([b[0] for b in cb], [1000, 1000 + da.HOUR_MS])

    def test_parse_cryptocom_oldest_mixed_and_duplicates(self) -> None:
        now = 2_000 + da.HOUR_MS * 5
        def payload(rows):
            return json.dumps({"result": {"data": rows}}).encode()

        oldest = payload([
            {"t": 1000, "o": "1", "h": "1", "l": "1", "c": "1.0"},
            {"t": 1000 + da.HOUR_MS, "o": "2", "h": "2", "l": "2", "c": "2.0"},
        ])
        self.assertEqual([b[0] for b in da.parse_cryptocom(oldest, now)], [1000, 1000 + da.HOUR_MS])

        mixed = payload([
            {"t": 1000 + 2 * da.HOUR_MS, "o": "3", "h": "3", "l": "3", "c": "3.0"},
            {"t": 1000, "o": "1", "h": "1", "l": "1", "c": "1.0"},
            {"t": 1000, "o": "1.1", "h": "1.1", "l": "1.1", "c": "1.1"},
            {"t": 1000 + da.HOUR_MS, "o": "2", "h": "2", "l": "2", "c": "2.0"},
            {"t": now, "o": "9", "h": "9", "l": "9", "c": "9.0"},  # unclosed
        ])
        bars = da.parse_cryptocom(mixed, now)
        ts = [b[0] for b in bars]
        self.assertEqual(ts, [1000, 1000, 1000 + da.HOUR_MS, 1000 + 2 * da.HOUR_MS])
        self.assertEqual(sorted(b[4] for b in bars if b[0] == 1000), [1.0, 1.1])

    def test_export_hourly_is_oldest_first(self) -> None:
        # Insert bars out of order (newest first) and confirm latest.json is oldest-first.
        for t, c, btc in ((1000 + da.HOUR_MS, 2.0, 11.0), (1000, 1.0, 10.0), (1000 + 2 * da.HOUR_MS, 3.0, 12.0)):
            for sym, close in (("DGB", c), ("BTC", btc), ("LTC", 3.0), ("SOL", 4.0)):
                da.upsert_bars(self.conn, sym, [(t, close, close, close, close)], "test")
        status = da.align_and_export(self.conn)
        latest = json.loads((da.CACHE_DIR / "latest.json").read_text())
        ts = [int(r[0]) for r in latest["hourly"]]
        self.assertEqual(ts, sorted(ts))
        self.assertEqual(ts, [1000, 1000 + da.HOUR_MS, 1000 + 2 * da.HOUR_MS])
        self.assertEqual(latest["hourly"][-1][4], 3.0)
        self.assertEqual(status["latest_bar_t"], 1000 + 2 * da.HOUR_MS)
        hist = json.loads((da.CACHE_DIR / "history.json").read_text())
        self.assertEqual([int(r[0]) for r in hist["hourly"]], ts)

    def test_enqueue_rejects_other_ledgers(self) -> None:
        with self.assertRaises(ValueError):
            da.enqueue(self.conn, "S9")
        with self.assertRaises(ValueError):
            da.enqueue(self.conn, "live")

    def test_enqueue_and_list(self) -> None:
        jid = da.enqueue(self.conn, "S1")
        jobs = da.list_jobs(self.conn)
        self.assertEqual(jobs[0]["id"], jid)
        self.assertEqual(jobs[0]["status"], "queued")
        self.assertEqual(jobs[0]["ledger"], "S1")

    def test_parse_replay_report(self) -> None:
        text = """
ticks 12, bars 99, events 4 (fills 3, siphons 0, alerts 0), mode cheapest

== S1 (grid, grid active) ==
DGB score 371405 vs start 370000 (+0.4%); USD total $999.44 (+0.0%); max drawdown -4.9%
"""
        p = da.parse_replay_report(text)
        self.assertEqual(p["ticks"], 12)
        self.assertEqual(p["fills"], 3)
        self.assertEqual(p["score"], 371405)
        self.assertEqual(p["usd_total"], 999.44)
        self.assertEqual(p["max_dd_pct"], -4.9)
        self.assertEqual(p["ledger"], "S1")

    def test_metrics_and_desk_bundle(self) -> None:
        da.OBS_PATH.write_text(
            "1795536001845 dgb-desk-tick source=cache stale=true bars=99 events=0\n"
            "  S1 score=371405 usd=999.44 mode=DGB fills=0 lots=0\n"
            "  S5 score=371405 usd=999.44 mode=DGB fills=0 lots=0\n"
        )
        da.upsert_bars(self.conn, "DGB", [(1_000, 1, 1, 1, 1)], "seed")
        da.meta_set(self.conn, "last_source", "cache")
        da.meta_set(self.conn, "last_refresh_ok", "1")
        text = da.render_metrics(self.conn)
        self.assertIn("arcis_desk_aux_up 1", text)
        self.assertIn("arcis_desk_paper_only 1", text)
        self.assertIn('arcis_desk_usd_total{ledger="S1"} 999.44', text)
        self.assertIn("arcis_desk_feed_stale 1", text)
        self.assertIn('arcis_feed_cache_bars{symbol="DGB"} 1', text)
        bundle = da.desk_bundle(self.conn)
        self.assertIn("source=cache", bundle)


if __name__ == "__main__":
    unittest.main()
