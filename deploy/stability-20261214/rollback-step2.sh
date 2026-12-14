#!/bin/bash
# stability-20261214 step 2 rollback: back to the step-1 versions (budget gate refuses only by budget; limiter caps 6/2/16, waits 20/60 s).
# Restores owner/group/mode from the manifest and verifies them. Restarts arcis-modelhub then arcis-chatq. Never touches coven.
set -u; B=/opt/coven-backups/stability-20261214/step2-prev; rc=0
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
while read -r own grp mode path; do
  install -o "$own" -g "$grp" -m "$mode" "$B/$(echo "$path" | tr / _)" "$path" && echo "restored $path" || { echo "FAILED $path"; rc=1; }
  [ "$(stat -c '%U %G %a' "$path")" = "$own $grp $mode" ] || { echo "MODE MISMATCH $path"; rc=1; }
done < "$B/manifest.txt"
systemctl daemon-reload
chk() { for i in $(seq 1 30); do [ "$(curl -s -m 3 -o /dev/null -w '%{http_code}' "$1")" = 200 ] && return 0; sleep 1; done; return 1; }
systemctl restart arcis-modelhub; sleep 3; systemctl is-active --quiet arcis-modelhub && echo "arcis-modelhub active" || { echo "modelhub NOT active"; rc=1; }
systemctl restart arcis-chatq; chk http://127.0.0.1:8150/health && echo "chatq /health 200" || { echo "chatq health FAILED"; rc=1; }
exit $rc
