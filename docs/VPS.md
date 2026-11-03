# Full VPS instructions — Arcis DGB desk

Paper first. No keys. Live stays behind the gate.
Split is 50/50. Reward: `DLbr1DaJs8bAU7BJfW92rLheVZHzDmR5KJ`.

Assumes Ubuntu or Debian. Paths match `deploy/systemd/arcis-dgb.service`.

## 1. Base hardening (as root)

```bash
apt update && apt -y upgrade
apt -y install git curl xz-utils ufw fail2ban unattended-upgrades
adduser --disabled-password --gecos "" admin && usermod -aG sudo admin
mkdir -p /home/admin/.ssh && cp ~/.ssh/authorized_keys /home/admin/.ssh/
chown -R admin:admin /home/admin/.ssh
chmod 700 /home/admin/.ssh && chmod 600 /home/admin/.ssh/authorized_keys
sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/; s/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
systemctl restart ssh
ufw default deny incoming && ufw default allow outgoing && ufw allow OpenSSH && ufw --force enable
dpkg-reconfigure -f noninteractive unattended-upgrades
useradd -r -m -d /opt/arcis -s /usr/sbin/nologin arcis
```

Open a second terminal and confirm you can log in as `admin` with your key before closing the root session.

## 2. Zig, clone, build (as admin)

Match the Zig version to the one the repo builds with (0.18.0-dev works).

```bash
# example; adjust URL if needed
curl -LO https://ziglang.org/builds/zig-linux-x86_64-0.18.0-dev.367+187d0bf9e.tar.xz
sudo tar -xJf zig-linux-x86_64-0.18.0-dev.367+187d0bf9e.tar.xz -C /opt
sudo ln -sf /opt/zig-linux-x86_64-0.18.0-dev.367+187d0bf9e/zig /usr/local/bin/zig
sudo -u arcis git clone https://github.com/5mil/arcis-bot.git /opt/arcis/arcis-bot
cd /opt/arcis/arcis-bot
sudo -u arcis zig build -Doptimize=ReleaseSafe
ls zig-out/bin/   # should list dgb-routine
```

Do **not** pass `-Dfunding` for the paper phase.

## 3. Hearth

```bash
sudo install -d -o arcis -g arcis -m 700 /var/lib/arcis-dgb
sudo install -d -o root -g arcis -m 750 /etc/arcis
```

`/var/lib/arcis-dgb` is the hearth. `/etc/arcis` stays empty until live.

## 4. Paper timer

```bash
sudo cp deploy/systemd/arcis-dgb.service deploy/systemd/arcis-dgb.timer /etc/systemd/system/
sudo systemctl edit arcis-dgb.service
```

Add this override if paths differ:

```ini
[Service]
User=arcis
WorkingDirectory=/opt/arcis/arcis-bot
ExecStart=
ExecStart=/opt/arcis/arcis-bot/zig-out/bin/dgb-routine
Environment=HEARTH=/var/lib/arcis-dgb
ProtectSystem=strict
ReadWritePaths=/var/lib/arcis-dgb
NoNewPrivileges=yes
PrivateTmp=yes
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl start arcis-dgb.service
sudo systemctl enable --now arcis-dgb.timer
```

## 5. Health checks

```bash
systemctl list-timers arcis-dgb.timer
systemctl status arcis-dgb.service
journalctl -u arcis-dgb -n 50 --no-pager
ls -lt /var/lib/arcis-dgb
```

Healthy when each run exits 0, ledger timestamps move every 2 hours, and numbers match the paper desk. Run 2–3 days before considering shadow.

## 6. Wallet and exchange key (do not install in paper phase)

- Exchange API key: later in `/etc/arcis/exchange.env` (root:arcis, 640), loaded via `EnvironmentFile=`. Trade only, no withdrawals, IP allowlisted to the VPS.
- Local DGB wallet key: not for the trading unit. Separate file `/etc/arcis/wallet.key` (600). Only sends a capped float to the exchange and pays the 50/50 split to the funding address and `DLbr1DaJs8bAU7BJfW92rLheVZHzDmR5KJ`.
- Funding address: baked in with `-Dfunding=D...` only when going live.

## 7. Shadow (24 hours) then live

**Shadow**
- Add the read-only exchange client and the trade-only key.
- Run the same timer for 12 straight ticks.
- Must pass every check in `docs/SHADOW.md` (exact paper match, exchange rules, no duplicates after restart, kill switch / caps / gate each tested once).
- Any failure restarts the 24 hours.

**Live**
- Rebuild with `-Dfunding=D...`.
- Fund the exchange with only the ~$20 float.
- A person issues that day’s `live.enable` token by hand.
- Kill switch: create the `KILL` file to stop the next tick. `systemctl disable --now arcis-dgb.timer` stops everything.

See also `docs/SHADOW.md` and `docs/WALLETS.md`.
