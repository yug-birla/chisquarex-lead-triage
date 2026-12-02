# Deployment log

Records deployment-gate checks and deployment results **only after they are actually observed**. It never contains secrets.

## Deployment gates (IMPLEMENTATION_PLAN.md §14.2)

| Gate | Check | Status | Observed on | Notes |
|---|---|---|---|---|
| DG-1 | Render Free signup and Docker web service with no payment method | OPEN | – | Stop and report on any payment prompt |
| DG-2 | Supabase Free, spend cap on, session pooler reachable over IPv4 | OPEN | – | – |
| DG-3 | Cloudflare Pages static deploy, no Functions or paid plan | OPEN | – | – |
| DG-4 | Public GitHub repo, free standard runners, PAT with Actions:write only | OPEN | – | No push until the owner authorizes it |
| DG-5 | Gemini key (one per project) and Groq key; model IDs and limits recorded | OPEN | – | – |

## Verified model IDs and limits

_Not yet verified._

## Deployments

_None yet._
