# Deployment log

Records deployment-gate checks and deployment results **only after they are actually observed**. It never contains secrets.

## Deployment gates (IMPLEMENTATION_PLAN.md §14.2)

| Gate | Check | Status | Observed on | Notes |
|---|---|---|---|---|
| DG-1 | Render Free signup and Docker web service with no payment method | OPEN (owner action) | – | Requires the owner's own Render account sign-in; cannot be performed by the assistant. Stop and report on any payment prompt. |
| DG-2 | Supabase Free, spend cap on, session pooler reachable over IPv4 | OPEN | – | – |
| DG-3 | Cloudflare Pages static deploy, no Functions or paid plan | OPEN | – | – |
| DG-4 | Public GitHub repo, free standard runners, PAT with Actions:write only | PARTIAL | 2026-12-02 | Repo `yug-birla/chisquarex-lead-triage` is public (unauthenticated API GET returns 200). CI runs on GitHub-hosted runners (run 46912193263 green). The dispatch PAT is not created yet. |
| DG-5 | Gemini key (one per project) and Groq key; model IDs and limits recorded | OPEN | – | – |

## Verified model IDs and limits

_Not yet verified._

## Local verification (not deployment)

- 2026-12-02: API Docker image (`backend/Dockerfile`) run locally with `APP_ENV=prod` against local PostgreSQL 16. `/api/health` returned 200, and `/api/ready` returned 200 after `RUN_MIGRATIONS_ON_START`. Memory about 45 MiB; uid 10001.
- 2026-12-02: Live enrichment tests passed from the development machine (real DNS/HTTP).

## Deployments

_None yet._
