import os
import logging
import pytest
from unittest.mock import MagicMock

from main import configure_elasticsearch_startup
from app.api.config import get_elasticsearch_url


@pytest.fixture
def clean_es_env(monkeypatch):
    """Cleans up ES and environment variables for isolated testing."""
    for var in [
        "RENDER",
        "RENDER_SERVICE_ID",
        "ENVIRONMENT",
        "ENV",
        "APP_ENV",
        "DATABASE_URL",
        "POSTGRES_HOST",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "ELASTICSEARCH_HOST",
        "ELASTICSEARCH_URL",
        "ENABLE_ELASTICSEARCH",
        "ELASTICSEARCH_PASSWORD",
    ]:
        monkeypatch.delenv(var, raising=False)


def test_production_postgresql_fallback_mode_logs_truthfully(clean_es_env, monkeypatch, caplog):
    """
    In Production (e.g. Render) without external Elasticsearch, system deliberately
    uses PostgreSQL Metadata Bridge. It must log info truthfully without referencing
    default public credentials from README.md.
    """
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:pass@neon.tech/db?sslmode=require")
    # ES URL points to localhost stub fallback on Render
    monkeypatch.setenv("ELASTICSEARCH_URL", "http://localhost:9200")

    with caplog.at_level(logging.INFO, logger="sdoqap.startup"):
        configure_elasticsearch_startup()

    messages = [rec.message for rec in caplog.records]
    assert any("Operating in PostgreSQL fallback mode" in msg for msg in messages)
    assert any("PostgreSQL Metadata Bridge" in msg for msg in messages)

    # Ensure misleading warning about README default credential is completely gone
    assert not any("falling back to the default credential" in msg for msg in messages)
    assert not any("README.md" in msg for msg in messages)


def test_production_unconfigured_warns_cleanly(clean_es_env, monkeypatch, caplog):
    """In production without DB or ES, warns cleanly without referencing default passwords."""
    monkeypatch.setenv("RENDER", "true")

    with caplog.at_level(logging.WARNING, logger="sdoqap.startup"):
        configure_elasticsearch_startup()

    messages = [rec.message for rec in caplog.records]
    assert any("Neither Elasticsearch nor PostgreSQL connection is fully configured" in msg for msg in messages)
    assert not any("falling back to the default credential" in msg for msg in messages)


def test_production_active_elasticsearch_requires_password(clean_es_env, monkeypatch):
    """When Elasticsearch is explicitly enabled on production, missing password raises RuntimeError."""
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("ENABLE_ELASTICSEARCH", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:pass@neon.tech/db?sslmode=require")

    with pytest.raises(RuntimeError) as exc_info:
        configure_elasticsearch_startup()

    assert "ELASTICSEARCH_PASSWORD must be configured" in str(exc_info.value)


def test_production_active_elasticsearch_rejects_default_credentials(clean_es_env, monkeypatch):
    """When Elasticsearch is explicitly enabled on production, default credentials raise RuntimeError."""
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("ENABLE_ELASTICSEARCH", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:pass@neon.tech/db?sslmode=require")

    for insecure_pw in ["sdoqap_secure", "changeme", "elastic", "password"]:
        monkeypatch.setenv("ELASTICSEARCH_PASSWORD", insecure_pw)
        with pytest.raises(RuntimeError) as exc_info:
            configure_elasticsearch_startup()
        assert "Default or insecure ELASTICSEARCH_PASSWORD is strictly forbidden in production" in str(exc_info.value)


def test_production_active_elasticsearch_accepts_strong_password(clean_es_env, monkeypatch, caplog):
    """When Elasticsearch is explicitly enabled on production with strong password, it succeeds."""
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("ENABLE_ELASTICSEARCH", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:pass@neon.tech/db?sslmode=require")
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "S3cur3_Un1qu3_Pr0d_P@ssw0rd_999!")

    with caplog.at_level(logging.INFO, logger="sdoqap.startup"):
        configure_elasticsearch_startup()

    messages = [rec.message for rec in caplog.records]
    assert any("Elasticsearch configuration verified with custom credentials" in msg for msg in messages)


def test_production_external_host_detected_and_enforced(clean_es_env, monkeypatch):
    """When an external Elasticsearch host is targeted in production, fail-closed is enforced."""
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:pass@neon.tech/db?sslmode=require")
    monkeypatch.setenv("ELASTICSEARCH_HOST", "es-cluster.internal.net")

    # Missing password -> Fail Closed
    with pytest.raises(RuntimeError) as exc_info:
        configure_elasticsearch_startup()
    assert "ELASTICSEARCH_PASSWORD must be configured" in str(exc_info.value)

    # Insecure default password -> Fail Closed
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "sdoqap_secure")
    with pytest.raises(RuntimeError) as exc_info:
        configure_elasticsearch_startup()
    assert "Default or insecure ELASTICSEARCH_PASSWORD is strictly forbidden" in str(exc_info.value)


def test_production_active_localhost_detected_and_enforced(clean_es_env, monkeypatch):
    """When localhost Elasticsearch is actively enabled in production, fail-closed is enforced."""
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:pass@neon.tech/db?sslmode=require")
    monkeypatch.setenv("ENABLE_ELASTICSEARCH", "true")
    monkeypatch.setenv("ELASTICSEARCH_HOST", "localhost")
    monkeypatch.setenv("ELASTICSEARCH_PORT", "9200")

    # Missing password -> Fail Closed
    with pytest.raises(RuntimeError) as exc_info:
        configure_elasticsearch_startup()
    assert "ELASTICSEARCH_PASSWORD must be configured" in str(exc_info.value)

    # Default password -> Fail Closed
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "sdoqap_secure")
    with pytest.raises(RuntimeError) as exc_info:
        configure_elasticsearch_startup()
    assert "Default or insecure ELASTICSEARCH_PASSWORD is strictly forbidden" in str(exc_info.value)


def test_local_dev_unset_password_warns_without_recommending_default(clean_es_env, monkeypatch, caplog):
    """Local dev stack with unset password warns without referring to README default credentials."""
    with caplog.at_level(logging.WARNING, logger="sdoqap.startup"):
        configure_elasticsearch_startup()

    messages = [rec.message for rec in caplog.records]
    assert any("ELASTICSEARCH_PASSWORD is not set for local Elasticsearch" in msg for msg in messages)
    assert not any("falling back to the default credential" in msg for msg in messages)


def test_local_dev_default_password_warns_about_public_credential(clean_es_env, monkeypatch, caplog):
    """Local dev stack with known default password warns that it should not be used in production."""
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "sdoqap_secure")

    with caplog.at_level(logging.WARNING, logger="sdoqap.startup"):
        configure_elasticsearch_startup()

    messages = [rec.message for rec in caplog.records]
    assert any("ELASTICSEARCH_PASSWORD is using a known default credential from documentation" in msg for msg in messages)


def test_config_get_elasticsearch_url_safe_when_password_unset(clean_es_env, monkeypatch):
    """get_elasticsearch_url() returns unauthenticated URL safely when password is unset instead of crashing."""
    monkeypatch.delenv("ELASTICSEARCH_URL", raising=False)
    monkeypatch.delenv("ELASTICSEARCH_PASSWORD", raising=False)
    monkeypatch.setenv("ELASTICSEARCH_HOST", "localhost")
    monkeypatch.setenv("ELASTICSEARCH_PORT", "9200")

    url = get_elasticsearch_url()
    assert url == "http://localhost:9200"

    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "my_secret")
    url_with_pass = get_elasticsearch_url()
    assert url_with_pass == "http://elastic:my_secret@localhost:9200"
