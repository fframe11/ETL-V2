import os
import sys

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

API_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, API_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("SESSION_SECRET_KEY", "test-session-secret")

from app.api import dashboard_data, dashboards  # noqa: E402
from app.api.auth import SESSION_COOKIE_NAME, create_session_token  # noqa: E402
from fakes import FakeES  # noqa: E402

DF, PROFILE = dashboard_data.prepare_frame(pd.DataFrame({
    "region": ["North", "South"], "amount": [100.0, 200.0]}))
SUM = {"agg": "sum", "column": "amount"}
SPEC = {"title": "ยอดขาย", "filters": [{"column": "region"}], "widgets": [
    {"id": "total", "type": "kpi", "title": "ยอดขายรวม", "metric": SUM},
    {"id": "by_region", "type": "bar", "title": "ตามภูมิภาค", "x": "region", "metric": SUM}]}
BODY = {"name": "ยอดขายผู้บริหาร", "description": "ภาพรวมรายเดือน", "table_name": "sales",
        "context": "ยอดขายรายเดือน", "audience": "management", "spec": SPEC, "refinements": ["เพิ่ม Filter จังหวัด"]}
BASE = "/api/v1/dashboards/saved"


@pytest.fixture
def es(monkeypatch):
    fake = FakeES()
    monkeypatch.setattr(dashboards, "get_es_client", lambda: fake)
    monkeypatch.setattr(dashboard_data, "load_active_dataset", lambda name: (DF, PROFILE))
    return fake


def client(user="tester", logged_in=True):
    app = FastAPI()
    app.include_router(dashboards.router)
    cookies = {SESSION_COOKIE_NAME: create_session_token(user)} if logged_in else None
    return TestClient(app, cookies=cookies)


def test_saved_routes_need_a_login(es):
    c = client(logged_in=False)
    assert c.get(BASE).status_code == 401
    assert c.post(BASE, json=BODY).status_code == 401
    del_res = c.delete(f"{BASE}/{'a' * 32}")
    assert del_res.status_code == 401
    assert del_res.json() == {"detail": "Not authenticated. Please log in."}


def test_save_then_open_returns_the_validated_spec_and_the_request(es):
    c = client()
    saved = c.post(BASE, json=BODY).json()
    assert len(saved["id"]) == 32 and saved["created_by"] == "tester"
    assert [w["id"] for w in saved["spec"]["widgets"]] == ["total", "by_region"]
    assert saved["spec"]["widgets"][1]["layout"] == {"x": 3, "y": 0, "w": 6, "h": 4}
    opened = c.get(f"{BASE}/{saved['id']}").json()
    assert opened == saved
    assert opened["context"] == "ยอดขายรายเดือน" and opened["refinements"] == ["เพิ่ม Filter จังหวัด"]
    assert "spec_json" not in opened


def test_the_list_is_empty_before_anything_is_saved_and_shows_summaries_after(es):
    c = client()
    assert c.get(BASE).json() == {"dashboards": []}
    saved = c.post(BASE, json=BODY).json()
    (item,) = c.get(BASE).json()["dashboards"]
    assert item["id"] == saved["id"] and item["name"] == "ยอดขายผู้บริหาร"
    assert item["widget_count"] == 2 and item["table_name"] == "sales"
    assert "spec" not in item and "spec_json" not in item


def test_update_keeps_who_created_it_and_when(es):
    c = client()
    saved = c.post(BASE, json=BODY).json()
    updated = c.put(f"{BASE}/{saved['id']}", json=dict(BODY, name="ยอดขาย Q4")).json()
    assert updated["name"] == "ยอดขาย Q4" and updated["id"] == saved["id"]
    assert updated["created_at"] == saved["created_at"] and updated["created_by"] == "tester"
    assert updated["updated_at"] >= saved["updated_at"]


def test_delete_removes_it(es):
    c = client()
    saved = c.post(BASE, json=BODY).json()
    assert c.delete(f"{BASE}/{saved['id']}").json() == {"status": "deleted", "id": saved["id"]}
    assert c.get(f"{BASE}/{saved['id']}").status_code == 404


def test_unknown_and_malformed_ids_are_not_found(es):
    c = client()
    c.post(BASE, json=BODY)
    assert c.get(f"{BASE}/{'0' * 32}").status_code == 404
    assert c.get(f"{BASE}/not-an-id").status_code == 404
    assert c.delete(f"{BASE}/{'0' * 32}").status_code == 404


def test_an_invalid_spec_is_not_saved(es):
    res = client().post(BASE, json=dict(BODY, spec={"widgets": []}))
    assert res.status_code == 422
    assert es.docs.get(dashboards.DASHBOARDS_INDEX, {}) == {}


def test_open_before_anything_is_saved_is_not_found(es):
    assert client().get(f"{BASE}/{'a' * 32}").status_code == 404


def test_delete_by_owner_removes_dashboard_from_storage(es):
    c_alice = client(user="alice")
    saved = c_alice.post(BASE, json=BODY).json()
    assert saved["id"] in es.docs[dashboards.DASHBOARDS_INDEX]

    res = c_alice.delete(f"{BASE}/{saved['id']}")
    assert res.status_code == 200
    assert res.json() == {"status": "deleted", "id": saved["id"]}
    assert saved["id"] not in es.docs[dashboards.DASHBOARDS_INDEX]
    assert c_alice.get(f"{BASE}/{saved['id']}").status_code == 404


def test_delete_by_different_user_is_forbidden_and_keeps_dashboard(es):
    c_alice = client(user="alice")
    c_bob = client(user="bob")
    saved = c_alice.post(BASE, json=BODY).json()
    assert saved["id"] in es.docs[dashboards.DASHBOARDS_INDEX]

    # bob attempts to delete alice's dashboard
    res = c_bob.delete(f"{BASE}/{saved['id']}")
    assert res.status_code == 403
    assert res.json() == {"detail": "ไม่มีสิทธิ์ลบแดชบอร์ดนี้"}

    # Assert document is NOT deleted and still intact in storage
    assert saved["id"] in es.docs[dashboards.DASHBOARDS_INDEX]
    assert c_alice.get(f"{BASE}/{saved['id']}").status_code == 200


def test_delete_by_admin_succeeds_even_if_not_creator(es, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin_super")
    c_alice = client(user="alice")
    c_admin = client(user="admin_super")
    saved = c_alice.post(BASE, json=BODY).json()
    assert saved["id"] in es.docs[dashboards.DASHBOARDS_INDEX]

    # admin deletes alice's dashboard
    res = c_admin.delete(f"{BASE}/{saved['id']}")
    assert res.status_code == 200
    assert res.json() == {"status": "deleted", "id": saved["id"]}
    assert saved["id"] not in es.docs[dashboards.DASHBOARDS_INDEX]


def test_delete_nonexistent_returns_404_without_internal_leakage(es):
    c = client(user="alice")
    res = c.delete(f"{BASE}/{'f' * 32}")
    assert res.status_code == 404
    assert res.json() == {"detail": "ไม่พบแดชบอร์ดนี้"}


def test_delete_unowned_dashboard_is_forbidden_for_normal_user_and_allowed_for_admin(es, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin_super")
    c_alice = client(user="alice")
    saved = c_alice.post(BASE, json=BODY).json()
    dash_id = saved["id"]

    # Simulate legacy or unowned document where created_by is None or empty
    es.docs[dashboards.DASHBOARDS_INDEX][dash_id]["created_by"] = None

    # Normal user bob must NOT be able to delete an unowned dashboard
    c_bob = client(user="bob")
    res_bob = c_bob.delete(f"{BASE}/{dash_id}")
    assert res_bob.status_code == 403
    assert res_bob.json() == {"detail": "ไม่มีสิทธิ์ลบแดชบอร์ดนี้"}
    assert dash_id in es.docs[dashboards.DASHBOARDS_INDEX]

    # Normal user alice (creator, but created_by wiped to None) is also rejected because ownership cannot be proven
    res_alice = c_alice.delete(f"{BASE}/{dash_id}")
    assert res_alice.status_code == 403
    assert dash_id in es.docs[dashboards.DASHBOARDS_INDEX]

    # Admin user CAN delete the unowned dashboard
    c_admin = client(user="admin_super")
    res_admin = c_admin.delete(f"{BASE}/{dash_id}")
    assert res_admin.status_code == 200
    assert res_admin.json() == {"status": "deleted", "id": dash_id}
    assert dash_id not in es.docs[dashboards.DASHBOARDS_INDEX]


def test_update_by_different_user_is_forbidden_and_keeps_original_content(es):
    c_alice = client(user="alice")
    c_bob = client(user="bob")
    saved = c_alice.post(BASE, json=BODY).json()
    dash_id = saved["id"]

    # bob attempts to update alice's dashboard
    res_bob = c_bob.put(f"{BASE}/{dash_id}", json=dict(BODY, name="Defaced by Bob"))
    assert res_bob.status_code == 403
    assert res_bob.json() == {"detail": "ไม่มีสิทธิ์แก้ไขแดชบอร์ดนี้"}

    # Verify original document in storage is UNTOUCHED
    doc_in_storage = es.docs[dashboards.DASHBOARDS_INDEX][dash_id]
    assert doc_in_storage["name"] == "ยอดขายผู้บริหาร"
    assert doc_in_storage["created_by"] == "alice"


def test_update_by_admin_succeeds_even_if_not_creator(es, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin_super")
    c_alice = client(user="alice")
    c_admin = client(user="admin_super")
    saved = c_alice.post(BASE, json=BODY).json()
    dash_id = saved["id"]

    # admin updates alice's dashboard
    res_admin = c_admin.put(f"{BASE}/{dash_id}", json=dict(BODY, name="Updated by Admin"))
    assert res_admin.status_code == 200
    assert res_admin.json()["name"] == "Updated by Admin"
    assert es.docs[dashboards.DASHBOARDS_INDEX][dash_id]["name"] == "Updated by Admin"
    assert es.docs[dashboards.DASHBOARDS_INDEX][dash_id]["created_by"] == "alice"
    assert es.docs[dashboards.DASHBOARDS_INDEX][dash_id]["updated_by"] == "admin_super"


def test_update_unowned_dashboard_is_forbidden_for_normal_user_and_allowed_for_admin(es, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin_super")
    c_alice = client(user="alice")
    saved = c_alice.post(BASE, json=BODY).json()
    dash_id = saved["id"]

    # Simulate legacy or unowned document where created_by is None
    es.docs[dashboards.DASHBOARDS_INDEX][dash_id]["created_by"] = None

    c_bob = client(user="bob")
    res_bob = c_bob.put(f"{BASE}/{dash_id}", json=dict(BODY, name="Modified"))
    assert res_bob.status_code == 403
    assert res_bob.json() == {"detail": "ไม่มีสิทธิ์แก้ไขแดชบอร์ดนี้"}

    c_admin = client(user="admin_super")
    res_admin = c_admin.put(f"{BASE}/{dash_id}", json=dict(BODY, name="Fixed by Admin"))
    assert res_admin.status_code == 200
    assert res_admin.json()["name"] == "Fixed by Admin"


def test_real_session_token_cryptographic_verification(es):
    app = FastAPI()
    app.include_router(dashboards.router)

    # 1. Tampered payload
    valid_token = create_session_token("alice")
    payload, sig = valid_token.split(".")
    tampered_token = f"dGFtcGVyZWQ.{sig}"
    c_tampered = TestClient(app, cookies={SESSION_COOKIE_NAME: tampered_token})
    assert c_tampered.get(BASE).status_code == 401

    # 2. Tampered signature
    bad_sig_token = f"{payload}.badsignature1234567890abcdef"
    c_bad_sig = TestClient(app, cookies={SESSION_COOKIE_NAME: bad_sig_token})
    assert c_bad_sig.get(BASE).status_code == 401

    # 3. Legitimate signed token for bob cannot delete alice's dashboard
    c_alice = client(user="alice")
    saved = c_alice.post(BASE, json=BODY).json()

    c_bob_legit = TestClient(app, cookies={SESSION_COOKIE_NAME: create_session_token("bob")})
    res = c_bob_legit.delete(f"{BASE}/{saved['id']}")
    assert res.status_code == 403
    assert res.json() == {"detail": "ไม่มีสิทธิ์ลบแดชบอร์ดนี้"}
