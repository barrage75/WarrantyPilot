# syntax=docker/dockerfile:1

FROM node:22-slim AS frontend-builder
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PATH="/app/backend/.venv/bin:$PATH" \
    PYTHONPATH="/app/backend" \
    WP_MODE=production \
    WP_ENV=production \
    WP_DATABASE_URL=sqlite:////data/warrantypilot.db \
    WP_ANCHOR_FILE=/data/anchors/anchors.jsonl \
    WP_JOURNAL_ARCHIVE_DIR=/data/journal-archive \
    WP_MAILDIR_PATH=/data/mail \
    WP_INTAKE_MAILDIR=/data/inbox \
    WP_INTAKE_DOCUMENTS=/data/documents \
    WP_EMAIL_SENT_LEDGER_PATH=/data/email_sent.jsonl \
    WP_FOLLOWUP_OUTBOX_PATH=/data/followup.sqlite3 \
    WP_BROWSER_RUNTIME_DIR=/data/browser \
    WP_FRONTEND_DIST_DIR=/app/frontend/dist \
    WP_COOKIE_SECURE=true \
    PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tesseract-ocr \
    tesseract-ocr-fra \
    tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /uvx /usr/local/bin/

WORKDIR /app/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

RUN /app/backend/.venv/bin/playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

COPY backend/ /app/backend/
COPY config/ /app/config/
COPY --from=frontend-builder /frontend/dist /app/frontend/dist
COPY docker/entrypoint.sh docker/backup-loop.sh /app/docker/

RUN chmod +x /app/docker/entrypoint.sh /app/docker/backup-loop.sh \
    && groupadd --gid 10001 warrantypilot \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin warrantypilot \
    && mkdir -p /data/anchors /data/journal-archive /data/browser/screenshots /data/backups /data/mail /data/inbox /data/documents \
    && chown -R warrantypilot:warrantypilot /app /data

WORKDIR /app
USER warrantypilot

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; port = os.environ.get('PORT', '8000'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=4).read()"]

ENTRYPOINT ["/app/docker/entrypoint.sh"]
