"""Production Resilience Matrix Tests
====================================
Explicitly covers the 7 acceptance criteria scenarios:
1. Missing API Key
2. Invalid API Key (HTTP 401)
3. Timeout (requests.Timeout)
4. Database Unavailable (503 Service Unavailable)
5. Empty Dataset (0 rows)
6. Dataset 1 Row (transparent warning & recommendation)
7. Dashboard Persistence (save and reload parity)
"""
import json
import os
import sys
import pandas as pd
import pytest
import requests
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

API_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, API_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.api import dashboard_data, dashboard_llm, dashboards, config
from app.api.auth import SESSION_COOKIE_NAME, create_session_token
from app.api.dashboard_spec import validate_spec
from fakes import FakeES

SAMPLE_DF = pd.DataFrame({
    "order_date": ["2026-01-01", "2026-01-02", "2026-01-03"],
    "region": ["North", "Central", "South"],
    "sales": [100.0, 250.0, 300.0]
})
_, SAMPLE_PROFILE = dashboard_data.prepare_frame(SAMPLE_DF.copy())


# 1. Missing API Key
def test_missing_api_key_graceful_fallback(monkeypatch):
    monkeypatch.setattr(dashboard_llm, "groq_settings", lambda: ("", "openai/gpt-oss-120b"))
    res = dashboard_llm.generate_spec("sales_records", SAMPLE_PROFILE, "สรุปยอดขาย", "business")
    assert res["engine"] == "rules"
    assert res["model"] is None
    assert any("ยังไม่ได้ตั้งค่า Groq API key" in w for w in res["warnings"])
    assert res["spec"]["title"] == "แดชบอร์ดภาพรวม"
    assert len(res["spec"]["widgets"]) > 0


# 2. Invalid API Key (HTTP 401)
def test_invalid_api_key_handles_401_gracefully(monkeypatch):
    class FakeResponse401:
        status_code = 401
        text = '{"error": {"message": "Invalid API Key provided", "type": "invalid_request_error"}}'
        def json(self):
            return json.loads(self.text)

    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: FakeResponse401())
    with pytest.raises(dashboard_llm.LLMUnavailable) as exc_info:
        dashboard_llm.call_groq([{"role": "user", "content": "hi"}], "gsk_invalid_key_123456", "openai/gpt-oss-120b")
    assert "Groq ตอบกลับ HTTP 401" in str(exc_info.value)


# 3. Timeout Handling
def test_groq_timeout_handles_gracefully(monkeypatch):
    def timeout_post(*args, **kwargs):
        raise requests.Timeout("Connection timed out after 20 seconds")

    monkeypatch.setattr(requests, "post", timeout_post)
    with pytest.raises(dashboard_llm.LLMUnavailable) as exc_info:
        dashboard_llm.call_groq([{"role": "user", "content": "hi"}], "gsk_key", "openai/gpt-oss-120b")
    assert "Timeout" in str(exc_info.value)

    # When generate_spec calls it with timeout, it must fall back to rules
    monkeypatch.setattr(dashboard_llm, "groq_settings", lambda: ("gsk_key", "openai/gpt-oss-120b"))
    monkeypatch.setattr(dashboard_llm, "call_groq", lambda *args, **kwargs: (_ for _ in ()).throw(dashboard_llm.LLMUnavailable("การเชื่อมต่อ Groq หมดเวลา (Timeout)")))
    res = dashboard_llm.generate_spec("sales_records", SAMPLE_PROFILE, "สรุปยอดขาย", "business")
    assert res["engine"] == "rules"
    assert any("Timeout" in w for w in res["warnings"])


# 4. Database Unavailable
def test_database_unavailable_returns_503(monkeypatch):
    monkeypatch.setattr(config, "get_database_url", lambda: None)
    with pytest.raises(HTTPException) as exc_info:
        config.get_postgres_connection()
    assert exc_info.value.status_code == 503
    assert "DATABASE_URL or POSTGRES_HOST missing" in exc_info.value.detail


# 5. Empty Dataset (0 Rows)
def test_empty_dataset_profiling_and_fallback():
    empty_df = pd.DataFrame({"region": pd.Series(dtype="str"), "amount": pd.Series(dtype="float")})
    df, profile = dashboard_data.prepare_frame(empty_df)
    assert profile["rows"] == 0
    spec = dashboard_llm.fallback_spec(profile, "สรุป", "business")
    assert spec["widgets"][0]["type"] == "kpi"
    assert spec["widgets"][0]["metric"] == {"agg": "count", "column": None}
    assert "มีเพียง 0 แถว" in spec["insights"]


# 6. Dataset 1 Row (Transparent Warning & Recommendation)
def test_single_row_dataset_warns_and_recommends_evaluation_dataset():
    one_row_df = pd.DataFrame({"region": ["North"], "amount": [150.0], "order_date": ["2026-01-01"]})
    _, one_row_profile = dashboard_data.prepare_frame(one_row_df)
    assert one_row_profile["rows"] == 1
    assert one_row_profile["has_limited_rows"] is True
    assert "student_course_scores" in one_row_profile["warning"]

    res = dashboard_llm.generate_spec("sales_records", one_row_profile, "ยอดขาย", "business")
    assert any("มีเพียง 1 แถว" in w for w in res["warnings"])

    # Fallback spec insights must explicitly recommend student_course_scores
    fb_spec = dashboard_llm.fallback_spec(one_row_profile, "ยอดขาย", "business")
    assert "student_course_scores" in fb_spec["insights"]


# 7. Dashboard Persistence (Save and Reload Parity)
def test_dashboard_save_and_reload_parity(monkeypatch):
    fake_es = FakeES()
    monkeypatch.setattr(dashboards, "get_es_client", lambda: fake_es)
    monkeypatch.setattr(dashboard_data, "load_active_dataset", lambda name: (SAMPLE_DF, SAMPLE_PROFILE))

    app = FastAPI()
    app.include_router(dashboards.router)
    client = TestClient(app, cookies={SESSION_COOKIE_NAME: create_session_token("admin_auditor")})

    save_payload = {
        "name": "Production Verified Executive Dashboard",
        "description": "Verified dashboard test payload",
        "table_name": "sales_records",
        "context": "สรุปยอดขายผู้บริหาร",
        "audience": "management",
        "spec": {
            "title": "ยอดขายผู้บริหาร",
            "widgets": [
                {"id": "kpi_1", "type": "kpi", "title": "ยอดขายรวม", "metric": {"agg": "sum", "column": "sales"}}
            ],
            "filters": [{"column": "region"}],
            "insights": "พบว่ายอดขายมีการกระจายตัวดี"
        },
        "refinements": ["เพิ่มตัวกรองภูมิภาค"]
    }

    # Save
    post_res = client.post("/api/v1/dashboards/saved", json=save_payload)
    assert post_res.status_code == 200
    saved = post_res.json()
    dash_id = saved["id"]
    assert len(dash_id) == 32
    assert saved["created_by"] == "admin_auditor"
    assert saved["spec"]["insights"] == "พบว่ายอดขายมีการกระจายตัวดี"

    # Reload / Get by ID
    get_res = client.get(f"/api/v1/dashboards/saved/{dash_id}")
    assert get_res.status_code == 200
    loaded = get_res.json()
    assert loaded["id"] == dash_id
    assert loaded["name"] == "Production Verified Executive Dashboard"
    assert loaded["spec"]["widgets"][0]["title"] == "ยอดขายรวม"
    assert loaded["created_by"] == "admin_auditor"
