#!/bin/bash
# stability-20261214 rollback: restores originals WITH their original owner/group/mode, removes new files,
# daemon-reload, restarts only arcis-modelhub, arcis-chatq, arcis-openai-gateway (one at a time). Never touches coven.
set -u
B=/opt/coven-backups/stability-20261214
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
rc=0
while read -r own grp mode path; do
  [ -n "$path" ] || continue
  src="$B/orig/$(echo "$path" | tr / _)"
  install -o "$own" -g "$grp" -m "$mode" "$src" "$path" && echo "restored $path ($own:$grp $mode)" || { echo "FAILED $path"; rc=1; }
  got=$(stat -c '%U %G %a' "$path"); [ "$got" = "$own $grp $mode" ] || { echo "MODE MISMATCH $path: $got"; rc=1; }
done < "$B/manifest.txt"
for f in /opt/arcis-modelhub/modelhub_budget.py /opt/arcis-chatq/chatq_limit.py /etc/systemd/system/llama@.service.d/zz-budget-gate.conf /var/lib/arcis-modelhub/budget.json /var/lib/arcis-modelhub/rss-peaks.json; do
  [ -e "$f" ] && rm -f "$f" && echo "removed $f"
done
rm -rf /opt/arcis-modelhub/__pycache__/modelhub_budget* /opt/arcis-chatq/__pycache__/chatq_limit* 2>/dev/null
systemctl daemon-reload
chk() { for i in $(seq 1 30); do [ "$(curl -s -m 3 -o /dev/null -w '%{http_code}' "$1")" = 200 ] && return 0; sleep 1; done; return 1; }
systemctl restart arcis-modelhub; sleep 3; systemctl is-active --quiet arcis-modelhub && echo "arcis-modelhub active" || { echo "arcis-modelhub NOT active"; rc=1; }
systemctl restart arcis-chatq; chk http://127.0.0.1:8150/health && echo "arcis-chatq /health 200" || { echo "arcis-chatq health FAILED"; rc=1; }
systemctl restart arcis-openai-gateway; chk http://127.0.0.1:8140/health && echo "arcis-openai-gateway /health 200" || { echo "gateway health FAILED"; rc=1; }
exit $rc
