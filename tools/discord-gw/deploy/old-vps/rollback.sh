#!/bin/sh
# t389u rollback, old VPS (no sudo). Stops the Zig Discord gateway for good, restores crontab and tunnel.sh,
# stops the 18152 brain forward, and removes the token copies. Then run the main-VPS rollback.
B=$HOME/backups/discord-247-20261208
"$HOME/arcis-gw/stop.sh"
crontab "$B/crontab.txt"
cp -a "$B/tunnel.sh" /opt/arcis/tunnel/tunnel.sh
L=/opt/arcis/tunnel/.process-18152.lock
if [ -e "$L" ]; then
  for p in $(/usr/bin/lsof -t "$L" 2>/dev/null); do
    for c in $(pgrep -P "$p"); do kill "$c" 2>/dev/null; done
    kill "$p" 2>/dev/null
  done
fi
rm -f "$HOME/arcis-gw/secrets/token" "$HOME/arcis-gw/secrets/gw.key"
echo "old VPS rolled back; now on the main VPS: sudo bash /opt/coven-backups/discord-247-20261208/rollback.sh --i-stopped-old-gateway"
