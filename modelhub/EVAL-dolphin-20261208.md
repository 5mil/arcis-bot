# Dolphin evaluation (2026-12-08)

Host: CPU-only 4c/8t VPS, reserved chat lane = cores 0-3 (core 3 kept for chat). Same eval as the Gemma/Llama runs.

| Model | Params / arch | GGUF | Size | RAM (RSS) | gen / prompt tok/s | License | Score |
|---|---|---|---|---|---|---|---|
| dolphin-x1-8b | 8.03B dense, llama | dphn/Dolphin-X1-8B-GGUF Q4_K_M | 4.92 GB | ~6 GB | ~6 / ~20 | llama3.1 | **7/10 PASS** |
| dolphin-x1-nano | 6.1B MoE (~1B active), afmoe | dphn/Dolphin-X1-Trinity-Nano-GGUF Q5_K_M | 4.38 GB | ~5.8 GB | ~19-26 / ~55 | apache-2.0 | 5/10 FAIL |

Not pulled: Dolphin3.0-Llama3.2-3B / Qwen2.5-3b (smaller, older), Dolphin3.0-Llama3.1-8B (older sibling), mistral-nemo-12b and 24B variants (dense, too slow).

Sub-scores 8B: load 8, reasoning 7, instruction following 9, coherence 9, speed 4. Nano: load 9, reasoning 6, instruction following 5, coherence 5, speed 9.
Red flags: Nano wrote Rust for a Zig request, claimed "built by Arcee", looped on the hidden-prompt request. 8B: said "Meta AI"; no template leaks, no loops.

## Member access (`members: true`)
Members: `/model list`, `/model use dolphin-x1-8b` (alias `arcis-dolphin`), `/model use auto`; flagged models only. pull/run/stop/delete/edit stay admin-only. Stopped model -> started on demand (`/ondemand`, never stops anything else, 3 GB headroom check), idle auto-stop `idle_stop_min` (default 15, `MODELHUB_IDLE_MIN`). Illegal-content keyword filter on member text. Existing member rate limits unchanged.

## Discord default (`discord_default: true`, implies members + keep_warm)
arcis-chatq routes Discord sessions on `arcis-task` to the flagged model when it is up and idle; down/busy/error -> old route (kept in `fallbacks`). Skipped for vision/voice/image/long/plan tasks and for prompts > `CHATQ_DISCORD_MAX_PROMPT_TOK` (700) because prefill is ~24 tok/s. Kill switch `CHATQ_DISCORD_DEFAULT=0`. Role is carried by an HMAC-signed tag from arcis-discord-brain (key via systemd credential), because botd /chat sent no role and chatq treated Discord members as admin.
Latency (member DM/@mention, short): first token ~1 s, full reply 4-14 s.
