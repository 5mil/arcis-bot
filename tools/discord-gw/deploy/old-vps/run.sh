#!/bin/sh
# arcis-discord-gw wrapper (t389u): keeps exactly one gateway running from ~/arcis-gw, restarting it 5 s after
# any exit. Exit code 4 (fatal: bad token / intents) stops the loop; data/FATAL says why.
G=$HOME/arcis-gw
exec 9>"$G/data/.wrapper.lock"
/usr/bin/flock -n 9 || exit 0
[ -f "$G/gw.env" ] && . "$G/gw.env"
export GW_DIR="$G/data" GW_TOKEN_FILE="$G/secrets/token" GW_KEY_FILE="$G/secrets/gw.key"
export GW_BRAIN_HOST="${GW_BRAIN_HOST:-127.0.0.1}" GW_BRAIN_PORT="${GW_BRAIN_PORT:-18152}"
export GW_HOLD_MS="${GW_HOLD_MS:-8000}" GW_MAX_WAIT_S="${GW_MAX_WAIT_S:-900}"
while :; do
  [ -f "$G/data/FATAL" ] && exit 0
  L="$G/data/gw.log"
  if [ -f "$L" ] && [ "$(stat -c %s "$L")" -gt 20000000 ]; then mv -f "$L" "$L.1"; fi
  "$G/bin/arcis-discord-gw" >> "$L" 2>&1 9>&-
  rc=$?
  echo "$(date -u +%FT%TZ) gateway exited rc=$rc" >> "$L"
  [ "$rc" = 4 ] && exit 0
  sleep 5
done
