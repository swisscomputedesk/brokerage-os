#!/usr/bin/env bash
# Nightly backup of the Counter and the registry (plus your own desk if it runs here). Cron: 15 3 * * * ~/brokerage-os/deploy/backup.sh
set -euo pipefail
DATA="${BOS_DATA:-$HOME/brokerage-os-data}"
OUT="${BOS_BACKUP_DIR:-$HOME/brokerage-os-backups}"
mkdir -p "$OUT"
tar --exclude='*/backups/*' -czf "$OUT/bos-$(date +%Y%m%d-%H%M).tgz" -C "$(dirname "$DATA")" "$(basename "$DATA")"
ls -1t "$OUT"/bos-*.tgz | tail -n +31 | xargs -r rm --
