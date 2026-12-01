"""
Tests for Elasticsearch-to-PostgreSQL Compatibility Bridge (app.api.es_postgres_bridge).
Validates:
1. Ping check against PostgreSQL.
2. Indexing a document into sdoqap_metadata.
3. Fetching a document by ID with standard ES envelope (_id, _source).
4. Searching with term filter, match_all, pagination and hit envelope.
5. Updating document fields.
6. Deleting documents.
7. indices.exists probe.
"""

import pytest
from unittest.mock import MagicMock, patch
from app.api.es_postgres_bridge import ESPostgresBridge, get_bridge_client


def test_bridge_ping_success():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        assert bridge.ping() is True
        assert mock_conn.close.called


def test_bridge_ping_failure():
    bridge = ESPostgresBridge()
    with patch.object(bridge, "_get_conn", side_effect=RuntimeError("Connection refused")):
        assert bridge.ping() is False


def test_bridge_index_and_get():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        # 1. Test index
        res = bridge.index(index="sdoqap_pipeline_runs", id="RUN-999", document={"status": "QUEUED", "table": "orders"})
        assert res["_id"] == "RUN-999"
        assert res["result"] == "created"
        assert mock_cur.execute.called

        # 2. Test get
        mock_cur.fetchone.return_value = [{"status": "QUEUED", "table": "orders"}]
        doc = bridge.get(index="sdoqap_pipeline_runs", id="RUN-999")
        assert doc["_id"] == "RUN-999"
        assert doc["_source"]["status"] == "QUEUED"


def test_bridge_search_with_term_filter():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchone.return_value = [1]  # COUNT(*) = 1
    mock_cur.fetchall.return_value = [("RUN-101", {"run_id": "RUN-101", "table_name": "sales"})]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        res = bridge.search(
            index="sdoqap_pipeline_runs",
            query={"term": {"run_id.keyword": "RUN-101"}},
            size=10
        )
        assert res["hits"]["total"]["value"] == 1
        assert len(res["hits"]["hits"]) == 1
        assert res["hits"]["hits"][0]["_id"] == "RUN-101"
        assert res["hits"]["hits"][0]["_source"]["table_name"] == "sales"


def test_bridge_indices_exists():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchone.return_value = [1]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        assert bridge.indices.exists("sdoqap_pipeline_runs") is True


def test_bridge_count():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchone.return_value = [42]  # COUNT(*) = 42
    mock_cur.fetchall.return_value = []
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        res = bridge.count(
            index="sdoqap_quality_runs",
            body={"query": {"term": {"table_name.keyword": {"value": "orders"}}}}
        )
        assert res["count"] == 42


def test_bridge_search_with_match_and_sort():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchone.return_value = [2]
    mock_cur.fetchall.return_value = [
        ("doc-1", {"table_name": "orders", "timestamp": "2026-10-10T00:00:00Z"}),
        ("doc-2", {"table_name": "orders", "timestamp": "2026-10-09T00:00:00Z"}),
    ]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        res = bridge.search(
            index="sdoqap_quality_runs",
            query={"match": {"table_name": "orders"}},
            sort=[{"timestamp": {"order": "desc"}}],
            size=10
        )
        assert res["hits"]["total"]["value"] == 2
        assert len(res["hits"]["hits"]) == 2
        assert "aggregations" in res
        assert res["hits"]["hits"][0]["_id"] == "doc-1"


def test_bridge_update_and_delete():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        # Update existing
        mock_cur.fetchone.return_value = [{"title": "Old Dashboard", "widgets": []}]
        up_res = bridge.update(
            index="sdoqap_dashboards",
            id="dash-1",
            body={"doc": {"title": "Updated Dashboard"}}
        )
        assert up_res["_id"] == "dash-1"
        assert up_res["result"] == "created"

        # Delete
        del_res = bridge.delete(index="sdoqap_dashboards", id="dash-1")
        assert del_res["_id"] == "dash-1"
        assert del_res["result"] == "deleted"


def test_bridge_doc_exists_and_indices_delete():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchone.return_value = [1]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        assert bridge.exists("sdoqap_schema_registry", "orders") is True

        del_idx = bridge.indices.delete("sdoqap_schema_registry")
        assert del_idx["acknowledged"] is True


def test_bridge_indices_exists_logical_collection():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        # 1. Exists when collection has documents
        mock_cur.fetchone.return_value = [1]
        assert bridge.indices.exists("sdoqap_quality_runs") is True

        # 2. Does NOT exist when collection is empty
        mock_cur.fetchone.return_value = None
        assert bridge.indices.exists("non_existent_collection") is False

        # 3. Create registers marker document
        c_res = bridge.indices.create("sdoqap_new_index")
        assert c_res["acknowledged"] is True


def test_bridge_real_aggregations_calculation():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchone.return_value = [3]  # COUNT(*) = 3
    mock_cur.fetchall.return_value = [
        ("doc-1", {"table_name": "orders", "total_records": 100, "quarantined_records": 10, "quality_score": 90.0, "timestamp": "2026-10-10T02:00:00Z"}),
        ("doc-2", {"table_name": "orders", "total_records": 200, "quarantined_records": 20, "quality_score": 80.0, "timestamp": "2026-10-10T01:00:00Z"}),
        ("doc-3", {"table_name": "sales", "total_records": 500, "quarantined_records": 5, "quality_score": 99.0, "timestamp": "2026-10-10T03:00:00Z"}),
    ]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        # Test metric sum & avg (size=0 standard ES aggregation query)
        res = bridge.search(
            index="sdoqap_quality_runs",
            body={
                "size": 0,
                "aggs": {
                    "total_ingested": {"sum": {"field": "total_records"}},
                    "total_quarantined": {"sum": {"field": "quarantined_records"}},
                    "avg_score": {"avg": {"field": "quality_score"}},
                    "t": {
                        "terms": {"field": "table_name.keyword"},
                        "aggs": {"last": {"top_hits": {"size": 1}}}
                    }
                }
            }
        )

        assert res["hits"]["total"]["value"] == 3
        aggs = res["aggregations"]
        assert aggs["total_ingested"]["value"] == 800.0
        assert aggs["total_quarantined"]["value"] == 35.0
        assert aggs["avg_score"]["value"] == 89.67

        # Terms bucket verification
        buckets = aggs["t"]["buckets"]
        assert len(buckets) == 2
        orders_bucket = next(b for b in buckets if b["key"] == "orders")
        assert orders_bucket["doc_count"] == 2
        assert orders_bucket["last"]["hits"]["hits"][0]["_source"]["quality_score"] == 90.0


def test_bridge_delete_by_query():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchall.return_value = [
        ("doc-1", {"table_name": "orders", "run_id": "r1"}),
        ("doc-2", {"table_name": "orders", "run_id": "r2"}),
    ]
    mock_cur.rowcount = 2
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        res = bridge.delete_by_query(
            index="sdoqap_quality_runs",
            body={"query": {"term": {"table_name.keyword": "orders"}}}
        )
        assert res["deleted"] == 2
        assert res["timed_out"] is False
        mock_cur.execute.assert_called()


def test_bridge_terms_and_range_filtering():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    now_iso = "2026-10-10T05:00:00Z"
    old_iso = "2026-10-01T00:00:00Z"
    mock_cur.fetchall.return_value = [
        ("doc-1", {"table_name": "orders", "timestamp": now_iso, "total_records": 100}),
        ("doc-2", {"table_name": "customers", "timestamp": now_iso, "total_records": 50}),
        ("doc-3", {"table_name": "orders", "timestamp": old_iso, "total_records": 80}),
    ]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        # 1. Multi-table terms matching
        res = bridge.search(
            index="sdoqap_quality_runs",
            body={"query": {"terms": {"table_name.keyword": ["orders", "customers"]}}}
        )
        assert res["hits"]["total"]["value"] == 3

        # 2. Terms combined with range filter in bool must
        res_range = bridge.search(
            index="sdoqap_quality_runs",
            body={
                "query": {
                    "bool": {
                        "must": [
                            {"terms": {"table_name.keyword": ["orders"]}},
                            {"range": {"timestamp": {"gte": "2026-10-05T00:00:00Z"}}}
                        ]
                    }
                }
            }
        )
        assert res_range["hits"]["total"]["value"] == 1
        assert res_range["hits"]["hits"][0]["_id"] == "doc-1"


def test_bridge_bool_must_not_and_exists():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchall.return_value = [
        ("p-1", {"state": "success", "duration_seconds": 12.5}),
        ("p-2", {"state": "failed", "duration_seconds": 4.0}),
        ("p-3", {"state": "success"}),  # missing duration_seconds
    ]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        # Must not failed state
        res_state = bridge.search(
            index="sdoqap_pipeline_runs",
            body={"query": {"bool": {"must_not": {"term": {"state.keyword": "failed"}}}}}
        )
        assert res_state["hits"]["total"]["value"] == 2
        states = [h["_source"]["state"] for h in res_state["hits"]["hits"]]
        assert "failed" not in states

        # Exists duration_seconds
        res_exists = bridge.search(
            index="sdoqap_pipeline_runs",
            body={"query": {"exists": {"field": "duration_seconds"}}}
        )
        assert res_exists["hits"]["total"]["value"] == 2
        assert all("duration_seconds" in h["_source"] for h in res_exists["hits"]["hits"])


def test_bridge_sort_with_missing_values():
    bridge = ESPostgresBridge()
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchall.return_value = [
        ("doc-1", {"timestamp": "2026-10-10T02:00:00Z", "priority": 10}),
        ("doc-2", {"timestamp": "2026-10-10T01:00:00Z"}),  # priority is None/missing
        ("doc-3", {"timestamp": "2026-10-10T03:00:00Z", "priority": 50}),
    ]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch.object(bridge, "_get_conn", return_value=mock_conn):
        res = bridge.search(
            index="sdoqap_unmapped_terms",
            body={"sort": [{"priority": {"order": "desc"}}]}
        )
        hits = res["hits"]["hits"]
        assert len(hits) == 3
        # First should have highest priority (50)
        assert hits[0]["_id"] == "doc-3"

