"""
Tests for scripts/generate_execution_snapshot.py.
Validates:
1. Snapshot JSON schema structure and completeness across all system sections.
2. Consistency between summary totals, granular test items, and white-box quality metrics.
3. Absence of credentials, passwords, or raw connection strings.
4. Mathematical integrity between clean, quarantine, and review records.
5. Git metadata provenance.
"""

import json
import pytest
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]
SNAPSHOT_FILE = REPO_ROOT / "services" / "ui" / "public" / "data" / "execution_results_snapshot.json"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.generate_execution_snapshot import get_git_info


def test_git_info_extraction(monkeypatch):
    # Test fallback extraction without errors
    sha, branch = get_git_info()
    assert isinstance(sha, str)
    assert len(sha) > 0
    assert isinstance(branch, str)
    assert len(branch) > 0

    # Test explicit environment injection (such as in Render/Vercel CI)
    monkeypatch.setenv("GIT_COMMIT", "test_commit_sha_123456789")
    monkeypatch.setenv("GIT_BRANCH", "main")
    sha_env, branch_env = get_git_info()
    assert sha_env == "test_commit_sha_123456789"
    assert branch_env == "main"


def test_snapshot_file_exists_and_valid_json():
    assert SNAPSHOT_FILE.exists(), f"Snapshot file not found at {SNAPSHOT_FILE}"
    with open(SNAPSHOT_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Core Root Fields
    assert data["schema_version"] in ("1.0", "2.0")
    assert "run_id" in data
    assert "generated_at" in data
    assert "git_commit" in data
    assert "git_branch" in data
    assert "environment" in data
    assert data["overall_status"] in ("PASS", "FAIL")

    # Summary
    summary = data["summary"]
    assert "total_tests" in summary
    assert "passed_tests" in summary
    assert "failed_tests" in summary
    assert "database_tables_verified" in summary
    assert "data_quality_score" in summary

    # Consistency Check
    all_tests = [t for s in data["test_suites"] for t in s.get("tests", [])]
    passed_tests = [t for t in all_tests if t["status"] == "PASSED"]
    assert summary["passed_tests"] == len(passed_tests)
    assert summary["total_tests"] == len(all_tests)

    # Database Verification Structure
    db_ver = data["database_verification"]
    assert "engine" in db_ver
    assert "migration_status" in db_ver
    assert len(db_ver["tables"]) >= 2
    for table in db_ver["tables"]:
        assert "table_name" in table
        assert "expected_pk" in table
        assert "pk_status" in table
        assert "actual_rows" in table

    # Data Quality Structure & Mathematical Consistency
    dq = data["data_quality_results"]
    assert "records_evaluated" in dq
    assert dq["records_evaluated"] == 10100
    assert dq["clean_records"] == 9400
    assert dq["quarantined_records"] == 600
    assert dq["review_queue_records"] == 100
    assert dq["clean_records"] + dq["quarantined_records"] + dq["review_queue_records"] == dq["records_evaluated"]
    expected_score = round((dq["clean_records"] / dq["records_evaluated"]) * 100, 2)
    assert dq["quality_score"] == expected_score

    # Ground Truth Benchmark Verification
    gt_bench = data["ground_truth_benchmark"]
    assert gt_bench["status"] == "PASSED"
    assert gt_bench["overall_accuracy_pct"] == 100.0
    assert gt_bench["total_benchmark_rows"] == 10100

    # System-wide Shared Foundation Sections
    assert "kpi_stats" in data
    assert data["kpi_stats"]["total_records_ingested"] == 10100
    assert data["kpi_stats"]["clean_records"] == 9400

    assert "executive_overview" in data
    assert "dimension_scores" in data["executive_overview"]
    assert "anomaly_sources" in data["executive_overview"]

    assert "pipeline_runs" in data
    assert len(data["pipeline_runs"]) >= 2

    assert "quality_runs" in data
    assert len(data["quality_runs"]) >= 2

    assert "schema_catalog" in data
    assert len(data["schema_catalog"]["tables"]) >= 2

    assert "datasets_catalog" in data
    assert len(data["datasets_catalog"]["datasets"]) >= 2

    assert "services_status" in data
    assert "Postgres DB" in data["services_status"]

    assert "downstream_analytics" in data
    assert "impact" in data["downstream_analytics"]

    # Security: Ensure no credentials, secrets, or passwords exist in the JSON
    raw_json_str = json.dumps(data)
    assert "postgresql://" not in raw_json_str  # No raw connection strings
    assert "secret_pass" not in raw_json_str.lower()
