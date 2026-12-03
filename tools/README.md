# Track E — paper desk cache, backtest queue, dashboards

PAPER ONLY. No wallets, keys, orders, or live execution.

- `desk_aux.py refresh` seeds SQLite from testdata (if empty), then pulls public Crypto.com / Binance bars into `/var/lib/arcis/dgb/cache`.
- `dgb-routine` (via `arcis-dgb.timer`) reads `cache/latest.json` first, refreshes online, and falls back to the cache with `source=cache stale=true` on outage.
- `desk_aux.py serve` (loopback `127.0.0.1:8132`) exposes `/metrics`, `/health`, `/cache`, `/desk`, `/backtest` and runs the paper replay queue (`arcis-dgb replay` on `history.json`, default S1/S5 params only).
- Daily desk digest is the existing Arcis Bot routine `desk-digest` (`every_s=86400`, `{desk}` now includes cache + backtest). Next run is 24h after the last one (currently 2026-11-24 02:45 UTC / 2026-11-23 9:45 PM America/New_York, so the next digest is 9:45 PM ET on 2026-11-24).
- Grafana dashboards are provisioned under `/etc/grafana/dashboards` and opened from Coven → Grafana (`/coven/grafana/`, admin session required).

Do not change trading params, `config.py`, or enable live execution.
