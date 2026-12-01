"""
Tests for Database Configuration Resilience, DATABASE_URL normalization,
and explicit 503 error handling (No silent fallback/mocking).
"""

import os
import pytest
from fastapi import HTTPException
from app.api.config import get_database_url, get_postgres_connection


def test_get_database_url_from_standard_env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@ep-demo.neon.tech/neondb?sslmode=require")
    url = get_database_url()
    assert url == "postgresql://user:pass@ep-demo.neon.tech/neondb?sslmode=require"


def test_get_database_url_normalizes_postgres_prefix(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@ep-demo.neon.tech/neondb")
    url = get_database_url()
    assert url.startswith("postgresql://")


def test_get_database_url_from_components(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("POSTGRES_USER", "sdoqap")
    monkeypatch.setenv("POSTGRES_PASSWORD", "secret123")
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    monkeypatch.setenv("POSTGRES_DB", "sdoqap_prod")
    monkeypatch.setenv("POSTGRES_SSLMODE", "require")

    url = get_database_url()
    assert url == "postgresql://sdoqap:secret123@db.internal:5432/sdoqap_prod?sslmode=require"


def test_get_postgres_connection_raises_503_when_unconfigured(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.delenv("POSTGRES_USER", raising=False)

    with pytest.raises(HTTPException) as exc_info:
        get_postgres_connection()
    assert exc_info.value.status_code == 503
    assert "not configured" in exc_info.value.detail


def test_get_postgres_connection_raises_503_when_offline(monkeypatch):
    import psycopg2
    monkeypatch.setenv("DATABASE_URL", "postgresql://sensitive_user:sensitive_pass@secret-db.internal:5432/production_db")

    def mock_connect(*args, **kwargs):
        raise psycopg2.OperationalError("could not connect to server: Connection refused (sensitive raw driver trace)")

    monkeypatch.setattr(psycopg2, "connect", mock_connect)

    with pytest.raises(HTTPException) as exc_info:
        get_postgres_connection(connect_timeout=1)
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "PostgreSQL service is unavailable or connection timed out."
    # Verify no raw driver exception, connection string, host, port, or credentials leak to client
    assert "sensitive_user" not in exc_info.value.detail
    assert "sensitive_pass" not in exc_info.value.detail
    assert "secret-db.internal" not in exc_info.value.detail
    assert "5432" not in exc_info.value.detail
    assert "Connection refused" not in exc_info.value.detail
    assert "OperationalError" not in exc_info.value.detail


def test_gold_rebuild_raises_503_when_spark_offline(monkeypatch):
    import socket
    from fastapi.testclient import TestClient
    from main import app
    from app.api.auth import require_session

    monkeypatch.setenv("SPARK_MASTER_HOST", "spark-master.internal")

    # Mock socket.create_connection to simulate network failure without real DNS/network
    def mock_socket_create_connection(*args, **kwargs):
        raise socket.error("[Errno 111] Connection refused (simulated)")

    monkeypatch.setattr(socket, "create_connection", mock_socket_create_connection)

    # Mock requests.post to verify Spark is NEVER contacted when probe fails
    mock_post_called = []
    def mock_requests_post(*args, **kwargs):
        mock_post_called.append(args)
        raise AssertionError("Spark daemon should not be contacted when probe fails")
    monkeypatch.setattr("requests.post", mock_requests_post)

    # Preserve any pre-existing dependency override instead of clearing all overrides
    had_previous = require_session in app.dependency_overrides
    prev_override = app.dependency_overrides.get(require_session)
    app.dependency_overrides[require_session] = lambda: "test_admin"
    client = TestClient(app)

    try:
        response = client.post("/api/v1/gold/rebuild")
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail == "Spark Trigger Daemon is unreachable. Gold Layer rebuild requires an active Spark cluster."
        # Verify no socket exception, host, port, or OS error leaked
        assert "spark-master.internal" not in detail
        assert "8099" not in detail
        assert "Connection refused" not in detail
        assert "Errno" not in detail
        # Verify Spark daemon was never contacted
        assert len(mock_post_called) == 0
    finally:
        if had_previous:
            app.dependency_overrides[require_session] = prev_override
        else:
            app.dependency_overrides.pop(require_session, None)


def test_gold_rebuild_triggers_when_spark_online(monkeypatch):
    import socket
    import threading
    import unittest.mock
    from fastapi.testclient import TestClient
    from main import app
    from app.api.auth import require_session

    test_spark_host = "spark-master.internal"
    test_spark_port = 8099
    monkeypatch.setenv("SPARK_MASTER_HOST", test_spark_host)

    # Mock socket.create_connection to succeed (simulating Spark Trigger Daemon online)
    def mock_socket_create_connection(*args, **kwargs):
        class MockSocket:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
        return MockSocket()

    monkeypatch.setattr(socket, "create_connection", mock_socket_create_connection)

    # Synchronize background thread with threading.Event (no random sleep)
    post_called_event = threading.Event()
    captured_calls = []

    def mock_requests_post(url, *args, **kwargs):
        mock_response = unittest.mock.MagicMock()
        mock_response.status_code = 200
        mock_response.text = "OK"
        captured_calls.append({"url": url, "args": args, "kwargs": kwargs})
        post_called_event.set()
        return mock_response

    monkeypatch.setattr("requests.post", mock_requests_post)

    had_previous = require_session in app.dependency_overrides
    prev_override = app.dependency_overrides.get(require_session)
    app.dependency_overrides[require_session] = lambda: "test_admin"
    client = TestClient(app)

    try:
        response = client.post("/api/v1/gold/rebuild")
        assert response.status_code == 200
        data = response.json()
        assert data.get("status") == "rebuild_triggered"
        assert "started in background" in data.get("message", "")

        # Wait for the background thread to run requests.post with explicit timeout
        called = post_called_event.wait(timeout=2.0)
        assert called, "Background thread timed out without calling requests.post"
        assert len(captured_calls) == 1
        assert captured_calls[0]["url"] == f"http://{test_spark_host}:{test_spark_port}/gold/rebuild"
        assert captured_calls[0]["kwargs"].get("timeout") == 5
    finally:
        if had_previous:
            app.dependency_overrides[require_session] = prev_override
        else:
            app.dependency_overrides.pop(require_session, None)


def test_healthz_reports_postgres_unconfigured(monkeypatch):
    from fastapi.testclient import TestClient
    from main import app

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.delenv("POSTGRES_USER", raising=False)
    client = TestClient(app)

    response = client.get("/healthz")
    assert response.status_code == 200
    data = response.json()
    assert data.get("postgres") == "unconfigured"


def test_rdbms_ingest_sanitizes_postgres_exception(monkeypatch):
    """
    Verify that when PostgreSQL driver throws an exception during RDBMS ingestion,
    the API returns HTTP 502 with a sanitized generic message, and does NOT leak
    internal hostnames, credentials, or raw driver trace strings.
    """
    import psycopg2
    from fastapi.testclient import TestClient
    from main import app
    from app.api.auth import require_session_or_service_key

    test_host = "secret-db.internal"
    monkeypatch.setenv("RDBMS_ALLOWED_HOSTS", f"{test_host},localhost")

    captured_connect_kwargs = []

    def mock_connect(**kwargs):
        captured_connect_kwargs.append(kwargs)
        raise psycopg2.OperationalError(
            "FATAL: password authentication failed for user 'sensitive_admin' "
            "at host 'secret-db.internal':5432 with password 'SECRET_PASSWORD_XYZ' "
            "(connection refused / sensitive driver internals)"
        )

    monkeypatch.setattr(psycopg2, "connect", mock_connect)

    had_previous = require_session_or_service_key in app.dependency_overrides
    prev_override = app.dependency_overrides.get(require_session_or_service_key)
    app.dependency_overrides[require_session_or_service_key] = lambda: "test_authorized_user"
    client = TestClient(app)

    try:
        response = client.post(
            "/api/v1/pipeline/ingest/rdbms",
            json={
                "table_name": "sales_records",
                "db_type": "postgresql",
                "host": test_host,
                "port": 5432,
                "username": "sensitive_admin",
                "password": "SECRET_PASSWORD_XYZ",
                "database": "sensitive_db",
                "query": "SELECT * FROM sales_records",
                "sslmode": "require"
            }
        )
        assert response.status_code == 502
        detail = response.json().get("detail", "")
        assert detail == "PostgreSQL fetch failed: database is unreachable, authentication failed, or query execution error."

        # Verify no sensitive driver details, user, host, password, or driver error classes leaked to client
        assert "sensitive_admin" not in detail
        assert "SECRET_PASSWORD_XYZ" not in detail
        assert "secret-db.internal" not in detail
        assert "FATAL" not in detail
        assert "OperationalError" not in detail

        # Verify that sslmode and connection kwargs were properly passed to psycopg2.connect
        assert len(captured_connect_kwargs) == 1
        assert captured_connect_kwargs[0]["sslmode"] == "require"
        assert captured_connect_kwargs[0]["host"] == test_host
        assert captured_connect_kwargs[0]["connect_timeout"] == 5
    finally:
        if had_previous:
            app.dependency_overrides[require_session_or_service_key] = prev_override
        else:
            app.dependency_overrides.pop(require_session_or_service_key, None)


def test_postgres_pool_exhaustion_raises_503(monkeypatch):
    """Verify that when pool is exhausted, 503 error is raised without leaking internal errors."""
    from unittest.mock import MagicMock
    from psycopg2.pool import PoolError
    from app.api.config import get_postgres_connection, close_postgres_pool
    import app.api.config as cfg

    close_postgres_pool()
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@ep-demo.neon.tech/neondb")

    mock_pool = MagicMock()
    mock_pool.getconn.side_effect = PoolError("connection pool exhausted")
    monkeypatch.setattr(cfg, "_pg_pool", mock_pool)
    monkeypatch.setattr(cfg, "_pg_pool_url", "postgresql://user:pass@ep-demo.neon.tech/neondb")

    try:
        with pytest.raises(HTTPException) as exc_info:
            get_postgres_connection()
        assert exc_info.value.status_code == 503
        assert "pool exhausted" in exc_info.value.detail.lower()
    finally:
        close_postgres_pool()


def test_postgres_pooled_proxy_lifecycle_rollback_on_close():
    """Verify that closing a pooled connection proxy resets transaction state and returns connection to pool."""
    from unittest.mock import MagicMock
    from app.api.config import PooledConnectionProxy

    mock_raw_conn = MagicMock()
    mock_raw_conn.closed = 0
    mock_pool = MagicMock()

    proxy = PooledConnectionProxy(mock_raw_conn, mock_pool)
    assert proxy.closed == 0

    # Call proxy.close()
    proxy.close()

    # Raw connection must have rollback called to clear state
    mock_raw_conn.rollback.assert_called_once()
    # Raw connection must be returned to pool, NOT closed
    mock_pool.putconn.assert_called_once_with(mock_raw_conn)
    mock_raw_conn.close.assert_not_called()

    # Repeated close calls must be no-ops
    proxy.close()
    assert mock_pool.putconn.call_count == 1


def test_postgres_pool_concurrent_access():
    """Verify thread-safe borrowing and returning under concurrent thread pool execution."""
    import threading
    from unittest.mock import MagicMock
    from app.api.config import PooledConnectionProxy

    mock_pool = MagicMock()
    connections_borrowed = []
    lock = threading.Lock()

    def make_conn(idx):
        conn = MagicMock()
        conn.closed = 0
        conn.idx = idx
        return conn

    mock_pool.getconn.side_effect = lambda: make_conn(len(connections_borrowed))

    def worker():
        raw_conn = mock_pool.getconn()
        proxy = PooledConnectionProxy(raw_conn, mock_pool)
        with lock:
            connections_borrowed.append(proxy.idx)
        # Simulate work then close
        proxy.close()

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(connections_borrowed) == 10
    assert mock_pool.putconn.call_count == 10

