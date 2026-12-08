# tools/arcis-tools — snapshot of the loopback tools gateway (t368u, 2026-12-03)

Deployed at `/opt/arcis-tools/` on the new VPS (40.160.59.87), service `arcis-tools` on 127.0.0.1:8145.
This directory is a source snapshot of that service (the live tree is not itself a git checkout).

t368u additions (additive, PAPER ONLY):
- `gateway_guard.py`: port of `src/untrusted.zig`. Web search/page results, and paper_desk/kb/logs tool output, are wrapped as untrusted data; instruction-like text is neutralized; a flagged turn makes no further tool calls.
- `calc` tool: calls arcis-botd `POST /calc` (`src/calc.zig`). Array schemas include `items` (gpt-oss template bug).
- Timeout restructure: a desk-only question prefetches the snapshot and makes one short compose call (no tool schemas, 30s cap). If the model is busy, the gateway returns the snapshot as HTTP 200 so arcis-botd does not wait a second time. Chat deadline stays at the existing 50s (`integration-cpu.conf`).

Rollback: `sudo bash /opt/coven-backups/gateway-20261203/rollback.sh`
Tests: `python3 -m unittest test_gateway_guard`

t390u (2026-12-08): deterministic URL / search prefetch (`web_prefetch.py`). A URL (or explicit "search / look up") in the latest user turn is
fetched by the gateway (SSRF-guarded: public IPs only, http/https, 15 s, 2 MiB, content-type checked, redirects re-checked), HTML->text,
~3.2k chars, wrapped as untrusted data, and answered with one compact call; a failed fetch is reported with its reason (no model call).
`POST /web/context {text}` returns the same block for arcis-chatq's fallback (arcis-task traffic when this gateway is slow/down).
Install/rollback: `deploy-urlfetch/` (backup in /opt/coven-backups/url-fetch-20261208).
