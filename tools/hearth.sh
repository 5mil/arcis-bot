#!/usr/bin/env bash
# Encrypted, user-carried hearth export/import (ITEM-5 / U11). No cloud sync.
#   hearth.sh export <out.arcis-hearth> <passfile>   [HEARTH=/var/lib/arcis]
#   hearth.sh import <in.arcis-hearth>  <passfile> <dest-dir>
# AES-256-CBC + PBKDF2 (200k iters) via openssl; passfile is read, never printed.
# Import always unpacks into an empty dest dir; it never overwrites a live hearth.
set -euo pipefail
cmd=${1:-}; HEARTH=${HEARTH:-/var/lib/arcis}
enc() { openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass "file:$1"; }
dec() { openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass "file:$1"; }
case "$cmd" in
  export)
    out=$2; pass=$3
    tar -C "$HEARTH" --exclude='*.tmp' -czf - . | enc "$pass" > "$out"
    echo "exported $(du -h "$out" | cut -f1) to $out" ;;
  import)
    in=$2; pass=$3; dest=$4
    mkdir -p "$dest"
    if [ -n "$(ls -A "$dest")" ]; then echo "refusing: $dest is not empty" >&2; exit 2; fi
    dec "$pass" < "$in" | tar -C "$dest" -xzf - --no-same-owner
    echo "imported into $dest (stop arcis-bot, swap dirs, start arcis-bot to go live)" ;;
  *) echo "usage: $0 export <out> <passfile> | import <in> <passfile> <dest>" >&2; exit 1 ;;
esac
