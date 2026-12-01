import os
import sys
import pytest
from unittest.mock import patch, MagicMock

from scripts.remote_worker import HybridRemoteWorker


def test_worker_execute_spark_quality_engine_segregation():
    worker = HybridRemoteWorker(
        coordinator_url="http://localhost:8000",
        worker_key="test_key",
        worker_id="test-spark-worker"
    )

    # Synthetic dataset containing:
    # 1. Valid record (clean)
    # 2. Duplicate record (id 1 again) -> duplicate quarantine
    # 3. Domain range violation (score 150 > 100) -> range quarantine
    # 4. Null primary key (id None) -> validation quarantine
    # 5. Second valid record (clean)
    records = [
        {"id": 1, "student_id": "STU_001", "score": 85.0, "study_hours": 10.0},
        {"id": 1, "student_id": "STU_001", "score": 85.0, "study_hours": 10.0},
        {"id": 2, "student_id": "STU_002", "score": 150.0, "study_hours": 12.0},
        {"id": None, "student_id": "STU_003", "score": 90.0, "study_hours": 8.0},
        {"id": 4, "student_id": "STU_004", "score": 92.0, "study_hours": 15.0},
    ]

    res = worker._execute_spark_quality_engine("test_students", "test_job_spark_01", records)

    assert res["spark_app_id"] is not None
    assert res["spark_version"] is not None
    assert res["clean_count"] == 2
    assert res["quarantine_count"] == 3
    assert res["duplicate_count"] == 1
    assert len(res["clean_records"]) == 2
    assert len(res["quarantined_records"]) == 3
    assert "validation" in res["stage_seconds"]
    assert "dedup" in res["stage_seconds"]
    assert "range_rules" in res["stage_seconds"]
    assert "quarantine_assembly" in res["stage_seconds"]


def test_worker_process_job_reports_spark_telemetry():
    worker = HybridRemoteWorker(
        coordinator_url="http://localhost:8000",
        worker_key="test_key",
        worker_id="test-spark-worker"
    )

    records = [
        {"id": 101, "student_id": "S101", "score": 88.0},
        {"id": 102, "student_id": "S102", "score": 75.0},
    ]

    submitted_chunks = set()

    def mock_request(method, path, payload=None, retry_auth=True):
        if "/chunk" in path:
            submitted_chunks.add(payload.get("chunk_index", 0))
            return {"clean_count": 2, "review_count": 0, "quarantine_count": 0}
        if "/checkpoints" in path:
            return {"committed_indices": list(submitted_chunks)}
        if "/complete_worker" in path:
            return {"status": "SUCCESS", "results": payload["results"]}
        return {}

    worker._http_request = mock_request

    job = {
        "job_id": "job-spark-telemetry",
        "table_name": "students",
        "total_chunks": 1,
        "total_records": 2
    }

    res = worker.process_job(job, [records])
    assert res["status"] == "SUCCESS"
    results = res["results"]
    assert results["spark_execution_engine"] == "apache_spark_sdoqap_pipeline"
    assert results["spark_app_id"] is not None
    assert results["clean_records"] == 2
    assert results["quarantine_records"] == 0
    assert "validation" in results["spark_stages_executed"]


def test_worker_fail_callback_on_spark_failure():
    worker = HybridRemoteWorker(
        coordinator_url="http://localhost:8000",
        worker_key="test_key",
        worker_id="test-spark-worker"
    )

    called_fail = {}

    def mock_request(method, path, payload=None, retry_auth=True):
        if "/checkpoints" in path:
            return {"committed_indices": []}
        if "/fail_worker" in path:
            called_fail.update(payload)
            return {"status": "FAILED"}
        return {}

    worker._http_request = mock_request

    # Force error in _execute_spark_quality_engine
    with patch.object(worker, "_execute_spark_quality_engine", side_effect=RuntimeError("Simulated Spark Cluster Failure")):
        job = {
            "job_id": "job-fail-test",
            "table_name": "students",
            "total_chunks": 1
        }
        with pytest.raises(RuntimeError) as exc_info:
            worker.process_job(job, [[{"id": 1}]])
        assert "Simulated Spark Cluster Failure" in str(exc_info.value)
        assert called_fail.get("worker_id") == "test-spark-worker"
        assert "Simulated Spark Cluster Failure" in called_fail.get("error_message", "")
        assert called_fail.get("can_retry") is True
