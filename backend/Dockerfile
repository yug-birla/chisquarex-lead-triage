# API image for Render Free (AD-19 as amended by PC-01). Build context: backend/
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_ENV=prod \
    PORT=8000 \
    MIGRATIONS_DIR=/srv/backend/migrations

WORKDIR /srv/backend

# Dependencies first for layer caching.
COPY pyproject.toml ./
COPY app/__init__.py app/__init__.py
RUN pip install . && pip uninstall -y lead-triage-backend

COPY app ./app
COPY migrations ./migrations
COPY scripts/start.sh ./scripts/start.sh

RUN useradd --system --uid 10001 --no-create-home appuser && chmod +x scripts/start.sh
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/health',timeout=4)"

CMD ["./scripts/start.sh"]
