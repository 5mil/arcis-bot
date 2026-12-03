#!/usr/bin/env bash
# Track B install (idempotent, additive). Run on the new VPS as goji: sudo bash install-track-b.sh <dir-with-these-files>
# New: user arcis-kb, group arcis-kb-rpc, /opt/arcis-kb, /var/lib/arcis-kb, /var/lib/arcis-sync, /etc/arcis-kb/token,
#      arcis-kb.service (127.0.0.1:8160), arcis-hearth-snapshot.timer, arcis-hearth-sync.path, drop-ins for coven-bot
#      (group) and arcis-bot (ARCIS_RECALL). Restarts only arcis-kb, coven-bot and arcis-bot (never coven).
set -euo pipefail
S=${1:?source dir}; TS=$(date +%s); BK=/opt/coven-backups/track-b-install-$TS
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
mkdir -p "$BK"
getent group arcis-kb-rpc >/dev/null || groupadd --system arcis-kb-rpc
id arcis-kb >/dev/null 2>&1 || useradd --system --home-dir /var/lib/arcis-kb --shell /usr/sbin/nologin --user-group arcis-kb
install -d -o root -g root -m 755 /opt/arcis-kb /opt/arcis-kb/bin
[ -d /opt/arcis-kb/bin ] && cp -a /opt/arcis-kb/bin "$BK/arcis-kb-bin" 2>/dev/null || true
install -o root -g root -m 755 "$S/arcis_kb.py" /opt/arcis-kb/bin/arcis_kb.py
install -o root -g root -m 755 "$S/hearth_sync.py" /opt/arcis-kb/bin/arcis-hearth-sync
install -d -o arcis-kb -g arcis-kb -m 750 /var/lib/arcis-kb
install -d -o root -g root -m 700 /var/lib/arcis-sync /var/backups/arcis-hearth /etc/arcis-hearth
install -d -o root -g arcis-kb-rpc -m 750 /etc/arcis-kb
if [ ! -s /etc/arcis-kb/token ]; then (umask 027; openssl rand -hex 32 > /etc/arcis-kb/token); fi
chown root:arcis-kb-rpc /etc/arcis-kb/token; chmod 640 /etc/arcis-kb/token
# one passphrase for kit import, sync and snapshots: the kit's hearth.pass (never printed)
if [ ! -s /etc/arcis-hearth/hearth.pass ]; then
  if [ -s /home/goji/arcis-pc-kit/hearth.pass ]; then install -o root -g root -m 600 /home/goji/arcis-pc-kit/hearth.pass /etc/arcis-hearth/hearth.pass
  else (umask 077; openssl rand -base64 48 > /etc/arcis-hearth/hearth.pass); fi
fi
for u in arcis-kb.service arcis-hearth-snapshot.service arcis-hearth-snapshot.timer arcis-hearth-sync.service arcis-hearth-sync.path; do
  [ -f /etc/systemd/system/$u ] && cp -a /etc/systemd/system/$u "$BK/"
  install -o root -g root -m 644 "$S/$u" /etc/systemd/system/$u
done
install -d /etc/systemd/system/coven-bot.service.d /etc/systemd/system/arcis-bot.service.d
install -o root -g root -m 644 "$S/coven-bot-kb.conf" /etc/systemd/system/coven-bot.service.d/kb.conf
install -o root -g root -m 644 "$S/arcis-bot-recall.conf" /etc/systemd/system/arcis-bot.service.d/recall.conf
# Track F backup: include the KB + sync state (root-owned list, one path per line)
X=/etc/arcis-ops/backup-extra-paths; install -d -m 700 /etc/arcis-ops; touch $X; chown root:root $X; chmod 644 $X
for p in /var/lib/arcis-kb /var/lib/arcis-sync; do grep -qxF "$p" $X || echo "$p" >> $X; done
systemctl daemon-reload
systemctl enable --now arcis-kb.service arcis-hearth-snapshot.timer arcis-hearth-sync.path
echo "installed; backups in $BK"
