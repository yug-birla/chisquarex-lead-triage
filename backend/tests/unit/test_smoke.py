from fastapi.testclient import TestClient

from app import __version__
from app.main import create_app


def test_health_returns_ok_and_version():
    client = TestClient(create_app())
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_openapi_is_served_under_api_prefix():
    client = TestClient(create_app())
    assert client.get("/api/openapi.json").status_code == 200
