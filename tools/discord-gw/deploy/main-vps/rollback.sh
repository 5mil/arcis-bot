#!/bin/bash
# t389u rollback, main VPS. Run the OLD VPS rollback first (~/backups/discord-247-20261208/rollback.sh on
# 203.161.50.124) so the Zig gateway is off, then: sudo bash rollback.sh --i-stopped-old-gateway
# Without that flag everything is rolled back except re-enabling the old Python bridge (two bots on one token = double replies).
set -euo pipefail
BK=/opt/coven-backups/discord-247-20261208
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
systemctl disable --now arcis-discord-brain 2>/dev/null || true
rm -f /etc/systemd/system/arcis-discord-brain.service /opt/arcis/discord-bridge/brain_api.py
for f in /opt/arcis-chatq/arcis_chatq.py /etc/llama/qwen3-coder-30b-a3b.env /etc/llama/gpt-oss-20b.env \
         /etc/ssh/sshd_config.d/60-arcistunnel.conf /home/arcistunnel/.ssh/authorized_keys; do
  cp -a "$BK/files$f" "$f"
done
sshd -t && systemctl reload ssh
find /etc/systemd/system -path '*.d/zz-discord247-lane.conf' -print -delete
rmdir /etc/systemd/system/*.d 2>/dev/null || true   # only removes drop-in dirs left empty
systemctl daemon-reload
systemctl restart arcis-chatq arcis-bot coven-bot
if [ "${1:-}" = "--i-stopped-old-gateway" ]; then
  systemctl enable --now arcis-discord-bridge
  echo "old Python bridge re-enabled"
else
  echo "NOT re-enabling arcis-discord-bridge: stop the old-VPS gateway first, then: systemctl enable --now arcis-discord-bridge"
fi
echo "rollback done (running embed/rerank/engine/kb keep their new OOM scores until their next restart; harmless)"
