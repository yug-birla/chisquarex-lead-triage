# Production cutover checklist (owner-operated)

The source of truth is `backend/app/config.py` (`Settings`). Variable names are
case-insensitive. Unknown names are **ignored** silently, so a misspelled variable does
nothing. An empty value means unset: a missing GitHub secret or variable never disables a
provider and never overrides a default.

## 1. Environment contract

### Worker: GitHub Actions (`.github/workflows/queue-worker.yml`)

| Variable | Kind | Source | Notes |
|---|---|---|---|
| `DATABASE_URL` | **required secret** | secret `DATABASE_URL` | `app_runtime.<ref>` on the session pooler (`:5432`). Without it, the run is skipped with a warning. |
| `GEMINI_API_KEY_1` | secret (at least one LLM provider required) | secret `GEMINI_API_KEY_1` | First Gemini credential |
| `GROQ_API_KEY` | secret (at least one LLM provider required) | secret `GROQ_API_KEY` | Fallback provider |
| `APP_ENV=prod`, `APP_ROLE=worker`, `DB_RUNTIME_ROLE=app_runtime`, `LOG_LEVEL`, `DNS_NAMESERVERS`, `WORKER_MAX_RUNTIME_S` | non-secret | set in the workflow | |
| `GEMINI_MODEL`, `GROQ_MODEL` | optional, non-secret | repo **variables** `vars.GEMINI_MODEL` / `vars.GROQ_MODEL` | Exported only when non-empty. Otherwise the defaults `gemini-3.5-flash-lite` / `openai/gpt-oss-120b` apply. |
| `GEMINI_API_KEY_2` + `GEMINI_MULTI_PROJECT_KEYS=true` | optional, **not mapped** | n/a | PC-04: map both only after confirming the keys belong to separately entitled Google Cloud projects |

If no LLM provider is configured, the worker still runs. Every lead then falls back to
NEEDS_REVIEW (`NO_ELIGIBLE_PROVIDER`), and the worker logs a warning at startup.

The worker does **not** need `OPERATOR_SECRET`, `FRONTEND_ORIGIN` or any `GITHUB_*` dispatch
variable.

### API: Render

| Variable | Kind | Notes |
|---|---|---|
| `DATABASE_URL` | **required secret** | Same runtime URL as the worker |
| `OPERATOR_SECRET` | **required secret** (API only) | 32+ characters; reserved for platform administration (M15: grants no customer access) |
| `SUPABASE_URL` | **required config** (API only) | `https://<ref>.supabase.co`; user tokens are verified against its JWKS (M15) |
| `APP_ENV=prod` | required config | |
| `FRONTEND_ORIGINS` | required config (API only) | Comma-separated **exact** origin allowlist, e.g. `https://<eval-project>.pages.dev,https://<saas-project>.pages.dev`. Each entry must be a bare `https://host[:port]`. Wildcards, paths, queries, credentials and `http://` are rejected at startup. Preview deployments (`<hash>.<project>.pages.dev`) are **not** allowed unless listed exactly. When set, it replaces `FRONTEND_ORIGIN`. |
| `FRONTEND_ORIGIN` | legacy single-origin config (API only) | Still supported (local development, single-frontend setups). Ignored when `FRONTEND_ORIGINS` is set. |
| `PUBLIC_EVALUATION_MODE` | config (API only) | `true` for the login-free evaluation dashboard (M15.1) |
| `DB_RUNTIME_ROLE=app_runtime` | config | This is already the prod default; set it explicitly anyway |
| `GEMINI_API_KEY_1`, `GROQ_API_KEY` | secrets | Same as the worker |
| `GITHUB_DISPATCH_TOKEN` | secret (API only, for dispatch) | Fine-grained PAT, this repo only, Actions: write |
| `GITHUB_OWNER`, `GITHUB_REPO` | config (API only, for dispatch) | Dispatch is active only when token, owner and repo are all set. Prod default is on. |
| `GITHUB_WORKFLOW_FILE` | optional config | Default `queue-worker.yml` |
| `RUN_MIGRATIONS_ON_START` | must be `false` or unset | The runtime role cannot run DDL. Migrations run as owner. |
| `GEMINI_MODEL`, `GROQ_MODEL` | optional | Leave unset for the defaults |

### Frontend: two Cloudflare Pages projects, one API

Both projects use root `frontend`, build command `npm run build`, output `dist`, and `NODE_VERSION=20`. All variables are public, build-time values. Never put a secret or service-role key in them.

| Project | Build variables |
|---|---|
| ChiSquareX Evaluation (login-free) | `VITE_APP_MODE=evaluation`, `VITE_API_BASE_URL=https://<render-service>.onrender.com` |
| ChiSquareX SaaS (signed-in app at `/app`) | `VITE_APP_MODE=saas`, `VITE_API_BASE_URL=https://<render-service>.onrender.com`, `VITE_SUPABASE_URL=https://<ref>.supabase.co`, `VITE_SUPABASE_PUBLISHABLE_KEY=<publishable key>` |

On Render, set `FRONTEND_ORIGINS` to **both** production origins exactly. CORS preflight then succeeds for each origin, and any other origin gets no `Access-Control-Allow-Origin` header. That includes preview deployments, `http://` variants and look-alike hosts.

M15 multi-tenancy adds migration 0003 and Supabase Auth settings. See docs/M15_MULTI_TENANT.md §8 for the full production order.

## 2. Current GitHub secrets: review

| Secret | Status |
|---|---|
| `DATABASE_URL` | **Used.** It must hold the `app_runtime` URL (docs/SUPABASE_RUNTIME_ROLE.md), not `postgres`. |
| `GEMINI_API_KEY_1` | **Used** |
| `GROQ_API_KEY` | **Used** |
| `GEMINI_API_KEY_2` | **Unused** (not mapped, per PC-04). Delete it, or keep it only for a confirmed separate project. |
| `GROQ_API_KEY_1`, `GROQ_API_KEY_2` | **Unused.** The app never reads numbered Groq keys. Delete them. |

## 3. Order

1. Supabase owner steps 1–4 (docs/SUPABASE_RUNTIME_ROLE.md): apply migration 0002 as
   owner, create `app_runtime`, set its password, and test the runtime URL.
2. Set the GitHub secret `DATABASE_URL` to the runtime URL. Optionally remove the unused
   secrets listed above.
3. Set the Render variables from §1.
4. Deploy the API. Check that `/api/ready` returns 200 with
   `db_role.actual = app_runtime` and `llm_configured = true`.
5. Run the worker workflow manually. The log must show `gemini model: default; groq model:
   default` (or your overrides) and `worker database identity ... app_runtime ... ok`, and
   the run must not exit with code 3.
6. Submit one smoke lead and record the results in docs/DEPLOYMENT_LOG.md.
