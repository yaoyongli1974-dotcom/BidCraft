"""v0.34.1 Phase 8 (GAP-06): minimal metrics, Prometheus exposition, alerts."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from fastapi.testclient import TestClient  # noqa: E402

from bidcraft import jobs, observability  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import Job  # noqa: E402


@pytest.fixture(autouse=True)
def clean_metrics():
    observability.reset_for_tests()
    yield
    observability.reset_for_tests()


def test_counters_and_histograms_render_prometheus():
    observability.increment("bidcraft_test_total", labels={"kind": "a\"b"})
    observability.increment("bidcraft_test_total", labels={"kind": "a\"b"}, value=2)
    observability.observe("bidcraft_test_seconds", 0.5)
    observability.observe("bidcraft_test_seconds", 1.5)

    snap = observability.snapshot()
    assert snap["counters"]["bidcraft_test_total|kind=a\"b"] == 3
    assert snap["histograms"]["bidcraft_test_seconds|"]["count"] == 2
    assert snap["histograms"]["bidcraft_test_seconds|"]["sum"] == 2.0

    text = observability.render_prometheus()
    assert "# TYPE bidcraft_test_total counter" in text
    assert 'bidcraft_test_total{kind="a\\"b"} 3' in text
    assert "bidcraft_test_seconds_count 2" in text
    assert "bidcraft_test_seconds_sum 2.0" in text


def test_job_event_counter_is_wired():
    with session_scope() as db:
        db.add(Job(id="metrics-job", kind="generation", status="queued"))
        db.flush()
        jobs.publish_event("metrics-job", "status", {"message": "x"}, db=db)
    snap = observability.snapshot()
    assert snap["counters"]["bidcraft_job_events_total|kind=status"] >= 1


def test_alert_rules_evaluate_thresholds():
    assert observability.evaluate_alerts(
        {"queued_jobs": 5, "stale_running_jobs": 0, "oldest_queued_age_seconds": 60}
    ) == []
    active = observability.evaluate_alerts(
        {"queued_jobs": 60, "stale_running_jobs": 2, "oldest_queued_age_seconds": 4000}
    )
    names = {item["name"] for item in active}
    assert names == {"queue_backlog", "stale_running_jobs", "oldest_queued_age"}
    assert all(item["severity"] in {"WARN", "ERROR", "CRITICAL"} for item in active)


def test_emit_alert_webhook_is_failure_isolated(monkeypatch):
    alert = {
        "name": "stale_running_jobs",
        "severity": "ERROR",
        "message": "test",
        "metric": "stale_running_jobs",
        "value": 2,
        "threshold": 1,
    }
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "")

    class _Resp:
        def raise_for_status(self):
            return None

    calls: list[dict] = []
    monkeypatch.setenv("BIDCRAFT_ALERT_WEBHOOK", "https://example.invalid/hook")
    monkeypatch.setattr(
        "httpx.post", lambda url, json=None, timeout=None: calls.append(json) or _Resp()
    )
    assert observability.emit_alert(alert) is True
    assert calls[0]["alert"]["name"] == "stale_running_jobs"

    def boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr("httpx.post", boom)
    assert observability.emit_alert(alert) is False


def test_admin_metrics_endpoint_requires_super_and_exposes_text():
    from bidcraft.api import create_app

    client = TestClient(create_app())
    assert client.get("/admin/metrics").status_code in (401, 403)
    assert client.post("/auth/login", json={"username": "admin", "password": "test-admin"}).status_code == 200
    observability.increment("bidcraft_test_total")
    resp = client.get("/admin/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert "# TYPE" in resp.text
