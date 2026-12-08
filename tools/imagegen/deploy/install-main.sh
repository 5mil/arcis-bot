#!/bin/sh
# t391u install on the main VPS (run with sudo from the staging dir). Backs up first.
set -eu
S=$(cd "$(dirname "$0")" && pwd)
BK=/opt/coven-backups/imagegen-20261208
mkdir -p $BK/files $BK/state
[ -f $BK/files/brain_api.py ] || cp -a /opt/arcis/discord-bridge/brain_api.py $BK/files/brain_api.py
[ -f $BK/files/catalog.json ] || cp -a /opt/llama/models/catalog.json $BK/files/catalog.json
systemctl cat arcis-discord-brain > $BK/state/arcis-discord-brain.unit.txt 2>&1 || true
ls -la /etc/systemd/system/arcis-discord-brain.service.d > $BK/state/brain-dropins.txt 2>&1 || true
ss -ltn > $BK/state/listen.txt
cp -a "$S/rollback.sh" $BK/rollback.sh; chmod 700 $BK/rollback.sh
# key (separate from the gateway key)
install -d -m 700 /opt/coven/secrets/imagegen
[ -s /opt/coven/secrets/imagegen/img.key ] || (umask 077; head -c 32 /dev/urandom | base64 | tr -d '\n' > /opt/coven/secrets/imagegen/img.key)
chmod 600 /opt/coven/secrets/imagegen/img.key
# worker
install -d -m 755 /opt/arcis-imagegen/bin
install -m 755 "$S/arcis-imagegen" /opt/arcis-imagegen/bin/arcis-imagegen
install -m 644 "$S/arcis-imagegen.service" /etc/systemd/system/arcis-imagegen.service
# brain
install -o arcis-bridge -g arcis-apps -m 640 "$S/brain_api.py" /opt/arcis/discord-bridge/brain_api.py
install -d /etc/systemd/system/arcis-discord-brain.service.d
install -m 644 "$S/brain-imagegen.conf" /etc/systemd/system/arcis-discord-brain.service.d/zz-imagegen.conf
systemctl daemon-reload
systemctl enable --now arcis-imagegen
systemctl restart arcis-discord-brain
sleep 2
systemctl is-active arcis-imagegen arcis-discord-brain
