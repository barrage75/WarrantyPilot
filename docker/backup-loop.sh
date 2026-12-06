#!/bin/sh
set -eu

INTERVAL_SECONDS="${WP_BACKUP_INTERVAL_SECONDS:-86400}"
RETENTION="${WP_BACKUP_RETENTION:-14}"
BACKUP_DIR="${WP_BACKUP_DIR:-/data/backups}"
BROWSER_DIR="${WP_BROWSER_RUNTIME_DIR:-/data/browser}"

mkdir -p "$BACKUP_DIR"

while true; do
  if [ -f /data/warrantypilot.db ]; then
    python -m app.core.backup create \
      --output-dir "$BACKUP_DIR" \
      --retention "$RETENTION" \
      --browser-dir "$BROWSER_DIR" || echo "Backup run failed" >&2
  fi
  sleep "$INTERVAL_SECONDS"
done
