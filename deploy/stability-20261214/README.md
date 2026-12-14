# stability-20261214: RAM budget + generation queue (roadmap step 1)

Goal: concurrent chats and model swaps can never exhaust RAM on the main VPS (31 GiB, CPU only).

## What it adds (additive; existing code paths unchanged)
- `modelhub/modelhub_budget.py` (new): RAM budget for llama@ units. Counts real RSS of running llama-servers; a unit
  still loading (activating / < 180 s old) counts at max(RSS, expected peak). Expected peak = max(catalog peak, 1.1 x file size,
  highest RSS observed). Default budget 23.5 GB. Exclusive models: while gpt-oss-20b is up, keep_warm models (Dolphin, Hermes)
  are not (re)started. Idle TTL unload (30 min default; gpt-oss-20b 30 min, skipped while coven-improve* runs), pressure
  unload below 4 GB MemAvailable. Embed/rerank models and qwen3-4b-instruct are never refused or unloaded; models with
  in-flight requests (llama /metrics counters or requests_processing) are never unloaded. Keep-warm waits 90 s after a stop
  so a swapper (coven wake / start_model) can start its replacement first (fixes the Dec 11 race).
  Optional config: /etc/arcis-modelhub-budget.json. Live state: /var/lib/arcis-modelhub/budget.json.
- `deploy/stability-20261214/zz-budget-gate.conf` -> /etc/systemd/system/llama@.service.d/: ExecCondition gate, so every
  start path (modelhub, coven, chatq wake, janitor) is budget-checked. Exit 1 = start skipped (not a failure); fails open.
- `modelhub/arcis_modelhub.py`: fit_report/do_start/keep-warm also check the budget; idle loop calls budget.tick().
- `chatq/chatq_limit.py` (new) + hook in `chatq/arcis_chatq.py`: per-model (2) and global (8) generation caps, bounded
  queue (24 waiting), wait 45 s (180 s for qwen3-4b), then 503 busy -> the existing fallback chain answers with qwen3-4b.
  GET /queue shows stats. Hearth exact-command answers bypass the limiter.
- `openai-gateway/gateway.py`: inflight cap (4) for generations, 30 s wait, then 503 + Retry-After.

## Rollback
`sudo /opt/coven-backups/stability-20261214/rollback.sh` (restores original owner/mode, removes new files, daemon-reload,
restarts only arcis-modelhub, arcis-chatq, arcis-openai-gateway; never coven).

## Step 2 (coven priority, queue tuning, retest), 2026-12-14
- Gate: only keep-warm models (Dolphin, Hermes) can be refused. Everything else (coven wake/swap, research worker, coven-improve, janitor all use
  plain systemctl) is always allowed. New ExecStartPre=+ "yield" stops the keep-warm 8B models instead (all of them for gpt-oss-20b, else just
  enough to fit the budget; waits up to 20 s for an 8B that is mid-answer). Coven's own swap logic (coven-bot start_model) is untouched.
- Limiter: queue 24, wait 45 s (180 s for qwen3-4b), global 8; a 502 from a not-running fallback within 120 s of a busy rejection is reported as 503 busy.
  `deploy/stability-20261214/test_chatq_limit.py` covers it offline.
- Rollback of step 2 only: `sudo /opt/coven-backups/stability-20261214/rollback-step2.sh`; everything: `rollback.sh`.
- Load test v2 (`loadtest2.py`): 6 at once x6 phases + 10 at once x2, coven-style gpt-oss start with chats in flight, forced Hermes start,
  gpt-oss unload twice: 51 chats, all answered (0 busy, 0 502), p50 wait 11.6 s, p95 37.8 s, max 42.1 s; min MemAvailable 5.46 GB (earlyoom 2.48 GB),
  peak llama RSS 20.79 GB, peak used 25.55 GB, swap 0.43 GB, no OOM / earlyoom kills. 8B models back 72.6 s and 75.5 s after gpt-oss unload.
