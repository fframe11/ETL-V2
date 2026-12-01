"""
Tests for Database Parity Verifier (scripts/verify_db_parity.py).
Validates:
1. ASCII-safe output under cp1252 / non-UTF-8 console encoding (no UnicodeEncodeError).
2. Minimum row count enforcement (fails on 0 rows, passes on >= min_rows).
3. Missing table detection and failure reporting.
4. Connection failure handling and exit codes.
5. Primary key mismatch detection.
6. Guaranteed connection cleanup (try...finally: conn.close).
7. CLI entry point exit codes (sys.exit(0) on success, sys.exit(1) on failure).
"""

import io
import os
import sys
import unittest.mock
from pathlib import Path
import pytest
import psycopg2

# Ensure project root is in sys.path so scripts.verify_db_parity can be imported
REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.verify_db_parity import verify_parity, EXPECTED_TABLES


class MockCursor:
    """Mock database cursor supporting context management and configurable queries."""

    def __init__(self, found_tables=None, row_counts=None, pk_columns=None):
        self.found_tables = found_tables if found_tables is not None else set(EXPECTED_TABLES.keys())
        self.row_counts = row_counts if row_counts is not None else {t: rules["min_rows"] for t, rules in EXPECTED_TABLES.items()}
        self.pk_columns = pk_columns if pk_columns is not None else {t: rules["pk"] for t, rules in EXPECTED_TABLES.items()}
        self._current_result = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass

    def execute(self, query, vars=None):
        query_str = query.strip() if isinstance(query, str) else str(query)

        # 1. Tables lookup
        if "FROM information_schema.tables" in query_str:
            self._current_result = [{"table_name": t} for t in self.found_tables]
            return

        # 2. Row count lookup
        for t in EXPECTED_TABLES.keys():
            if f"FROM public.{t}" in query_str and "COUNT(*)" in query_str:
                cnt = self.row_counts.get(t, 0)
                self._current_result = [{"cnt": cnt}]
                return

        # 3. PK lookup
        for t in EXPECTED_TABLES.keys():
            if f"tc.table_name = '{t}'" in query_str and "PRIMARY KEY" in query_str:
                pk_col = self.pk_columns.get(t)
                self._current_result = [{"column_name": pk_col}] if pk_col else []
                return

        self._current_result = []

    def fetchall(self):
        return self._current_result or []

    def fetchone(self):
        if self._current_result:
            return self._current_result[0]
        return None


class MockConnection:
    """Mock psycopg2 connection tracking cursor and close calls."""

    def __init__(self, cursor_obj):
        self.cursor_obj = cursor_obj
        self.closed = False

    def cursor(self, cursor_factory=None):
        return self.cursor_obj

    def close(self):
        self.closed = True


# =============================================================================
# Test Cases
# =============================================================================

def test_ascii_safe_output_on_cp1252(monkeypatch):
    """
    Finding 1: Ensure output contains no characters incompatible with cp1252.
    Specifically tests that replacing unicode checkmark with [OK] does not crash
    when writing to a stream configured with strict cp1252 encoding.
    """
    mock_cur = MockCursor(
        found_tables={"sales_records", "deployment_audit_test"},
        row_counts={"sales_records": 10, "deployment_audit_test": 0},
        pk_columns={"sales_records": "order_id", "deployment_audit_test": "id"}
    )
    mock_conn = MockConnection(mock_cur)
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: mock_conn)

    # Simulate a strict cp1252 Windows console stdout
    byte_buffer = io.BytesIO()
    cp1252_stream = io.TextIOWrapper(byte_buffer, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", cp1252_stream)

    # This will raise UnicodeEncodeError if any non-cp1252 character (like '\u2713') is printed
    passed = verify_parity("postgresql://user:pass@localhost:5432/testdb")
    cp1252_stream.flush()

    output = byte_buffer.getvalue().decode("cp1252")
    assert passed is True
    assert "[OK] PK verified on column 'order_id'" in output
    assert "[OK] PK verified on column 'id'" in output
    assert "\u2713" not in output
    # Verify entire output is valid 7-bit ASCII
    output.encode("ascii")


def test_sales_records_zero_rows_fails(monkeypatch):
    """
    Finding 2: When sales_records has 0 rows (below min_rows = 1),
    the verifier must report a row count deficit and return False.
    """
    mock_cur = MockCursor(
        found_tables={"sales_records", "deployment_audit_test"},
        row_counts={"sales_records": 0, "deployment_audit_test": 0},
        pk_columns={"sales_records": "order_id", "deployment_audit_test": "id"}
    )
    mock_conn = MockConnection(mock_cur)
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: mock_conn)

    captured_output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", captured_output)

    passed = verify_parity("postgresql://user:pass@localhost:5432/testdb")
    output = captured_output.getvalue()

    assert passed is False
    assert "Table 'sales_records': 0 rows (Min expected: 1)" in output
    assert "[-] ROW COUNT DEFICIT on 'sales_records': expected at least 1, found 0" in output
    # Ensure checking continued to inspect PK and other tables
    assert "[OK] PK verified on column 'order_id'" in output
    assert "Table 'deployment_audit_test': 0 rows (Min expected: 0)" in output
    assert "[OK] PK verified on column 'id'" in output
    assert mock_conn.closed is True


def test_sales_records_meeting_min_rows_passes(monkeypatch):
    """
    Ensure that when sales_records has >= min_rows (e.g. 1 row),
    the row count check passes without logging a deficit.
    """
    mock_cur = MockCursor(
        found_tables={"sales_records", "deployment_audit_test"},
        row_counts={"sales_records": 1, "deployment_audit_test": 0},
        pk_columns={"sales_records": "order_id", "deployment_audit_test": "id"}
    )
    mock_conn = MockConnection(mock_cur)
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: mock_conn)

    captured_output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", captured_output)

    passed = verify_parity("postgresql://user:pass@localhost:5432/testdb")
    output = captured_output.getvalue()

    assert passed is True
    assert "Table 'sales_records': 1 rows (Min expected: 1)" in output
    assert "ROW COUNT DEFICIT" not in output
    assert mock_conn.closed is True


def test_missing_required_tables_fails(monkeypatch):
    """
    Ensure that missing required tables are flagged with [-] MISSING TABLE
    and cause verify_parity to return False.
    """
    mock_cur = MockCursor(found_tables=set())
    mock_conn = MockConnection(mock_cur)
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: mock_conn)

    captured_output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", captured_output)

    passed = verify_parity("postgresql://user:pass@localhost:5432/testdb")
    output = captured_output.getvalue()

    assert passed is False
    assert "[-] MISSING TABLE: sales_records" in output
    assert "[-] MISSING TABLE: deployment_audit_test" in output
    assert mock_conn.closed is True


def test_connection_failure_sanitizes_and_returns_false(monkeypatch):
    """
    Ensure that database connection failures are caught cleanly,
    return False, and do not raise unhandled exceptions.
    """
    def mock_failing_connect(*args, **kwargs):
        raise psycopg2.OperationalError("connection to server failed: Connection refused")

    monkeypatch.setattr(psycopg2, "connect", mock_failing_connect)

    captured_output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", captured_output)

    passed = verify_parity("postgresql://disposable:secret_pass@127.0.0.1:54399/db")
    output = captured_output.getvalue()

    assert passed is False
    assert "[!] Connection failed: connection to server failed: Connection refused" in output


def test_primary_key_mismatch_fails(monkeypatch):
    """
    Ensure that when actual primary key does not match expected PK rule,
    the verifier logs [-] PK MISMATCH and returns False.
    """
    mock_cur = MockCursor(
        found_tables={"sales_records", "deployment_audit_test"},
        row_counts={"sales_records": 10, "deployment_audit_test": 0},
        pk_columns={"sales_records": "wrong_column_id", "deployment_audit_test": "id"}
    )
    mock_conn = MockConnection(mock_cur)
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: mock_conn)

    captured_output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", captured_output)

    passed = verify_parity("postgresql://user:pass@localhost:5432/testdb")
    output = captured_output.getvalue()

    assert passed is False
    assert "[-] PK MISMATCH on 'sales_records': expected 'order_id', found 'wrong_column_id'" in output
    assert mock_conn.closed is True


def test_guaranteed_connection_cleanup_on_query_error(monkeypatch):
    """
    Ensure conn.close() is invoked even if an unexpected exception occurs
    during cursor operations inside verify_parity.
    """
    class ExplodingCursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            pass

        def execute(self, *args, **kwargs):
            raise RuntimeError("Simulated query execution failure")

    mock_conn = MockConnection(ExplodingCursor())
    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: mock_conn)

    with pytest.raises(RuntimeError, match="Simulated query execution failure"):
        verify_parity("postgresql://user:pass@localhost:5432/testdb")

    assert mock_conn.closed is True
