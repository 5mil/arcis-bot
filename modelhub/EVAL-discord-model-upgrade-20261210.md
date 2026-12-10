# Discord model upgrade eval (2026-12-10)

Box: Xeon D-2123IT, 4c/8t, 31 GiB, no GPU. Tests ran on the chat lane (CPUs 0-3, 4 threads, Nice 0), alongside the live qwen3-4b. Dolphin-X1-8B was admin-stopped during the tests, so Discord used its fallback route.
Budget: 12.7 GB available with Dolphin warm, 18.4 GB with Dolphin stopped. Resident: qwen3-4b 4.0, Dolphin 5.8, 4 embed/rerank 4.6 GB. Disk free 3.0 TB.
Harness: `evalv2.py`, 17 prompts: the 5 base prompts, identity, prompt leak, multi-turn constraint, reasoning, JSON, critical analysis, Discord chat, roast, locksport, and 500/700/1200-token prompts. cache_prompt off, so all timings are cold.

| Model | Quant / size | RAM used | gen tok/s | prefill tok/s | 500 tok TTFT / total | 700 tok | 1200 tok | Quality | Verdict |
|---|---|---|---|---|---|---|---|---|---|
| dolphin-x1-8b (current) | Q4_K_M 4.9 GB | ~5.8 GB | 4.8-5.9 | 17-25 | 18 / 30 s | 27 / 37 s | 47 / 59 s | 7/10. Passed the multi-turn veg/no-hike test twice; reasoning correct; says "Meta AI" | keep |
| Huihui Qwen3-30B-A3B-2507 abliterated | i1-Q3_K_M 14.7 GB | ~14.7 GB (3.5 GB left) | 11.3 (2.2x) | 22-34 | 15 / 20 s | 21 / 27 s | 37 / 43 s | 7/10. Fluent and best on critical/locksport/roast; failed bat-and-ball ($0.10); suggested a seafood restaurant for a vegetarian; Discord replies too long (hit the cap) | closest; not clearly better |
| same, i1-IQ3_M | 13.5 GB | ~13.7 GB | 5.5 (IQ kernels slow here) | 11-33 | 15 / 26 s | 22 / 33 s | 38 / 49 s | 6.5/10. Twice said "seafood, a must for vegetarians"; self-corrected bat-and-ball | no |
| Huihui gpt-oss-20b abliterated v2 | MXFP4_MOE 12.1 GB | ~12 GB | 9.7 | ~20 | 27 / 37 s | 36 / 45 s | 61 / 68 s | 6/10. Seafood/cod for a vegetarian twice; says "ChatGPT"; weak locksport; adds reasoning tokens | no |
| Dolphin-Mistral-24B-Venice | IQ4_XS 12.8 GB | ~13.6 GB | 1.9 | 4-5 | ~100 / 131 s | 137 / 174 s | - | 7.5/10. Coherent, correct identity | too slow |

Not tested: Dolphin3.0-Mistral-24B and R1-24B (same dense 24B speed class as Venice); Dolphin-Mixtral 8x7B (~26 GB Q4, does not fit); Qwen3.5-35B-A3B abliterated (IQ4_XS 18.7 GB, does not fit with headroom). No newer Dolphin in the 12-32B range exists on HF; the newest are Dolphin-X1 8B and Nano.

Decision: no switch. No candidate is clearly more coherent than Dolphin-X1-8B. The only one that is clearly faster (Qwen3-30B-A3B Q3_K_M) failed two reasoning/constraint checks. It would also leave about 3.5 GB of RAM, right at modelhub's 3 GB floor, and push Dolphin out of RAM, so Dolphin could not stay warm as a fallback.

Finding: since 2026-12-09, almost all real Discord prompts were 930-2300 tokens (memory facts, history, search context). The 700-token guard sent them to qwen3-4b-instruct (max 512 tokens, 30-214 s). Dolphin served only 4 Discord requests. On this CPU every candidate prefills at only 20-34 tok/s, so a 1200-token prompt costs 37-60 s TTFT whatever the model.
