-- =============================================================================
-- SDOQAP PostgreSQL Schema Migration 04: Asynchronous Chunk Ingestion & Jobs Store
-- Target Engines: PostgreSQL 15+, Neon Serverless PostgreSQL
-- Extensions Required: NONE (Standard ANSI SQL / PostgreSQL)
-- Permissions Required: Standard schema privileges (No superuser needed)
-- Safety: Non-destructive, idempotent (IF NOT EXISTS)
-- Notice: PROVISIONAL SPECIFICATION FOR PHASE 1 PREPARATION ONLY.
--         DO NOT APPLY AGAINST PRODUCTION NEON WITHOUT EXPLICIT LEAD APPROVAL.
-- =============================================================================

-- 1. Create Core Job Runs Table (Lifecycle State & Aggregate Counters)
CREATE TABLE IF NOT EXISTS public.job_runs (
    id VARCHAR(64) PRIMARY KEY,
    table_name VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    total_records INTEGER NOT NULL DEFAULT 0,
    total_chunks INTEGER NOT NULL DEFAULT 0,
    processed_records INTEGER NOT NULL DEFAULT 0,
    clean_records INTEGER NOT NULL DEFAULT 0,
    review_records INTEGER NOT NULL DEFAULT 0,
    quarantine_records INTEGER NOT NULL DEFAULT 0,
    user_id VARCHAR(64),
    error_message TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP WITH TIME ZONE
);

-- 2. Create Job Chunks Table (Idempotency Barrier & Checkpoint Tracking)
CREATE TABLE IF NOT EXISTS public.job_chunks (
    id SERIAL PRIMARY KEY,
    job_id VARCHAR(64) NOT NULL REFERENCES public.job_runs(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    record_count INTEGER NOT NULL,
    checksum VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'COMMITTED',
    clean_count INTEGER NOT NULL DEFAULT 0,
    quarantine_count INTEGER NOT NULL DEFAULT 0,
    review_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_job_chunk UNIQUE (job_id, chunk_index)
);

-- 3. Create Quarantine Vault Table (Isolated Storage for Corrupted/Rejected Records)
CREATE TABLE IF NOT EXISTS public.quarantine_vault (
    id SERIAL PRIMARY KEY,
    job_id VARCHAR(64) NOT NULL REFERENCES public.job_runs(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    row_index INTEGER NOT NULL,
    table_name VARCHAR(128) NOT NULL,
    raw_data JSONB NOT NULL,
    rejection_reason VARCHAR(255) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 4. Create Performance & Query Indexes
CREATE INDEX IF NOT EXISTS idx_job_runs_status ON public.job_runs(status);
CREATE INDEX IF NOT EXISTS idx_job_runs_created_at ON public.job_runs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_job_chunks_job_id ON public.job_chunks(job_id);
CREATE INDEX IF NOT EXISTS idx_quarantine_vault_job_id ON public.quarantine_vault(job_id);
