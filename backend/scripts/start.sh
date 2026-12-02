#!/bin/sh
# Container entrypoint. Optionally applies migrations (advisory-locked, idempotent), then
# serves the API with a single worker process: in-memory rate limits and the sync pipeline
# semaphore assume one process per instance (plan §14.4).
set -eu

if [ "${RUN_MIGRATIONS_ON_START:-false}" = "true" ]; then
  python -m app.persistence.migrate
fi

exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --workers 1 \
  --proxy-headers \
  --forwarded-allow-ips='*' \
  --no-access-log
