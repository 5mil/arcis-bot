# arcis-imagegen (t391u): Discord image generation for Arcis Bot

The old VPS (1 vCPU QEMU, SSE2 only, no AVX, ~590 MB free RAM) can't run a diffusion model: SD-Turbo q8 alone
peaks at 2.35 GB. So the old VPS keeps only the tiny Zig gateway, and rendering runs on the main VPS in the
background-core lane (CPUs 0-2, 4-6; core 3 stays for chat).

```
Discord ─ /imagine | !imagine | @Arcis draw ─▶ arcis-discord-gw (old VPS, Zig, ~2-3.5 MB RSS)
   ▲  deferred ack / "Generating…" + typing; PNG attached by edit   │ existing arcistunnel forward 18152→8152
   │                                                               ▼
   └──────────────── PNG ◀── arcis-discord-brain /discord/image (linking, owner, rate limits, filter, 1 at a time)
                                         │ X-Arcis-IMG-Key (separate key)
                                         ▼
                              arcis-imagegen 127.0.0.1:8153 (Zig, 0.5 MB idle) ─ spawns sd-cli per job, 120 s cap
```

* Engine: stable-diffusion.cpp `sd-cli` built from source (`/opt/llama/sdcpp`, commit 79dc7ca).
* Model: `Green-Sky/SD-Turbo-GGUF` / `sd_turbo-f16-q8_0.gguf` @ 19a31586 (sha256 d50be765…), plus the TAESD
  decoder `madebyollin/taesd` / `diffusion_pytorch_model.safetensors` @ 614f7681 (sha256 db169d69…).
  To re-fetch (resumable, verified), run `deploy/fetch-model.sh`. The model is registered in
  `/opt/llama/models/catalog.json` → `"image"` list (kind `image`).
* Measured at 512x512, 1 step, 6 threads under server load ~7: 43.5–45 s per image, 27 s when lighter.
  sd-cli peak RSS 2.35 GB, then fully unloaded (the process exits).
  FLUX.2-klein-4B Q4 (already on disk) did not finish in 10 min, so it was rejected.
* Limits:
  * gateway: 1 job per user, 4 in flight, 400-char prompt, local keyword filter.
  * brain: shared chat limiter, plus an image cooldown (admin 10 s, member 60 s) and an hourly cap (40/10).
  * Full regex filter: minors+sexual, CSAM terms, non-consent, bestiality, and explicit content in general
    (`ARCIS_IMG_ALLOW_NSFW=0`).
  * Renders are serialized (one at a time, 240 s queue wait). The worker kills sd-cli at 120 s.
* Brain or worker down: the gateway answers "queued", persists the request to `data/imgqueue/`, and replays it
  when they're back. Late slash-command results are posted to the channel.
* `/imagine` is registered once (global, guild + bot DM) and remembered in `data/cmds.ver`. For a read-only
  check, run the gateway with `GW_CMD_CHECK=1`.

Install / rollback: `deploy/install-main.sh` (main VPS, sudo) and `deploy/rollback.sh`
(`/opt/coven-backups/imagegen-20261208/`). For the old VPS, use `deploy/rollback-old.sh`
(`~/backups/imagegen-20261208/rollback.sh [--delete-command]`).
