"""
End-to-End Cloud Jobs Pipeline Test Suite (SDOQAP Phase 1 Cloud Readiness)
========================================================================
Comprehensive verification of the full client-driven chunk streaming pipeline:
1. End-to-end lifecycle: /init -> /chunk -> /checkpoints -> /finalize.
2. Network failure simulation: Connection interruption at chunk 2 of 5,
   querying /checkpoints to discover committed chunks, and resuming seamlessly.
3. Checksum verification & duplicate retry idempotency (zero double counting).
4. Missing chunk barrier: HTTP 409 conflict on premature finalization.
5. Mathematical WhiteBox reconciliation invariant:
   Total Processed == Clean + Review + Quarantine (Unaccounted == 0).
6. Physical persistence verification in quarantine_vault.
7. Graceful job cancellation lifecycle and rejection of subsequent chunks.
8. Execution across both SQLite and PostgreSQL (when configured).
"""

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from typing import Any, Dict, List

import psycopg2
import pytest
from fastapi.testclient import TestClient

from main import app
from app.api.auth import require_session_or_service_key
from app.api.jobs import get_job_engine
from app.api.async_jobs import AsyncJobEngine, compute_chunk_checksum

TEST_PG_URL = os.getenv(
    "TEST_POSTGRES_URL",
    "postgresql://sdoqap:sdoqap@192.168.39.154:5433/sdoqap_test_async_jobs"
)


def _pg_available() -> bool:
    try:
        conn = psycopg2.connect(TEST_PG_URL, connect_timeout=2)
        conn.close()
        return True
    except Exception:
        return False


def _init_sqlite_schema(conn):
    with closing(conn.cursor()) as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS job_runs (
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
            CREATE TABLE IF NOT EXISTS job_chunks (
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
            CREATE TABLE IF NOT EXISTS quarantine_vault (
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
        conn.commit()


@pytest.fixture(params=["sqlite", "postgres"] if _pg_available() else ["sqlite"])
def backend_client(request, tmp_path):
    backend = request.param

    if backend == "sqlite":
        db_path = str(tmp_path / f"test_e2e_{request.node.name}.db")
        init_conn = sqlite3.connect(db_path)
        _init_sqlite_schema(init_conn)
        init_conn.close()

        conn_factory = lambda: sqlite3.connect(db_path)
    else:
        # PostgreSQL backend
        def conn_factory():
            return psycopg2.connect(TEST_PG_URL)

        # Clean tables
        c = conn_factory()
        with closing(c.cursor()) as cur:
            cur.execute("TRUNCATE TABLE public.quarantine_vault, public.job_chunks, public.job_runs CASCADE;")
            c.commit()
        c.close()

    engine = AsyncJobEngine(conn_factory)
    app.dependency_overrides[get_job_engine] = lambda: engine
    app.dependency_overrides[require_session_or_service_key] = lambda: "admin"

    with TestClient(app) as client:
        yield client, backend, conn_factory

    app.dependency_overrides.clear()


def _generate_synthetic_test_chunks() -> List[List[Dict[str, Any]]]:
    """
    Generates 5 chunks of 5 rows each (25 rows total):
    - Chunk 0: 5 clean rows
    - Chunk 1: 3 clean, 1 review (study_hours=40), 1 quarantine (score=-10)
    - Chunk 2: 4 clean, 1 quarantine (student_id=None)
    - Chunk 3: 3 clean, 1 review (study_hours=50), 1 quarantine (score=150)
    - Chunk 4: 4 clean, 1 quarantine (score='INVALID')
    Expected totals:
    - Processed: 25
    - Clean: 19
    - Review: 2
    - Quarantine: 4
    Total Clean + Review + Quarantine = 19 + 2 + 4 = 25.
    """
    chunks = [
        # Chunk 0
        [
            {"student_id": 1, "score": 85, "study_hours": 10},
            {"student_id": 2, "score": 90, "study_hours": 12},
            {"student_id": 3, "score": 75, "study_hours": 8},
            {"student_id": 4, "score": 88, "study_hours": 15},
            {"student_id": 5, "score": 92, "study_hours": 14},
        ],
        # Chunk 1
        [
            {"student_id": 6, "score": 80, "study_hours": 10},
            {"student_id": 7, "score": 95, "study_hours": 40},  # review
            {"student_id": 8, "score": -10, "study_hours": 5},   # quarantine: domain_range_violation
            {"student_id": 9, "score": 70, "study_hours": 9},
            {"student_id": 10, "score": 85, "study_hours": 11},
        ],
        # Chunk 2
        [
            {"student_id": 11, "score": 78, "study_hours": 8},
            {"student_id": None, "score": 82, "study_hours": 10},  # quarantine: null_required_field
            {"student_id": 13, "score": 89, "study_hours": 12},
            {"student_id": 14, "score": 91, "study_hours": 14},
            {"student_id": 15, "score": 84, "study_hours": 10},
        ],
        # Chunk 3
        [
            {"student_id": 16, "score": 88, "study_hours": 50},  # review
            {"student_id": 17, "score": 150, "study_hours": 10}, # quarantine: domain_range_violation
            {"student_id": 18, "score": 72, "study_hours": 7},
            {"student_id": 19, "score": 79, "study_hours": 9},
            {"student_id": 20, "score": 94, "study_hours": 16},
        ],
        # Chunk 4
        [
            {"student_id": 21, "score": 86, "study_hours": 11},
            {"student_id": 22, "score": "INVALID", "study_hours": 10}, # quarantine: non_numeric_score
            {"student_id": 23, "score": 83, "study_hours": 9},
            {"student_id": 24, "score": 90, "study_hours": 13},
            {"student_id": 25, "score": 87, "study_hours": 10},
        ],
    ]
    return chunks


def test_e2e_full_pipeline_with_network_interruption_and_resume(backend_client):
    client, backend, conn_factory = backend_client
    chunks = _generate_synthetic_test_chunks()
    total_records = 25
    total_chunks = len(chunks)

    # Step 1: Initialize Job
    init_payload = {
        "table_name": "student_course_scores",
        "total_records": total_records,
        "total_chunks": total_chunks,
        "metadata": {"source": "e2e_test", "backend": backend}
    }
    init_res = client.post("/api/v1/jobs/init", json=init_payload)
    assert init_res.status_code == 201, init_res.text
    job_id = init_res.json()["job_id"]
    assert init_res.json()["status"] == "PENDING"

    # Step 2: Upload Chunk 0 and Chunk 1 successfully
    for c_idx in [0, 1]:
        c_records = chunks[c_idx]
        c_checksum = compute_chunk_checksum(c_records)
        c_res = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
            "chunk_index": c_idx,
            "checksum": c_checksum,
            "records": c_records
        })
        assert c_res.status_code == 200
        assert c_res.json()["status"] == "COMMITTED"
        assert c_res.json()["idempotent"] is False

    # Step 3: Simulate Network Failure
    # The client simulates dropping connection at chunk 2.
    # When recovering, the client calls GET /checkpoints to discover state.
    chk_res = client.get(f"/api/v1/jobs/{job_id}/checkpoints")
    assert chk_res.status_code == 200
    chk_data = chk_res.json()
    assert chk_data["committed_chunks_count"] == 2
    assert chk_data["committed_indices"] == [0, 1]
    assert chk_data["next_expected_chunk"] == 2
    assert chk_data["is_complete"] is False
    assert chk_data["processed_records"] == 10

    # Step 4: Verify Premature Finalize is BLOCKED (Missing Chunks Barrier)
    fin_fail_res = client.post(f"/api/v1/jobs/{job_id}/finalize")
    assert fin_fail_res.status_code == 409
    assert fin_fail_res.json()["detail"]["error"] == "MISSING_CHUNKS"
    assert fin_fail_res.json()["detail"]["missing"] == [2, 3, 4]

    # Step 5: Resume Ingestion - Submit Chunk 2
    c2_records = chunks[2]
    c2_checksum = compute_chunk_checksum(c2_records)
    c2_res = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 2,
        "checksum": c2_checksum,
        "records": c2_records
    })
    assert c2_res.status_code == 200
    assert c2_res.json()["status"] == "COMMITTED"

    # Step 6: Test Idempotent Retry of Chunk 2 (Client network lag retry)
    c2_retry = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 2,
        "checksum": c2_checksum,
        "records": c2_records
    })
    assert c2_retry.status_code == 200
    assert c2_retry.json()["status"] == "ALREADY_COMMITTED"
    assert c2_retry.json()["idempotent"] is True

    # Step 7: Submit Out-of-Order: Submit Chunk 4 first, then Chunk 3
    for c_idx in [4, 3]:
        c_records = chunks[c_idx]
        c_checksum = compute_chunk_checksum(c_records)
        c_res = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
            "chunk_index": c_idx,
            "checksum": c_checksum,
            "records": c_records
        })
        assert c_res.status_code == 200
        assert c_res.json()["status"] == "COMMITTED"

    # Step 8: Checkpoints after all 5 chunks submitted
    final_chk_res = client.get(f"/api/v1/jobs/{job_id}/checkpoints")
    assert final_chk_res.status_code == 200
    final_chk = final_chk_res.json()
    assert final_chk["committed_chunks_count"] == 5
    assert set(final_chk["committed_indices"]) == {0, 1, 2, 3, 4}
    assert final_chk["is_complete"] is True
    assert final_chk["processed_records"] == 25

    # Step 9: Finalize Job Successfully
    fin_res = client.post(f"/api/v1/jobs/{job_id}/finalize")
    assert fin_res.status_code == 200
    fin_data = fin_res.json()
    assert fin_data["status"] == "SUCCEEDED"
    assert fin_data["completed_at"] is not None

    # Step 10: Mathematical Reconciliation Invariant Validation
    total_proc = fin_data["processed_records"]
    clean_cnt = fin_data["clean_records"]
    review_cnt = fin_data["review_records"]
    quar_cnt = fin_data["quarantine_records"]

    assert total_proc == 25
    assert clean_cnt == 19
    assert review_cnt == 2
    assert quar_cnt == 4
    # Supreme invariant: Total == Clean + Review + Quarantine
    assert total_proc == (clean_cnt + review_cnt + quar_cnt)

    # Step 11: Physical Verification of Quarantine Vault Rows
    conn = conn_factory()
    try:
        with closing(conn.cursor()) as cur:
            if backend == "sqlite":
                cur.execute("SELECT chunk_index, row_index, rejection_reason, raw_data FROM quarantine_vault WHERE job_id = ? ORDER BY chunk_index ASC, row_index ASC;", (job_id,))
            else:
                cur.execute("SELECT chunk_index, row_index, rejection_reason, raw_data FROM public.quarantine_vault WHERE job_id = %s ORDER BY chunk_index ASC, row_index ASC;", (job_id,))
            vault_rows = cur.fetchall()

        assert len(vault_rows) == 4
        reasons = [r[2] for r in vault_rows]
        assert "domain_range_violation" in reasons
        assert "null_required_field" in reasons
        assert "non_numeric_score" in reasons
    finally:
        conn.close()


def test_e2e_job_cancellation_and_subsequent_chunk_rejection(backend_client):
    client, backend, conn_factory = backend_client
    chunks = _generate_synthetic_test_chunks()

    # Init Job
    init_res = client.post("/api/v1/jobs/init", json={
        "table_name": "student_course_scores",
        "total_records": 10,
        "total_chunks": 2
    })
    job_id = init_res.json()["job_id"]

    # Submit Chunk 0
    c0 = chunks[0]
    client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": compute_chunk_checksum(c0),
        "records": c0
    })

    # Cancel Job
    cancel_res = client.post(f"/api/v1/jobs/{job_id}/cancel", params={"reason": "Operator aborted test"})
    assert cancel_res.status_code == 200
    assert cancel_res.json()["status"] == "CANCELLED"
    assert cancel_res.json()["error_message"] == "Operator aborted test"

    # Subsequent chunk submission must fail with HTTP 400 Bad Request
    c1 = chunks[1]
    subsequent_res = client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 1,
        "checksum": compute_chunk_checksum(c1),
        "records": c1
    })
    assert subsequent_res.status_code == 400
    assert "CANCELLED" in subsequent_res.json()["detail"]
