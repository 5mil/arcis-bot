#!/bin/bash
# Roll back the Hermes 3 Discord default: Dolphin-X1-8B is the default again, guard back to the code default (700).
# Never restarts coven. Deletes nothing (Hermes GGUF/env/catalog entry stay, admin-only, stopped).
set -uo pipefail
B=/opt/coven-backups/discord-model-upgrade-20261210/hermes
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
cp -a $B/files/opt/llama/models/catalog.json /opt/llama/models/catalog.json
cp -a $B/files/opt/arcis-modelhub/arcis_modelhub.py /opt/arcis-modelhub/arcis_modelhub.py
cp -a $B/files/opt/arcis-chatq/chatq_modelhub.py /opt/arcis-chatq/chatq_modelhub.py
rm -f /etc/systemd/system/arcis-chatq.service.d/zz-discord-guard.conf
systemctl daemon-reload
systemctl restart arcis-modelhub
systemctl restart arcis-chatq
systemctl stop llama@hermes-3-8b 2>/dev/null || true
systemctl start llama@dolphin-x1-8b
for i in $(seq 1 40); do curl -sf http://127.0.0.1:8204/health >/dev/null && break; sleep 3; done
echo "rolled back: dolphin-x1-8b default, guard 700"; systemctl is-active llama@dolphin-x1-8b arcis-chatq arcis-modelhub
