"""
Tests for PostgreSQL JSONB Metadata Adapter (app.api.db_metadata).
Validates:
1. Graceful no-op when DATABASE_URL is not set.
2. Serialization and storage into public.sdoqap_metadata.
3. Querying by collection and doc_id.
4. Filtered listing by table_name.
5. Deletion of metadata records.
6. Error handling without uncaught exception propagation.
"""

import pytest
from unittest.mock import MagicMock, patch
from app.api.db_metadata import (
    is_postgres_available,
    save_metadata,
    get_metadata,
    list_metadata,
    delete_metadata
)


def test_is_postgres_available_unconfigured(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.delenv("POSTGRES_USER", raising=False)
    assert not is_postgres_available()
    assert save_metadata("test_col", "doc_1", {"key": "val"}) is False
    assert get_metadata("test_col", "doc_1") is None
    assert list_metadata("test_col") == []
    assert delete_metadata("test_col", "doc_1") is False


def test_save_metadata_success(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://sdoqap:sdoqap@localhost:5432/sdoqap_oltp")

    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch("app.api.db_metadata.get_postgres_connection", return_value=mock_conn):
        ok = save_metadata("pipeline_runs", "RUN-123", {"status": "SUCCESS"}, table_name="sales_records")
        assert ok is True
        assert mock_cur.execute.called
        assert mock_conn.commit.called


def test_get_metadata_success(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://sdoqap:sdoqap@localhost:5432/sdoqap_oltp")

    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchone.return_value = [{"status": "SUCCESS", "records": 100}]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch("app.api.db_metadata.get_postgres_connection", return_value=mock_conn):
        doc = get_metadata("pipeline_runs", "RUN-123")
        assert doc is not None
        assert doc["status"] == "SUCCESS"
        assert doc["records"] == 100


def test_list_metadata_filtered(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://sdoqap:sdoqap@localhost:5432/sdoqap_oltp")

    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.fetchall.return_value = [
        [{"id": "run_1", "table_name": "sales"}],
        [{"id": "run_2", "table_name": "sales"}]
    ]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    with patch("app.api.db_metadata.get_postgres_connection", return_value=mock_conn):
        docs = list_metadata("pipeline_runs", limit=10, table_name="sales")
        assert len(docs) == 2
        assert docs[0]["id"] == "run_1"


def test_db_metadata_exception_suppression(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://sdoqap:sdoqap@localhost:5432/sdoqap_oltp")

    def mock_broken_conn(*args, **kwargs):
        raise RuntimeError("Simulated transient connection failure")

    with patch("app.api.db_metadata.get_postgres_connection", side_effect=mock_broken_conn):
        assert save_metadata("col", "doc", {}) is False
        assert get_metadata("col", "doc") is None
        assert list_metadata("col") == []
        assert delete_metadata("col", "doc") is False
