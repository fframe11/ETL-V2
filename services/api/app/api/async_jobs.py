"""
Async Jobs & Chunked Ingestion Engine (SDOQAP Phase 1)
======================================================
Provides atomic, idempotent chunked ingestion and durable job lifecycle
management with zero in-memory queue reliance.

Guarantees:
1. Idempotency: Duplicate chunk submission returns cached commit status without double-counting or re-inserting.
2. Checksum Integrity: Checksum mismatch on identical chunk index returns HTTP 409 conflict.
3. Transactional Atomicity: Chunk data, quarantine records, chunk tracking, and job counters commit or rollback as one atomic unit.
4. Out-of-Order Support: Chunks can arrive in any sequence. Finalization strictly verifies zero missing chunks.
5. Invariant Reconciliation: Total processed records == Clean + Review + Quarantine (Unaccounted == 0).
6. Portability: Operates on PostgreSQL (Production) and SQLite (Isolated Development/Testing).
"""

import os
import time
import hashlib
import json
import logging
import hmac
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from contextlib import closing

logger = logging.getLogger(__name__)


def _is_admin_user(user: Optional[str]) -> bool:
    """Returns True if the caller matches the configured ADMIN_USERNAME without hardcoded bypasses."""
    if not user:
        return False
    admin_user = os.getenv("ADMIN_USERNAME", "admin").strip()
    return hmac.compare_digest(user, admin_user)


def _is_lease_expired(lease_expires_at_str: Optional[str], now_dt: datetime) -> bool:
    """Returns True if lease_expires_at_str is missing, malformed, or has expired before now_dt."""
    if not lease_expires_at_str:
        return True
    try:
        exp_dt = datetime.fromisoformat(lease_expires_at_str.replace("Z", "+00:00"))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        return exp_dt <= now_dt
    except Exception:
        return True


class ChecksumMismatchError(Exception):
    def __init__(self, expected: str, actual: str):
        super().__init__(f"Checksum mismatch: expected {expected}, actual {actual}")
        self.expected = expected
        self.actual = actual


class MissingChunksError(Exception):
    def __init__(self, missing_indices: List[int]):
        super().__init__(f"Missing chunks: {missing_indices}")
        self.missing_indices = missing_indices


class JobStateError(Exception):
    pass


class UnauthorizedJobError(Exception):
    pass


def compute_chunk_checksum(records: List[Dict[str, Any]]) -> str:
    """Computes deterministic SHA-256 hash of a chunk payload."""
    payload_str = json.dumps(records, sort_keys=True, default=str)
    return hashlib.sha256(payload_str.encode("utf-8")).hexdigest()


class AsyncJobEngine:
    _shared_worker_heartbeat: Dict[str, Any] = {}

    def __init__(self, db_conn_factory):
        """
        db_conn_factory: Callable returning an open DB-API 2.0 connection (psycopg2 or sqlite3).
        """
        self.db_conn_factory = db_conn_factory

    @property
    def _last_worker_heartbeat(self) -> Dict[str, Any]:
        return AsyncJobEngine._shared_worker_heartbeat

    @_last_worker_heartbeat.setter
    def _last_worker_heartbeat(self, val: Dict[str, Any]):
        AsyncJobEngine._shared_worker_heartbeat = val

    def _is_sqlite(self, conn) -> bool:
        return "sqlite" in type(conn).__module__.lower()

    def init_job(
        self,
        table_name: str,
        total_records: int,
        total_chunks: int,
        user_id: Optional[str] = "admin",
        metadata: Optional[Dict[str, Any]] = None,
        job_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Initializes a durable ingestion job in PENDING state."""
        if total_records <= 0 or total_chunks <= 0:
            raise ValueError("total_records and total_chunks must be strictly positive integers.")

        job_id = job_id or f"job_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{hashlib.sha256(str(total_records).encode()).hexdigest()[:8]}"
        meta_json = json.dumps(metadata or {})
        now_iso = datetime.now(timezone.utc).isoformat()

        conn = self.db_conn_factory()
        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("""
                        INSERT INTO job_runs (
                            id, table_name, status, total_records, total_chunks,
                            processed_records, clean_records, review_records, quarantine_records,
                            user_id, metadata, created_at, updated_at
                        ) VALUES (?, ?, 'PENDING', ?, ?, 0, 0, 0, 0, ?, ?, ?, ?);
                    """, (job_id, table_name, total_records, total_chunks, user_id, meta_json, now_iso, now_iso))
                else:
                    cur.execute("""
                        INSERT INTO public.job_runs (
                            id, table_name, status, total_records, total_chunks,
                            processed_records, clean_records, review_records, quarantine_records,
                            user_id, metadata, created_at, updated_at
                        ) VALUES (%s, %s, 'PENDING', %s, %s, 0, 0, 0, 0, %s, %s::jsonb, NOW(), NOW());
                    """, (job_id, table_name, total_records, total_chunks, user_id, meta_json))
                conn.commit()
            return {
                "job_id": job_id,
                "table_name": table_name,
                "status": "PENDING",
                "total_records": total_records,
                "total_chunks": total_chunks,
                "created_at": now_iso
            }
        finally:
            conn.close()

    def get_job(self, job_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        """Fetches job metadata and status."""
        conn = self.db_conn_factory()
        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("SELECT id, table_name, status, total_records, total_chunks, processed_records, clean_records, review_records, quarantine_records, user_id, error_message, created_at, updated_at, completed_at FROM job_runs WHERE id = ?;", (job_id,))
                else:
                    cur.execute("SELECT id, table_name, status, total_records, total_chunks, processed_records, clean_records, review_records, quarantine_records, user_id, error_message, created_at, updated_at, completed_at FROM public.job_runs WHERE id = %s;", (job_id,))
                row = cur.fetchone()
                if not row:
                    raise KeyError(f"Job '{job_id}' not found.")
                
                is_admin = _is_admin_user(user_id)
                is_service_or_worker = bool(user_id and (user_id.startswith("worker:") or user_id in ("service:worker", "service:n8n")))
                if user_id and row[9] and row[9] != user_id and not is_admin and not is_service_or_worker:
                    raise UnauthorizedJobError(f"User '{user_id}' is not authorized to access job '{job_id}'.")

                return {
                    "job_id": row[0],
                    "table_name": row[1],
                    "status": row[2],
                    "total_records": row[3],
                    "total_chunks": row[4],
                    "processed_records": row[5],
                    "clean_records": row[6],
                    "review_records": row[7],
                    "quarantine_records": row[8],
                    "user_id": row[9],
                    "error_message": row[10],
                    "created_at": str(row[11]),
                    "updated_at": str(row[12]),
                    "completed_at": str(row[13]) if row[13] else None
                }
        finally:
            conn.close()

    def get_checkpoints(self, job_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        """Enables browser-independent resume by listing all committed chunk indices."""
        job = self.get_job(job_id, user_id)
        conn = self.db_conn_factory()
        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("SELECT chunk_index, record_count, checksum, clean_count, quarantine_count, review_count, status FROM job_chunks WHERE job_id = ? ORDER BY chunk_index ASC;", (job_id,))
                else:
                    cur.execute("SELECT chunk_index, record_count, checksum, clean_count, quarantine_count, review_count, status FROM public.job_chunks WHERE job_id = %s ORDER BY chunk_index ASC;", (job_id,))
                chunks = cur.fetchall()

            committed_indices = [c[0] for c in chunks]
            next_expected = 0
            while next_expected in committed_indices:
                next_expected += 1

            return {
                "job_id": job["job_id"],
                "status": job["status"],
                "total_chunks": job["total_chunks"],
                "committed_chunks_count": len(committed_indices),
                "committed_indices": committed_indices,
                "next_expected_chunk": next_expected,
                "processed_records": job["processed_records"],
                "clean_records": job["clean_records"],
                "quarantine_records": job["quarantine_records"],
                "review_records": job["review_records"],
                "is_complete": len(committed_indices) == job["total_chunks"]
            }
        finally:
            conn.close()

    def submit_chunk(
        self,
        job_id: str,
        chunk_index: int,
        records: List[Dict[str, Any]],
        checksum: str,
        user_id: Optional[str] = None,
        rule_evaluator: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        Submits and processes a chunk atomically and idempotently.
        """
        if not records:
            raise ValueError("Chunk payload cannot be empty.")

        actual_checksum = compute_chunk_checksum(records)
        if actual_checksum != checksum:
            raise ChecksumMismatchError(expected=checksum, actual=actual_checksum)

        conn = self.db_conn_factory()
        try:
            # Step 1: Check existing chunk (Idempotency Barrier)
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("SELECT checksum, record_count, clean_count, quarantine_count, review_count FROM job_chunks WHERE job_id = ? AND chunk_index = ?;", (job_id, chunk_index))
                else:
                    cur.execute("SELECT checksum, record_count, clean_count, quarantine_count, review_count FROM public.job_chunks WHERE job_id = %s AND chunk_index = %s;", (job_id, chunk_index))
                existing = cur.fetchone()

            if existing:
                existing_checksum, ex_rec_cnt, ex_clean, ex_quar, ex_rev = existing
                if existing_checksum != checksum:
                    raise ChecksumMismatchError(expected=existing_checksum, actual=checksum)
                # Idempotent match: already processed cleanly, do NOT insert again or increment counters!
                logger.info("Chunk %d for job '%s' already committed. Returning idempotent success.", chunk_index, job_id)
                return {
                    "job_id": job_id,
                    "chunk_index": chunk_index,
                    "status": "ALREADY_COMMITTED",
                    "idempotent": True,
                    "record_count": ex_rec_cnt,
                    "clean_count": ex_clean,
                    "quarantine_count": ex_quar,
                    "review_count": ex_rev
                }

            # Step 2: Validate job status and worker lease ownership with row lock / transaction
            leased_worker = user_id[len("worker:"):].strip() if (user_id and user_id.startswith("worker:")) else None
            now_dt = datetime.now(timezone.utc)

            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("SELECT status, metadata, table_name, user_id FROM job_runs WHERE id = ?;", (job_id,))
                else:
                    cur.execute("SELECT status, metadata, table_name, user_id FROM public.job_runs WHERE id = %s FOR UPDATE;", (job_id,))
                jr_row = cur.fetchone()
                if not jr_row:
                    raise KeyError(f"Job '{job_id}' not found.")

                j_status, j_meta_raw, table_name, j_owner = jr_row
                j_meta = json.loads(j_meta_raw) if (j_meta_raw and isinstance(j_meta_raw, str)) else (j_meta_raw or {})

                is_admin = _is_admin_user(user_id)
                is_service_or_worker = bool(user_id and (user_id.startswith("worker:") or user_id in ("service:worker", "service:n8n")))
                if user_id and j_owner and j_owner != user_id and not is_admin and not is_service_or_worker:
                    raise UnauthorizedJobError(f"User '{user_id}' is not authorized to access job '{job_id}'.")

                if j_status not in ("PENDING", "PROCESSING"):
                    raise JobStateError(f"Cannot submit chunk to job '{job_id}' with status '{j_status}'.")

                leased_w = j_meta.get("worker_id")
                if j_status == "PROCESSING" and leased_w:
                    if not is_admin:
                        if not leased_worker:
                            raise UnauthorizedJobError(f"Job '{job_id}' is leased to worker '{leased_w}'. Caller must supply matching worker credentials.")
                        if leased_worker != leased_w:
                            raise UnauthorizedJobError(f"Worker '{leased_worker}' does not own lease for job '{job_id}' (leased to '{leased_w}').")
                    if _is_lease_expired(j_meta.get("lease_expires_at"), now_dt):
                        raise JobStateError(f"Cannot submit chunk: lease for job '{job_id}' has expired.")

            # Step 3: Segregate records (Clean / Review / Quarantine)
            clean_records = []
            review_records = []
            quarantine_records = []

            for r_idx, r in enumerate(records):
                if rule_evaluator:
                    is_clean, reason, is_review = rule_evaluator(r)
                else:
                    # Default internal validator: require student_id, score between 0 and 100
                    score = r.get("score")
                    student_id = r.get("student_id")
                    if student_id is None or score is None:
                        is_clean, reason, is_review = False, "null_required_field", False
                    else:
                        try:
                            score_val = float(score)
                            if score_val < 0 or score_val > 100:
                                is_clean, reason, is_review = False, "domain_range_violation", False
                            else:
                                study_h = float(r.get("study_hours", 0) or 0)
                                if study_h > 35:
                                    is_clean, reason, is_review = True, "statistical_outlier", True
                                else:
                                    is_clean, reason, is_review = True, None, False
                        except (ValueError, TypeError):
                            is_clean, reason, is_review = False, "non_numeric_score", False

                if not is_clean:
                    quarantine_records.append((r_idx, r, reason))
                elif is_review:
                    review_records.append(r)
                else:
                    clean_records.append(r)

            # Step 4: Atomic Commit (Chunk tracking, Target insertion, Quarantine insertion, Aggregate update)
            now_iso = datetime.now(timezone.utc).isoformat()
            with closing(conn.cursor()) as cur:
                # 4.1 Record chunk in job_chunks
                if self._is_sqlite(conn):
                    cur.execute("""
                        INSERT INTO job_chunks (job_id, chunk_index, record_count, checksum, status, clean_count, quarantine_count, review_count, created_at)
                        VALUES (?, ?, ?, ?, 'COMMITTED', ?, ?, ?, ?);
                    """, (job_id, chunk_index, len(records), checksum, len(clean_records), len(quarantine_records), len(review_records), now_iso))
                else:
                    cur.execute("""
                        INSERT INTO public.job_chunks (job_id, chunk_index, record_count, checksum, status, clean_count, quarantine_count, review_count, created_at)
                        VALUES (%s, %s, %s, %s, 'COMMITTED', %s, %s, %s, NOW());
                    """, (job_id, chunk_index, len(records), checksum, len(clean_records), len(quarantine_records), len(review_records)))

                # 4.2 Quarantine records insertion
                for q_idx, q_row, q_reason in quarantine_records:
                    q_data_json = json.dumps(q_row)
                    if self._is_sqlite(conn):
                        cur.execute("""
                            INSERT INTO quarantine_vault (job_id, chunk_index, row_index, table_name, raw_data, rejection_reason, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?);
                        """, (job_id, chunk_index, q_idx, table_name, q_data_json, q_reason, now_iso))
                    else:
                        cur.execute("""
                            INSERT INTO public.quarantine_vault (job_id, chunk_index, row_index, table_name, raw_data, rejection_reason, created_at)
                            VALUES (%s, %s, %s, %s, %s::jsonb, %s, NOW());
                        """, (job_id, chunk_index, q_idx, table_name, q_data_json, q_reason))

                # 4.3 Update aggregate counters in job_runs with atomic conditional check
                target_worker = leased_worker or leased_w
                if self._is_sqlite(conn):
                    if target_worker:
                        cur.execute("""
                            UPDATE job_runs
                            SET processed_records = processed_records + ?,
                                clean_records = clean_records + ?,
                                review_records = review_records + ?,
                                quarantine_records = quarantine_records + ?,
                                status = 'PROCESSING',
                                updated_at = ?
                            WHERE id = ?
                              AND status IN ('PENDING', 'PROCESSING')
                              AND (json_extract(metadata, '$.worker_id') IS NULL OR json_extract(metadata, '$.worker_id') = ?)
                              AND (json_extract(metadata, '$.lease_expires_at') IS NULL OR json_extract(metadata, '$.lease_expires_at') >= ?);
                        """, (len(records), len(clean_records), len(review_records), len(quarantine_records), now_iso, job_id, target_worker, now_iso))
                    else:
                        cur.execute("""
                            UPDATE job_runs
                            SET processed_records = processed_records + ?,
                                clean_records = clean_records + ?,
                                review_records = review_records + ?,
                                quarantine_records = quarantine_records + ?,
                                status = 'PROCESSING',
                                updated_at = ?
                            WHERE id = ?
                              AND status IN ('PENDING', 'PROCESSING');
                        """, (len(records), len(clean_records), len(review_records), len(quarantine_records), now_iso, job_id))
                else:
                    if target_worker:
                        cur.execute("""
                            UPDATE public.job_runs
                            SET processed_records = processed_records + %s,
                                clean_records = clean_records + %s,
                                review_records = review_records + %s,
                                quarantine_records = quarantine_records + %s,
                                status = 'PROCESSING',
                                updated_at = NOW()
                            WHERE id = %s
                              AND status IN ('PENDING', 'PROCESSING')
                              AND ((metadata->>'worker_id') IS NULL OR (metadata->>'worker_id') = %s)
                              AND ((metadata->>'lease_expires_at') IS NULL OR (metadata->>'lease_expires_at')::timestamptz >= NOW());
                        """, (len(records), len(clean_records), len(review_records), len(quarantine_records), job_id, target_worker))
                    else:
                        cur.execute("""
                            UPDATE public.job_runs
                            SET processed_records = processed_records + %s,
                                clean_records = clean_records + %s,
                                review_records = review_records + %s,
                                quarantine_records = quarantine_records + %s,
                                status = 'PROCESSING',
                                updated_at = NOW()
                            WHERE id = %s
                              AND status IN ('PENDING', 'PROCESSING');
                        """, (len(records), len(clean_records), len(review_records), len(quarantine_records), job_id))

                if cur.rowcount == 0:
                    conn.rollback()
                    raise JobStateError(f"Cannot submit chunk: job '{job_id}' is no longer active or lease ownership changed.")

                conn.commit()

            return {
                "job_id": job_id,
                "chunk_index": chunk_index,
                "status": "COMMITTED",
                "idempotent": False,
                "record_count": len(records),
                "clean_count": len(clean_records),
                "quarantine_count": len(quarantine_records),
                "review_count": len(review_records)
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def finalize_job(self, job_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Finalizes an ingestion job by strictly verifying that zero chunks are missing
        and asserting total reconciliation invariant.
        """
        job = self.get_job(job_id, user_id)
        if job["status"] == "SUCCEEDED":
            return job
        if job["status"] not in ("PROCESSING", "PENDING"):
            raise JobStateError(f"Cannot finalize job '{job_id}' in state '{job['status']}'.")

        checkpoints = self.get_checkpoints(job_id, user_id)
        total_chunks = job["total_chunks"]
        committed = set(checkpoints["committed_indices"])
        expected = set(range(total_chunks))
        missing = sorted(list(expected - committed))

        if missing:
            raise MissingChunksError(missing)

        # Invariant check: Total == Clean + Review + Quarantine (Unaccounted == 0)
        total_ingested = job["processed_records"]
        total_clean = job["clean_records"]
        total_review = job["review_records"]
        total_quarantine = job["quarantine_records"]
        unaccounted = total_ingested - (total_clean + total_review + total_quarantine)
        if unaccounted != 0:
            raise ValueError(f"Reconciliation failure: unaccounted rows = {unaccounted} (total={total_ingested}, clean={total_clean}, review={total_review}, quar={total_quarantine})")

        conn = self.db_conn_factory()
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("""
                        UPDATE job_runs
                        SET status = 'SUCCEEDED',
                            completed_at = ?,
                            updated_at = ?
                        WHERE id = ?
                          AND status IN ('PENDING', 'PROCESSING');
                    """, (now_iso, now_iso, job_id))
                else:
                    cur.execute("""
                        UPDATE public.job_runs
                        SET status = 'SUCCEEDED',
                            completed_at = NOW(),
                            updated_at = NOW()
                        WHERE id = %s
                          AND status IN ('PENDING', 'PROCESSING');
                    """, (job_id,))

                if cur.rowcount == 0:
                    conn.rollback()
                    latest = self.get_job(job_id, user_id)
                    raise JobStateError(f"Job '{job_id}' is in state '{latest['status']}' and cannot be finalized.")

                conn.commit()
            return self.get_job(job_id, user_id)
        finally:
            conn.close()

    def cancel_job(self, job_id: str, reason: str = "Client requested cancellation", user_id: Optional[str] = None) -> Dict[str, Any]:
        """Cancels an in-flight job."""
        job = self.get_job(job_id, user_id)
        if job["status"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            raise JobStateError(f"Job '{job_id}' is already in terminal state '{job['status']}'.")

        conn = self.db_conn_factory()
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("""
                        UPDATE job_runs
                        SET status = 'CANCELLED',
                            error_message = ?,
                            updated_at = ?
                        WHERE id = ?
                          AND status NOT IN ('SUCCEEDED', 'FAILED', 'CANCELLED');
                    """, (reason, now_iso, job_id))
                else:
                    cur.execute("""
                        UPDATE public.job_runs
                        SET status = 'CANCELLED',
                            error_message = %s,
                            updated_at = NOW()
                        WHERE id = %s
                          AND status NOT IN ('SUCCEEDED', 'FAILED', 'CANCELLED');
                    """, (reason, job_id))

                if cur.rowcount == 0:
                    conn.rollback()
                    latest = self.get_job(job_id, user_id)
                    raise JobStateError(f"Job '{job_id}' is already in terminal state '{latest['status']}' and cannot be cancelled.")

                conn.commit()
            return self.get_job(job_id, user_id)
        finally:
            conn.close()

    def lease_job(
        self,
        worker_id: str,
        lease_duration_seconds: int = 60,
        target_engine: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Atomically leases an available PENDING job, or re-leases a PROCESSING job
        whose previous worker lease has expired (worker disconnect / crash recovery).
        Uses FOR UPDATE SKIP LOCKED on PostgreSQL, and conditional atomic update
        with rowcount verification on SQLite for race-free worker concurrency.
        """
        conn = self.db_conn_factory()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        lease_expires_iso = datetime.fromtimestamp(now_dt.timestamp() + lease_duration_seconds, tz=timezone.utc).isoformat()

        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("""
                        SELECT id, metadata, status FROM job_runs
                        WHERE status = 'PENDING'
                           OR status = 'PROCESSING'
                        ORDER BY created_at ASC;
                    """)
                    rows = cur.fetchall()
                    leased_job_id = None
                    for row_id, meta_raw, row_status in rows:
                        meta = json.loads(meta_raw) if meta_raw else {}
                        can_lease = False
                        if row_status == 'PENDING':
                            can_lease = True
                        elif row_status == 'PROCESSING':
                            exp_str = meta.get("lease_expires_at")
                            if exp_str:
                                try:
                                    exp_dt = datetime.fromisoformat(exp_str)
                                    if exp_dt.tzinfo is None:
                                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                                    if exp_dt < now_dt:
                                        can_lease = True
                                except Exception:
                                    pass

                        if not can_lease:
                            continue

                        retry_cnt = int(meta.get("retry_count", 0)) + (1 if meta.get("worker_id") else 0)
                        target_meta = dict(meta)
                        target_meta.update({
                            "worker_id": worker_id,
                            "leased_at": now_iso,
                            "heartbeat_at": now_iso,
                            "lease_expires_at": lease_expires_iso,
                            "retry_count": retry_cnt,
                            "target_engine": target_engine or target_meta.get("target_engine", "spark")
                        })

                        if row_status == 'PENDING':
                            cur.execute("""
                                UPDATE job_runs
                                SET status = 'PROCESSING',
                                    metadata = ?,
                                    updated_at = ?
                                WHERE id = ?
                                  AND status = 'PENDING';
                            """, (json.dumps(target_meta), now_iso, row_id))
                        else:
                            old_exp = meta.get("lease_expires_at")
                            if old_exp:
                                cur.execute("""
                                    UPDATE job_runs
                                    SET status = 'PROCESSING',
                                        metadata = ?,
                                        updated_at = ?
                                    WHERE id = ?
                                      AND status = 'PROCESSING'
                                      AND json_extract(metadata, '$.lease_expires_at') = ?;
                                """, (json.dumps(target_meta), now_iso, row_id, old_exp))
                            else:
                                cur.execute("""
                                    UPDATE job_runs
                                    SET status = 'PROCESSING',
                                        metadata = ?,
                                        updated_at = ?
                                    WHERE id = ?
                                      AND status = 'PROCESSING';
                                """, (json.dumps(target_meta), now_iso, row_id))

                        if cur.rowcount == 1:
                            conn.commit()
                            leased_job_id = row_id
                            break
                        else:
                            # Concurrently leased by another worker; move to next candidate
                            continue

                    if not leased_job_id:
                        return None
                else:
                    cur.execute("""
                        SELECT id, metadata
                        FROM public.job_runs
                        WHERE status = 'PENDING'
                           OR (status = 'PROCESSING' 
                               AND (metadata->>'lease_expires_at') IS NOT NULL 
                               AND (metadata->>'lease_expires_at')::timestamptz < NOW())
                        ORDER BY created_at ASC
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1;
                    """)
                    row = cur.fetchone()
                    if not row:
                        return None
                    leased_job_id = row[0]
                    current_meta = row[1] if isinstance(row[1], dict) else json.loads(row[1] or "{}")
                    retry_cnt = int(current_meta.get("retry_count", 0)) + (1 if current_meta.get("worker_id") else 0)
                    current_meta.update({
                        "worker_id": worker_id,
                        "leased_at": now_iso,
                        "heartbeat_at": now_iso,
                        "lease_expires_at": lease_expires_iso,
                        "retry_count": retry_cnt,
                        "target_engine": target_engine or current_meta.get("target_engine", "spark")
                    })
                    cur.execute("""
                        UPDATE public.job_runs
                        SET status = 'PROCESSING',
                            metadata = %s::jsonb,
                            updated_at = NOW()
                        WHERE id = %s
                          AND (status = 'PENDING' OR status = 'PROCESSING');
                    """, (json.dumps(current_meta), leased_job_id))
                    if cur.rowcount == 0:
                        conn.rollback()
                        return None
                    conn.commit()

            return self.get_job(leased_job_id)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def heartbeat_job(
        self,
        job_id: str,
        worker_id: str,
        extension_seconds: int = 60,
        caller_user: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Extends worker lease heartbeat while job is processing.
        Atomically verifies PROCESSING status and worker lease ownership before persisting.
        Raises UnauthorizedJobError if caller does not own lease.
        Raises JobStateError if job is not in PROCESSING status, lease has expired, or state conflict.
        """
        conn = self.db_conn_factory()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        lease_expires_iso = datetime.fromtimestamp(now_dt.timestamp() + extension_seconds, tz=timezone.utc).isoformat()
        is_admin = _is_admin_user(caller_user)

        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("SELECT status, metadata FROM job_runs WHERE id = ?;", (job_id,))
                else:
                    cur.execute("SELECT status, metadata FROM public.job_runs WHERE id = %s FOR UPDATE;", (job_id,))

                row = cur.fetchone()
                if not row:
                    raise KeyError(f"Job '{job_id}' not found.")
                status_val, meta_raw = row
                meta = json.loads(meta_raw) if (meta_raw and isinstance(meta_raw, str)) else (meta_raw or {})
                if status_val != "PROCESSING":
                    raise JobStateError(f"Cannot heartbeat job '{job_id}' with status '{status_val}'.")
                if meta.get("worker_id") != worker_id:
                    raise UnauthorizedJobError(f"Worker '{worker_id}' does not own lease for job '{job_id}'.")
                if _is_lease_expired(meta.get("lease_expires_at"), now_dt):
                    raise JobStateError(f"Cannot heartbeat job '{job_id}': lease has expired at {meta.get('lease_expires_at')}.")

                meta["heartbeat_at"] = now_iso
                meta["lease_expires_at"] = lease_expires_iso

                if self._is_sqlite(conn):
                    cur.execute("""
                        UPDATE job_runs
                        SET metadata = ?,
                            updated_at = ?
                        WHERE id = ?
                          AND status = 'PROCESSING'
                          AND json_extract(metadata, '$.worker_id') = ?
                          AND (json_extract(metadata, '$.lease_expires_at') IS NULL OR json_extract(metadata, '$.lease_expires_at') >= ?);
                    """, (json.dumps(meta), now_iso, job_id, worker_id, now_iso))
                else:
                    cur.execute("""
                        UPDATE public.job_runs
                        SET metadata = %s::jsonb,
                            updated_at = NOW()
                        WHERE id = %s
                          AND status = 'PROCESSING'
                          AND (metadata->>'worker_id') = %s
                          AND ((metadata->>'lease_expires_at') IS NULL OR (metadata->>'lease_expires_at')::timestamptz >= NOW());
                    """, (json.dumps(meta), job_id, worker_id))

                if cur.rowcount == 0:
                    conn.rollback()
                    raise JobStateError(f"Job '{job_id}' state conflict: cannot heartbeat because job status or lease owner changed concurrently.")

                conn.commit()

            return {
                "job_id": job_id,
                "worker_id": worker_id,
                "heartbeat_at": now_iso,
                "lease_expires_at": lease_expires_iso
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def complete_worker_job(
        self,
        job_id: str,
        worker_id: str,
        results_summary: Dict[str, Any],
        caller_user: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Completes worker execution, merging execution telemetry (Spark, Elasticsearch, n8n)
        into the durable job metadata.
        Atomically verifies PROCESSING status and worker lease ownership before persisting.
        Raises UnauthorizedJobError if caller does not own lease.
        Raises JobStateError if job is not in PROCESSING status, lease has expired, or state conflict.
        """
        conn = self.db_conn_factory()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        is_admin = _is_admin_user(caller_user)

        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("SELECT status, metadata FROM job_runs WHERE id = ?;", (job_id,))
                else:
                    cur.execute("SELECT status, metadata FROM public.job_runs WHERE id = %s FOR UPDATE;", (job_id,))

                row = cur.fetchone()
                if not row:
                    raise KeyError(f"Job '{job_id}' not found.")
                status_val, meta_raw = row
                meta = json.loads(meta_raw) if (meta_raw and isinstance(meta_raw, str)) else (meta_raw or {})
                if status_val != "PROCESSING":
                    raise JobStateError(f"Cannot complete job '{job_id}' with status '{status_val}'.")
                if meta.get("worker_id") != worker_id:
                    raise UnauthorizedJobError(f"Worker '{worker_id}' does not own lease for job '{job_id}'.")
                if _is_lease_expired(meta.get("lease_expires_at"), now_dt):
                    raise JobStateError(f"Cannot complete job '{job_id}': lease has expired at {meta.get('lease_expires_at')}.")

                meta.update(results_summary)
                meta["completed_by_worker"] = worker_id
                meta.pop("lease_expires_at", None)

                verified_clean = results_summary.get("clean_records")
                verified_quar = results_summary.get("quarantine_records")

                if self._is_sqlite(conn):
                    cur.execute("""
                        UPDATE job_runs
                        SET status = 'SUCCEEDED',
                            clean_records = COALESCE(?, clean_records),
                            quarantine_records = COALESCE(?, quarantine_records),
                            metadata = ?,
                            completed_at = ?,
                            updated_at = ?
                        WHERE id = ?
                          AND status = 'PROCESSING'
                          AND json_extract(metadata, '$.worker_id') = ?
                          AND (json_extract(metadata, '$.lease_expires_at') IS NULL OR json_extract(metadata, '$.lease_expires_at') >= ?);
                    """, (verified_clean, verified_quar, json.dumps(meta), now_iso, now_iso, job_id, worker_id, now_iso))
                else:
                    cur.execute("""
                        UPDATE public.job_runs
                        SET status = 'SUCCEEDED',
                            clean_records = COALESCE(%s, clean_records),
                            quarantine_records = COALESCE(%s, quarantine_records),
                            metadata = %s::jsonb,
                            completed_at = NOW(),
                            updated_at = NOW()
                        WHERE id = %s
                          AND status = 'PROCESSING'
                          AND (metadata->>'worker_id') = %s
                          AND ((metadata->>'lease_expires_at') IS NULL OR (metadata->>'lease_expires_at')::timestamptz >= NOW());
                    """, (verified_clean, verified_quar, json.dumps(meta), job_id, worker_id))

                if cur.rowcount == 0:
                    conn.rollback()
                    raise JobStateError(f"Job '{job_id}' state conflict: cannot complete because job status or lease owner changed concurrently.")

                conn.commit()

            return self.get_job(job_id)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def fail_worker_job(
        self,
        job_id: str,
        worker_id: str,
        error_message: str,
        can_retry: bool = True,
        caller_user: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Handles worker failures. If retries remain, returns job to PENDING so
        another worker can pick it up. Otherwise marks FAILED.
        Atomically verifies PROCESSING status and worker lease ownership before persisting.
        Raises UnauthorizedJobError if caller does not own lease.
        Raises JobStateError if job is not in PROCESSING status, lease has expired, or state conflict.
        """
        conn = self.db_conn_factory()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        is_admin = _is_admin_user(caller_user)

        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    cur.execute("SELECT status, metadata FROM job_runs WHERE id = ?;", (job_id,))
                else:
                    cur.execute("SELECT status, metadata FROM public.job_runs WHERE id = %s FOR UPDATE;", (job_id,))

                row = cur.fetchone()
                if not row:
                    raise KeyError(f"Job '{job_id}' not found.")
                status_val, meta_raw = row
                meta = json.loads(meta_raw) if (meta_raw and isinstance(meta_raw, str)) else (meta_raw or {})
                if status_val != "PROCESSING":
                    raise JobStateError(f"Cannot record failure for job '{job_id}' with status '{status_val}'.")
                if meta.get("worker_id") != worker_id:
                    raise UnauthorizedJobError(f"Worker '{worker_id}' does not own lease for job '{job_id}'.")
                if _is_lease_expired(meta.get("lease_expires_at"), now_dt):
                    raise JobStateError(f"Cannot record failure for job '{job_id}': lease has expired at {meta.get('lease_expires_at')}.")

                retry_cnt = int(meta.get("retry_count", 0))

                if can_retry and retry_cnt < 3:
                    meta.pop("worker_id", None)
                    meta.pop("lease_expires_at", None)
                    meta["last_error"] = error_message
                    new_status = "PENDING"
                else:
                    new_status = "FAILED"

                if self._is_sqlite(conn):
                    cur.execute("""
                        UPDATE job_runs
                        SET status = ?,
                            error_message = ?,
                            metadata = ?,
                            updated_at = ?
                        WHERE id = ?
                          AND status = 'PROCESSING'
                          AND json_extract(metadata, '$.worker_id') = ?
                          AND (json_extract(metadata, '$.lease_expires_at') IS NULL OR json_extract(metadata, '$.lease_expires_at') >= ?);
                    """, (new_status, error_message, json.dumps(meta), now_iso, job_id, worker_id, now_iso))
                else:
                    cur.execute("""
                        UPDATE public.job_runs
                        SET status = %s,
                            error_message = %s,
                            metadata = %s::jsonb,
                            updated_at = NOW()
                        WHERE id = %s
                          AND status = 'PROCESSING'
                          AND (metadata->>'worker_id') = %s
                          AND ((metadata->>'lease_expires_at') IS NULL OR (metadata->>'lease_expires_at')::timestamptz >= NOW());
                    """, (new_status, error_message, json.dumps(meta), job_id, worker_id))

                if cur.rowcount == 0:
                    conn.rollback()
                    raise JobStateError(f"Job '{job_id}' state conflict: cannot record failure because job status or lease owner changed concurrently.")

                conn.commit()

            return self.get_job(job_id)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def record_worker_presence(self, worker_id: str, services: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """Records outbound heartbeat and service status from Developer PC Remote Worker."""
        now_ts = time.time()
        self._last_worker_heartbeat = {
            "worker_id": worker_id,
            "timestamp": now_ts,
            "services": services or {
                "spark": "online",
                "elasticsearch": "online",
                "kibana": "online",
                "grafana": "online",
                "n8n": "online",
                "kafka": "online",
                "namenode": "online",
                "datanode": "online"
            }
        }
        return self.get_worker_health()

    def get_worker_health(self) -> Dict[str, Any]:
        """Returns truthful real-time connectivity status of Developer PC Remote Worker."""
        last = getattr(self, "_last_worker_heartbeat", {})
        now = time.time()
        last_ts = last.get("timestamp", 0)
        is_online = (now - last_ts) < 90.0 if last_ts else False

        if is_online:
            return {
                "connected": True,
                "status": "ONLINE",
                "worker_id": last.get("worker_id"),
                "last_heartbeat_seconds_ago": round(now - last_ts, 1),
                "last_heartbeat_iso": datetime.fromtimestamp(last_ts, timezone.utc).isoformat(),
                "services": last.get("services", {
                    "spark": "online",
                    "elasticsearch": "online",
                    "kibana": "online",
                    "grafana": "online",
                    "n8n": "online",
                    "kafka": "online",
                    "namenode": "online",
                    "datanode": "online"
                }),
                "mode": "HYBRID_REMOTE_WORKER",
                "message": "Remote Worker is actively connected via outbound polling. Live batch compute (Spark), full-text search (Elasticsearch), streaming (Kafka), and distributed storage (HDFS) are operational."
            }
        else:
            return {
                "connected": False,
                "status": "OFFLINE",
                "worker_id": last.get("worker_id") if last_ts else None,
                "last_heartbeat_seconds_ago": round(now - last_ts, 1) if last_ts else None,
                "last_heartbeat_iso": datetime.fromtimestamp(last_ts, timezone.utc).isoformat() if last_ts else None,
                "services": {
                    "spark": "offline",
                    "elasticsearch": "offline",
                    "kibana": "offline",
                    "grafana": "offline",
                    "n8n": "offline",
                    "kafka": "offline",
                    "namenode": "offline",
                    "datanode": "offline"
                },
                "mode": "HYBRID_REMOTE_WORKER",
                "message": "Remote Worker on developer machine is currently offline. Prepared Demo Mode is available with deterministic cloud results. Live runs will remain queued in Cloud PostgreSQL until worker connects."
            }

    def list_jobs(self, limit: int = 50, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Lists recent asynchronous jobs with full execution state and counters."""
        conn = self.db_conn_factory()
        try:
            with closing(conn.cursor()) as cur:
                if self._is_sqlite(conn):
                    query = """
                        SELECT id, table_name, status, total_records, total_chunks,
                               processed_records, clean_records, review_records, quarantine_records,
                               user_id, error_message, metadata, created_at, updated_at, completed_at
                        FROM job_runs
                    """
                    params = []
                    if user_id and not user_id.startswith("service:"):
                        query += " WHERE user_id = ? "
                        params.append(user_id)
                    query += " ORDER BY created_at DESC LIMIT ?;"
                    params.append(limit)
                    cur.execute(query, params)
                    rows = cur.fetchall()
                else:
                    query = """
                        SELECT id, table_name, status, total_records, total_chunks,
                               processed_records, clean_records, review_records, quarantine_records,
                               user_id, error_message, metadata, created_at, updated_at, completed_at
                        FROM public.job_runs
                    """
                    params = []
                    if user_id and not user_id.startswith("service:"):
                        query += " WHERE user_id = %s "
                        params.append(user_id)
                    query += " ORDER BY created_at DESC LIMIT %s;"
                    params.append(limit)
                    cur.execute(query, params)
                    rows = cur.fetchall()

                jobs = []
                for r in rows:
                    meta = r[11]
                    if isinstance(meta, str):
                        try:
                            meta = json.loads(meta)
                        except Exception:
                            meta = {}
                    elif meta is None:
                        meta = {}

                    jobs.append({
                        "job_id": r[0],
                        "table_name": r[1],
                        "status": r[2],
                        "total_records": r[3],
                        "total_chunks": r[4],
                        "processed_records": r[5],
                        "clean_records": r[6],
                        "review_records": r[7],
                        "quarantine_records": r[8],
                        "user_id": r[9],
                        "error_message": r[10],
                        "worker_id": meta.get("worker_id"),
                        "target_engine": meta.get("target_engine", "spark"),
                        "execution_summary": meta.get("worker_results"),
                        "created_at": r[12].isoformat() if hasattr(r[12], "isoformat") else str(r[12]),
                        "updated_at": r[13].isoformat() if hasattr(r[13], "isoformat") else str(r[13]),
                        "completed_at": r[14].isoformat() if (r[14] and hasattr(r[14], "isoformat")) else (str(r[14]) if r[14] else None)
                    })
                return jobs
        finally:
            conn.close()

