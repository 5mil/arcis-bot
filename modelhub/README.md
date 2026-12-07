# arcis-modelhub — on-demand local models

Pull GGUF models from Hugging Face (repo + quant/file) or any public `https://…/*.gguf` URL, register them as
`llama@<name>` instances, and start / stop / test / delete them — from the coven console **Engine** tab or from
Arcis Bot chat with `/model …`. Stdlib Python only; no cloud AI, everything runs on the box.

## Pieces
| file | deployed to | role |
|---|---|---|
| `modelhub/arcis_modelhub.py` | `/opt/arcis-modelhub/` | service on `127.0.0.1:8157` (unit `deploy/systemd/arcis-modelhub.service`) |
| `modelhub/modelhub_cmd.py` | `/opt/arcis-modelhub/`, `/opt/coven/bin/`, `/opt/arcis-chatq/` | shared `/model` command parser + client |
| `chatq/chatq_modelhub.py` + hook in `chatq/arcis_chatq.py` | `/opt/arcis-chatq/` | `/model` in Arcis Bot (arcis-botd → chatq) chat; `/model use` sticks per `arcis.key` |
| `modelhub/coven/bot_hub.py` | `/opt/coven/bin/` (+ 2 lines at the end of `coven-bot.py`) | console routes `bot/admin/hub/*` and `/model` in the console Arcis Bot chat |
| `modelhub/coven/modelhub.js` | `/opt/coven/www/` (+ script tag, + Engine-tab hook in `app.js`) | Engine tab "Model manager" panel |

## What a pull does
1. Hugging Face: lists the repo's GGUF files via the public API (`/api/models/<repo>?blobs=true`), picks the requested
   quant (default Q4_K_M → Q4_K_S → IQ4_XS → Q4_0 → Q5_K_M → Q8_0 → smallest), handles split `-0000N-of-0000M` files.
   Custom URL: https only, host must resolve to a public address, file must start with the `GGUF` magic.
2. Refuses if the disk would drop below 50 GB free (`MODELHUB_DISK_RESERVE_GB`) or the name/file already exists.
3. Downloads in a child process as the unprivileged `arcis-modelhub` user into `/opt/llama/models/.hub-dl/<key>/`
   (resumable with HTTP Range; progress in `progress.json`), verifies sha256 against Hugging Face's LFS hash (or the
   `sha256=` you give for a URL), then renames the file into `/opt/llama/models/`.
4. Registers: reads GGUF metadata (arch, layers, KV heads, trained context) → picks `CTX` (≤ 8192 by default, halved
   while the KV cache would outweigh the weights) and estimates peak RAM; writes `/etc/llama/<name>.env`
   (`THREADS=4`, `--jinja -lm none -np 1 -cram 256`), `llama@<name>.service.d/memory.conf`, a `catalog.json` entry
   (`"hub": true`, port from 8200-8299), and the coven sudoers start/stop lines (`/etc/sudoers.d/coven-modelhub`,
   checked with `visudo -cf`).

## Running
`start` checks MemAvailable minus the estimate against a 3 GB headroom. If it won't fit it refuses and names what to
stop; it only stops models you list (`stop=[…]`), and pinned ones (gpt-oss-20b, qwen3-4b-instruct, embed/rerank) also
need `force`. The engine (`:8080`) loads `catalog.json` at start-up, so a freshly pulled model is served directly on its
own port (coven-bot and chatq fall back automatically) until the engine's next restart.

## Chat commands (admin only)
`/model help · search <text> · files <owner/repo> · pull <owner/repo[:quant]|https URL> [name=x] [ctx=N] [sha256=…] ·
jobs · cancel <job> · list [all] · run <name> [stop=a,b] [force] · stop <name> · test <name> <prompt> ·
use <name>|auto · fit <name> · delete <name> confirm`

## Secrets
Service key: `/etc/arcis-modelhub/token` (root:arcis-modelhub-rpc 0640; coven and arcis-chatq are in the group).
Gated Hugging Face repos: accept the license on huggingface.co, then put a read token in `/opt/coven/secrets/hf_token`
(root-only, one line). It is only sent to huggingface.co (dropped on cross-host redirects) and never logged/returned.

## Tests
`python3 modelhub/test_modelhub.py` (offline).
