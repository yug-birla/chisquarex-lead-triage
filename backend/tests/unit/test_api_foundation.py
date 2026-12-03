import time

import pytest
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app import __version__
from app.api.errors import ApiError
from app.config import Settings
from app.main import create_app

FRONTEND = "https://leads.example.pages.dev"


class Body(BaseModel):
    name: str


def build_client(**settings_overrides) -> TestClient:
    settings = Settings(_env_file=None, frontend_origin=FRONTEND, **settings_overrides)
    app = create_app(settings)
    router = APIRouter()

    @router.post("/_test/echo")
    async def echo(body: Body) -> dict[str, str]:
        return {"name": body.name}

    @router.post("/_test/raw")
    async def raw(request: Request) -> dict[str, int]:
        return {"bytes": len(await request.body())}

    @router.get("/_test/api-error")
    async def api_error() -> None:
        raise ApiError("REVIEW_CONFLICT", "Already reviewed.", 409, details={"lead_id": "x"})

    @router.get("/_test/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    app.include_router(router)
    return TestClient(app)


@pytest.fixture
def client():
    with build_client() as c:
        yield c


# ---------------------------------------------------------------- health / ready


def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_ready_without_database_is_503_with_checks(client):
    response = client.get("/api/ready")
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "SERVICE_UNAVAILABLE"
    assert error["details"]["db"] == "not_configured"


def test_ready_reports_unreachable_database_quickly():
    unreachable = "postgresql://postgres:pw@127.0.0.1:1/none"
    with build_client(database_url=unreachable, ready_timeout_s=1.0) as c:
        started = time.monotonic()
        response = c.get("/api/ready")
        assert time.monotonic() - started < 5
        # Liveness is independent of the database (cold start / paused Supabase).
        assert c.get("/api/health").status_code == 200
    assert response.status_code == 503
    assert response.json()["error"]["details"]["db"] == "unreachable"


# ---------------------------------------------------------------- request IDs


def test_request_id_is_generated(client):
    rid = client.get("/api/health").headers["x-request-id"]
    assert rid.startswith("req_") and len(rid) == 36


def test_valid_incoming_request_id_is_echoed(client):
    response = client.get("/api/health", headers={"X-Request-ID": "trace-12345678"})
    assert response.headers["x-request-id"] == "trace-12345678"


@pytest.mark.parametrize("bad", ["short", "has spaces in it", "x" * 65, "<script>alert</script>"])
def test_malformed_incoming_request_id_is_replaced(client, bad):
    rid = client.get("/api/health", headers={"X-Request-ID": bad}).headers["x-request-id"]
    assert rid != bad and rid.startswith("req_")


def test_error_body_carries_same_request_id_as_header(client):
    response = client.get("/api/does-not-exist")
    assert response.json()["error"]["request_id"] == response.headers["x-request-id"]


# ---------------------------------------------------------------- error envelope


def test_unknown_route_is_404_envelope(client):
    response = client.get("/nope")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_unknown_api_route_requires_auth_first(client):
    """Deny by default: an unauthenticated caller cannot even probe which /api routes exist."""
    response = client.get("/api/nope")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_REQUIRED"


def test_wrong_method_is_405_envelope(client):
    response = client.delete("/api/health")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_validation_error_is_400_not_422(client):
    response = client.post("/_test/echo", json={"name": 5})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"][0]["loc"] == ["body", "name"]


def test_malformed_json_is_400(client):
    response = client.post(
        "/_test/echo", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400


def test_api_error_envelope(client):
    response = client.get("/_test/api-error")
    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "REVIEW_CONFLICT",
        "message": "Already reviewed.",
        "details": {"lead_id": "x"},
        "request_id": response.headers["x-request-id"],
    }


def test_unhandled_exception_is_generic_500_without_internals(client):
    response = client.get("/_test/boom")
    assert response.status_code == 500
    body = response.text
    assert "secret internal detail" not in body
    assert "Traceback" not in body
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert response.headers["x-request-id"]


# ---------------------------------------------------------------- body size limit


def test_body_within_limit_is_accepted(client):
    assert client.post("/_test/raw", content=b"a" * 64 * 1024).status_code == 200


def test_declared_oversized_body_is_413(client):
    response = client.post("/_test/raw", content=b"a" * (64 * 1024 + 1))
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_streamed_oversized_body_without_content_length_is_413(client):
    def chunks():
        for _ in range(20):
            yield b"a" * 8192

    response = client.post("/_test/raw", content=chunks())
    assert response.status_code == 413


def test_upload_route_gets_larger_limit():
    with build_client() as c:
        response = c.post("/api/batches", content=b"a" * (512 * 1024))
    # Not 413 (route itself arrives in M10, so 404/405 here is expected).
    assert response.status_code != 413


# ---------------------------------------------------------------- CORS


def test_cors_preflight_allows_frontend_origin(client):
    response = client.options(
        "/api/health",
        headers={
            "Origin": FRONTEND,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type, X-Operator-Secret",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == FRONTEND
    assert "access-control-allow-credentials" not in response.headers


def test_cors_exposes_request_id_on_simple_request(client):
    response = client.get("/api/health", headers={"Origin": FRONTEND})
    assert response.headers["access-control-allow-origin"] == FRONTEND
    assert "X-Request-ID" in response.headers["access-control-expose-headers"]


def test_cors_rejects_unknown_origin(client):
    response = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


def test_api_works_without_origin_for_curl_clients(client):
    assert client.get("/api/health").status_code == 200


# ---------------------------------------------------------------- two production origins

EVAL_ORIGIN = "https://chisquarex-eval.pages.dev"
SAAS_ORIGIN = "https://chisquarex-app.pages.dev"


@pytest.fixture
def prod_client():
    settings = Settings(
        _env_file=None,
        app_env="prod",
        frontend_origins=f"{EVAL_ORIGIN},{SAAS_ORIGIN}",
        database_url="postgresql://app_runtime.ref:pw@aws-0-x.pooler.supabase.com:5432/postgres",
        operator_secret="s" * 32,
        supabase_url="https://ref.supabase.co",
    )
    with TestClient(create_app(settings)) as c:
        yield c


def _preflight(client, origin):
    return client.options(
        "/api/ingest",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type, Authorization, X-Workspace-Id",
        },
    )


@pytest.mark.parametrize("origin", [EVAL_ORIGIN, SAAS_ORIGIN])
def test_preflight_and_simple_requests_work_for_both_approved_origins(prod_client, origin):
    pre = _preflight(prod_client, origin)
    assert pre.status_code == 200
    assert pre.headers["access-control-allow-origin"] == origin
    assert "POST" in pre.headers["access-control-allow-methods"]
    assert "authorization" in pre.headers["access-control-allow-headers"].lower()
    simple = prod_client.get("/api/health", headers={"Origin": origin})
    assert simple.headers["access-control-allow-origin"] == origin
    assert "access-control-allow-credentials" not in simple.headers


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "https://abc123.chisquarex-eval.pages.dev",  # arbitrary preview deployment
        "https://chisquarex-eval.pages.dev.evil.example",
        "http://chisquarex-eval.pages.dev",  # same host over http
        "http://localhost:5173",  # dev origin is not allowed in production
        "null",
    ],
)
def test_unapproved_origins_get_no_permissive_cors(prod_client, origin):
    pre = _preflight(prod_client, origin)
    assert "access-control-allow-origin" not in pre.headers
    assert pre.status_code == 400  # Starlette refuses disallowed preflights
    simple = prod_client.get("/api/health", headers={"Origin": origin})
    assert "access-control-allow-origin" not in simple.headers
