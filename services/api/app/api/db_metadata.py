"""
SDOQAP Database Metadata & State Adapter
=========================================
Provides PostgreSQL JSONB storage for platform runs, quality metrics,
rules registry, and schema catalog when operating in cloud environments
where Elasticsearch is offline or unconfigured.

Gracefully uses PostgreSQL connection from app.api.config.
Does NOT throw exceptions if database is offline; logs warnings instead.
"""

import json
import logging
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone

from .config import get_database_url, get_postgres_connection

logger = logging.getLogger(__name__)


def is_postgres_available() -> bool:
    """Quick check if PostgreSQL is configured."""
    return get_database_url() is not None


def save_metadata(collection: str, doc_id: str, data: Dict[str, Any], table_name: Optional[str] = None) -> bool:
    """Save or update a document in public.sdoqap_metadata."""
    if not is_postgres_available():
        return False
    try:
        conn = get_postgres_connection(connect_timeout=2)
        try:
            with conn.cursor() as cur:
                data_json = json.dumps(data)
                tbl = table_name or data.get("table_name") or data.get("table")
                cur.execute("""
                    INSERT INTO public.sdoqap_metadata (collection, doc_id, table_name, data, updated_at)
                    VALUES (%s, %s, %s, %s::jsonb, NOW())
                    ON CONFLICT (collection, doc_id)
                    DO UPDATE SET data = EXCLUDED.data, table_name = EXCLUDED.table_name, updated_at = NOW();
                """, (collection, doc_id, tbl, data_json))
                conn.commit()
                return True
        finally:
            conn.close()
    except Exception as e:
        logger.debug("Failed to save metadata to PostgreSQL (%s/%s): %s", collection, doc_id, e)
        return False


def get_metadata(collection: str, doc_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve a document by collection and doc_id."""
    if not is_postgres_available():
        return None
    try:
        conn = get_postgres_connection(connect_timeout=2)
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT data FROM public.sdoqap_metadata
                    WHERE collection = %s AND doc_id = %s;
                """, (collection, doc_id))
                row = cur.fetchone()
                return row[0] if row else None
        finally:
            conn.close()
    except Exception as e:
        logger.debug("Failed to read metadata from PostgreSQL (%s/%s): %s", collection, doc_id, e)
        return None


def list_metadata(collection: str, limit: int = 50, table_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """List documents in a collection, optionally filtered by table_name."""
    if not is_postgres_available():
        return []
    try:
        conn = get_postgres_connection(connect_timeout=2)
        try:
            with conn.cursor() as cur:
                if table_name:
                    cur.execute("""
                        SELECT data FROM public.sdoqap_metadata
                        WHERE collection = %s AND table_name = %s
                        ORDER BY updated_at DESC LIMIT %s;
                    """, (collection, table_name, limit))
                else:
                    cur.execute("""
                        SELECT data FROM public.sdoqap_metadata
                        WHERE collection = %s
                        ORDER BY updated_at DESC LIMIT %s;
                    """, (collection, limit))
                rows = cur.fetchall()
                return [r[0] for r in rows]
        finally:
            conn.close()
    except Exception as e:
        logger.debug("Failed to list metadata from PostgreSQL (%s): %s", collection, e)
        return []


def delete_metadata(collection: str, doc_id: str) -> bool:
    """Delete a document by collection and doc_id."""
    if not is_postgres_available():
        return False
    try:
        conn = get_postgres_connection(connect_timeout=2)
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    DELETE FROM public.sdoqap_metadata
                    WHERE collection = %s AND doc_id = %s;
                """, (collection, doc_id))
                conn.commit()
                return True
        finally:
            conn.close()
    except Exception as e:
        logger.debug("Failed to delete metadata from PostgreSQL (%s/%s): %s", collection, doc_id, e)
        return False
