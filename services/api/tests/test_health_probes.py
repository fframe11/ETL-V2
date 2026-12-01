import pytest
from fastapi.testclient import TestClient
from main import app

client = TestClient(app)


def test_liveness_probe_returns_alive():
    response = client.get("/live")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "alive"
    assert "SDOQAP" in data["service"]


def test_healthz_endpoint_returns_component_statuses():
    response = client.get("/healthz")
    assert response.status_code == 200
    data = response.json()
    assert "app" in data
    assert data["app"] == "ok"
    assert "elasticsearch" in data
    assert "spark_master" in data
    assert "postgres" in data


def test_readiness_probe_with_mocked_db(monkeypatch):
    import psycopg2
    # Mock successful DB connection
    class FakeConn:
        def close(self):
            pass

    monkeypatch.setattr("app.api.config.get_database_url", lambda: "postgresql://mock:mock@localhost:5432/mock")
    monkeypatch.setattr("psycopg2.connect", lambda *args, **kwargs: FakeConn())

    response = client.get("/ready")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert data["postgres"] == "ok"


def test_readiness_probe_fails_when_no_db(monkeypatch):
    monkeypatch.setattr("app.api.config.get_database_url", lambda: None)
    response = client.get("/ready")
    assert response.status_code == 503
    data = response.json()
    assert data["detail"]["status"] == "not_ready"


def test_legacy_health_graceful_degradation(monkeypatch):
    class FakeConn:
        def close(self):
            pass

    monkeypatch.setattr("app.api.config.get_database_url", lambda: "postgresql://mock:mock@localhost:5432/mock")
    monkeypatch.setattr("psycopg2.connect", lambda *args, **kwargs: FakeConn())
    # Mock ES unreachable
    import requests
    monkeypatch.setattr("requests.get", lambda *args, **kwargs: (_ for _ in ()).throw(Exception("ES offline")))

    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "degraded"
    assert "metadata store active" in data["postgres"]
