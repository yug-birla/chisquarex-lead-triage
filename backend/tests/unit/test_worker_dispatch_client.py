"""GitHubDispatchClient against a local HTTP server, plus static checks of queue-worker.yml.

The local server stands in for api.github.com so the request shape and status handling are
exercised over real HTTP; this is not a real GitHub Actions dispatch.
"""

from pathlib import Path

import pytest
import yaml
from aiohttp import web

from app.config import Settings
from app.jobs.dispatch import DISPATCH_REASONS, DispatchError, GitHubDispatchClient
from app.jobs.worker import WorkerConfig

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "queue-worker.yml"
TOKEN = "github_pat_TEST_ONLY_not_a_real_token"


@pytest.fixture
async def github():
    received: list[dict] = []
    state = {"status": 204}

    async def dispatches(request: web.Request) -> web.Response:
        received.append({
            "path": request.path, "headers": dict(request.headers), "body": await request.json(),
        })  # fmt: skip
        return web.Response(status=state["status"])

    app = web.Application()
    app.router.add_post("/repos/{owner}/{repo}/actions/workflows/{wf}/dispatches", dispatches)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", received, state
    await runner.cleanup()


def client(base: str) -> GitHubDispatchClient:
    return GitHubDispatchClient(TOKEN, "acme", "lead-triage", "queue-worker.yml", api_base=base)


async def test_dispatch_sends_only_ref_and_reason(github):
    base, received, _ = github
    await client(base).dispatch("lead_retry")
    (call,) = received
    assert call["path"] == "/repos/acme/lead-triage/actions/workflows/queue-worker.yml/dispatches"
    assert call["body"] == {"ref": "main", "inputs": {"reason": "lead_retry"}}
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert call["headers"]["X-GitHub-Api-Version"] == "2022-11-28"


@pytest.mark.parametrize("status", [401, 403, 404, 422, 500])
async def test_non_204_is_a_dispatch_error(github, status):
    base, _, state = github
    state["status"] = status
    with pytest.raises(DispatchError) as info:
        await client(base).dispatch("lead_retry")
    assert info.value.status == status
    assert TOKEN not in str(info.value)


async def test_unreachable_github_is_a_dispatch_error():
    with pytest.raises(DispatchError, match="GITHUB_UNREACHABLE"):
        await GitHubDispatchClient(
            TOKEN, "o", "r", "w.yml", api_base="http://127.0.0.1:9", timeout_s=2
        ).dispatch("lead_retry")


# ------------------------------------------------------------------------------ workflow


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_workflow_triggers(workflow):
    triggers = workflow[True]  # YAML 1.1 parses the bare key `on` as boolean True
    assert set(triggers) == {"workflow_dispatch", "schedule"}
    assert triggers["schedule"] == [{"cron": "*/5 * * * *"}]
    reason = triggers["workflow_dispatch"]["inputs"]["reason"]
    assert reason["type"] == "choice"
    assert set(reason["options"]) == DISPATCH_REASONS
    assert "pull_request" not in triggers and "push" not in triggers


def test_workflow_limits_and_permissions(workflow):
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {"group": "queue-worker", "cancel-in-progress": False}
    (job,) = workflow["jobs"].values()
    assert job["timeout-minutes"] == 15
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["env"]["APP_ROLE"] == "worker" and job["env"]["APP_ENV"] == "prod"
    assert job["env"]["WORKER_MAX_RUNTIME_S"] == "600"
    run_steps = [s["run"] for s in job["steps"] if "run" in s]
    assert any("python -m app.jobs.worker --max-runtime" in r for r in run_steps)


def test_workflow_secrets_come_only_from_github_secrets(workflow):
    (job,) = workflow["jobs"].values()
    # M14.1: the names Settings actually reads (GEMINI_API_KEYS is not a configured secret and
    # an empty value would have shadowed GEMINI_API_KEY_1).
    for name in ("DATABASE_URL", "GEMINI_API_KEY_1", "GROQ_API_KEY"):
        assert job["env"][name] == f"${{{{ secrets.{name} }}}}"
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "GITHUB_DISPATCH_TOKEN" not in text  # the worker never needs the dispatch token


def test_worker_budget_fits_the_workflow_timeout():
    config = WorkerConfig.from_settings(Settings(_env_file=None))
    assert config.max_runtime_s == 600
    assert config.max_runtime_s < 15 * 60 - 120  # leaves time for checkout and install
    assert {lane.name: lane.concurrency for lane in config.lanes} == {"lead": 4, "webhook": 3}


def test_worker_role_does_not_require_api_only_production_settings():
    settings = Settings(
        _env_file=None, app_env="prod", app_role="worker",
        database_url="postgresql://u.ref:p@aws-0-ap-south-1.pooler.supabase.com:5432/postgres",
    )  # fmt: skip
    assert settings.app_role == "worker"
    with pytest.raises(ValueError, match="operator_secret"):
        Settings(
            _env_file=None, app_env="prod",
            database_url="postgresql://u.ref:p@aws-0-ap-south-1.pooler.supabase.com:5432/postgres",
        )  # fmt: skip
    with pytest.raises(ValueError, match="IPv6-only"):
        Settings(
            _env_file=None, app_env="prod", app_role="worker",
            database_url="postgresql://postgres:p@db.abcdefgh.supabase.co:5432/postgres",
        )  # fmt: skip
