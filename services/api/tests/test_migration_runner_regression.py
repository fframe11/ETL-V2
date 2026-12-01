"""
Regression & Safety Tests for PostgreSQL Migration Runner
=========================================================
Verifies:
1. Rollback SQL files are strictly excluded from automated forward migrations.
2. Migration ordering is strictly sequential by numeric version prefix.
3. Duplicate version prefixes are rejected with ValueError.
4. Runner execution is idempotent (re-running skips applied migrations cleanly).
5. Rollback of Migration 04 drops only async job tables and preserves existing business data.
6. Re-applying Migration 04 restores async job tables cleanly.
"""

import sys
from pathlib import Path
import pytest
import psycopg2

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.run_migrations import (
    is_forward_migration,
    get_version_prefix,
    get_forward_migrations,
    get_rollback_file,
    run_migrations,
    rollback_migration,
    mark_baseline_applied,
    extract_migration_table_contracts,
    MIGRATIONS_DIR,
)

LOCAL_PG_URL = "postgresql://sdoqap:sdoqap@localhost:5433"
DISPOSABLE_TEST_DB = "sdoqap_test_runner_regression"


def is_local_postgres_available() -> bool:
    try:
        conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres", connect_timeout=2)
        conn.close()
        return True
    except Exception:
        return False


def test_is_forward_migration_filters_correctly():
    assert is_forward_migration(Path("01_init_sdoqap_schema.sql")) is True
    assert is_forward_migration(Path("02_init_metadata_store.sql")) is True
    assert is_forward_migration(Path("03_init_student_course_scores.sql")) is True
    assert is_forward_migration(Path("04_init_async_jobs.sql")) is True

    # Rollbacks MUST be rejected
    assert is_forward_migration(Path("03_rollback_student_course_scores.sql")) is False
    assert is_forward_migration(Path("04_rollback_async_jobs.sql")) is False
    assert is_forward_migration(Path("04_ROLLBACK_test.sql")) is False
    assert is_forward_migration(Path("04_down_async_jobs.sql")) is False

    # Invalid / temporary files MUST be rejected
    assert is_forward_migration(Path(".01_backup.sql")) is False
    assert is_forward_migration(Path("_schema_migrations.sql")) is False
    assert is_forward_migration(Path("migration.txt")) is False
    assert is_forward_migration(Path("unversioned_file.sql")) is False


def test_get_forward_migrations_excludes_all_rollbacks():
    migrations = get_forward_migrations(MIGRATIONS_DIR)
    assert len(migrations) == 4

    names = [m.name for m in migrations]
    assert names == [
        "01_init_sdoqap_schema.sql",
        "02_init_metadata_store.sql",
        "03_init_student_course_scores.sql",
        "04_init_async_jobs.sql",
    ]

    for m in migrations:
        assert "rollback" not in m.name.lower()
        assert "down" not in m.name.lower()


def test_get_rollback_file_finds_targets():
    rb_04 = get_rollback_file(MIGRATIONS_DIR, "04")
    assert rb_04 is not None
    assert rb_04.name == "04_rollback_async_jobs.sql"

    rb_03 = get_rollback_file(MIGRATIONS_DIR, "03")
    assert rb_03 is not None
    assert rb_03.name == "03_rollback_student_course_scores.sql"

    assert get_rollback_file(MIGRATIONS_DIR, "99") is None


def test_detects_duplicate_version_prefixes(tmp_path):
    (tmp_path / "01_first.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "01_duplicate.sql").write_text("SELECT 2;", encoding="utf-8")

    with pytest.raises(ValueError, match="Duplicate migration version prefix '1'"):
        get_forward_migrations(tmp_path)


@pytest.mark.skipif(not is_local_postgres_available(), reason="Local PostgreSQL proxy not running")
def test_postgres_runner_lifecycle_and_idempotency():
    """
    End-to-end integration test with disposable local PostgreSQL database:
    1. Runs forward migrations 01-04
    2. Re-runs forward migrations (verifies idempotency)
    3. Rolls back migration 04 (verifies isolation)
    4. Re-runs migration 04 (verifies clean recovery)
    """
    # Create clean disposable database
    admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
    admin_conn.autocommit = True
    with admin_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {DISPOSABLE_TEST_DB};")
        cur.execute(f"CREATE DATABASE {DISPOSABLE_TEST_DB};")
    admin_conn.close()

    test_db_url = f"{LOCAL_PG_URL}/{DISPOSABLE_TEST_DB}"

    try:
        # Step 1: Run forward migrations (01 through 04)
        ok = run_migrations(test_db_url, migrations_dir=MIGRATIONS_DIR)
        assert ok is True

        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            # Check _schema_migrations
            cur.execute("SELECT version FROM public._schema_migrations ORDER BY version;")
            applied = [row[0] for row in cur.fetchall()]
            assert applied == [
                "01_init_sdoqap_schema.sql",
                "02_init_metadata_store.sql",
                "03_init_student_course_scores.sql",
                "04_init_async_jobs.sql",
            ]

            # Check tables created
            cur.execute("""
                SELECT table_name FROM information_schema.tables 
                WHERE table_schema = 'public' ORDER BY table_name;
            """)
            tables = {row[0] for row in cur.fetchall()}
            expected_tables = {
                "_schema_migrations",
                "sales_records",
                "deployment_audit_test",
                "sdoqap_metadata",
                "student_course_scores",
                "job_runs",
                "job_chunks",
                "quarantine_vault",
            }
            assert expected_tables.issubset(tables)
        conn.close()

        # Step 2: Idempotency test — re-run migrations
        ok_rerun = run_migrations(test_db_url, migrations_dir=MIGRATIONS_DIR)
        assert ok_rerun is True

        # Step 3: Rollback test for Migration 04
        ok_rb = rollback_migration(test_db_url, target_version="04", migrations_dir=MIGRATIONS_DIR)
        assert ok_rb is True

        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("SELECT version FROM public._schema_migrations ORDER BY version;")
            applied_after_rb = [row[0] for row in cur.fetchall()]
            assert applied_after_rb == [
                "01_init_sdoqap_schema.sql",
                "02_init_metadata_store.sql",
                "03_init_student_course_scores.sql",
            ]

            # Verify async job tables are dropped
            cur.execute("""
                SELECT table_name FROM information_schema.tables 
                WHERE table_schema = 'public' ORDER BY table_name;
            """)
            tables_after_rb = {row[0] for row in cur.fetchall()}
            assert "job_runs" not in tables_after_rb
            assert "job_chunks" not in tables_after_rb
            assert "quarantine_vault" not in tables_after_rb

            # Verify existing business tables remain 100% UNTOUCHED
            assert "sales_records" in tables_after_rb
            assert "sdoqap_metadata" in tables_after_rb
            assert "student_course_scores" in tables_after_rb
        conn.close()

        # Step 4: Re-apply migration 04
        ok_reapply = run_migrations(test_db_url, migrations_dir=MIGRATIONS_DIR)
        assert ok_reapply is True

        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("SELECT version FROM public._schema_migrations ORDER BY version;")
            applied_final = [row[0] for row in cur.fetchall()]
            assert applied_final == [
                "01_init_sdoqap_schema.sql",
                "02_init_metadata_store.sql",
                "03_init_student_course_scores.sql",
                "04_init_async_jobs.sql",
            ]
            cur.execute("""
                SELECT table_name FROM information_schema.tables 
                WHERE table_schema = 'public' ORDER BY table_name;
            """)
            tables_final = {row[0] for row in cur.fetchall()}
            assert {"job_runs", "job_chunks", "quarantine_vault"}.issubset(tables_final)
        conn.close()

    finally:
        # Cleanup disposable database
        admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {DISPOSABLE_TEST_DB};")
        admin_conn.close()


@pytest.mark.skipif(not is_local_postgres_available(), reason="Local PostgreSQL proxy not running")
def test_dry_run_makes_no_database_changes():
    """Verifies that --dry-run reports planned migrations without applying them."""
    db_name = "sdoqap_test_dryrun"
    admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
    admin_conn.autocommit = True
    with admin_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        cur.execute(f"CREATE DATABASE {db_name};")
    admin_conn.close()

    test_db_url = f"{LOCAL_PG_URL}/{db_name}"
    try:
        ok = run_migrations(test_db_url, migrations_dir=MIGRATIONS_DIR, dry_run=True)
        assert ok is True

        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            # Check that zero tables were created by dry-run (truly 100% read-only, not even _schema_migrations)
            cur.execute("""
                SELECT table_name FROM information_schema.tables 
                WHERE table_schema = 'public';
            """)
            created_tables = cur.fetchall()
            assert len(created_tables) == 0, f"Dry run must create 0 tables, but found: {created_tables}"
        conn.close()
    finally:
        admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        admin_conn.close()


@pytest.mark.skipif(not is_local_postgres_available(), reason="Local PostgreSQL proxy not running")
def test_migration_failure_rolls_back_cleanly(tmp_path):
    """Verifies that a failing migration rolls back cleanly and is not marked as applied."""
    db_name = "sdoqap_test_failure"
    admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
    admin_conn.autocommit = True
    with admin_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        cur.execute(f"CREATE DATABASE {db_name};")
    admin_conn.close()

    # Create dummy migrations: 01 succeeds, 02 fails with SQL syntax error
    (tmp_path / "01_success.sql").write_text(
        "CREATE TABLE public.test_success (id INT PRIMARY KEY);", encoding="utf-8"
    )
    (tmp_path / "02_broken.sql").write_text(
        "CREATE TABLE public.test_broken (id INT); INVALID SQL SYNTAX ERROR HERE;", encoding="utf-8"
    )

    test_db_url = f"{LOCAL_PG_URL}/{db_name}"
    try:
        ok = run_migrations(test_db_url, migrations_dir=tmp_path)
        assert ok is False # Must report failure!

        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            # 01 must be applied
            cur.execute("SELECT version FROM public._schema_migrations;")
            applied = [r[0] for r in cur.fetchall()]
            assert applied == ["01_success.sql"]

            # 02 must NOT be in applied
            assert "02_broken.sql" not in applied

            # test_broken table must NOT exist (transaction rolled back)
            cur.execute("""
                SELECT table_name FROM information_schema.tables 
                WHERE table_schema = 'public' AND table_name = 'test_broken';
            """)
            assert len(cur.fetchall()) == 0
        conn.close()
    finally:
        admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        admin_conn.close()


@pytest.mark.skipif(not is_local_postgres_available(), reason="Local PostgreSQL proxy not running")
def test_only_version_executes_targeted_migration_only():
    """Verifies that --only targets a specific migration version without running predecessors."""
    db_name = "sdoqap_test_only_04"
    admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
    admin_conn.autocommit = True
    with admin_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        cur.execute(f"CREATE DATABASE {db_name};")
    admin_conn.close()

    test_db_url = f"{LOCAL_PG_URL}/{db_name}"
    try:
        ok = run_migrations(test_db_url, migrations_dir=MIGRATIONS_DIR, only_version="04")
        assert ok is True

        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("SELECT version FROM public._schema_migrations;")
            applied = [r[0] for r in cur.fetchall()]
            # Only 04 should be applied!
            assert applied == ["04_init_async_jobs.sql"]

            cur.execute("""
                SELECT table_name FROM information_schema.tables 
                WHERE table_schema = 'public' ORDER BY table_name;
            """)
            tables = {r[0] for r in cur.fetchall()}
            # 04 tables exist
            assert {"job_runs", "job_chunks", "quarantine_vault"}.issubset(tables)
            # 01-03 tables do NOT exist!
            assert "sales_records" not in tables
            assert "sdoqap_metadata" not in tables
            assert "student_course_scores" not in tables
        conn.close()
    finally:
        admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        admin_conn.close()


@pytest.mark.skipif(not is_local_postgres_available(), reason="Local PostgreSQL proxy not running")
def test_mark_baseline_applied_synchronization():
    """Verifies that --mark-applied records pre-existing migrations to safely skip them."""
    db_name = "sdoqap_test_baseline_sync"
    admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
    admin_conn.autocommit = True
    with admin_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        cur.execute(f"CREATE DATABASE {db_name};")
    admin_conn.close()

    test_db_url = f"{LOCAL_PG_URL}/{db_name}"
    try:
        # Mark 01, 02, 03 as applied (baseline on existing DB)
        ok_mark = mark_baseline_applied(test_db_url, ["01", "02", "03"], migrations_dir=MIGRATIONS_DIR)
        assert ok_mark is True

        # Now run migrations: only 04 should be executed
        ok_run = run_migrations(test_db_url, migrations_dir=MIGRATIONS_DIR)
        assert ok_run is True

        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("SELECT version FROM public._schema_migrations ORDER BY version;")
            applied = [r[0] for r in cur.fetchall()]
            assert applied == [
                "01_init_sdoqap_schema.sql",
                "02_init_metadata_store.sql",
                "03_init_student_course_scores.sql",
                "04_init_async_jobs.sql",
            ]
            cur.execute("""
                SELECT table_name FROM information_schema.tables 
                WHERE table_schema = 'public' ORDER BY table_name;
            """)
            tables = {r[0] for r in cur.fetchall()}
            # 04 tables exist
            assert {"job_runs", "job_chunks", "quarantine_vault"}.issubset(tables)
            # 01-03 were marked without DDL, so sales_records was not created by this run
            assert "sales_records" not in tables
        conn.close()
    finally:
        admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        admin_conn.close()


def test_extract_migration_table_contracts_finds_columns():
    """Verifies that table contracts (columns, PKs, UQs, FKs, indexes) are accurately parsed from migration SQL."""
    contracts_01 = extract_migration_table_contracts((MIGRATIONS_DIR / "01_init_sdoqap_schema.sql").read_text(encoding="utf-8"))
    assert "sales_records" in contracts_01
    assert "order_id" in contracts_01["sales_records"]
    assert "units_sold" in contracts_01["sales_records"]
    assert contracts_01["sales_records"].primary_keys == ["order_id"]
    assert "idx_sales_records_country" in contracts_01["sales_records"].indexes
    assert "deployment_audit_test" in contracts_01
    assert "probe_key" in contracts_01["deployment_audit_test"]
    assert contracts_01["deployment_audit_test"].primary_keys == ["id"]

    contracts_02 = extract_migration_table_contracts((MIGRATIONS_DIR / "02_init_metadata_store.sql").read_text(encoding="utf-8"))
    assert "sdoqap_metadata" in contracts_02
    assert "data" in contracts_02["sdoqap_metadata"]
    assert contracts_02["sdoqap_metadata"].primary_keys == ["collection", "doc_id"]
    assert "idx_sdoqap_metadata_gin" in contracts_02["sdoqap_metadata"].indexes

    contracts_03 = extract_migration_table_contracts((MIGRATIONS_DIR / "03_init_student_course_scores.sql").read_text(encoding="utf-8"))
    assert "student_course_scores" in contracts_03
    assert "dirty_row_id" in contracts_03["student_course_scores"]
    assert "score" in contracts_03["student_course_scores"]
    assert contracts_03["student_course_scores"].primary_keys == ["dirty_row_id"]
    assert "idx_student_course_scores_student_id" in contracts_03["student_course_scores"].indexes

    contracts_04 = extract_migration_table_contracts((MIGRATIONS_DIR / "04_init_async_jobs.sql").read_text(encoding="utf-8"))
    assert "job_runs" in contracts_04
    assert contracts_04["job_runs"].primary_keys == ["id"]
    assert "job_chunks" in contracts_04
    assert "checksum" in contracts_04["job_chunks"]
    assert contracts_04["job_chunks"].unique_constraints == [["job_id", "chunk_index"]]
    assert contracts_04["job_chunks"].foreign_keys == [("job_id", "job_runs", "id")]
    assert "quarantine_vault" in contracts_04


@pytest.mark.skipif(not is_local_postgres_available(), reason="Local PostgreSQL proxy not running")
def test_enforce_schema_rejects_missing_columns():
    """
    Verifies that --enforce-schema strictly rejects marking a migration as applied
    when a table exists but is missing required column definitions.
    """
    db_name = "sdoqap_test_col_enforce"
    admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
    admin_conn.autocommit = True
    with admin_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        cur.execute(f"CREATE DATABASE {db_name};")
    admin_conn.close()

    test_db_url = f"{LOCAL_PG_URL}/{db_name}"
    try:
        # Step 1: Create incomplete sales_records with only order_id (missing 13 columns!)
        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE public.sales_records (order_id bigint primary key);")
            cur.execute("CREATE TABLE public.deployment_audit_test (id serial primary key);")
            conn.commit()
        conn.close()

        # Step 2: mark-applied with enforce_schema MUST fail due to missing columns
        ok_fail = mark_baseline_applied(test_db_url, ["01"], migrations_dir=MIGRATIONS_DIR, enforce_schema=True)
        assert ok_fail is False, "enforce_schema=True must fail when table is missing required columns"

        # Verify nothing was committed to _schema_migrations
        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public._schema_migrations;")
            cnt = cur.fetchone()[0]
            assert cnt == 0
        conn.close()

        # Step 3: Now apply complete schema for 01
        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("DROP TABLE public.sales_records;")
            cur.execute("DROP TABLE public.deployment_audit_test;")
            sql_01 = (MIGRATIONS_DIR / "01_init_sdoqap_schema.sql").read_text(encoding="utf-8")
            cur.execute(sql_01)
            conn.commit()
        conn.close()

        # Step 4: mark-applied with enforce_schema MUST now succeed
        ok_pass = mark_baseline_applied(test_db_url, ["01"], migrations_dir=MIGRATIONS_DIR, enforce_schema=True)
        assert ok_pass is True, "enforce_schema=True must succeed when all expected columns exist"
    finally:
        admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        admin_conn.close()


@pytest.mark.skipif(not is_local_postgres_available(), reason="Local PostgreSQL proxy not running")
def test_enforce_schema_rejects_missing_primary_key_or_index():
    """
    Verifies that --enforce-schema strictly rejects marking a migration as applied
    when a table has all required columns, but is missing its primary key or indexes.
    """
    db_name = "sdoqap_test_constraint_enforce"
    admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
    admin_conn.autocommit = True
    with admin_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        cur.execute(f"CREATE DATABASE {db_name};")
    admin_conn.close()

    test_db_url = f"{LOCAL_PG_URL}/{db_name}"
    try:
        # Step 1: Create student_course_scores with all 8 columns BUT WITHOUT PRIMARY KEY and WITHOUT INDEXES
        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE public.student_course_scores (
                    dirty_row_id BIGINT NOT NULL,
                    record_id INTEGER NOT NULL,
                    student_id INTEGER NOT NULL,
                    course VARCHAR(100) NOT NULL,
                    score NUMERIC(5, 2) NOT NULL,
                    semester VARCHAR(20) NOT NULL,
                    study_hours INTEGER NOT NULL,
                    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
                );
            """)
            conn.commit()
        conn.close()

        # Step 2: mark-applied with enforce_schema MUST fail because PK and indexes are missing
        ok_fail = mark_baseline_applied(test_db_url, ["03"], migrations_dir=MIGRATIONS_DIR, enforce_schema=True)
        assert ok_fail is False, "enforce_schema=True must reject table lacking primary key or indexes"

        # Verify nothing recorded in _schema_migrations
        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public._schema_migrations;")
            assert cur.fetchone()[0] == 0
        conn.close()

        # Step 3: Now apply full migration 03 with PK and indexes
        conn = psycopg2.connect(test_db_url)
        with conn.cursor() as cur:
            cur.execute("DROP TABLE public.student_course_scores;")
            sql_03 = (MIGRATIONS_DIR / "03_init_student_course_scores.sql").read_text(encoding="utf-8")
            cur.execute(sql_03)
            conn.commit()
        conn.close()

        # Step 4: mark-applied with enforce_schema MUST now pass
        ok_pass = mark_baseline_applied(test_db_url, ["03"], migrations_dir=MIGRATIONS_DIR, enforce_schema=True)
        assert ok_pass is True, "enforce_schema=True must pass when all columns, PKs, and indexes exist"
    finally:
        admin_conn = psycopg2.connect(f"{LOCAL_PG_URL}/postgres")
        admin_conn.autocommit = True
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {db_name};")
        admin_conn.close()

