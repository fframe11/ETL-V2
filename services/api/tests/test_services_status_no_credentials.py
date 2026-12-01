import json
import os
import re
import sys

API_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, API_ROOT)

import pytest
from app.api import system  # noqa: E402
from app.api.jobs import get_job_engine  # noqa: E402

CREDENTIAL_IN_URL = re.compile(r"://[^/\s\"@]+:[^/\s\"@]+@")


@pytest.fixture(autouse=True)
def isolate_worker_health():
    """Ensures test isolation by resetting worker heartbeat state for the test
    and restoring the previous singleton state on teardown so test process state is preserved."""
    engine = None
    orig_heartbeat = None
    try:
        engine = get_job_engine()
        raw = getattr(engine, "_last_worker_heartbeat", {})
        orig_heartbeat = raw.copy() if isinstance(raw, dict) else {}
        engine._last_worker_heartbeat = {}
    except Exception:
        pass
    yield
    if engine is not None and orig_heartbeat is not None:
        engine._last_worker_heartbeat = orig_heartbeat


def test_services_status_never_returns_a_password(monkeypatch):
    # /api/v1/services/status is public (the login page footer reads it), so no URL in
    # it may embed credentials.
    monkeypatch.setenv("ELASTICSEARCH_USER", "elastic")
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "s3cret-pw")
    body = json.dumps(system.get_services_status())
    assert "s3cret-pw" not in body
    assert not CREDENTIAL_IN_URL.search(body)


def test_services_status_keeps_its_shape_and_the_elasticsearch_link(monkeypatch):
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "s3cret-pw")
    result = system.get_services_status()
    assert set(result["Elasticsearch"]) == {"status", "url"}
    assert result["Elasticsearch"]["url"] == "http://localhost:9200"


def test_services_status_promotes_worker_services_when_worker_online(monkeypatch):
    """
    Verifies that when a Hybrid Remote Worker is actively connected and online,
    /api/v1/services/status properly promotes the service status to 'online'
    with Worker attribution ('note'), while offline retains the standard shape.
    """
    engine = get_job_engine()
    engine.record_worker_presence(
        worker_id="test-hybrid-worker-01",
        services={
            "spark": "online",
            "elasticsearch": "online",
            "kibana": "online",
            "grafana": "online",
            "n8n": "online",
            "kafka": "online",
            "namenode": "online",
            "datanode": "online",
        }
    )
    result = system.get_services_status()
    assert result["Hybrid Remote Worker"]["status"] == "online"
    assert result["Elasticsearch"]["status"] == "online"
    assert "Worker" in result["Elasticsearch"]["url"]
    assert result["Elasticsearch"]["note"] == "Operational via Hybrid Remote Worker"
    assert result["Spark Master"]["status"] == "online"
    assert result["Spark Master"]["note"] == "Operational via Hybrid Remote Worker"
