"""
FastAPI Router for Asynchronous Chunked Jobs (SDOQAP Phase 1)
============================================================
Provides REST API endpoints for:
- Job initialization (/init)
- Idempotent chunk upload with SHA-256 validation (/chunk)
- Checkpoint querying for browser resume (/checkpoints)
- Safe job finalization with missing-chunk verification (/finalize)
- Cancellation (/cancel)
"""

import logging
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.api.auth import require_session_or_service_key, is_admin_user
from app.api.config import get_postgres_connection
from app.api.async_jobs import (
    AsyncJobEngine,
    ChecksumMismatchError,
    MissingChunksError,
    JobStateError,
    UnauthorizedJobError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/jobs", tags=["Async Jobs"])


def get_job_engine() -> AsyncJobEngine:
    return AsyncJobEngine(get_postgres_connection)


class InitJobRequest(BaseModel):
    table_name: str = Field(..., min_length=1, max_length=128)
    total_records: int = Field(..., gt=0)
    total_chunks: int = Field(..., gt=0)
    metadata: Optional[Dict[str, Any]] = None


class SubmitChunkRequest(BaseModel):
    chunk_index: int = Field(..., ge=0)
    checksum: str = Field(..., min_length=64, max_length=64)
    records: List[Dict[str, Any]] = Field(..., min_length=1, max_length=10000)


@router.post("/init", status_code=status.HTTP_201_CREATED)
def init_job_endpoint(
    req: InitJobRequest,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        return engine.init_job(
            table_name=req.table_name,
            total_records=req.total_records,
            total_chunks=req.total_chunks,
            user_id=user,
            metadata=req.metadata
        )
    except Exception as e:
        logger.exception("Failed to initialize job: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{job_id}/chunk")
def submit_chunk_endpoint(
    job_id: str,
    req: SubmitChunkRequest,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        return engine.submit_chunk(
            job_id=job_id,
            chunk_index=req.chunk_index,
            records=req.records,
            checksum=req.checksum,
            user_id=user
        )
    except ChecksumMismatchError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except JobStateError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except UnauthorizedJobError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.exception("Error processing chunk %d for job '%s': %s", req.chunk_index, job_id, e)
        raise HTTPException(status_code=500, detail=f"Chunk processing error: {str(e)}")


@router.get("/{job_id}/checkpoints")
def get_checkpoints_endpoint(
    job_id: str,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        return engine.get_checkpoints(job_id=job_id, user_id=user)
    except UnauthorizedJobError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.exception("Error fetching checkpoints for job '%s': %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{job_id}")
def get_job_endpoint(
    job_id: str,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        return engine.get_job(job_id=job_id, user_id=user)
    except UnauthorizedJobError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.exception("Error fetching job '%s': %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{job_id}/finalize")
def finalize_job_endpoint(
    job_id: str,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        return engine.finalize_job(job_id=job_id, user_id=user)
    except MissingChunksError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"error": "MISSING_CHUNKS", "missing": e.missing_indices})
    except JobStateError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except UnauthorizedJobError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.exception("Error finalizing job '%s': %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{job_id}/cancel")
def cancel_job_endpoint(
    job_id: str,
    reason: Optional[str] = "User requested cancellation",
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        return engine.cancel_job(job_id=job_id, reason=reason, user_id=user)
    except JobStateError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except UnauthorizedJobError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.exception("Error cancelling job '%s': %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


class LeaseJobRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    lease_seconds: int = Field(60, ge=1, le=3600)
    target_engine: Optional[str] = "spark"


class HeartbeatRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    extension_seconds: int = Field(60, ge=1, le=3600)


class CompleteWorkerJobRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    results: Dict[str, Any] = Field(default_factory=dict)


class FailWorkerJobRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    error_message: str = Field(..., min_length=1)
    can_retry: bool = True


def _validate_worker_identity(req_worker_id: str, user: str) -> str:
    """
    Validates and resolves the worker identity against the authenticated caller principal.
    - If caller authenticated via worker credential with X-Worker-Id ('worker:<id>'),
      the payload worker_id must match, or 403 Forbidden.
    - If caller attempts to use worker_id='admin', it is rejected with 403 unless the caller
      is an authenticated admin session.
    - Returns the verified effective worker_id.
    """
    if not req_worker_id or not req_worker_id.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="worker_id is required.")

    clean_worker_id = req_worker_id.strip()
    is_admin = is_admin_user(user)

    if clean_worker_id.lower() == "admin" and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: worker_id 'admin' is reserved and cannot be claimed via worker credentials."
        )

    if user.startswith("worker:"):
        bound_id = user[len("worker:"):].strip()
        if bound_id != clean_worker_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Forbidden: Authenticated worker identity '{bound_id}' does not match payload worker_id '{clean_worker_id}'."
            )
        return bound_id

    if user == "service:worker":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing X-Worker-Id header: worker requests must supply an X-Worker-Id header."
        )

    return clean_worker_id


@router.post("/lease")
def lease_job_endpoint(
    req: LeaseJobRequest,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        effective_worker_id = _validate_worker_identity(req.worker_id, user)
        job = engine.lease_job(
            worker_id=effective_worker_id,
            lease_duration_seconds=req.lease_seconds,
            target_engine=req.target_engine
        )
        if not job:
            return {"leased": False, "job": None}
        return {"leased": True, "job": job}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to lease job for worker '%s': %s", req.worker_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{job_id}/heartbeat")
def heartbeat_job_endpoint(
    job_id: str,
    req: HeartbeatRequest,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        effective_worker_id = _validate_worker_identity(req.worker_id, user)
        return engine.heartbeat_job(
            job_id=job_id,
            worker_id=effective_worker_id,
            extension_seconds=req.extension_seconds,
            caller_user=user
        )
    except HTTPException:
        raise
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except JobStateError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except UnauthorizedJobError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except Exception as e:
        logger.exception("Heartbeat error on job '%s': %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{job_id}/complete_worker")
def complete_worker_job_endpoint(
    job_id: str,
    req: CompleteWorkerJobRequest,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        effective_worker_id = _validate_worker_identity(req.worker_id, user)
        return engine.complete_worker_job(
            job_id=job_id,
            worker_id=effective_worker_id,
            results_summary=req.results,
            caller_user=user
        )
    except HTTPException:
        raise
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except JobStateError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except UnauthorizedJobError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except Exception as e:
        logger.exception("Error completing worker job '%s': %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{job_id}/fail_worker")
def fail_worker_job_endpoint(
    job_id: str,
    req: FailWorkerJobRequest,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        effective_worker_id = _validate_worker_identity(req.worker_id, user)
        return engine.fail_worker_job(
            job_id=job_id,
            worker_id=effective_worker_id,
            error_message=req.error_message,
            can_retry=req.can_retry,
            caller_user=user
        )
    except HTTPException:
        raise
    except KeyError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except JobStateError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except UnauthorizedJobError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except Exception as e:
        logger.exception("Error recording worker failure for job '%s': %s", job_id, e)
        raise HTTPException(status_code=500, detail=str(e))


class WorkerPingRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    services: Dict[str, str] = Field(default_factory=dict)


@router.get("", status_code=status.HTTP_200_OK)
@router.get("/", status_code=status.HTTP_200_OK)
def list_jobs_endpoint(
    limit: int = Query(50, ge=1, le=200),
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    try:
        return engine.list_jobs(limit=limit, user_id=user)
    except Exception as e:
        logger.exception("Failed to list jobs: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/worker/status", status_code=status.HTTP_200_OK)
def get_worker_status_endpoint(
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    """Public health status of the Developer PC Remote Worker and mandatory service connectivity."""
    return engine.get_worker_health()


@router.post("/worker/ping", status_code=status.HTTP_200_OK)
def worker_ping_endpoint(
    req: WorkerPingRequest,
    user: str = Depends(require_session_or_service_key),
    engine: AsyncJobEngine = Depends(get_job_engine)
):
    """Outbound heartbeat sent by developer machine worker reporting verified local services."""
    effective_worker_id = _validate_worker_identity(req.worker_id, user)
    return engine.record_worker_presence(worker_id=effective_worker_id, services=req.services)

