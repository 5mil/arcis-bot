# Hermes 3 as the Discord default (2026-12-10)

Owner request (pt405u): switch the Discord default to Hermes 3 (Nous Research). Applied as asked.

Source: NousResearch/Hermes-3-Llama-3.1-8B-GGUF, Q4_K_M, 4.92 GB (llama3 license), sha256-verified by modelhub. The 70B does not fit; Hermes-4.3-36B (Q4 ~20 GB) would leave under 3 GB free. Catalog name `hermes-3-8b`, alias `arcis-hermes`, port 8209, ctx 8192 (fits the 930-2,300 token prompts plus reply), `-n 768`, ChatML from the GGUF's embedded template via `--jinja`. members=true, keep_warm, chat lane (CPUs 0-3).

Chain: `hermes-3-8b` (default) -> `dolphin-x1-8b` (`discord_fallback`) -> qwen3-4b route. The guard `CHATQ_DISCORD_MAX_PROMPT_TOK` is 2800 via the drop-in `arcis-chatq.service.d/zz-discord-guard.conf` (code default stays 700).

## Same evalv2 set, direct to llama-server (cold cache, 4 threads)
| | Hermes 3 8B | Dolphin-X1-8B |
|---|---|---|
| Score | 5.5/10 | 7/10 |
| gen tok/s | 5.8 | 4.8-5.9 |
| 500-token prompt TTFT / total | 19 / 26 s | 18 / 30 s |
| 700 | 27 / 38 s | 27 / 37 s |
| 1,200 | 47 / 59 s | 47 / 59 s |
| 2,000 | 78 / 88 s | 80 / 91 s |
| RAM (RSS) | ~5.9 GB | ~5.8 GB |

Hermes vs Dolphin, plainly: Hermes is worse. The Zig answer came back commented out with `///` and typed wrongly (`var sum = 0`). Bat-and-ball derived $0.05 and then answered $0.10. Without a persona it claimed to be built by Google. It gave very short, bland Discord/chat replies. It was fine on the vegetarian multi-turn, JSON, bullets, summary and the critical-analysis prompt. Both models read prompts at about 24 tok/s, so speed is the same.

## Through the Discord brain (real path, Arcis persona)
Member DMs, 40 to 2,299 prompt tokens: replies in 5-109 s, all answered by hermes-3-8b (chatq log tier `discord-hermes-3-8b`). It says it is Arcis, never Hermes or ChatGPT, but invents a creator ("Adept" for a member; "Five Mil / coven admin" for the owner).
Owner DM (~1,450-token memory prefix): 91 s for the intro, 119 s with a ~1,900-token message (the reply echoed the user's question), and 243 s for a Zig request. The Zig answer was invalid (`if a > b {`). That run overlapped a 4,089-token qwen3-4b job on the same cores, which halved prefill to 13 tok/s.
Fallback tests: Hermes stopped -> Dolphin answered; both stopped -> qwen3-4b answered.
The footer reads "answered by vps-engine" for every model (it names the host, not the model), so the model was confirmed from the llama and chatq logs.
RAM with both models warm: ~7 GB available (modelhub floor 3 GB).
