# Run the DGB desk locally on a VPS

Paper first. No keys. Live stays behind the gate.

## 1. Paper desk (unattended)

```bash
sudo useradd -r -m -s /bin/bash arcis || true
sudo mkdir -p /var/lib/arcis-dgb
sudo chown arcis:arcis /var/lib/arcis-dgb

# as arcis
cd /home/arcis
git clone https://github.com/5mil/arcis-bot.git
cd arcis-bot
# install zig, then:
zig build -Doptimize=ReleaseSafe routine

sudo cp deploy/systemd/arcis-dgb.service deploy/systemd/arcis-dgb.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now arcis-dgb.timer
```

Check:
```bash
systemctl list-timers arcis-dgb.timer
journalctl -u arcis-dgb -n 50
ls /var/lib/arcis-dgb
```

Leave it a few days and compare with the paper ledger.

## 2. Later: live (still gated)

Only after an exchange client exists and shadow mode is clean.

Needs all of:
- Exchange API key: trade only, no withdrawals, IP-allowlisted to the VPS
- Key in a root-owned 0600 EnvironmentFile
- Today's `live.enable` token
- No `KILL` file
- Daily-loss and size caps pass
- Start with ~$20

Switch is a separate unit or flag so paper is one command away.
On every start the bot must reconcile open orders and balances or halt.

## 3. Local DGB wallet

It is the bank, not the trader.
- Sends a capped float to the exchange deposit address.
- Grid orders happen on the exchange.
- Profits withdraw back to the wallet, then 5% funding / 95% to `DLbr1DaJs8bAU7BJfW92rLheVZHzDmR5KJ`.
- Keep the wallet key out of the trading process.
- Trading key never has withdrawal permission.
