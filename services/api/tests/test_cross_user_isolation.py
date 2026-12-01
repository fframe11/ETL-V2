"""
Regression Test Suite: Cross-User Authorization and Data Isolation
===================================================================
Verifies:
1. User A creates a job with user_id="user_alice".
2. User B (user_id="user_bob") cannot access User A's job details (raises UnauthorizedJobError -> HTTP 403).
3. User B cannot access User A's checkpoints (raises UnauthorizedJobError -> HTTP 403).
4. User B cannot finalize or cancel User A's job (raises UnauthorizedJobError -> HTTP 403).
5. Configured admin user can access jobs across users for operational governance.
6. Worker / service callers can access leased jobs for data processing.
"""

import sqlite3
import pytest
from contextlib import closing
from fastapi.testclient import TestClient

from main import app
from app.api.jobs import get_job_engine
from app.api.auth import require_session_or_service_key
from app.api.async_jobs import AsyncJobEngine, UnauthorizedJobError


@pytest.fixture
def isolation_db_path(tmp_path):
    db_file = str(tmp_path / "test_cross_user_isolation.db")
    init_conn = sqlite3.connect(db_file)
    with closing(init_conn.cursor()) as cur:
        cur.execute("""
            CREATE TABLE job_runs (
                id TEXT PRIMARY KEY,
                table_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                total_records INTEGER NOT NULL DEFAULT 0,
                total_chunks INTEGER NOT NULL DEFAULT 0,
                processed_records INTEGER NOT NULL DEFAULT 0,
                clean_records INTEGER NOT NULL DEFAULT 0,
                review_records INTEGER NOT NULL DEFAULT 0,
                quarantine_records INTEGER NOT NULL DEFAULT 0,
                user_id TEXT,
                error_message TEXT,
                metadata TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );
        """)
        cur.execute("""
            CREATE TABLE job_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                record_count INTEGER NOT NULL,
                checksum TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'COMMITTED',
                clean_count INTEGER NOT NULL DEFAULT 0,
                quarantine_count INTEGER NOT NULL DEFAULT 0,
                review_count INTEGER NOT NULL DEFAULT 0,
                committed_at TEXT NOT NULL,
                UNIQUE(job_id, chunk_index)
            );
        """)
        init_conn.commit()
    init_conn.close()
    return db_file


@pytest.fixture
def engine(isolation_db_path):
    return AsyncJobEngine(lambda: sqlite3.connect(isolation_db_path))


def test_user_b_cannot_access_user_a_job(engine, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin_operator")

    # User Alice initializes a job
    job = engine.init_job(
        table_name="alice_confidential_records",
        total_records=100,
        total_chunks=1,
        user_id="user_alice"
    )
    job_id = job["job_id"]

    # 1. User Alice can access her own job
    alice_job = engine.get_job(job_id, user_id="user_alice")
    assert alice_job["job_id"] == job_id
    assert alice_job["table_name"] == "alice_confidential_records"

    # 2. User Bob is blocked from accessing Alice's job
    with pytest.raises(UnauthorizedJobError) as exc_info:
        engine.get_job(job_id, user_id="user_bob")
    assert "not authorized" in str(exc_info.value).lower()

    # 3. User Bob is blocked from reading Alice's checkpoints
    with pytest.raises(UnauthorizedJobError):
        engine.get_checkpoints(job_id, user_id="user_bob")

    # 4. User Bob is blocked from finalizing Alice's job
    with pytest.raises(UnauthorizedJobError):
        engine.finalize_job(job_id, user_id="user_bob")

    # 5. User Bob is blocked from cancelling Alice's job
    with pytest.raises(UnauthorizedJobError):
        engine.cancel_job(job_id, user_id="user_bob")


def test_admin_and_worker_can_access_for_governance(engine, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin_operator")

    # User Alice initializes a job
    job = engine.init_job(
        table_name="alice_sales",
        total_records=50,
        total_chunks=1,
        user_id="user_alice"
    )
    job_id = job["job_id"]

    # Admin operator can access
    admin_job = engine.get_job(job_id, user_id="admin_operator")
    assert admin_job["job_id"] == job_id

    # Worker service identity can access for pipeline processing
    worker_job = engine.get_job(job_id, user_id="service:worker")
    assert worker_job["job_id"] == job_id


def test_api_endpoint_returns_403_for_cross_user_access(engine, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin_operator")

    job = engine.init_job(
        table_name="isolated_table",
        total_records=10,
        total_chunks=1,
        user_id="user_alice"
    )
    job_id = job["job_id"]

    # Override FastAPI dependency to simulate logged in user "user_bob"
    app.dependency_overrides[get_job_engine] = lambda: engine
    app.dependency_overrides[require_session_or_service_key] = lambda: "user_bob"

    try:
        client = TestClient(app)
        res = client.get(f"/api/v1/jobs/{job_id}")
        assert res.status_code == 403
        assert "not authorized" in res.json()["detail"].lower()

        res_checkpoints = client.get(f"/api/v1/jobs/{job_id}/checkpoints")
        assert res_checkpoints.status_code == 403

        res_cancel = client.post(f"/api/v1/jobs/{job_id}/cancel")
        assert res_cancel.status_code == 403
    finally:
        app.dependency_overrides.clear()
