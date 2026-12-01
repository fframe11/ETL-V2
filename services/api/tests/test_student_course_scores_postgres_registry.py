import unittest
from unittest.mock import patch, MagicMock
import pandas as pd
import pytest

from app.api import dashboard_data


def test_list_active_tables_discovers_postgres_student_course_scores():
    """Verify that when PostgreSQL contains student_course_scores, list_active_tables discovers it."""
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = [("sales_records",), ("student_course_scores",)]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

    with patch("app.api.dashboard_data._list_hdfs_dir", side_effect=Exception("HDFS offline")), \
         patch("app.api.config.get_database_url", return_value="mock_db"), \
         patch("psycopg2.connect", return_value=mock_conn):
        tables = dashboard_data.list_active_tables()
        assert "student_course_scores" in tables
        assert "sales_records" in tables


def test_read_active_reads_from_postgres_when_csv_not_found():
    """Verify that when CSV is not found, _read_active falls back to PostgreSQL seamlessly."""
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.description = [
        ("dirty_row_id",), ("record_id",), ("student_id",), ("course",),
        ("score",), ("semester",), ("study_hours",), ("updated_at",)
    ]
    mock_cursor.fetchall.return_value = [
        (1, 1, 65001, "Python", 70.0, "1/2026", 3, "2026-09-15 10:00:00"),
        (2, 2, 65002, "Statistics", 74.0, "1/2026", 3, "2026-09-15 10:00:00")
    ]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

    with patch("app.api.dashboard_data._find_student_course_csv", return_value=None), \
         patch("app.api.dashboard_data.read_parquet_folder_to_df", side_effect=Exception("HDFS storage offline")), \
         patch("app.api.config.get_database_url", return_value="mock_db"), \
         patch("psycopg2.connect", return_value=mock_conn):
        df = dashboard_data._read_active("student_course_scores")
        assert len(df) == 2
        assert list(df.columns) == [
            "dirty_row_id", "record_id", "student_id", "course",
            "score", "semester", "study_hours", "updated_at"
        ]
        assert df.iloc[0]["course"] == "Python"
        assert df.iloc[0]["student_id"] == 65001


def test_preview_dataset_with_student_course_scores():
    """Verify that preview_dataset returns complete profile and sample."""
    sample_df = pd.DataFrame({
        "dirty_row_id": [1, 2],
        "record_id": [1, 2],
        "student_id": [65001, 65002],
        "course": ["Python", "Statistics"],
        "score": [70.0, 74.0],
        "semester": ["1/2026", "1/2026"],
        "study_hours": [3, 3],
        "updated_at": ["2026-09-15 10:00:00", "2026-09-15 10:00:00"]
    })

    with patch.object(dashboard_data, "load_active_dataset", return_value=(sample_df, {
        "table_name": "student_course_scores",
        "rows": 2,
        "column_count": 8,
        "kind_counts": {"numeric": 5, "categorical": 2, "date": 0, "text": 1},
        "columns": []
    })):
        preview = dashboard_data.preview_dataset("student_course_scores")
        assert preview["table_name"] == "student_course_scores"
        assert preview["profile"]["rows"] == 2
        assert len(preview["sample"]) == 2
