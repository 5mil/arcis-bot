# arcis-discord-gw — always-on Discord front door for Arcis Bot (t388u/t389u)

Split of the Discord bot into a tiny **front door** and the existing **brain**:

```
Discord ──wss/TLS── arcis-discord-gw (Zig, old VPS, ~2 MB RSS)
                        │  127.0.0.1:18152  (arcistunnel SSH forward, loopback only, shared key)
                        ▼
              arcis-discord-brain (main VPS 127.0.0.1:8152; imports bridge.py rules)
                        │
                     arcis-botd :8130 → chatq :8150 → models
```

* **Front door** (`src/main.zig`, Zig 0.14, std only, static musl binary): holds the gateway (identify/resume,
  heartbeats with zombie detection, reconnect with backoff), sends *typing* the moment a DM / @mention arrives,
  and forwards it to the brain.
  * answer within `GW_HOLD_MS` (8 s): plain reply.
  * slower (big model, long prompts): posts a short holding reply, keeps typing, then **edits** it with the answer
    (up to `GW_MAX_WAIT_S`, 900 s).
  * brain unreachable: replies "queued", persists the message in `data/queue/`, and when `/discord/health`
    is green again it answers and edits that notice.
  * every exchange goes to `data/log/conv.jsonl`; a sync loop pushes new lines to the brain
    (`gateway-conv.jsonl` next to `links.json`), so the main server keeps the full record.
  * forwards new arcis-botd inbox items to the pinned owner DM (same as the old bridge).
* **Brain** (`brain/brain_api.py`): same rules as `bridge.py` (it imports it): linking, owner pinning,
  refusals, rate limits, admin DM commands. Answers via arcis-botd. Logs to `conversations.jsonl`.

## Build
```
zig build --release=safe -Dtarget=x86_64-linux-musl -Dcpu=x86_64   # baseline CPU: the old VPS is a QEMU vCPU
```

## Run (old VPS, no sudo)
`~/arcis-gw/{bin/arcis-discord-gw,run.sh,watchdog.sh,stop.sh,start.sh}`, secrets in `~/arcis-gw/secrets/`
(`token`, `gw.key`, mode 600). cron: `@reboot` + every minute `watchdog.sh`. `run.sh` restarts the binary 5 s after
any exit; exit 4 (token rejected / bad intents) writes `data/FATAL` and stops. One instance per data dir (flock).
The tunnel forward is `start_one 18152 8152 discord-brain` in `/opt/arcis/tunnel/tunnel.sh`.

Test mode: `GW_DRY=1 GW_NO_GATEWAY=1 GW_INJECT_PORT=18199` (REST calls are logged, fake MESSAGE_CREATE JSON lines
are accepted on loopback). `GW_SELFTEST=1` does a read-only `GET /users/@me` and exits.

## Main VPS
`deploy/main-vps/install-new.sh` (backups first): brain unit, `PermitOpen 127.0.0.1:8152` for arcistunnel, the chat
CPU lane drop-ins (`zz-discord247-lane.conf`), coder/gpt-oss thread counts, and the chatq patch (Arcis Bot traffic is
exempt from the improve yield; the small model stays warm). Rollback: `deploy/*/rollback.sh`.

### CPU lanes (Xeon D-2123IT, 4 cores / 8 threads; CPU n and n+4 are one core)
| lane | CPUs | units |
|---|---|---|
| chat (reserved core 3) | 3,7 + may use all | llama@qwen3-4b-instruct (threads on 0-3, weight 400), embed/rerank, chatq, arcis-bot, coven-bot, engine, kb, discord-brain |
| big chat model | 4-6 | llama@gpt-oss-20b (3 threads) |
| heavy / background | 0-2,4-6, `CPUWeight=idle` (SCHED_IDLE) | every other llama@ (coder 6 threads, model-manager pulls), coven-improve*, coven-pull, eval, mirror, backup, hearth-snapshot, dgb |
| soft background | 0-2,4-6, weight unchanged | coven-research, desk-aux, modelhub, arcis-tools |
