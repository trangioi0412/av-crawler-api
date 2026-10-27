"""X-API-Key on /api/* (api/security.py) and the open /health routes."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from core.config import settings
from main import app


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def api_key(monkeypatch) -> str:
    monkeypatch.setattr(settings, "api_key", "test-key-123")
    return "test-key-123"


@pytest.mark.parametrize("unset", [None, ""])
def test_api_fails_closed_when_no_key_is_configured(client: TestClient, monkeypatch, unset):
    monkeypatch.setattr(settings, "api_key", unset)
    monkeypatch.setattr(settings, "allow_no_api_key", False)
    assert client.get("/api/sync/jobs").status_code == 503


def test_api_is_open_only_with_explicit_opt_out(client: TestClient, monkeypatch):
    monkeypatch.setattr(settings, "api_key", None)
    monkeypatch.setattr(settings, "allow_no_api_key", True)
    assert client.get("/api/sync/jobs").status_code == 200


def test_api_rejects_a_missing_key(client: TestClient, api_key: str):
    assert client.get("/api/sync/jobs").status_code == 401


def test_api_rejects_a_wrong_key(client: TestClient, api_key: str):
    assert client.get("/api/sync/jobs", headers={"X-API-Key": "wrong"}).status_code == 401


def test_api_accepts_the_right_key(client: TestClient, api_key: str):
    assert client.get("/api/sync/jobs", headers={"X-API-Key": api_key}).status_code == 200


def test_health_needs_no_key(client: TestClient, api_key: str):
    assert client.get("/health").status_code == 200


def test_ready_when_the_spreadsheet_opens(client: TestClient, api_key: str):
    # conftest's fake_spreadsheet stands in for the real one.
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_not_ready_when_sheets_is_not_configured(client: TestClient, monkeypatch):
    monkeypatch.setattr(settings, "google_spreadsheet_id", None)
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["reason"] == "google_sheets_not_configured"


def test_not_ready_hides_the_error_detail(client: TestClient, monkeypatch):
    def _fail(path, sid):
        raise FileNotFoundError("Google service-account credentials file not found: C:\\secret\\path.json")

    monkeypatch.setattr("api.routes.health.open_admin_spreadsheet", _fail)
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "reason": "google_sheets_unreachable"}


def test_ready_result_is_cached(client: TestClient, monkeypatch):
    calls = []
    monkeypatch.setattr("api.routes.health.open_admin_spreadsheet", lambda path, sid: calls.append(1))
    for _ in range(5):
        assert client.get("/health/ready").status_code == 200
    assert len(calls) == 1
