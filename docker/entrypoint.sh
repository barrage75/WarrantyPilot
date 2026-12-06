#!/bin/sh
set -eu

mkdir -p /data/anchors /data/journal-archive /data/browser/screenshots /data/backups /data/mail /data/inbox

cd /app/backend
alembic -c /app/backend/alembic.ini upgrade head

exec uvicorn app.api.main:app \
  --app-dir /app/backend \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --proxy-headers \
  --forwarded-allow-ips="${WP_FORWARDED_ALLOW_IPS:-127.0.0.1}"
