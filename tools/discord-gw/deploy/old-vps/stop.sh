#!/bin/sh
# Stop the gateway and keep it stopped (touches DISABLED so cron does not restart it). Exact PIDs only.
G=$HOME/arcis-gw
touch "$G/DISABLED"
for f in "$G/data/.wrapper.lock" "$G/data/gw.lock"; do
  [ -e "$f" ] && for p in $(/usr/bin/lsof -t "$f" 2>/dev/null); do kill "$p" 2>/dev/null; done
done
sleep 1
echo "stopped; remove $G/DISABLED and run $G/watchdog.sh to start again"
