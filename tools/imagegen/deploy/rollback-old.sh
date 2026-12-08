#!/bin/sh
# t391u rollback (old VPS): put back the pre-image gateway binary and restart it via stop.sh/start.sh.
# Optional --delete-command also removes the global /imagine slash command from Discord (token read from the
# mode-600 file into a mode-600 header file; never printed or put on a command line).
set -u
G=$HOME/arcis-gw
B=$HOME/backups/imagegen-20261208
[ -f "$B/arcis-discord-gw.pre-imagegen" ] || { echo "backup binary missing"; exit 1; }
"$G/stop.sh"
cp -a "$B/arcis-discord-gw.pre-imagegen" "$G/bin/arcis-discord-gw"
rm -f "$G/data/cmds.ver"
[ -d "$G/data/imgqueue" ] && ls "$G/data/imgqueue" | grep -q . && echo "note: queued image requests left in $G/data/imgqueue"
"$G/start.sh"
if [ "${1:-}" = "--delete-command" ]; then
  H=$(mktemp); chmod 600 "$H"
  printf 'Authorization: Bot %s\n' "$(cat "$G/secrets/token")" > "$H"
  APP=1574843310592491560
  ID=$(curl -s -H @"$H" "https://discord.com/api/v10/applications/$APP/commands" | python3 -c 'import json,sys;print(next((c["id"] for c in json.load(sys.stdin) if c.get("name")=="imagine"),""))')
  [ -n "$ID" ] && curl -s -o /dev/null -w "delete /imagine -> %{http_code}\n" -X DELETE -H @"$H" "https://discord.com/api/v10/applications/$APP/commands/$ID"
  rm -f "$H"
fi
echo "rolled back gateway binary"
