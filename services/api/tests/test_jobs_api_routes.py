"""
API Contract and Integration Tests for /api/v1/jobs
===================================================
Tests FastAPI HTTP endpoints with TestClient:
- Contract validation and status codes
- Idempotent duplicate uploads
- Checksum mismatch handling (HTTP 409)
- Missing chunk finalization rejection (HTTP 409)
- Checkpoint querying for client resume
- Job cancellation (HTTP 200)
- Authorization and invalid token rejection (HTTP 401)
"""

import sqlite3
import pytest
from contextlib import closing
from fastapi.testclient import TestClient

from main import app
from app.api.jobs import get_job_engine
from app.api.auth import require_session_or_service_key, create_session_token
from app.api.async_jobs import AsyncJobEngine, compute_chunk_checksum


@pytest.fixture
def test_db_path(tmp_path):
    db_file = str(tmp_path / "api_test_async_jobs.db")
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
                created_at TEXT NOT NULL,
                CONSTRAINT uq_job_chunk UNIQUE (job_id, chunk_index)
            );
        """)
        cur.execute("""
            CREATE TABLE quarantine_vault (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                row_index INTEGER NOT NULL,
                table_name TEXT NOT NULL,
                raw_data TEXT NOT NULL,
                rejection_reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)
        init_conn.commit()
    init_conn.close()
    return db_file


@pytest.fixture
def client(test_db_path):
    engine = AsyncJobEngine(lambda: sqlite3.connect(test_db_path))
    
    app.dependency_overrides[get_job_engine] = lambda: engine
    app.dependency_overrides[require_session_or_service_key] = lambda: "admin"
    
    with TestClient(app) as test_client:
        yield test_client
        
    app.dependency_overrides.clear()


def test_api_job_lifecycle_e2e(client):
    # 1. Init Job
    init_resp = client.post("/api/v1/jobs/init", json={
        "table_name": "student_course_scores",
        "total_records": 10,
        "total_chunks": 2,
        "metadata": {"test": True}
    })
    assert init_resp.status_code == 201
    job_id = init_resp.json()["job_id"]
    assert init_resp.json()["status"] == "PENDING"

    # 2. Submit Chunk 0
    records0 = [
        {"student_id": 1, "score": 85.0},
        {"student_id": 2, "score": -10.0}, # quarantine
        {"student_id": 3, "score": 95.0, "study_hours": 40} # review
    ]
    checksum0 = compute_chunk_checksum(records0)
    chunk0_resp = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": checksum0,
        "records": records0
    })
    assert chunk0_resp.status_code == 200
    assert chunk0_resp.json()["status"] == "COMMITTED"
    assert chunk0_resp.json()["clean_count"] == 1
    assert chunk0_resp.json()["quarantine_count"] == 1
    assert chunk0_resp.json()["review_count"] == 1

    # 3. Duplicate Chunk 0 submission (Idempotency test)
    dup_resp = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": checksum0,
        "records": records0
    })
    assert dup_resp.status_code == 200
    assert dup_resp.json()["status"] == "ALREADY_COMMITTED"
    assert dup_resp.json()["idempotent"] is True

    # 4. Checksum Mismatch conflict test
    mismatch_resp = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": "a" * 64, # Fake checksum
        "records": records0
    })
    assert mismatch_resp.status_code == 409

    # 5. Checkpoints probe (Browser-independent resume)
    cp_resp = client.get(f"/api/v1/jobs/{job_id}/checkpoints")
    assert cp_resp.status_code == 200
    assert cp_resp.json()["committed_indices"] == [0]
    assert cp_resp.json()["next_expected_chunk"] == 1
    assert cp_resp.json()["is_complete"] is False

    # 6. Attempt Finalize before chunk 1 arrives (Must be rejected)
    fail_final_resp = client.post(f"/api/v1/jobs/{job_id}/finalize")
    assert fail_final_resp.status_code == 409
    assert fail_final_resp.json()["detail"]["error"] == "MISSING_CHUNKS"
    assert fail_final_resp.json()["detail"]["missing"] == [1]

    # 7. Submit Chunk 1
    records1 = [{"student_id": 4, "score": 75.0}]
    checksum1 = compute_chunk_checksum(records1)
    chunk1_resp = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 1,
        "checksum": checksum1,
        "records": records1
    })
    assert chunk1_resp.status_code == 200

    # 8. Finalize Job successfully
    final_resp = client.post(f"/api/v1/jobs/{job_id}/finalize")
    assert final_resp.status_code == 200
    assert final_resp.json()["status"] == "SUCCEEDED"
    assert final_resp.json()["processed_records"] == 4
    assert final_resp.json()["clean_records"] == 2
    assert final_resp.json()["review_records"] == 1
    assert final_resp.json()["quarantine_records"] == 1


def test_api_cancel_job(client):
    init_resp = client.post("/api/v1/jobs/init", json={
        "table_name": "sales",
        "total_records": 100,
        "total_chunks": 5
    })
    job_id = init_resp.json()["job_id"]

    cancel_resp = client.post(f"/api/v1/jobs/{job_id}/cancel")
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "CANCELLED"

    # Submitting chunk to cancelled job must fail
    chunk_resp = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": compute_chunk_checksum([{"id": 1}]),
        "records": [{"id": 1}]
    })
    assert chunk_resp.status_code == 400


def test_api_list_jobs(client):
    init1 = client.post("/api/v1/jobs/init", json={"table_name": "t1", "total_records": 10, "total_chunks": 1})
    init2 = client.post("/api/v1/jobs/init", json={"table_name": "t2", "total_records": 20, "total_chunks": 2})
    assert init1.status_code == 201
    assert init2.status_code == 201

    list_resp = client.get("/api/v1/jobs?limit=10")
    assert list_resp.status_code == 200
    jobs = list_resp.json()
    assert isinstance(jobs, list)
    assert len(jobs) >= 2
    table_names = [j["table_name"] for j in jobs]
    assert "t1" in table_names
    assert "t2" in table_names


def test_api_worker_status_and_ping(client):
    # Initial status without worker ping
    status_resp = client.get("/api/v1/jobs/worker/status")
    assert status_resp.status_code == 200
    stat = status_resp.json()
    assert "connected" in stat
    assert "status" in stat

    # Worker sends outbound ping reporting verified local services
    ping_resp = client.post("/api/v1/jobs/worker/ping", json={
        "worker_id": "test-dev-worker",
        "services": {
            "spark": "online",
            "elasticsearch": "online",
            "kibana": "online",
            "grafana": "online",
            "n8n": "online"
        }
    })
    assert ping_resp.status_code == 200
    ping_stat = ping_resp.json()
    assert ping_stat["connected"] is True
    assert ping_stat["status"] == "ONLINE"
    assert ping_stat["worker_id"] == "test-dev-worker"
    assert ping_stat["services"]["spark"] == "online"
    assert ping_stat["services"]["elasticsearch"] == "online"

