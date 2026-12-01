"""
Unit test for Autonomous Cloud Ingestion Engine (0-Cost Cloud Migration).
Verifies that when local HDFS/Spark cluster is offline (Render Free / Neon Cloud mode),
the API automatically falls back to bounded streaming ingestion, executes data quality checks,
records pipeline runs, and achieves SUCCEEDED status with zero data loss.
"""

import io
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.api import pipeline, run_registry


class MockES:
    def __init__(self):
        self.indices = self
        self.store = {}

    def exists(self, index, id=None):
        return True

    def get(self, index, id):
        if index == "sdoqap_schema_registry":
            return {"_source": {"primary_key": "student_id"}}
        return {"_source": self.store.get((index, id), {})}

    def index(self, index, id, document, refresh=None):
        self.store[(index, id)] = document
        return {"result": "created"}

    def update(self, index, id, doc, refresh=None):
        existing = self.store.get((index, id), {})
        existing.update(doc)
        self.store[(index, id)] = existing
        return {"result": "updated"}

    def search(self, index, query=None, body=None, **kwargs):
        hits = []
        for (idx, doc_id), doc in self.store.items():
            if idx == index:
                hits.append({"_source": doc, "_id": doc_id})
        return {"hits": {"hits": hits, "total": {"value": len(hits)}}}


def test_autonomous_cloud_ingest_when_hdfs_offline(monkeypatch):
    """When HDFS upload fails (cluster down in cloud mode), autonomous engine takes over and succeeds."""
    mock_es = MockES()
    monkeypatch.setattr(pipeline, "get_es_client", lambda: mock_es)
    monkeypatch.setattr(pipeline, "upload_to_webhdfs", lambda table, content, ingest_id: (_ for _ in ()).throw(ConnectionRefusedError("HDFS down")))
    monkeypatch.setattr(pipeline, "get_database_url", lambda: None)

    # 10 synthetic student score rows (8 clean, 1 duplicate PK, 1 null PK)
    csv_data = (
        "student_id,course,score,study_hours\n"
        "101,Math,85,5\n"
        "102,Science,90,6\n"
        "103,English,78,4\n"
        "104,History,92,7\n"
        "105,Art,88,5\n"
        "106,Music,95,8\n"
        "107,PE,100,10\n"
        "108,Biology,82,4\n"
        "101,Math,85,5\n"  # duplicate PK
        ",Physics,70,3\n"   # null PK
    ).encode("utf-8")

    result = pipeline.land_and_queue("student_course_scores", csv_data, source="test", es=mock_es)

    assert result["status"] == "queued"
    assert result["run_state"] == "SUCCEEDED"
    assert result["autonomous_cloud_engine"] is True
    assert result["rows_processed"] == 10
    assert result["rows_clean"] == 8
    assert result["rows_quarantined"] == 2

    # Verify reconciliation invariant: Clean + Quarantined == Total
    assert result["rows_clean"] + result["rows_quarantined"] == result["rows_processed"]

    # Verify run_registry was updated to SUCCEEDED
    ingest_id = result["ingest_id"]
    run_doc = mock_es.store.get((run_registry.RUNS_INDEX, ingest_id))
    assert run_doc is not None
    assert run_doc["state"] == "SUCCEEDED"
    assert run_doc["rows_clean"] == 8
    assert run_doc["rows_quarantined"] == 2

    # Verify pipeline run was logged to sdoqap_pipeline_runs
    pipeline_doc = mock_es.store.get(("sdoqap_pipeline_runs", f"run_{ingest_id}"))
    assert pipeline_doc is not None
    assert pipeline_doc["state"] == "success"
    assert pipeline_doc["engine"] == "autonomous_cloud_stream"
    assert pipeline_doc["rows_clean"] == 8
