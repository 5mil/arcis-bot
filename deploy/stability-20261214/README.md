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
- `chatq/chatq_limit.py` (new) + hook in `chatq/arcis_chatq.py`: per-model (2) and global (6) generation caps, bounded
  queue (16 waiting), wait 20 s (60 s for qwen3-4b), then 503 busy -> the existing fallback chain answers with qwen3-4b.
  GET /queue shows stats. Hearth exact-command answers bypass the limiter.
- `openai-gateway/gateway.py`: inflight cap (4) for generations, 30 s wait, then 503 + Retry-After.

## Rollback
`sudo /opt/coven-backups/stability-20261214/rollback.sh` (restores original owner/mode, removes new files, daemon-reload,
restarts only arcis-modelhub, arcis-chatq, arcis-openai-gateway; never coven).

## Load test (`deploy/stability-20261214/loadtest.py`), 2026-12-14
54 chats in 4 bursts of 12-14 simultaneous, plus gpt-oss swaps (incl. a real coven hourly start during the run):
min MemAvailable 5.32 GB (earlyoom acts at 2.48 GB), peak llama RSS 20.86 GB, peak slice 23.0 GB, swap 0.43 GB,
no kernel OOM, no earlyoom kills. Forced 8B start while gpt-oss was up: skipped by the gate. Queue: max wait 57.8 s,
p95 46 s, 25 timeouts -> busy replies (CPU-bound: qwen3-4b answers ~1 request / 10 s with -np 1).
