"""v0.34.4 Phase 7：只读可靠性诊断 API 与受控人工重放（真实 SQLite + RBAC）。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AlertOutbox, AuditLog  # noqa: E402
from bidcraft.services.alert_delivery import (  # noqa: E402
    claim_outbox,
    create_durable_event,
    deliver_one,
)


def _admin_client():
    client = TestClient(create_app())
    assert client.post(
        "/auth/login", json={"username": "admin", "password": "test-admin"}
    ).status_code == 200
    return client


def _event() -> str:
    with session_scope() as db:
        return create_durable_event(
            db, fingerprint="fp-api", name="cpu", severity="WARN", event_type="FIRING",
            message="high cpu", metric="cpu", value=90.0, threshold=80.0,
            worker_id="w-api",
        )


def test_admin_outbox_dispatch_super_only():
    assert TestClient(create_app()).post(
        "/admin/alerts/outbox/dispatch"
    ).status_code in (401, 403)
    response = _admin_client().post("/admin/alerts/outbox/dispatch")
    assert response.status_code == 200
    assert "active_alerts" in response.json()


def test_admin_outbox_readonly_and_paginated():
    _event()
    anonymous = TestClient(create_app())
    assert anonymous.get("/admin/alerts/outbox").status_code in (401, 403)
    client = _admin_client()
    response = client.get("/admin/alerts/outbox", params={"limit": 1, "offset": 0})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1 and body["limit"] == 1
    item = body["items"][0]
    assert item["status"] == "PENDING" and item["attempt_count"] == 0
    assert "payload" not in item and "claim_token" not in item
    assert "secret" not in str(body).lower()


def test_admin_outbox_health_counts():
    _event()
    client = _admin_client()
    response = client.get("/admin/alerts/outbox/health")
    assert response.status_code == 200
    assert response.json()["pending"] == 1
    assert response.json()["dead_letter"] == 0


def test_admin_reconciliation_health_masks_token():
    from bidcraft.services.reliability import acquire_scan_lease

    with session_scope() as db:
        lease = acquire_scan_lease(db, scope="wechat:0", owner="worker-a", ttl_seconds=60)
    assert lease is not None
    response = _admin_client().get("/admin/reconciliation/health")
    assert response.status_code == 200
    body = response.json()
    assert body["cursors"][0]["lease_owner"] == "worker-a"
    assert "token" not in str(body)
    assert body["schedule"]["total"] == 0


def test_admin_reliability_summary_reports_revision():
    response = _admin_client().get("/admin/reliability/summary")
    assert response.status_code == 200
    body = response.json()
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "bidcraft" / "migrations")
    )
    head = ScriptDirectory.from_config(cfg).get_current_head()
    assert body["migration_current_revision"] == head
    assert isinstance(body["reliability_metrics"], dict)


def test_admin_manual_replay_requires_dead_letter_and_audits():
    event_id = _event()
    client = _admin_client()
    assert client.post(f"/admin/alerts/outbox/{event_id}/replay").status_code == 409
    with session_scope() as db:
        claim = claim_outbox(db, worker_id="w1")
        deliver_one(db, claim[0], transport=lambda *a: (403, "forbidden"),
                    url="https://example.invalid/hook")
    with session_scope() as db:
        row = db.scalar(select(AlertOutbox).where(AlertOutbox.event_id == event_id))
        assert row.status == "DEAD_LETTER"
    assert client.post(f"/admin/alerts/outbox/{event_id}/replay").status_code == 200
    with session_scope() as db:
        row = db.scalar(select(AlertOutbox).where(AlertOutbox.event_id == event_id))
        assert row.status == "PENDING" and row.event_id == event_id
        audits = list(db.scalars(select(AuditLog).where(
            AuditLog.action == "alert.outbox_replay_admin"
        )))
        assert audits and audits[0].detail["event_id"] == event_id


def test_metrics_are_low_cardinality_and_sensitive_free():
    from bidcraft import observability as obs

    obs.reset_for_tests()
    obs.increment("bidcraft_alert_outbox_delivered_total")
    snapshot = obs.snapshot()
    assert any(name.startswith("bidcraft_alert_outbox_")
               for name in snapshot["counters"])
    assert all("=" not in name for name in snapshot["counters"])
    obs.reset_for_tests()
