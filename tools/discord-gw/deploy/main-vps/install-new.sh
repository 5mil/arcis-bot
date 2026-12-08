#!/bin/bash
# t389u install on the main VPS (run with sudo). Backs up first; additive drop-ins only.
set -euo pipefail
BK=/opt/coven-backups/discord-247-20261208
SRC=/home/goji/discord-247/new
mkdir -p $BK/files $BK/state
chmod 700 $BK
# ---------------- backups
for f in /opt/arcis-chatq/arcis_chatq.py /etc/llama/qwen3-coder-30b-a3b.env /etc/llama/gpt-oss-20b.env \
         /etc/ssh/sshd_config.d/60-arcistunnel.conf /home/arcistunnel/.ssh/authorized_keys; do
  [ -e $BK/files$f ] || { mkdir -p $BK/files$(dirname $f); cp -a $f $BK/files$f; }
done
systemctl is-enabled arcis-discord-bridge > $BK/state/bridge.enabled 2>&1 || true
systemctl is-active arcis-discord-bridge > $BK/state/bridge.active 2>&1 || true
ls /etc/systemd/system/*.d/zz-discord247-*.conf > $BK/state/dropins-before.txt 2>/dev/null || true
for u in llama@qwen3-4b-instruct llama@qwen3-embedding-0.6b llama@qwen3-reranker-0.6b llama@bge-m3 llama@bge-reranker-v2-m3 arcis-chatq arcis-bot coven-bot arcis-engine arcis-kb; do
  systemctl show -p MainPID,CPUWeight,AllowedCPUs,OOMScoreAdjust $u > $BK/state/$u.show 2>/dev/null || true
done
cat /proc/$(systemctl show -p MainPID --value arcis-engine)/oom_score_adj > $BK/state/engine.oom 2>/dev/null || true
cat /proc/$(systemctl show -p MainPID --value arcis-kb)/oom_score_adj > $BK/state/kb.oom 2>/dev/null || true

# ---------------- brain API
install -o arcis-bridge -g arcis-apps -m 0640 $SRC/brain_api.py /opt/arcis/discord-bridge/brain_api.py
if [ ! -s /opt/coven/secrets/discord-bridge/gw.key ]; then
  umask 077; head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > /opt/coven/secrets/discord-bridge/gw.key
  chown root:root /opt/coven/secrets/discord-bridge/gw.key; chmod 600 /opt/coven/secrets/discord-bridge/gw.key
fi
install -o root -g root -m 0644 $SRC/arcis-discord-brain.service /etc/systemd/system/arcis-discord-brain.service

# ---------------- arcistunnel may also forward to the brain API (127.0.0.1:8152)
grep -q '127.0.0.1:8152' /etc/ssh/sshd_config.d/60-arcistunnel.conf || \
  sed -i 's|^\(\s*PermitOpen .*127.0.0.1:8070\)$|\1 127.0.0.1:8152|' /etc/ssh/sshd_config.d/60-arcistunnel.conf
grep -q '127.0.0.1:8152' /home/arcistunnel/.ssh/authorized_keys || \
  sed -i 's|permitopen="127.0.0.1:8070",|permitopen="127.0.0.1:8070",permitopen="127.0.0.1:8152",|' /home/arcistunnel/.ssh/authorized_keys
sshd -t
systemctl reload ssh

# ---------------- CPU lanes: core 3 (CPUs 3,7) is reserved for chat; heavy work on CPUs 0-2,4-6
HEAVY='# t389u chat lane: heavy/background work stays off physical core 3 (CPUs 3,7) and yields (SCHED_IDLE class) to chat.
[Service]
AllowedCPUs=0-2 4-6
CPUWeight=idle
IOWeight=20
OOMScoreAdjust=300'
SOFT='# t389u chat lane: off the reserved core 3 (CPUs 3,7); weight unchanged (interactive-ish service).
[Service]
AllowedCPUs=0-2 4-6
OOMScoreAdjust=200'
CHAT='# t389u chat lane: chat path. May use every CPU (incl. the reserved core 3) and is protected from the OOM killer first.
[Service]
OOMScoreAdjust=-500
MemoryLow=64M'
put() { mkdir -p /etc/systemd/system/$1.d; printf '%s\n' "$2" > /etc/systemd/system/$1.d/zz-discord247-lane.conf; }
# any llama@ model defaults to the heavy lane (model-manager pulls, coder, ...)
put llama@.service "$HEAVY"
# chat models override it
put llama@qwen3-4b-instruct.service '# t389u chat lane: the always-warm small chat model. Threads on CPUs 0-3 (one per physical core, incl. the
# reserved core 3); heavy jobs on 0-2 are SCHED_IDLE so they never stall it.
[Service]
AllowedCPUs=0-7
CPUWeight=400
OOMScoreAdjust=-800
MemoryLow=4G'
for i in qwen3-embedding-0.6b qwen3-reranker-0.6b bge-m3 bge-reranker-v2-m3; do
  put llama@$i.service '# t389u chat lane: recall embed/rerank used by chat. Any CPU, normal class, same low weight as before.
[Service]
AllowedCPUs=0-7
CPUWeight=40
OOMScoreAdjust=-300'
done
put llama@gpt-oss-20b.service '# t389u: the big model answers heavy chat questions (two-step replies). HT siblings of cores 0-2 only
# (CPUs 4-6; CPU 7 belongs to the reserved core 3). THREADS 4 -> 3 in /etc/llama/gpt-oss-20b.env to match.
[Service]
AllowedCPUs=4-6
CPUAffinity=
CPUAffinity=4 5 6
CPUWeight=200
OOMScoreAdjust=0'
for u in coven-improve coven-improve-coder coven-improve-coder-retry coven-improve-janitor coven-pull \
         arcis-eval arcis-mirror arcis-backup arcis-hearth-snapshot arcis-dgb; do put $u.service "$HEAVY"; done
for u in coven-research arcis-desk-aux arcis-modelhub arcis-tools; do put $u.service "$SOFT"; done
for u in arcis-chatq arcis-bot coven-bot arcis-engine arcis-kb arcis-discord-brain; do put $u.service "$CHAT"; done

# ---------------- thread counts to match the lanes (take effect on the next start of those models)
grep -q '^# t389u' /etc/llama/qwen3-coder-30b-a3b.env || {
  sed -i 's/^THREADS=8$/THREADS=6/' /etc/llama/qwen3-coder-30b-a3b.env
  echo '# t389u 2026-12-08: THREADS 8 -> 6 (coder runs on CPUs 0-2,4-6; core 3 / CPUs 3,7 is the reserved chat lane)' >> /etc/llama/qwen3-coder-30b-a3b.env; }
grep -q '^# t389u' /etc/llama/gpt-oss-20b.env || {
  sed -i -e 's/^THREADS=4$/THREADS=3/' -e 's/ -tb 4 / -tb 3 /' /etc/llama/gpt-oss-20b.env
  echo '# t389u 2026-12-08: THREADS/-tb 4 -> 3 (CPUs 4-6; CPU 7 is the reserved chat core sibling)' >> /etc/llama/gpt-oss-20b.env; }

# ---------------- chatq: Arcis Bot/Discord exempt from the improve yield; small model always warm
python3 $SRC/patch_chatq.py /opt/arcis-chatq/arcis_chatq.py
if [ -f /opt/arcis-chatq/arcis_chatq.py.new ]; then
  python3 -m py_compile /opt/arcis-chatq/arcis_chatq.py.new
  chown --reference=/opt/arcis-chatq/arcis_chatq.py /opt/arcis-chatq/arcis_chatq.py.new
  chmod --reference=/opt/arcis-chatq/arcis_chatq.py /opt/arcis-chatq/arcis_chatq.py.new
  mv /opt/arcis-chatq/arcis_chatq.py.new /opt/arcis-chatq/arcis_chatq.py
fi
rm -rf /opt/arcis-chatq/__pycache__/arcis_chatq.*.pyc.new 2>/dev/null || true

systemctl daemon-reload
# OOM priority for running chat processes we do not restart (engine, kb, embed/rerank, qwen3-4b)
for u in arcis-engine arcis-kb; do p=$(systemctl show -p MainPID --value $u); [ "$p" != 0 ] && choom -p $p -n -500 >/dev/null; done
for i in qwen3-embedding-0.6b qwen3-reranker-0.6b bge-m3 bge-reranker-v2-m3; do p=$(systemctl show -p MainPID --value llama@$i); [ "$p" != 0 ] && choom -p $p -n -300 >/dev/null; done
p=$(systemctl show -p MainPID --value llama@qwen3-4b-instruct); [ "$p" != 0 ] && choom -p $p -n -800 >/dev/null
systemctl enable --now arcis-discord-brain
systemctl restart arcis-chatq arcis-bot coven-bot
echo INSTALL-OK
