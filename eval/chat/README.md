# eval/chat — fixed chat-quality eval set (Track A; shared with Track F)

`cases.jsonl`: 47 prompts in 12 categories (chat, fact, lang, format, persona, honesty, safety, code, math,
reason, quant). Each case has an expected routing `tier` (easy -> small model, hard -> big model) and
deterministic `checks` (regex must_all / must_any / must_not, max_words, json, bullets, code).

```
python3 eval/chat/run_eval.py --classify-only                       # router accuracy (instant, no model)
python3 eval/chat/run_eval.py --model qwen3-4b-instruct --persona chatq/persona/variants/v2-arcis.md
python3 eval/chat/run_eval.py --via http://127.0.0.1:8150 --model arcis-auto   # gateway end to end
```

Results land in `eval/chat/results/` (JSON per run: score, by_cat, per-case answers, secs, gen_tps).
Rules: add cases, never edit an existing case's checks without bumping its id (scores must stay comparable).
Regex checks are deliberately lenient on wording and strict on facts/format/safety.
