#!/bin/bash
# t390u rollback: restore arcis_tools.py and arcis_chatq.py from the backup, remove web_prefetch.py, restart both.
set -euo pipefail
BK=/opt/coven-backups/url-fetch-20261208
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
cp -a $BK/files/opt/arcis-tools/arcis_tools.py /opt/arcis-tools/arcis_tools.py
cp -a $BK/files/opt/arcis-chatq/arcis_chatq.py /opt/arcis-chatq/arcis_chatq.py
rm -f /opt/arcis-tools/web_prefetch.py
rm -rf /opt/arcis-tools/__pycache__ /opt/arcis-chatq/__pycache__ 2>/dev/null || true
systemctl restart arcis-tools arcis-chatq
echo "rolled back"
