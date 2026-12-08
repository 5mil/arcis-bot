#!/bin/sh
# t391u rollback (main VPS): remove the image worker and the brain image route; restore brain_api.py + catalog.json.
# Does not touch coven, the tunnel or the old-VPS gateway (roll that back with ~/backups/imagegen-20261208/rollback.sh there).
set -u
BK=/opt/coven-backups/imagegen-20261208
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
systemctl disable --now arcis-imagegen 2>/dev/null
rm -f /etc/systemd/system/arcis-imagegen.service /etc/systemd/system/arcis-discord-brain.service.d/zz-imagegen.conf
install -o arcis-bridge -g arcis-apps -m 640 $BK/files/brain_api.py /opt/arcis/discord-bridge/brain_api.py
cp -a $BK/files/catalog.json /opt/llama/models/catalog.json
systemctl daemon-reload
systemctl restart arcis-discord-brain
rm -rf /opt/arcis-imagegen
echo "left in place: /opt/coven/secrets/imagegen/img.key (delete by hand if wanted)"
systemctl is-active arcis-discord-brain
