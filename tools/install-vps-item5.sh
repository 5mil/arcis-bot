#!/usr/bin/env bash
# ITEM-5 installer (additive). Run as root from /opt/arcis/arcis-bot after
# `/opt/zig-0.16/zig build -Doptimize=ReleaseSafe -Dcpu=x86_64_v3`.
# Creates: user arcis-bot, /var/lib/arcis (hearth), /opt/arcis-bot/bin,
# arcis-bot.service (127.0.0.1:8130), arcis-dgb.service + .timer (paper only).
# Backs up any existing target file to /opt/coven-backups/item5-<ts>/ first.
set -euo pipefail
SRC=${SRC:-/opt/arcis/arcis-bot}
TS=$(date +%s); BK=/opt/coven-backups/item5-$TS
id arcis-bot >/dev/null 2>&1 || useradd --system --home-dir /var/lib/arcis --no-create-home --shell /usr/sbin/nologin --user-group arcis-bot
install -d -o arcis-bot -g arcis-bot -m 0750 /var/lib/arcis /var/lib/arcis/dgb
install -d -o root -g root -m 0755 /opt/arcis-bot /opt/arcis-bot/bin
backup() { [ -e "$1" ] && { mkdir -p "$BK"; cp -a "$1" "$BK/"; echo "backed up $1 -> $BK/"; } || true; }
for b in arcis-botd dgb-routine; do backup /opt/arcis-bot/bin/$b; install -o root -g root -m 0755 "$SRC/zig-out/bin/$b" /opt/arcis-bot/bin/$b; done
install -o root -g root -m 0755 "$SRC/tools/hearth.sh" /opt/arcis-bot/bin/arcis-hearth
for u in arcis-bot.service arcis-dgb.service arcis-dgb.timer; do backup /etc/systemd/system/$u; install -o root -g root -m 0644 "$SRC/deploy/systemd/vps/$u" /etc/systemd/system/$u; done
if [ ! -e /var/lib/arcis/routines.json ]; then
  cat > /var/lib/arcis/routines.json <<'J'
[{"id":"desk-digest","name":"Daily paper desk digest","prompt":"Summarize this DGB paper-trading desk observation in 3 short bullets (paper only, no advice): {desk}","every_s":86400,"write":false,"enabled":true}]
J
  chown arcis-bot:arcis-bot /var/lib/arcis/routines.json; chmod 0600 /var/lib/arcis/routines.json
fi
systemctl daemon-reload
systemctl enable --now arcis-bot.service
systemctl start arcis-dgb.service || true
systemctl enable --now arcis-dgb.timer
systemctl --no-pager --lines=0 status arcis-bot.service arcis-dgb.timer || true
