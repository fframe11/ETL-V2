import os
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app.api import whitebox, dashboard_data, data_export, workflow_data, schema, analytics
from fakes import FakeES


@pytest.fixture
def workflow(monkeypatch, tmp_path):
    frame = pd.DataFrame({"order_id": ["A", "B", "C"], "quantity": [1, 0, 2], "sales_amount": [10, 0, 30]})
    monkeypatch.setattr(whitebox, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(whitebox, "_UPLOADED_DATASETS", {"retail_orders": frame})
    monkeypatch.setattr(whitebox, "_WORKFLOW_STATE", {"dataset_name": "retail_orders", "dataset_source": "upload", "source_type": "FILE_UPLOAD"})
    monkeypatch.setattr(whitebox, "_LATEST_PROFILING", {"retail_orders": whitebox._compute_profile(frame, "retail_orders")})
    monkeypatch.setattr(whitebox, "_save_workflow_state", lambda: None)
    es = FakeES()
    monkeypatch.setattr("app.api.config.get_es_client", lambda: es)
    monkeypatch.setattr("app.api.config.get_database_url", lambda: None)
    monkeypatch.setattr(dashboard_data, "_list_hdfs_dir", lambda path: [])
    dashboard_data._FRAME_CACHE.clear()
    dashboard_data._PROFILE_CACHE.clear()
    dashboard_data._WORKFLOW_REVISIONS.clear()
    yield tmp_path
    dashboard_data._FRAME_CACHE.clear()
    dashboard_data._PROFILE_CACHE.clear()
    dashboard_data._WORKFLOW_REVISIONS.clear()


def execute(minimum=1, persist=True):
    return whitebox.execute_pipeline(whitebox.ExecuteRulesPayload(dataset_name="retail_orders", persist_outputs=persist,
        rules=[whitebox.RuleItem(field="quantity", rule_type="range_check", parameters={"min": minimum}, action="quarantine")]))


def test_completed_pipeline_is_available_to_the_bi_picker_preview_and_exports(workflow, monkeypatch):
    result = execute()
    assert result["clean_rows"] == 2 and result["quarantine_rows"] == 1
    assert "retail_orders" in dashboard_data.list_active_tables()
    preview = dashboard_data.preview_dataset("retail_orders")
    assert preview["profile"]["rows"] == 2
    assert [row["order_id"] for row in preview["sample"]] == ["A", "C"]
    assert len(data_export.read_parquet_folder_to_df("/data/active/retail_orders")) == 2
    assert len(data_export.read_parquet_folder_to_df("/data/quarantine/retail_orders")) == 1
    monkeypatch.setattr(data_export.requests, "get", lambda *a, **k: SimpleNamespace(status_code=404))
    listed = data_export.list_export_tables()["tables"]
    assert next(table for table in listed if table["name"] == "retail_orders")["layers"] == ["active", "quarantine"]


def test_rerun_invalidates_cached_bi_data_and_dry_run_does_not_publish(workflow):
    execute()
    assert dashboard_data.load_active_dataset("retail_orders")[1]["rows"] == 2
    execute(minimum=2)
    assert dashboard_data.load_active_dataset("retail_orders")[1]["rows"] == 1
    execute(minimum=3, persist=False)
    assert dashboard_data.load_active_dataset("retail_orders")[1]["rows"] == 1


def test_catalog_shows_the_observed_schema_without_claiming_it_was_registered(workflow, monkeypatch):
    execute()
    monkeypatch.setattr(schema, "get_es", lambda: FakeES())
    monkeypatch.setattr(schema, "_pending_groups_by_table", lambda es: {})
    monkeypatch.setattr(analytics, "_list_tables", lambda es: [])
    (table,) = schema.list_catalog_tables()["tables"]
    assert table["name"] == "retail_orders" and table["registered"] is False
    assert table["schema_source"] == "workflow_profile"
    assert {column["name"] for column in table["columns"]} == {"order_id", "quantity", "sales_amount"}


def test_partial_overwrite_is_not_advertised_as_a_certified_result(workflow):
    execute()
    assert workflow_data.completed_workflow()
    (workflow / workflow_data.FILES["active"]).write_text("partial overwrite", encoding="utf-8")
    assert workflow_data.completed_workflow() is None
    assert workflow_data.read_completed_layer("/data/active/retail_orders") is None
    assert workflow_data.read_completed_layer("/data/active/../secret") is None
