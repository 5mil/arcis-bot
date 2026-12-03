# tools/paper-guard — advisory guard sidecar for the cron paper desk (t365u, 2026-12-03)

PAPER ONLY. Python 3 stdlib only. Deployed on the old VPS at `/opt/arcis/paper/guard/`, where the cron desk ledgers
(S1F, S1X, S1XG, GRIDC, LCG, LCR, SOLF) run. It is a Python port of the goj30 Zig modules (risk_review, decision_log,
evidence, untrusted, calc), because that desk is Python and the Zig modules live inside arcis-botd / dgb-routine.

What it does (read-only on every ledger file, writes only under `guard/`; `state/*.json` is globbed by the Live page):
- **Evidence ids**: every fill row gets `ev-<10 hex>` → `guard/evidence.csv` (ledger, source file, row number).
- **Risk review (advisory)**: each entry is reviewed against per-ledger caps in `caps.json`. A would-veto is written to
  `guard/guard.log` and the decision record; it does **not** block the paper fill (engines untouched).
- **Decision log**: `guard/decisions.jsonl`, one record per fill, then settle records at +1d/+7d/+30d from the
  ledger's own equity-file marks (LCR/SOLF have no mark series, so they are not settled).
- **Injection guard**: every copied text field (notes, token symbols, SOLF reasons) is neutralized; rugdesk symbols and
  judge reasons get a detect-only scan for the report.
- **Calc**: `python3 guard/desk_guard.py calc '12% of 20'`; the report section uses it for its figures.

Schedule: goji crontab `20 * * * *` under `/opt/arcis/paper/.run.lock` (never mid-tick), plus one additive line in
`run_report.sh` that appends the guard section to the 12:00 ET report.

Caps (default for all $20 ledgers): position 40% of equity, exposure 95%, drawdown 35% from peak, 24 fills per tick,
and buys ≤ $5.25 are never vetoed on position or exposure (a normal $5 buy passes). The arcis-bot S1/S5 caps
(25%/90%/25%/24) are for ~$1000 ledgers; the replay showed they would have vetoed 3 SOLF $5 buys and 1 S1XG buy.

Not an alpha signal. Strategy logic and the strict gate rule are unchanged.
Rollback (old VPS, as goji): `bash /opt/arcis/paper/backups/t365u-guard-20261203/rollback.sh`
