# Messy Lead Intake & Triage Pipeline

This pipeline turns unstructured inbound business inquiries into structured, externally verified and deterministically routed leads. They arrive through a web form, a CSV upload or a public `POST /api/ingest` endpoint.

> **Status:** under active development. The live URLs and a verified `curl` example will be added after deployment.

## Repository layout

| Path | Contents |
|---|---|
| `backend/` | FastAPI API and queue worker (Python, modular monolith) |
| `frontend/` | React + Vite dashboard |
| `backend/migrations/` | PostgreSQL schema migrations (source of truth for the schema) |
| `.github/workflows/` | CI and the queue-worker workflow |
| `docs/` | Project blueprint, deployment log, debug log |
| `IMPLEMENTATION_PLAN.md` | Milestones, contracts and approved decisions |

## Local development

```bash
# Backend
cd backend
python -m venv .venv && . .venv/Scripts/activate   # Windows Git Bash; use .venv/bin/activate on Linux/macOS
pip install -e ".[dev]"
pytest

# Frontend
cd frontend
npm install
npm test && npm run dev
```

Copy `.env.example` to `backend/.env` and fill in values locally. Never commit real secrets.
