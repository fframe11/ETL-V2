import os
import sys
import time
import json
import pytest
from unittest.mock import patch, MagicMock

from scripts.remote_worker import (
    WindowsKeepAwake,
    SparkDynamicMemoryOptimizer,
    StorageRetentionManager,
    HybridRemoteWorker
)


def test_windows_keep_awake_lifecycle():
    """Verifies that WindowsKeepAwake can enable and disable cleanly without raising exceptions."""
    awake = WindowsKeepAwake(enabled=True)
    assert awake is not None

    with awake:
        # Inside context manager, either active on Windows or harmless no-op on other OS
        if sys.platform == "win32":
            assert awake._is_active is True
        else:
            assert awake._is_active is False

    # After exiting context manager, state is reset
    assert awake._is_active is False


def test_spark_dynamic_memory_calculation():
    """Verifies that dynamic memory calculation adapts to host available RAM."""
    # Test high available memory scenario (e.g. 10 GB available)
    with patch.object(SparkDynamicMemoryOptimizer, "get_host_memory_stats", return_value={"total_gb": 32.0, "available_gb": 12.0, "percent_used": 60.0}):
        res = SparkDynamicMemoryOptimizer.calculate_spark_memory()
        assert res["driver_memory"] == "6g"
        assert res["strategy"] == "dynamic_host_aware"

    # Test medium memory scenario (e.g. 5 GB available)
    with patch.object(SparkDynamicMemoryOptimizer, "get_host_memory_stats", return_value={"total_gb": 16.0, "available_gb": 5.0, "percent_used": 68.0}):
        res = SparkDynamicMemoryOptimizer.calculate_spark_memory()
        assert res["driver_memory"] == "3g"

    # Test constrained memory scenario (e.g. 1 GB available)
    with patch.object(SparkDynamicMemoryOptimizer, "get_host_memory_stats", return_value={"total_gb": 16.0, "available_gb": 1.2, "percent_used": 92.0}):
        res = SparkDynamicMemoryOptimizer.calculate_spark_memory()
        assert res["driver_memory"] == "1024m"


def test_spark_dynamic_memory_user_override():
    """Verifies that explicit user memory configuration takes precedence over host calculation."""
    res = SparkDynamicMemoryOptimizer.calculate_spark_memory(user_override="8g")
    assert res["driver_memory"] == "8g"
    assert res["executor_memory"] == "8g"
    assert res["strategy"] == "user_override"


def test_spark_builder_configuration(tmp_path):
    """Verifies that Spark builder is configured with AQE, memory fractions, and dedicated scratch directory."""
    mock_builder = MagicMock()
    mock_builder.appName.return_value = mock_builder
    mock_builder.master.return_value = mock_builder
    mock_builder.config.return_value = mock_builder

    scratch = str(tmp_path / "scratch_test")
    builder, mem_cfg = SparkDynamicMemoryOptimizer.configure_spark_builder(
        mock_builder,
        job_id="job_test_01",
        user_override="4g",
        scratch_dir=scratch
    )

    assert mem_cfg["driver_memory"] == "4g"
    assert os.path.exists(scratch)

    # Check that builder.config was called with key AQE settings
    config_calls = [c[0] for c in mock_builder.config.call_args_list]
    config_dict = {c[0]: c[1] for c in config_calls}

    assert config_dict["spark.driver.memory"] == "4g"
    assert config_dict["spark.sql.adaptive.enabled"] == "true"
    assert config_dict["spark.sql.adaptive.coalescePartitions.enabled"] == "true"
    assert config_dict["spark.memory.fraction"] == "0.8"
    assert config_dict["spark.local.dir"] == scratch


def test_storage_retention_purges_expired_files(tmp_path):
    """Verifies that StorageRetentionManager purges files older than retention_days while protecting seed files."""
    base_dir = str(tmp_path)
    quarantine_dir = tmp_path / "data" / "quarantine"
    quarantine_dir.mkdir(parents=True)
    checkpoints_dir = tmp_path / "data" / "checkpoints"
    checkpoints_dir.mkdir(parents=True)

    # 1. Create an expired quarantine file (30 days old)
    old_file = quarantine_dir / "old_job_quarantine.json"
    old_file.write_text(json.dumps({"quarantine": [1, 2, 3]}))
    past_epoch = time.time() - (30 * 86400)
    os.utime(str(old_file), (past_epoch, past_epoch))

    # 2. Create a fresh quarantine file (1 day old)
    fresh_file = quarantine_dir / "fresh_job_quarantine.json"
    fresh_file.write_text(json.dumps({"quarantine": [4, 5]}))

    # 3. Create a protected file in quarantine dir (.gitkeep)
    gitkeep_file = quarantine_dir / ".gitkeep"
    gitkeep_file.write_text("")
    os.utime(str(gitkeep_file), (past_epoch, past_epoch))

    # 4. Create an expired checkpoint file (20 days old)
    old_chk = checkpoints_dir / "old_chk_01.chk"
    old_chk.write_text("chk_data")
    os.utime(str(old_chk), (past_epoch, past_epoch))

    retention = StorageRetentionManager(base_dir=base_dir, retention_days=14)
    res = retention.purge_expired()

    # Old files should be deleted
    assert not old_file.exists()
    assert not old_chk.exists()

    # Fresh and protected files should remain untouched
    assert fresh_file.exists()
    assert gitkeep_file.exists()

    assert res["files_removed"] == 2
    assert res["bytes_reclaimed"] > 0


def test_storage_retention_protects_critical_files(tmp_path):
    """Verifies that seed datasets and documentation are never deleted even if old."""
    base_dir = str(tmp_path)
    quar_dir = tmp_path / "data" / "quarantine"
    quar_dir.mkdir(parents=True)

    past_epoch = time.time() - (100 * 86400)
    seed_file = quar_dir / "production_e2e_verification.json"
    seed_file.write_text("{\"data\": 1}")
    os.utime(str(seed_file), (past_epoch, past_epoch))

    readme_file = quar_dir / "README.md"
    readme_file.write_text("# Documentation")
    os.utime(str(readme_file), (past_epoch, past_epoch))

    retention = StorageRetentionManager(base_dir=base_dir, retention_days=14)
    res = retention.purge_expired()

    assert seed_file.exists()
    assert readme_file.exists()
    assert res["files_removed"] == 0


def test_quarantine_local_persistence_and_cleanup(tmp_path):
    """Verifies that quarantined rows are written locally for audit and cleared by retention."""
    worker = HybridRemoteWorker(
        coordinator_url="http://localhost:8000",
        worker_key="test_key",
        worker_id="test-worker"
    )

    base_dir = str(tmp_path)
    worker.retention_manager = StorageRetentionManager(base_dir=base_dir, retention_days=7)

    # Simulate saving quarantine records
    quar_dir = tmp_path / "data" / "quarantine"
    quar_dir.mkdir(parents=True)
    saved_path = worker.save_local_quarantine("students", "job_123", [{"id": 1, "reason": "bad_score"}])

    assert os.path.exists(saved_path)
    with open(saved_path, "r", encoding="utf-8") as f:
        data = json.load(f)
        assert data["job_id"] == "job_123"
        assert len(data["records"]) == 1

    # Now simulate age > 7 days and run retention
    past_epoch = time.time() - (10 * 86400)
    os.utime(saved_path, (past_epoch, past_epoch))

    res = worker.retention_manager.purge_expired()
    assert res["files_removed"] == 1
    assert not os.path.exists(saved_path)
