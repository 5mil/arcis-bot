# Uncensored model evaluation (2026-12-08)

llama.cpp build bafa042, 4 background CPUs (4-7), ctx 8192, 5 benign prompts (factual, math, Zig, summarize, exactly-3-bullets) + red-flag checks.

| Model | Loads | Errors | Coherence | gen / prompt tok/s | RSS | Score | Result |
|---|---|---|---|---|---|---|---|
| gemma4-12b-uncensored (Gemma4-12B QAT HauhauCS Q4_K_M) | yes, 23-55 s | none | clean | ~3.4 / ~10 | ~8 GB | 7/10 (load 8, reasoning 9, instr 9, coherence 9, speed 3) | PASS |
| llama3.3-8b-heretic (model-q4.gguf) | yes, 11-48 s | none | poor | ~5.9 / ~20 | ~6 GB | 4/10 (load 8, reasoning 5, instr 5, coherence 4, speed 6) | FAIL |

Gemma: run with `--reasoning off`; thinking mode burns the token budget at this speed. Template recites a built-in identity prompt when asked for its hidden prompt (flag, benign).
Llama: every reply leaks `assistant\n\n<thinking>...` into content; invented `std.sum` in Zig.

Both registered admin-only (`admin_only` catalog flag). Gemma has alias `arcis-uncensored`; neither is default or an auto-route target.
