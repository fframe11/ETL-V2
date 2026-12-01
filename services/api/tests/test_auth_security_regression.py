import os
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth
from app.api.auth import is_admin_user, is_production_environment, is_insecure_credential
from app.api.async_jobs import _is_admin_user


@pytest.fixture
def test_app():
    app = FastAPI()
    app.include_router(auth.router)
    return app


def test_insecure_credential_detection():
    assert is_insecure_credential("admin") is True
    assert is_insecure_credential("ADMIN") is True
    assert is_insecure_credential("password") is True
    assert is_insecure_credential("123456") is True
    assert is_insecure_credential("changeme") is True
    assert is_insecure_credential("") is True
    assert is_insecure_credential(None) is True
    assert is_insecure_credential("s3cur3_pr0d_k3y_9988!") is False


def test_production_environment_detection(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("RENDER_SERVICE_ID", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    assert is_production_environment() is False

    monkeypatch.setenv("RENDER", "true")
    assert is_production_environment() is True

    monkeypatch.delenv("RENDER")
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv-123456")
    assert is_production_environment() is True

    monkeypatch.delenv("RENDER_SERVICE_ID")
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert is_production_environment() is True


def test_admin_user_strict_comparison(monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "sdoqap_lead_admin")
    # "admin" should NO LONGER bypass when ADMIN_USERNAME is sdoqap_lead_admin
    assert is_admin_user("admin") is False
    assert _is_admin_user("admin") is False
    # Configured admin username succeeds
    assert is_admin_user("sdoqap_lead_admin") is True
    assert _is_admin_user("sdoqap_lead_admin") is True
    # Non-admin / worker fails
    assert is_admin_user("worker:dev-01") is False
    assert _is_admin_user("worker:dev-01") is False
    assert is_admin_user(None) is False
    assert _is_admin_user(None) is False


def test_production_rejects_default_credentials_403(test_app, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("SESSION_SECRET_KEY", "prod-secret-session-key-456")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")

    client = TestClient(test_app)
    res = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin"})
    assert res.status_code == 403
    assert "Default or insecure credentials" in res.json()["detail"]


def test_production_allows_secure_credentials_200(test_app, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("SESSION_SECRET_KEY", "prod-secret-session-key-456")
    monkeypatch.setenv("ADMIN_USERNAME", "sdoqap_lead_admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cur3_str0ng_P@ssw0rd_2026!")

    client = TestClient(test_app)
    res = client.post(
        "/api/v1/auth/login",
        json={"username": "sdoqap_lead_admin", "password": "s3cur3_str0ng_P@ssw0rd_2026!"}
    )
    assert res.status_code == 200
    assert res.json()["status"] == "success"
    assert res.json()["username"] == "sdoqap_lead_admin"
    assert "token" in res.json()


def test_development_allows_default_credentials(test_app, monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("RENDER_SERVICE_ID", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv("SESSION_SECRET_KEY", "dev-secret-session-key")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")

    client = TestClient(test_app)
    res = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin"})
    assert res.status_code == 200
    assert res.json()["status"] == "success"
