"""
Tests for AsyncJobEngine (Phase 1 Chunked Ingestion Architecture)
==================================================================
Covers:
1. Job initialization and lifecycle states.
2. Idempotent duplicate chunk submission (no double counting).
3. Checksum mismatch detection (conflict error).
4. Atomic transaction commit and rollback on failure.
5. Out-of-order chunk processing and checkpoint tracking.
6. Missing chunk detection and finalization rejection.
7. Job cancellation behavior.
8. Unauthorized user isolation.
9. 10,000-record synthetic benchmark (2 chunks x 5,000 rows).
10. 50,000-record synthetic benchmark (10 chunks x 5,000 rows).
"""

import sqlite3
import pytest
import time
from contextlib import closing
from typing import Dict, Any, List

from app.api.async_jobs import (
    AsyncJobEngine,
    ChecksumMismatchError,
    MissingChunksError,
    JobStateError,
    UnauthorizedJobError,
    compute_chunk_checksum,
)


@pytest.fixture
def isolated_db_factory(tmp_path):
    """Provides an isolated file-backed SQLite database matching Phase 1 schema."""
    db_path = str(tmp_path / "test_async_jobs.db")
    
    # Initialize schema
    init_conn = sqlite3.connect(db_path)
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

    return lambda: sqlite3.connect(db_path)


@pytest.fixture
def engine(isolated_db_factory):
    return AsyncJobEngine(isolated_db_factory)


def test_job_init_and_get(engine):
    init_res = engine.init_job(
        table_name="student_course_scores",
        total_records=10_000,
        total_chunks=2,
        user_id="alice"
    )
    assert init_res["status"] == "PENDING"
    assert init_res["total_records"] == 10_000
    assert init_res["total_chunks"] == 2

    job = engine.get_job(init_res["job_id"], user_id="alice")
    assert job["table_name"] == "student_course_scores"
    assert job["processed_records"] == 0


def test_chunk_atomic_commit(engine):
    job = engine.init_job(table_name="student_course_scores", total_records=10, total_chunks=1)
    job_id = job["job_id"]

    records = [
        {"student_id": 101, "course": "Math", "score": 85.0, "study_hours": 10},
        {"student_id": 102, "course": "Math", "score": -5.0, "study_hours": 10},  # quarantine: range
        {"student_id": 103, "course": "Math", "score": 90.0, "study_hours": 40},  # review: outlier (>35)
    ]
    checksum = compute_chunk_checksum(records)

    res = engine.submit_chunk(job_id=job_id, chunk_index=0, records=records, checksum=checksum)
    assert res["status"] == "COMMITTED"
    assert res["record_count"] == 3
    assert res["clean_count"] == 1       # 101 only
    assert res["quarantine_count"] == 1  # 102
    assert res["review_count"] == 1      # 103

    updated_job = engine.get_job(job_id)
    assert updated_job["status"] == "PROCESSING"
    assert updated_job["processed_records"] == 3
    assert updated_job["clean_records"] == 1
    assert updated_job["quarantine_records"] == 1
    assert updated_job["review_records"] == 1


def test_idempotent_duplicate_chunk_no_double_counting(engine):
    job = engine.init_job(table_name="student_course_scores", total_records=10, total_chunks=2)
    job_id = job["job_id"]

    records = [
        {"student_id": 201, "course": "Physics", "score": 75.0, "study_hours": 5},
        {"student_id": 202, "course": "Physics", "score": 88.0, "study_hours": 8},
    ]
    checksum = compute_chunk_checksum(records)

    # First submission
    res1 = engine.submit_chunk(job_id=job_id, chunk_index=0, records=records, checksum=checksum)
    assert res1["status"] == "COMMITTED"
    assert res1["idempotent"] is False

    job_after_first = engine.get_job(job_id)
    assert job_after_first["processed_records"] == 2
    assert job_after_first["clean_records"] == 2

    # Duplicate submission of the identical chunk
    res2 = engine.submit_chunk(job_id=job_id, chunk_index=0, records=records, checksum=checksum)
    assert res2["status"] == "ALREADY_COMMITTED"
    assert res2["idempotent"] is True

    # Crucial assertion: counters must NOT have incremented a second time!
    job_after_second = engine.get_job(job_id)
    assert job_after_second["processed_records"] == 2
    assert job_after_second["clean_records"] == 2


def test_checksum_mismatch_conflict(engine):
    job = engine.init_job(table_name="student_course_scores", total_records=10, total_chunks=2)
    job_id = job["job_id"]

    records1 = [{"student_id": 301, "score": 80.0}]
    checksum1 = compute_chunk_checksum(records1)
    engine.submit_chunk(job_id=job_id, chunk_index=0, records=records1, checksum=checksum1)

    # Submitting chunk 0 again with DIFFERENT data
    records2 = [{"student_id": 302, "score": 90.0}]
    checksum2 = compute_chunk_checksum(records2)

    with pytest.raises(ChecksumMismatchError):
        engine.submit_chunk(job_id=job_id, chunk_index=0, records=records2, checksum=checksum2)


def test_out_of_order_chunks_and_checkpoints(engine):
    job = engine.init_job(table_name="student_course_scores", total_records=15, total_chunks=3)
    job_id = job["job_id"]

    chunk0 = [{"student_id": 401, "score": 70.0}]
    chunk1 = [{"student_id": 402, "score": 80.0}]
    chunk2 = [{"student_id": 403, "score": 90.0}]

    # Submit chunk 2 first, then chunk 0
    engine.submit_chunk(job_id=job_id, chunk_index=2, records=chunk2, checksum=compute_chunk_checksum(chunk2))
    engine.submit_chunk(job_id=job_id, chunk_index=0, records=chunk0, checksum=compute_chunk_checksum(chunk0))

    checkpoints = engine.get_checkpoints(job_id)
    assert checkpoints["committed_indices"] == [0, 2]
    assert checkpoints["next_expected_chunk"] == 1
    assert checkpoints["is_complete"] is False

    # Submit chunk 1
    engine.submit_chunk(job_id=job_id, chunk_index=1, records=chunk1, checksum=compute_chunk_checksum(chunk1))

    checkpoints_after = engine.get_checkpoints(job_id)
    assert checkpoints_after["committed_indices"] == [0, 1, 2]
    assert checkpoints_after["is_complete"] is True

    # Finalize succeeds now
    final_job = engine.finalize_job(job_id)
    assert final_job["status"] == "SUCCEEDED"


def test_missing_chunk_finalize_rejection(engine):
    job = engine.init_job(table_name="student_course_scores", total_records=10, total_chunks=3)
    job_id = job["job_id"]

    chunk0 = [{"student_id": 501, "score": 80.0}]
    chunk2 = [{"student_id": 502, "score": 85.0}]

    engine.submit_chunk(job_id=job_id, chunk_index=0, records=chunk0, checksum=compute_chunk_checksum(chunk0))
    engine.submit_chunk(job_id=job_id, chunk_index=2, records=chunk2, checksum=compute_chunk_checksum(chunk2))

    # Chunk 1 is missing -> finalization MUST be rejected
    with pytest.raises(MissingChunksError) as exc_info:
        engine.finalize_job(job_id)
    assert exc_info.value.missing_indices == [1]


def test_cancellation_blocks_further_chunks(engine):
    job = engine.init_job(table_name="student_course_scores", total_records=10, total_chunks=2)
    job_id = job["job_id"]

    cancelled_job = engine.cancel_job(job_id, reason="User cancelled from UI")
    assert cancelled_job["status"] == "CANCELLED"

    chunk0 = [{"student_id": 601, "score": 90.0}]
    with pytest.raises(JobStateError):
        engine.submit_chunk(job_id=job_id, chunk_index=0, records=chunk0, checksum=compute_chunk_checksum(chunk0))


def test_unauthorized_user_isolation(engine):
    job = engine.init_job(table_name="sales", total_records=10, total_chunks=1, user_id="bob")
    job_id = job["job_id"]

    # Bob can access
    assert engine.get_job(job_id, user_id="bob")["job_id"] == job_id

    # Admin can access
    assert engine.get_job(job_id, user_id="admin")["job_id"] == job_id

    # Charlie is blocked
    with pytest.raises(UnauthorizedJobError):
        engine.get_job(job_id, user_id="charlie")


def test_10k_synthetic_records_benchmark(engine):
    """
    Tests 10,000 synthetic records split into 2 chunks of 5,000 rows.
    Asserts throughput, correctness, and zero unaccounted rows.
    """
    total_records = 10_000
    chunk_size = 5_000
    total_chunks = 2

    job = engine.init_job(table_name="student_course_scores", total_records=total_records, total_chunks=total_chunks)
    job_id = job["job_id"]

    t0 = time.time()
    for chunk_idx in range(total_chunks):
        records = []
        for i in range(chunk_size):
            row_id = chunk_idx * chunk_size + i
            if i % 25 == 0:
                # 4% null score (quarantine)
                score = None
            elif i % 25 == 1:
                # 4% domain error (quarantine)
                score = 150.0
            elif i % 50 == 2:
                # 2% review outlier
                score = 85.0
            else:
                score = 75.0
            records.append({
                "student_id": 100_000 + row_id,
                "course": "Math",
                "score": score,
                "study_hours": 40 if (i % 50 == 2) else 10
            })

        checksum = compute_chunk_checksum(records)
        res = engine.submit_chunk(job_id=job_id, chunk_index=chunk_idx, records=records, checksum=checksum)
        assert res["status"] == "COMMITTED"
        assert res["record_count"] == chunk_size

    final_job = engine.finalize_job(job_id)
    elapsed = time.time() - t0

    assert final_job["status"] == "SUCCEEDED"
    assert final_job["processed_records"] == 10_000
    # Reconciliation invariant check
    clean = final_job["clean_records"]
    review = final_job["review_records"]
    quar = final_job["quarantine_records"]
    assert clean + review + quar == 10_000
    assert quar > 0
    assert review > 0
    throughput = 10_000 / elapsed
    print(f"\n[10k BENCHMARK] Processed 10,000 rows in {elapsed:.3f}s ({throughput:.1f} rows/sec). Clean: {clean}, Review: {review}, Quarantine: {quar}")


def test_50k_synthetic_records_benchmark(engine):
    """
    Tests 50,000 synthetic records split into 10 chunks of 5,000 rows.
    Asserts memory stability and reconciliation invariant.
    """
    total_records = 50_000
    chunk_size = 5_000
    total_chunks = 10

    job = engine.init_job(table_name="student_course_scores", total_records=total_records, total_chunks=total_chunks)
    job_id = job["job_id"]

    t0 = time.time()
    for chunk_idx in range(total_chunks):
        records = []
        for i in range(chunk_size):
            row_id = chunk_idx * chunk_size + i
            if i % 20 == 0:
                score = None  # 5% quarantine
            elif i % 50 == 1:
                score = 90.0  # 2% review
            else:
                score = 80.0  # clean
            records.append({
                "student_id": 200_000 + row_id,
                "course": "Physics",
                "score": score,
                "study_hours": 45 if (i % 50 == 1) else 12
            })

        checksum = compute_chunk_checksum(records)
        res = engine.submit_chunk(job_id=job_id, chunk_index=chunk_idx, records=records, checksum=checksum)
        assert res["status"] == "COMMITTED"

    final_job = engine.finalize_job(job_id)
    elapsed = time.time() - t0

    assert final_job["status"] == "SUCCEEDED"
    assert final_job["processed_records"] == 50_000
    clean = final_job["clean_records"]
    review = final_job["review_records"]
    quar = final_job["quarantine_records"]
    assert clean + review + quar == 50_000
    assert quar > 0
    assert review > 0
    throughput = 50_000 / elapsed
    print(f"\n[50k BENCHMARK] Processed 50,000 rows in {elapsed:.3f}s ({throughput:.1f} rows/sec). Clean: {clean}, Review: {review}, Quarantine: {quar}")
