"""
PostgreSQL Integration Tests for AsyncJobEngine (Phase 1 Cloud Readiness)
========================================================================
Validates transactional atomicity, unique constraint enforcement, idempotency,
checksum barriers, out-of-order checkpoints, cancellation, and WhiteBox partition
reconciliation against an isolated PostgreSQL 15 instance.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import Any, Dict, List
import psycopg2
import pytest

from app.api.async_jobs import (
    AsyncJobEngine,
    ChecksumMismatchError,
    MissingChunksError,
    JobStateError,
    UnauthorizedJobError,
    compute_chunk_checksum,
)

# Target isolated PostgreSQL test database (local container bridge, never production Neon)
TEST_PG_URL = os.getenv(
    "TEST_POSTGRES_URL",
    "postgresql://sdoqap:sdoqap@192.168.39.154:5433/sdoqap_test_async_jobs"
)


def is_postgres_available() -> bool:
    try:
        conn = psycopg2.connect(TEST_PG_URL, connect_timeout=3)
        conn.close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not is_postgres_available(),
    reason=f"PostgreSQL test database not accessible at {TEST_PG_URL}"
)


@pytest.fixture
def pg_conn_factory():
    """Provides a fresh open connection to the isolated PostgreSQL test database."""
    def _create_conn():
        return psycopg2.connect(TEST_PG_URL)
    return _create_conn


@pytest.fixture(autouse=True)
def clean_test_tables(pg_conn_factory):
    """Ensures clean state before and after each test."""
    conn = pg_conn_factory()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute("""
                TRUNCATE TABLE public.quarantine_vault, public.job_chunks, public.job_runs CASCADE;
            """)
            conn.commit()
    finally:
        conn.close()
    yield
    conn = pg_conn_factory()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute("""
                TRUNCATE TABLE public.quarantine_vault, public.job_chunks, public.job_runs CASCADE;
            """)
            conn.commit()
    finally:
        conn.close()


def test_pg_job_init_and_get(pg_conn_factory):
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job(
        table_name="student_evaluations",
        total_records=15000,
        total_chunks=3,
        user_id="user_analyst_01",
        metadata={"source": "cloud_ingest_test"}
    )

    assert init_res["status"] == "PENDING"
    assert init_res["total_records"] == 15000
    assert init_res["total_chunks"] == 3

    job = engine.get_job(init_res["job_id"], user_id="user_analyst_01")
    assert job["table_name"] == "student_evaluations"
    assert job["processed_records"] == 0
    assert job["clean_records"] == 0
    assert job["quarantine_records"] == 0
    assert job["review_records"] == 0


def test_pg_chunk_atomic_commit(pg_conn_factory):
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job(
        table_name="student_evaluations",
        total_records=5,
        total_chunks=1,
        user_id="user_analyst_01"
    )
    job_id = init_res["job_id"]

    records = [
        {"student_id": "S1", "score": 85.0, "study_hours": 12.0},  # Clean
        {"student_id": "S2", "score": 92.0, "study_hours": 14.0},  # Clean
        {"student_id": "S3", "score": 78.0, "study_hours": 38.0},  # Review (outlier > 35)
        {"student_id": "S4", "score": -5.0, "study_hours": 10.0},  # Quarantine (range < 0)
        {"student_id": "S5", "score": None, "study_hours": 5.0},   # Quarantine (null)
    ]
    checksum = compute_chunk_checksum(records)

    chunk_res = engine.submit_chunk(
        job_id=job_id,
        chunk_index=0,
        records=records,
        checksum=checksum,
        user_id="user_analyst_01"
    )

    assert chunk_res["status"] == "COMMITTED"
    assert chunk_res["record_count"] == 5
    assert chunk_res["clean_count"] == 2
    assert chunk_res["review_count"] == 1
    assert chunk_res["quarantine_count"] == 2

    # Verify atomic update on job_runs
    job = engine.get_job(job_id, user_id="user_analyst_01")
    assert job["status"] == "PROCESSING"
    assert job["processed_records"] == 5
    assert job["clean_records"] == 2
    assert job["review_records"] == 1
    assert job["quarantine_records"] == 2

    # Verify quarantine_vault rows in PostgreSQL
    conn = pg_conn_factory()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute("SELECT row_index, rejection_reason FROM public.quarantine_vault WHERE job_id = %s ORDER BY row_index;", (job_id,))
            q_rows = cur.fetchall()
            assert len(q_rows) == 2
            assert q_rows[0] == (3, "domain_range_violation")
            assert q_rows[1] == (4, "null_required_field")
    finally:
        conn.close()


def test_pg_idempotent_duplicate_chunk_no_double_counting(pg_conn_factory):
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job("student_evaluations", total_records=3, total_chunks=1)
    job_id = init_res["job_id"]

    records = [
        {"student_id": "S1", "score": 88.0, "study_hours": 10.0},
        {"student_id": "S2", "score": -10.0, "study_hours": 10.0},
        {"student_id": "S3", "score": 95.0, "study_hours": 40.0},
    ]
    checksum = compute_chunk_checksum(records)

    # First submission
    res1 = engine.submit_chunk(job_id, 0, records, checksum)
    assert res1["status"] == "COMMITTED"

    # Second submission (network retry / duplicate)
    res2 = engine.submit_chunk(job_id, 0, records, checksum)
    assert res2["status"] == "ALREADY_COMMITTED"
    assert res2["idempotent"] is True

    # Counters must NOT be double-counted
    job = engine.get_job(job_id)
    assert job["processed_records"] == 3
    assert job["clean_records"] == 1
    assert job["review_records"] == 1
    assert job["quarantine_records"] == 1

    # Exactly 1 chunk record and 1 quarantine record in PostgreSQL
    conn = pg_conn_factory()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute("SELECT COUNT(*) FROM public.job_chunks WHERE job_id = %s;", (job_id,))
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT COUNT(*) FROM public.quarantine_vault WHERE job_id = %s;", (job_id,))
            assert cur.fetchone()[0] == 1
    finally:
        conn.close()


def test_pg_unique_constraint_enforcement(pg_conn_factory):
    """Verifies that PostgreSQL database-level unique constraint uq_job_chunk is strictly enforced."""
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job("student_evaluations", total_records=10, total_chunks=2)
    job_id = init_res["job_id"]

    conn = pg_conn_factory()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute("""
                INSERT INTO public.job_chunks (job_id, chunk_index, record_count, checksum, status)
                VALUES (%s, 0, 5, 'hash1', 'COMMITTED');
            """, (job_id,))
            conn.commit()

            # Attempting duplicate insert on same (job_id, chunk_index) must raise UniqueViolation
            with pytest.raises(psycopg2.errors.UniqueViolation):
                cur.execute("""
                    INSERT INTO public.job_chunks (job_id, chunk_index, record_count, checksum, status)
                    VALUES (%s, 0, 5, 'hash2', 'COMMITTED');
                """, (job_id,))
                conn.commit()
    finally:
        conn.close()


def test_pg_checksum_mismatch_conflict(pg_conn_factory):
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job("student_evaluations", total_records=1, total_chunks=1)
    job_id = init_res["job_id"]

    records = [{"student_id": "S1", "score": 90.0}]
    wrong_checksum = "a" * 64

    with pytest.raises(ChecksumMismatchError):
        engine.submit_chunk(job_id, 0, records, checksum=wrong_checksum)


def test_pg_out_of_order_chunks_and_checkpoints(pg_conn_factory):
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job("student_evaluations", total_records=30, total_chunks=3)
    job_id = init_res["job_id"]

    chunk0 = [{"student_id": f"S{i}", "score": 80.0} for i in range(10)]
    chunk1 = [{"student_id": f"S{i}", "score": 85.0} for i in range(10, 20)]
    chunk2 = [{"student_id": f"S{i}", "score": 90.0} for i in range(20, 30)]

    # Submit chunk 2 first
    engine.submit_chunk(job_id, 2, chunk2, compute_chunk_checksum(chunk2))
    cp1 = engine.get_checkpoints(job_id)
    assert cp1["committed_indices"] == [2]
    assert cp1["next_expected_chunk"] == 0
    assert cp1["is_complete"] is False

    # Submit chunk 0
    engine.submit_chunk(job_id, 0, chunk0, compute_chunk_checksum(chunk0))
    cp2 = engine.get_checkpoints(job_id)
    assert cp2["committed_indices"] == [0, 2]
    assert cp2["next_expected_chunk"] == 1
    assert cp2["is_complete"] is False

    # Submit chunk 1
    engine.submit_chunk(job_id, 1, chunk1, compute_chunk_checksum(chunk1))
    cp3 = engine.get_checkpoints(job_id)
    assert cp3["committed_indices"] == [0, 1, 2]
    assert cp3["next_expected_chunk"] == 3
    assert cp3["is_complete"] is True


def test_pg_missing_chunks_finalization_rejection(pg_conn_factory):
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job("student_evaluations", total_records=20, total_chunks=2)
    job_id = init_res["job_id"]

    chunk0 = [{"student_id": "S1", "score": 80.0}]
    engine.submit_chunk(job_id, 0, chunk0, compute_chunk_checksum(chunk0))

    # Chunk 1 is missing!
    with pytest.raises(MissingChunksError) as exc_info:
        engine.finalize_job(job_id)
    assert exc_info.value.missing_indices == [1]


def test_pg_cancellation_blocks_further_chunks(pg_conn_factory):
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job("student_evaluations", total_records=20, total_chunks=2)
    job_id = init_res["job_id"]

    engine.cancel_job(job_id, reason="User cancelled ETL run")
    job = engine.get_job(job_id)
    assert job["status"] == "CANCELLED"
    assert "User cancelled ETL run" in job["error_message"]

    records = [{"student_id": "S1", "score": 85.0}]
    with pytest.raises(JobStateError):
        engine.submit_chunk(job_id, 0, records, compute_chunk_checksum(records))


def test_pg_whitebox_rules_counter_and_stored_parity(pg_conn_factory):
    """
    Verifies that Clean, Review, and Quarantine counters match the actual
    stored records and established product rules on real PostgreSQL.
    Invariant: Total Processed == Clean + Review + Quarantine.
    """
    engine = AsyncJobEngine(pg_conn_factory)
    init_res = engine.init_job("student_evaluations", total_records=10, total_chunks=2)
    job_id = init_res["job_id"]

    # Chunk 0: 3 clean, 1 review, 1 quarantine
    chunk0 = [
        {"student_id": "C1", "score": 75.0, "study_hours": 10.0},
        {"student_id": "C2", "score": 80.0, "study_hours": 15.0},
        {"student_id": "C3", "score": 90.0, "study_hours": 20.0},
        {"student_id": "R1", "score": 85.0, "study_hours": 42.0},  # Review (>35h)
        {"student_id": "Q1", "score": 150.0, "study_hours": 10.0}, # Quarantine (>100)
    ]
    # Chunk 1: 2 clean, 1 review, 2 quarantine
    chunk1 = [
        {"student_id": "C4", "score": 60.0, "study_hours": 8.0},
        {"student_id": "C5", "score": 70.0, "study_hours": 12.0},
        {"student_id": "R2", "score": 95.0, "study_hours": 39.0},  # Review (>35h)
        {"student_id": "Q2", "score": None, "study_hours": 10.0},  # Quarantine (null)
        {"student_id": "Q3", "score": -20.0, "study_hours": 5.0},  # Quarantine (<0)
    ]

    engine.submit_chunk(job_id, 0, chunk0, compute_chunk_checksum(chunk0))
    engine.submit_chunk(job_id, 1, chunk1, compute_chunk_checksum(chunk1))

    final_job = engine.finalize_job(job_id)
    assert final_job["status"] == "SUCCEEDED"

    clean_count = final_job["clean_records"]
    review_count = final_job["review_records"]
    quarantine_count = final_job["quarantine_records"]
    total_processed = final_job["processed_records"]

    assert clean_count == 5
    assert review_count == 2
    assert quarantine_count == 3
    assert total_processed == 10
    # Strict Invariant: Clean + Review + Quarantine == Total Ingested
    assert clean_count + review_count + quarantine_count == total_processed

    # Verify physical row count in quarantine_vault table in PostgreSQL
    conn = pg_conn_factory()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute("SELECT COUNT(*) FROM public.quarantine_vault WHERE job_id = %s;", (job_id,))
            vault_count = cur.fetchone()[0]
            assert vault_count == quarantine_count == 3
    finally:
        conn.close()


def test_pg_concurrent_chunk_threads_safety(pg_conn_factory):
    """
    Submits chunks concurrently using multiple threads to test PostgreSQL transaction
    isolation and verify that concurrent updates to job_runs counters don't suffer lost updates.
    """
    engine = AsyncJobEngine(pg_conn_factory)
    num_chunks = 5
    records_per_chunk = 100
    total_records = num_chunks * records_per_chunk

    init_res = engine.init_job("student_evaluations", total_records=total_records, total_chunks=num_chunks)
    job_id = init_res["job_id"]

    chunks_data = []
    for c_idx in range(num_chunks):
        chunk_records = [
            {"student_id": f"S_{c_idx}_{i}", "score": 80.0, "study_hours": 10.0}
            for i in range(records_per_chunk)
        ]
        checksum = compute_chunk_checksum(chunk_records)
        chunks_data.append((c_idx, chunk_records, checksum))

    def _worker(item):
        c_idx, recs, csum = item
        return engine.submit_chunk(job_id, c_idx, recs, csum)

    # Submit all 5 chunks concurrently with 5 worker threads
    with ThreadPoolExecutor(max_workers=5) as executor:
        results = list(executor.map(_worker, chunks_data))

    assert len(results) == num_chunks
    for r in results:
        assert r["status"] == "COMMITTED"

    final_job = engine.finalize_job(job_id)
    assert final_job["status"] == "SUCCEEDED"
    assert final_job["processed_records"] == total_records
    assert final_job["clean_records"] == total_records
    assert final_job["quarantine_records"] == 0
    assert final_job["review_records"] == 0
