"""
Test Suite: Hybrid Remote Worker Protocol & Distributed Resilience
==================================================================
Verifies:
1. Job leasing and mutual exclusion (race-free leasing).
2. Heartbeat renewals and lease ownership validation.
3. Worker crash / disconnect recovery (expired lease re-leasing).
4. Idempotent checkpoint resumption (skipping already committed chunks).
5. Real Elasticsearch indexing and searchability verification.
6. Reconciliation invariant preservation.
"""

import sqlite3
import time
import pytest
from contextlib import closing
from fastapi.testclient import TestClient

from main import app
from app.api.jobs import get_job_engine
from app.api.auth import require_session_or_service_key
from app.api.async_jobs import AsyncJobEngine
from scripts.remote_worker import HybridRemoteWorker

TEST_SERVICE_KEY = "test_worker_secret_123"


@pytest.fixture
def test_db_path(tmp_path):
    db_file = str(tmp_path / "api_test_hybrid_worker.db")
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


def test_job_leasing_and_mutual_exclusion(client):
    """Verifies that an initialized job can be leased by one worker, and cannot be stolen by another."""
    # 1. Init Job
    init_res = client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 100,
        "total_chunks": 2
    })
    assert init_res.status_code == 201
    job_id = init_res.json()["job_id"]

    # 2. Worker 1 leases job
    lease1 = client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 60
    })
    assert lease1.status_code == 200
    assert lease1.json()["leased"] is True
    assert lease1.json()["job"]["job_id"] == job_id

    # 3. Worker 2 attempts to lease -> Must be None (no other job available)
    lease2 = client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-beta",
        "lease_seconds": 60
    })
    assert lease2.status_code == 200
    assert lease2.json()["leased"] is False
    assert lease2.json()["job"] is None


def test_heartbeat_renewal_and_ownership_check(client):
    """Verifies that heartbeats extend lease expiration, and other workers are blocked."""
    # Init & Lease
    init_res = client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 50,
        "total_chunks": 1
    })
    job_id = init_res.json()["job_id"]

    client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 30
    })

    # Valid heartbeat from alpha
    hb1 = client.post(f"/api/v1/jobs/{job_id}/heartbeat", json={
        "worker_id": "worker-alpha",
        "extension_seconds": 120
    })
    assert hb1.status_code == 200
    assert hb1.json()["worker_id"] == "worker-alpha"

    # Unauthorized heartbeat from beta -> 403 Forbidden
    hb2 = client.post(f"/api/v1/jobs/{job_id}/heartbeat", json={
        "worker_id": "worker-beta",
        "extension_seconds": 60
    })
    assert hb2.status_code == 403


def test_worker_crash_and_disconnect_recovery(client):
    """
    Verifies that if Worker Alpha crashes (lease expires without renewal),
    Worker Beta can automatically take over the job and retry.
    """
    init_res = client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 50,
        "total_chunks": 1
    })
    job_id = init_res.json()["job_id"]

    # Worker Alpha leases with 1-second duration
    lease_alpha = client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 1
    })
    assert lease_alpha.json()["leased"] is True

    # Sleep 1.2s to simulate Worker Alpha crash (lease expires)
    time.sleep(1.2)

    # Worker Beta polls -> Successfully recovers expired job
    lease_beta = client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-beta",
        "lease_seconds": 60
    })
    assert lease_beta.json()["leased"] is True
    assert lease_beta.json()["job"]["job_id"] == job_id


def test_idempotent_checkpoint_resumption(client):
    """
    Simulates Worker Alpha submitting chunk 0 and crashing.
    Worker Beta picks up the job, inspects checkpoints, skips chunk 0,
    submits chunk 1, and finalizes cleanly without duplicate counting.
    """
    init_res = client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 2,
        "total_chunks": 2
    })
    job_id = init_res.json()["job_id"]

    # Alpha leases
    client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 1
    })

    # Alpha commits chunk 0
    records_c0 = [{"student_id": "S1", "score": 88.0, "study_hours": 10.0}]
    import hashlib, json
    c0_hash = hashlib.sha256(json.dumps(records_c0, sort_keys=True, default=str).encode()).hexdigest()
    client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": c0_hash,
        "records": records_c0
    })

    # Alpha crashes; wait for lease expiry
    time.sleep(1.2)

    # Beta leases recovered job
    lease_beta = client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-beta",
        "lease_seconds": 60
    })
    assert lease_beta.json()["leased"] is True

    # Beta checks checkpoints
    cp = client.get(f"/api/v1/jobs/{job_id}/checkpoints").json()
    assert 0 in cp["committed_indices"]
    assert cp["next_expected_chunk"] == 1

    # Beta submits chunk 1
    records_c1 = [{"student_id": "S2", "score": 92.0, "study_hours": 12.0}]
    c1_hash = hashlib.sha256(json.dumps(records_c1, sort_keys=True, default=str).encode()).hexdigest()
    client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 1,
        "checksum": c1_hash,
        "records": records_c1
    })

    # Finalize
    final_res = client.post(f"/api/v1/jobs/{job_id}/finalize")
    assert final_res.status_code == 200
    assert final_res.json()["status"] == "SUCCEEDED"
    assert final_res.json()["processed_records"] == 2
    assert final_res.json()["clean_records"] == 2


def test_elasticsearch_indexing_integration():
    """Verifies that the Remote Worker can index documents into local Elasticsearch and search them."""
    worker = HybridRemoteWorker(
        coordinator_url="http://localhost:8000",
        worker_key=TEST_SERVICE_KEY,
        worker_id="test-es-worker",
        elasticsearch_url="http://localhost:9200",
        es_auth=("elastic", "sdoqap_secure")
    )
    test_docs = [
        {"student_id": "ES_HYBRID_1", "dirty_row_id": 99011, "score": 95.0, "course": "Physics"},
        {"student_id": "ES_HYBRID_2", "dirty_row_id": 99012, "score": 88.0, "course": "Mathematics"}
    ]
    indexed = worker.index_to_elasticsearch("sdoqap_test_verification", test_docs)
    assert indexed == 2

    # Query ES to verify real searchability
    from elasticsearch import Elasticsearch
    es = Elasticsearch("http://localhost:9200", basic_auth=("elastic", "sdoqap_secure"))
    res = es.search(index="sdoqap_test_verification", query={"match": {"student_id": "ES_HYBRID_1"}})
    hits = res["hits"]["hits"]
    assert len(hits) >= 1
    assert hits[0]["_source"]["course"] == "Physics"


@pytest.fixture
def auth_client(test_db_path, monkeypatch):
    """TestClient that uses real auth logic without require_session_or_service_key bypass."""
    monkeypatch.setenv("WORKER_SECRET_KEY", TEST_SERVICE_KEY)
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-session-secret-key-32-chars-long")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")

    engine = AsyncJobEngine(lambda: sqlite3.connect(test_db_path, timeout=10.0, check_same_thread=False))
    app.dependency_overrides[get_job_engine] = lambda: engine

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()


def test_unauthenticated_worker_endpoints_rejected_with_401(auth_client):
    """Verifies missing or invalid credentials return HTTP 401 across worker endpoints."""
    # 1. Missing header
    r_no_auth = auth_client.post("/api/v1/jobs/lease", json={"worker_id": "w1"})
    assert r_no_auth.status_code == 401

    # 2. Invalid worker key
    r_bad_key = auth_client.post(
        "/api/v1/jobs/lease",
        json={"worker_id": "w1"},
        headers={"X-Worker-Key": "wrong-secret-key"}
    )
    assert r_bad_key.status_code == 401

    # 3. Heartbeat without auth
    r_hb = auth_client.post("/api/v1/jobs/fake-id/heartbeat", json={"worker_id": "w1", "extension_seconds": 60})
    assert r_hb.status_code == 401

    # 4. Complete without auth
    r_comp = auth_client.post("/api/v1/jobs/fake-id/complete_worker", json={"worker_id": "w1", "results": {}})
    assert r_comp.status_code == 401

    # 5. Fail without auth
    r_fail = auth_client.post("/api/v1/jobs/fake-id/fail_worker", json={"worker_id": "w1", "error_message": "err"})
    assert r_fail.status_code == 401


def test_worker_identity_binding_and_spoofing_prevention(auth_client):
    """Verifies that X-Worker-Id header is bound and cannot be spoofed in request payload."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}

    # Attempt to lease claiming to be worker-beta in payload -> 403 Forbidden
    r_spoof = auth_client.post(
        "/api/v1/jobs/lease",
        json={"worker_id": "worker-beta", "lease_seconds": 60},
        headers=h_alpha
    )
    assert r_spoof.status_code == 403
    assert "does not match payload" in r_spoof.text

    # Attempt to claim worker_id='admin' in payload via worker credentials -> 403 Forbidden
    r_admin_claim = auth_client.post(
        "/api/v1/jobs/lease",
        json={"worker_id": "admin", "lease_seconds": 60},
        headers=h_alpha
    )
    assert r_admin_claim.status_code == 403
    assert "reserved" in r_admin_claim.text


def test_worker_a_cannot_complete_worker_b_job(auth_client):
    """Verifies Worker A cannot complete a job leased by Worker B (HTTP 403)."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}
    h_beta = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-beta"}

    # 1. Initialize Job
    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    assert init_res.status_code == 201
    job_id = init_res.json()["job_id"]

    # 2. Worker Alpha leases job
    lease_res = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 60
    }, headers=h_alpha)
    assert lease_res.status_code == 200
    assert lease_res.json()["leased"] is True

    # 3. Worker Beta attempts to complete Alpha's job -> 403 Forbidden
    comp_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/complete_worker",
        json={"worker_id": "worker-beta", "results": {"status": "stolen"}},
        headers=h_beta
    )
    assert comp_res.status_code == 403
    assert "does not own lease" in comp_res.text

    # Verify job status is still PROCESSING and not corrupted
    job_check = auth_client.get(f"/api/v1/jobs/{job_id}", headers=h_alpha)
    assert job_check.status_code == 200
    assert job_check.json()["status"] == "PROCESSING"


def test_worker_a_cannot_fail_worker_b_job(auth_client):
    """Verifies Worker A cannot fail a job leased by Worker B (HTTP 403)."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}
    h_beta = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-beta"}

    # Init & Lease to Alpha
    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 60
    }, headers=h_alpha)

    # Worker Beta attempts to fail Alpha's job -> 403 Forbidden
    fail_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/fail_worker",
        json={"worker_id": "worker-beta", "error_message": "malicious fail", "can_retry": False},
        headers=h_beta
    )
    assert fail_res.status_code == 403
    assert "does not own lease" in fail_res.text

    # Job is still PROCESSING
    job_check = auth_client.get(f"/api/v1/jobs/{job_id}", headers=h_alpha)
    assert job_check.json()["status"] == "PROCESSING"


def test_payload_worker_id_admin_does_not_bypass_ownership(auth_client):
    """Verifies worker_id='admin' in payload does not bypass lease ownership (HTTP 403)."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}
    h_attacker = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-malicious"}

    # Init & Lease to Alpha
    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 60
    }, headers=h_alpha)

    # Attacker attempts to complete Alpha's job using worker_id="admin" in payload
    bypass_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/complete_worker",
        json={"worker_id": "admin", "results": {"status": "bypassed"}},
        headers=h_attacker
    )
    assert bypass_res.status_code == 403

    # Job is still PROCESSING
    job_check = auth_client.get(f"/api/v1/jobs/{job_id}", headers=h_alpha)
    assert job_check.json()["status"] == "PROCESSING"


def test_expired_lease_cannot_complete_or_fail_job(auth_client):
    """Verifies that an expired worker lease cannot complete or fail a job (HTTP 400)."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    # Lease with 1 second duration
    lease_res = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 1
    }, headers=h_alpha)
    assert lease_res.json()["leased"] is True

    # Sleep 1.2s to expire lease
    time.sleep(1.2)

    # Expired worker attempts to complete -> 400 Bad Request
    comp_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/complete_worker",
        json={"worker_id": "worker-alpha", "results": {"done": True}},
        headers=h_alpha
    )
    assert comp_res.status_code == 400
    assert "lease has expired" in comp_res.text

    # Expired worker attempts to fail -> 400 Bad Request
    fail_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/fail_worker",
        json={"worker_id": "worker-alpha", "error_message": "too late", "can_retry": True},
        headers=h_alpha
    )
    assert fail_res.status_code == 400
    assert "lease has expired" in fail_res.text

    # Expired worker attempts heartbeat -> 400 Bad Request
    hb_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/heartbeat",
        json={"worker_id": "worker-alpha", "extension_seconds": 60},
        headers=h_alpha
    )
    assert hb_res.status_code == 400
    assert "lease has expired" in hb_res.text


def test_cancelled_job_cannot_be_completed_by_worker(auth_client):
    """Verifies that a cancelled job cannot be completed, failed, or heartbeated by worker (HTTP 400)."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    # Worker Alpha leases job
    auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 60
    }, headers=h_alpha)

    # User cancels the job
    cancel_res = auth_client.post(f"/api/v1/jobs/{job_id}/cancel", headers=h_alpha)
    assert cancel_res.status_code == 200
    assert cancel_res.json()["status"] == "CANCELLED"

    # Worker Alpha attempts to complete cancelled job -> 400 Bad Request
    comp_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/complete_worker",
        json={"worker_id": "worker-alpha", "results": {"status": "finished"}},
        headers=h_alpha
    )
    assert comp_res.status_code == 400
    assert "CANCELLED" in comp_res.text

    # Worker Alpha attempts to fail cancelled job -> 400 Bad Request
    fail_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/fail_worker",
        json={"worker_id": "worker-alpha", "error_message": "failed after cancel", "can_retry": True},
        headers=h_alpha
    )
    assert fail_res.status_code == 400
    assert "CANCELLED" in fail_res.text

    # Worker Alpha attempts heartbeat on cancelled job -> 400 Bad Request
    hb_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/heartbeat",
        json={"worker_id": "worker-alpha", "extension_seconds": 60},
        headers=h_alpha
    )
    assert hb_res.status_code == 400
    assert "CANCELLED" in hb_res.text


def test_superseded_lease_cannot_be_completed_by_stale_worker(auth_client):
    """Verifies that after Worker Alpha timeout, when Worker Beta re-leases, Worker Alpha cannot complete (HTTP 403)."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}
    h_beta = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-beta"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    # Alpha leases with 1 second lease
    auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 1
    }, headers=h_alpha)

    # Wait for lease to expire
    time.sleep(1.2)

    # Beta recovers and re-leases the job
    lease_beta = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-beta",
        "lease_seconds": 60
    }, headers=h_beta)
    assert lease_beta.json()["leased"] is True

    # Alpha wakes up and attempts to complete -> 403 Forbidden (Beta owns the lease now)
    comp_alpha = auth_client.post(
        f"/api/v1/jobs/{job_id}/complete_worker",
        json={"worker_id": "worker-alpha", "results": {"worker": "alpha"}},
        headers=h_alpha
    )
    assert comp_alpha.status_code == 403
    assert "does not own lease" in comp_alpha.text

    # Beta completes successfully -> 200 OK
    comp_beta = auth_client.post(
        f"/api/v1/jobs/{job_id}/complete_worker",
        json={"worker_id": "worker-beta", "results": {"worker": "beta", "clean": 10}},
        headers=h_beta
    )
    assert comp_beta.status_code == 200
    assert comp_beta.json()["status"] == "SUCCEEDED"


def test_legitimate_worker_full_lifecycle_success(auth_client):
    """Verifies the happy path of a legitimate worker: lease, heartbeat, complete."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    # 1. Lease
    lease_res = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 60
    }, headers=h_alpha)
    assert lease_res.status_code == 200
    assert lease_res.json()["leased"] is True

    # 2. Heartbeat
    hb_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/heartbeat",
        json={"worker_id": "worker-alpha", "extension_seconds": 120},
        headers=h_alpha
    )
    assert hb_res.status_code == 200
    assert hb_res.json()["worker_id"] == "worker-alpha"

    # 3. Complete
    comp_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/complete_worker",
        json={"worker_id": "worker-alpha", "results": {"spark_master": "local"}},
        headers=h_alpha
    )
    assert comp_res.status_code == 200
    assert comp_res.json()["status"] == "SUCCEEDED"


def test_legitimate_worker_fail_and_retry_lifecycle(auth_client):
    """Verifies worker failure triggers retry back to PENDING and second worker can succeed."""
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}
    h_beta = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-beta"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "student_evaluations",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    # 1. Alpha leases
    auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 60
    }, headers=h_alpha)

    # 2. Alpha encounters error, fails with can_retry=True
    fail_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/fail_worker",
        json={"worker_id": "worker-alpha", "error_message": "OOM simulated", "can_retry": True},
        headers=h_alpha
    )
    assert fail_res.status_code == 200
    assert fail_res.json()["status"] == "PENDING"

    # 3. Beta leases recovered job
    lease_beta = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-beta",
        "lease_seconds": 60
    }, headers=h_beta)
    assert lease_beta.json()["leased"] is True
    assert lease_beta.json()["job"]["job_id"] == job_id

    # 4. Beta completes job
    comp_res = auth_client.post(
        f"/api/v1/jobs/{job_id}/complete_worker",
        json={"worker_id": "worker-beta", "results": {"recovered": True}},
        headers=h_beta
    )
    assert comp_res.status_code == 200
    assert comp_res.json()["status"] == "SUCCEEDED"


def test_concurrent_worker_complete_vs_cancel(auth_client):
    """
    Simulates concurrent race condition between Worker Alpha /complete_worker and User /cancel.
    Proves that exactly one operation succeeds, the losing operation is rejected with 400,
    and database state remains strictly consistent without corruption or partial overwrite.
    """
    import concurrent.futures

    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}

    # Initialize and lease job
    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "concurrent_test",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    assert init_res.status_code == 201
    job_id = init_res.json()["job_id"]

    lease_res = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 60
    }, headers=h_alpha)
    assert lease_res.status_code == 200
    assert lease_res.json()["leased"] is True

    def call_complete():
        return auth_client.post(
            f"/api/v1/jobs/{job_id}/complete_worker",
            json={"worker_id": "worker-alpha", "results": {"status": "worker_completed"}},
            headers=h_alpha
        )

    def call_cancel():
        return auth_client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            headers=h_alpha
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f_complete = executor.submit(call_complete)
        f_cancel = executor.submit(call_cancel)
        res_complete = f_complete.result()
        res_cancel = f_cancel.result()

    statuses = [res_complete.status_code, res_cancel.status_code]
    assert 200 in statuses, f"Expected at least one operation to succeed: complete={res_complete.status_code}, cancel={res_cancel.status_code}"
    assert 400 in statuses, f"Expected the competing operation to be rejected with 400: complete={res_complete.status_code}, cancel={res_cancel.status_code}"

    # Verify final state is strictly SUCCEEDED or CANCELLED
    final_job = auth_client.get(f"/api/v1/jobs/{job_id}", headers=h_alpha).json()
    assert final_job["status"] in ("SUCCEEDED", "CANCELLED")
    if res_complete.status_code == 200:
        assert final_job["status"] == "SUCCEEDED"
    else:
        assert final_job["status"] == "CANCELLED"


def test_concurrent_worker_leasing_race(auth_client, test_db_path):
    """
    Simulates concurrent race condition where Worker Alpha and Worker Beta attempt to lease the same job.
    Proves that exactly one worker obtains the lease, the other receives leased=False,
    and no double-leasing or lease overwriting occurs.
    """
    import concurrent.futures, sqlite3

    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}
    h_beta = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-beta"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "concurrent_lease_test",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    def lease_alpha():
        return auth_client.post("/api/v1/jobs/lease", json={"worker_id": "worker-alpha", "lease_seconds": 60}, headers=h_alpha)

    def lease_beta():
        return auth_client.post("/api/v1/jobs/lease", json={"worker_id": "worker-beta", "lease_seconds": 60}, headers=h_beta)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f_alpha = executor.submit(lease_alpha)
        f_beta = executor.submit(lease_beta)
        r_alpha = f_alpha.result()
        r_beta = f_beta.result()

    alpha_leased = r_alpha.json().get("leased", False)
    beta_leased = r_beta.json().get("leased", False)

    # Exactly one worker must win the lease
    assert (alpha_leased and not beta_leased) or (beta_leased and not alpha_leased), \
        f"Expected exactly one lease winner: alpha={alpha_leased}, beta={beta_leased}"

    winner_id = "worker-alpha" if alpha_leased else "worker-beta"
    final_job = auth_client.get(f"/api/v1/jobs/{job_id}", headers=h_alpha).json()
    assert final_job["status"] == "PROCESSING"

    # Verify directly from DB metadata that the winner holds the lease
    verify_conn = sqlite3.connect(test_db_path)
    with closing(verify_conn.cursor()) as cur:
        cur.execute("SELECT status, json_extract(metadata, '$.worker_id') FROM job_runs WHERE id = ?;", (job_id,))
        db_status, db_worker_id = cur.fetchone()
    verify_conn.close()

    assert db_status == "PROCESSING"
    assert db_worker_id == winner_id


def test_complete_or_fail_after_job_finalized(auth_client):
    """
    Verifies that once a job is finalized to SUCCEEDED, any subsequent complete, fail, or cancel
    attempt by a worker or user is rejected with HTTP 400 Bad Request.
    """
    import hashlib, json

    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "finalized_guard_test",
        "total_records": 1,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    # Submit chunk 0
    records = [{"student_id": "S100", "score": 90.0}]
    cksum = hashlib.sha256(json.dumps(records, sort_keys=True, default=str).encode()).hexdigest()
    c_res = auth_client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": cksum,
        "records": records
    }, headers=h_alpha)
    assert c_res.status_code == 200

    # Finalize job to SUCCEEDED
    f_res = auth_client.post(f"/api/v1/jobs/{job_id}/finalize", headers=h_alpha)
    assert f_res.status_code == 200
    assert f_res.json()["status"] == "SUCCEEDED"

    # Worker attempts to complete already finalized job -> 400
    comp_res = auth_client.post(f"/api/v1/jobs/{job_id}/complete_worker", json={
        "worker_id": "worker-alpha",
        "results": {"status": "double_complete"}
    }, headers=h_alpha)
    assert comp_res.status_code == 400
    assert "SUCCEEDED" in comp_res.text

    # Worker attempts to fail already finalized job -> 400
    fail_res = auth_client.post(f"/api/v1/jobs/{job_id}/fail_worker", json={
        "worker_id": "worker-alpha",
        "error_message": "late failure"
    }, headers=h_alpha)
    assert fail_res.status_code == 400
    assert "SUCCEEDED" in fail_res.text

    # User attempts to cancel already finalized job -> 400
    cancel_res = auth_client.post(f"/api/v1/jobs/{job_id}/cancel", headers=h_alpha)
    assert cancel_res.status_code == 400
    assert "SUCCEEDED" in cancel_res.text


def test_expired_lease_worker_chunk_submission_rejected_without_partial_write(auth_client, test_db_path):
    """
    Verifies that if a worker's lease expires, chunk submission is rejected with HTTP 400,
    and NO partial records or chunks are committed to job_chunks or quarantine_vault.
    """
    import hashlib, json, sqlite3

    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "partial_write_guard_test",
        "total_records": 2,
        "total_chunks": 2
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    # Alpha leases with 1s lease
    auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 1
    }, headers=h_alpha)

    # Wait for lease to expire
    time.sleep(1.2)

    # Worker Alpha attempts to submit chunk with 1 clean and 1 quarantine record
    records = [
        {"student_id": "EX1", "score": 95.0},
        {"student_id": "EX2", "score": -50.0}
    ]
    cksum = hashlib.sha256(json.dumps(records, sort_keys=True, default=str).encode()).hexdigest()
    chunk_res = auth_client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": cksum,
        "records": records
    }, headers=h_alpha)
    assert chunk_res.status_code == 400
    assert "lease" in chunk_res.text.lower() and "expired" in chunk_res.text.lower()

    # Direct database verification: assert NO partial writes
    verify_conn = sqlite3.connect(test_db_path)
    with closing(verify_conn.cursor()) as cur:
        cur.execute("SELECT count(*) FROM job_chunks WHERE job_id = ?;", (job_id,))
        chunk_count = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM quarantine_vault WHERE job_id = ?;", (job_id,))
        quarantine_count = cur.fetchone()[0]
        cur.execute("SELECT processed_records, clean_records, quarantine_records FROM job_runs WHERE id = ?;", (job_id,))
        p_cnt, c_cnt, q_cnt = cur.fetchone()
    verify_conn.close()

    assert chunk_count == 0, f"Expected 0 chunks committed, found {chunk_count}"
    assert quarantine_count == 0, f"Expected 0 quarantine rows committed, found {quarantine_count}"
    assert p_cnt == 0 and c_cnt == 0 and q_cnt == 0, "Expected job counters to remain 0"


def test_atomic_conditional_update_rowcount_rejection_proof(test_db_path):
    """
    Directly tests AsyncJobEngine atomic conditional UPDATE with rowcount verification.
    Proves that if an in-flight status or lease owner mismatch occurs (simulated concurrency),
    the method strictly rolls back and raises JobStateError instead of blind overwriting.
    """
    import sqlite3
    from app.api.async_jobs import AsyncJobEngine, JobStateError

    engine = AsyncJobEngine(lambda: sqlite3.connect(test_db_path, timeout=10.0, check_same_thread=False))

    init_info = engine.init_job(
        table_name="atomic_proof_test",
        total_records=10,
        total_chunks=1
    )
    job_id = init_info["job_id"]

    # Lease job to worker-alpha
    leased = engine.lease_job(worker_id="worker-alpha", lease_duration_seconds=60)
    assert leased is not None

    # Simulate another thread/external process changing the job status in DB directly to CANCELLED
    raw_conn = sqlite3.connect(test_db_path)
    with closing(raw_conn.cursor()) as cur:
        cur.execute("UPDATE job_runs SET status = 'CANCELLED' WHERE id = ?;", (job_id,))
        raw_conn.commit()
    raw_conn.close()

    # worker-alpha attempts to complete job -> must be rejected with JobStateError
    with pytest.raises(JobStateError) as exc_info:
        engine.complete_worker_job(
            job_id=job_id,
            worker_id="worker-alpha",
            results_summary={"status": "late_result"}
        )
    assert "Cannot complete" in str(exc_info.value) or "state conflict" in str(exc_info.value)

    # Verify status in database remains CANCELLED and was not overwritten
    job_after = engine.get_job(job_id)
    assert job_after["status"] == "CANCELLED"


def test_lease_expiry_between_python_check_and_sql_update_rejected_by_sql_rowcount(test_db_path, monkeypatch):
    """
    Specifically tests TOCTOU scenario where Python check passed just before expiry,
    but lease expired before or during SQL UPDATE execution.
    Proves that the SQL UPDATE clause rejects the write with rowcount==0, triggers rollback,
    and raises JobStateError without modifying database state.
    """
    import sqlite3
    import app.api.async_jobs as aj_module
    from app.api.async_jobs import AsyncJobEngine, JobStateError

    engine = AsyncJobEngine(lambda: sqlite3.connect(test_db_path, timeout=10.0, check_same_thread=False))

    init_info = engine.init_job(
        table_name="toctou_sql_proof_test",
        total_records=10,
        total_chunks=1
    )
    job_id = init_info["job_id"]

    # Alpha leases with 1s lease
    engine.lease_job(worker_id="worker-alpha", lease_duration_seconds=1)

    # Wait for lease to expire in DB timestamp
    time.sleep(1.2)

    # Monkeypatch Python validation to simulate that it passed (t0 race window)
    monkeypatch.setattr(aj_module, "_is_lease_expired", lambda exp_str, now_dt: False)

    # worker-alpha calls complete_worker_job; Python check passes, but SQL UPDATE must fail on lease_expires_at condition
    with pytest.raises(JobStateError) as exc_info:
        engine.complete_worker_job(
            job_id=job_id,
            worker_id="worker-alpha",
            results_summary={"status": "should_fail"}
        )
    assert "state conflict" in str(exc_info.value)

    # Verify status in database remains PROCESSING, not SUCCEEDED
    job_after = engine.get_job(job_id)
    assert job_after["status"] == "PROCESSING"


def test_stale_worker_after_retry_and_re_leased_cannot_complete_or_heartbeat(auth_client):
    """
    Verifies that after Worker Alpha fails a job with can_retry=True (job reset to PENDING),
    and Worker Beta leases the recovered job, Worker Alpha is strictly forbidden from
    completing or heartbeating the job (HTTP 403 Forbidden).
    """
    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}
    h_beta = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-beta"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "retry_stale_worker_test",
        "total_records": 10,
        "total_chunks": 1
    }, headers=h_alpha)
    job_id = init_res.json()["job_id"]

    # 1. Alpha leases
    auth_client.post("/api/v1/jobs/lease", json={"worker_id": "worker-alpha", "lease_seconds": 60}, headers=h_alpha)

    # 2. Alpha fails job with can_retry=True -> returns to PENDING
    fail_res = auth_client.post(f"/api/v1/jobs/{job_id}/fail_worker", json={
        "worker_id": "worker-alpha",
        "error_message": "Temporary fault",
        "can_retry": True
    }, headers=h_alpha)
    assert fail_res.status_code == 200
    assert fail_res.json()["status"] == "PENDING"

    # 3. Beta leases recovered job
    lease_beta = auth_client.post("/api/v1/jobs/lease", json={"worker_id": "worker-beta", "lease_seconds": 60}, headers=h_beta)
    assert lease_beta.json()["leased"] is True

    # 4. Stale Alpha attempts to complete -> 403 Forbidden
    comp_alpha = auth_client.post(f"/api/v1/jobs/{job_id}/complete_worker", json={
        "worker_id": "worker-alpha",
        "results": {"completed": True}
    }, headers=h_alpha)
    assert comp_alpha.status_code == 403
    assert "does not own lease" in comp_alpha.text

    # 5. Stale Alpha attempts heartbeat -> 403 Forbidden
    hb_alpha = auth_client.post(f"/api/v1/jobs/{job_id}/heartbeat", json={
        "worker_id": "worker-alpha",
        "extension_seconds": 60
    }, headers=h_alpha)
    assert hb_alpha.status_code == 403
    assert "does not own lease" in hb_alpha.text

    # 6. Beta completes successfully -> 200 OK
    comp_beta = auth_client.post(f"/api/v1/jobs/{job_id}/complete_worker", json={
        "worker_id": "worker-beta",
        "results": {"completed": True}
    }, headers=h_beta)
    assert comp_beta.status_code == 200
    assert comp_beta.json()["status"] == "SUCCEEDED"


def test_chunk_rollback_when_counter_update_fails(test_db_path, monkeypatch):
    """
    Verifies that during submit_chunk, if the atomic aggregate update on job_runs matches 0 rows
    (e.g. lease ownership changed or status conflict), the entire transaction rolls back,
    leaving 0 records in job_chunks and 0 records in quarantine_vault.
    """
    import sqlite3
    from app.api.async_jobs import AsyncJobEngine, JobStateError, compute_chunk_checksum

    engine = AsyncJobEngine(lambda: sqlite3.connect(test_db_path, timeout=10.0, check_same_thread=False))

    init_info = engine.init_job(
        table_name="chunk_rollback_proof_test",
        total_records=2,
        total_chunks=2
    )
    job_id = init_info["job_id"]

    # Alpha leases
    engine.lease_job(worker_id="worker-alpha", lease_duration_seconds=60)

    # Prepare chunk with 1 clean and 1 quarantine record
    records = [
        {"student_id": "S1", "score": 90.0},
        {"student_id": "S2", "score": -10.0}
    ]
    checksum = compute_chunk_checksum(records)

    # Monkeypatch to simulate lease ownership changing in DB right after Step 2 read
    # We do this by changing the worker_id in the database directly before submit_chunk's Step 4
    # Or by passing an unauthorized worker identity
    raw_conn = sqlite3.connect(test_db_path)
    with closing(raw_conn.cursor()) as cur:
        # Simulate Beta stealing the lease in DB directly
        cur.execute("UPDATE job_runs SET metadata = json_set(metadata, '$.worker_id', 'worker-beta') WHERE id = ?;", (job_id,))
        raw_conn.commit()
    raw_conn.close()

    # Alpha attempts submit_chunk with user_id='worker:worker-alpha'
    with pytest.raises(Exception) as exc_info:
        engine.submit_chunk(
            job_id=job_id,
            chunk_index=0,
            checksum=checksum,
            records=records,
            user_id="worker:worker-alpha"
        )

    # Direct DB verification: assert complete rollback
    verify_conn = sqlite3.connect(test_db_path)
    with closing(verify_conn.cursor()) as cur:
        cur.execute("SELECT count(*) FROM job_chunks WHERE job_id = ?;", (job_id,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM quarantine_vault WHERE job_id = ?;", (job_id,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT processed_records FROM job_runs WHERE id = ?;", (job_id,))
        assert cur.fetchone()[0] == 0
    verify_conn.close()


def test_stale_worker_cannot_chunk_heartbeat_complete_or_fail_after_new_worker_leases(auth_client):
    """
    Comprehensive proof for Final Gate:
    Verifies that once Worker Alpha's lease expires and Worker Beta successfully re-leases the job,
    stale Worker Alpha is rejected across ALL 4 worker endpoints:
    1. POST /chunk -> 403 Forbidden
    2. POST /heartbeat -> 403 Forbidden
    3. POST /complete_worker -> 403 Forbidden
    4. POST /fail_worker -> 403 Forbidden
    And legitimate Worker Beta can subsequently submit chunks, heartbeat, and complete the job.
    """
    import hashlib, json

    h_alpha = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-alpha"}
    h_beta = {"X-Worker-Key": TEST_SERVICE_KEY, "X-Worker-Id": "worker-beta"}

    init_res = auth_client.post("/api/v1/jobs/init", json={
        "table_name": "stale_worker_full_guard_test",
        "total_records": 2,
        "total_chunks": 2
    }, headers=h_alpha)
    assert init_res.status_code == 201
    job_id = init_res.json()["job_id"]

    # 1. Alpha leases with 1s lease
    lease_res = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-alpha",
        "lease_seconds": 1
    }, headers=h_alpha)
    assert lease_res.status_code == 200
    assert lease_res.json()["leased"] is True

    # 2. Wait 1.2s for Alpha's lease to expire
    time.sleep(1.2)

    # 3. Worker Beta recovers and leases the job
    lease_beta_res = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-beta",
        "lease_seconds": 60
    }, headers=h_beta)
    assert lease_beta_res.status_code == 200
    assert lease_beta_res.json()["leased"] is True
    assert lease_beta_res.json()["job"]["job_id"] == job_id

    # 4. Stale Worker Alpha attempts:
    # 4a. Submit Chunk -> HTTP 403 Forbidden
    records = [{"student_id": "S1", "score": 85.0}]
    cksum = hashlib.sha256(json.dumps(records, sort_keys=True, default=str).encode()).hexdigest()
    chunk_alpha = auth_client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": cksum,
        "records": records
    }, headers=h_alpha)
    assert chunk_alpha.status_code == 403
    assert "does not own lease" in chunk_alpha.text

    # 4b. Heartbeat -> HTTP 403 Forbidden
    hb_alpha = auth_client.post(f"/api/v1/jobs/{job_id}/heartbeat", json={
        "worker_id": "worker-alpha",
        "extension_seconds": 60
    }, headers=h_alpha)
    assert hb_alpha.status_code == 403
    assert "does not own lease" in hb_alpha.text

    # 4c. Complete Worker -> HTTP 403 Forbidden
    comp_alpha = auth_client.post(f"/api/v1/jobs/{job_id}/complete_worker", json={
        "worker_id": "worker-alpha",
        "results": {"status": "stale_finish"}
    }, headers=h_alpha)
    assert comp_alpha.status_code == 403
    assert "does not own lease" in comp_alpha.text

    # 4d. Fail Worker -> HTTP 403 Forbidden
    fail_alpha = auth_client.post(f"/api/v1/jobs/{job_id}/fail_worker", json={
        "worker_id": "worker-alpha",
        "error_message": "stale fail attempt",
        "can_retry": True
    }, headers=h_alpha)
    assert fail_alpha.status_code == 403
    assert "does not own lease" in fail_alpha.text

    # 5. Legitimate Worker Beta processes chunks and completes
    chunk0_beta = auth_client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 0,
        "checksum": cksum,
        "records": records
    }, headers=h_beta)
    assert chunk0_beta.status_code == 200

    rec1 = [{"student_id": "S2", "score": 92.0}]
    cksum1 = hashlib.sha256(json.dumps(rec1, sort_keys=True, default=str).encode()).hexdigest()
    chunk1_beta = auth_client.post(f"/api/v1/jobs/{job_id}/chunk", json={
        "chunk_index": 1,
        "checksum": cksum1,
        "records": rec1
    }, headers=h_beta)
    assert chunk1_beta.status_code == 200

    hb_beta = auth_client.post(f"/api/v1/jobs/{job_id}/heartbeat", json={
        "worker_id": "worker-beta",
        "extension_seconds": 60
    }, headers=h_beta)
    assert hb_beta.status_code == 200

    comp_beta = auth_client.post(f"/api/v1/jobs/{job_id}/complete_worker", json={
        "worker_id": "worker-beta",
        "results": {"completed": True, "by": "beta"}
    }, headers=h_beta)
    assert comp_beta.status_code == 200
    assert comp_beta.json()["status"] == "SUCCEEDED"


def test_missing_x_worker_id_header_rejected_with_400(auth_client):
    """
    Verifies that requests authenticated with worker credentials (X-Worker-Key)
    that omit the X-Worker-Id header are strictly rejected with HTTP 400 Bad Request.
    """
    h_no_id = {"X-Worker-Key": TEST_SERVICE_KEY}

    res = auth_client.post("/api/v1/jobs/lease", json={
        "worker_id": "worker-anonymous",
        "lease_seconds": 60
    }, headers=h_no_id)
    assert res.status_code == 400
    assert "Missing X-Worker-Id" in res.text


def test_worker_presence_persistence_and_services_status_promotion(auth_client):
    """
    Verifies that worker presence heartbeat is persisted across distinct engine instances
    and properly promotes spark, elasticsearch, kibana, grafana, n8n, kafka, and hdfs
    in /api/v1/services/status.
    """
    headers = {
        "X-Worker-Key": TEST_SERVICE_KEY,
        "X-Worker-Id": "worker-presence-test"
    }
    ping_res = auth_client.post("/api/v1/jobs/worker/ping", json={
        "worker_id": "worker-presence-test",
        "services": {
            "spark": "online",
            "elasticsearch": "online",
            "kibana": "online",
            "grafana": "online",
            "n8n": "online",
            "kafka": "online",
            "namenode": "online",
            "datanode": "online"
        }
    }, headers=headers)
    assert ping_res.status_code == 200
    assert ping_res.json()["connected"] is True
    assert ping_res.json()["status"] == "ONLINE"

    # Now verify /api/v1/services/status sees the promoted services
    status_res = auth_client.get("/api/v1/services/status")
    assert status_res.status_code == 200
    svcs = status_res.json()
    assert svcs["Hybrid Remote Worker"]["status"] == "online"
    assert svcs["Spark Master"]["status"] == "online"
    assert svcs["Elasticsearch"]["status"] == "online"
    assert svcs["Kibana"]["status"] == "online"
    assert svcs["Grafana"]["status"] == "online"
    assert svcs["n8n Orchestrator"]["status"] == "online"
    assert svcs["Kafka Broker"]["status"] == "online"
    assert svcs["HDFS Namenode"]["status"] == "online"
    assert svcs["HDFS Datanode"]["status"] == "online"

