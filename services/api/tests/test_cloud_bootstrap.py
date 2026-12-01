import asyncio
from pathlib import Path

from app.api import whitebox, dashboard_data, config
from app.api.dashboard_compute import apply_filters
import bootstrap_cloud
from fakes import FakeES


def test_cloud_seed_runs_the_shipped_10500_rows_and_publishes_its_clean_output(monkeypatch, tmp_path):
    monkeypatch.setattr(bootstrap_cloud, "initialize_database", lambda: None)
    monkeypatch.setattr(config, "get_es_client", lambda: FakeES())
    asyncio.run(bootstrap_cloud.initialize_demo())
    assert whitebox._WORKFLOW_STATE["dataset_name"] == "retail_orders"
    metrics = whitebox._WORKFLOW_STATE["metrics"]
    assert metrics["total_rows"] == 10500
    assert sum(metrics[key] for key in ("clean_rows", "review_rows", "quarantine_rows")) == 10500
    assert set(("customers", "products", "stores")) <= set(whitebox._UPLOADED_DATASETS)
    dashboard_data._FRAME_CACHE.clear()
    dashboard_data._PROFILE_CACHE.clear()
    frame, profile = dashboard_data.load_active_dataset("retail_orders")
    assert len(frame) == metrics["clean_rows"] == profile["rows"]
    filtered = apply_filters(frame, {"order_date": {"from": "2026-11-01", "to": "2026-11-30"}},
                             {column["name"]: column["kind"] for column in profile["columns"]})
    assert 0 < len(filtered) < len(frame)
    assert filtered["order_date"].min().month == filtered["order_date"].max().month == 11


def test_cloud_restart_preserves_an_existing_reviewers_upload(monkeypatch):
    monkeypatch.setattr(bootstrap_cloud, "initialize_database", lambda: None)
    path = Path(whitebox.WORKING_DATASET_PATH)
    path.write_text("custom_id,value\nCUSTOM-1,7\n", encoding="utf-8")
    whitebox._WORKFLOW_STATE.update(dataset_name="reviewer_upload", dataset_source="upload")
    asyncio.run(bootstrap_cloud.initialize_demo())
    assert whitebox._WORKFLOW_STATE["dataset_name"] == "reviewer_upload"
    assert path.read_text(encoding="utf-8") == "custom_id,value\nCUSTOM-1,7\n"
