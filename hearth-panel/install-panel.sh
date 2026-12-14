#!/bin/bash
# STAGED, NOT RUN. Deploys the read-only Hearth engine panel into the coven console.
# The panel's data route lives in coven-bot.py, so this REQUIRES restarting coven-bot (coven itself is never touched).
# Run only with explicit approval:   sudo ./install-panel.sh --i-approve-coven-bot-restart
set -euo pipefail
FLAG="$1"
[ "$FLAG" = "--i-approve-coven-bot-restart" ] || { echo "refusing: this restarts coven-bot. Re-run with --i-approve-coven-bot-restart"; exit 2; }
S="$(cd "$(dirname "$0")" && pwd)"; C=/opt/coven
B=/opt/coven-backups/hearth-panel-$(date +%Y%m%d%H%M%S)
mkdir -p "$B/orig"; chmod 700 "$B"
for f in www/app.js www/index.html bin/coven-bot.py; do mkdir -p "$B/orig/$(dirname $f)"; cp -p "$C/$f" "$B/orig/$f"; done
(cd "$B/orig" && sha256sum www/app.js www/index.html bin/coven-bot.py > "$B/orig.sha256")
cat > "$B/rollback-panel.sh" <<EOF
#!/bin/bash
# restores the coven console files saved before the Hearth panel was installed; restarts ONLY coven-bot
set -u
for f in www/app.js www/index.html bin/coven-bot.py; do cp -p "$B/orig/\$f" "$C/\$f"; done
rm -f $C/bin/bot_hearth_engine.py $C/www/hearth-engine.js $C/www/hearth-engine.css $C/bin/__pycache__/bot_hearth_engine*.pyc
systemctl restart coven-bot
sleep 3; (cd "$B/orig" && sha256sum -c "$B/orig.sha256" --quiet) && systemctl is-active --quiet coven-bot && echo PANEL_ROLLBACK_OK || echo PANEL_ROLLBACK_CHECK_FAILED
EOF
chmod 750 "$B/rollback-panel.sh"
install -m 0644 -o root -g root "$S/bot_hearth_engine.py" "$C/bin/bot_hearth_engine.py"
install -m 0644 -o root -g root "$S/hearth-engine.js" "$S/hearth-engine.css" "$C/www/"
python3 "$S/patch_coven.py" "$C"
systemctl restart coven-bot
ok=0; for i in $(seq 1 30); do systemctl is-active --quiet coven-bot && journalctl -u coven-bot --since "-40s" --no-pager | grep -q 'bot_hearth_engine: installed' && { ok=1; break; }; sleep 1; done
[ $ok = 1 ] || { echo "panel route did not load -> rolling back"; "$B/rollback-panel.sh"; exit 1; }
echo "PANEL_OK  rollback: sudo $B/rollback-panel.sh"

