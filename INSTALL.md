# Install Arcis Bot

Build the local Arcis Bot daemon (`arcis-botd`) and run it on loopback only.

This repository is the daemon used on both the VPS (`127.0.0.1:8130`) and the PC. The full server rebuild, including Coven, the engine, models, watchdog, and backups, is documented in `INSTALL.md` on the `product-package-20261201` branch of `5mil/arcis`.

**Rules:** paper trading only; no wallet, exchange, signing, or live-trading tools; no secrets in git; bind `127.0.0.1` only.

## Build

Zig 0.16:

```bash
/opt/zig-0.16/zig build -Doptimize=ReleaseSafe -Dcpu=x86_64_v3
```

The binary is `zig-out/bin/arcis-botd` (or `arcis-botd.exe` for a Windows cross-build). Binaries are not stored in git.

## VPS install

```bash
sudo install -D -m 0755 zig-out/bin/arcis-botd /opt/arcis/arcis-bot/zig-out/bin/arcis-botd
sudo cp deploy/systemd/vps/arcis-bot.service /etc/systemd/system/arcis-bot.service
sudo cp deploy/systemd/vps/arcis-dgb.service deploy/systemd/vps/arcis-dgb.timer /etc/systemd/system/  # paper desk tick
# optional drop-ins for CPU weight live under the 5mil/arcis product-package branch, deploy/vps/systemd-dropins/
sudo systemctl daemon-reload
sudo systemctl enable --now arcis-bot.service arcis-dgb.timer
```

The daemon talks to the engine at `http://127.0.0.1:8080` over `/v1`. Do not give it wallet, signing, order, or key tools. Hearth data lives in `/var/lib/arcis` (encrypted snapshots are taken by `arcis-hearth-sync` on the VPS).

## PC install

See `pc-kit/` on the `5mil/arcis` product-package branch. Build or copy `arcis-botd.exe` yourself; it is not in git. Point the bot at a local llama-server first, with the VPS engine as an online fallback over the SSH tunnel.

## Verify

```bash
curl -sS http://127.0.0.1:8130/health
sudo /usr/local/bin/arcis-doctor   # if the rest of the VPS stack is installed
```
