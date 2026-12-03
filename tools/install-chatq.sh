#!/bin/bash
# Track A: install/refresh arcis-chatq (idempotent). Run from the repo root: sudo bash tools/install-chatq.sh
# Backs up the previous install to /opt/coven-backups/chatq-<ts>/. Roll back: sudo systemctl disable --now arcis-chatq
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
cd "$(dirname "$0")/.."
python3 chatq/test_chatq.py >/dev/null
TS=$(date -u +%Y%m%dT%H%M%SZ); BK=/opt/coven-backups/chatq-$TS
if [ -d /opt/arcis-chatq ]; then mkdir -p "$BK"; cp -a /opt/arcis-chatq "$BK/"; cp -a /etc/systemd/system/arcis-chatq.service "$BK/" 2>/dev/null || true; fi
id arcis-chatq >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /var/lib/arcis-chatq --shell /usr/sbin/nologin arcis-chatq
install -d -o root -g root -m 755 /opt/arcis-chatq /opt/arcis-chatq/persona /opt/arcis-chatq/persona/variants
install -o root -g root -m 644 chatq/arcis_chatq.py /opt/arcis-chatq/arcis_chatq.py
install -o root -g root -m 644 chatq/persona/arcis.md /opt/arcis-chatq/persona/arcis.md
install -o root -g root -m 644 chatq/persona/variants/*.md /opt/arcis-chatq/persona/variants/
install -o root -g root -m 644 deploy/systemd/vps/arcis-chatq.service /etc/systemd/system/arcis-chatq.service
systemctl daemon-reload
systemctl enable arcis-chatq >/dev/null 2>&1
systemctl restart arcis-chatq
for i in $(seq 1 20); do curl -fsS -m 2 http://127.0.0.1:8150/health >/dev/null && break; sleep 0.5; done
curl -fsS -m 5 http://127.0.0.1:8150/health; echo
echo "installed arcis-chatq (backup: ${BK:-none})"
