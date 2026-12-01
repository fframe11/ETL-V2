-- =============================================================================
-- SDOQAP PostgreSQL Schema Migration 02: Platform Metadata & State Store
-- Target Engines: PostgreSQL 15+, Neon Serverless PostgreSQL, Supabase
-- Purpose: Provides high-performance, ACID-compliant JSONB metadata storage
--          for pipeline runs, quality logs, rules registry, schema catalog,
--          and dashboards when deployed in cloud environments without Elasticsearch.
-- =============================================================================

CREATE TABLE IF NOT EXISTS public.sdoqap_metadata (
    collection VARCHAR(100) NOT NULL,
    doc_id VARCHAR(255) NOT NULL,
    table_name VARCHAR(100),
    data JSONB NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
    updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
    PRIMARY KEY (collection, doc_id)
);

-- Performance & Query Indexes
CREATE INDEX IF NOT EXISTS idx_sdoqap_metadata_collection ON public.sdoqap_metadata (collection);
CREATE INDEX IF NOT EXISTS idx_sdoqap_metadata_table_name ON public.sdoqap_metadata (table_name);
CREATE INDEX IF NOT EXISTS idx_sdoqap_metadata_updated_at ON public.sdoqap_metadata (updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_sdoqap_metadata_gin ON public.sdoqap_metadata USING GIN (data);
