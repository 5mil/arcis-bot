#!/bin/bash
# t390u install (sudo, main VPS). Backs up first; additive. Restarts arcis-tools and arcis-chatq only.
set -euo pipefail
BK=/opt/coven-backups/url-fetch-20261208
SRC=/home/goji/urlfetch
mkdir -p $BK/files/opt/arcis-tools $BK/files/opt/arcis-chatq; chmod 700 $BK
for f in /opt/arcis-tools/arcis_tools.py /opt/arcis-chatq/arcis_chatq.py; do
  [ -e $BK/files$f ] || cp -a $f $BK/files$f
done
ls -la /opt/arcis-tools > $BK/arcis-tools.ls.before
# stage + syntax-check before touching live files
cp $SRC/web_prefetch.py /tmp/wp.py && python3 -m py_compile /tmp/wp.py
python3 $SRC/patch_tools.py /opt/arcis-tools/arcis_tools.py
python3 $SRC/patch_chatq2.py /opt/arcis-chatq/arcis_chatq.py
for f in /opt/arcis-tools/arcis_tools.py /opt/arcis-chatq/arcis_chatq.py; do
  if [ -f $f.new ]; then python3 -m py_compile $f.new; chown --reference=$f $f.new; chmod --reference=$f $f.new; mv $f.new $f; fi
done
install -o "$(stat -c %U /opt/arcis-tools/arcis_tools.py)" -g "$(stat -c %G /opt/arcis-tools/arcis_tools.py)" -m "$(stat -c %a /opt/arcis-tools/arcis_tools.py)" $SRC/web_prefetch.py /opt/arcis-tools/web_prefetch.py
rm -rf /opt/arcis-tools/__pycache__ /opt/arcis-chatq/__pycache__ 2>/dev/null || true
systemctl restart arcis-tools arcis-chatq
sleep 3
systemctl is-active arcis-tools arcis-chatq
echo INSTALL-OK
