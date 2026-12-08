#!/bin/sh
# cron (@reboot and every minute): start the arcis-discord-gw wrapper if it is not running.
# Disable: touch ~/arcis-gw/DISABLED (the running gateway keeps going until stopped with ~/arcis-gw/stop.sh).
G=$HOME/arcis-gw
[ -f "$G/DISABLED" ] && exit 0
[ -f "$G/data/FATAL" ] && exit 0
mkdir -p "$G/data"
if /usr/bin/flock -n "$G/data/.wrapper.lock" true 2>/dev/null; then
  cd "$G" && /usr/bin/setsid /usr/bin/nohup "$G/run.sh" >/dev/null 2>&1 < /dev/null &
fi
exit 0
